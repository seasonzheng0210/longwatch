# -*- coding: utf-8 -*-
"""longwatch.llm —— LLM 兜底（严格受限、可插拔、默认关闭）。

设计约束（见设计文档 §8.3）：
    1. 只在 state ∈ {failed, stalled} 且存在 unknown 指纹，或规则 confidence<0.7，
       或用户显式 explain 时才调用
    2. 输入严格限制：归一化后的指纹 + 探针快照 + 尾部日志 ≤ 1KB 量级
    3. 输出必须结构化且带 evidence，evidence 对不上原始日志 → 降级 unknown
    4. 无 evidence 的输出一律降级 unknown，转人工

本模块默认不连任何真实 provider（内核零依赖）。provider 通过 register_provider
注入一个 call(messages) -> str 的可调用；不注入则 explain 返回降级结果。
"""

from __future__ import annotations

from . import fingerprint as fp

_PROVIDERS: dict[str, callable] = {}


def register_provider(name: str, fn: callable) -> None:
    """注册一个 LLM provider。

    fn 签名为 fn(messages: list[dict]) -> str，返回模型原文输出。
    这样不把任何 SDK 依赖写死进内核。
    """
    _PROVIDERS[name] = fn


def _default_explain(kind: str, state: str, fingerprints: list, probe: dict) -> dict:
    """无 provider 时的降级输出：只做确定性归类，不编造诊断。"""
    return {
        "diagnosis": None,
        "category": "unknown",
        "confidence": 0.0,
        "evidence": [],
        "suggested_action": None,
        "degraded": True,
        "note": "no LLM provider registered; cannot infer beyond deterministic rules",
    }


def build_prompt(kind: str, state: str, probe: dict,
                 fp_summary: dict, last_stdout: list[str],
                 spec_summary: str) -> str:
    """构造给模型的输入，严格限制在 ~1KB 量级。"""
    parts = [
        f"kind: {kind}",
        f"state: {state}",
        f"probe: {_compact(probe)}",
    ]
    uk = fp_summary.get("unknown_fingerprints", [])[:3]
    if uk:
        parts.append("unknown fingerprints:")
        for r in uk:
            parts.append(f"  [{r['count']}x] {r['pattern'][:100]}")
    if last_stdout:
        parts.append("tail stdout:")
        for ln in last_stdout[:10]:
            parts.append(f"  {ln[:120]}")
    parts.append(f"task: {spec_summary}")
    return "\n".join(parts)


def _compact(probe: dict, max_len: int = 200) -> str:
    s = str(probe)
    return s[:max_len]


def explain(kind: str, state: str, probe: dict, fp_summary: dict,
            last_stdout: list[str], spec_summary: str,
            provider: str | None = None) -> dict:
    """执行一次 LLM 归因。

    provider: 若为 None，用第一个已注册的；没有注册则降级。
    返回结构化 dict，含 diagnosis / category / confidence / evidence /
    suggested_action / degraded 字段。
    """
    name = provider or (next(iter(_PROVIDERS)) if _PROVIDERS else None)
    if name is None:
        return _default_explain(kind, state, fp_summary.get("unknown_fingerprints", []), probe)

    prompt = build_prompt(kind, state, probe, fp_summary, last_stdout, spec_summary)
    messages = [
        {"role": "system", "content": _SYSTEM},
        {"role": "user", "content": prompt},
    ]
    raw = _PROVIDERS[name](messages)
    return _parse(raw, fp_summary)


_SYSTEM = (
    "你是后台长任务排障助手。基于给定的探针快照与归一化日志指纹，"
    "给出诊断。必须输出 JSON，字段：diagnosis(一句话)、category(类别)、"
    "confidence(0~1)、evidence(数组，每项含 source 与 line，必须能在给定输入里找到)、"
    "suggested_action(含 tier/action/args 或 null)。"
    "若证据不足，confidence 设 0.2 以下并标注。禁止编造输入里不存在的内容。"
)


def _parse(raw: str, fp_summary: dict) -> dict:
    """解析模型输出并做证据核验。核验不过降级 unknown。"""
    import json
    import re
    # 提取 JSON（模型可能包在 ``` 里）
    m = re.search(r"\{.*\}", raw, re.DOTALL)
    if not m:
        return _degrade("unparseable output")
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return _degrade("invalid json")

    evidence = data.get("evidence", [])
    # 证据核验：每项 evidence 的 line 必须能在原始指纹样本里找到
    all_samples = " ".join(
        s for r in fp_summary.get("unknown_fingerprints", []) for s in r.get("samples", [])
    ) + " ".join(
        s for r in fp_summary.get("named_fingerprints", []) for s in r.get("samples", [])
    )
    if evidence:
        matched = any(e.get("line", "")[:40] in all_samples for e in evidence)
        if not matched:
            return _degrade("evidence not found in source logs")

    data["degraded"] = False
    return data


def _degrade(reason: str) -> dict:
    return {
        "diagnosis": None,
        "category": "unknown",
        "confidence": 0.0,
        "evidence": [],
        "suggested_action": None,
        "degraded": True,
        "note": f"degraded to unknown: {reason}",
    }


# --------------------------------------------------------------------------- #
# HTTP provider（OpenAI 兼容 /v1/chat/completions，仅标准库、绕开系统代理）
# --------------------------------------------------------------------------- #

def make_http_provider(base_url: str, *, model: str | None = None,
                       api_key: str | None = None, timeout: float = 120.0,
                       max_tokens: int = 600, temperature: float = 0.1):
    """返回 provider 可调用 fn(messages) -> str。

    base_url 可传 http://127.0.0.1:8080 或 .../v1，自动补全为
    /v1/chat/completions。本地回环显式绕开系统代理（企业代理会拦 127.0.0.1）。
    """
    url = str(base_url).rstrip("/")
    if not url.endswith("/chat/completions"):
        url = url + ("/chat/completions" if url.endswith("/v1")
                     else "/v1/chat/completions")

    def call(messages: list[dict]) -> str:
        import json
        import urllib.request
        body = {
            "messages": messages,
            "max_tokens": int(max_tokens),
            "temperature": float(temperature),
            "stream": False,
        }
        if model:
            body["model"] = model
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(
            url, data=json.dumps(body).encode("utf-8"),
            headers=headers, method="POST")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=float(timeout)) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        choices = data.get("choices") or []
        if not choices:
            raise ValueError("llm response has no choices")
        content = (choices[0].get("message") or {}).get("content")
        if isinstance(content, list):  # 部分实现按 content parts 返回
            content = "".join(p.get("text", "") for p in content
                              if isinstance(p, dict))
        return content or ""

    return call


def make_inbox_provider(inbox_dir: str, *, timeout: float = 300.0,
                        poll: float = 0.2):
    """会话内 LLM 干预 provider：把指令写成信箱请求，阻塞等答复文件。

    与 make_http_provider 的区别是「谁来决策」：这里不是本地 HTTP 模型，
    而是当前会话里的云端 LLM（agent）——它读请求、写决策，人在会话里直接
    看到干预过程。超时无答复 → 抛 TimeoutError → intervene 降级 → 规则兜底。
    """
    def call(messages: list[dict]) -> str:
        from . import inbox as inbox_mod
        system = next((m.get("content") or "" for m in messages
                       if m.get("role") == "system"), "")
        prompt = next((m.get("content") or "" for m in reversed(messages)
                       if m.get("role") == "user"), "")
        meta = parse_prompt_meta(prompt)
        req = inbox_mod.write_request(
            inbox_dir,
            job_id=meta.get("job_id") or "unknown",
            kind=meta.get("kind", ""), state=meta.get("state", ""),
            rule=meta.get("rule", ""), system=system, prompt=prompt,
            allowed_actions=meta.get("allowed_actions") or (),
            timeout_sec=timeout,
        )
        return inbox_mod.wait_response(inbox_dir, req["req_id"],
                                       timeout=timeout, poll=poll)

    call.__name__ = "inbox"
    return call


def parse_prompt_meta(prompt: str) -> dict:
    """从 [JOB] / [ALLOWED_ACTIONS] 行取出 job 元数据（供信箱请求带上下文）。"""
    import re
    meta: dict = {}
    m = re.search(r"\[JOB\]\s*id=(\S+)\s+kind=(\S+)\s+state=(\S+)\s+rule=(\S+)",
                  prompt or "")
    if m:
        meta.update(job_id=m.group(1), kind=m.group(2), state=m.group(3),
                    rule=m.group(4))
    m2 = re.search(r"\[ALLOWED_ACTIONS\]\s*(.*)", prompt or "")
    if m2:
        meta["allowed_actions"] = [x.strip() for x in m2.group(1).split(",")
                                   if x.strip()]
    return meta


# --------------------------------------------------------------------------- #
# 干预决策：看护器 stalled/failed 时把现场压成「指令」交给 LLM，由它选动作
# --------------------------------------------------------------------------- #

_INTERVENE_SYSTEM = (
    "你是后台长任务看护器 longwatch 的干预决策助手。看护器检测到任务异常，"
    "把现场交给你决定如何干预。注意两种触发语义："
    "① state=stalled 表示看护器已确认任务连续超过 stall_sec 秒没有任何活性信号"
    "（进程还活着，但输出/日志/CPU 全静止），不是刚开始观察；"
    "② state=timeout 表示任务已经运行超过 [THRESHOLDS] 里的 timeout_sec（[ELAPSED] 给出已运行秒数）"
    "仍未退出——任务可能仍在正常输出，只是超出了时长预算；此时 wait 会把时长预算再延长一个"
    " timeout_sec 窗口继续观察，restart 会重启并重新计时，abort 停止看护转人工。"
    "restart 是看护器允许执行的动作（重启进程并验证）；wait 只意味着再观望，次数有限。"
    "只输出一个 JSON 对象（不要 markdown 代码块、不要多余解释），字段：\n"
    '  "diagnosis": 一句话诊断（中文）\n'
    '  "confidence": 0~1 的数字\n'
    '  "evidence": 数组，每项必须是 [STDOUT_TAIL] 里原样出现的一行文本（没有就给 []）\n'
    '  "action": 必须从 [ALLOWED_ACTIONS] 里选一个；另外可用 "wait"（先继续观察）、'
    '"abort"（停止看护转人工）\n'
    '  "reason": 一句话说明为什么选这个动作'
)


def build_intervention_prompt(job_id: str, kind: str, state: str, rule: str,
                              probe: dict, thresholds: dict,
                              restarts_done: int, max_restarts: int,
                              allowed_actions, spec_summary: str,
                              stdout_tail: list[str],
                              elapsed_sec: float | None = None) -> str:
    """把任务现场压成一小段给 LLM 的干预指令（~1KB 量级）。"""
    import json
    acts = ", ".join(list(allowed_actions) + ["wait", "abort"])
    lines = [
        f"[JOB] id={job_id} kind={kind} state={state} rule={rule}",
        f"[PROBE] {json.dumps(probe, ensure_ascii=False)[:400]}",
        f"[THRESHOLDS] {json.dumps(thresholds, ensure_ascii=False)}",
    ]
    if elapsed_sec is not None:
        lines.append(f"[ELAPSED] {float(elapsed_sec):.1f}s")
    lines += [
        f"[RESTARTS] {restarts_done}/{max_restarts}",
        f"[CMD] {spec_summary[:300]}",
        f"[ALLOWED_ACTIONS] {acts}",
        "[STDOUT_TAIL]",
    ]
    for ln in (stdout_tail or [])[-12:]:
        lines.append("  " + str(ln)[:200])
    lines.append("请只输出 JSON 决策。")
    return "\n".join(lines)


def _degrade_decision(reason: str, raw: str = "") -> dict:
    return {
        "degraded": True,
        "action": None,
        "diagnosis": None,
        "confidence": 0.0,
        "evidence": [],
        "reason": f"degraded: {reason}",
        "raw": raw or "",
    }


def parse_decision(raw: str, allowed_actions, stdout_tail: list[str] | None = None) -> dict:
    """解析并核验 LLM 的干预决策。

    - action 必须在 allowed_actions ∪ {wait, abort} 里
    - evidence 给了就必须能在 stdout 尾部原样找到（对不上 → 降级，交由规则兜底）
    """
    import json
    import re
    m = re.search(r"\{.*\}", raw or "", re.DOTALL)
    if not m:
        return _degrade_decision("unparseable output", raw)
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return _degrade_decision("invalid json", raw)

    allowed = {str(a).strip().lower() for a in allowed_actions} | {"wait", "abort"}
    action = str(data.get("action") or "").strip().lower()
    if action not in allowed:
        return _degrade_decision(f"action {action!r} not allowed", raw)

    ev = data.get("evidence") or []
    if isinstance(ev, str):
        ev = [ev]
    hay = "\n".join(stdout_tail or [])
    if ev and hay:
        matched = any(str(e).strip() and str(e).strip() in hay for e in ev)
        if not matched:
            return _degrade_decision("evidence not found in stdout tail", raw)
    try:
        conf = float(data.get("confidence", 0))
    except (TypeError, ValueError):
        conf = 0.0
    return {
        "degraded": False,
        "action": action,
        "diagnosis": str(data.get("diagnosis") or ""),
        "confidence": conf,
        "evidence": ev,
        "reason": str(data.get("reason") or ""),
        "raw": raw or "",
    }


def intervene(job_id: str, kind: str, state: str, rule: str, probe: dict,
              thresholds: dict, restarts_done: int, max_restarts: int,
              allowed_actions, spec_summary: str, stdout_tail: list[str],
              provider=None, elapsed_sec: float | None = None) -> dict:
    """把干预指令发给 LLM 并取回决策。

    provider 可为已注册名字，也可直接传 callable(messages)->str。
    返回 {"provider", "prompt", "raw", "decision"}；无 provider / 调用失败 → 降级。
    """
    prompt = build_intervention_prompt(
        job_id, kind, state, rule, probe, thresholds,
        restarts_done, max_restarts, allowed_actions, spec_summary, stdout_tail,
        elapsed_sec=elapsed_sec)

    call_fn = None
    name = None
    if callable(provider):
        call_fn, name = provider, getattr(provider, "__name__", "custom")
    else:
        name = provider or (next(iter(_PROVIDERS)) if _PROVIDERS else None)
        if name is not None:
            call_fn = _PROVIDERS.get(name)
    if call_fn is None:
        return {"provider": name, "prompt": prompt, "raw": "",
                "decision": _degrade_decision("no LLM provider registered")}

    messages = [
        {"role": "system", "content": _INTERVENE_SYSTEM},
        {"role": "user", "content": prompt},
    ]
    try:
        raw = call_fn(messages)
    except Exception as e:  # noqa: BLE001
        return {"provider": name, "prompt": prompt, "raw": "", "error": str(e),
                "decision": _degrade_decision(
                    f"provider error: {type(e).__name__}: {e}")}
    return {"provider": name, "prompt": prompt, "raw": raw,
            "decision": parse_decision(raw, allowed_actions, stdout_tail)}
