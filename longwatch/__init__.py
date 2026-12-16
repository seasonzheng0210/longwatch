# -*- coding: utf-8 -*-
"""longwatch —— 面向 AI Agent 的后台长任务健康看护内核。

命名族：
    vitals        生命体征探针（存活 / 活性 / 业务 / 产物）
    fingerprint   日志指纹归一化
    triage        规则分诊（每条判定带 verdict.rule）
    rounds        巡检循环
    act           T1/T2/T3 动作 + verify 回路
    notify        通知层

M1 范围：vitals + fingerprint + triage + rounds 的最小可用闭环。
"""

__version__ = "0.1.0"
__all__ = ["vitals", "fingerprint", "triage", "rounds", "act", "llm", "mcp_server"]
