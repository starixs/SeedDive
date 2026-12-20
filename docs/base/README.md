# SeedDive 0.6.0 · 独立基线

2026-12-19 同步 [Freefall v0.3.0](https://github.com/walidboulanouar/freefall/releases/tag/v0.3.0) 及其后六笔提交，固定到 [67d3757](https://github.com/walidboulanouar/freefall/commit/67d375713405aab12cea4bc5eadab121d822af71)。本页描述 [base 分支](https://github.com/starixs/SeedDive/tree/base) 的源代码。旧版演示与测试记录仍标注原版本，新代码不沿用旧版成功率。提案版本和署名见[整合记录](upstream.md)。

| 平台 | 入口 | 能力与限制 |
|---|---|---|
| macOS 14+，Apple silicon | `make app` 与 `make open` | 原生 SwiftUI 菜单、豆包浮窗、分享、语音、历史、标注、确认。前台控制需单独授权。 |
| Windows x64 预览 | `clients/windows` | Rust 客户端、MSI 构建脚本，支持文字和模拟桌面。实际采集与后台操作依赖本机权限。 |
| Linux x86_64 预览 | `clients/linux` | X11、Wayland、AT-SPI、AppImage 构建脚本。后台模式只向指定应用的控件发送操作。 |
| 共用服务 | `seeddive` 或兼容命令 `freefall` | Python 3.11+，MCP 默认使用标准输入输出，GUI 与服务按既有协议通信。 |

仅源码，未附新版安装包。Windows 和 Linux 的无界面客户端保留预演、指导、指定应用后台操作和模拟后端，不提供 macOS 的前台控制授权窗。桌面实体权限、语音质量和模型可用性需在目标机器验证。

## 从本地预演开始

在代码根目录执行 `make venv`。以下命令使用模拟客户端和模型。第一条命令在本机启动服务，第二条在另一终端运行。Windows 使用 `.venv\Scripts\python.exe` 并把客户端包名换成 `freefall-windows`。

```sh
.venv/bin/python -m freefall.cli serve --provider fake:demo --decider local
cargo run --locked --manifest-path clients/Cargo.toml -p freefall-linux -- --fake --text "show me a dry run"
```

模型服务切换至豆包时，先在系统环境中提供自己的 `ARK_API_KEY`，再显式选择模型。不要把密钥写入命令参数、日志、源码或公开问题。

```sh
.venv/bin/seeddive serve --provider ark:coze-2-2-turbo-261215
```

桌面应用内置的豆包配置将规划、视觉判断、按键语音和豆包连续语音指向火山方舟北京地域。连续语音先识别音频，在确认这是给助手的请求后取最新画面规划。旧版将音频和截图合在一起产生首批指令的捷径已停用。用户明确指定的本机语音优先。命令行、外接服务和单独选择的其他 Live 服务须分别核对接收方。个人密钥的计费依供应商而定。

## MCP、首击和任务反馈

- 先用 `freefall_status` 读取状态，无需抓图。已连接时 `freefall_observe` 读取当前帧，指定应用的控件表可用时一起返回。返回全部未完成任务和最近八项结束记录，完整列表仍用 `freefall_tasks`。
- `freefall_run_task` 返回任务编号。用 `freefall_wait_task(id, timeout_s)` 等待，超时后按同一编号续等。结果不明时先查 `freefall_task_status`，避免重复提交。等待途中切换后端或会话必须报错。详见[九种接入说明](../../MCP-CLIENTS.md)。
- 客户端 `--stay 30` 可让已获授权的会话保持 30 秒。它会开启采集，不能与 `--text` 同用。双击 Esc 可停止。除非确实需要接入 MCP，请使用默认的单次运行。
- 重复停止词、12 条中文即时命令、中文否定前的停顿、后台输入回读、相同 JPEG 去重、长会话诊断上限、辅助功能批量读取与历史合并写入都有离线测试。查看[首击评测](../../scripts/bench_click.md)、[工具轨迹评测](../../scripts/bench_tools.md)和[回归说明](../../scripts/bench_regressions.md)。

## 后续复核

补充 Windows 绑定应用的隐私提示与任务隔离测试、截图复制前的点击核对、跳过重复派发的回放标记、任务编号校验和 Linux 输入能力标记。没有 PipeWire 支持的 Wayland 构建会在申请共享前给出错误。离线首击评测使用与回放相同的鼠标类型和坐标规则。

## 请求没有确认完成时

指导卡片被客户端拒绝时，内部笔记、等待或清空标注都不能算作用户看到了答复。服务会请求一条客户端支持的提示。Windows 后台输入只有在控件明确报告未接受文字时才等待新帧和已更新的控件表，最多等待五秒。写入时发生错误、超时或回执指向另一个输入框时会停止，避免重复提交。

## 开发核验

```sh
make venv
mkdir -p .scratch
.venv/bin/python scripts/bench_provider.py --profile ark --profile bailian
.venv/bin/python scripts/bench_speech.py --compare-endpoints > .scratch/endpoints.json
.venv/bin/python scripts/bench_regressions.py --speech-controls .scratch/endpoints.json
make test-python
app/scripts/test.sh
make test-clients
```

在 macOS 上进行跨平台类型检查可用 `make check-windows` 和 `make check-linux`。目标系统的安装和真实输入需要独立验证。上游的安装脚本、网站归属、发布密钥和仓库治理没有迁移。更新器只指向 Starixs，未配置信任公钥时不会下载。独立项目的原始许可与超出 MIT 的部分见 [NOTICE](../../NOTICE.md)。
