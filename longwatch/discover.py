# -*- coding: utf-8 -*-
"""longwatch.discover —— 进程树发现器：把 WorkBuddy 直系子进程自动纳入看护。

原理（三层判定）：
  1. 枚举全系统进程 (pid, ppid, exe 名, exe 全路径)
  2. 找「根」= WorkBuddy-app.exe（Electron 主进程，含 renderer/gpu 等同名子进程）
  3. 对每个进程做父链回溯，能到某个根的即为「直系」，纳入候选

为什么排除 WorkBuddy-app.exe 自身：Electron 的 renderer / gpu-process /
utility / crashpad 子进程 exe 名同样是 WorkBuddy-app.exe，把它们当"业务任务"
没有意义。只留 exe 名不同的直系子进程（python.exe / node.exe / 自定义 exe）。

诚实边界（重要）：
  - 只能发现「此刻还活着」的直系进程。跑完退出的任务、非 WorkBuddy 起的进程
    （如 Windows 任务计划程序拉起的常驻服务，父链落在 svchost -s Schedule）看不见。
  - Windows 上拿不到原始命令行（vitals 明确降级为空），因此**无法构造重启命令**：
    自动挂接的 job 一律标记 restartable=False，只做只读观察，不自动复活。
    要复活必须人工用 `longwatch watch --pid=N -- CMD...` 补全命令。
"""

from __future__ import annotations

import ctypes
import os
import sys
import time

DEFAULT_ROOTS = ("WorkBuddy-app.exe",)

# 换 agent 平台时把根进程名换成对应宿主的（逗号分隔可多个）：
#   WorkBuddy   WorkBuddy-app.exe（默认）
#   Cursor      Cursor.exe
#   VS Code     Code.exe（Cline/Roo 等扩展的宿主）
#   Zed         zed.exe
#   Claude Code / Codex 等 CLI 型：根就是用户 shell，本模型不成立，用显式登记
PLATFORM_ROOTS = {
    "workbuddy": "WorkBuddy-app.exe",
    "cursor": "Cursor.exe",
    "vscode": "Code.exe",
    "zed": "zed.exe",
    "windsurf": "Windsurf.exe",
}
DEFAULT_EXCLUDES = (
    # WorkBuddy 执行基础设施（不是用户任务，看护它们无意义）
    "workbuddy-cu.exe", "workbuddy-cua.exe",
    "WorkBuddyUpdateService.exe", "crashpad_handler.exe",
    "sandbox-cli.exe", "sandbox-center.exe",
    "editor_sdk.exe", "betterleaks.exe",
    "conhost.exe",                # 控制台宿主，纯噪音
)

# shell 名单：父链里出现这些，说明是「agent 跑一条命令」的一次性进程链，
# 不是常驻任务。真正值得看护的常驻服务（MCP server / serve_*.py）父链不会经过 shell。
SHELL_NAMES = (
    "bash", "bash.exe", "sh", "sh.exe", "dash", "zsh", "fish",
    "cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe",
)


# --------------------------------------------------------------------------- #
# 进程枚举（跨平台，零第三方依赖）
# --------------------------------------------------------------------------- #

def _iter_processes_win() -> list[dict]:
    """Windows：ctypes Toolhelp32 快照（毫秒级、不起子进程）。"""
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    TH32CS_SNAPPROCESS = 0x00000002
    MAX_PATH = 260
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * MAX_PATH),
        ]

    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == INVALID_HANDLE_VALUE:
        return []

    procs: list[dict] = []
    entry = PROCESSENTRY32W()
    entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
    try:
        ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            procs.append({
                "pid": int(entry.th32ProcessID),
                "ppid": int(entry.th32ParentProcessID),
                "name": entry.szExeFile or "",
                "exe": "",
            })
            ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snap)

    for p in procs:
        p["exe"] = _win_exe_path(p["pid"])
    return procs


def _win_exe_path(pid: int) -> str:
    """尽力取进程映像全路径（OpenProcess + QueryFullProcessImageNameW）。"""
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD,
        wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    ]
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(32768)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    except OSError:
        return ""
    finally:
        kernel32.CloseHandle(h)


def _iter_processes_posix() -> list[dict]:
    """POSIX：扫 /proc/<pid>/{stat,exe}。"""
    procs: list[dict] = []
    try:
        names = os.listdir("/proc")
    except OSError:
        return procs
    for name in names:
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            with open(f"/proc/{pid}/stat", "rb") as f:
                data = f.read().decode("utf-8", "ignore")
        except OSError:
            continue
        rp = data.rfind(")")
        if rp < 0:
            continue
        comm = data[data.find("(") + 1:rp]
        rest = data[rp + 2:].split()  # state ppid ...
        try:
            ppid = int(rest[1])
        except (IndexError, ValueError):
            continue
        exe = ""
        try:
            exe = os.readlink(f"/proc/{pid}/exe")
        except OSError:
            pass
        procs.append({"pid": pid, "ppid": ppid, "name": comm, "exe": exe})
    return procs


def iter_processes() -> list[dict]:
    """跨平台枚举进程，返回 [{"pid","ppid","name","exe"}]。"""
    if sys.platform == "win32":
        return _iter_processes_win()
    return _iter_processes_posix()


# --------------------------------------------------------------------------- #
# 父链回溯 + 发现
# --------------------------------------------------------------------------- #

def resolve_roots(spec: str | None) -> tuple[str, ...]:
    """把壳层传来的 `--root` 取值解析成根进程名元组。

    支持（可逗号混写）：
      - 平台别名：workbuddy / cursor / vscode / zed / windsurf
      - 可执行名：Cursor.exe、Code.exe
      - 省略（None/空）：回落到 DEFAULT_ROOTS
    """
    if not spec:
        return DEFAULT_ROOTS
    out: list[str] = []
    for raw in spec.split(","):
        tok = raw.strip()
        if not tok:
            continue
        out.append(PLATFORM_ROOTS.get(tok.lower(), tok))
    return tuple(out) or DEFAULT_ROOTS


def scan(procs: list[dict] | None = None,
         root_names: tuple[str, ...] = DEFAULT_ROOTS,
         exclude_names: tuple[str, ...] = DEFAULT_EXCLUDES,
         match: str | None = None) -> dict:
    """扫描进程树，返回 WorkBuddy 直系、可纳入看护的进程。

    参数 procs 可注入（测试用）；默认现场枚举。
    返回 {"roots": [...], "candidates": [...], "scanned": N}。
    """
    procs = list(procs) if procs is not None else iter_processes()
    index = {p["pid"]: p for p in procs}
    roots_l = {n.lower() for n in root_names}
    excl_l = {n.lower() for n in exclude_names}
    shell_l = {n.lower() for n in SHELL_NAMES}

    def is_root(p: dict) -> bool:
        return (p.get("name") or "").lower() in roots_l

    root_pids = {p["pid"] for p in procs if is_root(p)}

    def trace_root(pid: int | None) -> int | None:
        """从 pid 向上回溯，返回命中的根 pid；带环保护与深度上限。"""
        seen: set[int] = set()
        cur = pid
        depth = 0
        while cur and depth < 64 and cur not in seen:
            seen.add(cur)
            if cur in root_pids:
                return cur
            p = index.get(cur)
            if p is None:
                return None
            cur = p.get("ppid")
            depth += 1
        return None

    def has_shell_ancestor(pid: int | None) -> bool:
        """父链里是否出现过 shell —— 是则说明这是一次性命令链，排除。"""
        seen: set[int] = set()
        cur = pid
        depth = 0
        while cur and depth < 64 and cur not in seen:
            seen.add(cur)
            if cur in root_pids:
                return False
            p = index.get(cur)
            if p is None:
                return False
            if (p.get("name") or "").lower() in shell_l:
                return True
            cur = p.get("ppid")
            depth += 1
        return False

    candidates: list[dict] = []
    for p in procs:
        if is_root(p):
            continue
        name_l = (p.get("name") or "").lower()
        if name_l in excl_l or name_l in shell_l:
            continue
        if has_shell_ancestor(p.get("ppid")):
            continue
        hit = trace_root(p.get("ppid"))
        if hit is None:
            continue
        item = dict(p)
        item["root_pid"] = hit
        item["root_name"] = index[hit].get("name", "")
        candidates.append(item)

    if match:
        m = match.lower()
        candidates = [
            c for c in candidates
            if m in ((c.get("name") or "") + " " + (c.get("exe") or "")).lower()
        ]

    roots = [
        {"pid": r["pid"], "name": r.get("name", ""), "exe": r.get("exe", "")}
        for r in procs if is_root(r)
    ]
    return {"roots": roots, "candidates": candidates, "scanned": len(procs)}


def _slug(text: str, max_len: int = 20) -> str:
    out = "".join(ch if ch.isalnum() else "_" for ch in (text or "proc"))
    return out.strip("_")[:max_len] or "proc"


def make_job_spec(cand: dict, kind: str = "service",
                  extra_probes: dict | None = None) -> dict:
    """把发现到的进程转成 longwatch job spec（只读观察，不可复活）。"""
    pid = cand["pid"]
    probes = {"pid": pid}
    if extra_probes:
        probes.update(extra_probes)
    return {
        "job_id": f"auto-{pid}-{_slug(cand.get('name', ''))}",
        "kind": kind,
        "argv": [],                 # 拿不到原始命令行
        "cwd": "",
        "started_at": time.time(),
        "probes": probes,
        "thresholds": {"stall_sec": 900, "startup_grace_sec": 0},
        "auto_discovered": True,
        "restartable": False,       # 无 argv，watchdog 不可自动复活
        "root_pid": cand.get("root_pid"),
        "discovered_name": cand.get("name", ""),
        "discovered_exe": cand.get("exe", ""),
    }


def attach_snapshot(home: str, kind: str = "service", match: str | None = None,
                    procs: list[dict] | None = None,
                    extra_probes: dict | None = None,
                    root_names: tuple[str, ...] = DEFAULT_ROOTS) -> list[dict]:
    """一次性登记：把当前发现到的直系进程各建一个 job 并做一次 tick。

    root_names 决定「谁的直系」：默认 WorkBuddy-app.exe，换 agent 平台时由
    调用方指定（Electron 型给 app 可执行名，扩展型给宿主进程名）。
    """
    from . import rounds

    home = os.path.expanduser(home)
    result = scan(procs=procs, root_names=root_names, match=match)
    attached: list[dict] = []
    for c in result["candidates"]:
        spec = make_job_spec(c, kind=kind, extra_probes=extra_probes)
        job = rounds.Job(spec, home)
        st = job.tick()
        attached.append({
            "pid": c["pid"], "name": c.get("name", ""),
            "job_id": job.job_id, "state": st["state"],
            "root_pid": c.get("root_pid"),
        })
    return attached


def _log(log_cb, msg: str) -> None:
    if log_cb:
        log_cb(msg)
    else:
        print(msg, flush=True)


def run_discovery_loop(home: str, interval: float = 15.0, kind: str = "service",
                       match: str | None = None, max_rounds: int | None = None,
                       procs: list[dict] | None = None,
                       log_cb=None,
                       extra_probes: dict | None = None,
                       root_names: tuple[str, ...] = DEFAULT_ROOTS) -> dict:
    """常驻发现 + 看护：每轮重新扫描，新发现的进程建 job，消失的停止跟踪。

    procs 可注入（测试用固定进程树）；生产环境传 None 现场枚举。
    """
    from . import rounds

    home = os.path.expanduser(home)
    tracked: dict[int, "rounds.Job"] = {}
    rounds_done = 0
    while True:
        result = scan(procs=procs, root_names=root_names, match=match)
        cand_pids = {c["pid"] for c in result["candidates"]}

        for c in result["candidates"]:
            if c["pid"] in tracked:
                continue
            spec = make_job_spec(c, kind=kind, extra_probes=extra_probes)
            tracked[c["pid"]] = rounds.Job(spec, home)
            _log(log_cb, f"[discover] 新发现 {c.get('name')} pid={c['pid']} "
                         f"(root={c.get('root_pid')})")

        for pid, job in list(tracked.items()):
            job.tick()
            if pid not in cand_pids:
                _log(log_cb, f"[discover] {job.job_id} 已消失，停止跟踪")
                tracked.pop(pid, None)

        rounds_done += 1
        if max_rounds is not None and rounds_done >= max_rounds:
            break
        time.sleep(interval)

    return {"tracked": len(tracked), "rounds": rounds_done}
