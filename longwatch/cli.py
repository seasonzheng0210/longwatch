# -*- coding: utf-8 -*-
"""longwatch CLI 入口。

    longwatch run --kind=service --health=URL [--port=N] [--pid=N] -- CMD...
    longwatch status [<job_id>] [--json]
    longwatch events <job_id> [--since=N]
    longwatch prune --older-than=7d

M1 简化：run 支持两种模式——
    1) 自托管：longwatch 自己 spawn 子进程并记录 pid / stdout / stderr
    2) 挂接：--pid 指向一个已在运行的进程（serve_videos.py 验证用）
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time

from . import daemon, discover, rounds, vitals


HOME = "~/.longwatch"


def _spec_from_args(args) -> dict:
    kind = args.kind
    pid = args.pid
    argv = args.cmd or []
    # argparse.REMAINDER 会把 -- 分隔符本身也收进来，剥离掉
    if argv and argv[0] == "--":
        argv = argv[1:]

    probes: dict = {}
    if args.port:
        probes["port"] = args.port
    if args.health:
        probes["health_url"] = args.health
    if args.stdout:
        probes["stdout"] = args.stdout
        probes["log_mtime"] = args.stdout
    if args.stderr:
        probes["stderr"] = args.stderr
    # 产物 / 进度探针（--expect-artifact / --progress-file）
    if getattr(args, "expect_artifact", None):
        probes["artifact"] = args.expect_artifact
    if getattr(args, "progress_file", None):
        # 进度文件 mtime 作为活性信号：停滞超过 stall 则判 stalled
        probes["log_mtime"] = args.progress_file

    # 自托管模式
    stdout_path = stderr_path = None
    if pid is None and argv:
        pid, stdout_path, stderr_path = _spawn(argv)

    if pid is not None:
        probes["pid"] = pid
    if stdout_path:
        probes["stdout"] = stdout_path
        probes["log_mtime"] = stdout_path
    if stderr_path:
        probes["stderr"] = stderr_path

    job_id = args.id or _make_id(kind, argv)

    # cwd：取重启命令里"脚本"所在目录，而非解释器目录。
    # argv 形如 [python.exe, /path/to/script.py, ...]，脚本在 argv[1]（若 argv[0] 是解释器）。
    cwd = os.getcwd()
    script = argv[0] if argv else ""
    if len(argv) >= 2 and _looks_like_interpreter(argv[0]):
        script = argv[1]
    if script and os.path.isabs(script):
        d = os.path.dirname(script)
        if d:
            cwd = d

    spec = {
        "job_id": job_id,
        "kind": kind,
        "argv": argv,
        "cwd": cwd,
        "started_at": time.time(),
        "probes": probes,
        "thresholds": {
            "stall_sec": args.stall,
            "startup_grace_sec": args.grace,
        },
    }
    if getattr(args, "timeout_sec", 0):
        # 总时长超时阈值：运行超过该秒数仍未退出 → triage 判 timeout → 触发 LLM 干预
        spec["thresholds"]["timeout_sec"] = args.timeout_sec
    if getattr(args, "expect_artifact", None):
        # --expect-artifact 语义 = 至少 1 个产物；exit 0 但产物缺失则判 artifact_missing
        spec["expect_artifact_count"] = 1
    return spec


def _looks_like_interpreter(p: str) -> bool:
    """判断路径是否像 Python 解释器（用于 cwd 推导时跳过 argv[0]）。"""
    base = os.path.basename(p).lower()
    return ("python" in base or "pythonw" in base) and base.endswith((".exe", ".dll")) or base in ("python", "python3", "pythonw")


def _make_id(kind: str, argv: list[str]) -> str:
    import secrets
    head = argv[0] if argv else "cmd"
    base = os.path.basename(head).replace(".", "_")[:20]
    return f"{kind}-{secrets.token_hex(4)}-{base}"


def _spawn(argv: list[str]):
    """启动子进程，返回 (pid, stdout_path, stderr_path)。"""
    home = os.path.expanduser(HOME)
    os.makedirs(os.path.join(home, "logs"), exist_ok=True)
    tag = str(int(time.time() * 1000))
    out = os.path.join(home, "logs", f"spawn-{tag}.out.log")
    err = os.path.join(home, "logs", f"spawn-{tag}.err.log")
    with open(out, "wb") as fo, open(err, "wb") as fe:
        p = daemon.spawn_child(argv, stdout=fo, stderr=fe)
    return p.pid, out, err


def cmd_run(args) -> int:
    spec = _spec_from_args(args)
    home = os.path.expanduser(HOME)

    # 等待启动宽限期后做首轮判定（覆盖 startup_grace）
    grace = args.grace
    if args.attach and args.pid is not None and grace > 0:
        time.sleep(min(grace, 30))

    def cb(job, status):
        if args.verbose:
            v = status["verdict"]
            print(f"[{job.job_id}] state={status['state']} "
                  f"rule={v['rule']} confidence={v['confidence']}", file=sys.stderr)

    job = rounds.start(spec, home, poll_sec=args.interval,
                       run_forever=args.forever, exit_on_terminal=not args.forever,
                       poll_cb=cb)

    status = json.load(open(job.status_path, encoding="utf-8"))
    print(json.dumps(status, ensure_ascii=False, indent=2))
    # 以状态是否健康决定退出码
    return 0 if status["state"] == "healthy" else 1


def cmd_status(args) -> int:
    home = os.path.expanduser(HOME)
    jobs_dir = os.path.join(home, "jobs")
    if args.job_id:
        p = os.path.join(jobs_dir, args.job_id, "status.json")
        if not os.path.isfile(p):
            print(f"no such job: {args.job_id}", file=sys.stderr)
            return 1
        data = json.load(open(p, encoding="utf-8"))
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            _print_one(data)
        return 0
    # 概览
    if not os.path.isdir(jobs_dir):
        print("no jobs")
        return 0
    rows = []
    for name in sorted(os.listdir(jobs_dir)):
        p = os.path.join(jobs_dir, name, "status.json")
        if os.path.isfile(p):
            rows.append(json.load(open(p, encoding="utf-8")))
    for r in rows:
        _print_one(r, brief=True)
    return 0


def _print_one(d: dict, brief: bool = False) -> None:
    v = d.get("verdict", {})
    if brief:
        print(f"{d['job_id']:36} {d['kind']:8} {d['state']:12} "
              f"rule={v.get('rule','-')}")
    else:
        print(json.dumps(d, ensure_ascii=False, indent=2))


def cmd_events(args) -> int:
    home = os.path.expanduser(HOME)
    p = os.path.join(home, "jobs", args.job_id, "events.jsonl")
    if not os.path.isfile(p):
        print("no events")
        return 0
    since = args.since or 0
    with open(p, encoding="utf-8") as f:
        for line in f:
            ev = json.loads(line)
            if ev["seq"] > since:
                print(json.dumps(ev, ensure_ascii=False))
    return 0


def cmd_prune(args) -> int:
    days = args.older_than_days
    n = rounds.prune(HOME, days)
    print(f"pruned {n} jobs")
    return 0


def cmd_act(args) -> int:
    from . import act as act_mod
    home = os.path.expanduser(HOME)
    spec_path = os.path.join(home, "jobs", args.job_id, "spec.json")
    status_path = os.path.join(home, "jobs", args.job_id, "status.json")
    if not os.path.isfile(spec_path):
        print(f"no such job: {args.job_id}", file=sys.stderr)
        return 1
    spec = json.load(open(spec_path, encoding="utf-8"))
    status = json.load(open(status_path, encoding="utf-8"))
    probe = status.get("probes", {})

    # 构造动作上下文
    ctx = {
        "pid": spec.get("probes", {}).get("pid"),
        "argv": spec.get("argv", []),
        "cwd": spec.get("cwd"),
        "port_owner_pid": probe.get("port_owner_pid"),
        "port_owner_info": probe.get("port_owner_info"),
    }

    # 验证器：用 health_url 或 port 做连续通过校验
    health_url = spec.get("probes", {}).get("health_url")
    port = spec.get("probes", {}).get("port")

    def verifier():
        if health_url:
            code = vitals.http_health(health_url)
            return 200 <= code < 400
        if port:
            return vitals.port_listening(int(port))
        return False

    result = act_mod.act_with_verify(ctx, args.action, verifier,
                                     max_wait=args.max_wait, poll_sec=args.poll)
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0 if result.ok else 1


def cmd_watch(args) -> int:
    """常驻看护 + 自动复活：服务挂了自动重启并验证（吸收 watchdog.py）。"""
    # --detach：脱离会话常驻（吸收 watchdog.py 的能力）。父进程重起自身后立即返回，
    # 子进程（不带 --detach）进入下面的常驻看护循环。
    if getattr(args, "detach", False):
        home = os.path.expanduser(HOME)
        os.makedirs(os.path.join(home, "logs"), exist_ok=True)
        log_path = os.path.join(home, "logs", "watchdog.log")
        daemon.relaunch_self_detached(log_path)
        print("longwatch watch detached（看护器已脱离会话常驻）")
        return 0

    # 自动复活需要重启命令：挂接模式（--pid）必须同时提供 cmd，否则无法重启
    if args.pid is not None and not args.cmd:
        print("错误：挂接模式（--pid）下必须提供重启命令，否则服务挂了无法自动复活。\n"
              "例：longwatch watch --kind=service --port=8877 "
              "--health=http://127.0.0.1:8877/health --pid=123 "
              "-- python serve_videos.py 8877",
              file=sys.stderr)
        return 2

    spec = _spec_from_args(args)
    home = os.path.expanduser(HOME)

    # 记录看护器自身 pid，供 keepalive 判断「这个 job 的看护器还活着吗」。
    # 前台 watch 才有意义（detached 看护器不能自重启，见 README「已知限制」）。
    try:
        wd_dir = os.path.join(home, "jobs", spec["job_id"])
        os.makedirs(wd_dir, exist_ok=True)
        with open(os.path.join(wd_dir, "watchdog.pid"), "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except OSError:
        pass

    def cb(msg):
        print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)

    def tick(job, status):
        if not args.verbose:
            return
        v = status["verdict"]
        print(f"[{time.strftime('%H:%M:%S')}] tick {job.job_id} "
              f"state={status['state']} rule={v['rule']} "
              f"confidence={v['confidence']}", flush=True)

    # LLM 干预端点（--llm-url）：stalled/failed/timeout 时把现场作为指令发给 LLM
    llm_provider = None
    if getattr(args, "llm_url", None):
        from . import llm as llm_mod
        llm_mod.register_provider("http", llm_mod.make_http_provider(
            args.llm_url, model=getattr(args, "llm_model", None),
            timeout=getattr(args, "llm_timeout", 120.0),
            max_tokens=getattr(args, "llm_max_tokens", 600)))
        llm_provider = "http"
    elif getattr(args, "llm_inbox", False):
        # 会话内云端 LLM 干预：指令落信箱，等会话里的 agent 写答复
        from . import inbox as inbox_mod
        from . import llm as llm_mod
        inbox_dir = getattr(args, "llm_inbox_dir", None) or inbox_mod.default_inbox_dir()
        os.makedirs(inbox_dir, exist_ok=True)
        print(f"[{time.strftime('%H:%M:%S')}] LLM 干预走会话信箱：{inbox_dir}"
              f"（超时 {getattr(args, 'llm_timeout', 120.0)}s）", flush=True)
        llm_provider = llm_mod.make_inbox_provider(
            inbox_dir, timeout=getattr(args, "llm_timeout", 120.0))

    rounds.watchdog(
        spec, home,
        poll_sec=args.interval,
        max_restarts=args.max_restarts,
        backoff_sec=args.backoff,
        allowed_actions=tuple(a.strip() for a in args.allow.split(",") if a.strip()),
        log_cb=cb,
        tick_cb=tick,
        llm_provider=llm_provider,
        llm_max_waits=getattr(args, "llm_max_waits", 2),
    )
    return 0


def _print_inbox_request(r: dict) -> None:
    """打印一条信箱请求（给会话里的 agent / 人看：现场 + 可选动作 + 答复命令）。"""
    import datetime
    left = max(0, int(float(r.get("expires_at") or 0) - time.time()))
    allowed = list(dict.fromkeys(list(r.get("allowed_actions") or []) + ["wait", "abort"]))
    bar = "=" * 72
    print(bar)
    print("[longwatch inbox] 有一条待处置的 LLM 干预请求")
    print(f"req_id : {r.get('req_id')}")
    print(f"job    : {r.get('job_id')}  kind={r.get('kind')} state={r.get('state')} "
          f"rule={r.get('rule')}")
    print(f"创建   : {r.get('created_at')}   过期 : 还剩 {left}s")
    print(bar)
    print(r.get("prompt", ""))
    print("-" * 72)
    print("答复命令（action 可选：" + ", ".join(allowed) + "）：")
    print(f'  longwatch inbox reply {r.get("req_id")} --action restart '
          f'--confidence 0.9 --diagnosis "..." --reason "..." --evidence "日志原文"')
    print(bar)


def cmd_inbox(args) -> int:
    """会话内 LLM 干预信箱：wait / list / show / reply。"""
    from . import inbox as inbox_mod
    d = getattr(args, "inbox_dir", None) or inbox_mod.default_inbox_dir()
    sub = args.inbox_cmd

    if sub == "list":
        reqs = inbox_mod.list_requests(d)
        if args.json:
            print(json.dumps(reqs, ensure_ascii=False, indent=2))
            return 0
        if not reqs:
            print(f"inbox 为空: {d}")
            return 0
        for r in reqs:
            extra = f" action={r['_action']}" if r.get("_action") else ""
            print(f"{r.get('req_id'):54} {r.get('_status'):8}{extra} "
                  f"job={r.get('job_id')} state={r.get('state')} rule={r.get('rule')}")
        return 0

    if sub == "show":
        r = inbox_mod.get_request(d, args.req_id)
        if r is None:
            print(f"no such request: {args.req_id}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(r, ensure_ascii=False, indent=2))
            return 0
        _print_inbox_request(r)
        resp = r.get("_response")
        if resp:
            print("已答复: " + json.dumps(resp, ensure_ascii=False))
        else:
            print(f"状态: {r.get('_status')}")
        return 0

    if sub == "wait":
        req = inbox_mod.wait_for_request(d, timeout=args.timeout, poll=args.poll)
        if req is None:
            print(f"[longwatch inbox] {args.timeout:.0f}s 内没有新的待处置请求", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(req, ensure_ascii=False, indent=2))
        else:
            _print_inbox_request(req)
        return 0

    if sub == "reply":
        req = inbox_mod.get_request(d, args.req_id)
        if req is None:
            print(f"no such request: {args.req_id}", file=sys.stderr)
            return 1
        action = (args.action or "").strip().lower()
        allowed = {str(a).strip().lower() for a in (req.get("allowed_actions") or [])} \
            | {"wait", "abort"}
        if action not in allowed:
            print(f"action {action!r} 不在允许集合 {sorted(allowed)} 内"
                  f"（确要写用 --force）", file=sys.stderr)
            if not getattr(args, "force", False):
                return 2
        decision = {
            "action": action,
            "confidence": args.confidence,
            "diagnosis": args.diagnosis or "",
            "reason": args.reason or "",
            "evidence": list(args.evidence or []),
        }
        try:
            resp = inbox_mod.write_response(d, args.req_id, decision,
                                            by=args.by, force=args.force)
        except RuntimeError as e:
            print(str(e), file=sys.stderr)
            return 2
        print(json.dumps(resp, ensure_ascii=False, indent=2))
        return 0

    print(f"unknown inbox subcommand: {sub}", file=sys.stderr)
    return 2


def cmd_explain(args) -> int:
    from . import llm as llm_mod
    home = os.path.expanduser(HOME)
    job_dir = os.path.join(home, "jobs", args.job_id)
    status_path = os.path.join(job_dir, "status.json")
    fp_path = os.path.join(job_dir, "fingerprints.json")
    if not os.path.isfile(status_path):
        print(f"no such job: {args.job_id}", file=sys.stderr)
        return 1
    status = json.load(open(status_path, encoding="utf-8"))
    fp_summary = {}
    if os.path.isfile(fp_path):
        fp_summary = json.load(open(fp_path, encoding="utf-8"))

    # 尾部日志
    spec = json.load(open(os.path.join(job_dir, "spec.json"), encoding="utf-8"))
    last_stdout = []
    stdout_path = spec.get("probes", {}).get("stdout")
    if stdout_path and os.path.isfile(stdout_path):
        with open(stdout_path, encoding="utf-8", errors="ignore") as f:
            last_stdout = [ln.rstrip() for ln in f.readlines()[-20:]]

    result = llm_mod.explain(
        status["kind"], status["state"], status.get("probes", {}),
        fp_summary, last_stdout,
        spec_summary=" ".join(spec.get("argv", [])),
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_tail(args) -> int:
    """读任务日志尾部 + 归一化摘要（归一化后的日志摘要 + 原始尾部 N 行）。"""
    home = os.path.expanduser(HOME)
    job_dir = os.path.join(home, "jobs", args.job_id)
    spec_path = os.path.join(job_dir, "spec.json")
    if not os.path.isfile(spec_path):
        print(f"no such job: {args.job_id}", file=sys.stderr)
        return 1
    spec = json.load(open(spec_path, encoding="utf-8"))
    result = rounds.read_log_tail(job_dir, spec, n=args.n)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _print_tail(result)
    return 0


def _print_tail(r: dict) -> None:
    fp = r.get("fingerprints") or {}
    print(f"== {r['job_id']} ==")
    print(f"suppressed={fp.get('suppressed_lines', 0)} "
          f"unknown={fp.get('unknown_lines', 0)} "
          f"fingerprints={fp.get('total_fingerprints', 0)}")
    for key, path in (("stdout_tail", r["log_paths"].get("stdout")),
                      ("stderr_tail", r["log_paths"].get("stderr"))):
        tail = r.get(key) or []
        if not tail:
            continue
        print(f"-- {key} (last {len(tail)} lines, {path}) --")
        for ln in tail:
            print(f"  {ln}")


def cmd_doctor(args) -> int:
    """自检：探针可用性、权限、端口、在管任务数。"""
    report = vitals.self_check()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for c in report["checks"]:
            mark = "ok  " if c["ok"] else "FAIL"
            print(f"[{mark}] {c['name']}: {c['detail']}")
        verdict = "ALL OK" if report["ok"] else f"{report['fail_count']} check(s) failed"
        print(f"\n{verdict}")
    return 0 if report["ok"] else 1


def cmd_discover(args) -> int:
    """自动发现直系进程：默认只列，--attach 登记，--watch 常驻看护。"""
    home = os.path.expanduser(HOME)
    probe_extras: dict = {}
    if args.port:
        probe_extras["port"] = args.port
    if args.health:
        probe_extras["health_url"] = args.health
    extras = probe_extras or None
    roots = discover.resolve_roots(getattr(args, "root", None))

    if args.watch:
        res = discover.run_discovery_loop(
            home, interval=args.interval, kind=args.kind, match=args.match,
            max_rounds=args.max_rounds, extra_probes=extras,
            root_names=roots,
            log_cb=lambda m: print(m, flush=True) if args.verbose else None,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.attach:
        res = discover.attach_snapshot(home, kind=args.kind, match=args.match,
                                       extra_probes=extras, root_names=roots)
        print(json.dumps({"attached": res, "count": len(res)},
                         ensure_ascii=False, indent=2))
        return 0

    res = discover.scan(match=args.match, root_names=roots)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        _print_discover(res)
    return 0


def _print_discover(r: dict) -> None:
    print(f"根进程: {len(r['roots'])} 个")
    for x in r["roots"]:
        print(f"  root pid={x['pid']:6} {x['name']}")
    cands = r["candidates"]
    print(f"\n可看护的直系进程: {len(cands)} 个"
          f"（已排除 shell 命令链 / 执行基础设施）")
    for c in cands:
        print(f"  pid={c['pid']:6} {c['name']:22} root={c['root_pid']}")
    print(f"\n共扫描 {r['scanned']} 个进程。"
          f"用 --attach 登记为只读 job，--watch 常驻看护。"
          f"换平台用 --root（如 --root cursor / --root Code.exe）。")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="longwatch", description="长任务健康看护内核")
    sub = p.add_subparsers(dest="command", required=True)

    r = sub.add_parser("run", help="启动并看护一个任务")
    r.add_argument("--kind", required=True, choices=["batch", "service", "watch"])
    r.add_argument("--port", type=int, default=None)
    r.add_argument("--health", default=None)
    r.add_argument("--pid", type=int, default=None, help="挂接一个已运行的进程")
    r.add_argument("--attach", action="store_true", help="挂接模式")
    r.add_argument("--stdout", default=None)
    r.add_argument("--stderr", default=None)
    r.add_argument("--id", default=None)
    r.add_argument("--stall", type=int, default=900)
    r.add_argument("--grace", type=int, default=30)
    r.add_argument("--interval", type=float, default=2.0)
    r.add_argument("--forever", action="store_true")
    r.add_argument("--verbose", action="store_true")
    r.add_argument("--expect-artifact", default=None,
                   help="期望产物 glob（batch：跑完至少匹配 1 个，否则判 artifact_missing）")
    r.add_argument("--progress-file", default=None,
                   help="进度文件路径（watch：mtime 停滞超过 stall 则判 stalled）")
    r.add_argument("cmd", nargs=argparse.REMAINDER)
    r.set_defaults(func=cmd_run)

    s = sub.add_parser("status", help="查看任务状态")
    s.add_argument("job_id", nargs="?")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_status)

    e = sub.add_parser("events", help="增量读事件流")
    e.add_argument("job_id")
    e.add_argument("--since", type=int, default=0)
    e.set_defaults(func=cmd_events)

    pr = sub.add_parser("prune", help="清理过期任务")
    pr.add_argument("--older-than-days", type=float, default=7.0)
    pr.set_defaults(func=cmd_prune)

    a = sub.add_parser("act", help="执行 T1 动作并验证")
    a.add_argument("job_id")
    a.add_argument("--action", required=True)
    a.add_argument("--max-wait", type=float, default=120.0)
    a.add_argument("--poll", type=float, default=5.0)
    a.set_defaults(func=cmd_act)

    x = sub.add_parser("explain", help="显式请求 LLM 归因")
    x.add_argument("job_id")
    x.set_defaults(func=cmd_explain)

    w = sub.add_parser("watch", help="常驻看护 + 自动复活（服务挂了自动重启）")
    w.add_argument("--kind", required=True, choices=["batch", "service", "watch"])
    w.add_argument("--port", type=int, default=None)
    w.add_argument("--health", default=None)
    w.add_argument("--pid", type=int, default=None, help="挂接一个已运行的进程")
    w.add_argument("--attach", action="store_true")
    w.add_argument("--stdout", default=None)
    w.add_argument("--stderr", default=None)
    w.add_argument("--id", default=None)
    w.add_argument("--stall", type=int, default=900)
    w.add_argument("--grace", type=int, default=30)
    w.add_argument("--interval", type=float, default=5.0)
    w.add_argument("--max-restarts", type=int, default=3,
                   help="自动重启上限，超过则停止")
    w.add_argument("--backoff", type=float, default=10.0,
                   help="重启失败后的退避秒数")
    w.add_argument("--allow", default="restart",
                   help="允许自动执行的动作白名单（逗号分隔）")
    w.add_argument("--detach", action="store_true",
                   help="脱离会话常驻（后台守护，父进程立即返回）")
    w.add_argument("--verbose", action="store_true",
                   help="打印每轮巡检状态（state/rule/confidence）")
    w.add_argument("--expect-artifact", default=None,
                   help="期望产物 glob（batch：跑完至少匹配 1 个，否则判 artifact_missing）")
    w.add_argument("--progress-file", default=None,
                   help="进度文件路径（watch：mtime 停滞超过 stall 则判 stalled）")
    w.add_argument("--llm-url", default=None,
                   help="LLM 干预端点（OpenAI 兼容，如 http://127.0.0.1:8080/v1）："
                        "任务 stalled/failed 时把现场作为指令发给 LLM，由它给出 action")
    w.add_argument("--llm-model", default=None, help="传给 LLM 的 model 字段")
    w.add_argument("--llm-timeout", type=float, default=120.0,
                   help="请求 LLM 的超时秒数（本地大模型首 token 可能较慢）")
    w.add_argument("--llm-max-tokens", type=int, default=600)
    w.add_argument("--timeout-sec", type=float, default=0.0,
                   help="任务总时长上限（秒）：运行超过该时长仍未退出即判 timeout，"
                        "走 LLM 干预（wait=延长一个等长窗口 / restart=重启并重新计时 / abort）；0=不限")
    w.add_argument("--llm-max-waits", type=int, default=2,
                   help="LLM 连续回 wait 的容忍次数（超时场景也限制 wait 延长预算的次数），超过后按规则默认策略兜底")
    w.add_argument("--llm-inbox", action="store_true",
                   help="会话内云端 LLM 干预：把现场落成信箱请求（~/.longwatch/inbox），"
                        "等会话里的 agent 用 `longwatch inbox reply` 写回决策")
    w.add_argument("--llm-inbox-dir", default=None,
                   help="信箱目录（默认 ~/.longwatch/inbox）")
    w.add_argument("cmd", nargs=argparse.REMAINDER)
    w.set_defaults(func=cmd_watch)

    ib = sub.add_parser("inbox", help="会话内 LLM 干预信箱：wait / list / show / reply")
    ib.add_argument("--inbox-dir", default=None, help="信箱目录（默认 ~/.longwatch/inbox）")
    ibsub = ib.add_subparsers(dest="inbox_cmd", required=True)

    ibw = ibsub.add_parser("wait", help="阻塞直到出现待处置请求（供会话 agent 后台等待）")
    ibw.add_argument("--timeout", type=float, default=0.0,
                     help="最多等多少秒（0=一直等）")
    ibw.add_argument("--poll", type=float, default=1.0)
    ibw.add_argument("--json", action="store_true")

    ibl = ibsub.add_parser("list", help="列出信箱请求")
    ibl.add_argument("--json", action="store_true")

    ibs = ibsub.add_parser("show", help="查看一条请求全文 / 答复")
    ibs.add_argument("req_id")
    ibs.add_argument("--json", action="store_true")

    ibr = ibsub.add_parser("reply", help="对一条请求写回决策")
    ibr.add_argument("req_id")
    ibr.add_argument("--action", required=True)
    ibr.add_argument("--confidence", type=float, default=0.8)
    ibr.add_argument("--diagnosis", default="")
    ibr.add_argument("--reason", default="")
    ibr.add_argument("--evidence", action="append", default=[],
                     help="日志原文证据（必须能在 stdout 尾部原样找到），可重复")
    ibr.add_argument("--by", default="session-llm")
    ibr.add_argument("--force", action="store_true",
                     help="覆盖已有答复 / 跳过动作白名单校验")

    ib.set_defaults(func=cmd_inbox)

    t = sub.add_parser("tail", help="读任务日志尾部 + 归一化摘要")
    t.add_argument("job_id")
    t.add_argument("-n", type=int, default=50, help="原始日志尾部行数")
    t.add_argument("--json", action="store_true")
    t.set_defaults(func=cmd_tail)

    d = sub.add_parser("doctor", help="自检：探针可用性、权限、端口、在管任务")
    d.add_argument("--json", action="store_true")
    d.set_defaults(func=cmd_doctor)

    dc = sub.add_parser("discover",
                        help="自动发现 WorkBuddy 直系进程并纳入看护")
    dc.add_argument("--json", action="store_true", help="输出原始扫描结果")
    dc.add_argument("--attach", action="store_true",
                    help="把当前发现的进程登记为只读 job（每次 tick 更新状态）")
    dc.add_argument("--watch", action="store_true",
                    help="常驻：持续发现 + 看护（进程消失自动停止跟踪）")
    dc.add_argument("--interval", type=float, default=15.0,
                    help="--watch 的扫描间隔秒数")
    dc.add_argument("--kind", default="service", choices=["batch", "service", "watch"],
                    help="挂接的 job 语义（默认 service）")
    dc.add_argument("--match", default=None,
                    help="只保留名称/路径含该子串的进程（缩小范围）")
    dc.add_argument("--port", type=int, default=None,
                    help="给所有挂接进程统一探这个端口（可选）")
    dc.add_argument("--health", default=None,
                    help="给所有挂接进程统一探这个健康端点（可选）")
    dc.add_argument("--max-rounds", type=int, default=None,
                    help="--watch 跑 N 轮后退出（测试用）")
    dc.add_argument("--root", default=None,
                    help="根进程名，逗号分隔（默认 WorkBuddy-app.exe）。换平台时指定："
                         "别名 workbuddy/cursor/vscode/zed/windsurf，或直接给"
                         "可执行名（如 Cursor.exe）")
    dc.add_argument("--verbose", action="store_true")
    dc.set_defaults(func=cmd_discover)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
