# -*- coding: utf-8 -*-
"""longwatch.daemon —— 跨平台"脱离会话常驻"能力（吸收 watchdog.py 的 --detach）。

背景（来自原 watchdog.py 的实战教训）：
    - 这个环境会周期性回收长驻进程（受管后台任务 / nohup & / DETACHED_PROCESS
      起的都掉过，实测最长活 20 多分钟），所以看护器本身也要能 detach 常驻。
    - **不要嵌套 detached**：看护器已经 detach 后，再在里面 subprocess 调另一个
      detach 启动器，两层 CREATE_BREAKAWAY_FROM_JOB 叠加会导致子进程起不来。
      所以 detach 只做一层，看护器内部的 spawn 用普通 Popen。

平台差异：
    - Windows：DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB
              | CREATE_NO_WINDOW，经 subprocess.CREATE_* 常量可用。
    - POSIX：setsid（start_new_session=True）+ 标准输入输出重定向。
"""

from __future__ import annotations

import os
import subprocess
import sys

# 业务子进程句柄登记表：pid -> Popen。
# 关键：进程退出后 Windows 上 pid 可能被系统回收，仅凭 pid 用 OpenProcess 再取
# 退出码会失败（拿到 None）。保留 Popen 引用可用 poll() 可靠取退出码，
# 供 batch 判定 finished / failed（--expect-artifact 的 artifact_missing 依赖它）。
_handles: dict[int, subprocess.Popen] = {}


def _detach_flags() -> int:
    """返回 Windows 下用于脱离会话的 creationflags 组合。"""
    if sys.platform != "win32":
        return 0
    f = 0
    # 常量在部分 Python 版本可能缺失，逐项安全累加
    for name in ("DETACHED_PROCESS", "CREATE_NEW_PROCESS_GROUP",
                 "CREATE_BREAKAWAY_FROM_JOB", "CREATE_NO_WINDOW"):
        f |= getattr(subprocess, name, 0)
    return f


def spawn_detached(argv: list[str], cwd: str | None = None,
                   log_path: str | None = None) -> subprocess.Popen:
    """把 argv 以脱离会话的方式拉起，返回 Popen。

    与 cli._spawn 的区别：这里带 detach flags（Windows）或 start_new_session（POSIX），
    使子进程脱离当前会话 / 控制台存活。
    """
    cwd = cwd or os.getcwd()
    logf = None
    if log_path:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        logf = open(log_path, "ab")

    kwargs: dict = dict(
        stdin=subprocess.DEVNULL,
        stdout=logf or subprocess.DEVNULL,
        stderr=subprocess.STDOUT if logf else subprocess.DEVNULL,
        close_fds=True,
    )
    if sys.platform == "win32":
        kwargs["creationflags"] = _detach_flags()
    else:
        kwargs["start_new_session"] = True

    try:
        p = subprocess.Popen(argv, cwd=cwd, **kwargs)
    except OSError:
        # 某些环境不支持 BREAKAWAY 组合，降级到仅 DETACHED（Windows）
        if sys.platform == "win32":
            kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0)
            p = subprocess.Popen(argv, cwd=cwd, **kwargs)
        else:
            raise
    finally:
        if logf:
            logf.close()
    return p


def relaunch_self_detached(log_path: str | None = None) -> None:
    """把当前进程（去掉 --detach 参数）重新以 detached 方式拉起，然后返回。

    调用约定（与 watchdog.py 一致）：
        - 传入的 sys.argv 里含 "--detach"；本函数重起自身时**不带** "--detach"，
          让子进程走真正的守护逻辑，避免无限递归。
        - 父进程调用后立即 return（由调用方结束），子进程继续常驻。

    重起方式：优先按「-m 模块」方式重起（保持包相对导入可用），因为 longwatch
    是包结构，直接跑 cli.py 文件会导致 `from . import ...` 相对导入失败。
    """
    args = [a for a in sys.argv[1:] if a != "--detach"]
    argv = [sys.executable, "-m", "longwatch.cli"] + args
    spawn_detached(argv, cwd=os.getcwd(), log_path=log_path)


def is_windows() -> bool:
    return sys.platform == "win32"


def breakaway_flags() -> int:
    """看护器 spawn 业务子进程用的 creationflags（Windows）。

    2026-12-13 端到端实测，两层坑都踩过，最终结论：**只用 CREATE_NO_WINDOW**。

    坑一：带 `DETACHED_PROCESS` → 看护器本身已是 detached，子进程再叠就是
    「嵌套 detached」，子进程 `exit=5` 秒退且零输出。
    坑二：带 `CREATE_BREAKAWAY_FROM_JOB` → 父进程所在受管 Job 不允许 breakaway
    时，**CreateProcess 照样返回成功并给出 pid，但内核立即终止子进程，退出码
    仍是 5**。所以 `except PermissionError` 的降级路径永远不会触发——这是最坑的
    地方：错误不在返回值里，只在 exit code 里。

    对照实验（同环境同命令）：
        - 前台 watch（非 detached）内部重启 → 成功，14s 自愈
        - `watch --detach` + 三标志 → 首次 spawn 成功、之后一律 exit=5
        - `watch --detach` + 仅 NO_WINDOW → 首次 exit=5、重试后短暂存活
        - 外部 `act restart`（普通进程） → 成功

    需要脱离 Job 时才显式设 `LONGWATCH_BREAKAWAY=1`（并自行确认 Job 允许）。
    """
    if sys.platform != "win32":
        return 0
    f = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if os.environ.get("LONGWATCH_BREAKAWAY"):
        f |= getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)
    return f


def spawn_child(argv: list[str], cwd: str | None = None,
                stdout=None, stderr=None) -> subprocess.Popen:
    """spawn 业务子进程，带 breakaway 降级重试。

    当看护器自身仍处于某个未设置 JOB_OBJECT_LIMIT_BREAKAWAY_OK 的 Job 对象里
    （典型：从 WorkBuddy MCP 受管进程拉起），其 spawn 业务进程时再请求
    CREATE_BREAKAWAY_FROM_JOB 会触发 PermissionError (WinError 5，拒绝访问)。
    此时降级为不带 breakaway 重试，保证业务进程能起来（接受可能被 Job 回收的
    风险，交由 watchdog 自动复活兜底）。
    """
    kwargs: dict = {}
    # stdin 必须显式给 DEVNULL：父进程是 detached（无控制台）时，子进程若继承
    # 一个已失效的标准输入句柄，Python 解释器可能在跑起来之前就异常退出。
    kwargs["stdin"] = subprocess.DEVNULL
    if cwd:
        kwargs["cwd"] = cwd
    if stdout is not None:
        kwargs["stdout"] = stdout
    if stderr is not None:
        kwargs["stderr"] = stderr

    if sys.platform == "win32":
        # LONGWATCH_NO_BREAKAWAY=1：诊断/规避用。某些受管 Job 会「接受」
        # CREATE_BREAKAWAY_FROM_JOB 却在内核层拒绝，表现为 CreateProcess 成功
        # 但子进程立即以 exit=5(ERROR_ACCESS_DENIED) 退出且零输出——
        # 这种情况下 except PermissionError 的降级路径根本不会触发。
        if os.environ.get("LONGWATCH_NO_BREAKAWAY"):
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            p = subprocess.Popen(argv, **kwargs)
            _handles[p.pid] = p
            return p
        try:
            kwargs["creationflags"] = breakaway_flags()
            p = subprocess.Popen(argv, **kwargs)
            _handles[p.pid] = p
            return p
        except PermissionError:
            # 降级：去掉 breakaway，只保留 NO_WINDOW（避免弹出控制台窗口）
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            p = subprocess.Popen(argv, **kwargs)
            _handles[p.pid] = p
            return p
    p = subprocess.Popen(argv, **kwargs)
    _handles[p.pid] = p
    return p


def child_exit_code(pid: int) -> int | None:
    """用保存的 Popen 句柄取业务子进程退出码；进程仍在运行返回 None。

    拿不到（非本 spawn_child 起的进程、或已被释放）也返回 None，
    由调用方回落 OS 层或按异常处理。
    """
    p = _handles.get(pid)
    if p is None:
        return None
    rc = p.poll()
    if rc is not None:
        # 已退出，释放句柄引用，避免长驻看护下累积
        _handles.pop(pid, None)
    return rc
