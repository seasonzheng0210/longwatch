# -*- coding: utf-8 -*-
"""longwatch.fingerprint —— 日志指纹归一化。

目标：把 30KB 的刷屏 stderr 压成几百字节的结构化摘要，且不丢真信号。

归一化流水线：
    原始行
      → 去 ANSI 转义
      → 剥离时间戳前缀
      → 变量占位化（ip / 数字 / 路径 / hex / uuid）
      → 折叠空白
      → 取前 3 个非空行的 sha1 前 12 位作 fingerprint

分级：
    silence   已知无害 → 计数后丢弃
    named     已知可解释 → 归入命名桶，低权重
    unknown   未知 → 保留样本，进 LLM 候选队列
"""

from __future__ import annotations

import hashlib
import re

# 已知无害库：命中即 silence，计数后丢弃。
DEFAULT_SILENCES = (
    "ConnectionAbortedError",
    "ConnectionResetError",
    "BrokenPipeError",
    "ConnectionError",
    "WinError 10053",
    "WinError 10054",
    "DeprecationWarning",
    "FutureWarning",
    "UserWarning",
)

# 已知可解释桶：(正则, 桶名)
NAMED_PATTERNS = (
    (re.compile(r"Address already in use", re.I), "port_in_use"),
    (re.compile(r"CUDA out of memory", re.I), "cuda_oom"),
    (re.compile(r"CUDA error", re.I), "cuda_error"),
    (re.compile(r"Traceback \(most recent call last\)", re.I), "traceback"),
    (re.compile(r"MemoryError", re.I), "memory_error"),
    (re.compile(r"OSError.*No space left", re.I), "disk_full"),
)

# 变量占位化规则
_RE_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_RE_TS = re.compile(r"^\[?\d{4}[-/]\d{2}[-/]\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\]?\s*")
_RE_IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_RE_IPV6 = re.compile(r"\b(?:[0-9a-fA-F]{1,4}:){2,}[0-9a-fA-F:]*\b")
_RE_HEX = re.compile(r"0x[0-9a-fA-F]+")
_RE_UUID = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_RE_PATH = re.compile(r"(?:[A-Za-z]:)?[\\/][^\s\"',;:]+")
# 独立长数字（>3 位，排除明显年份），放最后，避免吃掉 ip/hex 已替换的部分
_RE_NUM = re.compile(r"\b\d{4,}\b")
_RE_WS = re.compile(r"[ \t]+")


def normalize_line(line: str) -> str:
    """对单行日志做归一化，返回可复现的规范化文本。"""
    s = _RE_ANSI.sub("", line)
    s = _RE_TS.sub("", s)
    s = _RE_IPV4.sub("<ip>", s)
    s = _RE_IPV6.sub("<ip>", s)
    s = _RE_HEX.sub("<hex>", s)
    s = _RE_UUID.sub("<uuid>", s)
    s = _RE_PATH.sub("<path>", s)
    s = _RE_NUM.sub("<num>", s)
    s = _RE_WS.sub(" ", s)
    return s.strip()


def classify_line(line: str) -> str:
    """把原始行归入 silence / named / unknown 三类之一。

    返回桶名：silence 桶、named 桶名，或 "unknown"。
    """
    for token in DEFAULT_SILENCES:
        if token.lower() in line.lower():
            return "silence"
    for pat, name in NAMED_PATTERNS:
        if pat.search(line):
            return name
    return "unknown"


def fingerprint(text: str) -> str:
    """由规范化文本生成 12 位指纹。"""
    return hashlib.sha1(text.encode("utf-8", "ignore")).hexdigest()[:12]


class Fingerprinter:
    """增量消费日志行，维护指纹表，输出折叠摘要。"""

    def __init__(self, silences: tuple = DEFAULT_SILENCES):
        self.silences = silences
        # fp -> dict(pattern, count, first_seen, last_seen, class, samples)
        self._fps: dict[str, dict] = {}
        self.suppressed = 0  # silence 行数
        self.unknown = 0     # unknown 行数

    def ingest(self, line: str, ts: str | None = None) -> None:
        """消费一行原始日志。"""
        if not line or not line.strip():
            return
        cls = classify_line(line)
        if cls == "silence":
            self.suppressed += 1
            return

        norm = normalize_line(line)
        fp = fingerprint(norm)
        rec = self._fps.get(fp)
        if rec is None:
            rec = {
                "fp": fp,
                "pattern": norm[:160],
                "count": 0,
                "first_seen": ts,
                "last_seen": ts,
                "class": cls,
                "samples": [],
            }
            self._fps[fp] = rec
        rec["count"] += 1
        rec["last_seen"] = ts
        if cls == "unknown":
            self.unknown += 1
        # 每个指纹保留首末各 1 行样本
        if len(rec["samples"]) < 1:
            rec["samples"].append(line[:200])
        else:
            if len(rec["samples"]) >= 2:
                rec["samples"][-1] = line[:200]
            else:
                rec["samples"].append(line[:200])

    def ingest_lines(self, lines: list[str], ts: str | None = None) -> None:
        for ln in lines:
            self.ingest(ln, ts)

    def summary(self, max_unknown: int = 5) -> dict:
        """输出折叠摘要：所有 named 桶 + 前 N 个 unknown 桶 + 统计。"""
        named = [r for r in self._fps.values() if r["class"] != "unknown"]
        named.sort(key=lambda r: -r["count"])
        unknown = [r for r in self._fps.values() if r["class"] == "unknown"]
        unknown.sort(key=lambda r: -r["count"])
        return {
            "suppressed_lines": self.suppressed,
            "unknown_lines": self.unknown,
            "named_fingerprints": named,
            "unknown_fingerprints": unknown[:max_unknown],
            "total_fingerprints": len(self._fps),
        }
