# Changelog

## Unreleased
- 新增**总时长超时**判定与干预（`watch --timeout-sec N`）：任务运行超过 N 秒仍未退出 → `triage` 判 `state=timeout, rule=watch.timeout`（`batch.timeout`；优先于 `stalled`，已退出不判超时）→ 走同一套 LLM 干预（`--llm-url` / `--llm-inbox`）。指令新增 `[ELAPSED]` 与 `[THRESHOLDS].timeout_sec`，系统提示补充 timeout 语义；超时场景 `wait` = 把时长预算再延长一个等长 `timeout_sec` 窗口（最多 `--llm-max-waits` 次，回写 `spec.json`），`restart` = 重启并重新计时且清空本 episode 的 LLM 升级标记，`abort` = 转人工
- `watch` 新增会话内 LLM 干预信箱（`--llm-inbox`）：规则判 `stalled`/`failed` 时把现场指令写入 `~/.longwatch/inbox/<req_id>.req.json` 并阻塞等答复（`--llm-timeout`），由**当前会话里的云端 LLM（agent）**读请求、写决策（新 CLI `inbox wait|list|show|reply`），看护器沿用 `parse_decision` 核验（动作白名单 + evidence 须在 stdout 尾部原样匹配）后执行 restart/wait/abort；超时无答复降级回落规则策略；事件流 `llm.intervene` 记 `provider=inbox`，prompt/response 落 `jobs/<id>/llm/`
- 修复 `watchdog` 在任务 `finished`（exit 0）后不退出、每轮空转刷状态的问题：检测到 `finished` 即记录并停止看护
- autopilot 排除用户自跑的下载器（aria2c / aria2 的 python launcher / qBittorrent / Transmission）：进程名、exe、argv0 或命令行标记命中即不接管、在管条目复核退场
- `watch` 新增 LLM 干预：`--llm-url` 指向 OpenAI 兼容端点后，规则判 `stalled`/`failed` 时把任务现场（探针快照 + 阈值 + 命令 + stdout 尾部，~1KB）作为指令发给 LLM，按其 JSON 决策（`action` ∈ 白名单 ∪ {`wait`,`abort`}，`evidence` 需在 stdout 尾部原样可查）执行并验证；带 `wait` 次数上限与降级回落规则策略；prompt/response 落盘 `jobs/<id>/llm/`、事件流记 `llm.intervene`；`llm.make_http_provider` 纯标准库绕开系统代理
- 修复 `watch --attach --stdout` 的重启探针失焦：重启后新进程输出落到新的 `restart-*.log`，原 `stdout/log_mtime` 探针仍盯旧日志（已冻结）→ 会把刚拉起的健康实例再次误判 stalled 并连环重启；`act._spawn_logged` 暴露新日志路径，`rounds._do_restart` 成功后把探针切到新日志
- autopilot 新增无端口长任务看护（`wb-np-<pid>`）：会话 cwd 下的解释器脚本 / ffmpeg 剪辑进程存活 20s 无监听端口也纳入看护与报告（只读观察、不自动重启）；过滤平台 MCP/助手、stdin 内联脚本与有监听子孙的调度进程；新增 `--no-tasks` / `--task-min-age`；报告页新增「无端口」列与计数
- 修复 autopilot 误接管 stdin 内联脚本解释器（`python -` / 裸解释器 / 仅 flag）：不接管、不重启、在管条目复核退场，重启前二次拦截；杜绝重启成空 REPL 后刷爆日志
- README 新增「给 AI Agent 的接入指令」：agent 读到本节后按步骤写入本平台 MCP 连接器（WorkBuddy / Claude Code / Cursor / Cline / Zed / Codex 等）、重载验证，并给用户输出用法说明

## 0.1.0 (2026-12-16)

首个公开版本。

### 核心
- 三种 Job 语义：`batch` / `service` / `watch`
- L1 多信号探针（存活 / 端口 / HTTP 健康 / 端口归属 / 产物 / 进度），L2 日志指纹归一化（30KB → 200B），L3 规则分诊（每条判定带 `verdict.rule`），LLM 仅作未知场景的可选兜底
- 原子状态文件 `status.json` + append-only `events.jsonl`，全部可审计
- 动作分级 `T1/T2/T3` + 重启后健康验证闭环

### 接入
- CLI：`run` / `status` / `events` / `tail` / `act` / `explain` / `watch` / `doctor` / `discover` / `prune`
- MCP server（零 SDK 依赖，手写 JSON-RPC 2.0 over stdio）：9 个工具 `job_list` / `job_status` / `job_logs` / `job_events` / `job_act` / `job_wait` / `job_watch` / `job_discover` / `doctor`
- 宿主进程树发现 `discover`（`--root` 可换平台：WorkBuddy / Cursor / VS Code / Zed / Windsurf）

### 无人值守
- `autopilot`：零配置动态发现本机任务监听端口并接管（不写死端口），失败自动重启并验证，主动退出/到达上限后退场归档
- `keepalive`：由系统定时器（Windows 计划任务 / systemd user timer / launchd）每 5 分钟保活
- 实时看护报告（HTML，默认 `127.0.0.1:18987`，每 2 秒刷新）：端口 / 进程 / 已运行时长 / 关联会话任务 / 任务简介
- 一键安装器 `install.py`（Windows / Linux / macOS）

### 质量
- 零第三方依赖（`psutil` 为可选依赖）
- 159 个单元测试（unittest），覆盖探针、分诊、MCP 协议、watchdog、autopilot、报告与安装器
