# -*- coding: utf-8 -*-
"""install.py（一键安装 / 卸载）的单元测试。"""

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import install  # noqa: E402


class TestGeneratedArtifacts(unittest.TestCase):
    def test_bat_is_gbk_crlf_without_chcp(self):
        text = install.build_bat_text(r"C:\repo", r"C:\Python314\pythonw.exe", r"C:\Users\x\.longwatch")
        self.assertIn(install.MARKER, text)
        self.assertIn('cd /d "C:\\repo"', text)
        self.assertIn("PYTHONIOENCODING=utf-8", text)
        self.assertIn("-m longwatch.keepalive", text)
        self.assertNotIn("chcp", text.lower())
        self.assertIn("\r\n", text)
        # cmd 按 ANSI 解析，必须能用 gbk 编码无损落盘
        raw = text.encode("gbk")
        self.assertIn(b"\r\n", raw)
        self.assertTrue(text.endswith("\r\n"))

    def test_systemd_units(self):
        svc, tmr = install.build_systemd_units("/opt/longwatch", "/usr/bin/python3")
        self.assertIn("ExecStart=/usr/bin/python3 -m longwatch.keepalive", svc)
        self.assertIn("WorkingDirectory=/opt/longwatch", svc)
        self.assertIn("OnUnitActiveSec=5min", tmr)
        self.assertIn("WantedBy=timers.target", tmr)

    def test_launchd_plist(self):
        plist = install.build_launchd_plist("/opt/longwatch", "/usr/bin/python3")
        self.assertIn("com.longwatch.keepalive", plist)
        self.assertIn("<integer>300</integer>", plist)
        self.assertIn("longwatch.keepalive", plist)


class TestDryRun(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.home = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)
        shutil.rmtree(self.home, ignore_errors=True)

    def test_windows_install_dry_run_writes_nothing(self):
        with mock.patch.object(install, "_run", return_value=0) as run:
            rc = install.install_windows(self.root, self.home, dry=True, start=True)
        self.assertEqual(rc, 0)
        self.assertFalse((self.home / "keepalive.bat").exists())
        self.assertTrue(run.called)

    def test_uninstall_dry_run_keeps_files(self):
        bat = self.home / "keepalive.bat"
        bat.write_text("x", encoding="utf-8")
        with mock.patch.object(install, "_run", return_value=0):
            rc = install.uninstall(self.home, dry=True)
        self.assertEqual(rc, 0)
        self.assertTrue(bat.exists())


class TestPythonw(unittest.TestCase):
    def test_pythonw_prefers_sibling_pythonw_on_windows(self):
        with mock.patch.object(os, "name", "nt"):
            # 仅在真的存在 pythonw.exe 的 Windows 上验证
            pw = Path(sys.executable).with_name("pythonw.exe")
            if pw.is_file():
                self.assertTrue(install._pythonw().lower().endswith("pythonw.exe"))

    def test_pythonw_fallback_is_current_interpreter(self):
        with mock.patch.object(os, "name", "posix"):
            self.assertEqual(install._pythonw(), str(sys.executable))


if __name__ == "__main__":
    unittest.main(verbosity=2)
