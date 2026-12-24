# macOS 快脑默认纯音频输入、20 毫秒分包、控制契约与 0..1000 坐标系

本决策冻结 macOS × 快脑（`qwen-direct:*` 与 `raixis-realtime:qwen3.8-omni-flash-realtime`）专线 Phase F0 的音频模式、分包粒度、跨端协议控制字段与单一坐标系边界。规划与桌面执行的基础边界仍遵守 [原生输入决策](0001-native-input.md)。

## 边界

- **快脑默认 Audio In Only**：全部 Skydive 快脑后端默认纯音频输入，关闭下行语音播报，改由灵动岛流式字幕与叠加层提供视觉反馈。macOS 客户端在 `live.start` 对所有快脑后端固定发送 `speak: false`，并在快脑会话期间丢弃下行 `.voice` PCM 帧且不驱动本地朗读；本地 Python 网关在快脑路径固定 `speak=False` 且上游 WS `modalities` 锁定 `["text"]`。语音播报与 `PlaybackEcho` 仅保留给显式开启播音的非快脑会话（如 Seed-Realtime 或陪聊模式）。
- **保 48 kHz A2DP 蓝牙音质**：macOS 采麦继续通过 `AVAudioEngine` 硬件输入格式采集并经 `PCMConverter` 重采样为 24 kHz 单声道 PCM16，不启用 `VoiceProcessingIO`，避免强制触发蓝牙 HFP 降采样与回声自打断。
- **端侧与本地网关职责切分**：macOS Swift 客户端负责采麦、20 ms 固定分包、13 字节二进制帧头封装（`>BdI`）、`CGEventTap` 物理接管、叠加层绘制及落键前本地终审闸；Python 本地网关负责音频门控、VAD、声纹校验、语义 EOU、双轨仲裁、快脑 WS 会话与上下文冷热存储。同一职责不跨端重复维护。
- **PCMChunker 统一 20 ms 分包**：`PCMChunker` 默认 `chunkMs = 20`（24 kHz 下 480 samples / 960 bytes little-endian PCM16），与 Python 侧 16 kHz 20 ms（640 bytes）音频分帧 1:1 对齐，消除原 40 ms 默认分包带来的额外首包缓冲。`PlaybackEcho` 维持 480..960 samples 兼容窗口，不破坏非快脑回声扣减路径。
- **协议 v1 动作控制字段（向后兼容）**：`protocol/freefall-protocol.v1.json` 在 `Commands` 与 `WireCommand` 增补可选控制字段 `frame_ts`（源画面时间戳，用于本地 `frame_ts < last_interrupt_ts` 过期拦截）、`epoch`（单调递增仲裁代际，丢弃过时代际回包）、`elapsed_credit_ms`（`wait` 扣除已经过耗时）与 `readonly_mode`（只读能力锁，客户端硬拒绝可变键鼠动作）。旧客户端可忽略这些可选字段；严格守卫的 `private_click_seq`、`single_window` 与 Windows `after_click` 路径禁止混入上述字段，保留原有白名单与零降级约束。
- **快脑链路 100% 收敛 `0..1000` 坐标系**：发往快脑模型的系统提示、每步元信息、指针坐标与历史回执严禁暴露物理像素宽高（如 `1088x704`），全程仅使用 `0..1000` 归一化网格。协议 `ink.draw` 增补可选 `coord_space`（`"pixels"` | `"norm_1000"`）、`frame_ts` 与 `epoch`，并新增能力位 `ink.norm1000`；声明该能力的客户端直接接收 `0..1000` 标注坐标并由客户端单次映射到全局显示坐标，旧客户端保留像素坐标回退。快脑向共享执行通道 `computer.commands` 下发动作时，仅在网关边界单次转换以兼容共享安全闸与跨端执行器，像素值不回流给模型。

## 验收与尚未覆盖

- 跨端协议契约：`make test-protocol`（[test_protocol_spec.py](../../tests/test_protocol_spec.py)、[ProtocolSpecTests.swift](../../app/Tests/FreefallCoreTests/ProtocolSpecTests.swift)、[core spec.rs](../../clients/core/tests/spec.rs)、[protocol spec.rs](../../clients/protocol/tests/spec.rs)）、`make test-lines-parity` 与 `make test-gate-parity`。
- 20 ms 分包与纯音频输入：[ClientTests.swift](../../app/Tests/FreefallClientTests/ClientTests.swift)、[RecordingLifecycleTests.swift](../../app/Tests/FreefallClientTests/RecordingLifecycleTests.swift)、[HeadlessLiveTests.swift](../../app/Tests/FreefallClientTests/HeadlessLiveTests.swift) 与 [ListeningAudioWatchTests.swift](../../app/Tests/FreefallAppTests/ListeningAudioWatchTests.swift)。
- 快脑 `0..1000` 坐标收敛与控制字段透传：[test_fastbrain_f0_contract.py](../../tests/test_fastbrain_f0_contract.py)、[test_skydive_core.py](../../tests/test_skydive_core.py)、[test_qwen_direct_session.py](../../tests/test_qwen_direct_session.py) 与 [GuideTests.swift](../../app/Tests/FreefallClientTests/GuideTests.swift)。
- 尚未覆盖：2 态零上传音频门、Silero ONNX、Mac CAM++ 与独立 `LazyTransport` 归 Phase F1；动态 EOU 与双轨 4 分支仲裁归 Phase F2；Swift 侧完整 `frame_ts < last_interrupt_ts` 终审闸与 `sharingType = .none` 共享隐身归 Phase F3；蓝牙耳机 48 kHz A2DP 长稳与会议软件共享实测归 Phase F4 离线之外的真机验收。
