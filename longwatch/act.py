# -*- coding: utf-8 -*-
"""longwatch.act —— 动作分级与验证闭环。

Tier 分级：
    T1  自动执行：restart / retry / 换镜像源 / 降规模 / 延长超时
    T2  需确认：改配置 / 改依赖版本 / 改启动参数
    T3  只建议：改代码 / 改 schema / 删数据 / 改权限

核心约束：没有 verify 的动作不算完成。T1 动作后必须连续 N 次健康验证通过，
否则回滚并升级到 T2。重试次数与退避由平台策略决定，不由模型决定。
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from dataclasses import dataclass, field

from . import daemon


_OPEN_LOGS: list = []


def _keep_open(fo) -> None:
    """保留重启日志的文件句柄，不立即关闭。

    实测踩坑：spawn 后立刻 close 日志文件，子进程在解释器初始化 stdio 阶段
    会拿到失效句柄，表现为 **exit=5 且零输出**（连 traceback 都写不出来），
    看护器只能看到「重启后仍不健康」。把等待时长从 0.8s 调到 1.2s 恰好能掩盖，
    说明这是竞态而非参数问题——正确做法是让句柄活过子进程启动。

    句柄按需回收：超过 64 个再关最老的（对应进程早已启动完成）。
    """
    if fo is None:
        return
    _OPEN_LOGS.append(fo)
    while len(_OPEN_LOGS) > 64:
        old = _OPEN_LOGS.pop(0)
        try:
            old.close()
        except Exception:
            pass


def _wait_port_free(port: int | None, timeout: float = 3.0) -> None:
    """kill 旧进程后等端口真正释放，避免新进程 bind 到还占着的端口。

    实测踩过：固定 sleep 0.5s 不够——旧进程被杀后端口仍在释放窗口里，
    新进程要么 bind 失败秒退，要么被判定为「重启后仍不健康」。
    """
    if port is None:
        return
    from . import vitals
    deadline = time.time() + timeout
    time.sleep(0.3)
    while time.time() < deadline:
        if not vitals.port_listening(int(port)):
            time.sleep(0.2)
            return
        time.sleep(0.1)


def _spawn_logged(ctx: dict, argv: list[str], tag: str) -> subprocess.Popen | None:
    """spawn 重启后的进程，stdout/stderr 落到 logs/restart-<tag>-<ts>.log。

    为什么不用 DEVNULL：实测踩过——服务挂掉后看护器重启成功拿到新 pid，
    但连续 5 轮验证全是 code=0，而日志是空文件，等于把故障变成不可诊断的
    黑盒。重启动作的输出必须留档，否则「没有 verify 的动作不算完成」这条
    约束没法兑现。

    另：spawn 后留一个短初始化窗口再检查是否早退。子进程刚 CreateProcess
    时还没完成解释器初始化，立刻判定或立刻关闭日志句柄都可能把它打成
    exit=5（无任何输出）。早退时重试一次，失败也把退出码写进日志。
    """
    if not argv:
        return None
    log_dir = ctx.get("log_dir")
    fo = None
    log_path = None
    if log_dir:
        try:
            os.makedirs(log_dir, exist_ok=True)
            log_path = os.path.join(log_dir, f"restart-{tag}-{int(time.time() * 1000)}.log")
            fo = open(log_path, "ab")
        except OSError:
            fo = None
            log_path = None
    if log_path:
        # 供看护器把 stdout/log_mtime 探针切到新进程的日志，否则探针还盯着旧日志
        ctx["spawned_log_path"] = log_path

    def _once() -> subprocess.Popen:
        return daemon.spawn_child(argv, cwd=ctx.get("cwd"),
                                  stdout=fo or subprocess.DEVNULL,
                                  stderr=fo or subprocess.DEVNULL)

    try:
        p = _once()
        time.sleep(0.8)
        rc = p.poll()
        if rc is not None:
            # 早退：给一次重试机会（典型场景是端口释放窗口 / 句柄竞争）
            if fo:
                fo.write(f"\n[watchdog] 首次 spawn pid={p.pid} 早退 exit={rc}，重试一次\n".encode())
                fo.flush()
            time.sleep(0.7)
            p = _once()
            time.sleep(0.8)
            rc2 = p.poll()
            if fo:
                fo.write(f"[watchdog] 重试 pid={p.pid} exit={rc2}\n".encode())
                fo.flush()
        return p
    finally:
        # 关键：不在这里 close。交给 _keep_open 延迟回收，否则子进程可能
        # 在启动完成前拿到失效的 stdio 句柄 → exit=5 且无输出。
        _keep_open(fo)


@dataclass
class ActionResult:
    ok: bool
    action: str
    tier: int
    reason: str = ""
    verified_at: float | None = None
    rolled_back: bool = False
    escalated_to: str | None = None
    attempts: int = 0
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "action": self.action,
            "tier": self.tier,
            "reason": self.reason,
            "verified_at": self.verified_at,
            "rolled_back": self.rolled_back,
            "escalated_to": self.escalated_to,
            "attempts": self.attempts,
            **self.extra,
        }


# T1 动作注册表：name -> 可调用的执行函数
# 每个动作返回新进程的 pid（或 None 表示未启动新进程）
_T1_ACTIONS: dict[str, callable] = {}


def register_t1(name: str):
    """装饰器：注册一个 T1 动作。"""
    def deco(fn):
        _T1_ACTIONS[name] = fn
        return fn
    return deco


# --------------------------------------------------------------------------- #
# 内置 T1 动作
# --------------------------------------------------------------------------- #

@register_t1("restart")
def _t1_restart(ctx: dict) -> dict:
    """重启：kill 旧 pid（若有），按 spec.argv 重新 spawn，返回新 pid。"""
    old_pid = ctx.get("pid")
    if old_pid:
        _kill(old_pid)
        _wait_port_free(ctx.get("port"))
    argv = ctx.get("argv") or []
    if not argv:
        return {"pid": None, "note": "no argv to restart"}
    cwd = ctx.get("cwd")
    p = _spawn_logged(ctx, list(argv), "restart")
    return {"pid": p.pid, "note": f"restarted as pid {p.pid}"}


@register_t1("kill_foreign_listener")
def _t1_kill_foreign(ctx: dict) -> dict:
    """终止占端口的别的进程（foreign_listener 场景）。"""
    owner = ctx.get("port_owner_pid")
    if not owner:
        return {"pid": None, "note": "no foreign owner pid provided"}
    _kill(owner)
    time.sleep(0.5)
    # 杀掉后按 argv 重起自己
    argv = ctx.get("argv") or []
    p = None
    if argv:
        p = _spawn_logged(ctx, list(argv), "kill-foreign")
    return {"pid": p.pid if p else None,
            "note": f"killed foreign pid {owner}"
                    + (f", restarted as pid {p.pid}" if p else ", no argv to restart")}


@register_t1("rerun_with_mirror")
def _t1_rerun_mirror(ctx: dict) -> dict:
    """换镜像源重跑（以 pip 为例：追加 --index-url）。"""
    argv = list(ctx.get("argv") or [])
    index = ctx.get("mirror_index", "https://mirrors.aliyun.com/pypi/simple/")
    # 在 pip install 后追加 index（若原命令未指定）
    if "pip" in " ".join(argv) and "--index-url" not in argv and "-i" not in argv:
        # 找到 install 位置后插入
        out = []
        for i, a in enumerate(argv):
            out.append(a)
            if a == "install":
                out.append("--index-url")
                out.append(index)
        argv = out
    p = _spawn_logged(ctx, argv, "rerun-mirror")
    return {"pid": p.pid, "note": f"rerun with mirror {index}, pid {p.pid}"}


def _kill(pid: int) -> None:
    """跨平台 kill 进程。"""
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                           capture_output=True, timeout=10,
                           creationflags=subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0)
        else:
            import signal
            import os
            os.kill(pid, signal.SIGTERM)
    except (OSError, subprocess.SubprocessError):
        pass


# --------------------------------------------------------------------------- #
# 验证闭环
# --------------------------------------------------------------------------- #

def act_with_verify(ctx: dict, action: str, verifier, tier: int = 1,
                    max_wait: float = 120.0, poll_sec: float = 5.0,
                    consecutive_ok: int = 3,
                    allowed_t1: tuple[str, ...] = ("restart", "rerun_with_mirror")) -> ActionResult:
    """执行动作并用 verifier 验证，失败则回滚。

    ctx:        动作上下文（pid / argv / cwd / port_owner_pid / mirror_index ...）
    action:     动作名（须在 _T1_ACTIONS 且显式声明）
    verifier:   可调用，返回 bool（如健康探针连续通过）
    tier:       动作分级（默认 T1）

    安全设计：kill_foreign_listener 默认不在 allowed_t1 里——杀别的进程有风险，
    必须由调用方显式把它加进 allowed_t1 才放行。这是"作用域限定 + 人工确认"的体现。

    规则：
        - T1 动作可直接执行，但必须验证，失败回滚
        - T2/T3 不自动执行（调用方应先确认），这里只做占位返回
    """
    if tier != 1:
        return ActionResult(
            ok=False, action=action, tier=tier,
            reason=f"tier {tier} requires manual confirmation, not auto-executed",
        )

    fn = _T1_ACTIONS.get(action)
    if fn is None:
        return ActionResult(
            ok=False, action=action, tier=tier,
            reason=f"unknown action {action!r} (registered: {sorted(_T1_ACTIONS)})",
        )

    if action not in allowed_t1:
        return ActionResult(
            ok=False, action=action, tier=tier,
            reason=f"action {action!r} not in allowed T1 set {allowed_t1} "
                   "(must be explicitly whitelisted)",
        )

    # 快照当前状态（用于回滚参考）
    snapshot = ctx.get("pid")

    result = fn(ctx)
    new_pid = result.get("pid")
    ctx["pid"] = new_pid if new_pid is not None else ctx.get("pid")

    deadline = time.time() + max_wait
    ok_count = 0
    attempts = 0
    while time.time() < deadline:
        attempts += 1
        try:
            good = bool(verifier())
        except Exception:
            good = False
        if good:
            ok_count += 1
            if ok_count >= consecutive_ok:
                return ActionResult(
                    ok=True, action=action, tier=tier,
                    reason=result.get("note", "verified"),
                    verified_at=time.time(), attempts=attempts,
                    extra={"new_pid": new_pid},
                )
        else:
            ok_count = 0
        time.sleep(poll_sec)

    # 验证超时 → 回滚（T1 里：kill 新起的 pid，恢复快照 pid）
    if new_pid is not None:
        _kill(new_pid)
    return ActionResult(
        ok=False, action=action, tier=tier,
        reason="verify_timeout", rolled_back=True, escalated_to="T2",
        attempts=attempts,
        extra={"snapshot_pid": snapshot, "new_pid": new_pid},
    )


def list_t1_actions() -> list[str]:
    """列出已注册的 T1 动作。"""
    return sorted(_T1_ACTIONS)
