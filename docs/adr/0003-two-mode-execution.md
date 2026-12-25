# 收敛为前台（默认）与后台双模式执行

StarDive 原先维护四种执行模式（`dry-run`、`guide`、`background`、`drive`），并在协议、Python 网关、macOS Swift、Windows 与 Linux 客户端叠加了 `drive_consent` 二次锁、`forcedMode` / `effectiveMode`、`guide_points` 翼尖指点、`guide_history` 与 `DryRunOnly` 等耦合状态。这组状态让同一请求在入口、会话和执行端出现多套真源，并引入大量只在旧模式下触发的分支与特例。

## 决策

1. **只保留两种规范执行模式，默认前台**：
   - `drive`（默认）：前台真实键鼠输入，响应物理接管和双击 Esc。
   - `background`：后台 AX/UIA 或进程定向输入，不移动系统光标，不得自动切到前台。
   - 协议定义 `x-modes: ["drive", "background"]`、`x-default-mode: "drive"`。Python 侧由 [`src/freefall/modes.py`](../../src/freefall/modes.py) 提供唯一 `ExecutionMode` 与严格边界解析 `parse_mode`；Swift (`InputMode`) 与 Rust (`Mode`) 对齐两态枚举。持久化读取到历史 `guide` 或 `dry-run` 时，在客户端本地加载边界迁移为 `drive`；跨进程协议边界直接拒绝未知或已移除模式。
2. **完全移除 `guide` 与 `dry-run` 模式链路**：
   - 移除 `guide` 专属提示词、动词白名单（`GUIDE_VERBS`）、拒绝分支、翼尖指点（`guide_points` / `QuestionGesture`）与 `guide_history`。
   - 移除 `dry-run` 协议模式、`DryRunOnly` 异常与静默改写；离线测试、首看演示与 `--self-test` 改为显式注入本地记录后端（Python `RecordingBackend`、Swift `RecordingPoster` + 非协议内部开关 `recordInputOnly`、Rust `--fake` 替身后端），不在运行时伪造模式。
3. **移除 `drive_consent` / `driveConsent` 二次模式锁**：
   - 移除协议、Python、Swift、Rust 与 Windows 桌面版中的 `drive_consent` 二次开关及锁定 UI。
   - 保留系统权限检查、共享范围与接收方确认（Disclosure）、高危操作确认（`confirmations`）、物理接管与双击 Esc 急停。
4. **保留屏幕标注与快脑只读防线**：
   - 保留 `ink.draw`、`ink.norm1000`、`DrawOverlay`、`draw` / `draw.event` 与 `answer.insert`，使其在前台和后台模式下均可正常标注和回答。
   - 保留 [ADR 0002](0002-mac-fastbrain-audio.md) 的 `readonly_mode` 服务端 + 客户端双端硬拒绝防线，不再与已删除的 `guide` / `dry-run` 模式耦合。

## 验收与尚未覆盖

- 协议与跨端一致性：`make test-protocol`（[`test_protocol_spec.py`](../../tests/test_protocol_spec.py)、[`ProtocolSpecTests.swift`](../../app/Tests/FreefallCoreTests/ProtocolSpecTests.swift)、[`clients/protocol/tests/spec.rs`](../../clients/protocol/tests/spec.rs)、[`clients/core/tests/spec.rs`](../../clients/core/tests/spec.rs)）、`make test-lines-parity`、`make test-gate-parity`。
- 模式单一真源与全栈离线回归：[`tests/test_modes.py`](../../tests/test_modes.py)、[`tests/test_annotations.py`](../../tests/test_annotations.py)、完整 `pytest`、macOS `app/scripts/test.sh`、Rust `cargo test --locked --manifest-path clients/Cargo.toml` 与 Windows 桌面版离线检查。
- 尚未覆盖：Windows 真机 WebView2 / `winreg` 集成测试、Linux Xvfb/Wayland 实机联测，以及 macOS 真实打包应用的界面手测与第三方应用真机点击验收。
