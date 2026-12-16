# -*- coding: utf-8 -*-
"""M1 回归测试：用真实日志现象做 fixture，验证核心判定。

覆盖设计文档 §12 的回归用例：
    service-exit-nonzero-but-healthy  -> healthy (service.exit_ignored)
    service-duplicate-start           -> failed (service.down) + port_in_use 桶
    batch-stdout-silent               -> stalled (batch.stalled)
    batch-artifact-missing            -> failed (batch.artifact_missing)
    service-foreign-listener          -> degraded (service.unhealthy_alive)
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from longwatch import fingerprint as fp
from longwatch import triage
from longwatch import vitals


class TestFingerprint(unittest.TestCase):

    def test_silence_suppressed(self):
        f = fp.Fingerprinter()
        f.ingest("Traceback ... ConnectionAbortedError")
        f.ingest("[WinError 10053] 远程主机强迫关闭了一个现有的连接")
        s = f.summary()
        self.assertEqual(s["suppressed_lines"], 2)
        self.assertEqual(s["unknown_lines"], 0)

    def test_port_in_use_named(self):
        f = fp.Fingerprinter()
        f.ingest("OSError: [Errno 98] Address already in use")
        s = f.summary()
        # 归入 named 桶，不进 unknown
        self.assertEqual(s["unknown_lines"], 0)
        self.assertTrue(any(r["class"] == "port_in_use" for r in s["named_fingerprints"]))

    def test_unknown_kept(self):
        f = fp.Fingerprinter()
        f.ingest("Something totally unexpected happened here")
        s = f.summary()
        self.assertEqual(s["unknown_lines"], 1)

    def test_folding_30kb_to_summary(self):
        # 模拟 1847 行相同 traceback 折叠为 1 个指纹
        f = fp.Fingerprinter()
        line = "Exception occurred during processing of request from ('127.0.0.1', 5889)"
        for _ in range(1847):
            f.ingest(line)
        s = f.summary()
        # 该行不含 silence token，但含 ip，归 unknown → 折叠为 1 个指纹
        self.assertEqual(s["unknown_lines"], 1847)
        self.assertEqual(len(s["unknown_fingerprints"]), 1)
        self.assertEqual(s["unknown_fingerprints"][0]["count"], 1847)


class TestTriage(unittest.TestCase):

    def test_service_exit_nonzero_but_healthy(self):
        # 核心修复点：exitCode=1 但 health ok -> healthy
        probe = {"pid_alive": True, "port_listening": True, "http_status": 200}
        v = triage.judge("service", probe, exit_code=1,
                         thresholds={}, elapsed_sec=100)
        self.assertEqual(v["state"], "healthy")
        self.assertEqual(v["rule"], "service.exit_ignored")
        self.assertFalse(v["needs_attention"])

    def test_service_down(self):
        probe = {"pid_alive": False, "port_listening": False, "http_status": 0}
        v = triage.judge("service", probe, exit_code=1,
                         thresholds={}, elapsed_sec=100)
        self.assertEqual(v["state"], "failed")
        self.assertEqual(v["rule"], "service.down")
        self.assertTrue(v["needs_attention"])

    def test_service_unhealthy_alive(self):
        # 进程在但业务不通 -> degraded（foreign_listener / 假死）
        probe = {"pid_alive": True, "port_listening": False, "http_status": 0}
        v = triage.judge("service", probe, exit_code=None,
                         thresholds={}, elapsed_sec=100)
        self.assertEqual(v["state"], "degraded")

    def test_service_foreign_listener_healthy(self):
        # 端口被别的健康实例占着 -> foreign_listener（info，不告警）
        probe = {
            "pid_alive": False,  # 自己没起来
            "port_listening": True,
            "http_status": 200,  # 但端口上有健康实例在服务
            "port_owner_pid": 12345,
            "port_owned_by_me": False,
        }
        v = triage.judge("service", probe, exit_code=1,
                         thresholds={}, elapsed_sec=10)
        self.assertEqual(v["rule"], "service.foreign_listener")
        self.assertFalse(v["needs_attention"])

    def test_service_port_conflict(self):
        # 端口被占且对方业务不通 -> port_conflict（真冲突，要告警）
        probe = {
            "pid_alive": False,
            "port_listening": True,
            "http_status": 0,  # 端口通但 HTTP 不通
            "port_owner_pid": 12345,
            "port_owned_by_me": False,
        }
        v = triage.judge("service", probe, exit_code=1,
                         thresholds={}, elapsed_sec=10)
        self.assertEqual(v["rule"], "service.port_conflict")
        self.assertTrue(v["needs_attention"])

    def test_batch_stalled(self):
        probe = {"log_age_sec": 1000, "stdout_delta": 0, "cpu_delta": 0}
        v = triage.judge("batch", probe, exit_code=None,
                         thresholds={"stall_sec": 900}, elapsed_sec=1200)
        self.assertEqual(v["state"], "stalled")
        self.assertEqual(v["rule"], "batch.stalled")

    def test_batch_artifact_missing(self):
        probe = {"expect_artifact_count": 3, "artifact_count": 0}
        v = triage.judge("batch", probe, exit_code=0,
                         thresholds={}, elapsed_sec=50)
        self.assertEqual(v["state"], "failed")
        self.assertEqual(v["rule"], "batch.artifact_missing")

    def test_batch_ok(self):
        probe = {"expect_artifact_count": 3, "artifact_count": 3}
        v = triage.judge("batch", probe, exit_code=0,
                         thresholds={}, elapsed_sec=50)
        self.assertEqual(v["state"], "finished")


class TestVitals(unittest.TestCase):

    def test_port_listening_current_process(self):
        # 起一个本地 socket 验证 port_listening 返回 True
        import socket, threading
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        def serve():
            srv.accept()
        t = threading.Thread(target=serve, daemon=True)
        t.start()
        try:
            self.assertTrue(vitals.port_listening(port))
        finally:
            srv.close()

    def test_pid_alive_self(self):
        self.assertTrue(vitals.pid_alive(os.getpid()))

    def test_pid_alive_garbage(self):
        self.assertFalse(vitals.pid_alive(99999999))


if __name__ == "__main__":
    unittest.main(verbosity=2)
