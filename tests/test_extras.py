# -*- coding: utf-8 -*-
"""M3 测试：tail / doctor / --expect-artifact / --progress-file 及对应 MCP 工具。

覆盖：
  - vitals.self_check()（doctor 自检）
  - vitals.sample() 透传 expect_artifact_count
  - rounds.read_log_tail()（tail / job_logs 共用）
  - cli._spec_from_args 的 --expect-artifact / --progress-file 映射
  - mcp_server 的 job_logs / job_wait / doctor / job_watch 新参数
"""

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from longwatch import cli, daemon, mcp_server, rounds, vitals


def _make_args(**kw):
    """构造最小 args namespace，挂接模式（pid 非 None）避免真实 spawn 子进程。"""
    base = dict(
        kind="batch", pid=12345, cmd=["echo", "hi"],
        port=None, health=None, stdout=None, stderr=None,
        id=None, stall=900, grace=30,
        expect_artifact=None, progress_file=None,
    )
    base.update(kw)
    return argparse.Namespace(**base)


class TestVitalsSelfCheck(unittest.TestCase):

    def test_self_check_structure(self):
        r = vitals.self_check()
        self.assertIn("ok", r)
        self.assertIn("checks", r)
        self.assertIn("fail_count", r)
        names = [c["name"] for c in r["checks"]]
        for expected in ("home_writable", "netstat", "port_probe",
                         "artifact_probe", "managed_jobs"):
            self.assertIn(expected, names)
        # 每个 check 项结构完整
        for c in r["checks"]:
            self.assertIn("name", c)
            self.assertIn("ok", c)
            self.assertIn("detail", c)
            self.assertIn("level", c)

    def test_sample_passes_expect_artifact_count(self):
        spec = {
            "probes": {"artifact": "__nope__/**"},
            "expect_artifact_count": 1,
        }
        probe = vitals.sample(spec)
        self.assertEqual(probe.get("expect_artifact_count"), 1)
        self.assertEqual(probe.get("artifact_count"), 0)

    def test_sample_without_expect_omits_field(self):
        spec = {"probes": {"artifact": "__nope__/**"}}
        probe = vitals.sample(spec)
        self.assertNotIn("expect_artifact_count", probe)


class TestReadLogTail(unittest.TestCase):

    def test_read_log_tail_truncates_and_reads_fingerprints(self):
        home = os.path.expanduser("~/.longwatch")
        job_id = "tail-test"
        job_dir = os.path.join(home, "jobs", job_id)
        os.makedirs(job_dir, exist_ok=True)
        stdout = os.path.join(job_dir, "out.log")
        with open(stdout, "w", encoding="utf-8") as f:
            for i in range(100):
                f.write(f"line {i}\n")
        spec = {"job_id": job_id, "probes": {"stdout": stdout}}
        with open(os.path.join(job_dir, "fingerprints.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"suppressed_lines": 3, "unknown_lines": 1,
                       "total_fingerprints": 2}, f)
        try:
            r = rounds.read_log_tail(job_dir, spec, n=10)
            self.assertEqual(len(r["stdout_tail"]), 10)
            self.assertEqual(r["stdout_tail"][-1], "line 99")
            self.assertEqual(r["fingerprints"]["suppressed_lines"], 3)
        finally:
            import shutil
            shutil.rmtree(job_dir, ignore_errors=True)


class TestSpecMapping(unittest.TestCase):

    def test_expect_artifact_maps_probe_and_count(self):
        spec = cli._spec_from_args(_make_args(expect_artifact="dist/**"))
        self.assertEqual(spec["probes"]["artifact"], "dist/**")
        self.assertEqual(spec["expect_artifact_count"], 1)

    def test_progress_file_maps_log_mtime(self):
        spec = cli._spec_from_args(_make_args(progress_file="metrics.jsonl"))
        self.assertEqual(spec["probes"]["log_mtime"], "metrics.jsonl")

    def test_without_flags_no_extra_fields(self):
        spec = cli._spec_from_args(_make_args())
        self.assertNotIn("expect_artifact_count", spec)
        self.assertNotIn("artifact", spec["probes"])


class TestMCPExtras(unittest.TestCase):

    def test_tools_list_contains_new_tools(self):
        r = mcp_server._handle("tools/list", {})
        names = [t["name"] for t in r["tools"]]
        for n in ("job_logs", "job_wait", "doctor"):
            self.assertIn(n, names)

    def test_job_logs_reads_tail(self):
        home = os.path.expanduser("~/.longwatch")
        job_id = "mcp-logs-test"
        job_dir = os.path.join(home, "jobs", job_id)
        os.makedirs(job_dir, exist_ok=True)
        stdout = os.path.join(job_dir, "o.log")
        with open(stdout, "w", encoding="utf-8") as f:
            f.write("a\nb\nc\n")
        spec = {"job_id": job_id, "probes": {"stdout": stdout}}
        with open(os.path.join(job_dir, "spec.json"), "w", encoding="utf-8") as f:
            json.dump(spec, f)
        try:
            r = mcp_server._handle("tools/call", {
                "name": "job_logs",
                "arguments": {"job_id": job_id, "lines": 2},
            })
            sc = r["structuredContent"]
            self.assertEqual(sc["stdout_tail"], ["b", "c"])
        finally:
            import shutil
            shutil.rmtree(job_dir, ignore_errors=True)

    def test_job_logs_no_such_job(self):
        r = mcp_server._handle("tools/call", {
            "name": "job_logs",
            "arguments": {"job_id": "no-such-job-xyz"},
        })
        self.assertIn("error", r["structuredContent"])

    def test_job_wait_hits_state(self):
        home = os.path.expanduser("~/.longwatch")
        job_id = "mcp-wait-test"
        job_dir = os.path.join(home, "jobs", job_id)
        os.makedirs(job_dir, exist_ok=True)
        with open(os.path.join(job_dir, "status.json"), "w", encoding="utf-8") as f:
            json.dump({"job_id": job_id, "state": "finished"}, f)
        try:
            r = mcp_server._handle("tools/call", {
                "name": "job_wait",
                "arguments": {"job_id": job_id, "until": "finished", "timeout": 2.0},
            })
            self.assertTrue(r["structuredContent"]["ok"])
            self.assertEqual(r["structuredContent"]["state"], "finished")
        finally:
            import shutil
            shutil.rmtree(job_dir, ignore_errors=True)

    def test_job_wait_times_out(self):
        home = os.path.expanduser("~/.longwatch")
        job_id = "mcp-wait-timeout"
        job_dir = os.path.join(home, "jobs", job_id)
        os.makedirs(job_dir, exist_ok=True)
        with open(os.path.join(job_dir, "status.json"), "w", encoding="utf-8") as f:
            json.dump({"job_id": job_id, "state": "running"}, f)
        try:
            r = mcp_server._handle("tools/call", {
                "name": "job_wait",
                "arguments": {"job_id": job_id, "until": "finished",
                              "timeout": 0.1, "poll_sec": 0.05},
            })
            sc = r["structuredContent"]
            self.assertFalse(sc["ok"])
            self.assertTrue(sc["timed_out"])
        finally:
            import shutil
            shutil.rmtree(job_dir, ignore_errors=True)

    def test_doctor_ok(self):
        r = mcp_server._handle("tools/call", {"name": "doctor", "arguments": {}})
        self.assertIn("ok", r["structuredContent"])
        self.assertIn("checks", r["structuredContent"])

    def test_job_watch_schema_has_new_params(self):
        r = mcp_server._handle("tools/list", {})
        jw = next(t for t in r["tools"] if t["name"] == "job_watch")
        props = jw["inputSchema"]["properties"]
        self.assertIn("expect_artifact", props)
        self.assertIn("progress_file", props)


class TestExitCodeResolution(unittest.TestCase):
    """--expect-artifact 闭环的关键：进程退出后能拿到退出码。"""

    def test_child_exit_code_via_popen_handle(self):
        p = daemon.spawn_child([sys.executable, "-c", "import sys; sys.exit(0)"],
                               stdout=open(os.devnull, "wb"),
                               stderr=open(os.devnull, "wb"))
        try:
            p.wait()
            self.assertEqual(daemon.child_exit_code(p.pid), 0)
        finally:
            daemon._handles.pop(p.pid, None)

    def test_batch_artifact_missing_end_to_end(self):
        # exit 0 但产物缺失 → failed(artifact_missing)，而非永远 running
        tmp = tempfile.mkdtemp()
        p = daemon.spawn_child([sys.executable, "-c", "import sys; sys.exit(0)"],
                               stdout=open(os.devnull, "wb"),
                               stderr=open(os.devnull, "wb"))
        p.wait()
        job_id = "extras-batch-missing"
        spec = {
            "job_id": job_id, "kind": "batch",
            "argv": [sys.executable, "-c", "x"],
            "cwd": os.getcwd(),
            "probes": {"pid": p.pid,
                       "artifact": os.path.join(tmp, "dist", "**", "*.js")},
            "expect_artifact_count": 1,
            "thresholds": {"stall_sec": 900, "startup_grace_sec": 30},
            "started_at": time.time(),
        }
        home = os.path.expanduser("~/.longwatch")
        try:
            job = rounds.start(spec, home, poll_sec=0.1,
                               run_forever=False, exit_on_terminal=True)
            status = json.load(open(job.status_path, encoding="utf-8"))
            self.assertEqual(status["state"], "failed")
            self.assertEqual(status["verdict"]["rule"], "batch.artifact_missing")
            self.assertEqual(status["exit_code"], 0)
        finally:
            daemon._handles.pop(p.pid, None)
            shutil.rmtree(tmp, ignore_errors=True)
            shutil.rmtree(os.path.join(home, "jobs", job_id), ignore_errors=True)

    def test_batch_artifact_ok_end_to_end(self):
        # exit 0 且产物存在 → finished
        tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(tmp, "dist"), exist_ok=True)
        with open(os.path.join(tmp, "dist", "out.js"), "w", encoding="utf-8") as f:
            f.write("x")
        p = daemon.spawn_child([sys.executable, "-c", "import sys; sys.exit(0)"],
                               stdout=open(os.devnull, "wb"),
                               stderr=open(os.devnull, "wb"))
        p.wait()
        job_id = "extras-batch-ok"
        spec = {
            "job_id": job_id, "kind": "batch",
            "argv": [sys.executable, "-c", "x"],
            "cwd": os.getcwd(),
            "probes": {"pid": p.pid,
                       "artifact": os.path.join(tmp, "dist", "*.js")},
            "expect_artifact_count": 1,
            "thresholds": {"stall_sec": 900, "startup_grace_sec": 30},
            "started_at": time.time(),
        }
        home = os.path.expanduser("~/.longwatch")
        try:
            job = rounds.start(spec, home, poll_sec=0.1,
                               run_forever=False, exit_on_terminal=True)
            status = json.load(open(job.status_path, encoding="utf-8"))
            self.assertEqual(status["state"], "finished")
            self.assertEqual(status["verdict"]["rule"], "batch.ok")
        finally:
            daemon._handles.pop(p.pid, None)
            shutil.rmtree(tmp, ignore_errors=True)
            shutil.rmtree(os.path.join(home, "jobs", job_id), ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
