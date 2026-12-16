# 贡献指南

## 开发环境

- Python ≥ 3.10
- 运行测试：`python -m unittest discover -s tests`（Windows 上用 `PYTHONIOENCODING=utf-8` 避免中文日志乱码）
- 可选依赖：`pip install -e ".[psutil]"`（自动发现 / 实时报告在 Windows 上需要 `psutil` 读取完整命令行；缺失时降级 netstat）

## 约定

1. **零第三方依赖**是硬约束：内核、CLI、MCP、报告、安装器只允许用标准库；`psutil` 之外的依赖不接受。
2. 改动核心逻辑必须补/改 `tests/` 下的单元测试，并保证全量测试通过。
3. 判定规则（`verdict.rule`）是公共契约，重命名或改语义要在 PR 描述里写明。
4. Windows 批处理（`.bat`）必须 **GBK + CRLF**，不要写 `chcp 65001`；本项目的 `install.py` 生成时已处理。
5. 不要把本机绝对路径（如 `C:\Users\<name>`）写进代码或文档，用 `~` / `Path.home()` / 占位符。
6. 自动发现（`autopilot`）的判定变更要跑一遍实机验证：起一个服务 → 确认接管 → kill → 确认自动复活且只起一个实例。

## 提交 PR

- 说明改了什么、为什么、怎么验证的（贴测试输出与实机证据更好）
- 更新 `CHANGELOG.md` 的 `Unreleased` 部分
- 文档改动同步 `README.md` / `docs/`
