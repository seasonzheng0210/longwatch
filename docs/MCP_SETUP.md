# longwatch MCP 接入说明

把 longwatch 内核通过 MCP 暴露给任意 agent，即可让 agent 查询被看护的后台长任务状态。

## 配置（写入 agent 的 MCP 配置）

零依赖，直接用 Python 标准库跑，无需安装任何包：

```json
{
  "mcpServers": {
    "longwatch": {
      "command": "python",
      "args": ["-m", "longwatch.mcp_server"],
      "env": {
        "PYTHONPATH": "<本仓库根目录>"
      }
    }
  }
}
```

> 说明：`PYTHONPATH` 指向 longwatch 包所在的父目录（本项目根目录）。
> 若已 `pip install -e .` 或把 longwatch 放到 site-packages，则不需要 PYTHONPATH。

WorkBuddy 里的写法：在「连接器 / MCP」处新建自定义 MCP，command 填 `python`，
args 填 `["-m", "longwatch.mcp_server"]`。

## 暴露的工具

| 工具 | 参数 | 返回 |
|---|---|---|
| `job_list` | `state?`, `kind?` | 对象 `{"jobs":[...]}`（job_id/kind/state/elapsed/needs_attention/rule） |
| `job_status` | `job_id` | 单个任务完整状态（probes + verdict + exit_code） |
| `job_events` | `job_id`, `since_seq?` | 对象 `{"events":[...]}`（状态迁移事件，增量） |
| `job_act` | `job_id`, `action`, `max_wait?`, `poll_sec?` | 执行写侧动作（restart / rerun_with_mirror / kill_foreign_listener） |
| `job_watch` | `kind`, `cmd`, `port?`, `health?`, `pid?`, `max_restarts?`, `interval?`, `backoff?`, `allow?`, `job_id?` | 启动一个脱离会话的常驻看护器（挂了自动重启） |
| `job_discover` | `match?`, `attach?`, `kind?`, `port?`, `health?`, `root?` | 自动发现宿主直系进程；`root` 换平台（默认 `WorkBuddy-app.exe`）；`attach=true` 登记为只读 job |
| `job_logs` | `job_id`, `lines?` | 日志尾部 + 归一化摘要 |
| `job_wait` | `job_id`, `until?`, `timeout?` | 阻塞等待终态（解决「反馈断点」） |
| `doctor` | — | 自检探针/权限/端口/在管任务数 |

> **跨 SDK 兼容硬约束**：MCP 工具的 `structuredContent` 必须返回**对象**，不能是顶层数组。
> `job_list`/`job_events` 若直接返回裸数组，会触发部分 SDK（如 WorkBuddy）报 -32603
> Private Executor 错误。因此统一包一层：`{"jobs":[...]}`、`{"events":[...]}`。

## 写侧动作的权限分级

`job_act` 默认**只放行 `restart`**。杀进程类动作（`kill_foreign_listener`）必须
通过环境变量显式授权，防止任意 agent 一上来就能杀你的进程：

```json
{
  "mcpServers": {
    "longwatch": {
      "command": "python",
      "args": ["-m", "longwatch.mcp_server"],
      "env": {
        "PYTHONPATH": "<本仓库根目录>",
        "LONGWATCH_T1_ALLOW": "restart,rerun_with_mirror"
      }
    }
  }
}
```

- 想放开 `kill_foreign_listener`，把它加进 `LONGWATCH_T1_ALLOW`（逗号分隔）。
- 所有写侧动作执行后必须**健康验证通过**（service 验 health 端点，batch 验 pid 存活），
  否则回滚并升级 T2，不会静默带病运行。
- 写侧动作要求任务由 `longwatch run` 挂接过（有 `spec.json` 记录 argv/cwd），
  否则拒绝执行。

## 典型 agent 用法

```
用户：后台那个视频服务还活着吗？
agent → tools/call job_list → 看到 state=healthy, rule=service.health_ok
agent → tools/call job_status(service-xxx) → 看 probes.http_status=200
回复：活着，健康端点 200，无异常。
```

```
用户：帮我盯着这个服务，挂了自动拉起。
agent → tools/call job_watch(kind="service", cmd=["python","serve_videos.py","8877"], port=8877)
        → 返回 watchdog_pid，看护器已脱离会话常驻
agent → 之后可用 job_list / job_status / job_events 持续查询
```

```
用户：有没有任务出问题了？
agent → tools/call job_list → 过滤 needs_attention=true 或 state ∈ {failed, stalled, degraded}
```

## 自动发现（job_discover）

与「显式登记」互补：agent 不必预先知道 pid，就能把宿主直接拉起的常驻进程
（MCP server / 服务脚本）纳入看护。

```
用户：现在都拉着哪些常驻进程？
agent → tools/call job_discover() → 返回 {"candidates":[...], "roots":[...], "scanned":N}
agent → tools/call job_discover(match="python", attach=true) → 登记为只读 job

用户：把发现的 python 进程都盯起来
agent → tools/call job_discover(match="python", attach=true) → {"attached":[...], "count":N}
```

判据与边界：
- 父链回溯到**根进程**才算直系；根默认 `WorkBuddy-app.exe`，换平台传 `root`
  （别名 `workbuddy`/`cursor`/`vscode`/`zed`/`windsurf`，或直接给可执行名）。
- **父链出现过 `bash/cmd/powershell` 的一律剔除**（那是 agent 跑一条命令的一次性
  进程链），`conhost`/`sandbox-cli` 等基础设施也排除。
- 只见「活着的直系进程」：跑完退出的、非宿主起的（如计划任务拉起的服务）看不见。
- 拿不到原始命令行 → attach 出的 job 一律 `restartable=False`，只读观察、不可自动复活；
  要复活须人工 `longwatch watch --pid=N -- CMD...` 补命令。

### 换到别的 agent 平台：哪些自动、哪些不自动

| 层 | 换平台要不要改 | 说明 |
|---|---|---|
| MCP 接入 / 9 个工具 | 不用改 | 配好 MCP server 就有，与平台无关 |
| 显式登记（run/watch/job_watch/job_wait） | 不用改 | longwatch 自己 spawn 进程，不依赖宿主 |
| 自动发现（job_discover） | **要传 `root`** | 根进程名随宿主变；CLI 型 agent 根本不适用 |
| agent 主动调用工具 | 要各平台自己配 | 见下 |

按宿主形态分三类：

| 宿主形态 | 例子 | 根进程 | discover |
|---|---|---|---|
| Electron 桌面型 | WorkBuddy、Cursor、Zed | `WorkBuddy-app.exe` / `Cursor.exe` / `zed.exe` | ✅ 适用 |
| 编辑器扩展型 | Cline / Roo（VS Code 内） | `Code.exe` | ⚠️ 可用但粒度粗，编辑器自身进程也会进来，建议配 `match` |
| CLI 型 | Claude Code、Codex | 用户 shell / `node` | ❌ 不适用（根就是 shell，`has_shell_ancestor` 会让候选恒为空），改用 `job_watch` 显式登记 |

「agent 会不会主动调用」是另一个维度，各平台能力不同：

- **MCP 原生 + 自主决策**（WorkBuddy / Cursor / Cline）：靠工具描述引导 agent 自觉调用，属半自动。
- **有 hook 的平台**（Claude Code 的 `PostToolUse`）：可把 Bash 命令自动包一层
  `longwatch run --pid=... --detach`，做到真自动。
- **无 hook**：只能在 `AGENTS.md` / `CLAUDE.md` 里写规则约束，或包一层 wrapper。
- **唤醒机制不通用**：`job_wait` 只在同步调用期间有效；会话结束后无法被事件唤醒，
  跨会话通知得靠 `job_list` 拉取或平台自带的通知能力。

## 看护器与自动复活（job_watch / watch --detach）

- `job_watch` 与 CLI 的 `longwatch watch --detach` 等价：起一个**脱离会话常驻**的
  看护进程，循环巡检；任务判 `failed` / `degraded` 时自动按 spec.argv 重启并验证，
  直到恢复 healthy 或达到 `max_restarts` 上限。
- 脱离会话依赖跨平台实现（`longwatch/daemon.py`）：
  - Windows：`DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB | CREATE_NO_WINDOW`
  - POSIX：`start_new_session`
  - **注意**：看护器已 detach 后，内部重启任务用 `daemon.spawn_child()`（带
    breakaway + 降级重试），**不嵌套 detach**（两层 CREATE_BREAKAWAY_FROM_JOB 会导致
    子进程起不来，原 watchdog.py 实测教训）。
- **从受管 Job 拉起的 PermissionError（WinError 5）**：当看护器自身仍处在一个未设置
  `JOB_OBJECT_LIMIT_BREAKAWAY_OK` 的 Job 对象里（典型：从 WorkBuddy MCP 受管进程拉起），
  其 spawn 业务进程时再请求 `CREATE_BREAKAWAY_FROM_JOB` 会被 Windows 拒绝访问。`spawn_child()`
  会捕获 `PermissionError` 并降级为仅 `CREATE_NO_WINDOW` 重试，保证业务进程能起来
  （接受可能被 Job 回收的风险，交由 watchdog 自动复活兜底）。
- 挂接已有进程（`pid`）时**必须同时给 `cmd`**，否则服务挂了无法自动复活。
- CLI 的 `longwatch watch` 支持 `--detach`（脱离会话常驻）和 `--verbose`
  （逐轮打印 state/rule/confidence）；`job_watch` 与 `watch --detach` 等价。

## 协议实现

手写 MCP（2025-06-18）JSON-RPC 2.0 over stdio，实现：
- `initialize`（返回 protocolVersion + capabilities.tools + serverInfo）
- `tools/list`（返回工具清单）
- `tools/call`（执行工具，返回 content[] + structuredContent + isError）
- `ping`

不依赖 `mcp` / `fastmcp` SDK，与内核同为零依赖。扩展新工具只需往
`longwatch/mcp_server.py` 的 `TOOLS` 字典加一条 `(description, inputSchema, handler)`。
