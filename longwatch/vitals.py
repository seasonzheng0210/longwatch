# -*- coding: utf-8 -*-
"""longwatch.vitals —— 三维生命体征探针（存活 / 活性 / 业务 / 产物）。

全部为零依赖的确定性探测，禁止在探针层引入任何 LLM / 第三方库。
"""

from __future__ import annotations

import ctypes
import glob
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request


# --------------------------------------------------------------------------- #
# 存活
# --------------------------------------------------------------------------- #

def pid_alive(pid: int) -> bool:
    """跨平台判断进程是否存活。

    Windows 上 os.kill(pid, 0) 语义不可靠（可能抛 PermissionError 或误判），
    用 OpenProcess + GetExitCodeProcess。POSIX 用 os.kill(pid, 0)。
    """
    if pid <= 0:
        return False
    if sys.platform == "win32":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        # 存在但无权限访问 → 视为存活
        return True


def pid_exit_code(pid: int) -> int | None:
    """进程退出码；进程仍在运行返回 None，拿不到也返回 None。

    Windows 用 GetExitCodeProcess（可对任意有权限的 pid 取码，含非子进程）；
    POSIX 下只有子进程能 waitpid，非子进程已退出时无法取精确码，统一返回 None
    （由上层回落为 stall/存活判定，避免误报退出码）。
    """
    if pid <= 0:
        return None
    if sys.platform == "win32":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            if not ok or code.value == STILL_ACTIVE:
                return None
            return int(code.value)
        finally:
            kernel32.CloseHandle(handle)
    # POSIX：只有子进程能 waitpid，而 vitals 层不保存 Popen 句柄，拿不到退出码。
    # 自托管进程的退出码由 daemon.child_exit_code()（Popen.poll）在上层优先提供。
    return None


# --------------------------------------------------------------------------- #
# 业务
# --------------------------------------------------------------------------- #

def port_listening(port: int, host: str = "127.0.0.1", timeout: float = 1.0) -> bool:
    """裸 socket 探测端口是否可连接。

    必须绕开沙箱注入的 HTTP_PROXY：直连 127.0.0.1 若走代理会被劫持，
    所以用裸 socket 而非 requests。
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            return s.connect_ex((host, port)) == 0
    except OSError:
        return False


def port_owner_pid(port: int) -> int | None:
    """查出当前监听指定端口的进程 PID；查不到返回 None。

    用 netstat 而非 psutil（保持零依赖）。跨平台：
        Windows  netstat -ano  -> 每行末列是 PID
        POSIX    netstat -tlnp -> 进程列形如 "1234/python" 或 "-"
    优先匹配 LISTEN 状态的本地端口。

    注意：中文 Windows 的 netstat 输出是 GBK 编码，不能用 text=True 的 UTF-8
    解码，改用二进制读取 + 容错解码。
    """
    try:
        if sys.platform == "win32":
            flags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
            r = subprocess.run(
                ["netstat", "-ano"], capture_output=True, timeout=5, creationflags=flags,
            )
            out = r.stdout.decode("gbk", errors="ignore")
            for line in out.splitlines():
                parts = line.split()
                # 形如: TCP  127.0.0.1:8877  0.0.0.0:0  LISTENING  34028
                if len(parts) >= 5 and parts[0].upper() == "TCP" \
                        and parts[3].upper() == "LISTENING" \
                        and parts[1].endswith(f":{port}"):
                    try:
                        return int(parts[4])
                    except ValueError:
                        return None
            return None
        else:
            r = subprocess.run(
                ["netstat", "-tlnp"], capture_output=True, timeout=5,
            )
            out = r.stdout.decode("utf-8", errors="ignore")
            for line in out.splitlines():
                parts = line.split()
                if len(parts) < 7:
                    continue
                if parts[0].upper() not in ("TCP", "TCP6", "TCP4"):
                    continue
                local = parts[3] if len(parts) > 3 else ""
                if local.endswith(f":{port}"):
                    proc = parts[-1]
                    if "/" in proc:
                        pid_str = proc.split("/", 1)[0]
                        if pid_str.isdigit():
                            return int(pid_str)
            return None
    except (OSError, subprocess.SubprocessError):
        return None


def process_info(pid: int) -> dict | None:
    """抓取进程的可执行名 + 命令行（零依赖、零额外进程，跨平台）。

    Windows  进程名用 tasklist；命令行用 ctypes 走 NtQueryInformationProcess
             （不依赖 wmic/powershell，避免被沙箱安全策略拦截）
    POSIX    读 /proc/<pid>/cmdline 与 /proc/<pid>/comm

    返回 {"pid", "name", "cmdline"}；拿不到返回 None。
    foreign_listener 链路用它回答"那个占端口的进程到底是谁、怎么起的"。
    """
    if pid <= 0:
        return None
    if sys.platform == "win32":
        name = _win_process_name(pid)
        cmdline = _win_command_line(pid)
        if not name and not cmdline:
            return None
        return {"pid": pid, "name": name, "cmdline": cmdline}
    # POSIX
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            raw = f.read()
        cmdline = raw.replace(b"\x00", b" ").decode("utf-8", "ignore").strip()
        name = ""
        try:
            with open(f"/proc/{pid}/comm", "r", encoding="utf-8") as f:
                name = f.read().strip()
        except OSError:
            pass
        return {"pid": pid, "name": name, "cmdline": cmdline}
    except OSError:
        return None


def _win_process_name(pid: int) -> str:
    """Windows 进程名（映像名），用 tasklist（GBK 输出，容错解码）。"""
    flags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
    try:
        r = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True, timeout=6, creationflags=flags,
        )
        out = r.stdout.decode("gbk", errors="ignore")
        for line in out.splitlines():
            line = line.strip().strip('"')
            if not line or line.startswith("信息:") or line.startswith("INFO:"):
                continue
            parts = [p.strip() for p in line.split('","')]
            if len(parts) >= 1 and parts[0]:
                return parts[0].strip('"')
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def _win_command_line(pid: int) -> str:
    """Windows 进程命令行。

    Windows 上没有稳定且零额外依赖的跨版本 API 能可靠读命令行：
        - wmic 已在 Win11 移除，且会被沙箱安全策略拦截
        - powershell 属外部进程，内核层不应依赖
        - NtQueryInformationProcess + PEB 的结构布局随 Windows 版本漂移，脆弱
    故 Windows 下命令行降级为空串，进程名（tasklist 拿到的映像名）已足够
    foreign_listener 判断"占用者是谁"。POSIX 下 /proc/<pid>/cmdline 是完整可靠的。
    """
    return ""


def http_health(url: str, timeout: float = 2.0, max_redirect: int = 2) -> int:
    """HTTP 健康探测，返回状态码；网络错误返回 0。

    跟随重定向（默认 ≤2 次），2xx/3xx 视为健康。用裸 opener 禁用代理，
    避免沙箱把 127.0.0.1 的探测劫持到外部代理。
    """
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, method="GET")
    redirects = 0
    current = url
    while True:
        try:
            resp = opener.open(current, timeout=timeout)
            code = resp.status
            resp.close()
            if 300 <= code < 400 and redirects < max_redirect:
                loc = resp.headers.get("Location")
                resp.close()
                if not loc:
                    return code
                from urllib.parse import urljoin
                current = urljoin(current, loc)
                redirects += 1
                continue
            return code
        except urllib.error.HTTPError as e:
            return e.code
        except (urllib.error.URLError, OSError, ValueError):
            return 0


# --------------------------------------------------------------------------- #
# 活性
# --------------------------------------------------------------------------- #

def log_age_sec(path: str) -> float:
    """日志文件距上次修改的秒数；文件不存在返回 -1。"""
    try:
        return time.time() - os.stat(path).st_mtime
    except OSError:
        return -1.0


def stdout_growth_bytes(path: str) -> tuple[int, int]:
    """返回 (当前字节数, 上次字节数)。首次调用 last=0。"""
    try:
        return os.path.getsize(path), 0
    except OSError:
        return 0, 0


def cpu_time(pid: int) -> float:
    """返回进程累计 CPU 时间（秒）。不支持时返回 0.0。

    Windows 用 GetProcessTimes；POSIX 读 /proc/<pid>/stat 的 utime+stime。
    """
    if sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return 0.0
        try:
            class _FT(ctypes.Structure):
                _fields_ = [
                    ("dwLowDateTime", ctypes.c_ulong),
                    ("dwHighDateTime", ctypes.c_ulong),
                ]
            creation = _FT()
            exit_t = _FT()
            kernel = _FT()
            user = _FT()
            ok = kernel32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_t),
                ctypes.byref(kernel),
                ctypes.byref(user),
            )
            if not ok:
                return 0.0
            # 100ns 单位
            k = (kernel.dwHighDateTime << 32) | kernel.dwLowDateTime
            u = (user.dwHighDateTime << 32) | user.dwLowDateTime
            return (k + u) / 1e7
        finally:
            kernel32.CloseHandle(handle)
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            data = f.read().decode("utf-8", "ignore")
        # comm 字段可能含空格/括号，从最后一个 ')' 之后解析
        after = data.rsplit(")", 1)[1].split()
        # utime=field[11], stime=field[12]（相对 ')' 后从 field 3 起算）
        # /proc/pid/stat: pid (comm) state ppid ... utime stime 分别是整体第14、15项
        # 去掉 state(第1) 和 ppid(第2) 后，utime 是 after 的第 11 项、stime 第 12 项
        utime = float(after[11])
        stime = float(after[12])
        return (utime + stime) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return 0.0


def heartbeat_age_sec(path: str) -> float:
    """心跳文件距上次修改的秒数；不存在返回 -1。"""
    return log_age_sec(path)


# --------------------------------------------------------------------------- #
# 产物
# --------------------------------------------------------------------------- #

def artifact_glob(pattern: str) -> int:
    """统计产物匹配数。"""
    try:
        return len(glob.glob(pattern, recursive=True))
    except Exception:
        return 0


def assertion_cmd(argv: list[str], timeout: float = 30.0) -> int:
    """执行用户提供的断言命令，返回退出码；异常返回 -1。"""
    try:
        r = subprocess.run(argv, capture_output=True, timeout=timeout)
        return r.returncode
    except (subprocess.TimeoutExpired, OSError):
        return -1


# --------------------------------------------------------------------------- #
# 采集快照
# --------------------------------------------------------------------------- #

def sample(spec: dict, last_stdout: int = 0, last_cpu: float = 0.0) -> dict:
    """根据 spec 里的 probes 采集一次快照。

    spec.probes 支持的键：
        pid_alive      bool + spec.probes.pid
        port           int  -> port_listening
        health_url     str  -> http_health
        log_mtime      str（日志路径）-> log_age_sec
        stdout         str（stdout 路径）-> stdout_growth
        cpu            bool + spec.probes.pid -> cpu_time
        heartbeat      str -> heartbeat_age_sec
        artifact       str -> artifact_glob
        assert_cmd     list -> assertion_cmd
    """
    probes = spec.get("probes", {})
    out: dict = {}
    pid = probes.get("pid")

    if "pid" in probes:
        out["pid_alive"] = pid_alive(pid)
    if "port" in probes:
        out["port_listening"] = port_listening(int(probes["port"]))
        # 端口占用者：判断"到底是谁在监听"（foreign_listener 分诊的关键）
        owner = port_owner_pid(int(probes["port"]))
        if owner is not None:
            out["port_owner_pid"] = owner
            out["port_owned_by_me"] = (pid is not None and owner == pid)
            # 若占用者不是自己，抓它的进程信息，供 agent 判断要不要处理
            if pid is None or owner != pid:
                out["port_owner_info"] = process_info(owner)
    if "health_url" in probes:
        out["http_status"] = http_health(probes["health_url"])
    if "log_mtime" in probes:
        out["log_age_sec"] = log_age_sec(probes["log_mtime"])
    if "stdout" in probes:
        cur, _ = stdout_growth_bytes(probes["stdout"])
        out["stdout_bytes"] = cur
        out["stdout_delta"] = cur - last_stdout
    if "cpu" in probes and pid is not None:
        c = cpu_time(pid)
        out["cpu_time"] = c
        out["cpu_delta"] = c - last_cpu
    if "heartbeat" in probes:
        out["heartbeat_age_sec"] = heartbeat_age_sec(probes["heartbeat"])
    if "artifact" in probes:
        out["artifact_count"] = artifact_glob(probes["artifact"])
    if "assert_cmd" in probes:
        out["assert_exit"] = assertion_cmd(probes["assert_cmd"])

    # 产物期望数量：spec 顶层透传（--expect-artifact 的语义 = 至少 1 个产物）
    if "expect_artifact_count" in spec:
        out["expect_artifact_count"] = spec["expect_artifact_count"]

    return out


def self_check() -> dict:
    """doctor 自检：探针可用性、权限、端口、在管任务数。

    返回 {"ok": bool, "fail_count": int, "warn_count": int, "checks": [...]}，
    checks 每项为 {"name", "ok", "detail", "level"}（level: ok/warn/fail）。
    CLI 的 `longwatch doctor` 与 MCP 的 `doctor` 工具都走这里，单一事实来源。
    """
    import shutil

    home = os.path.expanduser("~/.longwatch")
    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str) -> None:
        checks.append({
            "name": name,
            "ok": ok,
            "detail": detail,
            "level": "ok" if ok else "fail",
        })

    # 1. 平台与解释器
    add("platform", True, sys.platform)
    add("python", True, f"{sys.version_info.major}.{sys.version_info.minor}"
                        f".{sys.version_info.micro}")

    # 2. HOME 目录可写（jobs / logs 都建 + 冒烟写探针）
    try:
        for sub in ("jobs", "logs"):
            os.makedirs(os.path.join(home, sub), exist_ok=True)
        probe = os.path.join(home, ".doctor-probe")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("ok")
        os.remove(probe)
        add("home_writable", True, home)
    except OSError as e:  # noqa: BLE001
        add("home_writable", False, str(e))

    # 3. netstat 可用性（port_owner_pid / foreign_listener 分诊依赖）
    netstat = shutil.which("netstat")
    if netstat:
        add("netstat", True, netstat)
    else:
        add("netstat", False, "netstat not found; port_owner_pid 降级为 None")

    # 4. 探针函数 smoke test（只验证可调用、返回类型正确，不验证具体业务值）
    try:
        r = port_listening(1)
        add("port_probe", isinstance(r, bool), f"port_listening() -> {r!r}")
    except Exception as e:  # noqa: BLE001
        add("port_probe", False, str(e))

    try:
        r = artifact_glob("__longwatch_nonexistent__/**")
        add("artifact_probe", isinstance(r, int), f"artifact_glob() -> {r!r}")
    except Exception as e:  # noqa: BLE001
        add("artifact_probe", False, str(e))

    # 5. 在管任务数
    jobs_dir = os.path.join(home, "jobs")
    n_jobs = 0
    if os.path.isdir(jobs_dir):
        n_jobs = sum(
            1 for name in os.listdir(jobs_dir)
            if os.path.isfile(os.path.join(jobs_dir, name, "status.json"))
        )
    add("managed_jobs", True, f"{n_jobs} job(s) under watch")

    ok = all(c["ok"] for c in checks)
    return {
        "ok": ok,
        "fail_count": sum(1 for c in checks if not c["ok"]),
        "warn_count": 0,
        "checks": checks,
    }
