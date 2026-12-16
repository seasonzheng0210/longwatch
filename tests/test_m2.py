# -*- coding: utf-8 -*-
"""M2 测试：act 动作回路 + LLM 兜底。"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from longwatch import act, llm, vitals


class TestAct(unittest.TestCase):

    def test_unknown_action_rejected(self):
        r = act.act_with_verify({}, "no_such_action", lambda: True)
        self.assertFalse(r.ok)
        self.assertIn("unknown action", r.reason)

    def test_t2_not_auto_executed(self):
        r = act.act_with_verify({}, "restart", lambda: True, tier=2)
        self.assertFalse(r.ok)
        self.assertIn("manual confirmation", r.reason)

    def test_action_not_in_allowed_set(self):
        # kill_foreign_listener 默认不在 allowed set 里（杀进程有风险）→ 被拒绝
        r = act.act_with_verify({"port_owner_pid": 1}, "kill_foreign_listener",
                                lambda: True)
        self.assertFalse(r.ok)
        self.assertIn("not in allowed T1", r.reason)

    def test_kill_foreign_whitelisted(self):
        # 显式加进 allowed set 后才放行
        r = act.act_with_verify(
            {"port_owner_pid": 999999, "argv": [sys.executable, "-c", "import time; time.sleep(30)"]},
            "kill_foreign_listener", lambda: True,
            max_wait=2, poll_sec=0.2, consecutive_ok=2,
            allowed_t1=("kill_foreign_listener",),
        )
        # kill 一个不存在的 pid 无害，restart 成功 → ok
        self.assertTrue(r.ok)
        if r.extra.get("new_pid"):
            import subprocess
            subprocess.run(["taskkill", "/F", "/PID", str(r.extra["new_pid"])],
                           capture_output=True)

    def test_restart_verify_success(self):
        # 用 verifier 恒真，restart 一个 sleep 进程
        ctx = {"argv": [sys.executable, "-c", "import time; time.sleep(30)"]}
        r = act.act_with_verify(ctx, "restart", lambda: True,
                                max_wait=2, poll_sec=0.2, consecutive_ok=2)
        self.assertTrue(r.ok)
        self.assertIsNotNone(r.extra.get("new_pid"))
        # 清理
        if r.extra.get("new_pid"):
            try:
                import subprocess
                subprocess.run(["taskkill", "/F", "/PID", str(r.extra["new_pid"])],
                               capture_output=True)
            except Exception:
                pass

    def test_verify_timeout_rollback(self):
        ctx = {"argv": [sys.executable, "-c", "import time; time.sleep(30)"]}
        r = act.act_with_verify(ctx, "restart", lambda: False,
                                max_wait=1, poll_sec=0.2, consecutive_ok=3)
        self.assertFalse(r.ok)
        self.assertTrue(r.rolled_back)
        self.assertEqual(r.escalated_to, "T2")


class TestLLM(unittest.TestCase):

    def test_no_provider_degrades(self):
        r = llm.explain("batch", "failed", {}, {}, [], "pip install torch")
        self.assertTrue(r["degraded"])
        self.assertEqual(r["category"], "unknown")

    def test_provider_evidence_mismatch_degrades(self):
        # 模型返回的 evidence 不在指纹样本里 → 降级
        def fake_provider(messages):
            return ('{"diagnosis":"x","category":"network","confidence":0.9,'
                    '"evidence":[{"source":"stdout","line":"THIS LINE DOES NOT EXIST"}],'
                    '"suggested_action":null}')
        llm.register_provider("fake", fake_provider)
        fp_summary = {"unknown_fingerprints": [{"count": 1, "pattern": "real log",
                                                 "samples": ["real log line"]}],
                      "named_fingerprints": []}
        r = llm.explain("batch", "failed", {}, fp_summary, [], "x", provider="fake")
        self.assertTrue(r["degraded"])
        self.assertIn("evidence not found", r["note"])

    def test_provider_valid_evidence_passes(self):
        def fake_provider(messages):
            return ('{"diagnosis":"torch source slow","category":"network_mirror",'
                    '"confidence":0.85,'
                    '"evidence":[{"source":"stdout","line":"real log line"}],'
                    '"suggested_action":{"tier":1,"action":"rerun_with_mirror"}}')
        llm.register_provider("fake2", fake_provider)
        fp_summary = {"unknown_fingerprints": [{"count": 1, "pattern": "real log",
                                                 "samples": ["real log line"]}],
                      "named_fingerprints": []}
        r = llm.explain("batch", "failed", {}, fp_summary, [], "x", provider="fake2")
        self.assertFalse(r["degraded"])
        self.assertEqual(r["category"], "network_mirror")
        self.assertEqual(r["suggested_action"]["action"], "rerun_with_mirror")


if __name__ == "__main__":
    unittest.main(verbosity=2)
