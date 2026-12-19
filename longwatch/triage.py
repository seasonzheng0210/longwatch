# -*- coding: utf-8 -*-
"""longwatch.triage —— 规则分诊引擎。

每条判定必须带 verdict.rule（规则名）与 verdict.reason，保证可审计、可回归。
核心修复点：kind=service 时 exitCode ≠ 0 但 health ok → healthy（service.exit_ignored）。
"""

from __future__ import annotations

import time


def _now() -> str:
    import datetime
    now = datetime.datetime.now().astimezone()
    return now.strftime("%Y-%m-%dT%H:%M:%S") + now.strftime("%z")


def _verdict(state: str, rule: str, reason: str, confidence: float,
             by: str = "rule", needs_attention: bool = False,
             extra: dict | None = None) -> dict:
    v = {
        "state": state,
        "by": by,
        "rule": rule,
        "reason": reason,
        "confidence": confidence,
        "needs_attention": needs_attention,
    }
    if extra:
        v["extra"] = extra
    return v


def judge(kind: str, probe: dict, exit_code: int | None,
          thresholds: dict, elapsed_sec: float,
          has_unknown_fingerprint: bool = False) -> dict:
    """根据 kind 与探针快照做一次判定。

    参数：
        kind        batch / service / watch
        probe       vitals.sample() 的快照
        exit_code   进程退出码；None 表示尚未退出
        thresholds  spec.thresholds（stall_sec / startup_grace_sec 等）
        elapsed_sec 已运行秒数
        has_unknown_fingerprint  指纹归一化后是否存在 unknown 桶
    """
    stall_sec = thresholds.get("stall_sec", 900)
    grace_sec = thresholds.get("startup_grace_sec", 30)
    # 总时长超时阈值（秒）：任务运行超过该时长仍未退出即判 timeout；None/0 = 不限
    timeout_sec = thresholds.get("timeout_sec")

    if kind == "service":
        return _judge_service(probe, exit_code, grace_sec)
    if kind == "batch":
        return _judge_batch(probe, exit_code, stall_sec, elapsed_sec, timeout_sec)
    if kind == "watch":
        return _judge_watch(probe, exit_code, stall_sec, elapsed_sec, timeout_sec)
    return _verdict("unknown", "triage.unknown_kind",
                    f"unknown kind {kind!r}", 0.0, needs_attention=True)


# --------------------------------------------------------------------------- #
# service
# --------------------------------------------------------------------------- #

def _judge_service(probe: dict, exit_code: int | None, grace_sec: float) -> dict:
    pid_alive = probe.get("pid_alive", True)
    port_ok = probe.get("port_listening", False)
    http = probe.get("http_status", 0)
    http_ok = 200 <= http < 400
    owner = probe.get("port_owner_pid")
    owned_by_me = probe.get("port_owned_by_me", False)

    # 纯存活观察：spec 没配 port / health 探针（自动发现的进程、手动 --pid 但未给端点）。
    # 此时"进程活着"就是唯一可判据——不能因为没配健康端点就误判 degraded。
    has_biz_probe = ("port_listening" in probe) or ("http_status" in probe)
    if not has_biz_probe:
        if exit_code is not None and exit_code != 0:
            return _verdict(
                "failed", "service.down",
                f"process exited nonzero (exit {exit_code}); no business probe configured",
                1.0, needs_attention=True,
            )
        if exit_code == 0:
            return _verdict(
                "finished", "service.exited_ok",
                "process exited 0 (no business probe configured)",
                1.0,
            )
        if pid_alive:
            return _verdict(
                "healthy", "service.alive_only",
                "process alive (liveness only; no business probe configured)",
                1.0,
            )
        return _verdict(
            "failed", "service.down",
            "process not alive (no business probe configured)",
            1.0, needs_attention=True,
        )

    # 端口被"别人"占着：先于一切其它分支判断（这是日志里重复启动误报的根源）
    if port_ok and owner is not None and not owned_by_me:
        owner_info = probe.get("port_owner_info")
        if http_ok:
            # 有别的健康实例在服务 → duplicate_start（info 级，不告警）
            return _verdict(
                "healthy", "service.foreign_listener",
                f"port is served by another healthy instance (pid {owner}); "
                "this start was refused/duplicated, not a failure",
                0.95, needs_attention=False,
                extra={"port_owner_pid": owner, "port_owner_info": owner_info},
            )
        # 端口被占但对方业务不通 → 真冲突，需要排查谁占了端口
        return _verdict(
            "failed", "service.port_conflict",
            f"port occupied by pid {owner} but its health endpoint is not ok",
            0.9, needs_attention=True,
            extra={"port_owner_pid": owner, "port_owner_info": owner_info},
        )

    # 自身健康
    if http_ok or (port_ok and owned_by_me):
        if exit_code is not None and exit_code != 0:
            return _verdict(
                "healthy", "service.exit_ignored",
                "health ok despite nonzero exit; exit code ignored for kind=service",
                1.0,
            )
        return _verdict(
            "healthy", "service.health_ok",
            "health endpoint ok; pid alive" if pid_alive else "health ok but pid probe unknown",
            1.0,
        )

    # 进程已退出且端口也没了
    if exit_code is not None and exit_code != 0:
        return _verdict(
            "failed", "service.down",
            "process exited nonzero and health endpoint unreachable",
            1.0, needs_attention=True,
        )

    # 进程还在但业务不通（假死 / 启动中）
    if pid_alive:
        return _verdict(
            "degraded", "service.unhealthy_alive",
            "process alive but health endpoint unreachable",
            0.9, needs_attention=True,
        )

    return _verdict(
        "failed", "service.down",
        "process not alive and health endpoint unreachable",
        1.0, needs_attention=True,
    )


def _timeout_verdict(kind: str, elapsed_sec: float, timeout_sec: float) -> dict:
    """总时长超时判定：运行 elapsed_sec 已超过 timeout_sec 但任务仍未退出。"""
    return _verdict(
        "timeout", f"{kind}.timeout",
        f"running {elapsed_sec:.0f}s exceeds timeout_sec {timeout_sec:.0f}s without exiting",
        0.95, needs_attention=True,
        extra={"elapsed_sec": round(float(elapsed_sec), 1),
               "timeout_sec": timeout_sec},
    )


def _judge_batch(probe: dict, exit_code: int | None, stall_sec: float,
                 elapsed_sec: float = 0.0, timeout_sec: float | None = None) -> dict:
    # 已退出
    if exit_code is not None:
        if exit_code == 0:
            # 产物校验
            expect = probe.get("expect_artifact_count")
            if expect is not None:
                count = probe.get("artifact_count", 0)
                if count < expect:
                    return _verdict(
                        "failed", "batch.artifact_missing",
                        f"exit 0 but artifact count {count} < expected {expect}",
                        1.0, needs_attention=True,
                    )
            return _verdict("finished", "batch.ok",
                            "exit 0 and artifact check passed", 1.0)
        return _verdict(
            "failed", "batch.exit_nonzero",
            f"exit code {exit_code}", 1.0, needs_attention=True,
        )

    # 未退出且超过总时长预算 → timeout（优先于 stalled：跑太久本身就是问题）
    if timeout_sec and timeout_sec > 0 and elapsed_sec > timeout_sec:
        return _timeout_verdict("batch", elapsed_sec, timeout_sec)

    # 未退出，判 stall（多信号 OR：全静止才算卡住）
    if _all_stalled(probe, stall_sec):
        return _verdict(
            "stalled", "batch.stalled",
            "all liveness signals idle beyond stall threshold",
            0.9, needs_attention=True,
        )
    return _verdict("running", "batch.running", "in progress", 1.0)


def _judge_watch(probe: dict, exit_code: int | None, stall_sec: float,
                 elapsed_sec: float = 0.0, timeout_sec: float | None = None) -> dict:
    if exit_code is not None:
        if exit_code == 0:
            return _verdict("finished", "watch.ok", "exit 0", 1.0)
        return _verdict("failed", "watch.exit_nonzero",
                        f"exit code {exit_code}", 1.0, needs_attention=True)

    # 总时长超时：超过 timeout_sec 仍未退出 → timeout（优先于心跳/卡住判定）
    if timeout_sec and timeout_sec > 0 and elapsed_sec > timeout_sec:
        return _timeout_verdict("watch", elapsed_sec, timeout_sec)

    # 心跳缺失优先
    hb = probe.get("heartbeat_age_sec")
    if hb is not None and hb >= 0:
        ttl = probe.get("heartbeat_ttl", stall_sec)
        if hb > ttl:
            return _verdict(
                "failed", "watch.heartbeat_lost",
                f"heartbeat stale {hb:.0f}s > ttl {ttl:.0f}s",
                1.0, needs_attention=True,
            )

    if _all_stalled(probe, stall_sec):
        return _verdict(
            "stalled", "watch.stalled",
            "all liveness signals idle beyond stall threshold",
            0.9, needs_attention=True,
        )
    # 进度在动但很慢（cpu 有动但无进度增量）→ 简化处理为 progressing
    return _verdict("healthy", "watch.progressing", "progressing", 1.0)


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #

def _all_stalled(probe: dict, stall_sec: float) -> bool:
    """多信号 OR 的 stall 判定：日志、stdout、cpu、心跳全静止才判 stalled。"""
    checks = []

    log_age = probe.get("log_age_sec")
    if log_age is not None and log_age >= 0:
        checks.append(log_age > stall_sec)

    delta = probe.get("stdout_delta")
    if delta is not None:
        checks.append(delta == 0)

    cpu_delta = probe.get("cpu_delta")
    if cpu_delta is not None:
        checks.append(cpu_delta == 0)

    hb = probe.get("heartbeat_age_sec")
    if hb is not None and hb >= 0:
        ttl = probe.get("heartbeat_ttl", stall_sec)
        checks.append(hb > ttl)

    if not checks:
        return False
    return all(checks)
