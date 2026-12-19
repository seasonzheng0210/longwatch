# -*- coding: utf-8 -*-
"""总时长超时（timeout）规则 + LLM 干预链路测试。

验证：
  - triage：运行超过 timeout_sec 未退出 → state=timeout, rule=watch.timeout / batch.timeout；
            已退出（finish/failed）不判超时；未配置 timeout_sec 不判超时；优先于 stalled。
  - prompt：state=timeout 时指令带 [ELAPSED] 与 [THRESHOLDS].timeout_sec。
  - watchdog：timeout → LLM 回 wait → 延长一个等长预算 → 任务跑完 finished；
              timeout → LLM 回 restart → 重启后重新计时（elapsed 回落）→ 再超时 → abort。
  - CLI：--timeout-sec 写入 spec.thresholds.timeout_sec。
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from longwatch import cli, llm, rounds, triage


class TestTriageTimeout(unittest.TestCase):

    def test_watch_timeout_verdict(self):
        v = triage.judge("watch", {"pid_alive": True}, None,
                         {"stall_sec": 900, "timeout_sec": 30}, elapsed_sec=31.2)
        self.assertEqual(v["state"], "timeout")
        self.assertEqual(v["rule"], "watch.timeout")
        self.assertTrue(v["needs_attention"])
        self.assertEqual(v["extra"]["timeout_sec"], 30)

    def test_batch_timeout_verdict(self):
        v = triage.judge("batch", {"pid_alive": True}, None,
                         {"stall_sec": 900, "timeout_sec": 10}, elapsed_sec=10.5)
        self.assertEqual(v["state"], "timeout")
        self.assertEqual(v["rule"], "batch.timeout")

    def test_no_timeout_when_disabled(self):
        v = triage.judge("watch", {"pid_alive": True, "log_age_sec": 0.1},
                         None, {"stall_sec": 900}, elapsed_sec=99999)
        self.assertNotEqual(v["state"], "timeout")

    def test_timeout_does_not_override_exit(self):
        v0 = triage.judge("watch", {"pid_alive": False}, 0,
                          {"stall_sec": 900, "timeout_sec": 5}, elapsed_sec=50)
        self.assertEqual(v0["state"], "finished")
        v1 = triage.judge("watch", {"pid_alive": False}, 3,
                          {"stall_sec": 900, "timeout_sec": 5}, elapsed_sec=50)
        self.assertEqual(v1["state"], "failed")

    def test_timeout_preempts_stalled(self):
        probe = {"pid_alive": True, "log_age_sec": 100, "stdout_delta": 0}
        v = triage.judge("watch", probe, None,
                         {"stall_sec": 12, "timeout_sec": 30}, elapsed_sec=40)
        self.assertEqual(v["state"], "timeout")
        self.assertEqual(v["rule"], "watch.timeout")

    def test_not_yet_timeout(self):
        v = triage.judge("watch", {"pid_alive": True, "log_age_sec": 0.1}, None,
                         {"stall_sec": 900, "timeout_sec": 30}, elapsed_sec=29.5)
        self.assertEqual(v["state"], "healthy")


class TestTimeoutPrompt(unittest.TestCase):

    def test_prompt_has_elapsed_and_timeout(self):
        p = llm.build_intervention_prompt(
            "j1", "watch", "timeout", "watch.timeout",
            {"pid_alive": True, "stdout_delta": 3},
            {"stall_sec": 900, "timeout_sec": 30}, 0, 2, ("restart",),
            "python task.py", ["[task] step 19/25"], elapsed_sec=31.4)
        self.assertIn("state=timeout rule=watch.timeout", p)
        self.assertIn("[ELAPSED] 31.4s", p)
        self.assertIn('"timeout_sec": 30', p)
        self.assertIn("wait", p)

    def test_system_mentions_timeout_semantics(self):
        self.assertIn("state=timeout", llm._INTERVENE_SYSTEM)
        self.assertIn("timeout_sec", llm._INTERVENE_SYSTEM)


class TestWatchdogTimeout(unittest.TestCase):

    def _cleanup(self, home, *pids):
        for pid in pids:
            if pid:
                subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                               capture_output=True)
        shutil.rmtree(home, ignore_errors=True)

    def test_timeout_then_llm_wait_extends_budget_and_task_finishes(self):
        home = tempfile.mkdtemp(prefix="lw-timeout-wait-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        log = os.path.join(home, "task.log")
        code = (
            "import time\n"
            "for i in range(1, 8):\n"
            "    print('[task] step %d/7' % i, flush=True)\n"
            "    time.sleep(0.2)\n"
            "print('[task] done', flush=True)\n"
        )
        f = open(log, "w", encoding="utf-8")
        p = subprocess.Popen([sys.executable, "-u", "-c", code],
                             stdout=f, stderr=subprocess.STDOUT)
        spec = {
            "job_id": "wd-timeout-wait", "kind": "watch",
            "argv": [sys.executable, "-u", "-c", code],
            "cwd": os.getcwd(),
            "probes": {"pid": p.pid, "stdout": log, "log_mtime": log},
            "thresholds": {"stall_sec": 900, "timeout_sec": 0.8},
        }
        seen_prompts = []

        def provider(messages):
            seen_prompts.append(messages[-1]["content"])
            return json.dumps({
                "action": "wait", "confidence": 0.8,
                "diagnosis": "已运行超过 0.8s 预算，但输出仍在逐段推进",
                "reason": "任务仍在正常输出、接近完成，先延长期限观察",
                "evidence": [],
            }, ensure_ascii=False)

        logs = []
        job = rounds.watchdog(spec, home, poll_sec=0.1, max_restarts=2,
                              backoff_sec=0.1, allowed_actions=("restart",),
                              log_cb=logs.append, max_ticks=200,
                              llm_provider=provider, llm_max_waits=2)
        p.wait(timeout=10)
        f.close()
        self.assertEqual(job.state, "finished")
        self.assertEqual(len(seen_prompts), 1, logs)
        self.assertIn("state=timeout", seen_prompts[0])
        self.assertIn("[ELAPSED]", seen_prompts[0])
        self.assertTrue(any("超时预算延长" in m for m in logs), logs)
        self.assertGreater(spec["thresholds"]["timeout_sec"], 0.8)
        evs = [json.loads(ln) for ln in open(
            os.path.join(home, "jobs", "wd-timeout-wait", "events.jsonl"),
            encoding="utf-8") if ln.strip()]
        types = [(e.get("to"), (e.get("rule") or "")) for e in evs]
        self.assertIn(("timeout", "watch.timeout"), types)
        llm_evs = [e for e in evs if e.get("type") == "llm.intervene"]
        self.assertEqual(len(llm_evs), 1)
        self.assertEqual(llm_evs[0]["llm"]["action"], "wait")
        self.assertEqual(llm_evs[0]["rule"], "watch.timeout")

    def test_timeout_restart_resets_clock_then_abort(self):
        home = tempfile.mkdtemp(prefix="lw-timeout-restart-")
        log = os.path.join(home, "task.log")
        code = (
            "import time\n"
            "for i in range(1, 100):\n"
            "    print('[task] beat %d' % i, flush=True)\n"
            "    time.sleep(0.1)\n"
        )
        f = open(log, "w", encoding="utf-8")
        p = subprocess.Popen([sys.executable, "-u", "-c", code],
                             stdout=f, stderr=subprocess.STDOUT)
        spec = {
            "job_id": "wd-timeout-restart", "kind": "watch",
            "argv": [sys.executable, "-u", "-c", code],
            "cwd": os.getcwd(),
            "probes": {"pid": p.pid, "stdout": log, "log_mtime": log},
            "thresholds": {"stall_sec": 900, "timeout_sec": 2.6},
        }
        calls = []

        def provider(messages):
            calls.append(messages[-1]["content"])
            action = "restart" if len(calls) == 1 else "abort"
            return json.dumps({"action": action, "confidence": 0.8,
                               "diagnosis": "超时", "reason": "测试动作 %s" % action,
                               "evidence": []}, ensure_ascii=False)

        logs = []
        elapsed_seq = []

        def tick(job_, status):
            elapsed_seq.append(status.get("elapsed_ms", 0))

        new_pid = None
        try:
            job = rounds.watchdog(spec, home, poll_sec=0.1, max_restarts=2,
                                  backoff_sec=0.1, allowed_actions=("restart",),
                                  log_cb=logs.append, tick_cb=tick,
                                  max_ticks=200, llm_provider=provider,
                                  llm_max_waits=2)
            new_pid = spec["probes"].get("pid")
            self.assertNotEqual(new_pid, p.pid, logs)
            self.assertEqual(len(calls), 2, logs)
            # 重启后 elapsed 重新计：出现过先 >2600ms、后 <2600ms 的回落
            # （_verify_restart 固定 sleep 2.0s，所以新尝试的首个 tick ≈2100ms，小于阈值 → 回落可见）
            self.assertTrue(any(e > 2600 for e in elapsed_seq), elapsed_seq)
            hit = False
            for a, b in zip(elapsed_seq, elapsed_seq[1:]):
                if a > 2600 and b < 2600:
                    hit = True
            self.assertTrue(hit, elapsed_seq)
            self.assertTrue(any("已重启" in m for m in logs), logs)
            self.assertTrue(any("abort" in m for m in logs), logs)
            evs = [json.loads(ln) for ln in open(
                os.path.join(home, "jobs", "wd-timeout-restart", "events.jsonl"),
                encoding="utf-8") if ln.strip()]
            llm_evs = [e for e in evs if e.get("type") == "llm.intervene"]
            self.assertEqual([e["llm"]["action"] for e in llm_evs],
                             ["restart", "abort"])
        finally:
            f.close()
            self._cleanup(home, p.pid, new_pid)


class TestCliTimeoutFlag(unittest.TestCase):

    def test_timeout_sec_lands_in_thresholds(self):
        ns = SimpleNamespace(
            kind="watch", pid=12345, cmd=[], port=None, health=None,
            stdout=None, stderr=None, expect_artifact=None, progress_file=None,
            id="t-spec", stall=900, grace=5, timeout_sec=30.0,
        )
        spec = cli._spec_from_args(ns)
        self.assertEqual(spec["thresholds"]["timeout_sec"], 30.0)
        ns.timeout_sec = 0
        spec2 = cli._spec_from_args(ns)
        self.assertNotIn("timeout_sec", spec2["thresholds"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
