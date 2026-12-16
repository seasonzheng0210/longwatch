# -*- coding: utf-8 -*-
"""测试 daemon 模块与 watchdog 的 tick_cb（--verbose 支撑）。

覆盖：
  - breakaway_flags / spawn_child 的 Windows 降级逻辑
  - spawn_child 正常路径能拉起进程
  - rounds.watchdog 的 tick_cb 每轮回调
"""

import os
import subprocess
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from longwatch import daemon, rounds, vitals


class TestDaemon(unittest.TestCase):

    def test_breakaway_flags_nonzero_on_windows(self):
        if sys.platform != "win32":
            self.skipTest("仅 Windows 验证")
        self.assertNotEqual(daemon.breakaway_flags(), 0)

    def test_breakaway_flags_zero_on_posix(self):
        if sys.platform == "win32":
            self.skipTest("仅 POSIX 验证")
        self.assertEqual(daemon.breakaway_flags(), 0)

    def test_spawn_child_spawns_process(self):
        # 起一个 sleep 进程，验证 spawn_child 返回 pid 且进程存活
        code = "import time; time.sleep(30)"
        p = daemon.spawn_child([sys.executable, "-c", code],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            self.assertIsNotNone(p.pid)
            self.assertTrue(vitals.pid_alive(p.pid))
        finally:
            try:
                subprocess.run(["taskkill", "/F", "/PID", str(p.pid)],
                               capture_output=True)
            except Exception:
                pass

    def test_spawn_child_falls_back_on_permission_error(self):
        """从受管 Job 拉起的看护器，breakaway 会 PermissionError，须降级重试。

        模拟：第一次 Popen 抛 PermissionError，第二次（降级后）成功返回。
        """
        if sys.platform != "win32":
            self.skipTest("PermissionError 降级仅 Windows 语义")

        fake_popen = mock.MagicMock()
        real_popen = subprocess.Popen

        def _popen_side_effect(argv, **kwargs):
            if "creationflags" in kwargs and kwargs["creationflags"] & (
                    getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)):
                # 带 breakaway 的第一次尝试 → 抛 PermissionError
                raise PermissionError(5, "Access is denied")
            # 降级后（仅 NO_WINDOW）→ 走真实 Popen
            return real_popen(argv, **kwargs)

        with mock.patch("subprocess.Popen", side_effect=_popen_side_effect):
            code = "import time; time.sleep(30)"
            p = daemon.spawn_child([sys.executable, "-c", code],
                                   stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
        try:
            self.assertIsNotNone(p.pid)
            self.assertTrue(vitals.pid_alive(p.pid))
        finally:
            try:
                subprocess.run(["taskkill", "/F", "/PID", str(p.pid)],
                               capture_output=True)
            except Exception:
                pass


class TestWatchdogTickCb(unittest.TestCase):

    def test_tick_cb_called_each_round(self):
        """tick_cb 每轮巡检后回调（支撑 watch --verbose）。"""
        home = os.path.expanduser("~/.longwatch")
        code = "import time; time.sleep(60)"
        spec = {
            "job_id": "wd-tick-cb",
            "kind": "batch",
            "argv": [sys.executable, "-c", code],
            "cwd": os.getcwd(),
            "probes": {"pid": None},
        }
        # 起一个稳定进程
        p = subprocess.Popen([sys.executable, "-c", code])
        spec["probes"]["pid"] = p.pid

        seen = []
        try:
            job = rounds.watchdog(
                spec, home,
                poll_sec=0.3, max_restarts=1, backoff_sec=0.3,
                tick_cb=lambda j, s: seen.append((j.job_id, s["state"])),
                max_ticks=3,
            )
            self.assertEqual(len(seen), 3)
            self.assertTrue(all(sid == "wd-tick-cb" for sid, _ in seen))
            # batch 健康态是 running/healthy 之一，只要回调到即可
            self.assertTrue(all(s in ("running", "healthy", "finished")
                                for _, s in seen))
        finally:
            try:
                subprocess.run(["taskkill", "/F", "/PID", str(p.pid)],
                               capture_output=True)
            except Exception:
                pass
            import shutil
            shutil.rmtree(os.path.join(home, "jobs", "wd-tick-cb"),
                          ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
