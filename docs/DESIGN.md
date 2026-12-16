# longwatch 设计方案

> 面向 AI Agent 的后台长任务健康看护内核
> 版本：v0.1 设计稿　日期：2026-12-12
>
> 名字：`longwatch`（长任务守望）。内部模块族 `vitals`（体征）/ `fingerprint`（指纹）/ `triage`（分诊）/ `rounds`（巡检）/ `act`（动作），命名理由见 §10.1。

---

## 0. TL;DR

**做什么**：一个 2000 行以内的确定性看护内核，把「后台长任务」从「一个会结束的进程」重新建模为「三种不同语义的对象」，用多信号探针 + 日志指纹归一化替代 `exitCode` 单一判据，只在规则判不出时才把 200 字节的摘要交给 LLM。

**为什么**：实测日志显示，20 次后台任务事件中 18 次是误报，误报率 90%。根因不是"缺少 AI 分析"，而是**判据维度选错了**——把常驻服务当一次性任务管，把 exitCode 当健康度。

**关键约束**：内核零 LLM 依赖、零第三方库、跨平台，通过 MCP 暴露给任意 agent。

---

## 1. 问题定义

### 1.1 实测证据（2026-12-12 真实日志）

| 事件类型 | 次数 | 时长 | 实际性质 |
|---|---|---|---|
| 前台超时自动转后台 | 16 | 120s / 240s / 420s / 600s | 机制设计，非故障 |
| 后台任务判 failed | 4 | 16s / 34s / 17.7min / 31min | **全部误报** |
| 后台任务被手动 stop | 2 | 8min / 17min | 等待超时，主动放弃 |

4 次误报全部来自同一条命令 `python serve_videos.py 8877`。关键证据：

```
[BashTool] background task failed | taskId=6N6JSd
  | exitCode=1 | attribution=error | elapsed=1860366ms
  stdout(35)="SERVING on http://127.0.0.1:8877/"
  stderr(30033)="Exception occurred during processing of request from ('127.0.0.1', 5889) ..."
```

服务成功启动了（stdout 有 SERVING），业务全程可用（root 200 / video 200 / Range 206 正常），但 `exitCode=1` 让它被判为 failed。

### 1.2 三个根因

**R1 判据维度错误**
`attribution` 只看 exitCode。但常驻服务没有"完成"语义，只有"可用/不可用"。用任务完成模型管理服务，误报是必然而非偶然。

**R2 日志未归一化**
30033 字节 stderr 中，绝大多数是浏览器主动断开视频连接触发的 `socketserver` 默认 traceback（无害），真实错误只有几行。原样交给模型，等于让它大海捞针，且成本随刷屏线性增长。

**R3 反馈断点**
前台 120s 超时 → 自动转后台 → agent 只拿到一个 taskId，之后无心跳。两次 manual-stop 就是等不下去的证据。其中 `uv pip install torch` 官方源跑 17 分钟被 kill，换阿里云源 883ms 完成——**长任务"失败"往往是源/网络/环境问题，不是任务本身**。

### 1.3 为什么现有方案都不适配

| 方案 | 不适配原因 |
|---|---|
| Prometheus + Alertmanager | 面向服务集群常驻指标，不面向"agent 单次会话里起的临时任务"；且终点是"告警给人"，不是"上下文给模型" |
| systemd / supervisor | 只管进程存活，不管业务健康，也没有"事件唤醒 agent"概念 |
| HolmesGPT / kagent / K8sGPT | 绑定执行器（K8s / CI），假设存在规范化失败事件；`nohup` 任务没有 |
| LogSage / Dagnose | 绑定 SLURM / Airflow，且止步于诊断建议 |
| training-watch | 思路最接近（哑看护 + 唤醒 agent），但只有 batch 一种语义，无健康探针、无日志归一 |

**空白点**：没有任何方案处理"没有执行器的裸进程"，也没有任何方案区分 batch / service / watch 三种语义。

---

## 2. 设计目标与非目标

### 目标

1. **误报率 < 5%**（以 2026-12-12 的 20 次事件为回归集）
2. **LLM 调用次数趋近于 0**——只有规则判不出时才调
3. **单次判定给模型的上下文 < 1KB**（原始 30KB）
4. **内核零依赖、跨平台**（Windows / Linux / macOS）
5. **任意 agent 可通过 MCP 接入**，无需改 agent 代码

### 非目标

- 不做分布式调度（那是 Airflow / Temporal 的事）
- 不做指标存储与可视化（对接现有栈）
- 不自动改业务代码（只做 T1 级动作，其余转人工）
- 不做多租户与权限体系

---

## 3. 核心抽象：三种 Job 语义

这是整个设计的地基。**同一个 exitCode=1，在三种语义下含义完全不同。**

| 维度 | Batch | Service | Watch |
|---|---|---|---|
| 典型任务 | `pip install`、`npm run build`、训练脚本、批处理 | dev server、`serve_videos.py`、数据库、反向代理 | 训练 epoch、爬虫、批量转码 |
| 终止语义 | 有明确的完成态 | **无完成态**，只有可用/不可用 | 有进度，无固定终点 |
| 主判据 | exitCode + 产物完整性 | 端口/端点健康 | 进度增量 |
| exitCode 的意义 | 核心 | **几乎无意义**（崩溃重启是常态） | 弱 |
| 关键风险 | 静默失败（exit 0 但产物缺） | 假死（进程在，端口不通） | 静默停滞 |
| 动作 | retry / 换源 / 降规模 | restart / 扩容 | 检查数据源 / 断点续跑 |
| 恢复语义 | 从头重跑（须幂等） | 重启即可 | 从 checkpoint 续跑 |

**设计决策：kind 必须在启动时显式声明，不允许猜测。**

```bash
# Batch：等它跑完
longwatch run --kind=batch --expect-artifact="dist/**/*.js" -- npm run build

# Service：不管它跑多久，只问它健不健康
longwatch run --kind=service --health=http://127.0.0.1:8877/ -- python serve_videos.py 8877

# Watch：关心进度有没有动
longwatch run --kind=watch --progress-file=metrics.jsonl --stall=900 -- python train.py
```

理由：猜测必然出错，而错误的 kind 会导致全链路误判。显式声明把认知负担放在启动那一刻（此时人/agent 最清楚），而不是放在判定那一刻（此时信息最少）。

---

## 4. 架构

```
┌───────────────────────────────────────────────────────────────────┐
│ L4 通知层 longwatch.notify      事件文件 / MCP / webhook / ntfy   │ ← 唤醒 agent
├───────────────────────────────────────────────────────────────────┤
│ L3 判定层 longwatch.triage      规则引擎（确定性）→ 未知才调 LLM  │ ← 分两档
├───────────────────────────────────────────────────────────────────┤
│ L2 归一层 longwatch.fingerprint 日志指纹化：30KB → 200B           │ ← 零 LLM
├───────────────────────────────────────────────────────────────────┤
│ L1 采集层 longwatch.vitals      多信号探针（存活/活性/业务/产物） │ ← 零 LLM
└───────────────────────────────────────────────────────────────────┘
                                  │
                            ┌──────▼─────┐
                            │ 被看护进程 │
                            └────────────┘
```

**设计原则：越往下越确定，越往上越贵。** LLM 只允许出现在 L3 的兜底分支，且必须带证据。

**各层对应的模块名即对外词汇**（详见 §10.1）：`vitals` 体征、`fingerprint` 指纹、`triage` 分诊、`rounds` 巡检、`act` 动作、`notify` 通知。

### 数据流

```
longwatch.rounds.tick(每 15s):          # 一轮"查房"
  1. vitals.sample()      → probe_snapshot
  2. fingerprint.ingest() → 增量读日志 → 归一化 → 更新指纹表
  3. triage.judge()       → state（每条判定带 verdict.rule）
  4. state 变化 → 追加 events.jsonl + 原子覆写 status.json
  5. state ∈ {failed, stalled, degraded} → notify.emit()，标记 needs_attention
```

---

## 5. 数据模型

### 5.1 目录布局

```
~/.longwatch/
├── jobs/
│   └── <job_id>/
│       ├── spec.json          # 启动时写入，不可变
│       ├── status.json        # 每次 tick 覆写（原子替换）
│       ├── events.jsonl       # append-only 状态迁移
│       ├── probes.jsonl       # 探针历史（可选，用于趋势）
│       ├── stdout.log         # 原始输出
│       ├── stderr.log
│       └── fingerprints.json  # 归一化结果
└── config.json
```

`job_id` 格式：`<kind>-<8位随机>-<命令首词>`，例如 `service-a3f9c2e1-serve_videos`

### 5.2 spec.json（不可变）

```json
{
  "job_id": "service-a3f9c2e1-serve_videos",
  "kind": "service",
  "argv": ["python", "serve_videos.py", "8877"],
  "cwd": "C:/Users/<user>/.workbuddy/spaces/2026_11_30_21-39-56",
  "started_at": "2026-12-12T13:32:34+08:00",
  "probes": {
    "pid": true,
    "port": 8877,
    "health_url": "http://127.0.0.1:8877/",
    "log_mtime": true
  },
  "thresholds": {
    "stall_sec": 900,
    "startup_grace_sec": 30,
    "health_interval_sec": 15
  },
  "silences": ["ConnectionAbortedError", "WinError 10053", "WinError 10054"]
}
```

### 5.3 status.json（唯一真相源）

```json
{
  "job_id": "service-a3f9c2e1-serve_videos",
  "kind": "service",
  "state": "healthy",
  "since": "2026-12-12T13:32:50+08:00",
  "elapsed_ms": 1860366,
  "last_tick": "2026-12-12T13:32:34+08:00",
  "probes": {
    "pid_alive": true,
    "port_listening": true,
    "http_status": 200,
    "log_age_sec": 3,
    "stdout_bytes": 35
  },
  "signals": {
    "error_fingerprints": 2,
    "suppressed_lines": 1847,
    "unknown_fingerprints": 0
  },
  "verdict": {
    "by": "rule",
    "rule": "service.health_ok",
    "reason": "health endpoint 200, pid alive; exit code ignored for kind=service",
    "confidence": 1.0
  },
  "needs_attention": false,
  "actions_taken": []
}
```

**关键字段 `verdict.rule`**：每个判定必须能追溯到具体规则名。这是可审计性的基础，也是模型判断出错时能定位的抓手。

### 5.4 events.jsonl（append-only）

```json
{"ts":"2026-12-12T13:32:34.9+08:00","seq":12,"from":"starting","to":"healthy","by":"rule","rule":"service.health_ok","evidence":{"http_status":200}}
{"ts":"2026-12-12T13:50:19.8+08:00","seq":13,"from":"healthy","to":"failed","by":"rule","rule":"service.port_down","evidence":{"pid_alive":false,"port_listening":false}}
```

消费方只需记录 offset，即可增量读取。这是"事件唤醒"能低成本实现的前提。

---

## 6. 探针规格

| 探针 | 类型 | 适用 kind | 实现 | 判据 | 成本 |
|---|---|---|---|---|---|
| `pid_alive` | 存活 | all | Win: `OpenProcess`+`GetExitCodeProcess`；POSIX: `os.kill(pid,0)` | 进程存在且未退出 | 极低 |
| `port_listen` | 业务 | service | TCP connect（1s 超时） | 可建立连接 | 低 |
| `http_health` | 业务 | service | GET，跟随 ≤2 次重定向 | 2xx/3xx | 低 |
| `log_mtime` | 活性 | all | `os.stat` | `now - mtime < stall_sec` | 极低 |
| `stdout_growth` | 活性 | all | 字节数增量 | `Δ > 0` | 极低 |
| `cpu_time` | 活性 | all | Win: `GetProcessTimes`；POSIX: `/proc/<pid>/stat` | `Δcpu > 0` | 低 |
| `heartbeat_file` | 活性 | watch | `os.stat` | `now - mtime < heartbeat_ttl` | 极低 |
| `artifact_glob` | 产物 | batch | `glob` 计数 | `count >= expect` | 低 |
| `assertion_cmd` | 产物 | batch | 执行用户提供的命令 | exit 0 | 中 |
| `exit_code` | 终态 | batch | 进程退出事件 | `== 0` | 零 |

### 关键实现细节

**1. 跨平台 pid 存活检测**

Windows 上 `os.kill(pid, 0)` 语义不可靠（可能抛 `PermissionError` 或误判）。用 `ctypes`：

```python
import ctypes, sys

def pid_alive(pid: int) -> bool:
    if sys.platform == "win32":
        PROCESS_QUERY_LIMITED = 0x1000
        STILL_ACTIVE = 259
        h = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED, False, pid)
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            ok = ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
            return bool(ok) and code.value == STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
```

**2. 端口探测必须绕开代理**

WorkBuddy / Codex 等沙箱会注入 `HTTP_PROXY`，直连 127.0.0.1 会被劫持。必须用裸 socket 而非 requests：

```python
def port_listening(port: int, timeout=1.0) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        return s.connect_ex(("127.0.0.1", port)) == 0
```

**3. stall 检测必须是多信号 OR**

单看日志 mtime 会误判（有的程序正常但不刷日志）。规则：

```
stalled = (log_age > stall_sec)
      AND (stdout_delta == 0)
      AND (cpu_delta == 0)
      AND (heartbeat_age > ttl if heartbeat configured)
```

四个信号全部静止才判 stall。任一有动即视为活跃。

---

## 7. 日志归一化与指纹

### 7.1 目标

30KB stderr → 200B 结构化摘要，且不丢真信号。

### 7.2 归一化步骤

```
原始行
  → 1. 去 ANSI 转义序列
  → 2. 剥离时间戳前缀（[2026-12-12 13:32:34.940] 等）
  → 3. 变量占位化：
       IPv4/IPv6      → <ip>
       独立数字(>3位)  → <num>        # 但保留已知错误码
       路径           → <path>
       0x[0-9a-f]+    → <hex>
       UUID           → <uuid>
       PID/端口提示    → <num>
  → 4. 折叠连续空白
  → 5. 取前 3 个非空行的 sha1 前 12 位作为 fingerprint
```

### 7.3 分级处理

| 类别 | 处理 | 例子 |
|---|---|---|
| **已知无害（silence）** | 计数后丢弃 | `ConnectionAbortedError`、`WinError 10053/10054`、`BrokenPipeError`、`DeprecationWarning`、`FutureWarning` |
| **已知可解释** | 归入命名桶，低权重 | `Address already in use`（→ 若端口已有健康实例则 info，否则 error） |
| **未知** | 保留样本，进 LLM 候选队列 | 其它 |

### 7.4 折叠输出

同指纹的行合并为：

```json
{
  "fp": "a3f9c2e18b7d",
  "pattern": "Exception occurred during processing of request from (<ip>, <num>)",
  "count": 1847,
  "first_seen": "2026-12-12T13:32:40+08:00",
  "last_seen": "2026-12-12T13:50:19+08:00",
  "class": "silence",
  "samples": ["...首行...", "...末行..."]
}
```

**这就是把 30033 字节压成 200 字节的方式**，且保留了"发生了什么、多少次、何时开始何时结束"。

### 7.5 `Address already in use` 的特殊处理

这条不能简单静音，也不能简单判错。正确逻辑：

```
if 端口已有健康实例(port_listening && http_health ok):
    → 判定为 duplicate_start（info 级），提示"已有实例 PID x 在服务，本次启动被拒"
    → 不触发告警，不唤醒 agent
else:
    → 判定为 port_conflict（error 级），需要排查谁占了端口
```

这正是日志里 gXc0Y1 / IFdSFd 两次 16s、34s 快速失败的场景——**真实情况是"已有实例在正常工作，重复启动被拒"，却被报成 4 次故障**。

---

## 8. 判定引擎

### 8.1 状态机

```
                ┌──────────┐
                │ starting │  (startup_grace 内，探针尚未通过)
                └────┬─────┘
                     │ 探针通过
                     ▼
   ┌─────────┐  探针失败   ┌──────────┐
   │ healthy │────────────▶│ degraded │
   └────┬────┘◀───恢复─────└────┬─────┘
        │                        │ 持续失败
        │ 多信号静默 > stall      ▼
        ▼                   ┌──────────┐
   ┌──────────┐            │  failed  │
   │ stalled  │            └────┬─────┘
   └──────────┘                 │ T1 动作 + 验证通过
                                └──────▶ healthy
```

Batch 分支：

```
running ──exit 0 + artifact ok──▶ finished
        ──exit 0 + artifact 缺──▶ failed(artifact_missing)
        ──exit ≠0──────────────▶ failed(exit_nonzero)
```

### 8.2 规则表

**kind = service**

| 条件 | 状态 | 规则名 |
|---|---|---|
| health ok 且 pid alive | healthy | `service.health_ok` |
| health ok 但 pid 死 | foreign_listener | `service.foreign_listener`（**告警**：有别人占着端口） |
| health fail 且 pid alive 且在 grace 内 | starting | `service.starting` |
| health fail 且 pid alive 且超 grace | degraded | `service.unhealthy_alive` |
| health fail 且 pid 死 | failed | `service.down` |
| **exitCode ≠ 0 但 health ok** | **healthy** | `service.exit_ignored`（**核心修复点**） |

**kind = batch**

| 条件 | 状态 | 规则名 |
|---|---|---|
| exit 0 且 artifact ok | finished | `batch.ok` |
| exit 0 但 artifact 缺 | failed | `batch.artifact_missing`（**静默失败**，最危险） |
| exit ≠ 0 | failed | `batch.exit_nonzero` |
| 多信号静默 > stall | stalled | `batch.stalled` |

**kind = watch**

| 条件 | 状态 | 规则名 |
|---|---|---|
| 进度增量 > 0 | healthy | `watch.progressing` |
| 进度停滞 > stall 但 cpu 有动 | degraded | `watch.slow` |
| 全信号静默 > stall | stalled | `watch.stalled` |
| 心跳缺失 > ttl | failed | `watch.heartbeat_lost` |

### 8.3 LLM 兜底（严格受限）

**只在以下情况调用**：

1. `state ∈ {failed, stalled}` 且存在 `unknown` 类指纹
2. 规则命中但 confidence < 0.7
3. 用户显式请求 `longwatch explain <job_id>`

**输入严格限制为**：

```json
{
  "kind": "batch",
  "state": "failed",
  "probe_snapshot": {...},
  "fingerprints": [...],   // 已归一化，通常 < 5 条
  "last_stdout_lines": [...],  // ≤ 20 行
  "spec_summary": "uv pip install --reinstall torch==2.11.0 (index: pytorch.org)"
}
```

**输出必须结构化，且必须带证据**：

```json
{
  "diagnosis": "PyTorch 官方源在该网络环境下带宽不足，17 分钟未完成下载",
  "category": "network_mirror",
  "confidence": 0.85,
  "evidence": [
    {"source": "stdout", "line": "Downloading torch-2.11.0 (2.4 GB)", "ts": "..."},
    {"source": "probe", "field": "stdout_bytes", "value": 41, "note": "17 分钟内仅增长 41 字节"}
  ],
  "suggested_action": {"tier": 1, "action": "rerun_with_mirror", "args": {"index": "aliyun"}}
}
```

**无 evidence 的输出一律降级为 `unknown`，转人工。** 这是防幻觉的硬约束。

---

## 9. 动作分级与验证闭环

| Tier | 动作 | 自动执行 | 验证方式 | 失败处理 |
|---|---|---|---|---|
| **T1** | restart、retry、换镜像源、降 batch size、延长超时 | 是 | 动作后 health 探针连续 3 次通过（≥45s） | 回滚 + 升级到 T2 |
| **T2** | 改配置文件、改依赖版本、改启动参数 | 需确认 | 变更后跑 smoke test / assertion | 回滚 |
| **T3** | 改代码、改 schema、删数据、改权限 | 否，只建议 | — | — |

**核心约束：没有 verify 的动作不算完成。**

```python
def act_with_verify(job, action, verifier, max_wait=120):
    snapshot = snapshot_state(job)
    apply(action)
    deadline = time.time() + max_wait
    consecutive_ok = 0
    while time.time() < deadline:
        if verifier(job):
            consecutive_ok += 1
            if consecutive_ok >= 3:
                return ActionResult(ok=True, verified_at=time.time())
        else:
            consecutive_ok = 0
        time.sleep(15)
    rollback(snapshot)
    return ActionResult(ok=False, reason="verify_timeout", escalated_to="T2")
```

**重试次数与退避由平台策略决定，不由模型决定。** 模型只能说"改什么"，不能说"再试 5 次"。

---

## 10. 通用性：内核 + 适配器

### 10.1 命名族：一个唯一名 + 一层内部词汇

包名只在 PyPI 上需要唯一，模块名可以自由用最贴切的词。所以把"最好的词"留给内部，把"可注册的词"留给包名：

| 角色 | 名字 | 职责 | 隐喻 |
|---|---|---|---|
| 包 / CLI | `longwatch` | 对外唯一标识 | 长任务的守望 |
| 采集层 | `longwatch.vitals` | 三维生命体征：存活 / 活性 / 业务 | 体征 |
| 归一层 | `longwatch.fingerprint` | 日志指纹化 + 同指纹折叠 | 指纹 |
| 判定层 | `longwatch.triage` | 规则分诊，每条判定输出 `verdict.rule` | 分诊 |
| 巡检 | `longwatch.rounds` | 每 15s 巡一轮 | 查房 |
| 动作 | `longwatch.act` | T1/T2/T3 + verify 回路 | — |
| 通知 | `longwatch.notify` | 事件文件 / MCP / webhook | — |

**三条命名原则：**

1. **叫 `triage`，不叫 `heal`。** 名字一旦承诺自愈，就与"T3 转人工"的设计边界冲突，验收标准也会被带偏成"你能不能自己修好"。分诊是准确描述：廉价初判，只把不确定的少数升级给医生（LLM）。
2. **避开 `watchdog` / `monitor` / `sentry` 词族。** 这些名字已被大量项目占用，且会让人把它归类成"又一个进程监控库"——最值钱的语义分诊反而被忽略。
3. **`vitals` / `triage` 在 PyPI 已被占用**，故主包名取 `longwatch`，这两个好词降级为内部模块名，只在代码里出现，不需要唯一性。

CLI 动词与模块同名，人和 agent 共用一套词汇：

```bash
longwatch run / status / events / wait / act / explain
```

### 10.2 分层

```
┌─────────────────────────────────────────────────┐
│  longwatch-core  (Python, 零依赖, ~2000 行)     │  ← 完全通用
│  vitals / fingerprint / triage / rounds / act   │
├─────────────────────────────────────────────────┤
│  状态文件格式 (JSON + JSONL)                    │  ← 完全通用
├─────────────────────────────────────────────────┤
│  适配器 (每个 20~50 行)                         │  ← 平台相关
│  ├── longwatch-mcp      MCP server (6 tools)    │
│  ├── longwatch-hook     PreToolUse 拦截         │
│  ├── longwatch-notify   ntfy / webhook / Slack  │
│  └── longwatch-exec     headless 调 agent       │
└─────────────────────────────────────────────────┘
```

### 10.3 各平台接入方式

| 平台 | 接入方式 | 工作量 |
|---|---|---|
| WorkBuddy | MCP server + 定时自动化读 `needs_attention` | 零代码 |
| Claude Code | MCP + `hooks.PostToolUse` 自动包装 Bash | 30 行 |
| Cursor | MCP + background agent 轮询状态文件 | 零代码 |
| Cline / Roo / Zed | MCP | 零代码 |
| OpenAI Codex CLI | MCP + `codex exec` 做 headless 修复 | 20 行 |
| 自建 LangGraph / AutoGen | 直接 import core 函数 | 10 行 |
| 完全封闭的 SaaS agent | 只能靠"写文件 + 它自己读"，或接不了 | 视平台 |

### 10.4 通用性的边界（诚实版）

**通用的是这三样，不是 agent 本身：**

1. **状态文件格式** —— 任何语言、任何进程都能读，无需协议协商
2. **MCP 接口** —— 现在几乎所有主流 agent 都支持，一次实现到处可用
3. **CLI 语义** —— `run / status / events / act` 四个动词，人类和 agent 都能用

**不能通用的是：**

- **唤醒机制**：每个平台"让 agent 开始新一轮对话"的方式不同（hook / automation / API / headless CLI），必须写适配器
- **权限模型**：T2 级动作在各平台的确认流程不同
- **沙箱差异**：端口探测、文件写入路径、进程可见性都受沙箱策略影响

**类比**：这跟 LSP 让编辑器通用、MCP 让工具通用是一个道理——**统一的不是实现，是接口和数据结构**。

---

## 11. 实现路线

### M1：内核可用（2~3 天）

- [x] `longwatch run --kind={batch,service,watch}`
- [x] 探针：pid_alive / port_listen / http_health / log_mtime / artifact_glob
- [x] 指纹归一化 + silence 库
- [x] 规则引擎（service 六条 + batch 四条）
- [x] status.json / events.jsonl
- [x] CLI：`status` / `events` / `tail`

**验收**：`serve_videos.py 8877` 被判为 `healthy`，重复启动被判为 `duplicate_start`（info），不产生 failed。

### M2：闭环（2 天）

- [ ] `longwatch act --tier=1` + verify 回路
- [ ] LLM 兜底（可插拔 provider，默认关闭）
- [ ] MCP server 六个工具：`job_list` / `job_status` / `job_logs` / `job_events` / `job_act` / `job_wait`
- [ ] Skill：写清"什么状态该唤醒模型、什么该直接静默"

**验收**：模拟 `pip install` 卡住 → 自动识别 `network_mirror` → 换源重跑 → 验证通过，全程无人工。

### M3：通用化（2 天）

- [ ] hook 适配器（PreToolUse 自动包装）
- [ ] notify 适配器（ntfy / webhook）
- [ ] 回归测试套件（用 2026-12-12 的 20 次真实事件做 fixture）
- [ ] 文档 + 示例

---

## 12. 验收标准

**硬指标（用真实日志做回归）：**

| 指标 | 现状 | 目标 |
|---|---|---|
| 误报率 | 90%（18/20） | < 5% |
| 单次判定上下文大小 | 30KB（原样 stderr） | < 1KB |
| LLM 调用次数 | 每次失败都调 | < 10% 的事件 |
| 从异常到唤醒延迟 | 16s ~ 31min（取决于进程何时退） | < 30s（stall 检测） |
| 静默失败检出 | 无 | batch artifact 缺失必报 |

**回归 fixture：**

```
cases/
├── service-exit-nonzero-but-healthy.json    # 必须判 healthy
├── service-duplicate-start.json             # 必须判 duplicate_start(info)
├── service-port-conflict-real.json          # 必须判 failed
├── batch-stdout-silent-17min.json           # 必须判 stalled
├── batch-artifact-missing.json              # 必须判 failed(artifact_missing)
└── service-foreign-listener.json            # 必须判 foreign_listener
```

每个 fixture 是当日日志片段的抽取，断言 `state` 和 `verdict.rule`。

---

## 13. 项目叙事与常见追问

### 13.1 30 秒版

> "我发现 AI agent 管理后台长任务时误报率高达 90%。挖日志发现根因不是缺 AI 分析，而是判据维度错了——把常驻服务当一次性任务管，用 exitCode 当健康度。我做了个看护内核，把任务分成 batch/service/watch 三种语义，用多信号探针加日志指纹归一化替代 exitCode，30KB 日志压到 200 字节，LLM 只在规则判不出时兜底。内核零依赖，通过 MCP 接任何 agent。"

### 13.2 加分点

| 能力 | 体现在哪 |
|---|---|
| **问题定义** | 不是"我做了个监控工具"，而是"我发现了判据维度的缺陷"。提问者更想听你怎么发现问题 |
| **语义建模** | Batch/Service/Watch 三分法，把混乱现象抽象成可推理的模型 |
| **成本意识** | 确定性优先、LLM 兜底。明确知道"哪里不该用 LLM"，比"我接了 GPT"值钱 |
| **可观测性功底** | 探针、指纹、状态机、事件溯源，SRE/平台工程的通用词汇 |
| **闭环与边界** | 动作必须 verify，T1/T2/T3 分级，无证据不采信 |

### 13.3 必被追问的四个问题

**Q1：为什么不直接用 Prometheus + Alertmanager？**
> 它们面向集群常驻服务，指标采集粒度是分钟级、生命周期是月级。而 agent 起的任务是会话级的、分钟到小时的、没有 exporter 的裸进程。更关键的是终点不同：Prometheus 的终点是"告警给人"，我需要的是"把 200 字节上下文交给模型让它继续干活"。

**Q2：这和 systemd / supervisor 有什么区别？**
> supervisor 管的是"进程活着吗"，我管的是"业务能用吗 + 给模型的上下文够不够判断"。而且 supervisor 没有"事件唤醒 agent"这个概念——它只会重启，不会思考。

**Q3：LLM 判定的准确率怎么保证？**
> 三道闸：第一，LLM 只在规则判不出时介入，覆盖率天然低；第二，输出必须带 evidence，且 evidence 要能对上原始日志行，对不上直接降级 unknown；第三，所有 T1 动作必须过 verify，验证不过就回滚并升级。准确率不靠模型，靠流程。

**Q4：一个人写的工具，怎么证明有用？**
> 有回归集。2026-12-12 的 20 次真实事件是 fixture，改造前后跑一遍，误报率从 90% 降到 5% 以下，这是可复现的数字，不是感觉。

### 13.4 风险（要主动说）

| 风险 | 应对 |
|---|---|
| "这只是个工具，不是系统" | 强调内核 + 适配器的分层，以及状态文件作为跨语言契约的设计 |
| "没有真实用户" | 坦诚是自用工具，但有量化回归集；说明下一步是在团队内推广 |
| "LLM 那部分是不是很薄" | 承认薄，并说明这是设计选择——薄的地方正是可靠性最高的地方 |
| "和现有开源重复" | 明确指出空白：无执行器的裸进程 + 三语义区分，这两个现有项目都没做 |

### 13.5 一句话总结（收尾用）

> "这个项目的价值不在于我写了多少代码，而在于我发现了一个所有人都在用错误判据的问题，并且用最便宜的方式修好了它。"

---

## 附录 A：CLI 接口

```bash
# 启动并看护
longwatch run --kind=service --health=http://127.0.0.1:8877/ -- python serve_videos.py 8877
longwatch run --kind=batch --expect-artifact="dist/**" -- npm run build
longwatch run --kind=watch --progress-file=metrics.jsonl --stall=900 -- python train.py

# 查询
longwatch status                    # 所有任务概览
longwatch status <job_id> --json    # 单任务完整状态
longwatch events <job_id> --since=12  # 增量读事件
longwatch tail <job_id> -n 50       # 归一化后的日志摘要

# 动作
longwatch act <job_id> --tier=1 --action=restart
longwatch explain <job_id>          # 显式请求 LLM 归因

# 维护
longwatch prune --older-than=7d
longwatch doctor                    # 自检：探针可用性、权限、端口
```

## 附录 B：MCP 工具定义

| 工具 | 参数 | 返回 |
|---|---|---|
| `job_list` | `state?`, `kind?` | `[{job_id, kind, state, elapsed, needs_attention}]` |
| `job_status` | `job_id` | 完整 status.json |
| `job_logs` | `job_id`, `fingerprints?` | 归一化摘要（默认）或原始尾部 |
| `job_events` | `job_id`, `since_seq` | 增量事件列表 |
| `job_act` | `job_id`, `tier`, `action`, `args` | `{ok, verified, rolled_back, reason}` |
| `job_wait` | `job_id`, `until`, `timeout` | 阻塞直到状态满足或超时 |

**`job_wait` 是解决"反馈断点"的关键**：agent 启动任务后可以调 `job_wait(until="finished|failed|stalled", timeout=300)`，拿到确定结果而不是盲等。

## 附录 C：与现有项目的定位对照

| 项目 | 管什么 | longwatch 的差异 |
|---|---|---|
| training-watch | batch 进程 | 增加 service/watch 语义、健康探针、日志归一 |
| NVIDIA LogSage | SLURM 训练日志 | 不绑定执行器；输出给 agent 而非调度器 |
| Dagnose | Airflow 任务 | 不绑定执行器；面向裸进程 |
| HolmesGPT | K8s 告警调查 | 面向 agent 会话级临时任务 |
| supervisor | 进程存活 | 增加业务健康 + 事件唤醒 + LLM 上下文构造 |
| OpenSRE | CI 流水线 | 不依赖 CI 失败事件 |

---

## 附录 D：实现状态（截至 2026-12-13）

> 上面正文/附录 A/B 是**设计目标**，本节记录实际落地情况，避免误读。

### 已落地（模块 → 能力）

| 模块 | 能力 | 对应设计 |
|---|---|---|
| `vitals.py` | 存活/活性/业务/产物四维探针，`port_owner_pid`（foreign_listener 分诊） | §6 |
| `fingerprint.py` | 日志归一化 + 指纹（stderr 噪音 / 已知错误 / 未知） | §7 |
| `triage.py` | 规则引擎分诊（healthy/running/finished/failed/stalled/degraded + foreign_listener/port_conflict） | §8 |
| `rounds.py` | `start()` 巡检循环 + `watchdog()` 常驻看护 + **自动复活**（含 `tick_cb`） | §4/§9 |
| `act.py` | T1/T2/T3 动作分级 + `act_with_verify` 验证闭环（restart/kill_foreign_listener/rerun_with_mirror） | §9 |
| `llm.py` | LLM 兜底（可插拔 provider，默认关闭，证据核验） | §8.3 |
| `daemon.py` | 跨平台 detach（`spawn_detached`/`relaunch_self_detached`/`spawn_child` 带 PermissionError 降级） | 吸收 watchdog.py |
| `keepalive.py` | 看护器保活：读 `~/.longwatch/guard.json`，用**前台 watch**（非 detach）拉起；服务已活着时 `--pid` 接管避免重复实例 | 附录 D 第 8/9 条 |
| `discover.py` | 自动发现宿主直系进程：跨平台进程枚举（Win Toolhelp32 / POSIX /proc）+ 父链回溯 + shell 链排除 + **根进程可配置**（`resolve_roots` / `PLATFORM_ROOTS`），`scan`/`attach_snapshot`/`run_discovery_loop` | §10.3 平台接入（自动发现增强） |
| `cli.py` | `run`/`status`/`events`/`tail`/`prune`/`act`/`explain`/`watch`/`doctor`/`discover`（含 `--detach`/`--verbose`/`--expect-artifact`/`--progress-file`） | 附录 A |
| `mcp_server.py` | `job_list`/`job_status`/`job_logs`/`job_events`/`job_act`/`job_wait`/`job_watch`/`job_discover`/`doctor` | 附录 B |

### 未落地（设计里有、暂未实现）

无——附录 A / B 的能力已全部落地。

### 实际 CLI 命令

```bash
longwatch run   --kind=service --health=URL [--port=N] [--pid=N]
                [--expect-artifact=GLOB] [--progress-file=PATH] -- CMD...
longwatch watch --kind=service --health=URL [--port=N] [--pid=N]
                [--max-restarts=3] [--backoff=10] [--allow=restart]
                [--detach] [--verbose] [--expect-artifact=GLOB]
                [--progress-file=PATH] -- CMD...
longwatch status [<job_id>] [--json]
longwatch events <job_id> [--since=N]
longwatch tail   <job_id> [-n=50] [--json]
longwatch prune  --older-than-days=7
longwatch act    <job_id> --action=restart [--max-wait=120] [--poll=5]
longwatch explain <job_id>
longwatch doctor [--json]
longwatch discover [--json] [--attach] [--watch] [--interval=N]
                   [--kind=service] [--match=SUBSTR] [--port=N] [--health=URL]
                   [--root=NAME[,NAME...]]   # 别名 workbuddy/cursor/vscode/zed/windsurf
```

### 实际 MCP 工具

| 工具 | 说明 |
|---|---|
| `job_list` | 任务摘要（可按 state/kind 过滤），返回 `{"jobs":[...]}` |
| `job_status` | 单任务完整状态 |
| `job_logs` | 日志尾部 + 归一化摘要（等价 CLI `tail`） |
| `job_events` | 增量事件流，返回 `{"events":[...]}` |
| `job_act` | 写侧动作（restart/rerun_with_mirror/kill_foreign_listener），白名单 `LONGWATCH_T1_ALLOW` |
| `job_wait` | 阻塞等待终态（「反馈断点」），`until`/`timeout` |
| `job_watch` | 起脱离会话的常驻看护器（自动复活），等价 `watch --detach`，支持 `expect_artifact`/`progress_file` |
| `job_discover` | 自动发现宿主直系进程（父链回溯），`root` 可换平台，`attach=true` 登记为只读 job |
| `doctor` | 自检探针可用性/权限/端口/在管任务数 |

### 关键踩坑（跨平台/跨 SDK，均已在代码中处理）

1. **MCP `structuredContent` 不能是顶层数组** → 统一包一层对象（`{"jobs":[...]}` 等），否则部分 SDK 报 -32603。
2. **从受管 Job 拉起的看护器 spawn 业务进程会 `PermissionError (WinError 5)`**：
   看护器自身仍在未设 `JOB_OBJECT_LIMIT_BREAKAWAY_OK` 的 Job 里，子进程再请求
   `CREATE_BREAKAWAY_FROM_JOB` 被拒 → `daemon.spawn_child()` 捕获后降级为仅
   `CREATE_NO_WINDOW` 重试。
3. **detach 不嵌套**：看护器已 detach 后内部不再二次 detach（两层 breakaway 叠加子进程起不来）。
4. **`-m` 模块重起**：relaunch 用 `python -m longwatch.cli`，直接跑 `cli.py` 文件会相对导入失败。
5. **Windows 平台**：`os.stat().mtime` 不存在（用 `.st_mtime`）；`strftime` 不支持 `%f/%z`；
   `netstat`/`tasklist` 输出 GBK（bytes 读取 + gbk 容错）；`wmic` 被安全策略拦截。
6. **进程退出后 pid 被回收取不到退出码**：`_spawn` 若丢弃 `Popen` 对象，Windows 上进程
   退出后 pid 被系统回收，仅凭 pid 用 `OpenProcess` 取退出码会拿到 None，导致 batch
   永远判 running（`--expect-artifact` 的 artifact_missing 分支永远触发不了）。修法：
   `daemon` 层登记 `pid -> Popen`，用 `poll()` 可靠取退出码（`daemon.child_exit_code`），
   再由 `rounds._resolve_exit_code` 优先走句柄、回落 OS 层。
7. **自动发现的范围会爆炸，必须排除 shell 命令链**：初版按"父链回溯到 WorkBuddy-app.exe"
   判直系，实测 78 个候选全是 `conhost`/`bash`/`cut`/`sandbox-cli` 噪音——那是 agent 跑
   一条命令的一次性进程链，不是常驻任务。修法：父链出现过 `bash/cmd/powershell` 的一律
   剔除 + 基础设施排除名单，噪音从 78 降到 18。另：自动发现的进程没配业务探针，原
   `_judge_service` 会把它误判 `degraded`；新增 `service.alive_only` ——无 port/health 探针
   时退化为纯存活判定（进程活着即 healthy）。自动发现拿不到 argv，job 标 `restartable=False`，
   `watchdog` 尊重该标记、不尝试空命令重启。
8. **detached 看护器内 spawn 的重启进程必 `exit=5`，前台看护器则正常**：
   2026-12-13 六组对照 + 两次端到端。看护器能正确发现 `service.down` 并触发 restart，
   但 `watch --detach` 起的看护器重启出的进程一律秒退、`exit=5(ERROR_ACCESS_DENIED)`
   且零输出；同机器同命令改成**前台 `watch`（不 detach）则 14 秒自愈成功**。
   已逐项排除：`DETACHED_PROCESS`（嵌套 detached）、`CREATE_BREAKAWAY_FROM_JOB`
   （被内核静默拒绝——CreateProcess 返回成功并给 pid，但进程被立即终止，所以
   `except PermissionError` 的降级永不触发，这是最坑的一点）、stdin/stdout 句柄
   生命周期、端口 TIME_WAIT、Job 活动进程数上限（连续 spawn 10 个均存活）、
   相对命令名解析。外部 `act --action=restart` 也可靠（新进程执行）。
   **结论：全自动复活用前台 watch；detach 场景只做巡检+记录，重启交给外部进程。**
   伴随修复：重启日志从 `DEVNULL` 改为落盘（否则该故障完全不可诊断）、`_kill` 后等
   端口真正释放、spawn 后早退检测并重试一次、`breakaway_flags` 去掉
   `DETACHED_PROCESS`（嵌套 detached 风险）、`_atomic_write` 在 job 目录被删时容错
   （原实现会让看护器在 tick 里抛 `FileNotFoundError` 整体崩掉）。

### 测试

`tests/` 下 8 个文件，当前 93 tests（92 passed + 1 skipped，POSIX 专属在 Windows 跳过），
覆盖 M1 探针/分诊、M2 act/llm、MCP 协议、watchdog 自动复活、daemon 降级、
tail/doctor/--expect-artifact/--progress-file 与 job_logs/job_wait/doctor 工具，
以及 discover 进程树发现（父链回溯 / shell 链排除 / 根进程可换 / `service.alive_only` / 不可复活标记）。

9. **保活重新拉起看护器时会制造重复实例**：看护器与业务进程寿命独立，看护器挂掉时
   服务往往还活着。此时若直接 spawn 新看护器，它会再起一个进程绑同一端口；Windows
   的 `SO_REUSEADDR`（`http.server` 默认开）允许两个进程同时监听，结果请求随机落到
   任一进程，状态永远判 `service.foreign_listener`。实测踩过（9071 上出现两个 LISTENING）。
   修法：`keepalive.adopt_pid()` 先查端口已有主且 health 通，就用 `--pid` 接管，
   日志记 `[keepalive] 接管已有进程 pid=…`。
