# -*- coding: utf-8 -*-
"""M2.5 测试：MCP server 的协议行为（不经过 stdio，直接驱动 _handle）。

模拟 agent 的标准调用序列：initialize → tools/list → tools/call。
"""

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from longwatch import mcp_server, rounds, vitals


class TestMCPServer(unittest.TestCase):

    def test_initialize(self):
        r = mcp_server._handle("initialize", {})
        self.assertEqual(r["protocolVersion"], "2025-06-18")
        self.assertIn("tools", r["capabilities"])
        self.assertEqual(r["serverInfo"]["name"], "longwatch")

    def test_tools_list_contains_job_list_and_status(self):
        r = mcp_server._handle("tools/list", {})
        names = [t["name"] for t in r["tools"]]
        self.assertIn("job_list", names)
        self.assertIn("job_status", names)
        self.assertIn("job_events", names)
        self.assertIn("job_act", names)
        self.assertIn("job_watch", names)
        # 每个工具都有 inputSchema
        for t in r["tools"]:
            self.assertIn("inputSchema", t)
            self.assertIn("description", t)

    def test_tools_call_unknown_tool_raises(self):
        with self.assertRaises(KeyError):
            mcp_server._handle("tools/call", {"name": "nope"})

    def test_unsupported_method_raises(self):
        with self.assertRaises(KeyError):
            mcp_server._handle("some/unknown", {})

    def test_job_list_and_status_end_to_end(self):
        # 写一个 fake 任务状态，验证 job_list / job_status 能读到
        home = os.path.expanduser("~/.longwatch")
        job_id = "service-test-mcp-serve"
        job_dir = os.path.join(home, "jobs", job_id)
        os.makedirs(job_dir, exist_ok=True)
        status = {
            "job_id": job_id, "kind": "service", "state": "healthy",
            "elapsed_ms": 12345, "needs_attention": False,
            "verdict": {"rule": "service.health_ok", "confidence": 1.0},
            "probes": {"pid_alive": True, "http_status": 200},
        }
        with open(os.path.join(job_dir, "status.json"), "w", encoding="utf-8") as f:
            json.dump(status, f, ensure_ascii=False)

        try:
            # tools/call job_list
            r = mcp_server._handle("tools/call", {"name": "job_list", "arguments": {}})
            self.assertFalse(r["isError"])
            self.assertIn("content", r)
            jobs = r["structuredContent"]["jobs"]
            self.assertTrue(any(j["job_id"] == job_id for j in jobs))

            # tools/call job_status
            r2 = mcp_server._handle("tools/call",
                                    {"name": "job_status", "arguments": {"job_id": job_id}})
            st = r2["structuredContent"]
            self.assertEqual(st["state"], "healthy")
            self.assertEqual(st["verdict"]["rule"], "service.health_ok")

            # job_status 不存在
            r3 = mcp_server._handle("tools/call",
                                    {"name": "job_status", "arguments": {"job_id": "nope"}})
            self.assertIn("error", r3["structuredContent"])
        finally:
            import shutil
            shutil.rmtree(job_dir, ignore_errors=True)

    def test_job_act_no_spec_rejected(self):
        # 没有 spec.json 的任务不能写侧操作
        home = os.path.expanduser("~/.longwatch")
        job_dir = os.path.join(home, "jobs", "no-spec-job")
        os.makedirs(job_dir, exist_ok=True)
        try:
            r = mcp_server._handle("tools/call", {
                "name": "job_act",
                "arguments": {"job_id": "no-spec-job", "action": "restart"},
            })
            self.assertFalse(r["structuredContent"]["ok"])
            self.assertIn("no spec", r["structuredContent"]["reason"])
        finally:
            import shutil
            shutil.rmtree(job_dir, ignore_errors=True)

    def test_job_act_unauthorized_action_rejected(self):
        # kill_foreign_listener 默认不在白名单 → 被拒绝，且不执行
        home = os.path.expanduser("~/.longwatch")
        job_dir = os.path.join(home, "jobs", "auth-job")
        os.makedirs(job_dir, exist_ok=True)
        spec = {
            "job_id": "auth-job", "kind": "service",
            "argv": ["python", "serve_videos.py", "8899"],
            "probes": {"pid": 999999, "port": 8899},
        }
        with open(os.path.join(job_dir, "spec.json"), "w", encoding="utf-8") as f:
            json.dump(spec, f, ensure_ascii=False)
        try:
            old_allow = os.environ.get("LONGWATCH_T1_ALLOW")
            os.environ["LONGWATCH_T1_ALLOW"] = "restart"  # 只放行 restart
            r = mcp_server._handle("tools/call", {
                "name": "job_act",
                "arguments": {"job_id": "auth-job", "action": "kill_foreign_listener"},
            })
            self.assertFalse(r["structuredContent"]["ok"])
            self.assertIn("not allowed", r["structuredContent"]["reason"])
            if old_allow is None:
                del os.environ["LONGWATCH_T1_ALLOW"]
            else:
                os.environ["LONGWATCH_T1_ALLOW"] = old_allow
        finally:
            import shutil
            shutil.rmtree(job_dir, ignore_errors=True)

    def test_job_act_whitelist_reads_env(self):
        # 白名单从环境变量读取，默认只有 restart
        self.assertIn("restart", mcp_server._allowed_actions())
        self.assertNotIn("kill_foreign_listener", mcp_server._allowed_actions())


if __name__ == "__main__":
    unittest.main(verbosity=2)
