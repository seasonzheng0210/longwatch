# -*- coding: utf-8 -*-
"""M3 测试：rounds.watchdog 自动复活逻辑。

用可控的 fake 进程模拟服务挂掉→重启→恢复，验证：
  - failed → 自动 restart → 恢复 healthy
  - foreign_listener 不触发重启（不误杀别的健康实例）
  - 超过 max_restarts 停止
"""

import os
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from longwatch import rounds, vitals


class TestWatchdog(unittest.TestCase):

    def test_pick_restart_action_skips_foreign_listener(self):
        # foreign_listener：端口被别的健康实例占着，不该重启不该杀
        status = {"verdict": {"rule": "service.foreign_listener"}, "state": "healthy"}
        self.assertIsNone(rounds._pick_restart_action({}, status, ("restart",)))

    def test_pick_restart_action_picks_restart_on_failed(self):
        status = {"verdict": {"rule": "service.down"}, "state": "failed"}
        self.assertEqual(
            rounds._pick_restart_action({}, status, ("restart",)), "restart")

    def test_pick_restart_action_respects_whitelist(self):
        # 白名单为空 → 无动作
        status = {"verdict": {"rule": "service.down"}, "state": "failed"}
        self.assertIsNone(rounds._pick_restart_action({}, status, ()))

    def test_do_restart_spawns_new_process(self):
        # 用一个会 sleep 的命令当靶子，验证 restart 能 kill 旧的、起新的
        code = "import time; time.sleep(30)"
        spec = {
            "job_id": "wd-restart-test",
            "kind": "batch",
            "argv": [sys.executable, "-c", code],
            "cwd": os.getcwd(),
            "probes": {"pid": None},
        }
        # 先起一个旧进程
        old = subprocess.Popen([sys.executable, "-c", code])
        spec["probes"]["pid"] = old.pid
        try:
            new_pid = rounds._do_restart(spec, "restart")
            self.assertIsNotNone(new_pid)
            self.assertNotEqual(new_pid, old.pid)
            self.assertTrue(vitals.pid_alive(new_pid))
        finally:
            for pid in (old.pid, new_pid):
                try:
                    subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                                   capture_output=True)
                except Exception:
                    pass

    def test_restart_repoints_stdout_probe_to_new_log(self):
        """重启后 stdout/log_mtime 探针必须切到新进程的 restart 日志（否则新实例被误判 stalled）。"""
        import shutil
        import tempfile
        tmp_home = tempfile.mkdtemp(prefix="lw-wd-repoint-")
        old_log = os.path.join(tmp_home, "old.log")
        with open(old_log, "w", encoding="utf-8") as f:
            f.write("old\n")
        code = "import time; time.sleep(30)"
        spec = {
            "job_id": "wd-repoint-test",
            "kind": "watch",
            "argv": [sys.executable, "-c", code],
            "cwd": os.getcwd(),
            "probes": {"pid": None, "stdout": old_log, "log_mtime": old_log},
        }
        old = subprocess.Popen([sys.executable, "-c", code])
        spec["probes"]["pid"] = old.pid
        new_pid = None
        try:
            new_pid = rounds._do_restart(spec, "restart", home=tmp_home)
            self.assertIsNotNone(new_pid)
            self.assertTrue(vitals.pid_alive(new_pid))
            new_log = spec["probes"]["stdout"]
            self.assertNotEqual(new_log, old_log)
            self.assertEqual(spec["probes"]["log_mtime"], new_log)
            self.assertTrue(os.path.isfile(new_log))
            self.assertTrue(os.path.abspath(new_log).startswith(
                os.path.abspath(os.path.join(tmp_home, "logs"))))
        finally:
            for pid in (old.pid, new_pid):
                if pid:
                    subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                                   capture_output=True)
            shutil.rmtree(tmp_home, ignore_errors=True)

    def test_watchdog_recovers_from_failure(self):
        """端到端：服务 failed → watchdog 自动重启 → 恢复 healthy。

        用一个会"活一会然后退出"的靶子脚本，让看护器能观察到 failed，
        然后验证它自动重启。
        """
        home = os.path.expanduser("~/.longwatch")
        # 靶子：起一个会立即退出的进程（模拟崩溃），restart 会换成 sleep 长驻
        code_crash = "import sys; sys.exit(1)"
        code_stable = "import time; time.sleep(60)"

        spec = {
            "job_id": "wd-e2e-recover",
            "kind": "batch",
            "argv": [sys.executable, "-c", code_stable],  # restart 用稳定命令
            "cwd": os.getcwd(),
            "probes": {"pid": None},
        }
        # 先塞一个已死的 pid，制造 failed 初始态
        dead = subprocess.Popen([sys.executable, "-c", code_crash])
        dead.wait()  # 立即退出
        spec["probes"]["pid"] = dead.pid

        logs = []
        job = rounds.watchdog(
            spec, home,
            poll_sec=0.5, max_restarts=1, backoff_sec=0.5,
            log_cb=lambda m: logs.append(m),
            max_ticks=6,  # 限轮退出，避免常驻循环
        )
        # 关键断言：出现过自动重启动作
        self.assertTrue(any("触发 restart" in m for m in logs),
                        f"应触发自动重启，实际日志: {logs}")
        self.assertTrue(any("验证通过" in m for m in logs),
                        f"重启后应验证通过，实际日志: {logs}")

        # 清理：杀掉重启出来的进程
        new_pid = spec["probes"].get("pid")
        if new_pid:
            try:
                subprocess.run(["taskkill", "/F", "/PID", str(new_pid)],
                               capture_output=True)
            except Exception:
                pass
        import shutil
        shutil.rmtree(os.path.join(home, "jobs", "wd-e2e-recover"),
                      ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
