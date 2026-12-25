# 桌面助手的开发约定

用户决定目标、共享范围和操作权限。模型描述要做什么，客户端在授权范围内完成动作。用户随时可以接管。

## 先判断谁负责

修改规划、实时语音或输入执行前，先读[原生输入决策](docs/adr/0001-native-input.md)和[双模式执行决策](docs/adr/0003-two-mode-execution.md)。沿实际调用链确认状态由谁创建、谁能修改、何时失效、谁负责释放。其余资料按任务选读。

| 改动 | 从哪里查 | 需要守住的边界 |
| --- | --- | --- |
| 规划、实时语音、MCP | [规划](src/freefall/brain/)、[实时语音](src/freefall/live/)、[MCP](src/freefall/mcp/) | 入口把请求转成动作序列。写字、点击、拖拽、打开应用共用命令流，不逐项注册模型工具。 |
| 会话、审批、接管 | [会话](src/freefall/server/session.py)、[派发](src/freefall/server/dispatch.py)、[安全策略](src/freefall/safety/) | 会话协调执行顺序，逐条检查目标和权限。新画面、焦点变化或用户接管可能让排队中的动作失效。 |
| macOS 输入 | [ClientSession](app/Sources/FreefallClient/ClientSession.swift) → [Executor](app/Sources/FreefallClient/Executor.swift) → [EventPoster](app/Sources/FreefallClient/EventPoster.swift) | 客户端核对共享范围和目标进程。后台执行器根据控件能力选择 AX 或进程事件。 |
| 跨端行为 | [协议](protocol/README.md)、[Windows 和 Linux 客户端](clients/README.md) | 涉及消息变更时，先改协议定义与示例，再对齐 Python、Swift、Rust 的解析和校验。平台实现细节留在客户端。 |
| 界面、权限、数据 | [设计规范](docs/design/README.md)、[安全与隐私](SECURITY.md) | 用户能看清共享对象、是否正在操作、如何停止。界面按真实状态显示，缺少结果就标明未知。 |

## 新增或修复动作

- 先搜同类命令、调用方和测试。现有命令能表达用户意图时，直接扩展对应平台的实现。按控件能力、交互语义和失败原因修复，避免按应用名或某句口令打补丁。
- 在接口层只提供当前模式需要的能力，在执行端独立校验。仅支持前台（`drive`，默认）和后台（`background`）两种执行模式；后台不得自动切到前台，只读保护走 `readonly_mode` 双端硬拒绝。提示词不能代替权限检查。
- 把回退留在一次动作内部。只有未执行或明确不支持才能换通道。超时、焦点不符或结果不明时停止并保留原因。区分已派发和已生效，后者需要控件回读或新画面等证据。
- 先排查状态归属和失效时机，再考虑缓存、开关、重试或新进程。替换内部路径时同步迁移调用方，保留已承诺的外部兼容性。
- 在进程边界校验输入。错误要能定位到阶段、动作和原因。日志与测试样本不带密钥、用户正文或真实画面。

## 验收与维护

- 修故障先用脱敏样本复现，改行为补回归。检查模型实际收到的接口、目标进程、执行次数和中断释放。测试等待明确的状态变化，避免靠延长等待或反复重跑掩盖失败。
- 按影响范围选检查。在项目虚拟环境里，实时动作跑 `python -m pytest tests/test_seed_control.py`，macOS 输入跑 `app/scripts/test.sh --filter FreefallClientTests`。协议、命令解析和安全规则分别对应 `make test-protocol`、`make test-lines-parity`、`make test-gate-parity`。环境准备和合入检查见[贡献指南](CONTRIBUTING.md)。
- 自动测试保持离线。改了界面，用模拟数据运行应用并只检查应用窗口。离线通过和真实应用验证分开报告。
- 当前行为查代码、测试和提交历史，设计意图查[架构决策](docs/adr/)。两者冲突时先查明偏差。新增或修改决策时链接能验证它的检查，写清尚未覆盖的部分。
- 本文件只保留跨任务、难从附近代码看出且违反代价高的约定。局部故障留在回归测试里。提交前逐文件核对差异，只提交本次改动。
