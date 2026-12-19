# -*- coding: utf-8 -*-
"""autopilot 动态发现看护（WorkBuddy 派发端口，不写死端口）的单元测试。

注入假进程快照 / 假服务列表 / 假重启函数，不依赖真实机器布局。
"""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from longwatch import autopilot, keepalive, vitals


def _tree():
    """假进程表：WorkBuddy-app(100) → bash(101) → python(102, 监听 8899)。
    另有 WorkBuddy 内置 node 扩展(103, 监听 19000)、系统服务(200, 监听 135)、
    以及父链已断（父进程不在表里）但 cmdline 在 .workbuddy 下的 review_server(300)。"""
    procs = {
        100: {"pid": 100, "ppid": 4, "name": "WorkBuddy-app.exe",
              "exe": r"C:\Program Files\WorkBuddyCN\versions\5.13.1\WorkBuddy-app.exe",
              "cmdline": [r"C:\Program Files\WorkBuddyCN\versions\5.13.1\WorkBuddy-app.exe"],
              "cwd": "", "create_time": 1.0},
        101: {"pid": 101, "ppid": 100, "name": "bash.exe", "exe": r"C:\Program Files\Git\usr\bin\bash.exe",
              "cmdline": ["bash", "-c", "python serve_demo.py 8899 &"], "cwd": "", "create_time": 2.0},
        102: {"pid": 102, "ppid": 101, "name": "python.exe", "exe": r"C:\Python314\python.exe",
              "cmdline": [r"C:\Python314\python.exe", "serve_demo.py", "8899"], "cwd": "", "create_time": 3.0},
        103: {"pid": 103, "ppid": 100, "name": "node.exe", "exe": r"C:\Users\x\.workbuddy\binaries\node\22\node.exe",
              "cmdline": [r"C:\Users\x\.workbuddy\binaries\node\22\node.exe",
                          r"C:\Program Files\WorkBuddyCN\versions\5.13.1\resources\app.asar.unpacked\resources\extensions\edge-sync\server\index.cjs"],
              "cwd": r"C:\Program Files\WorkBuddyCN\versions\5.13.1", "create_time": 4.0},
        200: {"pid": 200, "ppid": 4, "name": "svchost.exe", "exe": r"C:\Windows\System32\svchost.exe",
              "cmdline": ["svchost.exe", "-k", "RPCSS"], "cwd": "", "create_time": 1.0},
        300: {"pid": 300, "ppid": 26684, "name": "python.exe", "exe": r"C:/Python314/python.exe",
              "cmdline": ["C:/Python314/python.exe",
                          r"C:/Users/Administrator/.workbuddy/skills/calf-pipeline/scripts/review_server.py",
                          "--port", "8922"], "cwd": r"C:\Users\Administrator\.workbuddy\calf_work",
              "create_time": 5.0},
        400: {"pid": 400, "ppid": 9999, "name": "python.exe", "exe": r"C:\Python314\python.exe",
              "cmdline": [r"C:\Python314\python.exe", r"D:\tools\my_server.py", "9999"],
              "cwd": r"D:\tools", "create_time": 6.0},
    }
    listening = {
        102: {8899},
        103: {19000},
        200: {135},
        300: {8922},
        400: {9999},
    }
    return procs, listening


def svc(pid, port, cmdline=None, name="python.exe"):
    return {"pid": pid, "name": name, "exe": r"C:\Python314\python.exe",
            "cmdline": cmdline if cmdline is not None else ["python", "serve.py", str(port)],
            "cwd": "", "ports": [port], "create_time": float(pid)}


class TestIsWorkBuddyDispatched(unittest.TestCase):
    def setUp(self):
        self.procs, _ = _tree()
        self.wb_home = os.path.expanduser("~/.workbuddy")

    def test_descendant_via_shell_is_dispatched(self):
        """bash → python（经 shell 派发）也算 WorkBuddy 派发。"""
        self.assertTrue(autopilot.is_workbuddy_dispatched(
            self.procs[102], self.procs, wb_home=self.wb_home))

    def test_root_itself_excluded(self):
        self.assertFalse(autopilot.is_workbuddy_dispatched(
            self.procs[100], self.procs, wb_home=self.wb_home))

    def test_builtin_node_extension_excluded(self):
        """WorkBuddyCN\\versions 下的内置 extension 不算业务服务。"""
        self.assertFalse(autopilot.is_workbuddy_dispatched(
            self.procs[103], self.procs, wb_home=self.wb_home))

    def test_system_process_excluded(self):
        self.assertFalse(autopilot.is_workbuddy_dispatched(
            self.procs[200], self.procs, wb_home=self.wb_home))

    def test_path_under_workbuddy_home_matches_even_if_parent_dead(self):
        """父链已断（父进程不存在）时，靠 cmdline/cwd 里的 .workbuddy 路径识别。"""
        self.assertTrue(autopilot.is_workbuddy_dispatched(
            self.procs[300], self.procs, wb_home=self.wb_home))

    def test_unrelated_service_excluded(self):
        self.assertFalse(autopilot.is_workbuddy_dispatched(
            self.procs[400], self.procs, wb_home=self.wb_home))

    def test_self_process_excluded(self):
        p = {"pid": 500, "ppid": 1, "name": "python.exe", "exe": r"C:\Python314\python.exe",
             "cmdline": ["python", "-m", "longwatch.autopilot"], "cwd": "", "create_time": 0}
        self.assertFalse(autopilot.is_workbuddy_dispatched(p, {500: p}, wb_home=self.wb_home))

    def test_longwatch_restart_log_not_matched_by_name_alone(self):
        """名字叫 python 且在 .workbuddy 下但不是监听服务的父链——交给上层端口过滤。"""
        p = {"pid": 501, "ppid": 1, "name": "python.exe", "exe": r"C:\Python314\python.exe",
             "cmdline": ["python", r"C:\Users\Administrator\.workbuddy\spaces\x\serve.py"],
             "cwd": "", "create_time": 0}
        self.assertTrue(autopilot.is_workbuddy_dispatched(p, {501: p}, wb_home=self.wb_home))


    def test_downloader_like_aria2c_excluded_even_with_wb_cwd(self):
        # 实证：用户自跑的 aria2c RPC（--conf-path）cwd 落在 ~/.workbuddy/<session> 被误接管
        p = {"pid": 6001, "ppid": 1, "name": "aria2c.exe",
             "exe": r"C:\Users\Administrator\aria2\aria2c.exe",
             "cmdline": [r"C:\Users\Administrator\aria2\aria2c.exe",
                         "--conf-path=C:\\Users\\Administrator\\aria2\\conf\\aria2.conf"],
             "cwd": os.path.join(self.wb_home, "2026-12-19-14-42-04")}
        self.assertFalse(autopilot.is_workbuddy_dispatched(
            p, {6001: p}, wb_home=self.wb_home))
        self.assertFalse(autopilot.entry_still_eligible({
            "port": 16800, "name": "aria2c.exe",
            "exe": p["exe"], "argv": p["cmdline"],
            "cwd": os.path.join(self.wb_home, "2026-12-19-14-42-04")},
            wb_home=self.wb_home))
        self.assertTrue(autopilot._helper_like(p))
        # aria2 的 python 包装（pythonw .../aria2/launcher.py，监听 RPC 端口 8201）
        q = {"pid": 6002, "ppid": 1, "name": "pythonw.exe",
             "exe": r"C:\Python314\pythonw.exe",
             "cmdline": [r"C:\Python314\pythonw.exe",
                         "C:/Users/Administrator/aria2/launcher.py"],
             "cwd": os.path.join(self.wb_home, "2026-12-19-14-42-04")}
        self.assertTrue(autopilot._is_downloader(q))
        self.assertFalse(autopilot.is_workbuddy_dispatched(
            q, {6002: q}, wb_home=self.wb_home))
        self.assertFalse(autopilot.entry_still_eligible({
            "port": 8201, "name": "pythonw.exe", "exe": q["exe"],
            "argv": q["cmdline"], "cwd": q["cwd"]}, wb_home=self.wb_home))


class TestDiscoverListening(unittest.TestCase):
    def setUp(self):
        self.procs, self.listening = _tree()
        self.wb_home = os.path.expanduser("~/.workbuddy")

    def test_only_workbuddy_dispatched_listeners(self):
        res = autopilot.discover_listening(procs=self.procs, listening=self.listening,
                                           wb_home=self.wb_home)
        pids = [s["pid"] for s in res]
        self.assertEqual(pids, [102, 300])
        self.assertEqual(res[0]["ports"], [8899])
        self.assertEqual(res[1]["ports"], [8922])

    def test_sorted_by_create_time(self):
        res = autopilot.discover_listening(procs=self.procs, listening=self.listening,
                                           wb_home=self.wb_home)
        self.assertLessEqual(res[0]["create_time"], res[1]["create_time"])

    def test_injected_root_names_switch_platform(self):
        procs = {
            1: {"pid": 1, "ppid": 0, "name": "Cursor.exe", "exe": r"C:\Cursor\Cursor.exe",
                "cmdline": ["Cursor.exe"], "cwd": "", "create_time": 1.0},
            2: {"pid": 2, "ppid": 1, "name": "python.exe", "exe": r"C:\Python314\python.exe",
                "cmdline": ["python", "x.py"], "cwd": "", "create_time": 2.0},
        }
        res = autopilot.discover_listening(procs=procs, listening={2: {8800}},
                                           roots=("Cursor.exe",), wb_home="/nonexistent-wb")
        self.assertEqual([s["pid"] for s in res], [2])


class _Base(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.alive = set()
        self.patches = [
            mock.patch.object(vitals, "pid_alive", side_effect=lambda pid: pid in self.alive),
            mock.patch.object(vitals, "port_listening",
                              side_effect=lambda port, *a, **k: self._is_listening(port)),
            mock.patch.object(vitals, "port_owner_pid",
                              side_effect=lambda port: self._owner(port)),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        shutil.rmtree(self.home, ignore_errors=True)

    # 子类可覆盖
    def _is_listening(self, port):
        return getattr(self, "port_open", False)

    def _owner(self, port):
        return getattr(self, "owner", None)


class TestAdoptAndHealthy(_Base):
    def test_adopt_then_healthy_and_idempotent(self):
        self.alive = {4001}
        self.port_open = True
        self.owner = 4001
        calls = []

        def disc():
            calls.append(1)
            return [svc(4001, 8899)]

        ap = autopilot.AutoPilot(home=self.home, discover_fn=disc,
                                 ports_managed_fn=lambda h: set(),
                                 sleep_fn=lambda s: None)
        rep = ap.step()
        self.assertEqual(len(rep["adopted"]), 1)
        self.assertEqual(rep["adopted"][0]["job_id"], "wb-8899")
        self.assertIn("wb-8899", ap.entries)
        self.assertEqual(rep["states"]["wb-8899"], "healthy")
        spec = json.load(open(os.path.join(self.home, "jobs", "wb-8899", "spec.json"),
                              encoding="utf-8"))
        self.assertEqual(spec["probes"], {"pid": 4001, "port": 8899})
        self.assertTrue(spec["restartable"])
        self.assertTrue(spec["auto_discovered"])
        st = json.load(open(os.path.join(self.home, "jobs", "wb-8899", "status.json"),
                            encoding="utf-8"))
        self.assertEqual(st["state"], "healthy")
        self.assertEqual(st["verdict"]["rule"], "service.health_ok")

        # 第二轮：同一 pid 仍在 → 不重复接管
        rep2 = ap.step()
        self.assertEqual(rep2["adopted"], [])
        self.assertEqual(len(ap.entries), 1)
        # 状态落盘
        state = json.load(open(os.path.join(self.home, "auto", "state.json"), encoding="utf-8"))
        self.assertIn("wb-8899", state["tracked"])

    def test_managed_port_skipped(self):
        self.alive = {4001}
        self.port_open = True
        self.owner = 4001
        ap = autopilot.AutoPilot(home=self.home, discover_fn=lambda: [svc(4001, 8899)],
                                 ports_managed_fn=lambda h: {8899},
                                 sleep_fn=lambda s: None)
        rep = ap.step()
        self.assertEqual(rep["adopted"], [])
        self.assertEqual(ap.entries, {})

    def test_no_argv_is_not_restartable(self):
        self.alive = {4001}
        self.port_open = True
        self.owner = 4001
        ap = autopilot.AutoPilot(home=self.home, discover_fn=lambda: [svc(4001, 8899, cmdline=[])],
                                 ports_managed_fn=lambda h: set(),
                                 sleep_fn=lambda s: None)
        ap.step()
        spec = json.load(open(os.path.join(self.home, "jobs", "wb-8899", "spec.json"),
                              encoding="utf-8"))
        self.assertFalse(spec["restartable"])
        self.assertFalse(spec["auto_discovered"] and spec["restartable"])


class TestRestartAndRetire(_Base):
    def _make(self, restart_fn=None, **kw):
        def disc():
            # 动态反映当前监听者（重启后是新 pid；服务死着时没有发现结果）
            if getattr(self, "port_open", False) and getattr(self, "owner", None):
                return [svc(self.owner, 8899)]
            return []

        ap = autopilot.AutoPilot(home=self.home, discover_fn=disc,
                                 ports_managed_fn=lambda h: set(),
                                 restart_fn=restart_fn,
                                 sleep_fn=lambda s: None,
                                 backoff=kw.get("backoff", 0.0),
                                 max_restarts=kw.get("max_restarts", 3),
                                 verify_timeout=kw.get("verify_timeout", 5.0))
        return ap

    def test_dead_service_restarted_and_verified(self):
        self.alive = {4001}
        self.port_open = True
        self.owner = 4001
        ap = self._make()
        ap.step()  # adopt healthy

        # 服务被杀
        self.alive.clear()
        self.port_open = False
        self.owner = None

        def restart(entry):
            self.alive.add(5555)
            self.port_open = True
            self.owner = 5555
            return 5555

        ap._restart_proc = restart
        rep = ap.step()
        self.assertEqual([r["job_id"] for r in rep["restarted"]], ["wb-8899"])
        self.assertEqual(ap.entries["wb-8899"]["pid"], 5555)
        self.assertEqual(ap.entries["wb-8899"]["restarts"], 1)
        # states 是重启前那一轮 tick 的观测值（failed）；重启结果看 restarted/next tick
        self.assertEqual(rep["states"]["wb-8899"], "failed")
        spec = json.load(open(os.path.join(self.home, "jobs", "wb-8899", "spec.json"),
                              encoding="utf-8"))
        self.assertEqual(spec["probes"]["pid"], 5555)

        # 下一轮：新 pid 健康 → 状态转 healthy，且计数清零
        rep2 = ap.step()
        self.assertEqual(rep2["states"]["wb-8899"], "healthy")
        self.assertEqual(ap.entries["wb-8899"]["restarts"], 0)

    def test_exit_zero_retires_without_restart(self):
        self.alive = {4001}
        self.port_open = True
        self.owner = 4001
        ap = self._make()
        ap.step()
        self.alive.clear()
        self.port_open = False
        self.owner = None
        with mock.patch.object(vitals, "pid_exit_code", return_value=0):
            rep = ap.step()
        self.assertEqual(rep["restarted"], [])
        self.assertEqual([r["job_id"] for r in rep["retired"]], ["wb-8899"])
        self.assertEqual(ap.entries, {})
        self.assertFalse(os.path.exists(os.path.join(self.home, "jobs", "wb-8899")))
        archived = os.listdir(os.path.join(self.home, "retired_jobs"))
        self.assertTrue(any(n.startswith("wb-8899-") for n in archived))

    def test_max_restarts_retires(self):
        self.alive = {4001}
        self.port_open = True
        self.owner = 4001
        ap = self._make()
        ap.step()
        self.alive.clear()
        self.port_open = False
        self.owner = None
        ap.entries["wb-8899"]["restarts"] = 3  # 已用尽
        ap._restart_proc = lambda e: self.fail("不应再重启")
        rep = ap.step()
        self.assertEqual(rep["restarted"], [])
        self.assertEqual(len(rep["retired"]), 1)
        self.assertIn("上限", rep["retired"][0]["reason"])

    def test_backoff_skips_restart(self):
        self.alive = {4001}
        self.port_open = True
        self.owner = 4001
        ap = self._make(backoff=10.0)
        now = time.time() + 1000
        ap.step(now=now)
        self.alive.clear()
        self.port_open = False
        self.owner = None
        ap.entries["wb-8899"]["last_restart_at"] = now
        rep = ap.step(now=now + 1)
        self.assertEqual(rep["restarted"], [])
        self.assertIn("wb-8899", ap.entries)  # 仍在管，只是退避窗口内不动

    def test_no_argv_retires_on_failure(self):
        self.alive = {4001}
        self.port_open = True
        self.owner = 4001
        ap = autopilot.AutoPilot(home=self.home,
                                 discover_fn=lambda: [svc(4001, 8899, cmdline=[])],
                                 ports_managed_fn=lambda h: set(),
                                 sleep_fn=lambda s: None)
        ap.step()
        self.alive.clear()
        self.port_open = False
        self.owner = None
        rep = ap.step()
        self.assertEqual(len(rep["retired"]), 1)
        self.assertIn("argv", rep["retired"][0]["reason"])

    def test_verify_timeout_counts_as_failed_but_keeps_restarting_next_round(self):
        self.alive = {4001}
        self.port_open = True
        self.owner = 4001
        ap = self._make(verify_timeout=0.05)
        ap.step()

        self.alive.clear()
        self.port_open = False
        self.owner = None
        ap._restart_proc = lambda e: 7777  # 起来了但从不监听端口
        rep = ap.step()
        self.assertEqual(rep["restarted"], [])
        self.assertEqual(rep["failed"][0]["reason"], "verify timeout")
        self.assertEqual(ap.entries["wb-8899"]["pid"], 7777)
        self.assertEqual(ap.entries["wb-8899"]["restarts"], 1)


class TestPortsManagedElsewhere(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def test_guard_ports_counted(self):
        keepalive.save_guard([{"job_id": "label-8878", "port": 8878}], self.home)
        self.assertIn(8878, autopilot.ports_managed_elsewhere(self.home))

    def test_live_watchdog_job_counted_dead_not(self):
        # 活看护器（当前进程 pid 一定活着）
        d = os.path.join(self.home, "jobs", "manual-1")
        os.makedirs(d)
        with open(os.path.join(d, "watchdog.pid"), "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
        with open(os.path.join(d, "spec.json"), "w", encoding="utf-8") as f:
            json.dump({"probes": {"port": 8801}}, f)
        # 死看护器（不可能的 pid）
        d2 = os.path.join(self.home, "jobs", "manual-2")
        os.makedirs(d2)
        with open(os.path.join(d2, "watchdog.pid"), "w", encoding="utf-8") as f:
            f.write("999999")
        with open(os.path.join(d2, "spec.json"), "w", encoding="utf-8") as f:
            json.dump({"probes": {"port": 8802}}, f)
        # wb-* 自己的 job 不算「别处」
        d3 = os.path.join(self.home, "jobs", "wb-8803")
        os.makedirs(d3)
        with open(os.path.join(d3, "watchdog.pid"), "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
        with open(os.path.join(d3, "spec.json"), "w", encoding="utf-8") as f:
            json.dump({"probes": {"port": 8803}}, f)

        ports = autopilot.ports_managed_elsewhere(self.home)
        self.assertIn(8801, ports)
        self.assertNotIn(8802, ports)
        self.assertNotIn(8803, ports)


class TestEnsureAutopilot(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def test_missing_pid_returns_none(self):
        self.assertIsNone(keepalive.autopilot_pid(self.home))

    def test_alive_pid_file_read(self):
        with open(os.path.join(self.home, "autopilot.pid"), "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
        self.assertEqual(keepalive.autopilot_pid(self.home), os.getpid())

    def test_dead_pid_returns_none(self):
        with open(os.path.join(self.home, "autopilot.pid"), "w", encoding="utf-8") as f:
            f.write("999999")
        self.assertIsNone(keepalive.autopilot_pid(self.home))

    def test_check_only_does_not_spawn(self):
        with mock.patch.object(keepalive.subprocess, "Popen") as po:
            r = keepalive.ensure_autopilot(self.home, spawn=False)
        po.assert_not_called()
        self.assertFalse(r["running"])
        self.assertFalse(r["spawned"])


class TestHardenedEligibility(unittest.TestCase):
    """误抓第三方进程（QQLive / aria2c / 浏览器）的回归用例。"""

    def setUp(self):
        self.wb_home = os.path.expanduser("~/.workbuddy")
        self.procs = {
            100: {"pid": 100, "ppid": 4, "name": "WorkBuddy-app.exe",
                  "exe": r"C:\Program Files\WorkBuddyCN\versions\5.13.1\WorkBuddy-app.exe",
                  "cmdline": ["WorkBuddy-app.exe"], "cwd": "", "create_time": 1.0},
            101: {"pid": 101, "ppid": 100, "name": "bash.exe",
                  "exe": r"C:\Program Files\Git\usr\bin\bash.exe",
                  "cmdline": ["bash", "-c", "..."], "cwd": "", "create_time": 2.0},
            # 第三方安装目录进程，父链经 WorkBuddy
            201: {"pid": 201, "ppid": 101, "name": "QQLiveService.exe",
                  "exe": r"C:\Program Files\Tencent\QQLive\11.176\QQLiveService.exe",
                  "cmdline": [r"C:\Program Files\Tencent\QQLive\11.176\QQLiveService.exe"],
                  "cwd": r"C:\Program Files\Tencent\QQLive\11.176", "create_time": 3.0},
            # 用户目录下的非解释器二进制（aria2c），父链经 WorkBuddy
            202: {"pid": 202, "ppid": 101, "name": "aria2c.exe",
                  "exe": r"C:\Users\Administrator\aria2\aria2c.exe",
                  "cmdline": [r"C:\Users\Administrator\aria2\aria2c.exe", "--conf-path=x"],
                  "cwd": r"C:\Program Files\AriaNg Native", "create_time": 4.0},
            # 解释器脚本服务，父链经 WorkBuddy → 仍应识别
            203: {"pid": 203, "ppid": 101, "name": "python.exe",
                  "exe": r"C:\Python314\python.exe",
                  "cmdline": [r"C:\Python314\python.exe", "serve_demo.py", "8899"],
                  "cwd": "", "create_time": 5.0},
        }

    def test_installed_third_party_excluded_even_with_wb_parent(self):
        self.assertFalse(autopilot.is_workbuddy_dispatched(
            self.procs[201], self.procs, wb_home=self.wb_home))

    def test_non_interpreter_user_binary_excluded(self):
        self.assertFalse(autopilot.is_workbuddy_dispatched(
            self.procs[202], self.procs, wb_home=self.wb_home))

    def test_interpreter_script_still_dispatched(self):
        self.assertTrue(autopilot.is_workbuddy_dispatched(
            self.procs[203], self.procs, wb_home=self.wb_home))

    def test_exe_under_session_cwd_is_eligible(self):
        exe = {"pid": 204, "ppid": 1, "name": "wb-switch.exe",
               "exe": r"C:\Users\x\proj\target\release\wb-switch.exe",
               "cmdline": ["wb-switch.exe", "serve", "--port", "57899"],
               "cwd": r"C:\Users\x\proj", "create_time": 6.0}
        with mock.patch.object(autopilot, "_session_cwds",
                               return_value={r"c:/users/x/proj"}):
            self.assertTrue(autopilot.is_workbuddy_dispatched(
                exe, {204: exe}, wb_home=self.wb_home))
            self.assertTrue(autopilot.entry_still_eligible(exe, wb_home=self.wb_home))

    def test_entry_still_eligible_drops_third_party(self):
        qq = {"name": "QQLiveService.exe", "exe": self.procs[201]["exe"],
              "argv": self.procs[201]["cmdline"], "cwd": self.procs[201]["cwd"]}
        aria = {"name": "aria2c.exe", "exe": self.procs[202]["exe"],
                "argv": self.procs[202]["cmdline"], "cwd": self.procs[202]["cwd"]}
        py = {"name": "python.exe", "exe": r"C:\Python314\python.exe",
              "argv": [r"C:\Python314\python.exe",
                       r"C:\Users\x\.workbuddy\spaces\a\serve_label.py", "8878"],
              "cwd": r"C:\Users\x\.workbuddy\spaces\a"}
        self.assertFalse(autopilot.entry_still_eligible(qq, wb_home=self.wb_home))
        self.assertFalse(autopilot.entry_still_eligible(aria, wb_home=self.wb_home))
        self.assertTrue(autopilot.entry_still_eligible(py, wb_home=self.wb_home))

    def test_multi_port_pid_adopts_only_smallest_port(self):
        home = tempfile.mkdtemp()
        try:
            with mock.patch.object(vitals, "pid_alive", return_value=True), \
                 mock.patch.object(vitals, "port_listening", return_value=True), \
                 mock.patch.object(vitals, "port_owner_pid", return_value=5001):
                svc_multi = {"pid": 5001, "name": "python.exe",
                             "exe": r"C:\Python314\python.exe",
                             "cmdline": ["python", "serve.py", "8899"],
                             "cwd": "", "ports": [8899, 8900, 8901],
                             "create_time": 1.0}
                ap = autopilot.AutoPilot(home=home, discover_fn=lambda: [svc_multi],
                                         ports_managed_fn=lambda h: set(),
                                         sleep_fn=lambda s: None)
                rep = ap.step()
            self.assertEqual([a["job_id"] for a in rep["adopted"]], ["wb-8899"])
            self.assertEqual(list(ap.entries.keys()), ["wb-8899"])
        finally:
            shutil.rmtree(home, ignore_errors=True)

    def test_tracked_third_party_entry_is_retired_without_kill(self):
        home = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(home, "auto"), exist_ok=True)
            os.makedirs(os.path.join(home, "jobs", "wb-27140"), exist_ok=True)
            with open(os.path.join(home, "auto", "state.json"), "w", encoding="utf-8") as f:
                json.dump({"tracked": {"wb-27140": {
                    "job_id": "wb-27140", "port": 5283, "pid": 27140,
                    "name": "QQLiveService.exe",
                    "exe": self.procs[201]["exe"],
                    "argv": self.procs[201]["cmdline"],
                    "cwd": self.procs[201]["cwd"],
                    "adopted_at": 1.0, "last_seen": 1.0, "restarts": 0}}}, f)
            with mock.patch.object(vitals, "pid_alive", return_value=True), \
                 mock.patch.object(vitals, "port_listening", return_value=True), \
                 mock.patch.object(vitals, "port_owner_pid", return_value=27140), \
                 mock.patch.object(autopilot, "discover_listening", return_value=[]):
                ap = autopilot.AutoPilot(home=home, discover_fn=lambda: [],
                                         ports_managed_fn=lambda h: set(),
                                         sleep_fn=lambda s: None)
                rep = ap.step()
            self.assertIn("wb-27140", [r["job_id"] for r in rep["retired"]])
            self.assertEqual(ap.entries, {})
            self.assertFalse(os.path.isdir(os.path.join(home, "jobs", "wb-27140")))
            self.assertTrue(any(x.startswith("wb-27140-")
                                for x in os.listdir(os.path.join(home, "retired_jobs"))))
        finally:
            shutil.rmtree(home, ignore_errors=True)


class TestStdinInterpreterGuard(unittest.TestCase):
    """事故回归（2026-12-17 wb-18931）：`python -`（stdin 脚本）被误接管 → 重启成空
    REPL → 循环报 WinError 123 → 单个日志涨到 118GB。此类进程不得接管/重启。"""

    def setUp(self):
        self.wb_home = os.path.expanduser("~/.workbuddy")

    def test_stdin_repl_interpreter_excluded_from_discovery(self):
        p = {"pid": 210, "ppid": 9999, "name": "python.exe",
             "exe": r"C:\Python314\python.exe",
             "cmdline": [r"C:\Python314\python.exe", "-"],
             "cwd": r"C:\Users\Administrator\.workbuddy\spaces\x",
             "create_time": 1.0}
        self.assertFalse(autopilot.is_workbuddy_dispatched(
            p, {210: p}, wb_home=self.wb_home))
        self.assertEqual(autopilot.discover_listening(
            procs={210: p}, listening={210: {18931}}, wb_home=self.wb_home), [])

    def test_bare_interpreter_and_flag_only_excluded(self):
        for cmd in ([r"C:\Python314\python.exe"],
                    [r"C:\Python314\python.exe", "-u"],
                    [r"C:\Python314\python.exe", "-u", "-"],
                    [r"node.exe", "-"]):
            name = "node.exe" if "node" in cmd[0].lower() else "python.exe"
            proc = {"name": name, "exe": cmd[0], "cmdline": cmd}
            self.assertTrue(autopilot._is_stdin_interpreter(proc), cmd)

    def test_replayable_interpreters_not_excluded(self):
        for cmd in ([r"C:\Python314\python.exe", "serve.py", "8879"],
                    [r"C:\Python314\python.exe", "-m", "longwatch.mcp_server"],
                    [r"C:\Python314\python.exe", "-c", "import http.server"],
                    [r"node.exe", r"C:\app\server.js"],
                    [r"node.exe", "-e", "require('http')"]):
            name = "node.exe" if "node" in cmd[0].lower() else "python.exe"
            proc = {"name": name, "exe": cmd[0], "cmdline": cmd}
            self.assertFalse(autopilot._is_stdin_interpreter(proc), cmd)

    def test_tracked_stdin_entry_retired_not_restarted(self):
        home = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(home, "auto"), exist_ok=True)
            os.makedirs(os.path.join(home, "jobs", "wb-18931"), exist_ok=True)
            e = {"job_id": "wb-18931", "port": 18931, "pid": 11208,
                 "name": "python.exe", "exe": r"C:\Python314\python.exe",
                 "argv": [r"C:\Python314\python.exe", "-"],
                 "cwd": r"C:\Users\Administrator\.workbuddy\spaces\x",
                 "adopted_at": 1.0, "last_seen": 1.0, "restarts": 0}
            with open(os.path.join(home, "auto", "state.json"), "w",
                      encoding="utf-8") as f:
                json.dump({"tracked": {"wb-18931": e}}, f)
            with mock.patch.object(vitals, "pid_alive", return_value=True), \
                 mock.patch.object(vitals, "port_listening", return_value=False), \
                 mock.patch.object(autopilot, "discover_listening", return_value=[]):
                ap = autopilot.AutoPilot(home=home, discover_fn=lambda: [],
                                         ports_managed_fn=lambda h: set(),
                                         sleep_fn=lambda s: None)
                rep = ap.step()
            self.assertIn("wb-18931", [r["job_id"] for r in rep["retired"]])
            self.assertEqual(rep["restarted"], [])
            self.assertEqual(ap.entries, {})
            self.assertTrue(any(x.startswith("wb-18931-")
                                for x in os.listdir(os.path.join(home, "retired_jobs"))))
        finally:
            shutil.rmtree(home, ignore_errors=True)


class TestPortlessTaskDiscovery(unittest.TestCase):
    """无端口剪辑/批处理任务：也能被会话看护发现，但只读观察不重启。"""

    def setUp(self):
        self.wb = r"C:\Users\x\.workbuddy"
        self.sp = self.wb + r"\2026-12-19-14-52-41"
        self.roots = {"WorkBuddy-app.exe"}

    def _procs(self):
        return {
            100: {"pid": 100, "ppid": 4, "name": "WorkBuddy-app.exe", "exe": "",
                  "cmdline": ["WorkBuddy-app.exe"], "cwd": "", "create_time": 1.0},
            101: {"pid": 101, "ppid": 100, "name": "bash.exe", "exe": r"C:\Git\bin\bash.exe",
                  "cmdline": ["bash", "-c", "python edit_cut.py"], "cwd": self.sp,
                  "create_time": 2.0},
            102: {"pid": 102, "ppid": 101, "name": "python.exe", "exe": r"C:\Python314\python.exe",
                  "cmdline": [r"C:\Python314\python.exe", "edit_cut.py", "--all"],
                  "cwd": self.sp, "create_time": 100.0},
            103: {"pid": 103, "ppid": 101, "name": "python.exe", "exe": r"C:\Python314\python.exe",
                  "cmdline": [r"C:\Python314\python.exe", "young.py"],  # 太新，未到 min_age
                  "cwd": self.sp, "create_time": 195.0},
            104: {"pid": 104, "ppid": 101, "name": "python.exe", "exe": r"C:\Python314\python.exe",
                  "cmdline": [r"C:\Python314\python.exe", "-m", "xhs_rag.cli", "mcp"],
                  "cwd": self.sp, "create_time": 50.0},
            105: {"pid": 105, "ppid": 101, "name": "python.exe", "exe": r"C:\Python314\python.exe",
                  "cmdline": [r"C:\Python314\python.exe", r"D:\videocut-studio\mcp_server.py"],
                  "cwd": self.sp, "create_time": 50.0},
            106: {"pid": 106, "ppid": 101, "name": "node.exe", "exe": r"C:\node\node.exe",
                  "cmdline": [r"C:\node\node.exe", self.wb + r"\plugins\cache\x\mcp\start.mjs"],
                  "cwd": self.sp, "create_time": 50.0},
            107: {"pid": 107, "ppid": 101, "name": "ffmpeg.exe", "exe": r"C:\tools\ffmpeg.exe",
                  "cmdline": [r"C:\tools\ffmpeg.exe", "-i", "in.mp4", "out.mp4"],
                  "cwd": self.sp, "create_time": 50.0},
            108: {"pid": 108, "ppid": 101, "name": "python.exe", "exe": r"C:\Python314\python.exe",
                  "cmdline": [r"C:\Python314\python.exe", "supervisor.py"],
                  "cwd": self.sp, "create_time": 50.0},
            109: {"pid": 109, "ppid": 108, "name": "python.exe", "exe": r"C:\Python314\python.exe",
                  "cmdline": [r"C:\Python314\python.exe", "server.py"],
                  "cwd": self.sp, "create_time": 51.0},
            110: {"pid": 110, "ppid": 101, "name": "python.exe", "exe": r"C:\Python314\python.exe",
                  "cmdline": [r"C:\Python314\python.exe", "pipeline.py"],
                  "cwd": self.sp, "create_time": 52.0},
            111: {"pid": 111, "ppid": 110, "name": "ffmpeg.exe", "exe": r"C:\tools\ffmpeg.exe",
                  "cmdline": [r"C:\tools\ffmpeg.exe", "-i", "a.mp4", "b.mp4"],
                  "cwd": self.sp, "create_time": 53.0},
            112: {"pid": 112, "ppid": 101, "name": "python.exe", "exe": r"C:\Python314\python.exe",
                  "cmdline": [r"C:\Python314\python.exe", "-"],
                  "cwd": self.sp, "create_time": 50.0},
            300: {"pid": 300, "ppid": 4, "name": "python.exe", "exe": r"C:\Python314\python.exe",
                  "cmdline": [r"C:\Python314\python.exe", r"D:\tools\mine.py"],
                  "cwd": r"D:\tools", "create_time": 50.0},
        }

    def _discover(self, listening=None):
        with mock.patch.object(autopilot, "_session_cwds", return_value=set()):
            return autopilot.discover_portless_tasks(
                procs=self._procs(), listening=listening or {109: {9999}},
                roots=("WorkBuddy-app.exe",), wb_home=self.wb, min_age=20.0, now=200.0)

    def test_discovers_script_and_media_tasks_only(self):
        with mock.patch.object(autopilot, "_session_cwds", return_value=set()):
            res = autopilot.discover_portless_tasks(
                procs=self._procs(), listening={109: {9999}},
                roots=("WorkBuddy-app.exe",), wb_home=self.wb, min_age=20.0, now=200.0)
        pids = [t["pid"] for t in res]
        # 102 剪辑脚本 / 107 直接跑的 ffmpeg / 110 流水线主进程
        self.assertEqual(pids, [107, 110, 102])
        # 被排除：103 太新、104/105/106 平台 MCP、108 有监听子孙、111 子步骤、112 stdin、300 非会话进程
        for bad in (103, 104, 105, 106, 108, 109, 111, 112, 300):
            self.assertNotIn(bad, pids)

    def test_task_with_listening_descendant_is_left_to_port_guard(self):
        with mock.patch.object(autopilot, "_session_cwds", return_value=set()):
            res = autopilot.discover_portless_tasks(
                procs=self._procs(), listening={109: {9999}, 107: {7777}},
                roots=("WorkBuddy-app.exe",), wb_home=self.wb, min_age=20.0, now=200.0)
        pids = [t["pid"] for t in res]
        self.assertNotIn(107, pids)  # ffmpeg 自己监听了端口 → 归端口看护
        self.assertNotIn(109, pids)
        self.assertIn(110, pids)


class TestPortlessAdoptAndRetire(_Base):
    def _task(self):
        return {"pid": 5001, "name": "python.exe", "exe": r"C:\Python314\python.exe",
                "cmdline": [r"C:\Python314\python.exe", "edit_cut.py", "--all"],
                "cwd": r"C:\Users\x\.workbuddy\2026-12-19-14-52-41", "create_time": 100.0}

    def test_adopt_portless_then_retire_without_restart(self):
        self.alive = {5001}
        tasks = [self._task()]
        restart_calls = []
        ap = autopilot.AutoPilot(
            home=self.home, discover_fn=lambda: [], task_discover_fn=lambda: list(tasks),
            ports_managed_fn=lambda h: set(), sleep_fn=lambda s: None,
            restart_fn=lambda e: restart_calls.append(e.get("job_id")) or 9999)
        rep = ap.step(now=1000.0)
        job_id = "wb-np-5001"
        self.assertIn(job_id, ap.entries)
        e = ap.entries[job_id]
        self.assertTrue(e["portless"])
        self.assertIsNone(e["port"])
        self.assertEqual(rep["adopted"][-1]["job_id"], job_id)
        job = ap.jobs[job_id]
        self.assertNotIn("port", job.spec["probes"])  # 只有 pid 探针
        self.assertFalse(job.spec["restartable"])
        self.assertEqual(job.state, "healthy")

        # 进程退出 → 退场，不重启
        self.alive = set()
        tasks.clear()
        rep2 = ap.step(now=1010.0)
        self.assertEqual(restart_calls, [])
        self.assertEqual(rep2["restarted"], [])
        self.assertIn(job_id, [r["job_id"] for r in rep2["retired"]])
        self.assertNotIn(job_id, ap.entries)

    def test_state_reloads_portless_entry(self):
        os.makedirs(os.path.join(self.home, "auto"), exist_ok=True)
        e = {"job_id": "wb-np-5001", "port": None, "portless": True, "pid": 5001,
             "name": "python.exe", "exe": r"C:\Python314\python.exe",
             "argv": [r"C:\Python314\python.exe", "edit_cut.py"],
             "cwd": "", "adopted_at": 1.0, "restarts": 0}
        with open(os.path.join(self.home, "auto", "state.json"), "w", encoding="utf-8") as f:
            json.dump({"tracked": {"wb-np-5001": e}}, f)
        ap = autopilot.AutoPilot(home=self.home, discover_fn=lambda: [],
                                 ports_managed_fn=lambda h: set())
        self.assertIn("wb-np-5001", ap.entries)


if __name__ == "__main__":
    unittest.main(verbosity=2)
