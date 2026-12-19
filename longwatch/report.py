# -*- coding: utf-8 -*-
"""longwatch.report —— 实时看护报告（HTML + JSON）。

MCP server 启动（`python -m longwatch.mcp_server`）时自动在后台线程拉起一个
本机 HTTP 服务（默认 127.0.0.1:18987），打开即看：

    - 监听了哪些端口（guard.json / autopilot 接管 / WorkBuddy 派发但未纳管）
    - 每个端口对应哪个会话任务（workbuddy.db sessions 表 + 会话 JSONL 摘要）
    - 任务已进行多长时间（服务进程 create_time → now，前端每秒跳动）
    - 任务简介（会话最后一条真实用户诉求 → 脚本 docstring → 命令行）

路由：
    GET /              HTML（SSR 首屏 + 每 2s 轮询 /api/report 局部刷新）
    GET /api/report    JSON 快照
    GET /health        {"ok": true}

单独启动（调试 / 不依赖 MCP）：
    python -m longwatch.report --port 18987
    python -m longwatch.report --json --once

环境变量：
    LONGWATCH_REPORT_PORT   覆盖端口（默认 18987）
    LONGWATCH_NO_REPORT=1   禁用 MCP 启动时自动起报告
    LONGWATCH_WORKBUDDY_DB  覆盖 workbuddy.db 路径（测试用）
"""

from __future__ import annotations

import argparse
import base64
import glob
import html as _html
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOME = os.path.expanduser("~/.longwatch")
DEFAULT_PORT = 18987
REPORT_ENV_PORT = "LONGWATCH_REPORT_PORT"
REPORT_ENV_OFF = "LONGWATCH_NO_REPORT"

_JSONL_TAIL_BYTES = 384 * 1024
_PORT_SEARCH_RECENT_MS = 5 * 86400 * 1000
_PORT_SEARCH_LIMIT = 12

# 进程级缓存（按文件 mtime/size 失效，避免每 2 秒重读大文件）
_QUERY_CACHE: dict[tuple, str] = {}
_DOC_CACHE: dict[tuple, str] = {}
_PORT_HIT_CACHE: dict[tuple, bool] = {}
_SESSION_PATH_CACHE: dict[str, tuple[float, str | None]] = {}
_SNAPSHOT_CACHE: dict[tuple, tuple[float, dict]] = {}
_SNAPSHOT_LOCK = threading.Lock()
_SNAPSHOT_TTL = 1.0


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #

def _e(v) -> str:
    """HTML 转义。"""
    return _html.escape("" if v is None else str(v), quote=True)


def _norm(p) -> str:
    return (p or "").replace("\\", "/").rstrip("/").lower()


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def fmt_dur(sec) -> str:
    """秒 → 中文时长（与前端 JS fmtDur 保持一致）。"""
    if sec is None:
        return "—"
    try:
        s = max(0, int(float(sec)))
    except (TypeError, ValueError):
        return "—"
    d, r = divmod(s, 86400)
    h, r = divmod(r, 3600)
    m, s2 = divmod(r, 60)
    if d > 0:
        return f"{d}天 {h}小时"
    if h > 0:
        return f"{h}小时 {m}分"
    if m > 0:
        return f"{m}分 {s2}秒"
    return f"{s2}秒"


def _now() -> float:
    return time.time()


# --------------------------------------------------------------------------- #
# 当前 MCP 所属会话（从自身环境变量解出）
# --------------------------------------------------------------------------- #

def env_session_id() -> str | None:
    """从 WORKBUDDY_VLM_CONTEXT 的 JWT payload 里取 sessionId（无则 None）。

    WorkBuddy 给每个 MCP server 进程注入了该环境变量，payload 形如
    {"sessionId": "0c3fcf39-..."}。只解码不验签。
    """
    raw = os.environ.get("WORKBUDDY_VLM_CONTEXT", "").strip()
    if not raw:
        return None
    try:
        payload = raw.split(".")[0]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8"))
        sid = data.get("sessionId") if isinstance(data, dict) else None
        return str(sid) if sid else None
    except Exception:  # noqa: BLE001
        return None


# --------------------------------------------------------------------------- #
# 会话数据（workbuddy.db + 会话 JSONL）
# --------------------------------------------------------------------------- #

def workbuddy_db_path() -> str:
    env = os.environ.get("LONGWATCH_WORKBUDDY_DB")
    if env:
        return env
    return os.path.join(os.path.expanduser("~"), ".workbuddy", "workbuddy.db")


def load_sessions(db_path: str | None = None) -> list[dict]:
    """只读打开 workbuddy.db，返回未删除会话（updated_ms 降序）。

    失败（文件不存在/被锁/无表）一律返回 []，报告仍可用（只是没有会话列）。
    """
    db_path = db_path or workbuddy_db_path()
    if not os.path.isfile(db_path):
        return []
    uri = "file:" + db_path.replace("\\", "/") + "?mode=ro"
    out: list[dict] = []
    try:
        con = sqlite3.connect(uri, uri=True, timeout=1.0)
        try:
            rows = con.execute(
                "select id, cwd, title, custom_title, status, created_at, "
                "updated_at, last_activity_at from sessions "
                "where deleted_at is null "
                "order by updated_at desc limit 2000"
            ).fetchall()
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        return []
    for r in rows:
        cwd = r[1] or ""
        out.append({
            "id": r[0] or "",
            "cwd": cwd,
            "cwd_norm": _norm(cwd),
            "title": r[3] or r[2] or "",
            "status": r[4] or "",
            "created_ms": _int(r[5]) or 0,
            "updated_ms": _int(r[6]) or 0,
            "last_ms": _int(r[7]) or 0,
        })
    return out


def session_jsonl_path(sid: str) -> str | None:
    """按 session id 在 ~/.workbuddy/projects/*/<sid>.jsonl 找会话文件（带缓存）。"""
    if not sid:
        return None
    hit = _SESSION_PATH_CACHE.get(sid)
    if hit is not None:
        ts, path = hit
        if path or (time.time() - ts < 60):
            return path
    wb_projects = os.path.join(os.path.expanduser("~"), ".workbuddy", "projects")
    path = None
    try:
        hits = glob.glob(os.path.join(wb_projects, "*", f"{sid}.jsonl"))
        if hits:
            path = max(hits, key=os.path.getmtime)
    except OSError:
        path = None
    _SESSION_PATH_CACHE[sid] = (time.time(), path)
    return path


def _extract_user_query(buf: str) -> str:
    """从 JSONL 文本块（可含截断的首行）中倒序找最后一条真实用户诉求。"""
    for line in reversed(buf.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if obj.get("type") != "message" or obj.get("role") != "user":
            continue
        content = obj.get("content")
        if isinstance(content, list):
            text = "".join(
                (x.get("text") or "") for x in content if isinstance(x, dict))
        elif isinstance(content, str):
            text = content
        else:
            text = ""
        if not text.strip():
            continue
        raw = text.lstrip()
        # 压缩摘要 / 上下文注入 / 后台任务通知 / 错误恢复提示都不是真实用户诉求
        if ("<cb_summary>" in raw
                or raw.startswith(("<task-notification", "<system-reminder",
                                   "<conversation_history_summary"))
                or "<conversation_history_summary>" in raw[:80]
                or raw.startswith("Summary of the conversation")
                or raw.startswith("Please continue with the conversation")
                or "This session is being continued" in raw[:160]):
            continue
        m = re.search(r"<user_query>([\s\S]*?)</user_query>", raw)
        if m:
            text = m.group(1)
        else:
            text = re.sub(r"<system-reminder[\s\S]*?</system-reminder>", " ", raw)
            text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        if len(text) >= 2:
            return text[:180] + ("…" if len(text) > 180 else "")
    return ""


def read_last_user_query(path: str) -> str:
    """从会话 JSONL 尾部提取最后一条真实用户诉求（截断 ~180 字）。

    窗口从 512KB 起逐级放大到 8MB（JSONL 尾部可能全是工具调用记录），
    跳过 system-reminder / cb_summary（压缩摘要）/ task-notification。
    带 (mtime,size) 缓存。
    """
    try:
        st = os.stat(path)
    except OSError:
        return ""
    key = (path, st.st_mtime_ns, st.st_size)
    cached = _QUERY_CACHE.get(key)
    if cached is not None:
        return cached
    result = ""
    for window in (512 * 1024, 2 * 1024 * 1024, 8 * 1024 * 1024):
        start = max(0, st.st_size - window)
        try:
            with open(path, "rb") as f:
                f.seek(start)
                buf = f.read().decode("utf-8", errors="ignore")
        except OSError:
            break
        result = _extract_user_query(buf)
        if result or start == 0:
            break
    if len(_QUERY_CACHE) > 512:
        _QUERY_CACHE.clear()
    _QUERY_CACHE[key] = result
    return result


def session_summary(s: dict) -> str:
    path = session_jsonl_path(s.get("id") or "")
    if not path:
        return ""
    return read_last_user_query(path)


def public_session(s: dict, now: float) -> dict:
    """会话对外展示字段（不含内部 norm 字段）。"""
    created = (s.get("created_ms") or 0) / 1000.0
    updated = (s.get("updated_ms") or 0) / 1000.0
    return {
        "id": s.get("id") or "",
        "title": s.get("title") or "",
        "cwd": s.get("cwd") or "",
        "status": s.get("status") or "",
        "created_at": created or None,
        "updated_at": updated or None,
        "age_sec": (now - created) if created else None,
        "summary": s.get("summary") or "",
    }


# --------------------------------------------------------------------------- #
# 脚本 docstring（当天消息缺失时的简介兜底）
# --------------------------------------------------------------------------- #

_TRIPLE_D = '"""'
_TRIPLE_S = "'''"
_DOC_RE = re.compile(
    r"(?:^|\n)\s*[rRuUbB]{0,2}(?P<q>" + _TRIPLE_D + "|" + _TRIPLE_S + r")"
    r"(?P<body>.*?)(?P=q)",
    re.S,
)


def _script_doc(argv: list[str]) -> str:
    for a in argv or []:
        a = str(a)
        if not a.lower().endswith(".py"):
            continue
        try:
            st = os.stat(a)
        except OSError:
            continue
        key = (a, st.st_mtime_ns, st.st_size)
        cached = _DOC_CACHE.get(key)
        if cached is not None:
            return cached
        doc = ""
        try:
            with open(a, "rb") as f:
                head = f.read(4096).decode("utf-8", errors="ignore")
            m = _DOC_RE.search(head)
            if m:
                raw = m.group("body").strip()
                lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
                doc = lines[0] if lines else ""
                doc = re.sub(r"\s+", " ", doc)[:110]
        except OSError:
            doc = ""
        if len(_DOC_CACHE) > 256:
            _DOC_CACHE.clear()
        _DOC_CACHE[key] = doc
        return doc
    return ""


# --------------------------------------------------------------------------- #
# 服务采集（guard.json + autopilot state + jobs 看护器 + WorkBuddy 监听发现）
# --------------------------------------------------------------------------- #

def _load_json(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _safe_call(fn, default):
    try:
        return fn()
    except Exception:  # noqa: BLE001
        return default


def light_snapshot():
    """报告专用的轻量进程快照：只枚举「正在监听的 pid」及其祖先链。

    不走 autopilot._psutil_snapshot 的全量 process_iter —— Windows 上
    ppid_map() 一次要 6+ 秒（446 进程），报告每 2 秒刷新扛不住。
    返回 (procs, listening)，结构与 autopilot.snapshot() 一致；
    psutil 不可用返回 None（调用方降级）。
    """
    try:
        import psutil
    except ImportError:
        return None
    try:
        conns = psutil.net_connections(kind="tcp")
    except Exception:  # noqa: BLE001
        return None

    listening: dict[int, set[int]] = {}
    for c in conns:
        try:
            if c.status != psutil.CONN_LISTEN or not c.pid:
                continue
            port = int(c.laddr.port)
        except (AttributeError, TypeError, ValueError):
            continue
        if 0 < port < 65536:
            listening.setdefault(int(c.pid), set()).add(port)
    if not listening:
        return {}, {}

    procs: dict[int, dict] = {}

    def load(pid: int) -> dict:
        if pid in procs:
            return procs[pid]
        info = {"pid": int(pid), "ppid": 0, "name": "", "exe": "",
                "cmdline": [], "cwd": "", "create_time": 0.0}
        try:
            p = psutil.Process(pid)
            info["ppid"] = int(_safe_call(p.ppid, 0) or 0)
            info["name"] = _safe_call(p.name, "") or ""
            info["exe"] = _safe_call(p.exe, "") or ""
            info["cmdline"] = list(_safe_call(p.cmdline, []) or [])
            info["cwd"] = _safe_call(p.cwd, "") or ""
            info["create_time"] = float(_safe_call(p.create_time, 0.0) or 0.0)
        except Exception:  # noqa: BLE001
            pass
        procs[pid] = info
        return info

    for pid in list(listening):
        cur = load(pid)["ppid"]
        depth = 0
        seen = {pid}
        while cur and cur not in seen and depth < 16:
            seen.add(cur)
            nxt = load(cur)
            if not nxt["name"]:
                break
            cur = nxt["ppid"]
            depth += 1
    return procs, listening


def _load_status(home: str, job_id: str):
    if not job_id:
        return None
    return _load_json(os.path.join(home, "jobs", job_id, "status.json"))


def _job_has_live_watchdog(home: str, job_id: str, vitals_mod) -> bool:
    p = os.path.join(home, "jobs", job_id, "watchdog.pid")
    try:
        with open(p, encoding="utf-8") as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        return False
    return bool(vitals_mod.pid_alive(pid))


def list_services(home: str = HOME, now: float | None = None,
                  procs: dict | None = None, listening: dict | None = None) -> list[dict]:
    """列出受管 + 被发现的监听端口服务（含无监听时的受管条目）。"""
    from . import autopilot, keepalive, vitals

    home = os.path.expanduser(home)
    now = _now() if now is None else now
    if procs is None or listening is None:
        snap = light_snapshot()
        if snap is None:
            snap = autopilot.snapshot()
        procs, listening = snap

    # 端口 → 当前监听 pid（同端口多实例取最早启动的，与 discover_listening 一致）
    port_owner: dict[int, int] = {}
    for pid, ports in (listening or {}).items():
        for p in ports or ():
            cur = port_owner.get(p)
            if cur is None or ((procs.get(pid) or {}).get("create_time") or 0) < \
                    ((procs.get(cur) or {}).get("create_time") or 0):
                port_owner[int(p)] = int(pid)

    entries: dict[int, dict] = {}

    # 1) guard.json 固定看护
    try:
        guard = keepalive.load_guard(home)
    except Exception:  # noqa: BLE001
        guard = []
    for e in guard or ():
        if not isinstance(e, dict):
            continue
        port = _int(e.get("port"))
        if not port:
            continue
        entries[port] = {
            "job_id": e.get("job_id") or f"guard-{port}",
            "managed_by": "guard",
            "argv": list(e.get("cmd") or []),
            "cwd": e.get("cwd") or "",
            "health": e.get("health"),
            "adopted_at": None,
            "restarts": 0,
        }

    # 2) autopilot 动态接管
    state = _load_json(os.path.join(home, "auto", "state.json")) or {}
    tracked = state.get("tracked") if isinstance(state, dict) else None
    if isinstance(tracked, dict):
        for jid, e in tracked.items():
            if not isinstance(e, dict):
                continue
            port = _int(e.get("port"))
            if not port or port in entries:
                continue
            entries[port] = {
                "job_id": jid,
                "managed_by": "autopilot",
                "argv": list(e.get("argv") or []),
                "cwd": e.get("cwd") or "",
                "health": None,
                "adopted_at": e.get("adopted_at"),
                "restarts": int(e.get("restarts") or 0),
                "known_pid": _int(e.get("pid")),
            }

    # 3) 其它 job（显式 watch 登记，有存活看护器才算受管）
    jobs_dir = os.path.join(home, "jobs")
    try:
        job_names = sorted(os.listdir(jobs_dir))
    except OSError:
        job_names = []
    for name in job_names:
        if any(e.get("job_id") == name for e in entries.values()):
            continue
        spec = _load_json(os.path.join(jobs_dir, name, "spec.json"))
        if not isinstance(spec, dict):
            continue
        probes = spec.get("probes") or {}
        port = _int(probes.get("port"))
        if not port:
            continue
        live_wd = _job_has_live_watchdog(home, name, vitals)
        if port in entries:
            continue
        # 只有看护器还活着才算受管；遗留死 job 忽略（端口若在监听走 untracked 发现）
        if not live_wd:
            continue
        entries[port] = {
            "job_id": name,
            "managed_by": "watch" if live_wd else "watch-offline",
            "argv": list(spec.get("argv") or []),
            "cwd": spec.get("cwd") or "",
            "health": probes.get("health_url"),
            "adopted_at": spec.get("started_at"),
            "restarts": 0,
            "known_pid": _int(probes.get("pid")),
        }

    # 4) 未被纳管、但 WorkBuddy 派发且正在监听的端口
    try:
        found = autopilot.discover_listening(procs, listening)
    except Exception:  # noqa: BLE001
        found = []
    for svc in found:
        for port in svc.get("ports") or ():
            port = _int(port)
            if not port or port in entries:
                continue
            entries[port] = {
                "job_id": "",
                "managed_by": "untracked",
                "argv": list(svc.get("cmdline") or []),
                "cwd": svc.get("cwd") or "",
                "health": None,
                "adopted_at": None,
                "restarts": 0,
                "known_pid": _int(svc.get("pid")),
                "name_hint": svc.get("name") or "",
                "create_hint": svc.get("create_time"),
            }

    out: list[dict] = []
    for port in sorted(entries):
        e = entries[port]
        pid = port_owner.get(port)
        proc = procs.get(pid) if pid else None
        if proc is None and e.get("known_pid"):
            kp = e["known_pid"]
            if kp in procs:
                proc, pid = procs[kp], kp
        st = _load_status(home, e.get("job_id") or "")
        argv = list((proc or {}).get("cmdline") or e.get("argv") or [])
        started = (proc or {}).get("create_time") or e.get("create_hint")
        verdict = (st or {}).get("verdict") or {}
        name = (proc or {}).get("name") or e.get("name_hint") or ""
        if not name and argv:
            name = os.path.basename(str(argv[0]).replace("\\", "/"))
        cmdline = " ".join(str(x) for x in argv)
        if len(cmdline) > 260:
            cmdline = cmdline[:260] + " …"
        listening_yes = bool(proc and port in (listening.get(pid) or set()))
        state = (st or {}).get("state") or ("listening" if listening_yes else "offline")
        out.append({
            "port": port,
            "pid": pid or e.get("known_pid"),
            "job_id": e.get("job_id") or "",
            "managed_by": e.get("managed_by") or "",
            "name": name,
            "argv": argv,
            "cmdline": cmdline,
            "cwd": (proc or {}).get("cwd") or e.get("cwd") or "",
            "health": e.get("health"),
            "listening": listening_yes,
            "started_at": float(started) if started else None,
            "uptime_sec": (now - float(started)) if started else None,
            "adopted_at": e.get("adopted_at"),
            "restarts": int(e.get("restarts") or 0),
            "state": state,
            "rule": verdict.get("rule") or "",
            "reason": verdict.get("reason") or "",
        })

    # 5) 无端口长任务（autopilot wb-np-*，pid 存活观察；已退出的不显示）
    for jid, e in (tracked.items() if isinstance(tracked, dict) else ()):
        if not isinstance(e, dict) or not e.get("portless"):
            continue
        pid = _int(e.get("pid"))
        if not pid:
            continue
        proc = procs.get(pid)
        alive = bool(proc)
        if not alive:
            try:
                alive = vitals.pid_alive(pid)
            except Exception:  # noqa: BLE001
                alive = False
        if not alive:
            continue
        st_doc = _load_status(home, jid)
        verdict2 = (st_doc or {}).get("verdict") or {}
        argv2 = list((proc or {}).get("cmdline") or e.get("argv") or [])
        started2 = (proc or {}).get("create_time") or e.get("adopted_at")
        name2 = (proc or {}).get("name") or e.get("name") or (
            os.path.basename(str(argv2[0]).replace("\\", "/")) if argv2 else "")
        cmdline2 = " ".join(str(x) for x in argv2)
        if len(cmdline2) > 260:
            cmdline2 = cmdline2[:260] + " …"
        out.append({
            "port": None,
            "portless": True,
            "pid": pid,
            "job_id": jid,
            "managed_by": "autopilot",
            "name": name2,
            "argv": argv2,
            "cmdline": cmdline2,
            "cwd": (proc or {}).get("cwd") or e.get("cwd") or "",
            "health": None,
            "listening": False,
            "started_at": float(started2) if started2 else None,
            "uptime_sec": (now - float(started2)) if started2 else None,
            "adopted_at": e.get("adopted_at"),
            "restarts": 0,
            "state": (st_doc or {}).get("state") or "healthy",
            "rule": verdict2.get("rule") or "service.alive_only",
            "reason": verdict2.get("reason") or "无端口任务 pid 存活观察",
        })
    return out


# --------------------------------------------------------------------------- #
# 会话归属
# --------------------------------------------------------------------------- #

def match_session(svc: dict, sessions: list[dict]):
    """按进程 cwd → argv 路径 把服务归属到会话，返回 (session, how)。"""
    cwd = _norm(svc.get("cwd"))
    best = None
    if cwd:
        for s in sessions:
            if s.get("cwd_norm") == cwd and (best is None or
                                             (s.get("updated_ms") or 0) > (best.get("updated_ms") or 0)):
                best = s
        if best:
            return best, "cwd"
    blob = _norm(svc.get("cmdline") or " ".join(svc.get("argv") or []))
    if blob:
        for s in sessions:
            c = s.get("cwd_norm") or ""
            if len(c) > 12 and c in blob:
                if best is None or (s.get("updated_ms") or 0) > (best.get("updated_ms") or 0):
                    best = s
        if best:
            return best, "argv"
    return None, None


def _service_tokens(svc: dict) -> set[str]:
    """从 argv/进程名提取可搜索的服务标识（脚本主名 / exe 名，长度 ≥ 4）。"""
    skip = {"python", "pythonw", "python314", "node", "cmd", "bash", "sh"}
    toks: set[str] = set()
    for a in svc.get("argv") or []:
        base = str(a).replace("\\", "/").rsplit("/", 1)[-1].strip().lower()
        for ext in (".py", ".exe", ".js", ".mjs", ".bat", ".cmd"):
            if base.endswith(ext):
                stem = base[: -len(ext)]
                if len(stem) >= 4 and stem not in skip:
                    toks.add(stem)
                break
    if not toks:
        nm = (svc.get("name") or "").lower()
        stem = nm.rsplit(".", 1)[0] if "." in nm else nm
        if len(stem) >= 4 and stem not in skip:
            toks.add(stem)
    return toks


def find_session_for_service(svc: dict, sessions: list[dict],
                             exclude_sid: str | None = None,
                             limit: int = 16, recent_days: int = 14):
    """弱兜底：在最近会话 JSONL 尾部搜服务标识（脚本名，优先于端口号），
    命中多个时选「会话最后活跃时间最贴近服务启动时刻」的那个。

    exclude_sid 通常传当前 MCP 所属会话：监控/汇报会话自己会大量提到各服务，
    不排除会把所有服务都归到它头上。
    """
    port = _int(svc.get("port"))
    tokens = _service_tokens(svc)
    if not tokens and not port:
        return None
    tok_pat = (re.compile("|".join(re.escape(t) for t in sorted(tokens)), re.I)
               if tokens else None)
    port_pat = re.compile(rf"(?<!\d){port}(?!\d)") if port else None
    pat_sig = "||".join((tok_pat.pattern if tok_pat else "",
                         port_pat.pattern if port_pat else ""))
    cutoff = time.time() * 1000 - recent_days * 86400 * 1000
    anchor = float(svc.get("started_at") or svc.get("adopted_at") or time.time())
    hits: list[dict] = []
    checked = 0
    for s in sessions:  # 已按 updated_ms 降序
        if (s.get("updated_ms") or 0) < cutoff:
            break
        if exclude_sid and s.get("id") == exclude_sid:
            continue
        if checked >= limit:
            break
        path = session_jsonl_path(s.get("id") or "")
        if not path:
            continue
        checked += 1
        try:
            st = os.stat(path)
        except OSError:
            continue
        key = (path, st.st_mtime_ns, st.st_size, pat_sig)
        hit = _PORT_HIT_CACHE.get(key)
        if hit is None:
            try:
                with open(path, "rb") as f:
                    f.seek(max(0, st.st_size - _JSONL_TAIL_BYTES))
                    tail = f.read().decode("utf-8", errors="ignore")
                ok = bool(tok_pat.search(tail)) if tok_pat is not None else True
                if ok and port_pat is not None:
                    ok = bool(port_pat.search(tail))
                hit = ok
            except OSError:
                hit = False
            if len(_PORT_HIT_CACHE) > 1024:
                _PORT_HIT_CACHE.clear()
            _PORT_HIT_CACHE[key] = hit
        if hit:
            hits.append(s)
    if not hits:
        return None
    hits.sort(key=lambda s: abs((s.get("updated_ms") or 0) / 1000.0 - anchor))
    return hits[0]


def attach_sessions(services: list[dict], sessions: list[dict], now: float,
                    exclude_sid: str | None = None) -> None:
    """就地补充 svc['session'] / svc['session_match'] / svc['intro']。"""
    for svc in services:
        s, how = match_session(svc, sessions)
        if s is None:
            s = find_session_for_service(svc, sessions, exclude_sid=exclude_sid)
            how = "port" if s is not None else None
        if s is not None:
            if not s.get("summary"):
                s["summary"] = session_summary(s)
            svc["session"] = public_session(s, now)
            svc["session_match"] = how
        else:
            svc["session"] = None
            svc["session_match"] = None
        svc["intro"] = (
            (s.get("summary") if s else "")
            or _script_doc(svc.get("argv") or [])
            or (svc.get("cmdline") or "")[:140]
            or "—"
        )


# --------------------------------------------------------------------------- #
# 快照
# --------------------------------------------------------------------------- #

def collect(home: str = HOME, now: float | None = None,
            sessions: list[dict] | None = None,
            services: list[dict] | None = None,
            current_sid: str | None = None) -> dict:
    """生成完整报告快照（纯数据，可 JSON 序列化）。"""
    home = os.path.expanduser(home)
    now = _now() if now is None else now
    if sessions is None:
        sessions = load_sessions()
    if services is None:
        services = list_services(home, now=now)
    if current_sid is None:
        current_sid = env_session_id()

    attach_sessions(services, sessions, now, exclude_sid=current_sid)

    cur = None
    if current_sid:
        for s in sessions:
            if s.get("id") == current_sid:
                cur = s
                break
        if cur is not None and not cur.get("summary"):
            cur["summary"] = session_summary(cur)

    return {
        "generated_at": now,
        "generated_str": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
        "home": home,
        "current_session": public_session(cur, now) if cur else None,
        "summary": {
            "listening": sum(1 for s in services if s.get("listening")),
            "portless": sum(1 for s in services if s.get("portless")),
            "managed": sum(1 for s in services if s.get("managed_by") not in ("untracked",)),
            "total": len(services),
            "sessions": len({s["session"]["id"] for s in services if s.get("session")}),
        },
        "services": services,
    }


def collect_cached(home: str = HOME) -> dict:
    """带 1 秒内存缓存的 collect，避免多标签页同时轮询重复枚举进程。"""
    home = os.path.expanduser(home)
    bucket = int(time.time() / _SNAPSHOT_TTL)
    key = (home, bucket)
    with _SNAPSHOT_LOCK:
        hit = _SNAPSHOT_CACHE.get(key)
        if hit is not None:
            return hit[1]
    data = collect(home)
    with _SNAPSHOT_LOCK:
        _SNAPSHOT_CACHE.clear()
        _SNAPSHOT_CACHE[key] = (time.time(), data)
    return data


# --------------------------------------------------------------------------- #
# HTML 渲染（SSR 首屏；前端 JS 用同一结构局部刷新）
# --------------------------------------------------------------------------- #

_CSS = """
:root{
  --bg:#f3f5f9; --card:#ffffff; --line:#e4e8f0; --text:#1e293b; --muted:#64748b;
  --ok:#0e8a4f; --ok-bg:#e3f5eb; --warn:#a16207; --warn-bg:#fef3c7;
  --err:#c0392b; --err-bg:#fdecea; --blue:#2563eb; --blue-bg:#e8f0fe;
  --purple:#7c3aed; --purple-bg:#f1eafe;
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font-size:14px;line-height:1.5;
  font-family:"Segoe UI","Microsoft YaHei",system-ui,-apple-system,"PingFang SC",sans-serif}
.wrap{max-width:1320px;margin:0 auto;padding:26px 22px 48px}
header{display:flex;justify-content:space-between;align-items:flex-end;gap:16px;flex-wrap:wrap;margin-bottom:18px}
h1{font-size:22px;margin:0;letter-spacing:.2px}
h1 small{font-size:13px;font-weight:500;color:var(--muted);margin-left:8px}
.sub{color:var(--muted);font-size:12.5px;margin:5px 0 0}
.right{text-align:right;font-size:12.5px;color:var(--muted)}
.live{display:inline-flex;align-items:center;gap:6px;color:var(--ok);font-weight:700;letter-spacing:.4px}
.live .dot{width:8px;height:8px;border-radius:50%;background:var(--ok);animation:pulse 1.6s infinite}
.live.off{color:var(--err)}
.live.off .dot{background:var(--err);animation:none}
@keyframes pulse{50%{opacity:.35}}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin-bottom:14px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px;min-width:0}
.card .k{font-size:12px;color:var(--muted)}
.card .v{font-size:25px;font-weight:750;margin-top:3px;line-height:1.2}
.card .v.sm{font-size:15px;font-weight:650;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:6px}
.card .sub2{font-size:12px;color:var(--muted);margin-top:3px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.panel{background:var(--card);border:1px solid var(--line);border-radius:12px;overflow-x:auto}
table{width:100%;border-collapse:collapse;min-width:1020px}
th{font-size:12px;color:var(--muted);text-align:left;padding:11px 14px;background:#fafbfd;
  border-bottom:1px solid var(--line);font-weight:650;white-space:nowrap}
td{padding:12px 14px;border-bottom:1px solid var(--line);vertical-align:top}
tr:last-child td{border-bottom:none}
tbody tr:hover td{background:#fafcff}
.port{font-family:Consolas,"Cascadia Mono",monospace;font-weight:700;font-size:14.5px;color:var(--blue);
  background:var(--blue-bg);padding:2px 9px;border-radius:8px;display:inline-block}
.mono{font-family:Consolas,"Cascadia Mono",monospace;font-size:12px}
.muted{color:var(--muted);font-size:12px}
.badge{display:inline-block;padding:2px 9px;border-radius:999px;font-size:12px;font-weight:650;white-space:nowrap}
.b-ok{background:var(--ok-bg);color:var(--ok)}
.b-warn{background:var(--warn-bg);color:var(--warn)}
.b-err{background:var(--err-bg);color:var(--err)}
.b-blue{background:var(--blue-bg);color:var(--blue)}
.b-purple{background:var(--purple-bg);color:var(--purple)}
.b-mute{background:#eef1f5;color:#475569}
.title{font-weight:650}
.trunc{max-width:330px;overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical}
.uptime{font-variant-numeric:tabular-nums;font-weight:600;white-space:nowrap}
.empty{padding:34px 16px;text-align:center;color:var(--muted)}
footer{margin-top:14px;color:var(--muted);font-size:12px;display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap}
"""

_JS = r"""
(function(){
  var DATA = window.__REPORT__;
  function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){
    return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];});}
  function fmtDur(sec){
    if(sec==null||isNaN(sec)) return '—';
    sec=Math.max(0,Math.floor(sec));
    var d=Math.floor(sec/86400), h=Math.floor(sec%86400/3600),
        m=Math.floor(sec%3600/60), s=sec%60;
    if(d>0) return d+'天 '+h+'小时';
    if(h>0) return h+'小时 '+m+'分';
    if(m>0) return m+'分 '+s+'秒';
    return s+'秒';
  }
  function stateBadge(s){
    var st=String(s.state||'').toLowerCase();
    if(s.portless){
      if(st==='healthy'||st==='running'||st==='ok') return '<span class="badge b-ok">'+esc(st)+'</span>';
      if(st==='failed'||st==='stalled'||st==='degraded'||st==='error') return '<span class="badge b-err">'+esc(st)+'</span>';
      return '<span class="badge b-blue">'+esc(st||'running')+'</span>';
    }
    if(!s.listening) return '<span class="badge b-mute">未监听 / 离线</span>';
    if(st==='healthy'||st==='running'||st==='finished'||st==='ok') return '<span class="badge b-ok">'+esc(st)+'</span>';
    if(st==='failed'||st==='stalled'||st==='degraded'||st==='error') return '<span class="badge b-err">'+esc(st)+'</span>';
    return '<span class="badge b-blue">'+esc(st||'listening')+'</span>';
  }
  var MATCH_ZH={cwd:'工作目录',argv:'命令行路径',port:'会话提及服务'};
  function rowHtml(s){
    var sess=s.session, sessHtml;
    if(sess){
      var how=MATCH_ZH[s.session_match]||'';
      sessHtml='<div class="title">'+esc(sess.title||'(无标题会话)')+'</div>'+
        '<div class="muted"><span class="mono">'+esc(String(sess.id||'').slice(0,8))+'</span> · '+esc(sess.status||'')+(how?' · '+esc(how):'')+'</div>';
      if(sess.summary) sessHtml+='<div class="muted trunc" style="max-width:260px;margin-top:3px" title="'+esc(sess.summary)+'">'+esc(sess.summary)+'</div>';
    } else {
      sessHtml='<div class="muted">未关联会话</div><div class="muted mono" title="'+esc(s.cwd||'')+'">'+esc((s.cwd||'—').slice(0,42))+'</div>';
    }
    var intro=esc(s.intro||'—'), cmd=esc(s.cmdline||'');
    var mb=s.managed_by||'', label={guard:'guard.json',autopilot:'autopilot',watch:'watch','watch-offline':'watch(离线)',untracked:'未纳入看护'}[mb]||mb;
    var bcls=(mb==='guard'||mb==='autopilot'||mb==='watch')?'b-purple':'b-mute';
    var mg='<span class="badge '+bcls+'">'+esc(label)+'</span>';
    if(s.job_id) mg+='<div class="muted mono">'+esc(s.job_id)+'</div>';
    var extra=[];
    if(s.restarts) extra.push('重启 '+esc(s.restarts)+' 次');
    if(s.rule) extra.push(esc(s.rule));
    if(extra.length) mg+='<div class="muted">'+extra.join(' · ')+'</div>';
    var up=(s.uptime_sec!=null)?('<td class="uptime" data-started="'+(s.started_at||'')+'">'+fmtDur(s.uptime_sec)+'</td>'):'<td class="uptime">—</td>';
    var portCell=s.portless?'<span class="port" style="background:var(--purple-bg);color:var(--purple)">无端口</span>':'<span class="port">'+esc(s.port)+'</span>';
    return '<tr>'+
      '<td>'+portCell+'</td>'+
      '<td><div class="title">'+esc(s.name||'?')+' <span class="mono muted">pid '+esc(s.pid||'—')+'</span></div>'+
        '<div class="muted mono trunc" style="max-width:260px" title="'+cmd+'">'+cmd+'</div></td>'+
      '<td>'+stateBadge(s)+'</td>'+ up +
      '<td>'+sessHtml+'</td>'+
      '<td><div class="trunc" title="'+intro+'">'+intro+'</div><div class="muted mono" style="margin-top:3px" title="'+cmd+'">'+esc((s.cmdline||'').slice(0,90))+'</div></td>'+
      '<td>'+mg+'</td></tr>';
  }
  function render(d){
    var ss=d.services||[], sum=d.summary||{};
    document.getElementById('c-listen').textContent=sum.listening||0;
    document.getElementById('c-listen-sub').textContent='监听 '+(sum.listening||0)+' + 无端口任务 '+(sum.portless||0)+'，共 '+(sum.total||0)+' 项';
    document.getElementById('c-managed').textContent=sum.managed||0;
    document.getElementById('c-managed-sub').textContent='guard / autopilot / watch';
    document.getElementById('c-sessions').textContent=sum.sessions||0;
    document.getElementById('c-sessions-sub').textContent='按会话归属去重';
    var cs=d.current_session, ctitle=document.getElementById('c-cur'), csub=document.getElementById('c-cur-sub');
    if(cs){
      ctitle.textContent=cs.title||'(无标题会话)';
      csub.textContent=cs.id+' · '+(cs.age_sec!=null?('已进行 '+fmtDur(cs.age_sec)):'');
    } else {
      ctitle.textContent='—';
      csub.textContent='未识别到当前 MCP 所属会话';
    }
    var body=document.getElementById('rows');
    if(!ss.length){ body.innerHTML='<tr><td colspan="7" class="empty">暂无被看护或发现的监听服务</td></tr>'; }
    else body.innerHTML=ss.map(rowHtml).join('');
    document.getElementById('gen').textContent=d.generated_str||'';
  }
  function tickUptime(){
    var now=Date.now()/1000;
    document.querySelectorAll('[data-started]').forEach(function(el){
      var st=parseFloat(el.getAttribute('data-started'));
      if(isFinite(st)&&st>0) el.textContent=fmtDur(now-st);
    });
  }
  function setLive(ok){
    var el=document.getElementById('live');
    if(ok){ el.className='live'; el.querySelector('span.t').textContent='LIVE'; }
    else { el.className='live off'; el.querySelector('span.t').textContent='连接中断'; }
  }
  function refresh(){
    fetch('/api/report',{cache:'no-store'}).then(function(r){
      if(!r.ok) throw new Error('HTTP '+r.status);
      return r.json();
    }).then(function(d){ window.__REPORT__=d; DATA=d; render(d); setLive(true); })
      .catch(function(){ setLive(false); });
  }
  render(DATA);
  setInterval(refresh, 2000);
  setInterval(tickUptime, 1000);
})();
"""


def _row_html(s: dict) -> str:
    """SSR 单行（与前端 rowHtml 结构一致）。"""
    st = (s.get("state") or "").lower()
    if s.get("portless"):
        if st in ("healthy", "running", "ok"):
            badge = f'<span class="badge b-ok">{_e(st)}</span>'
        elif st in ("failed", "stalled", "degraded", "error"):
            badge = f'<span class="badge b-err">{_e(st)}</span>'
        else:
            badge = f'<span class="badge b-blue">{_e(st or "running")}</span>'
    elif not s.get("listening"):
        badge = '<span class="badge b-mute">未监听 / 离线</span>'
    elif st in ("healthy", "running", "finished", "ok"):
        badge = f'<span class="badge b-ok">{_e(st)}</span>'
    elif st in ("failed", "stalled", "degraded", "error"):
        badge = f'<span class="badge b-err">{_e(st)}</span>'
    else:
        badge = f'<span class="badge b-blue">{_e(st or "listening")}</span>'

    sess = s.get("session")
    if sess:
        how = {"cwd": "工作目录", "argv": "命令行路径", "port": "会话提及服务"}.get(
            s.get("session_match") or "", "")
        sess_html = (
            f'<div class="title">{_e(sess.get("title") or "(无标题会话)")}</div>'
            f'<div class="muted"><span class="mono">{_e((sess.get("id") or "")[:8])}</span> · '
            f'{_e(sess.get("status") or "")}{(" · " + _e(how)) if how else ""}</div>'
        )
        if sess.get("summary"):
            sess_html += (f'<div class="muted trunc" style="max-width:260px;margin-top:3px" '
                          f'title="{_e(sess["summary"])}">{_e(sess["summary"])}</div>')
    else:
        sess_html = (f'<div class="muted">未关联会话</div>'
                     f'<div class="muted mono" title="{_e(s.get("cwd") or "")}">'
                     f'{_e((s.get("cwd") or "—")[:42])}</div>')

    intro = _e(s.get("intro") or "—")
    cmd = _e(s.get("cmdline") or "")
    mb = s.get("managed_by") or ""
    label = {"guard": "guard.json", "autopilot": "autopilot", "watch": "watch",
             "watch-offline": "watch(离线)", "untracked": "未纳入看护"}.get(mb, mb)
    bcls = "b-purple" if mb in ("guard", "autopilot", "watch") else "b-mute"
    mg = f'<span class="badge {bcls}">{_e(label)}</span>'
    if s.get("job_id"):
        mg += f'<div class="muted mono">{_e(s["job_id"])}</div>'
    extra = []
    if s.get("restarts"):
        extra.append(f'重启 {int(s["restarts"])} 次')
    if s.get("rule"):
        extra.append(_e(s["rule"]))
    if extra:
        mg += f'<div class="muted">{" · ".join(extra)}</div>'

    if s.get("uptime_sec") is not None:
        up = (f'<td class="uptime" data-started="{_e(s.get("started_at"))}">'
              f'{_e(fmt_dur(s.get("uptime_sec")))}</td>')
    else:
        up = '<td class="uptime">—</td>'

    port_cell = (
        '<span class="port" style="background:var(--purple-bg);color:var(--purple)">无端口</span>'
        if s.get("portless") else f'<span class="port">{_e(s.get("port"))}</span>')
    return (
        f'<tr><td>{port_cell}</td>'
        f'<td><div class="title">{_e(s.get("name") or "?")} '
        f'<span class="mono muted">pid {_e(s.get("pid") or "—")}</span></div>'
        f'<div class="muted mono trunc" style="max-width:260px" title="{cmd}">{cmd}</div></td>'
        f'<td>{badge}</td>{up}<td>{sess_html}</td>'
        f'<td><div class="trunc" title="{intro}">{intro}</div>'
        f'<div class="muted mono" style="margin-top:3px" title="{cmd}">{_e((s.get("cmdline") or "")[:90])}</div></td>'
        f'<td>{mg}</td></tr>'
    )


def render_html(data: dict) -> str:
    """生成完整 HTML（SSR 首屏 + 内嵌快照 + 每 2 秒轮询）。"""
    summary = data.get("summary") or {}
    services = data.get("services") or []
    cur = data.get("current_session")
    if services:
        rows = "".join(_row_html(s) for s in services)
    else:
        rows = '<tr><td colspan="7" class="empty">暂无被看护或发现的监听服务</td></tr>'
    if cur:
        cur_title = cur.get("title") or "(无标题会话)"
        cur_sub = f'{cur.get("id") or ""} · 已进行 {fmt_dur(cur.get("age_sec"))}'
    else:
        cur_title = "—"
        cur_sub = "未识别到当前 MCP 所属会话"
    snapshot_json = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>longwatch 实时看护报告</title>
<style>{_CSS}</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>longwatch <small>实时看护报告</small></h1>
      <p class="sub">监听端口 · 会话归属 · 运行时长 · 任务简介（每 2 秒自动刷新）</p>
    </div>
    <div class="right">
      <div id="live" class="live"><span class="dot"></span><span class="t">LIVE</span></div>
      <div>生成时间 <span id="gen">{_e(data.get("generated_str"))}</span></div>
    </div>
  </header>

  <section class="cards">
    <div class="card"><div class="k">监听端口</div><div class="v" id="c-listen">{_e(summary.get("listening", 0))}</div>
      <div class="sub2" id="c-listen-sub">监听 {_e(summary.get("listening", 0))} + 无端口任务 {_e(summary.get("portless", 0))}，共 {_e(summary.get("total", 0))} 项</div></div>
    <div class="card"><div class="k">受看护服务</div><div class="v" id="c-managed">{_e(summary.get("managed", 0))}</div>
      <div class="sub2" id="c-managed-sub">guard / autopilot / watch</div></div>
    <div class="card"><div class="k">关联会话</div><div class="v" id="c-sessions">{_e(summary.get("sessions", 0))}</div>
      <div class="sub2" id="c-sessions-sub">按会话归属去重</div></div>
    <div class="card"><div class="k">报告所属会话（当前 MCP）</div><div class="v sm" id="c-cur">{_e(cur_title)}</div>
      <div class="sub2" id="c-cur-sub">{_e(cur_sub)}</div></div>
  </section>

  <div class="panel">
    <table>
      <thead>
        <tr><th>端口</th><th>服务进程</th><th>状态</th><th>已运行</th>
            <th>会话任务</th><th>任务简介</th><th>看护</th></tr>
      </thead>
      <tbody id="rows">{rows}</tbody>
    </table>
  </div>

  <footer>
    <span>数据来源：~/.longwatch（guard.json / auto/state.json / jobs）+ workbuddy.db sessions + 会话 JSONL</span>
    <span>GET /api/report · GET /health</span>
  </footer>
</div>
<script>window.__REPORT__ = {snapshot_json};</script>
<script>{_JS}</script>
</body>
</html>
"""


# --------------------------------------------------------------------------- #
# HTTP 服务
# --------------------------------------------------------------------------- #

class _Handler(BaseHTTPRequestHandler):
    server_version = "longwatch-report/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 静默：MCP stdio 场景 stdout/stderr 都不能污染
        pass

    def _send(self, status: int, ctype: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        home = getattr(self.server, "home", HOME)
        try:
            if path in ("/", "/index.html"):
                data = collect_cached(home)
                self._send(200, "text/html; charset=utf-8",
                           render_html(data).encode("utf-8"))
            elif path == "/api/report":
                data = collect_cached(home)
                self._send(200, "application/json; charset=utf-8",
                           json.dumps(data, ensure_ascii=False).encode("utf-8"))
            elif path == "/health":
                self._send(200, "application/json; charset=utf-8", b'{"ok":true}')
            else:
                self._send(404, "text/plain; charset=utf-8", b"not found")
        except Exception as e:  # noqa: BLE001
            self._send(500, "text/plain; charset=utf-8", f"report error: {e}".encode("utf-8"))


class _ReportServer(ThreadingHTTPServer):
    # Windows 上 SO_REUSEADDR 允许多个进程绑定同一端口（双监听老坑），必须关掉
    allow_reuse_address = False
    daemon_threads = True
    allow_reuse_port = False

    def __init__(self, addr, handler, home: str):
        self.home = home
        super().__init__(addr, handler)


def make_server(home: str = HOME, port: int = DEFAULT_PORT, host: str = "127.0.0.1"):
    """绑定 127.0.0.1:<port>；端口被占用抛 OSError。"""
    return _ReportServer((host, int(port)), _Handler, os.path.expanduser(home))


def _log(msg: str, home: str = HOME) -> None:
    """写 ~/.longwatch/logs/report.log（静默失败）。"""
    try:
        d = os.path.join(os.path.expanduser(home), "logs")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "report.log"), "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except OSError:
        pass


def default_port() -> int:
    raw = os.environ.get(REPORT_ENV_PORT)
    try:
        return int(raw) if raw else DEFAULT_PORT
    except ValueError:
        return DEFAULT_PORT


def start_in_thread(home: str = HOME, port: int | None = None):
    """供 MCP server 调用：后台线程起报告 HTTP 服务，返回 state dict 或 None。

    端口被占用（同机已有 MCP 实例在提供报告）或环境变量关闭时返回 None，
    绝不抛异常、绝不往 stdout 写东西（MCP stdio 协议独占）。
    """
    if os.environ.get(REPORT_ENV_OFF, "").strip().lower() in ("1", "true", "yes", "on"):
        return None
    home = os.path.expanduser(home)
    port = default_port() if port is None else int(port)
    try:
        httpd = make_server(home, port)
    except OSError as e:
        _log(f"report server 未启动（端口 {port} 可能已被占用）: {e}", home)
        return None
    except Exception as e:  # noqa: BLE001
        _log(f"report server 启动失败: {type(e).__name__}: {e}", home)
        return None

    t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.5},
                         name="longwatch-report", daemon=True)
    t.start()
    url = f"http://127.0.0.1:{port}/"
    try:
        with open(os.path.join(home, "report.url"), "w", encoding="utf-8") as f:
            f.write(url + "\n")
    except OSError:
        pass
    _log(f"report server 已启动 {url} (home={home})", home)
    return {"httpd": httpd, "thread": t, "url": url, "port": port}


def stop(state) -> None:
    """停止 start_in_thread 返回的服务（幂等、静默）。"""
    if not state:
        return
    httpd = state.get("httpd")
    try:
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------------- #
# MCP 启动钩子：优先独立子进程（用带 psutil 的系统 Python），失败回退线程
# --------------------------------------------------------------------------- #

def _write_report_url(home: str, url: str) -> None:
    try:
        os.makedirs(home, exist_ok=True)
        with open(os.path.join(home, "report.url"), "w", encoding="utf-8") as f:
            f.write(url + "\n")
    except OSError:
        pass


def _port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _python_has_psutil(py: str) -> bool:
    kw = {"capture_output": True, "timeout": 5}
    if sys.platform == "win32":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        r = subprocess.run([py, "-c", "import psutil"], **kw)
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


_PICKED_PYTHON: str | None = None


def pick_python() -> str:
    """选一个带 psutil 的解释器（MCP server 可能跑在没 psutil 的 vendor python 里）。

    优先 sys.executable；否则试常见系统 Python（C:\\Python314 ...）；都没有就退回
    sys.executable（报告会降级为 netstat 口径）。结果进程内缓存。
    """
    global _PICKED_PYTHON
    if _PICKED_PYTHON:
        return _PICKED_PYTHON
    cands = [sys.executable]
    if sys.platform == "win32":
        cands += [r"C:\Python314\python.exe", r"C:\Python313\python.exe",
                  r"C:\Python312\python.exe", r"C:\Python311\python.exe"]
    cands.append(shutil.which("python") or "")
    cands.append(shutil.which("python3") or "")
    seen: set[str] = set()
    for py in cands:
        if not py or py in seen or not os.path.isfile(py):
            continue
        seen.add(py)
        if _python_has_psutil(py):
            _PICKED_PYTHON = py
            return py
    _PICKED_PYTHON = sys.executable
    return sys.executable


def ensure_report_server(home: str = HOME, port: int | None = None) -> dict:
    """MCP server 启动时调用：保证本机报告服务在跑。

    1) 端口已在监听（别的 MCP 实例/上次启动的子进程）→ 直接复用，不重复起
    2) 否则用带 psutil 的 Python 起一个独立子进程 `-m longwatch.report`
       （MCP 退出后报告仍在；自己跑在没 psutil 的 vendor python 里也不影响）
    3) 子进程起不来 → 回退到当前进程线程内起（降级采集仍可用）

    返回 {"running", "spawned", "url", "pid"[, "in_thread", "state", "error"]}。
    绝不抛异常、绝不写 stdout（MCP stdio 协议独占）。
    """
    if os.environ.get(REPORT_ENV_OFF, "").strip().lower() in ("1", "true", "yes", "on"):
        return {"running": False, "disabled": True}
    home = os.path.expanduser(home)
    port = default_port() if port is None else int(port)
    url = f"http://127.0.0.1:{port}/"
    if _port_open(port):
        _write_report_url(home, url)
        return {"running": True, "spawned": False, "url": url, "pid": None}

    # 独立子进程（系统 Python，带 psutil）
    py = pick_python()
    pkg_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    log_dir = os.path.join(home, "logs")
    try:
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, "report.stdout.log")
        with open(log_path, "ab") as fo:
            kwargs: dict = dict(
                cwd=pkg_root, stdin=subprocess.DEVNULL, stdout=fo, stderr=fo,
                close_fds=True, env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            )
            if sys.platform == "win32":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            else:
                kwargs["start_new_session"] = True
            p = subprocess.Popen(
                [py, "-m", "longwatch.report", "--port", str(port), "--home", home],
                **kwargs)
        deadline = time.time() + 4.0
        while time.time() < deadline:
            if _port_open(port, timeout=0.2):
                _write_report_url(home, url)
                _log(f"report 子进程已启动 pid={p.pid} py={py} {url}", home)
                return {"running": True, "spawned": True, "url": url, "pid": p.pid}
            rc = p.poll()
            if rc is not None:
                _log(f"report 子进程提前退出 exit={rc} py={py}", home)
                break
            time.sleep(0.15)
        else:
            _log(f"report 子进程未在 4s 内监听 {port} py={py}", home)
    except Exception as e:  # noqa: BLE001
        _log(f"report 子进程启动异常（回退线程内）: {type(e).__name__}: {e}", home)

    # 回退：当前进程线程内起（若端口已被竞态占用则返回 running=True 复用）
    if _port_open(port, timeout=0.2):
        _write_report_url(home, url)
        return {"running": True, "spawned": False, "url": url, "pid": None}
    state = start_in_thread(home, port)
    if state is None:
        return {"running": False, "spawned": False, "error": "start failed"}
    return {"running": True, "spawned": False, "url": state["url"], "pid": os.getpid(),
            "in_thread": True, "state": state}


def stop_report_server(info) -> None:
    """停止 ensure_report_server 起的线程内服务（独立子进程无需停，它自己常驻）。"""
    if isinstance(info, dict) and info.get("in_thread"):
        stop(info.get("state"))


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="longwatch.report",
        description="实时看护报告 HTTP 服务（监听端口 / 会话任务 / 运行时长 / 简介）")
    p.add_argument("--port", type=int, default=default_port(), help="端口（默认 18987）")
    p.add_argument("--home", default=HOME, help="longwatch home（默认 ~/.longwatch）")
    p.add_argument("--json", action="store_true", help="配合 --once：输出 JSON 快照")
    p.add_argument("--once", action="store_true", help="只输出一次快照后退出（不启动服务）")
    args = p.parse_args(argv)

    home = os.path.expanduser(args.home)
    if args.once:
        data = collect(home)
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            print(f"[report] {data['generated_str']} 端口 {data['summary']['total']}"
                  f"（监听 {data['summary']['listening']}） 会话 {data['summary']['sessions']}")
            for s in data["services"]:
                sess = s.get("session") or {}
                print(f"  :{s['port']} pid={s.get('pid')} {s.get('state')} "
                      f"up={fmt_dur(s.get('uptime_sec'))} 会话={sess.get('title') or '-'} "
                      f"| {s.get('intro', '')[:60]}")
        return 0

    try:
        httpd = make_server(home, args.port)
    except OSError as e:
        print(f"[report] 端口 {args.port} 不可用（可能已有报告服务在跑）: {e}",
              file=sys.stderr)
        return 1
    print(f"[report] http://127.0.0.1:{args.port}/  (home={home})", flush=True)
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
