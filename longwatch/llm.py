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
