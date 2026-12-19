# -*- coding: utf-8 -*-
"""longwatch.inbox —— 会话内 LLM 干预信箱（文件队列，零依赖）。

流程：
    看护器判 stalled/failed
      → 把干预指令落成 <inbox>/<req_id>.req.json（阻塞等答复，最长 llm_timeout）
      → 会话里的云端 LLM（agent）看到请求（`longwatch inbox wait` 阻塞到它出现）
      → agent 给出决策：`longwatch inbox reply <req_id> --action ...`
      → 落 <inbox>/<req_id>.resp.json
      → 看护器读到答复，按现有 parse_decision 核验后执行 restart / wait / abort

人在会话里直接看到「请求 → 判断 → 处置」全过程；超时无答复则由规则策略兜底。
"""

from __future__ import annotations

import datetime
import json
import os
import re
import time

STATUS_PENDING = "pending"
STATUS_ANSWERED = "answered"
STATUS_EXPIRED = "expired"

_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def default_inbox_dir(home: str = "~/.longwatch") -> str:
    return os.path.join(os.path.expanduser(home), "inbox")


def _iso(ts: float | None = None) -> str:
    now = datetime.datetime.fromtimestamp(ts if ts is not None else time.time()).astimezone()
    return now.strftime("%Y-%m-%dT%H:%M:%S") + now.strftime("%z")[:3] + ":" + now.strftime("%z")[3:]


def _atomic_write_json(path: str, obj: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def req_path(inbox_dir: str, req_id: str) -> str:
    return os.path.join(inbox_dir, f"{req_id}.req.json")


def resp_path(inbox_dir: str, req_id: str) -> str:
    return os.path.join(inbox_dir, f"{req_id}.resp.json")


def make_req_id(job_id: str, ts: float | None = None) -> str:
    t = time.strftime("%Y%m%d-%H%M%S", time.localtime(ts if ts is not None else time.time()))
    return f"req-{t}-{_SAFE.sub('-', str(job_id))[:40]}"


def write_request(inbox_dir: str, *, job_id: str, kind: str = "", state: str = "",
                  rule: str = "", system: str = "", prompt: str = "",
                  allowed_actions=(), timeout_sec: float = 300.0,
                  extra: dict | None = None) -> dict:
    """写入一条干预请求，返回请求 dict（含 req_id / expires_at）。"""
    now = time.time()
    req_id = make_req_id(job_id, now)
    # 同一秒同 job 重复 → 加后缀避免覆盖
    i = 1
    while os.path.exists(req_path(inbox_dir, req_id)):
        i += 1
        req_id = f"{req_id}-{i}"
    req = {
        "req_id": req_id,
        "job_id": job_id,
        "kind": kind,
        "state": state,
        "rule": rule,
        "created_ts": now,
        "created_at": _iso(now),
        "expires_at": now + float(timeout_sec),
        "timeout_sec": float(timeout_sec),
        "allowed_actions": list(allowed_actions),
        "system": system,
        "prompt": prompt,
    }
    if extra:
        req.update(extra)
    _atomic_write_json(req_path(inbox_dir, req_id), req)
    return req


def read_req_file(path: str) -> dict | None:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def read_response(inbox_dir: str, req_id: str) -> dict | None:
    return read_req_file(resp_path(inbox_dir, req_id))


def status_of(req: dict, inbox_dir: str, now: float | None = None) -> str:
    now = time.time() if now is None else now
    resp = read_response(inbox_dir, req.get("req_id", ""))
    if resp is not None:
        return STATUS_ANSWERED
    if now >= float(req.get("expires_at") or 0):
        return STATUS_EXPIRED
    return STATUS_PENDING


def list_requests(inbox_dir: str, now: float | None = None) -> list[dict]:
    """列出信箱里所有请求（新→旧），附带 status / action。"""
    if not os.path.isdir(inbox_dir):
        return []
    now = time.time() if now is None else now
    out = []
    for name in os.listdir(inbox_dir):
        if not name.endswith(".req.json"):
            continue
        req = read_req_file(os.path.join(inbox_dir, name))
        if not req:
            continue
        st = status_of(req, inbox_dir, now)
        resp = read_response(inbox_dir, req.get("req_id", "")) or {}
        req["_status"] = st
        req["_action"] = resp.get("action")
        req["_response"] = resp or None
        out.append(req)
    out.sort(key=lambda r: float(r.get("created_ts") or 0), reverse=True)
    return out


def pending_requests(inbox_dir: str, now: float | None = None) -> list[dict]:
    reqs = [r for r in list_requests(inbox_dir, now) if r["_status"] == STATUS_PENDING]
    reqs.sort(key=lambda r: float(r.get("created_ts") or 0))
    return reqs


def get_request(inbox_dir: str, req_id: str) -> dict | None:
    req = read_req_file(req_path(inbox_dir, req_id))
    if req is not None:
        req["_status"] = status_of(req, inbox_dir)
        req["_response"] = read_response(inbox_dir, req_id)
    return req


def write_response(inbox_dir: str, req_id: str, decision: dict, *,
                   by: str = "session-llm", force: bool = False) -> dict:
    """写入对某条请求的决策。已答复且非 force → 抛 RuntimeError。"""
    req_p = req_path(inbox_dir, req_id)
    if not os.path.isfile(req_p):
        raise FileNotFoundError(f"no such request: {req_id}")
    if os.path.isfile(resp_path(inbox_dir, req_id)) and not force:
        raise RuntimeError(f"request already answered: {req_id}")
    resp = {
        "req_id": req_id,
        "action": decision.get("action"),
        "confidence": decision.get("confidence", 0.0),
        "diagnosis": decision.get("diagnosis", ""),
        "reason": decision.get("reason", ""),
        "evidence": list(decision.get("evidence") or []),
        "by": by,
        "ts": time.time(),
        "answered_at": _iso(),
    }
    _atomic_write_json(resp_path(inbox_dir, req_id), resp)
    return resp


def wait_response(inbox_dir: str, req_id: str, timeout: float = 300.0,
                  poll: float = 0.2) -> str:
    """阻塞等待答复文件出现，返回其 JSON 文本（交给 llm.parse_decision 核验）。"""
    p = resp_path(inbox_dir, req_id)
    deadline = time.time() + float(timeout)
    while True:
        if os.path.isfile(p):
            # 等原子替换完成再读（.tmp 不会以 .resp.json 结尾，不会读到半截）
            with open(p, "r", encoding="utf-8") as f:
                return f.read()
        if time.time() >= deadline:
            raise TimeoutError(
                f"inbox request {req_id} not answered within {timeout}s")
        time.sleep(poll)


def wait_for_request(inbox_dir: str, timeout: float = 0.0, poll: float = 1.0,
                     ignore: set[str] | None = None) -> dict | None:
    """阻塞直到出现一条未答复未过期的请求；timeout<=0 表示一直等。"""
    ignore = ignore or set()
    deadline = None if timeout <= 0 else time.time() + float(timeout)
    while True:
        for r in pending_requests(inbox_dir):
            if r.get("req_id") not in ignore:
                return r
        if deadline is not None and time.time() >= deadline:
            return None
        time.sleep(poll)
