# -*- coding: utf-8 -*-
"""report 实时看护报告测试：摘要提取 / 会话归属 / 服务采集 / HTML / HTTP。"""

import base64
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from longwatch import report


def _svc(**kw):
    base = {
        "port": 8922, "pid": 300, "job_id": "wb-8922", "managed_by": "autopilot",
        "name": "python.exe",
        "argv": ["C:/Python314/python.exe", "C:/x/review_server.py", "--port", "8922"],
        "cmdline": "C:/Python314/python.exe C:/x/review_server.py --port 8922",
        "cwd": "", "health": None, "listening": True, "started_at": 1000.0,
        "uptime_sec": 60.0, "adopted_at": 1000.0, "restarts": 0,
        "state": "healthy", "rule": "service.health_ok", "reason": "",
    }
    base.update(kw)
    return base


def _user_line(text, role="user"):
    return json.dumps({
        "type": "message", "role": role,
        "content": [{"type": "input_text", "text": text}],
    }, ensure_ascii=False)


class TestHelpers(unittest.TestCase):

    def test_fmt_dur(self):
        self.assertEqual(report.fmt_dur(None), "—")
        self.assertEqual(report.fmt_dur(45), "45秒")
        self.assertEqual(report.fmt_dur(125), "2分 5秒")
        self.assertEqual(report.fmt_dur(3725), "1小时 2分")
        self.assertEqual(report.fmt_dur(90000), "1天 1小时")

    def test_env_session_id(self):
        payload = base64.urlsafe_b64encode(
            json.dumps({"sessionId": "sid-abc"}).encode()).decode().rstrip("=")
        with mock.patch.dict(os.environ, {"WORKBUDDY_VLM_CONTEXT": payload + ".sig"}):
            self.assertEqual(report.env_session_id(), "sid-abc")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WORKBUDDY_VLM_CONTEXT", None)
            self.assertIsNone(report.env_session_id())
        with mock.patch.dict(os.environ, {"WORKBUDDY_VLM_CONTEXT": "garbage"}):
            self.assertIsNone(report.env_session_id())

    def test_service_tokens(self):
        self.assertEqual(
            report._service_tokens({"argv": ["C:/Python314/python.exe",
                                             "C:/x/review_server.py", "--port", "8922"],
                                    "name": "python.exe"}),
            {"review_server"})
        self.assertEqual(
            report._service_tokens({"argv": ["C:/wb/wb-switch.exe", "serve"],
                                    "name": "wb-switch.exe"}),
            {"wb-switch"})
        self.assertEqual(
            report._service_tokens({"argv": ["python.exe"], "name": "python.exe"}),
            set())


class TestUserQueryExtraction(unittest.TestCase):

    def test_extracts_user_query_tag(self):
        buf = _user_line("<user_query>帮我把报告做出来</user_query>")
        self.assertEqual(report._extract_user_query(buf), "帮我把报告做出来")

    def test_skips_summary_and_task_notification(self):
        buf = "\n".join([
            _user_line("<user_query>真正的需求</user_query>"),
            _user_line("<cb_summary>\nSummary of the conversation so far: blah</cb_summary>"),
            _user_line("<task-notification><task-id>x</task-id><status>failed</status></task-notification>"),
            _user_line("<conversation_history_summary>\nSummary of the conversation between an AI agent and a user.\n</conversation_history_summary>"),
            _user_line("<system-reminder data-role=\"error-recovery\">oops</system-reminder>"),
            _user_line("Please continue with the conversation based on the summarized context"),
        ])
        self.assertEqual(report._extract_user_query(buf), "真正的需求")

    def test_plain_text_user_message(self):
        buf = _user_line("帮我看一下端口")
        self.assertEqual(report._extract_user_query(buf), "帮我看一下端口")

    def test_truncates_long_query(self):
        buf = _user_line("x" * 500)
        out = report._extract_user_query(buf)
        self.assertTrue(out.endswith("…"))
        self.assertEqual(len(out), 181)

    def test_read_last_user_query_expands_window(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "s.jsonl")
        with open(path, "w", encoding="utf-8") as f:
            f.write(_user_line("<user_query>早先的真实需求</user_query>") + "\n")
            row = json.dumps({"type": "tool", "data": "x" * 1000})
            for _ in range(700):  # 约 720KB 填充 > 512KB 首窗
                f.write(row + "\n")
        self.assertEqual(report.read_last_user_query(path), "早先的真实需求")


class TestSessionMatching(unittest.TestCase):

    def _sessions(self, now):
        return [
            {"id": "s-old", "cwd": "C:\\Users\\Administrator\\work\\proj",
             "cwd_norm": "c:/users/administrator/work/proj",
             "title": "旧会话", "status": "completed",
             "created_ms": int((now - 9000) * 1000),
             "updated_ms": int((now - 8000) * 1000), "last_ms": 0, "summary": ""},
            {"id": "s-new", "cwd": "C:/Users/Administrator/work/proj/",
             "cwd_norm": "c:/users/administrator/work/proj",
             "title": "新会话", "status": "working",
             "created_ms": int((now - 5000) * 1000),
             "updated_ms": int((now - 100) * 1000), "last_ms": 0, "summary": ""},
        ]

    def test_match_by_cwd_picks_latest(self):
        now = time.time()
        s, how = report.match_session(
            _svc(cwd="c:/users/administrator/work/proj"), self._sessions(now))
        self.assertEqual(how, "cwd")
        self.assertEqual(s["id"], "s-new")

    def test_match_by_argv_path(self):
        now = time.time()
        sessions = self._sessions(now)
        svc = _svc(cwd="", cmdline="python C:/Users/Administrator/work/proj/scripts/run.py")
        s, how = report.match_session(svc, sessions)
        self.assertEqual(how, "argv")
        self.assertEqual(s["id"], "s-new")

    def test_no_match(self):
        s, how = report.match_session(_svc(cwd="c:/nope", cmdline="python x.py"),
                                      self._sessions(time.time()))
        self.assertIsNone(s)
        self.assertIsNone(how)

    def test_weak_match_requires_token_and_port(self):
        now = time.time()
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        hit_path = os.path.join(tmp, "hit.jsonl")
        with open(hit_path, "w", encoding="utf-8") as f:
            f.write(_user_line(
                "<user_query>部署 review_server.py 监听 8922 做复查</user_query>") + "\n")
        tok_only = os.path.join(tmp, "tok.jsonl")
        with open(tok_only, "w", encoding="utf-8") as f:
            f.write(_user_line("<user_query>讨论 review_server 的架构</user_query>") + "\n")
        sessions = [
            {"id": "s-hit", "cwd": "C:/elsewhere", "cwd_norm": "c:/elsewhere",
             "title": "部署复查服务", "status": "completed",
             "created_ms": int((now - 7200) * 1000),
             "updated_ms": int((now - 3600) * 1000), "last_ms": 0, "summary": ""},
            {"id": "s-tok", "cwd": "C:/elsewhere2", "cwd_norm": "c:/elsewhere2",
             "title": "讨论架构", "status": "completed",
             "created_ms": int((now - 7200) * 1000),
             "updated_ms": int((now - 100) * 1000), "last_ms": 0, "summary": ""},
        ]

        def fake_path(sid):
            return {"s-hit": hit_path, "s-tok": tok_only}.get(sid)

        svc = _svc(port=8922, cwd="", started_at=now - 200,
                   argv=["python.exe", "review_server.py", "--port", "8922"])
        with mock.patch.object(report, "session_jsonl_path", side_effect=fake_path):
            report.attach_sessions([svc], sessions, now, exclude_sid=None)
        self.assertEqual(svc["session_match"], "port")
        self.assertEqual(svc["session"]["id"], "s-hit")
        self.assertIn("review_server", svc["intro"])

    def test_weak_match_excludes_current_session(self):
        now = time.time()
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        p = os.path.join(tmp, "cur.jsonl")
        with open(p, "w", encoding="utf-8") as f:
            f.write(_user_line("<user_query>监控 review_server 8922 的实时报告</user_query>") + "\n")
        sessions = [{"id": "s-cur", "cwd": "C:/x", "cwd_norm": "c:/x", "title": "监控会话",
                     "status": "working", "created_ms": int((now - 7200) * 1000),
                     "updated_ms": int((now - 10) * 1000), "last_ms": 0, "summary": ""}]
        svc = _svc(port=8922, cwd="", started_at=now - 200,
                   argv=["python.exe", "review_server.py", "--port", "8922"])
        with mock.patch.object(report, "session_jsonl_path", return_value=p):
            report.attach_sessions([svc], sessions, now, exclude_sid="s-cur")
        self.assertIsNone(svc["session"])
        self.assertIsNone(svc["session_match"])
        # intro 落到脚本 docstring / cmdline 兜底，不会是会话摘要
        self.assertIn("review_server.py", svc["intro"])

    def test_intro_prefers_session_summary(self):
        now = time.time()
        sessions = [{"id": "s1", "cwd": "C:/x", "cwd_norm": "c:/x", "title": "任务",
                     "status": "working", "created_ms": int((now - 100) * 1000),
                     "updated_ms": int((now - 10) * 1000), "last_ms": 0,
                     "summary": "把复查页修好"}]
        svc = _svc(cwd="C:/x")
        report.attach_sessions([svc], sessions, now, exclude_sid=None)
        self.assertEqual(svc["intro"], "把复查页修好")
        self.assertEqual(svc["session_match"], "cwd")


class TestListServices(unittest.TestCase):

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, True)
        os.makedirs(os.path.join(self.home, "auto"), exist_ok=True)
        with open(os.path.join(self.home, "guard.json"), "w", encoding="utf-8") as f:
            json.dump([
                {"job_id": "label-8878", "kind": "service", "port": 8878,
                 "health": "http://127.0.0.1:8878/health",
                 "cmd": ["pythonw.exe", "serve_label.py", "8878"]},
            ], f)
        with open(os.path.join(self.home, "auto", "state.json"), "w", encoding="utf-8") as f:
            json.dump({"tracked": {"wb-8922": {
                "pid": 300, "port": 8922, "name": "python.exe",
                "argv": ["python.exe", "review_server.py", "--port", "8922"],
                "cwd": "C:/calf", "adopted_at": 900.0, "restarts": 2,
            }}}, f)
        # status.json: label healthy
        os.makedirs(os.path.join(self.home, "jobs", "label-8878"), exist_ok=True)
        with open(os.path.join(self.home, "jobs", "label-8878", "status.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"state": "healthy",
                       "verdict": {"rule": "service.health_ok", "reason": "ok"}}, f)
        # 陈年遗留 job：无 watchdog.pid、端口没人听 → 不该出现在报告里
        os.makedirs(os.path.join(self.home, "jobs", "cands-8901"), exist_ok=True)
        with open(os.path.join(self.home, "jobs", "cands-8901", "spec.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"job_id": "cands-8901", "probes": {"port": 8901, "pid": 999},
                       "argv": ["pythonw.exe", "serve_cands.py", "8901"]}, f)
        with open(os.path.join(self.home, "jobs", "cands-8901", "status.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"state": "healthy"}, f)

        self.procs = {
            200: {"pid": 200, "ppid": 1, "name": "pythonw.exe", "exe": "",
                  "cmdline": ["pythonw.exe", "serve_label.py", "8878"],
                  "cwd": "C:/spaces/x", "create_time": 100.0},
            300: {"pid": 300, "ppid": 1, "name": "python.exe", "exe": "",
                  "cmdline": ["python.exe", "review_server.py", "--port", "8922"],
                  "cwd": "C:/calf", "create_time": 200.0},
        }
        self.listening = {200: {8878}, 300: {8922}}

    def test_merges_guard_and_autopilot(self):
        services = report.list_services(self.home, now=1000.0,
                                        procs=self.procs, listening=self.listening)
        by_port = {s["port"]: s for s in services}
        self.assertEqual(set(by_port), {8878, 8922})  # ghost 8901 已过滤
        g = by_port[8878]
        self.assertEqual(g["managed_by"], "guard")
        self.assertEqual(g["pid"], 200)
        self.assertTrue(g["listening"])
        self.assertEqual(g["state"], "healthy")
        self.assertEqual(g["rule"], "service.health_ok")
        self.assertEqual(g["uptime_sec"], 900.0)
        self.assertEqual(g["health"], "http://127.0.0.1:8878/health")
        a = by_port[8922]
        self.assertEqual(a["managed_by"], "autopilot")
        self.assertEqual(a["restarts"], 2)
        self.assertEqual(a["adopted_at"], 900.0)
        self.assertEqual(a["uptime_sec"], 800.0)
        # 无 status.json 的 autopilot 条目按监听判 listening
        self.assertEqual(a["state"], "listening")

    def test_untracked_workbuddy_service_is_discovered(self):
        wb = os.path.expanduser("~/.workbuddy")
        self.listening[400] = {8901}
        self.procs[400] = {"pid": 400, "ppid": 1, "name": "python.exe", "exe": "",
                           "cmdline": ["python.exe", wb + "/skills/serve_cands.py", "8901"],
                           "cwd": wb + "/spaces", "create_time": 50.0}
        services = report.list_services(self.home, now=1000.0,
                                        procs=self.procs, listening=self.listening)
        by_port = {s["port"]: s for s in services}
        self.assertIn(8901, by_port)
        self.assertEqual(by_port[8901]["managed_by"], "untracked")
        self.assertTrue(by_port[8901]["listening"])

    def test_offline_guard_entry_still_reported(self):
        self.listening.pop(200)
        services = report.list_services(self.home, now=1000.0,
                                        procs=self.procs, listening=self.listening)
        g = {s["port"]: s for s in services}[8878]
        self.assertFalse(g["listening"])
        self.assertEqual(g["managed_by"], "guard")

    def test_portless_autopilot_task_reported(self):
        """无端口长任务（剪辑脚本）也要进报告：port=None / portless=True，不显示死任务。"""
        state_path = os.path.join(self.home, "auto", "state.json")
        with open(state_path, encoding="utf-8") as f:
            st = json.load(f)
        st["tracked"]["wb-np-600"] = {
            "job_id": "wb-np-600", "port": None, "portless": True, "pid": 600,
            "name": "python.exe", "exe": "C:/Python314/python.exe",
            "argv": ["C:/Python314/python.exe", "edit_cut.py"],
            "cwd": "C:/Users/x/.workbuddy/2026-12-19-14-52-41",
            "adopted_at": 950.0, "restarts": 0,
        }
        st["tracked"]["wb-np-601"] = {
            "job_id": "wb-np-601", "port": None, "portless": True, "pid": 601,
            "name": "python.exe", "argv": ["python", "dead_task.py"],
            "cwd": "C:/x", "adopted_at": 950.0, "restarts": 0,
        }
        with open(state_path, "w", encoding="utf-8") as f:
            json.dump(st, f)
        self.procs[600] = {
            "pid": 600, "ppid": 1, "name": "python.exe", "exe": "C:/Python314/python.exe",
            "cmdline": ["C:/Python314/python.exe", "edit_cut.py"],
            "cwd": "C:/Users/x/.workbuddy/2026-12-19-14-52-41", "create_time": 900.0,
        }
        with mock.patch("longwatch.vitals.pid_alive", side_effect=lambda pid: pid == 600):
            services = report.list_services(self.home, now=1000.0,
                                            procs=self.procs, listening=self.listening)
        tasks = [s for s in services if s.get("portless")]
        self.assertEqual([s["job_id"] for s in tasks], ["wb-np-600"])  # 601 已死被跳过
        t = tasks[0]
        self.assertIsNone(t["port"])
        self.assertFalse(t["listening"])
        self.assertEqual(t["managed_by"], "autopilot")
        self.assertEqual(t["state"], "healthy")
        self.assertEqual(t["uptime_sec"], 100.0)
        html = report.render_html({"generated_at": 1000.0, "generated_str": "x",
                                   "current_session": None, "summary": {}, "services": services})
        self.assertIn("无端口", html)
        self.assertIn("wb-np-600", html)

        data = report.collect(self.home, now=1000.0, sessions=[], services=services,
                              current_sid=None)
        self.assertEqual(data["summary"]["portless"], 1)


class TestRenderHtml(unittest.TestCase):

    def _data(self, services):
        now = 2000.0
        return {
            "generated_at": now, "generated_str": "2026-12-16 14:00:00",
            "home": "/tmp/lw", "current_session": {
                "id": "sid-cur", "title": "监控会话 <b>x</b>", "cwd": "C:/c",
                "status": "working", "created_at": 1500.0, "updated_at": 1990.0,
                "age_sec": 500.0, "summary": "监控报告"},
            "summary": {"listening": len(services), "managed": len(services),
                        "total": len(services), "sessions": 1},
            "services": services,
        }

    def test_contains_service_and_escapes_html(self):
        svc = _svc(session={
            "id": "sid-1", "title": "<script>alert(1)</script>", "cwd": "C:/x",
            "status": "working", "age_sec": 100.0, "summary": "a & b"},
            session_match="cwd", intro="<img src=x onerror=1>", uptime_sec=3725.0)
        out = report.render_html(self._data([svc]))
        self.assertIn("实时看护报告", out)
        self.assertIn("8922", out)
        self.assertIn("2026-12-16 14:00:00", out)
        self.assertNotIn("<script>alert(1)</script>", out)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", out)
        # HTML 渲染区必须转义；原样字符串只允许出现在内嵌 JSON（<script> 内，非 HTML 标签）
        self.assertIn("&lt;img src=x onerror=1&gt;", out)
        self.assertEqual(out.count("<img src=x onerror=1>"), 1)
        self.assertIn("1小时 2分", out)
        # 内嵌 JSON 的 </ 必须转义，避免提前闭合 <script>
        self.assertIn("window.__REPORT__", out)
        self.assertNotIn("</script>\">", out)

    def test_empty_state(self):
        out = report.render_html(self._data([]))
        self.assertIn("暂无被看护或发现的监听服务", out)


class TestHttpServer(unittest.TestCase):

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.sample = {
            "generated_at": 2000.0, "generated_str": "2026-12-16 14:00:00",
            "home": self.home, "current_session": None,
            "summary": {"listening": 1, "managed": 1, "total": 1, "sessions": 0},
            "services": [_svc()],
        }

    def _server(self):
        httpd = report.make_server(self.home, 0)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever,
                             kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()

        def close():
            httpd.shutdown()
            httpd.server_close()
        self.addCleanup(close)
        return port, t

    def test_routes(self):
        port, _ = self._server()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        base = f"http://127.0.0.1:{port}"
        with mock.patch.object(report, "collect_cached", return_value=self.sample):
            with opener.open(base + "/health", timeout=5) as r:
                self.assertEqual(r.status, 200)
                self.assertEqual(json.loads(r.read()), {"ok": True})
            with opener.open(base + "/api/report", timeout=5) as r:
                body = json.loads(r.read())
                self.assertEqual(body["summary"]["total"], 1)
                self.assertEqual(body["services"][0]["port"], 8922)
            with opener.open(base + "/", timeout=5) as r:
                html_body = r.read().decode("utf-8")
                self.assertIn("实时看护报告", html_body)
                self.assertIn("8922", html_body)
            with self.assertRaises(urllib.error.HTTPError) as cm:
                opener.open(base + "/nope", timeout=5)
            self.assertEqual(cm.exception.code, 404)

    def test_start_in_thread_disabled_by_env(self):
        with mock.patch.dict(os.environ, {report.REPORT_ENV_OFF: "1"}):
            self.assertIsNone(report.start_in_thread(home=self.home, port=0))

    def test_start_in_thread_occupied_port_returns_none(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        port = s.getsockname()[1]
        self.addCleanup(s.close)
        self.assertIsNone(report.start_in_thread(home=self.home, port=port))

    def test_start_in_thread_and_stop(self):
        state = report.start_in_thread(home=self.home, port=0)
        self.assertIsNotNone(state)
        self.assertTrue(state["thread"].is_alive())
        report.stop(state)
        report.stop(state)  # 幂等
        state["thread"].join(timeout=3)
        self.assertFalse(state["thread"].is_alive())

    def test_ensure_disabled_by_env(self):
        with mock.patch.dict(os.environ, {report.REPORT_ENV_OFF: "1"}):
            info = report.ensure_report_server(home=self.home, port=0)
        self.assertEqual(info, {"running": False, "disabled": True})

    def test_ensure_reuses_existing_listener(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        port = s.getsockname()[1]
        self.addCleanup(s.close)
        info = report.ensure_report_server(home=self.home, port=port)
        self.assertTrue(info["running"])
        self.assertFalse(info["spawned"])
        self.assertIsNone(info["pid"])
        self.assertEqual(info["url"], f"http://127.0.0.1:{port}/")


class TestCollect(unittest.TestCase):

    def test_collect_summary_and_current_session(self):
        now = 3000.0
        sessions = [
            {"id": "sid-1", "cwd": "C:/x", "cwd_norm": "c:/x", "title": "任务一",
             "status": "working", "created_ms": 1000_000,
             "updated_ms": 2_900_000, "last_ms": 2_900_000, "summary": "修复查页"},
            {"id": "sid-cur", "cwd": "C:/y", "cwd_norm": "c:/y", "title": "监控会话",
             "status": "working", "created_ms": 2_000_000,
             "updated_ms": 2_990_000, "last_ms": 2_990_000, "summary": "看报告"},
        ]
        services = [_svc(cwd="c:/x", port=8922),
                    _svc(port=8901, cwd="c:/nomatch", argv=["python.exe", "other_tool.py"],
                         cmdline="python.exe other_tool.py")]
        d = report.collect(home="/tmp/lw", now=now, sessions=sessions,
                           services=services, current_sid="sid-cur")
        self.assertEqual(d["summary"]["listening"], 2)
        self.assertEqual(d["summary"]["managed"], 2)
        self.assertEqual(d["summary"]["sessions"], 1)
        self.assertEqual(d["current_session"]["id"], "sid-cur")
        self.assertEqual(d["current_session"]["title"], "监控会话")
        self.assertEqual(d["services"][0]["session"]["id"], "sid-1")
        self.assertEqual(d["services"][0]["intro"], "修复查页")
        self.assertIsNone(d["services"][1]["session"])
        self.assertIn("other_tool.py", d["services"][1]["intro"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
