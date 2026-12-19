# -*- coding: utf-8 -*-
"""LLM 干预链路测试：指令构造 → 决策解析/核验 → watchdog 收到 LLM 决策后执行动作。"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from longwatch import cli, inbox, llm, rounds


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


class TestInboxSession(unittest.TestCase):
    """会话内云端 LLM 干预：看护器落请求 → 会话 agent 写答复 → 看护器执行。"""

    def _inbox(self) -> str:
        d = tempfile.mkdtemp(prefix="lw-inbox-")
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        return d

    def test_provider_roundtrip_with_threaded_responder(self):
        d = self._inbox()
        prov = llm.make_inbox_provider(d, timeout=10.0, poll=0.05)
        got = {}

        def responder():
            req = inbox.wait_for_request(d, timeout=5.0, poll=0.05)
            got["req"] = req
            inbox.write_response(d, req["req_id"], {
                "action": "restart", "confidence": 0.9,
                "diagnosis": "卡在第 5 段", "reason": "无活性信号",
                "evidence": ["[task] progress 5/9"], "by": "session-llm"})

        t = threading.Thread(target=responder, daemon=True)
        t.start()
        res = llm.intervene(
            "job-x", "watch", "stalled", "watch.stalled",
            {"pid_alive": True}, {"stall_sec": 12}, 0, 2, ("restart",),
            "bash -c loop", ["[task] progress 5/9"], provider=prov)
        t.join(timeout=5)
        self.assertEqual(res["provider"], "inbox")
        self.assertFalse(res["decision"]["degraded"], res)
        self.assertEqual(res["decision"]["action"], "restart")
        self.assertEqual(got["req"]["job_id"], "job-x")
        self.assertEqual(got["req"]["state"], "stalled")
        self.assertEqual(got["req"]["allowed_actions"], ["restart", "wait", "abort"])
        self.assertIn("[STDOUT_TAIL]", got["req"]["prompt"])
        self.assertIn("JSON", got["req"]["system"])

    def test_provider_timeout_raises_and_degrades(self):
        d = self._inbox()
        prov = llm.make_inbox_provider(d, timeout=0.3, poll=0.05)
        res = llm.intervene(
            "job-t", "watch", "stalled", "watch.stalled",
            {"pid_alive": True}, {"stall_sec": 12}, 0, 2, ("restart",),
            "bash -c loop", ["[task] x"], provider=prov)
        self.assertTrue(res["decision"]["degraded"])
        self.assertIn("not answered within", res.get("error", ""))
        self.assertIn("TimeoutError", res["decision"]["reason"])
        reqs = inbox.list_requests(d)
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0]["_status"], inbox.STATUS_EXPIRED)

    def test_cli_reply_validates_action_and_duplicate(self):
        d = self._inbox()
        req = inbox.write_request(d, job_id="demo", kind="watch", state="stalled",
                                  rule="watch.stalled", prompt="[JOB] id=demo kind=watch "
                                  "state=stalled rule=watch.stalled\n[ALLOWED_ACTIONS] restart, wait, abort",
                                  allowed_actions=["restart"], timeout_sec=60)
        # 不在白名单的动作被拒（rc=2），不写答复
        rc = cli.main(["inbox", "--inbox-dir", d, "reply", req["req_id"],
                       "--action", "kill_foreign_listener"])
        self.assertEqual(rc, 2)
        self.assertIsNone(inbox.read_response(d, req["req_id"]))
        # 合法动作
        rc = cli.main(["inbox", "--inbox-dir", d, "reply", req["req_id"],
                       "--action", "restart", "--confidence", "0.85",
                       "--diagnosis", "停滞", "--reason", "重启",
                       "--evidence", "[task] progress 5/9"])
        self.assertEqual(rc, 0)
        resp = inbox.read_response(d, req["req_id"])
        self.assertEqual(resp["action"], "restart")
        self.assertEqual(resp["by"], "session-llm")
        self.assertEqual(resp["evidence"], ["[task] progress 5/9"])
        # 重复答复被拒
        rc = cli.main(["inbox", "--inbox-dir", d, "reply", req["req_id"],
                       "--action", "wait"])
        self.assertEqual(rc, 2)
        self.assertEqual(inbox.status_of(req, d), inbox.STATUS_ANSWERED)

    def test_cli_wait_returns_pending_and_times_out(self):
        d = self._inbox()
        self.assertEqual(cli.main(["inbox", "--inbox-dir", d, "wait",
                                   "--timeout", "0.2", "--poll", "0.05"]), 1)
        req = inbox.write_request(d, job_id="demo2", kind="watch", state="stalled",
                                  rule="watch.stalled", prompt="[JOB] x",
                                  allowed_actions=["restart"], timeout_sec=60)
        self.assertEqual(cli.main(["inbox", "--inbox-dir", d, "wait",
                                   "--timeout", "2", "--poll", "0.05"]), 0)
        # 已答复的不再算 pending
        inbox.write_response(d, req["req_id"], {"action": "wait", "confidence": 0.4})
        self.assertEqual(cli.main(["inbox", "--inbox-dir", d, "wait",
                                   "--timeout", "0.2", "--poll", "0.05"]), 1)

    def test_watchdog_exits_when_task_finishes(self):
        home = tempfile.mkdtemp(prefix="lw-wd-fin-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.8)"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        spec = {"job_id": "wd-fin", "kind": "watch",
                "argv": [sys.executable, "-c", "import time; time.sleep(0.8)"],
                "cwd": os.getcwd(), "probes": {"pid": p.pid},
                "thresholds": {"stall_sec": 60, "startup_grace_sec": 0}}
        logs = []
        job = rounds.watchdog(spec, home, poll_sec=0.2, max_restarts=2,
                              backoff_sec=0.2, allowed_actions=("restart",),
                              log_cb=logs.append, max_ticks=100)
        p.wait(timeout=5)
        self.assertEqual(job.state, "finished")
        self.assertTrue(any("任务已正常结束" in m for m in logs), logs)
        self.assertFalse(any("触发 restart" in m for m in logs), logs)

    def test_watchdog_with_inbox_provider_restarts(self):
        home = tempfile.mkdtemp(prefix="lw-llm-inbox-wd-")
        inbox_d = self._inbox()
        log = os.path.join(home, "task.log")
        with open(log, "w", encoding="utf-8") as f:
            f.write("[task] boot ok\n")
        old = time.time() - 120
        os.utime(log, (old, old))
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        spec = {
            "job_id": "inbox-wd-test", "kind": "watch",
            "argv": [sys.executable, "-c", "import time; time.sleep(60)"],
            "cwd": os.getcwd(),
            "probes": {"pid": p.pid, "stdout": log, "log_mtime": log},
            "thresholds": {"stall_sec": 2, "startup_grace_sec": 0},
        }
        logs = []
        prov = llm.make_inbox_provider(inbox_d, timeout=10.0, poll=0.05)

        def responder():
            req = inbox.wait_for_request(inbox_d, timeout=8.0, poll=0.05)
            if req:
                inbox.write_response(inbox_d, req["req_id"], {
                    "action": "restart", "confidence": 0.9,
                    "diagnosis": "任务只有启动行无后续输出", "reason": "重启尝试恢复",
                    "evidence": ["[task] boot ok"], "by": "session-llm"})

        t = threading.Thread(target=responder, daemon=True)
        t.start()
        new_pid = None
        try:
            rounds.watchdog(spec, home, poll_sec=0.2, max_restarts=1,
                            backoff_sec=0.2, allowed_actions=("restart",),
                            log_cb=logs.append, max_ticks=4, llm_provider=prov)
            new_pid = spec["probes"].get("pid")
            t.join(timeout=5)
            self.assertNotEqual(new_pid, p.pid, "应按信箱决策重启出新 pid")
            self.assertTrue(any("action=restart" in m for m in logs), logs)
            evs = [json.loads(ln) for ln in open(
                os.path.join(home, "jobs", "inbox-wd-test", "events.jsonl"),
                encoding="utf-8") if ln.strip()]
            llm_evs = [e for e in evs if e.get("type") == "llm.intervene"]
            self.assertEqual(llm_evs[0]["llm"]["provider"], "inbox")
            self.assertEqual(llm_evs[0]["llm"]["action"], "restart")
        finally:
            for pid in (p.pid, new_pid):
                if pid:
                    subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                                   capture_output=True)
            shutil.rmtree(home, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
