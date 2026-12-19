# longwatch

> 面向 AI Agent 的后台长任务健康看护内核：把「会结束的进程」重新建模为 **Batch / Service / Watch** 三种语义，用多信号探针 + 日志指纹归一化 + 自动复活，替代单一的 `exitCode` 判据。

纯 Python 标准库实现，零第三方依赖（`psutil` 为可选增强），Windows / Linux / macOS 通用。通过 **MCP** 暴露给任意 agent，另附**零配置的端口自动发现看护**与**实时 HTML 报告页**。

![tests](https://img.shields.io/badge/tests-178%20passed%20%2B%201%20skipped-brightgreen) ![python](https://img.shields.io/badge/python-3.10%2B-blue) ![license](https://img.shields.io/badge/license-MIT-green)

---

> 🤖 **如果你是 AI agent**，用户让你读这份 README 或「帮我装一下 / 接进你的连接器」：直接跳到 [给 AI Agent 的接入指令](#给-ai-agent-的接入指令agent-读到本节请照做)，照做即可。

## 解决什么问题

实测 20 次后台任务事件中 **18 次误报（误报率 90%）**：服务明明已启动、HTTP 200 全程可用，却因为 `exitCode=1` 被判 failed。根因不是「缺 AI 分析」，而是**判据维度选错**：

| 根因 | 表现 | 解法 |
|---|---|---|
| 判据维度错 | 把常驻服务当一次性任务，用 exitCode 当健康度 | 三语义建模 + 多信号探针 |
| 日志未归一 | 30KB stderr 里 99% 是无害 traceback，原样丢给模型 | 指纹归一化，30KB → 200B |
| 反馈断点 | 转后台后只有 taskId，无心跳，只能盲等 | `job_wait` + 事件流唤醒 |

## 核心抽象：三种 Job 语义

同一个 `exitCode=1`，在不同语义下含义完全不同：

| | **Batch** | **Service** | **Watch** |
|---|---|---|---|
| 典型任务 | `pip install` / `npm build` / 训练脚本 | dev server / 数据库 / 反向代理 | 训练 epoch / 爬虫 / 批量转码 |
| 终止语义 | 有明确完成态 | **无完成态**，只有可用/不可用 | 有进度，无固定终点 |
| 主判据 | exitCode + 产物完整性 | 端口 / 端点健康 | 进度增量 |
| exitCode 意义 | 核心 | **几乎无意义** | 弱 |
| 关键风险 | 静默失败（exit 0 但产物缺） | 假死（进程在，端口不通） | 静默停滞 |

> `kind` 必须在启动时**显式声明**，不猜测。

## 架构

```
L3 判定 triage       规则引擎 → 未知才调 LLM（带证据）    ← 最贵，最少用
L2 归一 fingerprint  日志指纹化：30KB → 200B              ← 零 LLM
L1 采集 vitals       存活 / 活性 / 端口 / 业务 / 产物 探针 ← 零 LLM
```

**原则：越往下越确定，越往上越贵。** 每轮巡检产出带 `verdict.rule` 的判定，状态迁移写入 `events.jsonl`（append-only）+ `status.json`（原子覆写），一切可审计。

---

## 给 AI Agent 的接入指令（Agent 读到本节请照做）

> 本节是写给 **AI agent** 的操作手册，不是给人读的。如果你是被用户要求「把这个工具装进你的连接器 / 接进你这里」的 agent，按下面步骤执行：每一步**先读现状再改**，最后必须给用户一段用法说明。

### 第 0 步：先确认现状

1. **确认 Python ≥ 3.10**：`python --version`（不满足时找 `py -3` 或系统 Python 的绝对路径）。**记下这个解释器的绝对路径**，写连接器要用。
2. **确认代码位置**：用户已 clone 时，取其**仓库根目录**绝对路径为 `<REPO>`；没有就先问用户放哪里再 `git clone`，不要擅自 clone 到随机目录。
3. **检查是否已接入**：读本平台 MCP 配置（位置见第 1 步表格）。若 `mcpServers.longwatch` 已存在且指向 `<REPO>`，直接跳到第 3 步验证。
4. **判断平台是否支持 MCP**：不支持 MCP 的平台（纯 CLI 型 agent）直接走第 3 步的 CLI 兜底，并在回复里告诉用户「没有连接器，用命令行也能用」。

### 第 1 步：写进本平台的连接器（MCP）

**通用配置块**（所有支持 `mcpServers` JSON 的平台一致；`<REPO>` 是仓库根目录绝对路径，即包含 `longwatch/` 子目录的那一层，**不是** `longwatch/` 本身；`command` 用第 0 步记下的 python 绝对路径）：

```json
{
  "mcpServers": {
    "longwatch": {
      "command": "<python 绝对路径>",
      "args": ["-m", "longwatch.mcp_server"],
      "env": { "PYTHONPATH": "<REPO>" }
    }
  }
}
```

| 平台 | 配置位置 / 写法 |
|---|---|
| **WorkBuddy** | `~/.workbuddy/mcp.json` 的 `mcpServers`。写完后**提醒用户**到「连接器管理」页对新条目点「信任」，否则不生效 |
| **Claude Code** | `claude mcp add longwatch -e PYTHONPATH=<REPO> -- <python> -m longwatch.mcp_server`，或改 `~/.claude.json` 里的 `mcpServers` |
| **Cursor** | `~/.cursor/mcp.json` |
| **Cline / Roo**（VS Code 扩展） | 扩展的 `cline_mcp_settings.json`（VS Code globalStorage 下），JSON 同上 |
| **Zed** | `~/.config/zed/settings.json` 的 `context_servers`；字段结构不同（`command` 是 `{path, args, env}` 对象），以官方文档为准 |
| **Codex CLI** | `~/.codex/config.toml` 追加：`[mcp_servers.longwatch]` + `command = "<python>"` + `args = ["-m", "longwatch.mcp_server"]` + `env = { PYTHONPATH = "<REPO>" }` |
| **其他支持 MCP 的平台** | 找它的 MCP servers / 连接器配置文件，按通用配置块合并 |

**写入硬规则**：
- **先读后合，禁止覆盖**：保留 `mcpServers` 里已有条目，只增改 `longwatch` 这一条。
- 改前备份原文件（同目录 `*.bak`）；JSON 写完用 `python -m json.tool <file>` 校验合法性，TOML 不要破坏已有段落。
- Windows 路径用正斜杠（`C:/...`）或转义反斜杠。
- **除非用户明确要求，不要加 `LONGWATCH_T1_ALLOW`** 放开 `kill_foreign_listener`（默认只放行 `restart`）。

### 第 2 步：装自动看护（可选，需先征得用户同意）

端口自动发现 + 挂了自动重启 + 常驻报告页，依赖每 5 分钟一次的保活定时器。这是**系统级改动**，先告诉用户会注册什么再执行：

```bash
cd <REPO>
python install.py            # 注册定时任务并立即拉起 autopilot 与报告页
python install.py --dry-run  # 只预览，不改系统
python install.py --uninstall
```

用户只要 MCP 工具、不要定时任务时，跳过本步，并在第 4 步明确告知：报告页与自动重启不会自启。

### 第 3 步：重载并验证（不通过不算装好）

1. 提醒用户重载 / 重启本平台的 MCP 连接器（多数平台不热加载）。
2. 调 `doctor`：确认探针 / 权限 / 端口 / 在管任务自检正常返回。
3. 调 `job_list`：返回 `{"jobs":[...]}`（空列表也算协议链路通）即接入成功。
4. 桌面型宿主（WorkBuddy / Cursor / Zed）可再调 `job_discover` 看能否发现直系常驻进程；CLI 型宿主返回空属正常，改用 `job_watch` 显式登记。
5. 失败排查顺序：工具返回的 `isError` 文本 → python 路径是否存在 → `PYTHONPATH` 是否误写成 `longwatch/` → JSON 是否合法 → 连接器是否已重载。
6. **不支持 MCP 的平台兜底**：用 CLI（`python -m longwatch.cli`，或 `pip install -e .` 后的 `longwatch` 命令），把第 4 步里的常用命令直接告诉用户。

### 第 4 步：装完必须告诉用户怎么用

用用户能懂的话回复，至少覆盖以下内容（本机为例，端口换成实际值）：

- **实时看板**：浏览器打开 <http://127.0.0.1:18987/>，能看到被看护的端口、对应进程、已运行时长、所属会话和任务简介。端口冲突时用环境变量 `LONGWATCH_REPORT_PORT=<其他端口>` 改；`LONGWATCH_NO_REPORT=1` 关闭。
- **直接用自然语言指挥 agent**：
  - 「后台有哪些长任务？」→ `job_list`；「xxx 还活着吗 / 出什么问题了」→ `job_status`、`job_logs`、`job_events`；
  - 「帮我盯着这个服务，挂了自动拉起」→ `job_watch(kind="service", cmd=[...], port=..., health=...)`；
  - 「等它跑完再告诉我」→ `job_wait`；「重启一下」→ `job_act(job_id, action="restart")`（重启后自动做健康验证）。
- **想让 longwatch 托管启动自己的任务**：`longwatch run --kind=service --health=http://127.0.0.1:<port>/ -- <命令>`；批处理用 `--kind=batch --expect-artifact="dist/**"`；长跑进度型用 `--kind=watch --progress-file=metrics.jsonl --stall=900`。
- **权限边界**：写侧动作默认只放行 `restart`；杀进程类动作默认关闭，需在 MCP 的 `env` 里用 `LONGWATCH_T1_ALLOW` 显式授权。
- **如果跳过了第 2 步**：告知用户报告页和自动重启需要时再跑 `python install.py`，或临时用 `python -m longwatch.autopilot` / `python -m longwatch.report` 手动启动。

### 第 5 步：不要做的事

- 不要把凭据 / token 写进配置文件示例、对话或命令行参数。
- 不要把报告端口暴露到公网（只监听 `127.0.0.1` 且无鉴权）。
- 不要擅自扩大安装范围（顺手装无关依赖、不询问就注册开机自启）。
- 没有第 3 步的真实工具返回作证据，不要对用户说「已装好」。

## 安装

前置：Python ≥ 3.10。Windows 上建议 `pip install psutil`（自动发现与报告需要它读完整命令行；缺失时降级 netstat，只能观察不能自动重启）。

```bash
# 1. 取代码
git clone <repo-url> longwatch && cd longwatch

# 2. 一键注册保活（Windows 计划任务 / Linux systemd user timer / macOS launchd，每 5 分钟）
python install.py

# 3. （可选）装成可导入包，拿到 longwatch / longwatch-mcp 命令
pip install -e .
```

`install.py` 做的事：生成保活入口（Windows 为 `~/.longwatch/keepalive.bat`，GBK+CRLF）→ 注册每 5 分钟执行一次的定时任务 → 立即触发一次，拉起 `autopilot` 与实时报告。

- 只注册、不立即启动：`python install.py --no-start`
- 预览将执行的命令：`python install.py --dry-run`
- 卸载自启（保留 `~/.longwatch` 历史数据）：`python install.py --uninstall`

## 接入 MCP（9 个工具）

写入任意支持 MCP 的 agent（WorkBuddy / Claude Code / Cursor / Cline / Zed / Codex）的配置即可，零代码接入：

```json
{
  "mcpServers": {
    "longwatch": {
      "command": "python",
      "args": ["-m", "longwatch.mcp_server"],
      "env": { "PYTHONPATH": "<本仓库根目录>" }
    }
  }
}
```

| 工具 | 说明 |
|---|---|
| `job_list` | 任务摘要（按 state / kind 过滤） |
| `job_status` | 单任务完整状态（probes + verdict + exit_code） |
| `job_logs` | 日志尾部 + 归一化摘要 |
| `job_events` | 增量事件流 |
| `job_act` | 写侧动作（`restart` 默认放行；其余需 `LONGWATCH_T1_ALLOW` 显式授权） |
| `job_wait` | 阻塞等待终态（解决反馈断点） |
| `job_watch` | 起脱离会话的常驻看护器（挂了自动复活） |
| `job_discover` | 发现宿主直系的常驻进程（`root` 可换平台，可选登记） |
| `doctor` | 自检探针 / 权限 / 端口 / 在管任务 |

**启动 MCP 时自动拉起实时报告页：<http://127.0.0.1:18987/>** —— 展示本机被看护的每个端口、所属进程、已运行时长、关联的会话任务与任务简介，每 2 秒局部刷新。端口可用 `LONGWATCH_REPORT_PORT` 修改；`LONGWATCH_NO_REPORT=1` 关闭。

详细参数与权限分级见 [`docs/MCP_SETUP.md`](docs/MCP_SETUP.md)。

## 快速开始（CLI）

> 下文用 `longwatch` 命令；没执行 `pip install -e .` 时用 `python -m longwatch.cli` 代替。

```bash
# 启动并看护
longwatch run --kind=service --health=http://127.0.0.1:8877/ -- python serve_videos.py 8877
longwatch run --kind=batch --expect-artifact="dist/**" -- npm run build
longwatch run --kind=watch --progress-file=metrics.jsonl --stall=900 -- python train.py

# 常驻看护（不带 --detach，交给外部保活）
longwatch watch --kind=service --health=URL --verbose -- CMD...

# 查询 / 动作 / 维护
longwatch status [job_id] [--json]
longwatch events <job_id> --since=12
longwatch tail   <job_id> -n 50
longwatch act    <job_id> --action=restart
longwatch explain <job_id>
longwatch doctor
longwatch discover [--root cursor] [--attach]
longwatch inbox wait|list|show|reply     # 会话内 LLM 干预信箱
longwatch prune
```

## 让 LLM 参与干预（`--llm-url`）

规则判 `stalled` / `failed` / `timeout` 时，除了自动重启，还可以把任务现场压成一条「指令」发给任意 OpenAI 兼容端点（本地 llama-server / vLLM / 云端都行），由 LLM 返回 JSON 决策：

```bash
longwatch watch --kind=watch --stall=12 \
  --llm-url=http://127.0.0.1:8080/v1 --llm-timeout=120 --llm-max-waits=2 \
  -- python train.py
```

- **指令内容**：job 元信息 + 探针快照 + 阈值 + 重启额度 + 命令 + 白名单 + stdout 尾部 12 行（~1KB）。`prompt` / `response` 原文落盘在 `~/.longwatch/jobs/<id>/llm/`，事件流写 `type=llm.intervene, by=llm`。
- **输出约束**：`action` 必须 ∈ 白名单 ∪ {`wait`, `abort`}；`evidence` 非空时必须能在 stdout 尾部原样匹配。任一不满足 → **降级**，回落规则策略。
- **语义**：`wait` 继续观察，最多容忍 `--llm-max-waits`（默认 2）轮后按平台默认策略兜底；`abort` 停止看护转人工。
- **平台边界**：重试上限与退避仍由 `--max-restarts` / `--backoff` 决定，不由 LLM 决定；动作后必须过验证才算成功。

### 总时长超时（`--timeout-sec`）

`stalled` 管的是「没输出」，`--timeout-sec` 管的是「跑太久」：任务从启动起运行超过该秒数仍未退出，即判 `state=timeout, rule=watch.timeout`（`batch` 为 `batch.timeout`），优先级高于 `stalled`；已正常/异常退出则不判超时。

```bash
longwatch watch --kind=watch --timeout-sec=20 --stall=600 \
  --llm-inbox --llm-timeout=600 -- python task.py
```

- **指令**：现场里额外带 `[ELAPSED] 20.8s` 与 `[THRESHOLDS].timeout_sec`，LLM 可据「还剩多少」判断。
- **动作语义**：`wait` = 把时长预算再延长一个等长 `timeout_sec` 窗口（每个 job 最多 `--llm-max-waits` 次，回写 `spec.json`），`restart` = 重启并**重新计时**，`abort` = 停止看护转人工；不配 `--llm-url/--llm-inbox` 时超时按普通 `needs_attention` 走自动 `restart` 兜底。
- **不启用**：不传 `--timeout-sec`（默认 0）即保持原行为——只按 `stalled`/`failed` 判。

### 会话内云端 LLM 干预（`--llm-inbox`，人直接看得见）

不想另起本地模型时，让**当前会话里的 agent（云端 LLM）**来决策——它读请求、给判断、落答复，整个过程就发生在对话里：

```bash
# 终端 A：看护任务，异常时把「指令」落到信箱并等答复（最多等 --llm-timeout 秒）
longwatch watch --kind=watch --stall=12 --llm-inbox --llm-timeout=600 -- python task.py

# 会话里（agent 的后台等待任务）：阻塞到信箱出现待处置请求，输出请求全文
longwatch inbox wait --timeout 900
# → 读现场后写回决策（action ∈ 白名单 ∪ {wait, abort}；evidence 须在 stdout 尾部原样可查）
longwatch inbox reply <req_id> --action restart --confidence 0.9 \
  --diagnosis "卡在第 5/9 段" --reason "进程活着但无活性信号" \
  --evidence "开始第 5/9 段渲染 ..."
```

- **信箱**：`~/.longwatch/inbox/`，`<req_id>.req.json`（请求，含现场指令全文）与 `<req_id>.resp.json`（答复）。`longwatch inbox list` / `show <req_id>` 查看。
- **超时兜底**：`--llm-timeout` 内没人答复 → 记为降级 → 回落规则策略（`restart`）。不会因为没人理就放着不管。
- **同一套核验**：答复照样走 `parse_decision`（动作白名单 + 证据在 stdout 尾部原样匹配），不合格降级。
- **审计**：与 `--llm-url` 相同——`jobs/<id>/llm/*-prompt.txt|response.txt` + 事件流 `type=llm.intervene, provider=inbox`。

## 自动看护：零配置、不写死端口

`longwatch.autopilot` 每 5 秒扫描本机 TCP LISTENING 端口并自动接管**属于任务的服务**：

1. **判定**（任一命中）：
   - `cmdline / exe / cwd` 指向 `~/.workbuddy`；
   - `exe` 或 `cwd` 位于某个会话的工作目录下（取自 `workbuddy.db` 的 `sessions.cwd`，60s 缓存）；
   - **解释器**（python / node / deno / bun / ruby / php）跑的脚本服务，且父链能回溯到宿主根进程（如 `WorkBuddy-app.exe`，经 bash 也算）。
2. **排除**：`Program Files` / `Windows` / `ProgramData` 下的第三方程序（QQLive、浏览器、aria2c 等即便父链经过宿主也不认）、下载器（`aria2c` / `aria2/launcher.py` / qBittorrent / Transmission，按进程名、exe、argv0 或命令行标记判定）、宿主内置扩展与基础设施、longwatch 自身、已被 `guard.json` 或存活看护器覆盖的端口。**已在管条目每轮复核，不合格的退场——只放弃看护，不杀进程。**
3. **接管**：每个监听端口对应一个 job `wb-<port>`（同一进程多个端口只接管最小端口），记录完整 `argv` 以便重启；状态照常写入 `~/.longwatch/jobs/`，MCP 可见。
4. **自愈**：进程死 / 端口不通 → kill 旧实例 → 等端口释放 → 按 `argv` 重启 → 验证新 pid 存活且端口属于它；`exit 0`（主动结束）或重启达上限（默认 3 次）→ **退场**归档到 `retired_jobs/`。
5. **无端口长任务也纳入**（剪辑 / 转码 / 批处理脚本）：会话 cwd 下存活超过 20 秒、**没有监听端口**的「解释器 + 可重放脚本参数」或 `ffmpeg` 进程 → 接管为 `wb-np-<pid>`，只做 pid 存活观察（存活即 `healthy`，退出即退场，**不自动重启**，避免重跑剪辑重复产出）；报告页以「无端口」列示。平台内置 MCP / 助手（`mcp_server`、`xhs_rag.cli mcp`、browser-mcp、sheetagent 等）、`python -` stdin 内联脚本、shell 包装、有监听子孙的调度进程不纳入；`--no-tasks` 可关闭，`--task-min-age` 调整门槛。

`keepalive`（由安装器注册的定时任务每 5 分钟触发）同时负责：读取可选的 `~/.longwatch/guard.json`、确保 autopilot 存活（`~/.longwatch/autopilot.pid`，已活着不重复拉起）、确保报告端口在听。

**默认零配置**：`~/.longwatch/guard.json` 留 `[]`（或不存在）即可。只有自动发现认不出来的服务（例如父链已断、路径又不在 `~/.workbuddy` 的外部程序）才需要写一条兜底：

```json
[{
  "job_id": "serve-videos",
  "kind": "service",
  "port": 8877,
  "health": "http://127.0.0.1:8877/",
  "cmd": ["python", "serve_videos.py", "8877"],
  "cwd": "D:/work/videos",
  "interval": 5
}]
```

```bash
python -m longwatch.autopilot --once --json   # 只跑一轮，看当前会接管谁
python -m longwatch.autopilot                 # 常驻（一般由 keepalive 拉起）
python -m longwatch.report --once --json      # 报告 JSON 快照
python -m longwatch.report --port 18987       # 前台起报告服务
```

### 宿主平台适配

`discover` / `autopilot` 的根进程默认 `WorkBuddy-app.exe`，用 `--root` 可切换（别名 `workbuddy` / `cursor` / `vscode` / `zed` / `windsurf`，或直接给可执行名）：

| 宿主形态 | 例子 | 根进程 | 自动发现 |
|---|---|---|---|
| Electron 桌面型 | WorkBuddy、Cursor、Zed | `*.exe` 主进程 | ✅ 适用 |
| 编辑器扩展型 | Cline / Roo（VS Code 内） | `Code.exe` | ⚠️ 可用但粒度粗，建议配 `match` |
| CLI 型 | Claude Code、Codex | 用户 shell / `node` | ❌ 根就是 shell，改用 `job_watch` 显式登记 |

## 平台支持

| 能力 | Windows | Linux | macOS |
|---|---|---|---|
| CLI / MCP / 探针 / 三语义 | ✅ | ✅ | ✅ |
| 保活定时器 | 计划任务（`schtasks`） | systemd --user timer（无 systemd 时打印 crontab 行） | launchd |
| autopilot 自动发现 | ✅（psutil 可选，缺失降级 netstat） | ✅ 需要 psutil | ✅ 需要 psutil |
| 实时报告会话归属 | `workbuddy.db` + 会话 JSONL | 无 WorkBuddy 数据时只按 cwd/命令行归属 | 同左 |

## 已知限制

- **看护器不能 `--detach`**：在 Windows 受管 Job（如从 WorkBuddy 拉起的进程树）里，detached 看护器 spawn 子进程一律 `exit=5 (ERROR_ACCESS_DENIED)`，与 flags 无关（已逐项排除）。因此自动复活走**前台 `watch` + 外部定时器保活**的形态（`autopilot` 也是由 `keepalive` 拉起的普通进程）。
- **只看「活着 + 直系」**：跑完退出的任务、非宿主拉起的进程（父链落在 `svchost -s Schedule` 这类）`discover` 看不见。
- **会话归属是启发式**：按工作目录 → 命令行路径 → 会话提及端口三级匹配；匹配不到显示「未关联会话」，误配可接受但不应作为强依赖。
- **报告服务仅监听 127.0.0.1 且无鉴权**：面向本机使用，请勿暴露到公网。
- **Linux/macOS 自动发现在无 `psutil` 时不可用**（降级 netstat 解析是 Windows 语法）。
- 详见 [`docs/DESIGN.md`](docs/DESIGN.md) 的「通用性的边界」与附录踩坑记录。

## 目录结构

```
longwatch/
├── install.py         # 一键安装 / 卸载（Windows / Linux / macOS）
├── longwatch/
│   ├── vitals.py      # L1 探针：存活 / 端口 / HTTP / 产物 / 进度
│   ├── fingerprint.py # L2 日志归一化 + 指纹折叠
│   ├── triage.py      # L3 规则分诊（每条判定带 verdict.rule）
│   ├── rounds.py      # 巡检循环 + watchdog 自动复活
│   ├── act.py         # T1/T2/T3 动作 + verify 闭环
│   ├── llm.py         # LLM 兜底（可插拔，默认关闭，证据核验）
│   ├── daemon.py      # 跨平台 spawn / 降级
│   ├── discover.py    # 宿主进程树发现（--root 可换平台）
│   ├── autopilot.py   # 动态发现监听端口并看护（零配置）
│   ├── keepalive.py   # 定时保活：guard.json + autopilot + 报告
│   ├── report.py      # 实时看护报告（HTML / JSON + HTTP server）
│   ├── cli.py         # 10 个子命令
│   └── mcp_server.py  # 9 个 MCP 工具（手写 JSON-RPC 2.0 over stdio）
├── docs/
│   ├── DESIGN.md      # 完整设计方案（数据模型 / 规则表 / 踩坑记录）
│   └── MCP_SETUP.md   # MCP 配置、工具参数、权限分级
└── tests/             # 179 个 unittest 用例
```

## 测试

```bash
python -m unittest discover -s tests
```

197 tests（196 passed + 1 skipped，POSIX 专属用例在 Windows 跳过），覆盖探针 / 分诊 / 动作闭环、MCP 协议、watchdog 自动复活、daemon 降级、`--expect-artifact` 端到端、discover 进程树发现、autopilot（判定 / 第三方排除 / 接管 / 重启验证 / 退场归档 / 多端口去重 / 在管复核）、实时报告（摘要提取 / 会话归属 / HTML 转义 / HTTP 路由）、LLM 干预（指令构造 / 决策解析与证据核验 / restart·wait·降级三分支 / 会话信箱端到端）、总时长超时（triage 判定 / prompt ELAPSED / wait 延长预算 / restart 重置计时 / CLI 参数）与安装器。

## 与现有方案的区别

Prometheus / supervisor / HolmesGPT / training-watch 等方案要么绑定执行器、要么只管进程存活、要么止步诊断。longwatch 关注的是「**没有执行器的裸进程**」+ 区分 **batch / service / watch** 三语义 + 把可复现的少量上下文交给 agent 继续干活。

---

完整设计见 [`docs/DESIGN.md`](docs/DESIGN.md)，MCP 接入细节见 [`docs/MCP_SETUP.md`](docs/MCP_SETUP.md)，变更记录见 [`CHANGELOG.md`](CHANGELOG.md)。

## License

[MIT](LICENSE)
