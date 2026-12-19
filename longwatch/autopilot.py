# -*- coding: utf-8 -*-
"""longwatch.autopilot —— 动态发现「WorkBuddy 派发的监听端口」并常驻看护。

与 guard.json 的分工：
    guard.json   固定端口白名单（人工维护，如 label-8878）
    autopilot    **不写死端口**：每轮扫描本机 TCP LISTENING 端口，凡是
                 「WorkBuddy 派发的进程」在听的端口就接管；进程/端口消失
                 就退场（归档 job 目录），再次出现再接管。

「WorkBuddy 派发」的判定（任一命中即算，见 is_workbuddy_dispatched）：
    1. 父链能回溯到 WorkBuddy-app.exe —— 覆盖 bash → python 这类经 shell 派发的服务
    2. cmdline / exe / cwd 指向 ~/.workbuddy —— 工作区脚本、skills、spaces
    3. 父链或 cmdline 指向本仓库（longwatch 自测用）
排除：系统进程（%SystemRoot% 下）、WorkBuddy 自身及内置基础设施
（WorkBuddyCN\\versions 下的主程序/扩展、sandbox-cli、editor_sdk、workbuddy-cu* 等）、
longwatch 自己。已在 guard.json 固定看护或有存活看护器的端口跳过（避免双看护）。

生命周期（每个被发现的监听服务 → 一个 job：job_id = wb-<port>，端口取最小监听口）：
    discover → adopt：写 spec + 首轮 tick（status.json 进入 MCP job_list 视野）
    每 interval 秒 tick：
        healthy         → 不动（若本回合刚重启过则清零计数）
        needs_attention →
            exit_code == 0            → 正常退出 = 主动结束，退场不复活
            无 argv                   → 拿不到重启命令，退场（只观察）
            restarts >= max_restarts  → 放弃，退场
            否则                      → kill 旧 pid（若有）→ 等端口释放 → 按 argv spawn
                                        → 验证：新 pid 存活 + 端口重新可连且属于新 pid
    退场 = jobs/<job_id> 移到 retired_jobs/<job_id>-<ts>/，从 state 移除。
    同一端口再次出现（用户手动重起）→ 重新发现、重新接管、计数清零。

为什么是单个常驻进程而不是每 job 一个 watch：
    发现是动态的（端口/进程数不定），集中到一个 loop 才能保证同一端口不会被两个
    看护器重复管理，也省掉 N 个常驻 python 进程。

自指标记 `_SELF_MARKERS` 含 `longwatch.autopilot/cli/keepalive/mcp_server/report`

无端口长任务（`wb-np-<pid>`）：
    扫描会话 cwd / ~/.workbuddy 下的「解释器 + 可重放脚本参数」与 ffmpeg 这类
    长时媒体进程（不含 MCP/平台助手、不含 stdin 内联脚本、不含 shell 包装），
    存活超过 `task_min_age` 秒且没有任何监听端口 → 接管为只读看护（pid 存活
    = healthy；退出即退场，**不自动重启**，避免重跑剪辑任务重复产出）。
    这样「剪辑任务没监听端口」也能进报告与事件流。

由 keepalive（计划任务 longwatch-keepalive，非沙箱上下文）确保存活：
    ensure_autopilot() 读 autopilot.pid → 不在就拉起（前台子进程 + 日志落盘）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time

from . import act, discover, rounds, vitals

HOME = os.path.expanduser("~/.longwatch")
DEFAULT_INTERVAL = 5.0
DEFAULT_MAX_RESTARTS = 3
DEFAULT_VERIFY_TIMEOUT = 25.0
DEFAULT_BACKOFF = 10.0
JOB_PREFIX = "wb-"

# WorkBuddy 安装目录（主程序 / 内置 extension 的 node 服务 / editor_sdk 等都在下面）
_INFRA_MARKERS = ("workbuddycn/versions/",)
# 自指进程不算业务服务
_SELF_MARKERS = ("longwatch.autopilot", "longwatch.cli", "longwatch.keepalive",
                 "longwatch.mcp_server", "longwatch.report")
# 已安装第三方程序的目录：里面的进程绝不接管、绝不重启（QQLive / 浏览器 / 系统服务等）
_INSTALLED_PREFIXES = (
    "c:/windows/", "c:/program files/", "c:/program files (x86)/", "c:/programdata/",
)
# 脚本解释器：只有它们跑的「脚本服务」才值得按父链认作任务服务
_INTERP_NAMES = frozenset({
    "python.exe", "python3.exe", "pythonw.exe", "py.exe", "pyw.exe",
    "node.exe", "node", "deno.exe", "bun.exe", "ruby.exe", "php.exe",
})
# 用户自跑的下载器 / 传输守护（aria2c RPC 等）：不是会话长任务，不纳管、不看护
_DOWNLOADER_TOOLS = frozenset({
    "aria2c.exe", "aria2c", "qbittorrent.exe", "transmission-daemon.exe",
    "transmission-daemon", "motrix.exe",
})
# 命令行标记：aria2 的 launcher.py 包装（pythonw .../aria2/launcher.py）也算下载器
_DOWNLOADER_MARKERS = ("aria2c", "/aria2/", "qbittorrent", "transmission-daemon")


def _is_downloader(proc: dict) -> bool:
    """下载器进程（按进程名 / exe / argv0 / 命令行标记判定）。"""
    name = (proc.get("name") or "").lower()
    exe = _norm(proc.get("exe"))
    base = exe.rsplit("/", 1)[-1] if exe else ""
    argv = proc.get("argv") or proc.get("cmdline") or []
    argv0 = _norm(str(argv[0])).rsplit("/", 1)[-1] if argv else ""
    cmd = _norm(" ".join(str(x) for x in argv))
    return (name in _DOWNLOADER_TOOLS or base in _DOWNLOADER_TOOLS
            or argv0 in _DOWNLOADER_TOOLS
            or any(m in cmd for m in _DOWNLOADER_MARKERS))

_CWDS_CACHE: dict[str, object] = {"at": 0.0, "cwds": set()}


def _session_cwds(home: str | None = None, max_age: float = 60.0) -> set[str]:
    """WorkBuddy 会话工作目录集合（60s 缓存，只读 sqlite；缺失返回空集）。"""
    now = time.time()
    if now - float(_CWDS_CACHE.get("at") or 0) < max_age:
        return _CWDS_CACHE.get("cwds") or set()
    cwds: set[str] = set()
    try:
        db = os.path.join(os.path.expanduser("~/.workbuddy"), "workbuddy.db")
        if os.path.isfile(db):
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1.0)
            try:
                for (cwd,) in con.execute(
                        "select distinct cwd from sessions where deleted_at is null "
                        "and cwd is not null and cwd != ''"):
                    c = _norm(cwd)
                    if c:
                        cwds.add(c)
            finally:
                con.close()
    except Exception:  # noqa: BLE001
        cwds = set()
    _CWDS_CACHE["at"] = now
    _CWDS_CACHE["cwds"] = cwds
    return cwds


def _under_any(path: str, dirs: set[str]) -> bool:
    p = _norm(path)
    if not p:
        return False
    return any(p == d or p.startswith(d + "/") for d in dirs)


def _is_interpreter(proc: dict) -> bool:
    name = (proc.get("name") or "").lower()
    if name in _INTERP_NAMES:
        return True
    exe = _norm(proc.get("exe"))
    base = exe.rsplit("/", 1)[-1]
    return base in _INTERP_NAMES


def _is_stdin_interpreter(proc: dict) -> bool:
    """解释器没有可重放的脚本参数：`python -`（脚本经 stdin 传入）/ 仅解释器 / 仅 flag。

    实测事故（2026-12-17 wb-18931）：任务用 `python - <<EOF` 跑的内联脚本监听端口，
    被误接管并在判失败后按 argv 重启；`python -` 无 stdin 只能拉起空 REPL，循环报
    WinError 123，单个重启日志涨到 118GB。此类进程不接管、不重启，只读观察。

    可重放的例子（返回 False）：`python serve.py 8879`、`python -m pkg.mod`、
    `python -c CODE`、`node app.js`、`node -e CODE`。
    """
    if not _is_interpreter(proc):
        return False
    argv = [str(a) for a in (proc.get("cmdline") or proc.get("argv") or [])]
    if not argv:
        return False
    args = [a for a in argv[1:] if a != ""]
    if not args:
        return True  # 裸解释器 = REPL
    if any(a == "-" for a in args):
        return True  # stdin 脚本 / REPL
    return all(a.startswith("-") for a in args)  # 只有 flag（如 python -i）


def _is_installed(exe_or_cmd: str) -> bool:
    e = _norm(exe_or_cmd)
    return any(e.startswith(p) for p in _INSTALLED_PREFIXES)


# ---- 无端口长任务（剪辑/转码/批处理脚本） --------------------------------- #
DEFAULT_TASK_MIN_AGE = 20.0
_MEDIA_TOOLS = frozenset({"ffmpeg.exe", "ffmpeg", "handbrakecli.exe", "melt.exe"})
# 平台内置 MCP / 助手的命令行特征（只用于无端口任务判定，不用于端口服务）
_HELPER_TOKENS = frozenset({
    "mcp", "mcp_server", "mcp-server", "mcp_server.py", "mcp-server.mjs",
    "mcp-server.js", "mcp-server.cjs",
})


def _helper_like(proc: dict) -> bool:
    """平台 MCP server / 内置助手（browser-mcp、cua、sheetagent、videocut mcp…）不算业务任务。"""
    cmd = _norm(" ".join(proc.get("cmdline") or proc.get("argv") or []))
    exe = _norm(proc.get("exe"))
    if _is_downloader(proc):
        return True
    if any(m in cmd for m in _SELF_MARKERS):
        return True
    if "/.workbuddy/plugins/" in cmd or "/.workbuddy/plugins/" in exe:
        return True
    if "run-node.cmd" in cmd or "workbuddy-cua" in cmd or "sandbox-cli" in cmd \
            or "editor_sdk" in cmd or "browser-mcp" in cmd:
        return True
    for tok in cmd.split():
        base = tok.rsplit("/", 1)[-1]
        stem = base.rsplit(".", 1)[0] if "." in base else base
        if stem in _HELPER_TOKENS or base in _HELPER_TOKENS \
                or "mcp_server" in stem or "mcp-server" in stem:
            return True
    return False


def _is_task_process(proc: dict) -> bool:
    """可作为无端口长任务观察的进程：可重放 argv 的解释器脚本，或媒体编码器。"""
    if _is_interpreter(proc):
        return not _is_stdin_interpreter(proc)
    name = (proc.get("name") or "").lower()
    return name in _MEDIA_TOOLS


def _is_task_context(proc: dict, procs: dict[int, dict],
                     roots: tuple[str, ...] = discover.DEFAULT_ROOTS,
                     wb_home: str | None = None) -> bool:
    """是否 WorkBuddy 会话派发（会话 cwd / ~/.workbuddy 路径 / 父链到宿主）。"""
    exe = _norm(proc.get("exe"))
    cmd = _norm(" ".join(proc.get("cmdline") or []))
    cwd = _norm(proc.get("cwd"))
    if any(m in cmd for m in _INFRA_MARKERS) or any(m in exe for m in _INFRA_MARKERS):
        return False
    wb_dir = _norm(wb_home or os.path.expanduser("~/.workbuddy"))
    if wb_dir and (wb_dir in cmd or wb_dir in exe or wb_dir in cwd):
        return True
    cwds = _session_cwds()
    if cwds and (_under_any(exe, cwds) or _under_any(cwd, cwds)):
        return True
    roots_l = {r.lower() for r in roots}
    seen: set[int] = set()
    cur = proc.get("ppid")
    depth = 0
    while cur and cur not in seen and depth < 64:
        seen.add(cur)
        p = procs.get(cur)
        if p is None:
            return False
        if (p.get("name") or "").lower() in roots_l:
            return True
        cur = p.get("ppid")
        depth += 1
    return False


def _has_listening_descendant(pid: int, procs: dict[int, dict],
                              listening: dict[int, set[int]]) -> bool:
    """候选进程的子孙里有监听端口的 → 它是端口服务的管家，交给端口看护。"""
    kids: dict[int, list[int]] = {}
    for p in procs.values():
        kids.setdefault(int(p.get("ppid") or 0), []).append(int(p.get("pid") or 0))
    stack = list(kids.get(int(pid), []))
    seen: set[int] = set()
    while stack:
        c = stack.pop()
        if c in seen:
            continue
        seen.add(c)
        if c in listening:
            return True
        stack.extend(kids.get(c, []))
    return False


def discover_portless_tasks(procs: dict | None = None, listening: dict | None = None,
                            roots: tuple[str, ...] = discover.DEFAULT_ROOTS,
                            wb_home: str | None = None,
                            min_age: float = DEFAULT_TASK_MIN_AGE,
                            now: float | None = None) -> list[dict]:
    """当前 WorkBuddy 会话派发、**没有监听端口**的长时任务（pid 观察）。"""
    if procs is None or listening is None:
        procs, listening = snapshot()
    now = time.time() if now is None else now
    cand: dict[int, dict] = {}
    for pid, p in procs.items():
        pid = int(pid)
        if pid in listening:
            continue
        ct = float(p.get("create_time") or 0.0)
        if not ct or now - ct < min_age:
            continue
        if not _is_task_process(p) or _helper_like(p):
            continue
        if not _is_task_context(p, procs, roots=roots, wb_home=wb_home):
            continue
        cand[pid] = p

    out: list[dict] = []
    for pid, p in cand.items():
        # 祖先已是候选 → 子进程是同一任务的内部步骤，不重复看护
        anc = p.get("ppid")
        seen: set[int] = set()
        dropped = False
        while anc and anc not in seen:
            if int(anc) in cand:
                dropped = True
                break
            seen.add(int(anc))
            q = procs.get(int(anc))
            anc = q.get("ppid") if q else None
        if dropped:
            continue
        if _has_listening_descendant(pid, procs, listening):
            continue
        out.append({
            "pid": pid,
            "name": p.get("name") or "",
            "exe": p.get("exe") or "",
            "cmdline": list(p.get("cmdline") or []),
            "cwd": p.get("cwd") or "",
            "create_time": float(p.get("create_time") or 0.0),
        })
    out.sort(key=lambda t: (t["create_time"], t["pid"]))
    return out


def portless_entry_eligible(entry: dict) -> bool:
    """已在管的无端口任务复核：仍是合法任务进程且不是平台助手。"""
    proc = {"name": entry.get("name"), "exe": entry.get("exe"),
            "cmdline": entry.get("argv") or []}
    if _helper_like(proc) or not _is_task_process(proc):
        return False
    return True


def _norm(p: str | None) -> str:
    return (p or "").replace("\\", "/").rstrip("/").lower()


# --------------------------------------------------------------------------- #
# 发现（psutil 优先；缺失时降级 netstat + discover.iter_processes）
# --------------------------------------------------------------------------- #

def _psutil_snapshot():
    import psutil  # 延迟导入：没装 psutil 时走降级分支

    procs: dict[int, dict] = {}
    for p in psutil.process_iter(
            ["pid", "ppid", "name", "exe", "cmdline", "cwd", "create_time"]):
        info = p.info
        try:
            pid = int(info["pid"])
        except (TypeError, ValueError):
            continue
        procs[pid] = {
            "pid": pid,
            "ppid": int(info.get("ppid") or 0),
            "name": info.get("name") or "",
            "exe": info.get("exe") or "",
            "cmdline": list(info.get("cmdline") or []),
            "cwd": info.get("cwd") or "",
            "create_time": float(info.get("create_time") or 0.0),
        }

    listening: dict[int, set[int]] = {}
    for c in psutil.net_connections(kind="tcp"):
        try:
            if c.status != psutil.CONN_LISTEN or not c.pid:
                continue
            port = int(c.laddr.port)
        except (AttributeError, TypeError, ValueError):
            continue
        if 0 < port < 65536:
            listening.setdefault(int(c.pid), set()).add(port)
    return procs, listening


def _fallback_snapshot():
    """无 psutil 时：netstat 拿监听端口，discover 拿进程名/exe（无 cmdline/cwd）。"""
    procs: dict[int, dict] = {}
    for p in discover.iter_processes():
        procs[p["pid"]] = {
            "pid": p["pid"], "ppid": p.get("ppid") or 0,
            "name": p.get("name") or "", "exe": p.get("exe") or "",
            "cmdline": [], "cwd": "", "create_time": 0.0,
        }
    listening: dict[int, set[int]] = {}
    try:
        flags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
        r = subprocess.run(["netstat", "-ano"], capture_output=True, timeout=8,
                           creationflags=flags)
        out = r.stdout.decode("gbk", errors="ignore")
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[0].upper() == "TCP" \
                    and parts[3].upper() == "LISTENING":
                try:
                    port = int(parts[1].rsplit(":", 1)[-1])
                    pid = int(parts[4])
                except (IndexError, ValueError):
                    continue
                if 0 < port < 65536:
                    listening.setdefault(pid, set()).add(port)
    except (OSError, subprocess.SubprocessError):
        pass
    return procs, listening


def snapshot():
    """返回 (procs, listening)。psutil 可用优先，异常则降级。"""
    try:
        return _psutil_snapshot()
    except ImportError:
        return _fallback_snapshot()
    except Exception:  # noqa: BLE001  单次枚举失败不该拖垮看护
        return _fallback_snapshot()


# --------------------------------------------------------------------------- #
# 判定：是不是 WorkBuddy 派发的
# --------------------------------------------------------------------------- #

def is_workbuddy_dispatched(proc: dict, procs: dict[int, dict],
                            roots: tuple[str, ...] = discover.DEFAULT_ROOTS,
                            wb_home: str | None = None) -> bool:
    """proc 是否「WorkBuddy 派发」。纯函数，可注入 procs 做单测。"""
    name = (proc.get("name") or "").lower()
    roots_l = {r.lower() for r in roots}
    excludes = {n.lower() for n in discover.DEFAULT_EXCLUDES}

    if not name or name in roots_l or name in excludes:
        return False
    if _is_downloader(proc):
        return False
    if _is_stdin_interpreter(proc):
        return False

    exe = _norm(proc.get("exe"))
    cmd = _norm(" ".join(proc.get("cmdline") or []))
    cwd = _norm(proc.get("cwd"))

    if _is_installed(exe) or _is_installed(cmd):
        return False
    if any(m in exe or m in cmd for m in _INFRA_MARKERS):
        return False
    if any(m in cmd for m in _SELF_MARKERS):
        return False

    wb_dir = _norm(wb_home or os.path.expanduser("~/.workbuddy"))
    if wb_dir and (wb_dir in cmd or wb_dir in exe or wb_dir in cwd):
        return True

    cwds = _session_cwds()
    if cwds and (_under_any(exe, cwds) or _under_any(cwd, cwds)):
        return True

    # 父链只对「解释器脚本服务」生效：QQLive/aria2c/浏览器这类已安装二进制
    # 即便父链经过 WorkBuddy（或被重启后挂在 autopilot 名下）也不能接管重启。
    if not _is_interpreter(proc):
        return False
    seen: set[int] = set()
    cur = proc.get("ppid")
    depth = 0
    while cur and cur not in seen and depth < 64:
        seen.add(cur)
        p = procs.get(cur)
        if p is None:
            return False
        if (p.get("name") or "").lower() in roots_l:
            return True
        cur = p.get("ppid")
        depth += 1
    return False


def entry_still_eligible(entry: dict, wb_home: str | None = None) -> bool:
    """对已在管条目做复核（不依赖父链，因重启后的子进程挂在 autopilot 名下）。

    只有「第三方的、非 .workbuddy 的、非解释器的」进程才判 False ——
    这类条目一旦被历史误抓，必须主动剔除，避免继续被看护/被重启。
    """
    if entry.get("portless"):
        return portless_entry_eligible(entry)
    name = (entry.get("name") or "").lower()
    if name in {n.lower() for n in discover.DEFAULT_EXCLUDES}:
        return False
    if _is_downloader(entry):
        return False
    if _is_stdin_interpreter(entry):
        return False
    exe = _norm(entry.get("exe"))
    cmd = _norm(" ".join(entry.get("argv") or []))
    cwd = _norm(entry.get("cwd"))
    if _is_installed(exe) or _is_installed(cmd):
        return False
    wb_dir = _norm(wb_home or os.path.expanduser("~/.workbuddy"))
    if wb_dir and (wb_dir in cmd or wb_dir in exe or wb_dir in cwd):
        return True
    cwds = _session_cwds()
    if cwds and (_under_any(exe, cwds) or _under_any(cwd, cwds)):
        return True
    return _is_interpreter(entry)


def discover_listening(procs: dict | None = None,
                       listening: dict | None = None,
                       roots: tuple[str, ...] = discover.DEFAULT_ROOTS,
                       wb_home: str | None = None) -> list[dict]:
    """当前「WorkBuddy 派发且在监听 TCP 端口」的服务列表。

    返回 [{"pid","name","exe","cmdline","cwd","ports","create_time"}]，
    按 create_time 升序（同一端口被多个实例监听时取最早那个）。
    """
    if procs is None or listening is None:
        procs, listening = snapshot()
    out: list[dict] = []
    for pid, ports in listening.items():
        p = procs.get(pid)
        if not p or not ports:
            continue
        if not is_workbuddy_dispatched(p, procs, roots=roots, wb_home=wb_home):
            continue
        out.append({
            "pid": int(pid),
            "name": p.get("name") or "",
            "exe": p.get("exe") or "",
            "cmdline": list(p.get("cmdline") or []),
            "cwd": p.get("cwd") or "",
            "ports": sorted(int(x) for x in ports),
            "create_time": float(p.get("create_time") or 0.0),
        })
    out.sort(key=lambda s: (s["create_time"], s["pid"]))
    return out


# --------------------------------------------------------------------------- #
# 已被别的机制看护的端口（避免双看护）
# --------------------------------------------------------------------------- #

def ports_managed_elsewhere(home: str = HOME) -> set[int]:
    """guard.json 里的固定端口 + 有存活看护器的非 wb-* job 端口。"""
    home = os.path.expanduser(home)
    ports: set[int] = set()

    try:
        from . import keepalive
        for e in keepalive.load_guard(home):
            try:
                if e.get("port") is not None:
                    ports.add(int(e["port"]))
            except (TypeError, ValueError):
                continue
    except Exception:  # noqa: BLE001
        pass

    jobs_dir = os.path.join(home, "jobs")
    try:
        names = os.listdir(jobs_dir)
    except OSError:
        names = []
    for name in names:
        if name.startswith(JOB_PREFIX):
            continue
        d = os.path.join(jobs_dir, name)
        # 只有看护器还活着的 job 才算「别处已看护」；遗留死 job 不阻塞接管
        try:
            with open(os.path.join(d, "watchdog.pid"), encoding="utf-8") as f:
                wpid = int(f.read().strip())
        except (OSError, ValueError):
            continue
        if not vitals.pid_alive(wpid):
            continue
        try:
            with open(os.path.join(d, "spec.json"), encoding="utf-8") as f:
                spec = json.load(f)
            p = (spec.get("probes") or {}).get("port")
            if p is not None:
                ports.add(int(p))
        except (OSError, ValueError, TypeError):
            continue
    return ports


# --------------------------------------------------------------------------- #
# spec / 重启
# --------------------------------------------------------------------------- #

def make_spec(entry: dict) -> dict:
    """由 tracked entry 生成 longwatch job spec（结构与 cli._spec_from_args 对齐）。"""
    argv = list(entry.get("argv") or [])
    portless = bool(entry.get("portless"))
    if portless:
        probes = {"pid": int(entry["pid"])}
    else:
        probes = {"pid": int(entry["pid"]), "port": int(entry["port"])}
    return {
        "job_id": entry["job_id"],
        "kind": "service",
        "argv": argv,
        "cwd": entry.get("cwd") or "",
        "started_at": entry.get("adopted_at") or time.time(),
        "probes": probes,
        "thresholds": {"stall_sec": 900, "startup_grace_sec": 0},
        "auto_discovered": True,
        "source": "autopilot-portless" if portless else "autopilot",
        "portless": portless,
        # 无端口任务只读观察，不自动重启（重跑剪辑/转码可能重复产出）
        "restartable": (not portless) and bool(argv) and not _is_stdin_interpreter(
            {"name": entry.get("name"), "exe": entry.get("exe"), "argv": argv}),
        "discovered_name": entry.get("name", ""),
        "discovered_exe": entry.get("exe", ""),
    }


def _default_restart(entry: dict, home: str) -> int | None:
    """kill 旧 pid（若有）→ 等端口释放 → 按 argv spawn → 返回新 pid。"""
    ctx = {
        "pid": entry.get("pid"),
        "argv": list(entry.get("argv") or []),
        "cwd": entry.get("cwd") or None,
        "port": entry.get("port"),
        "log_dir": os.path.join(os.path.expanduser(home), "logs"),
    }
    result = act._t1_restart(ctx)
    pid = result.get("pid") if isinstance(result, dict) else None
    return int(pid) if pid else None


# --------------------------------------------------------------------------- #
# 主循环
# --------------------------------------------------------------------------- #

class AutoPilot:
    """发现 → 接管 → 巡检 → 重启/退场 的常驻循环（可注入依赖做单测）。"""

    def __init__(self, home: str = HOME, interval: float = DEFAULT_INTERVAL,
                 max_restarts: int = DEFAULT_MAX_RESTARTS,
                 verify_timeout: float = DEFAULT_VERIFY_TIMEOUT,
                 backoff: float = DEFAULT_BACKOFF,
                 log_cb=None, discover_fn=None, restart_fn=None,
                 ports_managed_fn=None, sleep_fn=time.sleep,
                 manage_report: bool = False,
                 adopt_tasks: bool = True,
                 task_min_age: float = DEFAULT_TASK_MIN_AGE,
                 task_discover_fn=None):
        self.home = os.path.expanduser(home)
        self.interval = float(interval)
        self.max_restarts = int(max_restarts)
        self.verify_timeout = float(verify_timeout)
        self.backoff = float(backoff)
        self.log_cb = log_cb
        self._discover = discover_fn or discover_listening
        # 测试注入 discover_fn 时默认不扫真实机器上的无端口任务（保持用例可重放）；
        # 生产路径（discover_fn=None）才启用真实任务发现。
        if task_discover_fn is not None:
            self._discover_tasks = task_discover_fn
        elif discover_fn is None and adopt_tasks:
            self._discover_tasks = lambda: discover_portless_tasks(min_age=self.task_min_age)
        else:
            self._discover_tasks = lambda: []
        self.task_min_age = float(task_min_age)
        self.adopt_tasks = bool(adopt_tasks)
        self._restart_proc = restart_fn or (lambda e: _default_restart(e, self.home))
        self._ports_managed = ports_managed_fn or ports_managed_elsewhere
        self._sleep = sleep_fn
        # 报告服务托管在这里（而不是只在 MCP 里）：MCP 随会话重启/退出时会带走
        # 自己的子进程，报告若挂在 MCP 树下就会出现「刚开面板打不开」的窗口期。
        # autopilot 属于计划任务树、跨 MCP 重启常驻，每轮顺带确保报告端口在听。
        self.manage_report = bool(manage_report)
        self.state_path = os.path.join(self.home, "auto", "state.json")
        self.entries: dict[str, dict] = {}
        self.jobs: dict[str, rounds.Job] = {}
        self._load_state()

    # ---- 日志 / 状态持久化 ----
    def _log(self, msg: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        if self.log_cb:
            self.log_cb(line)
        else:
            print(line, flush=True)

    def _load_state(self) -> None:
        try:
            with open(self.state_path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return
        tracked = data.get("tracked") if isinstance(data, dict) else None
        if isinstance(tracked, dict):
            for job_id, e in tracked.items():
                if isinstance(e, dict) and e.get("pid") \
                        and (e.get("port") or e.get("portless")):
                    e.setdefault("job_id", job_id)
                    self.entries[job_id] = e

    def _save_state(self) -> None:
        os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
        rounds._atomic_write(self.state_path, json.dumps(
            {"tracked": self.entries}, ensure_ascii=False, indent=2))

    # ---- job 对象 ----
    def _ensure_job(self, entry: dict) -> rounds.Job:
        job_id = entry["job_id"]
        job = self.jobs.get(job_id)
        if job is None:
            job = rounds.Job(make_spec(entry), self.home)
            self.jobs[job_id] = job
        return job

    def _apply_pid(self, entry: dict, pid: int,
                   argv: list | None = None, cwd: str | None = None) -> None:
        """更新跟踪中的 pid（重启后 / 外部换实例），并同步 spec 落盘。"""
        entry["pid"] = int(pid)
        if argv:
            entry["argv"] = list(argv)
        if cwd:
            entry["cwd"] = cwd
        job = self.jobs.get(entry["job_id"])
        if job is None:
            self._ensure_job(entry)
            return
        job.spec.setdefault("probes", {})["pid"] = int(pid)
        if argv:
            job.spec["argv"] = list(argv)
            job.spec["restartable"] = True
        if cwd:
            job.spec["cwd"] = cwd
        job.exit_code = None
        rounds._atomic_write(job.spec_path, json.dumps(
            job.spec, ensure_ascii=False, indent=2))

    def _verify(self, entry: dict) -> bool:
        """重启后验证：新 pid 存活 + 端口可连且属于新 pid。"""
        pid = int(entry["pid"])
        port = int(entry["port"])
        deadline = time.time() + self.verify_timeout
        while time.time() < deadline:
            if vitals.pid_alive(pid) and vitals.port_listening(port):
                owner = vitals.port_owner_pid(port)
                if owner is None or owner == pid:
                    return True
            self._sleep(0.5)
        return False

    def _retire(self, job_id: str, reason: str, report: dict | None = None) -> None:
        """退场：移出跟踪 + 归档 job 目录（保留现场，不进入 jobs/ 污染 MCP 列表）。"""
        self.entries.pop(job_id, None)
        self.jobs.pop(job_id, None)
        self._save_state()
        src = os.path.join(self.home, "jobs", job_id)
        if os.path.isdir(src):
            try:
                dst_root = os.path.join(self.home, "retired_jobs")
                os.makedirs(dst_root, exist_ok=True)
                dst = os.path.join(
                    dst_root, f"{job_id}-{time.strftime('%Y%m%d-%H%M%S')}")
                shutil.move(src, dst)
            except OSError:
                pass
        self._log(f"[autopilot] 退场 {job_id}：{reason}")
        if report is not None:
            report["retired"].append({"job_id": job_id, "reason": reason})

    # ---- 一轮 ----
    def step(self, services: list[dict] | None = None, now: float | None = None,
             tasks: list[dict] | None = None) -> dict:
        now = time.time() if now is None else now
        if services is None:
            try:
                services = self._discover()
            except Exception as e:  # noqa: BLE001
                services = []
                self._log(f"[autopilot] 发现失败（不影响在管条目）：{e}")
            if tasks is None:
                if self.adopt_tasks:
                    try:
                        tasks = self._discover_tasks()
                    except Exception as e:  # noqa: BLE001
                        tasks = []
                        self._log(f"[autopilot] 无端口任务发现失败（不影响在管条目）：{e}")
                else:
                    tasks = []
        elif tasks is None:
            tasks = []
        try:
            managed = set(self._ports_managed(self.home))
        except Exception:  # noqa: BLE001
            managed = set()

        report: dict = {"adopted": [], "restarted": [], "retired": [],
                        "failed": [], "states": {}}

        # 0) 复核已在管条目：剔除历史误抓的第三方进程（只放弃看护，不杀进程）
        for job_id, e in list(self.entries.items()):
            try:
                ok = entry_still_eligible(e)
            except Exception:  # noqa: BLE001
                ok = True
            if not ok:
                self._retire(
                    job_id, "复核不合格（第三方/非任务进程），仅放弃看护不杀进程", report)

        # 1) 发现：新端口接管 / 已在管但 pid 变了就跟随
        first_by_port: dict[int, dict] = {}
        seen_pids: set[int] = {int(e.get("pid") or 0) for e in self.entries.values()}
        seen_pids.discard(0)
        for svc in services:
            svc_pid = int(svc.get("pid") or 0)
            for port in sorted(svc.get("ports", [])):
                try:
                    port = int(port)
                except (TypeError, ValueError):
                    continue
                if port in managed:
                    continue
                if svc_pid and svc_pid in seen_pids and f"{JOB_PREFIX}{port}" not in self.entries:
                    continue  # 同一进程多端口只接管最小那个，避免多 job 共享 pid
                first_by_port.setdefault(port, svc)  # services 已按 create_time 升序
                if svc_pid:
                    seen_pids.add(svc_pid)

        for port, svc in first_by_port.items():
            job_id = f"{JOB_PREFIX}{port}"
            e = self.entries.get(job_id)
            if e is not None:
                if int(e.get("pid") or 0) != int(svc["pid"]):
                    self._log(f"[autopilot] {job_id} pid 变更 {e.get('pid')} -> "
                              f"{svc['pid']}，跟随新实例")
                    self._apply_pid(e, svc["pid"], argv=svc.get("cmdline"),
                                    cwd=svc.get("cwd"))
                e["last_seen"] = now
                continue
            e = {
                "job_id": job_id,
                "port": port,
                "pid": int(svc["pid"]),
                "name": svc.get("name", ""),
                "exe": svc.get("exe", ""),
                "argv": list(svc.get("cmdline") or []),
                "cwd": svc.get("cwd") or "",
                "adopted_at": now,
                "last_seen": now,
                "restarts": 0,
                "last_restart_at": 0.0,
            }
            self.entries[job_id] = e
            self._ensure_job(e)
            self._save_state()
            self._log(f"[autopilot] 接管 {job_id} pid={e['pid']} "
                      f"argv={' '.join(e['argv'])[:120]}")
            report["adopted"].append({"job_id": job_id, "pid": e["pid"], "port": port})

        # 1b) 无端口长任务接管（wb-np-<pid>）：只做 pid 存活观察
        if tasks:
            tracked_pids = {int(e.get("pid") or 0) for e in self.entries.values()}
            svc_pids = {int(s.get("pid") or 0) for s in services}
            for t in tasks:
                tpid = int(t.get("pid") or 0)
                if not tpid or tpid in svc_pids or tpid in tracked_pids:
                    continue
                job_id = f"{JOB_PREFIX}np-{tpid}"
                if job_id in self.entries:
                    continue
                e = {
                    "job_id": job_id,
                    "port": None,
                    "portless": True,
                    "pid": tpid,
                    "name": t.get("name", ""),
                    "exe": t.get("exe", ""),
                    "argv": list(t.get("cmdline") or []),
                    "cwd": t.get("cwd") or "",
                    "adopted_at": now,
                    "last_seen": now,
                    "restarts": 0,
                    "last_restart_at": 0.0,
                }
                self.entries[job_id] = e
                tracked_pids.add(tpid)
                self._ensure_job(e)
                self._save_state()
                self._log(f"[autopilot] 接管无端口任务 {job_id} pid={tpid} "
                          f"argv={' '.join(e['argv'])[:120]}")
                report["adopted"].append({"job_id": job_id, "pid": tpid, "port": None,
                                          "portless": True})

        # 2) 巡检 + 动作
        for job_id, e in list(self.entries.items()):
            job = self._ensure_job(e)
            status = job.tick()
            st = status["state"]
            report["states"][job_id] = st

            if not status.get("needs_attention"):
                if e.get("restarts") and st == "healthy":
                    self._log(f"[autopilot] {job_id} 恢复 healthy（累计重启 {e['restarts']} 次）")
                    e["restarts"] = 0
                    self._save_state()
                continue

            code = status.get("exit_code")
            if e.get("portless"):
                # 无端口任务只读观察：进程结束（无论退出码）即退场，不自动重启
                if code == 0:
                    why = "退出码 0（正常结束）"
                elif code is not None:
                    why = f"退出码 {code}"
                else:
                    why = "进程已退出"
                self._retire(job_id, f"无端口任务{why}，只观察不自动重启", report)
                continue
            if code == 0:
                self._retire(job_id, "退出码 0（正常结束），退场不复活", report)
                continue
            if not e.get("argv"):
                self._retire(job_id, "拿不到重启命令（argv 为空），退场只观察", report)
                continue
            if _is_stdin_interpreter(e):
                self._retire(job_id, "重启命令来自 stdin（如 python -），无法重放，退场只观察",
                             report)
                continue
            if int(e.get("restarts") or 0) >= self.max_restarts:
                self._retire(job_id, f"重启已达上限 {self.max_restarts} 次仍失败，退场", report)
                continue
            if now - float(e.get("last_restart_at") or 0) < self.backoff:
                continue  # 退避窗口内，等下一轮

            n = int(e.get("restarts") or 0) + 1
            e["restarts"] = n
            e["last_restart_at"] = now
            self._save_state()
            rule = (status.get("verdict") or {}).get("rule", "")
            self._log(f"[autopilot] {job_id} 异常（state={st}, rule={rule}）→ 第 {n} 次重启")
            try:
                new_pid = self._restart_proc(e)
            except Exception as ex:  # noqa: BLE001
                new_pid = None
                self._log(f"[autopilot] {job_id} 重启异常：{type(ex).__name__}: {ex}")
            if not new_pid:
                self._log(f"[autopilot] {job_id} 重启未能拿到新 pid")
                report["failed"].append({"job_id": job_id, "reason": "restart spawn failed"})
                continue
            self._apply_pid(e, new_pid)
            if self._verify(e):
                self._log(f"[autopilot] {job_id} 已重启 pid={new_pid}，验证通过")
                report["restarted"].append({"job_id": job_id, "pid": new_pid,
                                            "restarts": n})
            else:
                self._log(f"[autopilot] {job_id} 已重启 pid={new_pid}，验证超时未通过")
                report["failed"].append({"job_id": job_id, "reason": "verify timeout",
                                         "pid": new_pid})

        self._save_state()
        return report

    def run(self, max_rounds: int | None = None) -> None:
        done = 0
        while True:
            try:
                self.step()
            except Exception as e:  # noqa: BLE001
                self._log(f"[autopilot] step error: {type(e).__name__}: {e}")
            if self.manage_report:
                self.ensure_report()
            done += 1
            if max_rounds is not None and done >= max_rounds:
                break
            self._sleep(self.interval)

    def ensure_report(self) -> dict:
        """确保实时报告服务在跑（端口已开则零开销返回）。失败只记日志不抛出。"""
        try:
            from . import report as _report
        except Exception as e:  # noqa: BLE001
            self._log(f"[autopilot] report 模块不可用: {e}")
            return {"running": False, "error": str(e)}
        try:
            was_open = _report._port_open(_report.default_port(), timeout=0.2)
            info = _report.ensure_report_server(self.home)
            if not was_open and info.get("spawned"):
                self._log(f"[autopilot] 拉起实时报告 pid={info.get('pid')} {info.get('url')}")
            return info
        except Exception as e:  # noqa: BLE001
            self._log(f"[autopilot] 报告保活失败: {type(e).__name__}: {e}")
            return {"running": False, "error": str(e)}


# --------------------------------------------------------------------------- #
# 守护进程入口
# --------------------------------------------------------------------------- #

def _read_pid(path: str) -> int | None:
    try:
        with open(path, encoding="utf-8") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def _write_pid(path: str) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except OSError:
        pass


def _remove_pid(path: str) -> None:
    try:
        if _read_pid(path) == os.getpid():
            os.remove(path)
    except OSError:
        pass


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="longwatch.autopilot",
        description="动态发现 WorkBuddy 派发的监听端口并看护（不写死端口）")
    p.add_argument("--home", default=None, help="longwatch home（默认 ~/.longwatch）")
    p.add_argument("--interval", type=float, default=DEFAULT_INTERVAL,
                   help="巡检间隔秒（默认 5）")
    p.add_argument("--max-restarts", type=int, default=DEFAULT_MAX_RESTARTS,
                   help="连续重启上限（默认 3）")
    p.add_argument("--verify-timeout", type=float, default=DEFAULT_VERIFY_TIMEOUT,
                   help="重启后验证超时秒（默认 25）")
    p.add_argument("--backoff", type=float, default=DEFAULT_BACKOFF,
                   help="重启退避秒（默认 10）")
    p.add_argument("--once", action="store_true", help="只跑一轮（不常驻、不写 pid）")
    p.add_argument("--json", action="store_true", help="配合 --once：输出 JSON 报告")
    p.add_argument("--no-report", action="store_true",
                   help="不托管实时报告服务（默认会每轮确保 18987 在听）")
    p.add_argument("--no-tasks", action="store_true",
                   help="不接管无端口长任务（默认接管：会话内的脚本/剪辑进程）")
    p.add_argument("--task-min-age", type=float, default=DEFAULT_TASK_MIN_AGE,
                   help="无端口任务存活多久后才接管（秒，默认 20）")
    args = p.parse_args(argv)

    home = os.path.expanduser(args.home or HOME)
    pid_path = os.path.join(home, "autopilot.pid")

    if not args.once:
        existing = _read_pid(pid_path)
        if existing and existing != os.getpid() and vitals.pid_alive(existing):
            print(f"[autopilot] 已在运行 pid={existing}，退出", flush=True)
            return 0

    def log(msg: str) -> None:
        print(msg, flush=True)

    ap = AutoPilot(home=home, interval=args.interval,
                   max_restarts=args.max_restarts,
                   verify_timeout=args.verify_timeout,
                   backoff=args.backoff, log_cb=log,
                   manage_report=not args.no_report,
                   adopt_tasks=not args.no_tasks,
                   task_min_age=args.task_min_age)

    if args.once:
        report = ap.step()
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(f"[autopilot] 一轮：接管 {len(report['adopted'])}、"
                  f"重启 {len(report['restarted'])}、退场 {len(report['retired'])}、"
                  f"失败 {len(report['failed'])}；在管 {len(ap.entries)}")
        return 0

    _write_pid(pid_path)
    log(f"[autopilot] start pid={os.getpid()} interval={args.interval}s "
        f"max_restarts={args.max_restarts} home={home}")
    try:
        ap.run()
    except KeyboardInterrupt:
        log("[autopilot] stop (KeyboardInterrupt)")
    finally:
        _remove_pid(pid_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
