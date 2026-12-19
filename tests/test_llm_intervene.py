# -*- coding: utf-8 -*-
"""LLM 干预链路测试：指令构造 → 决策解析/核验 → watchdog 收到 LLM 决策后执行动作。"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from longwatch import llm, rounds


class TestDecisionParsing(unittest.TestCase):

    def test_build_prompt_contains_context_call_to_action(self):
        p = llm.build_intervention_prompt(
            "demo", "watch", "stalled", "watch.stalled",
            {"pid_alive": True, "log_age_sec": 12.5, "stdout_delta": 0},
            {"stall_sec": 12}, 0, 2, ("restart",),
            "bash -c 'loop'", ["[task] progress 1/8", "[task] waiting for lock"])
        self.assertIn("[JOB] id=demo kind=watch state=stalled rule=watch.stalled", p)
        self.assertIn("restart, wait, abort", p)
        self.assertIn("waiting for lock", p)
        self.assertIn("请只输出 JSON 决策", p)

    def test_parse_valid_decision(self):
        raw = ("```json\n" + json.dumps({
            "diagnosis": "任务停在等待锁，无任何活性信号",
            "confidence": 0.88,
            "evidence": ["[task] waiting for lock"],
            "action": "RESTART",
            "reason": "卡死，重启",
        }, ensure_ascii=False) + "\n```")
        d = llm.parse_decision(raw, ("restart",), ["[task] waiting for lock"])
        self.assertFalse(d["degraded"])
        self.assertEqual(d["action"], "restart")
        self.assertAlmostEqual(d["confidence"], 0.88)
        self.assertEqual(d["evidence"], ["[task] waiting for lock"])

    def test_parse_action_not_allowed_degrades(self):
        raw = json.dumps({"diagnosis": "x", "confidence": 0.9, "evidence": [],
                          "action": "rm_rf", "reason": "?"})
        d = llm.parse_decision(raw, ("restart",), ["a"])
        self.assertTrue(d["degraded"])
        self.assertIsNone(d["action"])
        self.assertIn("not allowed", d["reason"])

    def test_parse_evidence_not_in_tail_degrades(self):
        raw = json.dumps({"diagnosis": "x", "confidence": 0.9,
                          "evidence": ["这句话日志里根本没有"],
                          "action": "restart", "reason": "?"})
        d = llm.parse_decision(raw, ("restart",), ["real line 1", "real line 2"])
        self.assertTrue(d["degraded"])
        self.assertIn("evidence not found", d["reason"])

    def test_parse_non_json_degrades(self):
        d = llm.parse_decision("我觉得应该重启", ("restart",), ["a"])
        self.assertTrue(d["degraded"])

    def test_intervene_calls_provider_with_system_and_prompt(self):
        seen = {}

        def fake(messages):
            seen["messages"] = messages
            return json.dumps({"diagnosis": "d", "confidence": 0.7,
                               "evidence": ["boot"], "action": "wait",
                               "reason": "再看看"})

        res = llm.intervene(
            "job1", "watch", "stalled", "watch.stalled",
            {"pid_alive": True}, {"stall_sec": 12}, 0, 2, ("restart",),
            "bash -c loop", ["boot"], provider=fake)
        self.assertEqual(res["provider"], "fake")
        self.assertEqual(res["decision"]["action"], "wait")
        self.assertFalse(res["decision"]["degraded"])
        self.assertEqual(seen["messages"][0]["role"], "system")
        self.assertEqual(seen["messages"][1]["role"], "user")
        self.assertIn("JSON", seen["messages"][0]["content"])
        self.assertIn("[JOB] id=job1", seen["messages"][1]["content"])

    def test_intervene_without_provider_degrades(self):
        saved = dict(llm._PROVIDERS)
        llm._PROVIDERS.clear()
        try:
            res = llm.intervene("job1", "watch", "stalled", "watch.stalled",
                                {}, {}, 0, 2, ("restart",), "cmd", ["x"])
            self.assertTrue(res["decision"]["degraded"])
            self.assertIsNone(res["decision"]["action"])
        finally:
            llm._PROVIDERS.update(saved)


class TestWatchdogWithLLM(unittest.TestCase):
    TARGET_CODE = "import time; time.sleep(60)"

    def _mk_env(self, prefix: str):
        home = tempfile.mkdtemp(prefix=prefix)
        log = os.path.join(home, "task.log")
        with open(log, "w", encoding="utf-8") as f:
            f.write("[task] boot ok\n")
        old = time.time() - 120
        os.utime(log, (old, old))
        return home, log

    def _mk_spec(self, job_id: str, p, log: str) -> dict:
        return {
            "job_id": job_id,
            "kind": "watch",
            "argv": [sys.executable, "-c", self.TARGET_CODE],
            "cwd": os.getcwd(),
            "probes": {"pid": p.pid, "stdout": log, "log_mtime": log},
            "thresholds": {"stall_sec": 2, "startup_grace_sec": 0},
        }

    def _cleanup(self, home: str, *pids):
        for pid in pids:
            if pid:
                subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                               capture_output=True)
        shutil.rmtree(home, ignore_errors=True)

    def _events(self, home: str, job_id: str):
        p = os.path.join(home, "jobs", job_id, "events.jsonl")
        out = []
        if os.path.isfile(p):
            with open(p, encoding="utf-8") as f:
                for ln in f:
                    if ln.strip():
                        out.append(json.loads(ln))
        return out

    def test_llm_restart_decision_executes_restart(self):
        home, log = self._mk_env("lw-llm-restart-")
        p = subprocess.Popen([sys.executable, "-c", self.TARGET_CODE],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        spec = self._mk_spec("llm-restart-test", p, log)
        calls = []
        logs = []

        def fake(messages):
            calls.append(messages)
            return json.dumps({
                "diagnosis": "任务只有启动行，之后无任何输出，疑似卡死",
                "confidence": 0.91,
                "evidence": ["[task] boot ok"],
                "action": "restart",
                "reason": "重启一次尝试恢复",
            }, ensure_ascii=False)

        new_pid = None
        try:
            job = rounds.watchdog(spec, home, poll_sec=0.2, max_restarts=1,
                                  backoff_sec=0.2, allowed_actions=("restart",),
                                  log_cb=logs.append, max_ticks=4,
                                  llm_provider=fake)
            new_pid = spec["probes"].get("pid")
            self.assertTrue(calls, "watchdog 应在判 stalled 后把指令发给 LLM")
            self.assertIn("[JOB]", calls[0][1]["content"])
            self.assertIn("[task] boot ok", calls[0][1]["content"])
            self.assertTrue(any("LLM 干预决策: action=restart" in m for m in logs), logs)
            self.assertTrue(any("触发 restart" in m for m in logs), logs)
            self.assertNotEqual(new_pid, p.pid, "应重启出新 pid")
            # 事件流记录了 llm.intervene
            evs = [e for e in self._events(home, "llm-restart-test")
                   if e.get("type") == "llm.intervene"]
            self.assertGreaterEqual(len(evs), 1)
            self.assertEqual(evs[0]["llm"]["action"], "restart")
            self.assertEqual(evs[0]["by"], "llm")
            # prompt / response 落盘
            lldir = os.path.join(home, "jobs", "llm-restart-test", "llm")
            names = os.listdir(lldir)
            prompts = [n for n in names if n.endswith("-prompt.txt")]
            self.assertGreaterEqual(len(prompts), 1)
            self.assertEqual(len([n for n in names if n.endswith("-response.txt")]),
                             len(prompts))
        finally:
            self._cleanup(home, p.pid, new_pid)

    def test_llm_wait_does_not_restart(self):
        home, log = self._mk_env("lw-llm-wait-")
        p = subprocess.Popen([sys.executable, "-c", self.TARGET_CODE],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        spec = self._mk_spec("llm-wait-test", p, log)
        calls = []
        logs = []

        def fake(messages):
            calls.append(messages)
            return json.dumps({"diagnosis": "也许只是慢", "confidence": 0.4,
                               "evidence": [], "action": "wait",
                               "reason": "再观察一轮"}, ensure_ascii=False)

        try:
            rounds.watchdog(spec, home, poll_sec=0.1, max_restarts=2,
                            backoff_sec=0.1, allowed_actions=("restart",),
                            log_cb=logs.append, max_ticks=3,
                            llm_provider=fake, llm_max_waits=5)
            self.assertEqual(len(calls), 1, "同一 episode 只发一次指令")
            self.assertTrue(any("action=wait" in m for m in logs), logs)
            self.assertFalse(any("触发 restart" in m for m in logs), logs)
            self.assertEqual(spec["probes"]["pid"], p.pid, "wait 不应重启进程")
        finally:
            self._cleanup(home, p.pid)

    def test_degraded_decision_falls_back_to_rule_restart(self):
        home, log = self._mk_env("lw-llm-degrade-")
        p = subprocess.Popen([sys.executable, "-c", self.TARGET_CODE],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        spec = self._mk_spec("llm-degrade-test", p, log)
        logs = []

        def fake(messages):
            return "我觉得可以重启（非 JSON 输出）"

        new_pid = None
        try:
            rounds.watchdog(spec, home, poll_sec=0.2, max_restarts=1,
                            backoff_sec=0.2, allowed_actions=("restart",),
                            log_cb=logs.append, max_ticks=4,
                            llm_provider=fake)
            new_pid = spec["probes"].get("pid")
            self.assertTrue(any("LLM 决策降级" in m for m in logs), logs)
            self.assertTrue(any("触发 restart" in m for m in logs), logs)
            self.assertNotEqual(new_pid, p.pid)
        finally:
            self._cleanup(home, p.pid, new_pid)


if __name__ == "__main__":
    unittest.main(verbosity=2)
