# -*- coding: utf-8 -*-
"""longwatch.mcp_server —— 零依赖 MCP stdio server。

把 longwatch 内核暴露给任意支持 MCP 的 agent（WorkBuddy / Claude Code / Cursor ...）。

协议实现要点（MCP 2025-06-18，JSON-RPC 2.0 over stdio）：
    - initialize：返回 protocolVersion + capabilities.tools + serverInfo
    - tools/list：返回工具清单（name / description / inputSchema）
    - tools/call：执行工具，返回 content[] + isError

零依赖：不 import mcp / fastmcp，手写 JSON-RPC 消息循环。内核与协议解耦，
方便后续加工具或换 transport。

用法（在 agent 的 MCP 配置里）：
    command: python
    args: ["-m", "longwatch.mcp_server"]
"""

from __future__ import annotations

import json
import os
import sys

from . import act, daemon, discover, rounds, triage, vitals

# MCP 协议常量
PROTOCOL_VERSION = "2025-06-18"
SERVER_NAME = "longwatch"
SERVER_VERSION = "0.1.0"

HOME = "~/.longwatch"


# --------------------------------------------------------------------------- #
# 工具实现
# --------------------------------------------------------------------------- #

def _jobs_dir() -> str:
    return os.path.join(os.path.expanduser(HOME), "jobs")


def _load_status(job_id: str) -> dict | None:
    p = os.path.join(_jobs_dir(), job_id, "status.json")
    if not os.path.isfile(p):
        return None
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def _load_spec(job_id: str) -> dict | None:
    p = os.path.join(_jobs_dir(), job_id, "spec.json")
    if not os.path.isfile(p):
        return None
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def _allowed_actions() -> tuple[str, ...]:
    """从环境变量读白名单；未配置则默认只放行最安全的 restart。

    写侧动作（kill_foreign_listener 尤其危险）必须显式授权，
    防止任意 agent 一上来就能杀进程。
    """
    raw = os.environ.get("LONGWATCH_T1_ALLOW", "restart")
    return tuple(a.strip() for a in raw.split(",") if a.strip())


def tool_job_list(state: str | None = None, kind: str | None = None) -> dict:
    """列出所有任务，可按 state / kind 过滤。

    注意：返回 {"jobs": [...]} 而非裸数组——部分 MCP SDK 对 structuredContent
    为顶层数组时解析异常，包一层对象更稳。
    """
    jobs_dir = _jobs_dir()
    if not os.path.isdir(jobs_dir):
        return {"jobs": []}
    rows = []
    for name in sorted(os.listdir(jobs_dir)):
        st = _load_status(name)
        if st is None:
            continue
        if state and st.get("state") != state:
            continue
        if kind and st.get("kind") != kind:
            continue
        rows.append({
            "job_id": st.get("job_id", name),
            "kind": st.get("kind"),
            "state": st.get("state"),
            "elapsed_ms": st.get("elapsed_ms"),
            "needs_attention": st.get("needs_attention", False),
            "rule": (st.get("verdict") or {}).get("rule"),
        })
    return {"jobs": rows}


def tool_job_status(job_id: str) -> dict:
    """返回单个任务的完整状态。"""
    st = _load_status(job_id)
    if st is None:
        return {"error": f"no such job: {job_id}"}
    return st


def tool_job_events(job_id: str, since_seq: int = 0) -> dict:
    """增量读取任务事件流（since_seq 之后的事件）。

    返回 {"events": [...]} 而非裸数组（同上，包一层对象更稳）。
    """
    p = os.path.join(_jobs_dir(), job_id, "events.jsonl")
    if not os.path.isfile(p):
        return {"events": []}
    out = []
    try:
        with open(p, encoding="utf-8") as f:
            for line in f:
                ev = json.loads(line)
                if ev.get("seq", 0) > since_seq:
                    out.append(ev)
    except (OSError, json.JSONDecodeError):
        pass
    return {"events": out}


def _build_verifier(job_id: str, spec: dict):
    """构造动作后的健康验证器：对 service 用健康端点，对 batch 用产物/存活。

    返回可调用，bool。验证器本身用内核探针，不引入外部依赖。
    """
    kind = spec.get("kind", "batch")
    probes = spec.get("probes", {})

    def verifier() -> bool:
        if kind == "service":
            health_url = probes.get("health_url")
            port = probes.get("port")
            if health_url:
                code = vitals.http_health(health_url)
                if 200 <= code < 400:
                    return True
            if port is not None:
                return bool(vitals.port_listening(int(port)))
            return False
        # batch / watch：进程活着即算通过（产物校验由上层看护循环负责）
        pid = probes.get("pid")
        if pid is None:
            return True
        return bool(vitals.pid_alive(pid))

    return verifier


def tool_job_act(job_id: str, action: str, max_wait: float = 60.0,
                 poll_sec: float = 3.0) -> dict:
    """对任务执行一个写侧动作（restart / rerun_with_mirror / kill_foreign_listener）。

    权限分级：只放行白名单（环境变量 LONGWATCH_T1_ALLOW）内的动作，
    默认仅 restart。kill_foreign_listener 杀的是别的进程，必须显式授权。
    动作执行后必须通过健康验证，否则回滚并升级 T2。
    """
    spec = _load_spec(job_id)
    if spec is None:
        return {"ok": False, "reason": f"no spec for job {job_id!r} "
                                        "(任务须由 longwatch run 挂接，才可写侧操作)"}

    allowed = _allowed_actions()
    if action not in allowed:
        return {
            "ok": False,
            "action": action,
            "reason": f"action {action!r} not allowed. "
                      f"current whitelist: {sorted(allowed)}. "
                      f"Set env LONGWATCH_T1_ALLOW to grant.",
            "allowed_actions": sorted(allowed),
        }

    ctx = {
        "pid": spec.get("probes", {}).get("pid"),
        "argv": spec.get("argv"),
        "cwd": spec.get("cwd"),
        "port_owner_pid": spec.get("probes", {}).get("port_owner_pid"),
        "mirror_index": spec.get("mirror_index"),
    }

    verifier = _build_verifier(job_id, spec)
    result = act.act_with_verify(
        ctx, action, verifier,
        max_wait=max_wait, poll_sec=poll_sec,
        allowed_t1=allowed,
    )
    return result.to_dict()


def tool_job_watch(kind: str, cmd: list[str], port: int | None = None,
                   health: str | None = None, pid: int | None = None,
                   max_restarts: int = 3, interval: float = 5.0,
                   backoff: float = 10.0, allow: str = "restart",
                   job_id: str | None = None,
                   expect_artifact: str | None = None,
                   progress_file: str | None = None) -> dict:
    """启动一个**常驻看护器**（脱离会话、自动复活），看护一个任务。

    这是 watch 的 MCP 暴露：agent 可以要求"帮我盯着这个服务，挂了自动拉起"，
    而不必自己常驻在会话里。看护器以 detached 子进程跑，返回后 agent 即可通过
    job_list / job_status / job_events 持续查询它维护的任务状态。

    参数与 CLI `longwatch watch` 对齐：
        kind: batch / service / watch
        cmd:  要看的命令（argv 列表），自托管模式下必需
        port / health: service 的健康探针（二选一或都给）
        pid:  挂接已有进程；此时 cmd 必须同时提供（用于自动复活）
        max_restarts: 自动重启上限（超过则停止）
        interval: 巡检间隔秒
        backoff: 重启失败退避秒
        allow: 自动执行动作白名单（逗号分隔）
        job_id: 可选，指定任务 ID；缺省由内核生成

    返回 {"ok": true, "pid": 看护器进程 pid, "job_id": ...}。
    """
    if not cmd:
        return {"ok": False, "reason": "watch 需要 cmd（要看的命令），否则无法自动复活"}
    if pid is not None and not cmd:
        return {"ok": False, "reason": "挂接模式（pid）必须同时提供 cmd 用于自动复活"}

    # 组装 watch 子命令。注意：这里**不带 --detach**——spawn_detached 已经
    # 用 detach flags 把子进程脱离会话了，若再传 --detach，cmd_watch 会再次
    # relaunch 一层 detached 孙进程，两层 CREATE_BREAKAWAY_FROM_JOB 叠加会
    # 导致子进程起不来（原 watchdog.py 的实测教训）。
    home = os.path.expanduser(HOME)
    os.makedirs(os.path.join(home, "logs"), exist_ok=True)
    log_path = os.path.join(home, "logs", "watch.log")

    argv = [sys.executable, "-m", "longwatch.cli", "watch",
            "--kind", kind, "--interval", str(interval),
            "--max-restarts", str(max_restarts),
            "--backoff", str(backoff), "--allow", allow]
    if port is not None:
        argv += ["--port", str(port)]
    if health:
        argv += ["--health", health]
    if pid is not None:
        argv += ["--pid", str(pid)]
    if job_id:
        argv += ["--id", job_id]
    if expect_artifact:
        argv += ["--expect-artifact", expect_artifact]
    if progress_file:
        argv += ["--progress-file", progress_file]
    argv += ["--"] + list(cmd)

    try:
        # 用 longwatch 包所在目录作为子进程 cwd，保证 -m longwatch.cli 可解析
        pkg_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        p = daemon.spawn_detached(argv, cwd=pkg_dir, log_path=log_path)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "reason": f"启动看护器失败: {e}"}

    return {
        "ok": True,
        "watchdog_pid": p.pid,
        "note": "看护器已脱离会话常驻，随后可通过 job_list/job_status 查询其维护的任务",
        "cmd": cmd,
    }


def tool_job_logs(job_id: str, lines: int = 50) -> dict:
    """读任务日志尾部 + 归一化摘要（对应 CLI `tail`）。

    返回 {"job_id", "stdout_tail", "stderr_tail", "fingerprints", "log_paths"}；
    fingerprints 是归一化折叠摘要（suppressed/unknown/命名桶），
    stdout_tail/stderr_tail 是原始日志尾部（最多 lines 行）。
    任务不存在时返回 {"error": ...}。
    """
    spec = _load_spec(job_id)
    if spec is None:
        return {"error": f"no such job: {job_id}"}
    return rounds.read_log_tail(os.path.join(_jobs_dir(), job_id), spec, n=lines)


def tool_job_wait(job_id: str, until: str = "finished",
                  timeout: float = 300.0, poll_sec: float = 2.0) -> dict:
    """阻塞等待任务到达指定状态（解决「反馈断点」：启动后拿到确定结果而非盲等）。

    until：目标状态，可逗号分隔多个（如 "finished,failed,stalled"）。
    timeout 秒内轮询 status.json，一旦命中立即返回；超时返回 timed_out。

    返回：
        {"ok": true,  "state": <命中状态>, "elapsed_ms": ...}
        {"ok": false, "timed_out": true, "state": <当前状态>, "until": [...], "elapsed_ms": ...}
        {"ok": false, "reason": "no such job: ..."}
    """
    import time as _time

    targets = {s.strip() for s in until.split(",") if s.strip()}
    if not targets:
        return {"ok": False, "reason": "until 不能为空"}

    start = _time.time()
    while True:
        st = _load_status(job_id)
        if st is None:
            return {"ok": False, "reason": f"no such job: {job_id}"}
        state = st.get("state")
        if state in targets:
            return {
                "ok": True, "state": state,
                "elapsed_ms": int((_time.time() - start) * 1000),
            }
        remaining = timeout - (_time.time() - start)
        if remaining <= 0:
            return {
                "ok": False, "timed_out": True, "state": state,
                "until": sorted(targets),
                "elapsed_ms": int((_time.time() - start) * 1000),
            }
        _time.sleep(min(poll_sec, remaining))


def tool_doctor() -> dict:
    """自检：探针可用性、权限、端口、在管任务数（对应 CLI `doctor`）。

    返回 {"ok", "fail_count", "warn_count", "checks": [{name, ok, detail, level}]}。
    agent 在工具报错或怀疑环境有问题时调用，先确认探针是否可用。
    """
    return vitals.self_check()


def tool_job_discover(match: str | None = None, attach: bool = False,
                      kind: str = "service", port: int | None = None,
                      health: str | None = None, root: str | None = None) -> dict:
    """自动发现 agent 直系进程（扫描 OS 进程树，父链回溯到根进程）。

    与「显式登记」互补：agent 不需要预先知道 pid，就能把宿主直接拉起的
    常驻进程（MCP server / 服务脚本）纳入看护。

    诚实边界：
      - 只能发现「此刻活着」的直系进程；跑完退出的、非宿主起的（如计划任务）
        看不见。
      - 拿不到原始命令行，故 attach 出来的 job 标记 restartable=False（只读观察，
        不可自动复活）；要复活须人工 `longwatch watch --pid=N -- CMD...` 补命令。
      - 根进程名默认 WorkBuddy-app.exe；换平台需给 root（别名 cursor/vscode/zed/
        windsurf，或可执行名）。CLI 型 agent（Claude Code / Codex）根就是 shell，
        本模型不成立，请直接用 job_watch 显式登记。

    参数：
        match:  只保留名称/路径含该子串的进程
        attach: True 则把发现的进程登记成 job（默认 False，只扫描返回，不动）
        root:   根进程名，逗号分隔（默认 WorkBuddy-app.exe）
    返回：
        attach=False -> {"candidates": [...], "roots": [...], "scanned": N}
        attach=True  -> {"attached": [...], "count": N}
    """
    home = os.path.expanduser(HOME)
    probe_extras: dict = {}
    if port is not None:
        probe_extras["port"] = int(port)
    if health:
        probe_extras["health_url"] = health
    extras = probe_extras or None
    roots = discover.resolve_roots(root)

    if attach:
        attached = discover.attach_snapshot(home, kind=kind, match=match,
                                            extra_probes=extras,
                                            root_names=roots)
        return {"attached": attached, "count": len(attached)}

    res = discover.scan(match=match, root_names=roots)
    return {
        "candidates": res["candidates"],
        "roots": res["roots"],
        "scanned": res["scanned"],
    }


# --------------------------------------------------------------------------- #
# 工具注册表（extensible）
# --------------------------------------------------------------------------- #

# name -> (description, inputSchema, handler)
# handler(arguments: dict) -> 任意可 JSON 序列化的结果
TOOLS: dict[str, tuple[str, dict, callable]] = {
    "job_list": (
        "列出所有被看护任务，可按 state / kind 过滤。返回 job_id、kind、state、"
        "elapsed_ms、needs_attention、rule 摘要。",
        {
            "type": "object",
            "properties": {
                "state": {"type": "string",
                          "description": "按状态过滤：starting/healthy/running/"
                                         "finished/failed/stalled/degraded"},
                "kind": {"type": "string",
                         "description": "按类型过滤：batch/service/watch"},
            },
        },
        tool_job_list,
    ),
    "job_status": (
        "返回单个任务的完整状态（探针快照、verdict、needs_attention、exit_code 等）。",
        {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "任务 ID"},
            },
            "required": ["job_id"],
        },
        tool_job_status,
    ),
    "job_events": (
        "增量读取任务的状态迁移事件流。",
        {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "任务 ID"},
                "since_seq": {"type": "integer",
                              "description": "只返回 seq 大于此值的事件", "default": 0},
            },
            "required": ["job_id"],
        },
        tool_job_events,
    ),
    "job_act": (
        "对任务执行写侧动作（restart / rerun_with_mirror / kill_foreign_listener）。"
        "受白名单限制：默认仅 restart；kill_foreign_listener 须通过环境变量 "
        "LONGWATCH_T1_ALLOW 显式授权。动作后必须健康验证通过，否则回滚升级 T2。",
        {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "任务 ID"},
                "action": {"type": "string",
                           "description": "动作名：restart / rerun_with_mirror / "
                                          "kill_foreign_listener"},
                "max_wait": {"type": "number",
                             "description": "验证最长等待秒数", "default": 60.0},
                "poll_sec": {"type": "number",
                             "description": "验证轮询间隔秒数", "default": 3.0},
            },
            "required": ["job_id", "action"],
        },
        tool_job_act,
    ),
    "job_watch": (
        "启动一个脱离会话的常驻看护器，自动盯一个任务：挂了自动重启并验证。"
        "agent 要求「帮我盯着这个服务，挂了自动拉起」时用它；看护器以 detached "
        "子进程常驻，返回后可用 job_list / job_status / job_events 持续查询。"
        "kind=batch/service/watch；cmd 为要看的命令（argv 列表）；service 需给 "
        "port 或 health；挂接已有进程给 pid（同时须给 cmd 用于复活）。",
        {
            "type": "object",
            "properties": {
                "kind": {"type": "string",
                         "description": "任务类型：batch / service / watch",
                         "enum": ["batch", "service", "watch"]},
                "cmd": {"type": "array", "items": {"type": "string"},
                        "description": "要看的命令（argv 列表），如 [\"python\", \"serve_videos.py\", \"8877\"]"},
                "port": {"type": "integer", "description": "service 健康探针：端口"},
                "health": {"type": "string", "description": "service 健康探针：健康端点 URL"},
                "pid": {"type": "integer", "description": "挂接已有进程的 pid（须同时给 cmd）"},
                "max_restarts": {"type": "integer", "description": "自动重启上限", "default": 3},
                "interval": {"type": "number", "description": "巡检间隔秒", "default": 5.0},
                "backoff": {"type": "number", "description": "重启失败退避秒", "default": 10.0},
                "allow": {"type": "string", "description": "自动执行动作白名单（逗号分隔）", "default": "restart"},
                "job_id": {"type": "string", "description": "可选，指定任务 ID"},
                "expect_artifact": {"type": "string", "description": "期望产物 glob（batch：跑完至少匹配 1 个，否则判 artifact_missing）"},
                "progress_file": {"type": "string", "description": "进度文件路径（watch：mtime 停滞超过 stall 则判 stalled）"},
            },
            "required": ["kind", "cmd"],
        },
        tool_job_watch,
    ),
    "job_logs": (
        "读任务日志尾部 + 归一化摘要（对应 CLI tail）。返回 stdout/stderr 原始尾部 "
        "与 fingerprints 归一化折叠摘要。",
        {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "任务 ID"},
                "lines": {"type": "integer",
                          "description": "原始日志尾部行数", "default": 50},
            },
            "required": ["job_id"],
        },
        tool_job_logs,
    ),
    "job_wait": (
        "阻塞等待任务到达指定状态（解决「反馈断点」）。agent 启动任务后用它拿确定 "
        "结果而非盲等。until 为目标状态（可逗号分隔多个），timeout 秒内轮询。",
        {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "任务 ID"},
                "until": {"type": "string",
                          "description": "目标状态，可逗号分隔多个，如 "
                                         "finished,failed,stalled",
                          "default": "finished"},
                "timeout": {"type": "number",
                            "description": "最长等待秒数", "default": 300.0},
                "poll_sec": {"type": "number",
                             "description": "轮询间隔秒数", "default": 2.0},
            },
            "required": ["job_id"],
        },
        tool_job_wait,
    ),
    "doctor": (
        "自检：探针可用性、权限、端口、在管任务数（对应 CLI doctor）。工具报错或 "
        "怀疑环境有问题时调用，先确认探针是否可用。",
        {
            "type": "object",
            "properties": {},
        },
        tool_doctor,
    ),
    "job_discover": (
        "自动发现 agent 直系进程（扫描进程树，父链回溯到根进程），已排除 shell "
        "命令链与执行基础设施。默认只扫描返回候选清单；attach=true 时把发现的进程"
        "登记成只读 job（restartable=False，不可自动复活）。根进程默认 "
        "WorkBuddy-app.exe，换平台用 root 指定（别名 cursor/vscode/zed/windsurf 或"
        "可执行名如 Cursor.exe）。CLI 型 agent（Claude Code/Codex）根就是 shell，"
        "本模型不成立，请用 job_watch 显式登记。",
        {
            "type": "object",
            "properties": {
                "match": {"type": "string",
                          "description": "只保留名称/路径含该子串的进程"},
                "attach": {"type": "boolean",
                           "description": "是否登记为 job（默认 false，只扫描）",
                           "default": False},
                "kind": {"type": "string",
                         "description": "挂接 job 的语义（默认 service）",
                         "enum": ["batch", "service", "watch"], "default": "service"},
                "port": {"type": "integer",
                         "description": "给挂接进程统一探的端口（可选）"},
                "health": {"type": "string",
                           "description": "给挂接进程统一探的健康端点（可选）"},
                "root": {"type": "string",
                         "description": "根进程名，逗号分隔（默认 WorkBuddy-app.exe）；"
                                        "支持别名 cursor/vscode/zed/windsurf"},
            },
        },
        tool_job_discover,
    ),
}


# --------------------------------------------------------------------------- #
# JSON-RPC / MCP 消息循环
# --------------------------------------------------------------------------- #

def _tools_list_result() -> list[dict]:
    out = []
    for name, (desc, schema, _) in TOOLS.items():
        out.append({"name": name, "description": desc, "inputSchema": schema})
    return out


def _handle(method: str, params: dict) -> dict:
    """处理请求方法，返回 result 字典；未知方法抛异常。"""
    if method == "initialize":
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        }
    if method == "tools/list":
        return {"tools": _tools_list_result()}
    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments", {})
        if name not in TOOLS:
            raise KeyError(f"unknown tool: {name}")
        _, _, handler = TOOLS[name]
        result = handler(**arguments) if isinstance(arguments, dict) else handler(arguments)
        # 结果序列化为文本，同时保留结构化内容
        text = json.dumps(result, ensure_ascii=False, indent=2)
        return {
            "content": [{"type": "text", "text": text}],
            "structuredContent": result,
            "isError": False,
        }
    if method == "ping":
        return {}
    raise KeyError(f"unsupported method: {method}")


def serve(instream=None, outstream=None) -> int:
    """主循环：读 stdin 逐行，处理 JSON-RPC 请求，写 stdout。

    返回进程退出码（0 正常）。
    """
    fin = instream or sys.stdin
    fout = outstream or sys.stdout

    for line in fin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue

        # 通知（无 id）→ 不响应
        if "id" not in msg:
            continue

        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params", {})

        resp = {"jsonrpc": "2.0", "id": req_id}
        try:
            resp["result"] = _handle(method, params)
        except KeyError as e:
            resp["error"] = {"code": -32602, "message": str(e)}
        except Exception as e:  # noqa: BLE001
            resp["error"] = {"code": -32603, "message": f"internal error: {e}"}

        fout.write(json.dumps(resp, ensure_ascii=False) + "\n")
        fout.flush()

    return 0


def main(argv: list[str] | None = None) -> int:
    # 启动 MCP 的同时顺带拉起实时看护报告（HTML）：默认 127.0.0.1:18987。
    # 端口已有人在听则复用；否则用带 psutil 的系统 Python 起独立子进程
    # （MCP 自己跑在 vendor python 里没 psutil）。LONGWATCH_NO_REPORT=1 可关。
    # 报告服务只写文件日志，绝不碰 stdout（stdio MCP 协议独占）。
    report_info = None
    try:
        from . import report as _report
        report_info = _report.ensure_report_server()
    except Exception:  # noqa: BLE001
        report_info = None
    try:
        return serve()
    finally:
        if report_info is not None:
            try:
                _report.stop_report_server(report_info)
            except Exception:  # noqa: BLE001
                pass


if __name__ == "__main__":
    sys.exit(main())
