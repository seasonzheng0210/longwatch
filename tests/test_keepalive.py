# -*- coding: utf-8 -*-
"""keepalive 保活逻辑的单元测试。

重点验证两件容易出错的事：
1. 已存在的健康服务要「接管」（--pid）而不是另起一个抢端口；
2. 看护器已在跑时不重复拉起（幂等）。
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from longwatch import keepalive


class TestGuardConfig(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def test_missing_file_returns_empty(self):
        self.assertEqual(keepalive.load_guard(self.home), [])

    def test_invalid_json_returns_empty(self):
        with open(os.path.join(self.home, "guard.json"), "w", encoding="utf-8") as f:
            f.write("{not json")
        self.assertEqual(keepalive.load_guard(self.home), [])

    def test_roundtrip(self):
        entries = [{"job_id": "a", "cmd": ["python", "-m", "http.server", "1"]}]
        path = keepalive.save_guard(entries, self.home)
        self.assertTrue(os.path.isfile(path))
        self.assertEqual(keepalive.load_guard(self.home), entries)


class TestBuildWatchArgv(unittest.TestCase):
    def test_includes_basic_flags(self):
        argv = keepalive.build_watch_argv({
            "job_id": "svc", "kind": "service", "port": 8877,
            "health": "http://127.0.0.1:8877/", "interval": 3,
            "cmd": ["python", "serve.py", "8877"],
        })
        self.assertIn("watch", argv)
        self.assertIn("--port", argv)
        self.assertIn("8877", argv)
        self.assertIn("--health", argv)
        self.assertIn("--interval", argv)
        # -- 分隔符之后必须是业务命令
        self.assertEqual(argv[argv.index("--") + 1:], ["python", "serve.py", "8877"])

    def test_pid_becomes_attach_mode(self):
        argv = keepalive.build_watch_argv({
            "job_id": "svc", "port": 8877, "pid": 4242,
            "cmd": ["python", "serve.py"],
        })
        self.assertIn("--pid", argv)
        self.assertIn("4242", argv)


class TestAdoptPid(unittest.TestCase):
    """服务已活着时应该接管，而不是再起一个抢端口。"""

    def test_healthy_service_is_adopted(self):
        with mock.patch.object(keepalive.vitals, "port_owner_pid", return_value=1234), \
             mock.patch.object(keepalive.vitals, "http_health", return_value=200):
            self.assertEqual(keepalive.adopt_pid({"port": 8877, "health": "http://x/"}), 1234)

    def test_unhealthy_service_not_adopted(self):
        with mock.patch.object(keepalive.vitals, "port_owner_pid", return_value=1234), \
             mock.patch.object(keepalive.vitals, "http_health", return_value=500):
            self.assertIsNone(keepalive.adopt_pid({"port": 8877, "health": "http://x/"}))

    def test_no_port_returns_none(self):
        self.assertIsNone(keepalive.adopt_pid({"job_id": "x"}))


class TestCheckOnce(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def _write_pid(self, job_id, pid):
        d = os.path.join(self.home, "jobs", job_id)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "watchdog.pid"), "w", encoding="utf-8") as f:
            f.write(str(pid))

    def test_alive_watchdog_not_restarted(self):
        keepalive.save_guard([{"job_id": "j1", "cmd": ["x"]}], self.home)
        self._write_pid("j1", os.getpid())  # 当前进程一定活着
        with mock.patch.object(keepalive, "spawn_watch") as sp:
            r = keepalive.check_once(self.home)
        sp.assert_not_called()
        self.assertEqual(len(r["alive"]), 1)
        self.assertTrue(r["ok"])

    def test_missing_watchdog_is_spawned(self):
        keepalive.save_guard([{"job_id": "j2", "cmd": ["x"]}], self.home)
        # 第一次查：看护器不在（None）→ 应拉起；拉起后再查：返回新 pid 确认成功
        with mock.patch.object(keepalive, "spawn_watch", return_value=999) as sp, \
             mock.patch.object(keepalive, "watchdog_pid", side_effect=[None, 999]), \
             mock.patch.object(keepalive.time, "sleep", return_value=None):
            r = keepalive.check_once(self.home)
        sp.assert_called_once()
        self.assertEqual(len(r["restarted"]), 1)
        self.assertTrue(r["ok"])

    def test_check_only_does_not_spawn(self):
        keepalive.save_guard([{"job_id": "j3", "cmd": ["x"]}], self.home)
        with mock.patch.object(keepalive, "spawn_watch") as sp:
            r = keepalive.check_once(self.home, spawn=False)
        sp.assert_not_called()
        self.assertFalse(r["ok"])
        self.assertEqual(len(r["failed"]), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
