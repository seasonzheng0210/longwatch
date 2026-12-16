# -*- coding: utf-8 -*-
"""discover 进程树发现器 + service.alive_only 分诊 的单元测试。

用注入的假进程树验证纯逻辑（父链回溯 / shell 链排除 / 根识别 / 不可复活标记），
不依赖真实机器进程布局，跨平台稳定。
"""

import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from longwatch import discover, rounds, triage


def _tree():
    """构造一棵假进程树：

        WorkBuddy-app.exe(100)
        ├── node.exe(101)            ← 直系候选
        │   └── grandchild.exe(107)  ← 直系候选（经 node，非 shell）
        ├── python.exe(102)          ← 直系候选
        ├── conhost.exe(103)         ← 排除：基础设施
        ├── workbuddy-cua.exe(108)   ← 排除：computer-use
        └── sandbox-cli.exe(104)     ← 排除：基础设施
            └── bash.exe(105)        ← 排除：shell 自身
                └── cut.exe(106)     ← 排除：父链有 bash

        svchost.exe(200)             ← 非直系（计划任务/服务宿主）
        └── python.exe(201)          ← 非直系
    """
    return [
        {"pid": 100, "ppid": 4,   "name": "WorkBuddy-app.exe", "exe": r"C:\WB\WorkBuddy-app.exe"},
        {"pid": 101, "ppid": 100, "name": "node.exe",          "exe": r"C:\WB\node.exe"},
        {"pid": 107, "ppid": 101, "name": "grandchild.exe",    "exe": r"C:\WB\grandchild.exe"},
        {"pid": 102, "ppid": 100, "name": "python.exe",        "exe": r"C:\WB\python.exe"},
        {"pid": 103, "ppid": 100, "name": "conhost.exe",       "exe": r"C:\WB\conhost.exe"},
        {"pid": 108, "ppid": 100, "name": "workbuddy-cua.exe", "exe": r"C:\WB\workbuddy-cua.exe"},
        {"pid": 104, "ppid": 100, "name": "sandbox-cli.exe",   "exe": r"C:\WB\sandbox-cli.exe"},
        {"pid": 105, "ppid": 104, "name": "bash.exe",          "exe": r"C:\WB\bash.exe"},
        {"pid": 106, "ppid": 105, "name": "cut.exe",           "exe": r"C:\WB\cut.exe"},
        {"pid": 200, "ppid": 4,   "name": "svchost.exe",       "exe": r"C:\Win\svchost.exe"},
        {"pid": 201, "ppid": 200, "name": "python.exe",        "exe": r"C:\Py\python.exe"},
    ]


class TestResolveRoots(unittest.TestCase):
    """根进程可配置——换 agent 平台时靠它，不是写死的 WorkBuddy。"""

    def test_default_when_none(self):
        self.assertEqual(discover.resolve_roots(None), discover.DEFAULT_ROOTS)

    def test_default_when_blank(self):
        self.assertEqual(discover.resolve_roots("   "), discover.DEFAULT_ROOTS)

    def test_alias_expands(self):
        self.assertEqual(discover.resolve_roots("cursor"), ("Cursor.exe",))

    def test_alias_case_insensitive(self):
        self.assertEqual(discover.resolve_roots("VSCODE"), ("Code.exe",))

    def test_mixed_and_whitespace(self):
        self.assertEqual(discover.resolve_roots("vscode, Cursor.exe ,zed"),
                         ("Code.exe", "Cursor.exe", "zed.exe"))

    def test_unknown_passthrough(self):
        self.assertEqual(discover.resolve_roots("foo.exe"), ("foo.exe",))

    def test_custom_root_changes_candidates(self):
        """换根后候选集跟着变——证明 root 真的透传到 scan，不是摆设。"""
        base = discover.scan(procs=_tree())
        self.assertEqual({c["pid"] for c in base["candidates"]}, {101, 107, 102})

        alt = discover.scan(procs=_tree(), root_names=("node.exe",))
        self.assertEqual({c["pid"] for c in alt["candidates"]}, {107})
        self.assertEqual([r["pid"] for r in alt["roots"]], [101])


class TestScan(unittest.TestCase):
    def setUp(self):
        self.result = discover.scan(procs=_tree())
        self.pids = {c["pid"] for c in self.result["candidates"]}

    def test_finds_direct_children(self):
        # 直系候选：node(101)、python(102)、grandchild(107)
        self.assertEqual(self.pids, {101, 102, 107})

    def test_grandchild_root_is_workbuddy(self):
        g = next(c for c in self.result["candidates"] if c["pid"] == 107)
        self.assertEqual(g["root_pid"], 100)

    def test_excludes_infrastructure(self):
        # conhost / sandbox-cli / workbuddy-cua 不进候选
        for pid in (103, 104, 108):
            self.assertNotIn(pid, self.pids)

    def test_excludes_shell_and_its_children(self):
        # bash(105) 自身是 shell，cut(106) 父链有 bash → 都排除
        self.assertNotIn(105, self.pids)
        self.assertNotIn(106, self.pids)

    def test_excludes_non_direct(self):
        # svchost 树下的 python(201) 不在 WorkBuddy 树下 → 排除
        self.assertNotIn(200, self.pids)
        self.assertNotIn(201, self.pids)

    def test_roots_detected(self):
        self.assertEqual([r["pid"] for r in self.result["roots"]], [100])

    def test_match_filter(self):
        r = discover.scan(procs=_tree(), match="python")
        self.assertEqual({c["pid"] for c in r["candidates"]}, {102})

    def test_scanned_count(self):
        self.assertEqual(self.result["scanned"], len(_tree()))


class TestMakeJobSpec(unittest.TestCase):
    def test_spec_is_readonly_unrestartable(self):
        cand = {"pid": 101, "name": "node.exe", "exe": r"C:\WB\node.exe", "root_pid": 100}
        spec = discover.make_job_spec(cand, kind="service")
        self.assertFalse(spec["restartable"])
        self.assertTrue(spec["auto_discovered"])
        self.assertEqual(spec["kind"], "service")
        self.assertEqual(spec["argv"], [])
        self.assertEqual(spec["probes"]["pid"], 101)
        self.assertEqual(spec["root_pid"], 100)

    def test_extra_probes_merged(self):
        cand = {"pid": 101, "name": "node.exe", "exe": "", "root_pid": 100}
        spec = discover.make_job_spec(cand, extra_probes={"port": 8877})
        self.assertEqual(spec["probes"]["port"], 8877)
        self.assertEqual(spec["probes"]["pid"], 101)


class TestAttachAndLoop(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def test_attach_snapshot_creates_jobs(self):
        res = discover.attach_snapshot(self.home, match="node", procs=_tree())
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["pid"], 101)
        self.assertEqual(res[0]["job_id"], "auto-101-node_exe")
        # spec.json 已落盘且标不可复活
        import json
        spec_path = os.path.join(
            self.home, "jobs", res[0]["job_id"], "spec.json")
        with open(spec_path, encoding="utf-8") as f:
            spec = json.load(f)
        self.assertFalse(spec["restartable"])

    def test_discovery_loop_tracks_candidates(self):
        out = discover.run_discovery_loop(
            self.home, interval=0, max_rounds=1, procs=_tree(), log_cb=lambda m: None)
        # 3 个直系候选全部纳入跟踪
        self.assertEqual(out["tracked"], 3)


class TestServiceAliveOnly(unittest.TestCase):
    """service 无业务探针时退化为纯存活判定（自动发现依赖此修复）。"""

    def test_alive_without_probe_is_healthy(self):
        v = triage.judge("service", {"pid_alive": True}, None, {}, 10)
        self.assertEqual(v["state"], "healthy")
        self.assertEqual(v["rule"], "service.alive_only")

    def test_dead_without_probe_is_failed(self):
        v = triage.judge("service", {"pid_alive": False}, None, {}, 10)
        self.assertEqual(v["state"], "failed")
        self.assertTrue(v["needs_attention"])

    def test_biz_probe_present_and_failing_is_degraded(self):
        # 配了 port 探针但端口不通 → 仍判 degraded（不是 alive_only）
        v = triage.judge("service", {"pid_alive": True, "port_listening": False}, None, {}, 10)
        self.assertEqual(v["state"], "degraded")
        self.assertEqual(v["rule"], "service.unhealthy_alive")


class TestWatchdogRespectsRestartable(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def test_unrestartable_job_never_attempts_restart(self):
        # 死 pid + restartable=False：应能安全跑完一轮而不尝试（空 argv）重启
        spec = {
            "job_id": "t-norestart",
            "kind": "service",
            "argv": [],
            "cwd": "",
            "started_at": 0,
            "probes": {"pid": 99999999},
            "thresholds": {"stall_sec": 900, "startup_grace_sec": 0},
            "restartable": False,
        }
        job = rounds.watchdog(spec, self.home, poll_sec=0, max_ticks=1,
                              log_cb=lambda m: None)
        self.assertIsNotNone(job)


if __name__ == "__main__":
    unittest.main(verbosity=2)
