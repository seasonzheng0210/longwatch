# -*- coding: utf-8 -*-
"""longwatch.rounds —— 巡检循环（一轮"查房"）。

职责：以固定间隔采集体征 → 归一化日志 → 分诊 → 写状态文件 + 事件流。
看护器本身不放 LLM，只在判定为需要关注时通过 notify 发出事件。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time

from . import daemon
from . import fingerprint as fp
from . import triage
from . import vitals


# --------------------------------------------------------------------------- #
# 文件读写
# --------------------------------------------------------------------------- #

def _atomic_write(path: str, data: str) -> None:
    """原子写：先写临时文件再替换，避免读到半截状态。

    目录被外部删掉（如人工 `prune` / 清理 job）时重建后重试一次；仍失败就
    静默跳过——看护器是常驻进程，不该因为写不了状态文件就整体崩溃（实测
    踩过：job 目录被移走，看护器在 tick 里抛 FileNotFoundError 直接死掉，
    连带失去所有自动复活能力）。
    """
    tmp = path + ".tmp"
    for attempt in (1, 2):
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(data)
            os.replace(tmp, path)
            return
        except FileNotFoundError:
            if attempt == 2:
                return
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
            except OSError:
                return
        except OSError:
            return


def _ts_ms() -> str:
    """跨平台毫秒时间戳（Windows strftime 不支持 %f / %z）。"""
    import datetime
    now = datetime.datetime.now().astimezone()
    off = now.strftime("%z")
    return now.strftime("%Y-%m-%dT%H:%M:%S") + f".{now.microsecond // 1000:03d}" + off


def _resolve_exit_code(pid: int) -> int | None:
    """进程退出后尽力取退出码：优先 Popen 句柄，再 OS 层。"""
    code = daemon.child_exit_code(pid)
    if code is not None:
        return code
    return vitals.pid_exit_code(pid)


def _append_event(events_path: str, event: dict) -> None:
    with open(events_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")


# --------------------------------------------------------------------------- #
# Job 状态封装
# --------------------------------------------------------------------------- #

class Job:
    """一个被看护任务的运行时状态。"""

    def __init__(self, spec: dict, home: str):
        self.spec = spec
        self.home = home
        self.job_id = spec["job_id"]
        self.kind = spec["kind"]
        self.dir = os.path.join(home, "jobs", self.job_id)
        os.makedirs(self.dir, exist_ok=True)

        self.status_path = os.path.join(self.dir, "status.json")
        self.events_path = os.path.join(self.dir, "events.jsonl")
        self.fp_path = os.path.join(self.dir, "fingerprints.json")
        self.spec_path = os.path.join(self.dir, "spec.json")

        # 持久化 spec（写侧工具 job_act 的 restart 等动作需要 argv/cwd）
        _atomic_write(self.spec_path, json.dumps(
            self.spec, ensure_ascii=False, indent=2))

        self.exit_code: int | None = None
        self.state = "starting"
        self.started_at = spec.get("started_at", time.time())
        self.seq = 0
        self.last_stdout = 0
        self.last_cpu = 0.0
        self.fingerprinter = fp.Fingerprinter()

    # ---- 采集一次 ----
    def tick(self) -> dict:
        """执行一轮巡检，返回 status 字典。"""
        probe = vitals.sample(self.spec, self.last_stdout, self.last_cpu)
        # 更新活性游标
        if "stdout_delta" in probe:
            self.last_stdout = probe.get("stdout_bytes", self.last_stdout)
        if "cpu_delta" in probe:
            self.last_cpu = probe.get("cpu_time", self.last_cpu)

        elapsed = time.time() - self.started_at
        thresholds = self.spec.get("thresholds", {})

        # 摄入新增日志
        self._ingest_logs()

        # 更新退出码：进程退出后锁定终态退出码，供 batch 判 finished / failed。
        # 这是 --expect-artifact 的 artifact_missing 分支能触发的前提——
        # 否则 batch 跑完后 exit_code 恒为 None，只会判 running/stalled。
        pid = self.spec.get("probes", {}).get("pid")
        if pid is not None and probe.get("pid_alive") is False \
                and self.exit_code is None:
            code = _resolve_exit_code(pid)
            if code is not None:
                self.exit_code = code

        has_unknown = self.fingerprinter.unknown > 0
        verdict = triage.judge(
            self.kind, probe, self.exit_code, thresholds, elapsed,
            has_unknown_fingerprint=has_unknown,
        )

        new_state = verdict["state"]
        changed = new_state != self.state
        prev = self.state
        self.state = new_state

        status = {
            "job_id": self.job_id,
            "kind": self.kind,
            "state": self.state,
            "elapsed_ms": int(elapsed * 1000),
            "last_tick": _ts_ms(),
            "probes": probe,
            "exit_code": self.exit_code,
            "signals": {
                "suppressed_lines": self.fingerprinter.suppressed,
                "unknown_fingerprints": self.fingerprinter.unknown,
            },
            "verdict": verdict,
            "needs_attention": verdict.get("needs_attention", False),
        }

        _atomic_write(self.status_path, json.dumps(status, ensure_ascii=False, indent=2))

        if changed:
            self.seq += 1
            _append_event(self.events_path, {
                "ts": _ts_ms(),
                "seq": self.seq,
                "from": prev,
                "to": new_state,
                "by": verdict["by"],
                "rule": verdict["rule"],
            })

        # 持久化指纹摘要
        _atomic_write(self.fp_path, json.dumps(
            self.fingerprinter.summary(), ensure_ascii=False, indent=2))

        return status

    def _ingest_logs(self) -> None:
        """增量读取 stdout/stderr 日志文件，交给指纹器。

        简化实现：对较小的日志文件全量重放（M1 可接受），
        通过 Fingerprinter 的计数去重不影响最终折叠结果。
        """
        for key in ("stdout", "stderr"):
            path = self.spec.get("probes", {}).get(key)
            if not path or not os.path.isfile(path):
                continue
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        self.fingerprinter.ingest(line)
            except OSError:
                continue


# --------------------------------------------------------------------------- #
# 启动与看护循环
# --------------------------------------------------------------------------- #

def start(spec: dict, home: str, poll_sec: float = 2.0,
          run_forever: bool = False, exit_on_terminal: bool = True,
          poll_cb=None) -> Job:
    """启动被看护进程并进入巡检循环。

    返回 Job；若 run_forever=False 且 exit_on_terminal=True，
    会在到达终态（finished/failed/stalled/degraded）后返回。

    poll_cb(job, status) 可选，每轮回调，供测试注入观察点。
    """
    home = os.path.expanduser(home)
    job = Job(spec, home)

    # 拉取实时退出码（外部已启进程：探测 pid；自身启动：由 caller 提供）
    pid = spec.get("probes", {}).get("pid")
    if pid is not None:
        if vitals.pid_alive(pid):
            job.exit_code = None
        else:
            code = _resolve_exit_code(pid)
            job.exit_code = code if code is not None else 1

    # 确定终态：到达后即可返回（healthy 对 service/watch 是成功终态）
    _terminal = ("finished", "failed", "stalled", "degraded", "healthy", "timeout")

    while True:
        status = job.tick()
        if poll_cb:
            poll_cb(job, status)

        if exit_on_terminal and status["state"] in _terminal:
            break
        # run 模式（非 forever）须持续等到确定结果（batch 等跑完、service 等健康），
        # 而非只跑一轮；「单次检查」用 run_forever=False + exit_on_terminal=False 表达。
        if not run_forever and not exit_on_terminal:
            break
        time.sleep(poll_sec)

    return job


def watchdog(spec: dict, home: str, poll_sec: float = 5.0,
             max_restarts: int = 3, backoff_sec: float = 10.0,
             allowed_actions: tuple[str, ...] = ("restart",),
             log_cb=None, tick_cb=None, max_ticks: int | None = None,
             llm_provider=None, llm_max_waits: int = 2) -> Job:
    """常驻看护 + 自动复活（吸收 watchdog.py 的能力）。

    与 start 的区别：start 到终态即返回（只观察），watchdog 在服务判
    failed / degraded 时自动按 spec.argv 重启并验证，直到恢复 healthy 或
    超过 max_restarts 上限。

    设计原则（呼应设计文档）：
        - 退避与重试上限由平台参数决定，不由模型决定
        - 重启后必须验证（服务探 health 端点，batch 探 pid 存活），
          验证不过不假装成功
        - 只有白名单内的动作才自动执行（默认仅 restart）

    log_cb(msg: str) 可选，供 CLI / 测试观察每次动作。
    tick_cb(job, status) 可选，每轮巡检后回调（对齐 start 的 poll_cb），
        供 --verbose 打印逐轮状态。
    max_ticks 可选，跑满 N 轮后返回（默认 None = 常驻，仅测试用）。
    """
    home = os.path.expanduser(home)
    job = Job(spec, home)
    pid = spec.get("probes", {}).get("pid")
    if pid is not None:
        if vitals.pid_alive(pid):
            job.exit_code = None
        else:
            code = _resolve_exit_code(pid)
            job.exit_code = code if code is not None else 1

    restarts = 0
    ticks = 0
    llm_waits = 0
    timeout_waits = 0   # 超时场景下 LLM 回 wait（延长预算）的累计次数（跨 episode 不重置）
    escalated_rule = None   # 本轮异常 episode 是否已把指令发给过 LLM（恢复后清零）
    llm_episode_action = None  # 本轮 episode LLM 给出的动作（wait/abort/restart/...）
    # 自动发现的 job 无原始 argv，标 restartable=False —— 不尝试重启（必失败）
    restartable = spec.get("restartable", True)
    while True:
        status = job.tick()
        ticks += 1
        if tick_cb:
            tick_cb(job, status)

        # 需要关注且可自动处理（failed/degraded，且还有重启额度）
        needs = status.get("needs_attention", False)
        rule = (status.get("verdict") or {}).get("rule", "")

        if not needs:
            # 健康了：若刚经历重启，重置计数（长期稳定后允许再次自动恢复）
            if restarts and status["state"] == "healthy":
                _log(log_cb, f"[watchdog] 恢复 healthy（累计重启 {restarts} 次）")
                restarts = 0
            escalated_rule = None
            llm_episode_action = None
            llm_waits = 0

        # 任务已正常结束（exit 0）→ 看护目的达成，停止常驻（否则 finished 后空转刷状态）
        if status.get("state") == "finished":
            _log(log_cb, "[watchdog] 任务已正常结束（exit 0），停止看护")
            break

        # ---- LLM 干预：把任务现场作为「指令」发给 LLM，由它给出 action ----
        if needs and llm_provider is not None and escalated_rule != rule:
            escalated_rule = rule
            esc = _escalate_to_llm(job, status, spec, restarts, max_restarts,
                                   allowed_actions, llm_provider)
            decision = esc.get("decision") or {}
            llm_episode_action = decision.get("action")
            if esc.get("error"):
                _log(log_cb, f"[watchdog] 指令发往 LLM 失败：{esc['error']}，回落规则策略")
            elif decision.get("degraded"):
                _log(log_cb, f"[watchdog] LLM 决策降级（{decision.get('reason')}），回落规则策略")
            else:
                _log(log_cb, f"[watchdog] LLM 干预决策: action={llm_episode_action} "
                             f"confidence={decision.get('confidence')} "
                             f"diagnosis={decision.get('diagnosis')!r}")
            _record_llm_event(job, status, esc)

        if needs and llm_provider is not None:
            if llm_episode_action == "abort":
                _log(log_cb, "[watchdog] LLM 判定转人工（abort），停止看护")
                break
            if llm_episode_action == "wait":
                if rule.endswith(".timeout"):
                    # 超时场景的 wait = 把时长预算再延长一个等长窗口，给任务跑完的机会；
                    # 延长次数有上限（timeout_waits ≤ llm_max_waits），用尽后落回 restart 兜底。
                    if timeout_waits < llm_max_waits:
                        timeout_waits += 1
                        llm_waits += 1
                        td = spec.setdefault("thresholds", {})
                        cur = float(td.get("timeout_sec") or 0)
                        elapsed_sec = float(status.get("elapsed_ms") or 0) / 1000.0
                        td["timeout_sec"] = round(elapsed_sec + cur, 1)
                        try:
                            _atomic_write(job.spec_path, json.dumps(
                                spec, ensure_ascii=False, indent=2))
                        except OSError:
                            pass
                        escalated_rule = None   # 延长后若再次超时，仍可再询问 LLM
                        _log(log_cb, f"[watchdog] LLM 判定 wait：超时预算延长至 "
                                     f"{td['timeout_sec']:.0f}s（已运行 {elapsed_sec:.0f}s），继续观察")
                        if max_ticks is not None and ticks >= max_ticks:
                            break
                        time.sleep(poll_sec)
                        continue
                elif llm_waits < llm_max_waits:
                    llm_waits += 1
                    if max_ticks is not None and ticks >= max_ticks:
                        break
                    time.sleep(poll_sec)
                    continue

        if needs and restartable and restarts < max_restarts:
            restarts += 1
            action = _pick_restart_action(spec, status, allowed_actions)
            if action is None:
                _log(log_cb, f"[watchdog] 无可自动执行的恢复动作（allowed={allowed_actions}）")
                break
            _log(log_cb, f"[watchdog] #{restarts} 触发 {action} "
                         f"(state={status['state']}, rule={status['verdict'].get('rule')})")

            new_pid = _do_restart(spec, action, home=home)
            if new_pid is not None:
                spec.setdefault("probes", {})["pid"] = new_pid
                job.spec = spec
                job.exit_code = None
                # 重启后重新计时：总时长预算针对的是"本次尝试"，不把前一次跑的秒数算进来；
                # 同时清空本 episode 的 LLM 升级标记，新一次尝试若再超时会再次询问 LLM。
                job.started_at = time.time()
                escalated_rule = None
                llm_episode_action = None
                llm_waits = 0
                _log(log_cb, f"[watchdog] 已重启 pid={new_pid}，等待验证 ...")
                # 给新进程一个 grace 窗口再验证
                _verify_restart(spec, log_cb)
            else:
                _log(log_cb, f"[watchdog] {action} 未能拿到新 pid，停止")
                break

            # 重试退避（平台参数）
            time.sleep(backoff_sec)
            continue

        if max_ticks is not None and ticks >= max_ticks:
            break

        time.sleep(poll_sec)

    return job


# --------------------------------------------------------------------------- #
# LLM 干预（看护器 → 指令 → LLM → 动作）
# --------------------------------------------------------------------------- #

def _read_stdout_tail(spec: dict, n: int = 12) -> list[str]:
    """读被看护进程 stdout 的最后 n 行（供 LLM 作为证据引用）。"""
    path = (spec.get("probes") or {}).get("stdout")
    if not path or not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return [ln.rstrip("\r\n") for ln in f.readlines()[-n:]]
    except OSError:
        return []


def _escalate_to_llm(job: Job, status: dict, spec: dict, restarts_done: int,
                     max_restarts: int, allowed_actions, provider) -> dict:
    """把任务现场压成指令发给 LLM，并把 prompt/response 落盘到 job 目录 ./llm/。"""
    from . import llm as llm_mod
    verdict = status.get("verdict") or {}
    res = llm_mod.intervene(
        job_id=job.job_id, kind=job.kind, state=status.get("state", ""),
        rule=verdict.get("rule", ""), probe=status.get("probes", {}),
        thresholds=spec.get("thresholds", {}),
        restarts_done=restarts_done, max_restarts=max_restarts,
        allowed_actions=tuple(allowed_actions),
        spec_summary=" ".join(spec.get("argv") or []),
        stdout_tail=_read_stdout_tail(spec),
        provider=provider,
        elapsed_sec=float(status.get("elapsed_ms") or 0) / 1000.0,
    )
    try:
        d = os.path.join(job.dir, "llm")
        os.makedirs(d, exist_ok=True)
        ts = time.strftime("%Y%m%d-%H%M%S")
        with open(os.path.join(d, f"{ts}-prompt.txt"), "w", encoding="utf-8") as f:
            f.write("[SYSTEM]\n" + llm_mod._INTERVENE_SYSTEM + "\n\n[USER]\n"
                    + res.get("prompt", ""))
        with open(os.path.join(d, f"{ts}-response.txt"), "w", encoding="utf-8") as f:
            f.write(res.get("raw", ""))
        res["saved_ts"] = ts
    except OSError:
        pass
    return res


def _record_llm_event(job: Job, status: dict, esc: dict) -> None:
    """把 LLM 干预决策写入 events.jsonl（沿用 seq 递增，供报告/审计读取）。"""
    decision = esc.get("decision") or {}
    job.seq += 1
    try:
        _append_event(job.events_path, {
            "ts": _ts_ms(),
            "seq": job.seq,
            "type": "llm.intervene",
            "from": status.get("state", ""),
            "to": status.get("state", ""),
            "by": "llm",
            "rule": (status.get("verdict") or {}).get("rule", ""),
            "llm": {
                "provider": esc.get("provider"),
                "action": decision.get("action"),
                "confidence": decision.get("confidence"),
                "diagnosis": decision.get("diagnosis"),
                "reason": decision.get("reason"),
                "evidence": decision.get("evidence"),
                "degraded": bool(decision.get("degraded")),
                "raw": (esc.get("raw") or "")[:2000],
                "saved_ts": esc.get("saved_ts"),
            },
        })
    except OSError:
        pass


def _log(log_cb, msg: str) -> None:
    if log_cb:
        log_cb(msg)
    else:
        print(msg, flush=True)


def _pick_restart_action(spec: dict, status: dict, allowed: tuple[str, ...]) -> str | None:
    """根据场景选动作：端口被占用且对方健康 → 不重启（那是别人在正常服务）。"""
    rule = status.get("verdict", {}).get("rule", "")
    if rule == "service.foreign_listener":
        # 端口被别的健康实例占着 → 不是故障，不该杀不该重启
        return None
    if "restart" in allowed:
        return "restart"
    return None


def _do_restart(spec: dict, action: str, home: str | None = None) -> int | None:
    """执行重启动作，返回新 pid；失败返回 None。"""
    from . import act
    ctx = {
        "pid": spec.get("probes", {}).get("pid"),
        "argv": spec.get("argv"),
        "cwd": spec.get("cwd"),
        "port_owner_pid": spec.get("probes", {}).get("port_owner_pid"),
        "port": spec.get("probes", {}).get("port"),
        # 重启日志必须落盘：DEVNULL 会让「重启后仍不健康」变成无法诊断的黑盒。
        "log_dir": os.path.join(os.path.expanduser(home), "logs") if home else None,
    }
    if action == "restart":
        result = act._t1_restart(ctx)
    elif action == "kill_foreign_listener":
        result = act._t1_kill_foreign(ctx)
    else:
        return None
    new_pid = result.get("pid")
    # 重启后的新进程把输出写进新的 restart 日志；stdout 探针若仍指向旧日志（已冻结），
    # 会把刚拉起来的新实例误判成 stalled 并继续重启。这里把探针切到新日志。
    new_log = ctx.get("spawned_log_path")
    if new_pid and new_log:
        probes = spec.setdefault("probes", {})
        if probes.get("stdout"):
            probes["stdout"] = new_log
            probes["log_mtime"] = new_log
    return new_pid


def _verify_restart(spec: dict, log_cb=None) -> bool:
    """重启后验证：连续 probe 健康才算成功。"""
    probes = spec.get("probes", {})
    kind = spec.get("kind", "batch")
    health_url = probes.get("health_url")
    port = probes.get("port")

    for attempt in range(5):
        time.sleep(2.0)
        if kind == "service":
            ok = False
            if health_url:
                code = vitals.http_health(health_url)
                ok = 200 <= code < 400
                _log(log_cb, f"[watchdog] 验证 #{attempt + 1}: health_url={health_url} -> code={code}")
            elif port is not None:
                ok = bool(vitals.port_listening(int(port)))
                _log(log_cb, f"[watchdog] 验证 #{attempt + 1}: port={port} listening={ok}")
        else:
            pid = probes.get("pid")
            ok = bool(vitals.pid_alive(pid)) if pid is not None else True
        if ok:
            _log(log_cb, f"[watchdog] 验证通过（第 {attempt + 1} 次）")
            return True
    _log(log_cb, "[watchdog] 验证失败：重启后仍不健康")
    return False


def read_log_tail(job_dir: str, spec: dict, n: int = 50) -> dict:
    """读 job 的 stdout/stderr 尾部 N 行 + 归一化摘要（fingerprints.json）。

    供 CLI `tail` 与 MCP `job_logs` 共用，单一实现避免两处逻辑漂移。
    返回：
        {"job_id", "stdout_tail": [...], "stderr_tail": [...],
         "fingerprints": {...} | None,
         "log_paths": {"stdout": path|None, "stderr": path|None}}
    """
    probes = spec.get("probes", {})
    out = {
        "job_id": spec.get("job_id"),
        "stdout_tail": [],
        "stderr_tail": [],
        "fingerprints": None,
        "log_paths": {"stdout": probes.get("stdout"), "stderr": probes.get("stderr")},
    }

    for key, dst in (("stdout", "stdout_tail"), ("stderr", "stderr_tail")):
        path = probes.get(key)
        if not path or not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                lines = f.readlines()
            out[dst] = [ln.rstrip("\n").rstrip("\r") for ln in lines[-n:]]
        except OSError:
            continue

    fp_path = os.path.join(job_dir, "fingerprints.json")
    if os.path.isfile(fp_path):
        try:
            with open(fp_path, encoding="utf-8") as f:
                out["fingerprints"] = json.load(f)
        except (OSError, json.JSONDecodeError):
            pass

    return out


def prune(home: str, older_than_days: float = 7.0) -> int:
    """清理过期任务目录，返回清理数量。"""
    jobs_dir = os.path.join(os.path.expanduser(home), "jobs")
    if not os.path.isdir(jobs_dir):
        return 0
    cutoff = time.time() - older_than_days * 86400
    removed = 0
    for name in os.listdir(jobs_dir):
        d = os.path.join(jobs_dir, name)
        try:
            if os.path.getmtime(d) < cutoff:
                shutil.rmtree(d, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    return removed
