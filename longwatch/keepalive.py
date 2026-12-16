# -*- coding: utf-8 -*-
"""longwatch.keepalive —— 看护器保活（配合前台 watch 使用）。

为什么不直接用 `watch --detach`：
    2026-12-13 端到端实测，detached 看护器 spawn 出的重启进程一律
    `exit=5(ERROR_ACCESS_DENIED)` 且零输出，已排除 flags / 句柄 / 端口 /
    Job 进程数上限等原因；同一台机器同一条命令，**只把 detach 去掉就 14 秒自愈**。
    所以本模块的策略是：看护器用普通进程（前台 watch）跑，由本脚本周期运行
    来保证「看护器自己」不死。这样就绕开了 detached 的 spawn 限制。

用法：
    python -m longwatch.keepalive            # 巡检一轮，缺什么补什么
    python -m longwatch.keepalive --json     # 机器可读输出

配置（~/.longwatch/guard.json），数组，每项一条要常驻看护的服务：
    [
      {
        "job_id": "serve-videos",
        "kind": "service",
        "port": 8877,
        "health": "http://127.0.0.1:8877/",
        "cmd": ["python", "serve_videos.py", "8877"],
        "cwd": "D:/work/videos",       # 可选，默认项目根目录
        "interval": 5,                  # 可选，巡检间隔秒
        "max_restarts": 3               # 可选
      }
    ]

建议用计划任务每 5 分钟跑一次本脚本（只用 CLI 建，不要用 XML）：
    schtasks /Create /TN "longwatch-keepalive" /SC MINUTE /MO 5 ^
             /TR "python -m longwatch.keepalive" /F
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time

from . import vitals

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOME = os.path.expanduser("~/.longwatch")


def _guard_path(home: str) -> str:
    return os.path.join(home, "guard.json")


def load_guard(home: str = HOME) -> list[dict]:
    """读保活清单；文件不存在返回空列表（不报错，方便首次使用）。"""
    path = _guard_path(home)
    if not os.path.isfile(path):
        return []
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return []
    return data if isinstance(data, list) else []


def save_guard(entries: list[dict], home: str = HOME) -> str:
    path = _guard_path(home)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(entries, f, ensure_ascii=False, indent=2)
    return path


def watchdog_pid(entry: dict, home: str = HOME) -> int | None:
    """该 job 的看护器 pid（读 pid 文件并校验存活）。"""
    p = os.path.join(home, "jobs", str(entry.get("job_id")), "watchdog.pid")
    if not os.path.isfile(p):
        return None
    try:
        with open(p, encoding="utf-8") as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        return None
    return pid if vitals.pid_alive(pid) else None


def build_watch_argv(entry: dict) -> list[str]:
    argv = [sys.executable, "-m", "longwatch.cli", "watch",
            "--kind", entry.get("kind", "service"),
            "--id", str(entry["job_id"]),
            "--interval", str(entry.get("interval", 5)),
            "--max-restarts", str(entry.get("max_restarts", 3))]
    if entry.get("port") is not None:
        argv += ["--port", str(entry["port"])]
    if entry.get("health"):
        argv += ["--health", entry["health"]]
    if entry.get("pid") is not None:
        argv += ["--pid", str(entry["pid"])]
    argv += ["--"] + list(entry.get("cmd") or [])
    return argv


def adopt_pid(entry: dict) -> int | None:
    """服务若已在跑且健康，返回它的 pid —— 让新看护器接管而不是另起一个。

    为什么必须接管：看护器挂了但业务进程还活着是常态（两者寿命独立）。
    此时若不接管直接 spawn，新看护器会再起一个进程去绑同一个端口；Windows 的
    `SO_REUSEADDR`（http.server 默认开）允许两个进程同时监听，结果请求随机落到
    任一进程，状态永远判成 `service.foreign_listener`。实测踩过。
    """
    port = entry.get("port")
    if port is None:
        return None
    owner = vitals.port_owner_pid(int(port))
    if not owner:
        return None
    health = entry.get("health")
    if health:
        code = vitals.http_health(health)
        if not (200 <= code < 400):
            return None
    return owner


def spawn_watch(entry: dict, home: str = HOME) -> int | None:
    """用**普通进程**起一个前台 watch（绝不带 DETACHED_PROCESS）。"""
    job_id = str(entry["job_id"])

    # 服务已在跑就接管（--pid + cmd），避免重复实例抢端口。
    owner = adopt_pid(entry)
    if owner and entry.get("cmd"):
        entry = {**entry, "pid": owner}

    log_dir = os.path.join(home, "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f"watch-{job_id}.log")
    fo = open(log_path, "ab")
    if owner:
        fo.write(f"\n[keepalive] 接管已有进程 pid={owner}\n".encode())

    kwargs: dict = dict(
        cwd=entry.get("cwd") or ROOT,
        stdin=subprocess.DEVNULL,
        stdout=fo,
        stderr=fo,
        close_fds=True,
        # 显式 UTF-8：本脚本常由计划任务（cmd/GBK 环境）拉起，子进程若继承
        # GBK 输出，会和工作区内 UTF-8 写入的日志混在一个文件里变成乱码。
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    if sys.platform == "win32":
        # 只要 NO_WINDOW + NEW_PROCESS_GROUP：带 DETACHED 会触发「嵌套 detached」，
        # 带 BREAKAWAY 在本机受管 Job 下会被内核静默拒绝（进程照样 exit=5）。
        flags = 0
        for name in ("CREATE_NO_WINDOW", "CREATE_NEW_PROCESS_GROUP"):
            flags |= getattr(subprocess, name, 0)
        kwargs["creationflags"] = flags
    else:
        kwargs["start_new_session"] = True

    try:
        p = subprocess.Popen(build_watch_argv(entry), **kwargs)
        return p.pid
    except OSError:
        return None
    finally:
        fo.close()


def autopilot_pid(home: str = HOME) -> int | None:
    """autopilot 常驻进程 pid（读 ~/.longwatch/autopilot.pid 并校验存活）。"""
    p = os.path.join(home, "autopilot.pid")
    if not os.path.isfile(p):
        return None
    try:
        with open(p, encoding="utf-8") as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        return None
    return pid if vitals.pid_alive(pid) else None


def ensure_autopilot(home: str = HOME, spawn: bool = True) -> dict:
    """确保 autopilot（动态发现 WorkBuddy 派发端口）在跑；不在就拉起。

    和 spawn_watch 同一套拉起方式（普通进程 + NO_WINDOW + NEW_PROCESS_GROUP，
    无 DETACHED），因此必须由计划任务上下文调用（keepalive.bat）——沙箱会话里
    拉起的子孙进程 spawn 业务进程会被内核拒绝（exit=5）。
    """
    home = os.path.expanduser(home)
    pid = autopilot_pid(home)
    if pid:
        return {"running": True, "pid": pid, "spawned": False}
    if not spawn:
        return {"running": False, "pid": None, "spawned": False}

    log_dir = os.path.join(home, "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, "autopilot.log")
    try:
        fo = open(log_path, "ab")
    except OSError as e:
        return {"running": False, "pid": None, "spawned": False, "error": str(e)}
    # 和 act._spawn_logged 一致：不在 spawn 后立刻 close 日志句柄，
    # 交给进程退出回收（keepalive 是一次性进程，马上结束）。
    fo.write(f"\n[{time.strftime('%H:%M:%S')}] [keepalive] 拉起 autopilot\n".encode())
    kwargs: dict = dict(
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        stdout=fo,
        stderr=fo,
        close_fds=True,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    if sys.platform == "win32":
        flags = 0
        for name in ("CREATE_NO_WINDOW", "CREATE_NEW_PROCESS_GROUP"):
            flags |= getattr(subprocess, name, 0)
        kwargs["creationflags"] = flags
    else:
        kwargs["start_new_session"] = True
    try:
        p = subprocess.Popen([sys.executable, "-m", "longwatch.autopilot"], **kwargs)
    except OSError as e:
        return {"running": False, "pid": None, "spawned": False, "error": str(e)}
    time.sleep(1.0)
    new_pid = autopilot_pid(home)
    if new_pid:
        return {"running": True, "pid": new_pid, "spawned": True,
                "spawn_pid": p.pid}
    return {"running": False, "pid": None, "spawned": True, "spawn_pid": p.pid,
            "error": "spawned but autopilot.pid not visible after 1s"}


def check_once(home: str = HOME, spawn: bool = True) -> dict:
    """巡检一轮：看守护器在不在，不在就拉起来。"""
    entries = load_guard(home)
    report = {"checked": len(entries), "alive": [], "restarted": [], "failed": [],
              "guard_config": _guard_path(home)}
    for e in entries:
        job_id = str(e.get("job_id") or "")
        if not job_id:
            continue
        pid = watchdog_pid(e, home)
        if pid:
            report["alive"].append({"job_id": job_id, "watchdog_pid": pid})
            continue
        if not spawn:
            report["failed"].append({"job_id": job_id, "reason": "watchdog not running"})
            continue
        new_pid = spawn_watch(e, home)
        time.sleep(1.0)
        alive_pid = watchdog_pid(e, home)
        if new_pid and alive_pid:
            report["restarted"].append({"job_id": job_id, "watchdog_pid": alive_pid})
        else:
            report["failed"].append({"job_id": job_id,
                                     "reason": f"spawn pid={new_pid} but watchdog pid file missing"})
    report["ok"] = not report["failed"]
    return report


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="longwatch.keepalive",
                               description="看护器保活：确保 guard.json 里每条服务都有人看着")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    p.add_argument("--check-only", action="store_true", help="只检查不拉起")
    p.add_argument("--no-autopilot", action="store_true",
                   help="不顺带拉起 autopilot（动态发现看护）")
    p.add_argument("--no-report", action="store_true",
                   help="不顺带确保实时报告服务（默认 127.0.0.1:18987）")
    p.add_argument("--home", default=None, help="longwatch home（默认 ~/.longwatch）")
    args = p.parse_args(argv)

    home = os.path.expanduser(args.home or HOME)
    report = check_once(home, spawn=not args.check_only)
    auto = None
    if not args.no_autopilot:
        auto = ensure_autopilot(home, spawn=not args.check_only)
    report["autopilot"] = auto
    # 实时报告服务：也挂在计划任务树里（MCP 每会话重启会带走自己的子进程）
    rep = None
    if not args.no_report:
        try:
            from . import report as _report
            rep = _report.ensure_report_server(home) if not args.check_only else {
                "running": _report._port_open(_report.default_port(), timeout=0.2)}
        except Exception as e:  # noqa: BLE001
            rep = {"running": False, "error": f"{type(e).__name__}: {e}"}
    report["report"] = rep
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        if report["checked"] == 0:
            print(f"未配置任何服务。编辑 {report['guard_config']} 后重试。")
        else:
            print(f"清单 {report['checked']} 条：存活 {len(report['alive'])}、"
                  f"拉起 {len(report['restarted'])}、失败 {len(report['failed'])}")
            for x in report["restarted"]:
                print(f"  + {x['job_id']} 拉起看护器 pid={x['watchdog_pid']}")
            for x in report["failed"]:
                print(f"  ! {x['job_id']} {x['reason']}")
        if auto is not None:
            if auto.get("running"):
                print(f"autopilot：运行中 pid={auto['pid']}"
                      + ("（本轮新拉起）" if auto.get("spawned") else ""))
            else:
                print(f"autopilot：未运行 {auto.get('error', '')}")
    return 0 if report["ok"] or report["checked"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
