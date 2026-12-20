# StarDive 0.7.0 界面实现与检查

从[设计规范](README.md)和[基线清单](base-elements.csv)追溯到本版实现。原始表按代码位置统计，同一个控件的构造、颜色和布局会分别计数。下面的文件是核对入口，界面重排后没有逐行一一对应的关系。

共 5,164 个位置，33 个区域。316 个位置直接命中自定义组件映射，4,827 个位置按所属区域核对，9 个位置是共用逻辑，12 项为保留原貌的历史资料。

## 分区核对

| 区域与源码 | 基线位置数 | 本版处理 | 验证重点 |
|---|---:|---|---|
| [设置](../../app/Sources/FreefallApp/SettingsView.swift) | 502 | 侧栏、分区表单、当前服务信息。隐私和语音独立成页。 | 七页明暗预览、窗口尺寸 |
| [Agent Island](../../app/Sources/FreefallApp/AgentIsland.swift) | 439 | 同一入口承接唤起、倾听、执行、确认和停止。 | 短屏、键盘与语音审批 |
| [首次设置](../../app/Sources/FreefallApp/OnboardingView.swift) | 431 | 分两步配置模型与密钥、权限与共享范围。 | 重启恢复、必经步骤、读屏 |
| [Python 服务和命令行](../../src/freefall/cli.py) | 369 | 更新命令名、帮助、提示、应用检测和语音唤名，保留模块导入。 | 版本一致性、停止词及反例 |
| [账号和模型](../../app/Sources/FreefallApp/OnboardingAgentStep.swift) | 304 | 突出豆包和方舟；其他模型、订阅账号、离线体验共用选择流程。 | 保存密钥、替换、拒绝、失联 |
| [标注和答案卡](../../app/Sources/FreefallClient/UI/DrawLayer.swift) | 297 | 双描边、双弧小标、数字标注、可滚动回答和复制。 | 命中区域、长文、链接不可点击 |
| [引导组件](../../app/Sources/FreefallApp/OnboardingStyle.swift) | 291 | 分段选择、按键、下载进度及状态标识。 | 文字对比、焦点、VoiceOver 提示 |
| [语音设置](../../app/Sources/FreefallApp/SettingsVoice.swift) | 261 | 麦克风、语言、本机模型、连续语音与本机朗读。 | 下载取消、断线恢复、无音频 |
| [引导插图](../../app/Sources/FreefallApp/OnboardingArt.swift) | 250 | 双弧模型、共享范围、授权进度及模拟通讯录。 | 静态图与本机预演 |
| [指针与确认](../../app/Sources/FreefallClient/UI/BuddyViews.swift) | 238 | 岛内显示确认，桌面指针仅标出操作和指认落点。 | 超时、命中、注入阻断、首击保护 |
| [预览与演示](../../app/Sources/FreefallApp/CatalogRender.swift) | 231 | 离屏渲染与独立模拟数据。 | 深浅色、中英文、空状态与错误 |
| [通用控件](../../app/Sources/FreefallApp/Components.swift) | 169 | 按钮、图标键、开关、输入、模式选择和状态。 | 锁定前台模式、按下与禁用 |
| [任务记录](../../app/Sources/FreefallApp/HistoryView.swift) | 166 | 回顾交办事项、结果、涉及的应用与审批。 | 旧记录缺失字段、搜索与复制 |
| [连续语音](../../app/Sources/FreefallApp/IslandSession.swift) | 165 | 随岛唤起，保留文字和单句提问入口。 | 连接、关麦、重试、审批超时 |
| [颜色字体与动效](../../app/Sources/FreefallClient/UI/Theme.swift) | 164 | 共用色板、字体、圆角及减少动态效果。 | 明暗配对和文字对比 |
| [系统回执与诊断](../../app/Sources/FreefallCore/InputReadiness.swift) | 160 | 区分应用和终端授权，保留外部错误原文。 | 权限就绪、诊断脱敏 |
| [应用窗口与菜单](../../app/Sources/FreefallApp/main.swift) | 98 | 单色菜单栏标志、带图标的菜单和沉浸式标题栏。 | 原生窗口、快捷键和备用面板 |
| [测试窗口](../../app/Sources/FixtureApp/main.swift) | 93 | 重绘搜索、结果和按钮，保留可访问名称与固定定位。 | 离屏模拟控件与标注 |
| [桌面覆盖层](../../app/Sources/FreefallClient/UI/Overlay.swift) | 85 | 按可用显示区域摆放，边缘折返，隐藏指针后仍能确认。 | 双屏归属、屏幕边缘、点击穿透 |
| [Windows 安装与入口](../../clients/windows/packaging/StarDive.wxs) | 80 | 独立安装标识、快捷方式、图标、横幅、完成页和启动提示。 | WiX 资源、MSI 文件与卸载 |
| [macOS 安装与授权](../../app/Resources/StarDive-Info.plist) | 76 | 独立包标识、服务标识、应用目录和双语权限说明。 | 构建、自检、升级、回退 |
| [共享与授权](../../app/Sources/FreefallApp/ShareView.swift) | 64 | 用独立面板列出接收方、内容和共享范围。 | 范围切换、未确认禁止发送 |
| [应用图标](../../app/scripts/make_icon.swift) | 41 | 原生路径与 Blender 渲染，生成 ICNS、ICO、SVG、BMP 和预览。 | 小尺寸、分辨率与文件头 |
| [Rust 客户端](../../clients/core/src/runner.rs) | 36 | 单独的帮助页与版本查询，保留程序输出和协议。 | 跨目标编译、模拟客户端 |
| [Linux 安装与入口](../../clients/linux/packaging/build-appimage.sh) | 36 | 桌面名称、中文说明、图标、入口和 portal 标识。 | AppRun、信号、PipeWire 依赖 |
| [诊断与更新](../../app/Sources/FreefallApp/UpdateController.swift) | 19 | 菜单状态、下载与重启确认、失败后回退。 | 本地模拟发布与损坏包拒绝 |
| [图形资产](../../app/Resources/StarDive/Orbit.png) | 18 | 替换首页及安装图形，移除旧版推广图。 | 检查图标与首页文件 |
| [任务状态和提示](../../app/Sources/FreefallApp/AppState.swift) | 18 | 显示共享目标、收音与停止状态，按会话记录结果。 | 麦克风警示、语音中断、任务回执 |
| [Windows 命令行](../../clients/windows/src/lib.rs) | 15 | 新可执行文件名、共享说明、停止提示及服务连接说明。 | 模拟请求、真实后端由 Windows CI 执行 |
| [快捷键录制](../../app/Sources/FreefallApp/ShortcutRecorder.swift) | 13 | 录制态键帽、冲突反馈、取消和清除。 | 系统保留组合键和重复组合 |
| [辅助命令行](../../app/Sources/stardive-client/main.swift) | 13 | 更新工具名称与命令行提示。 | 帮助、诊断、绘制和更新测试 |
| [历史实测](../../docs/seeddive/DEMO.md) | 12 | 原始录像、截屏和测试数据作为历史记录保留。 | 独立标注版本，不归入新界面 |
| [Linux 命令行](../../clients/linux/src/lib.rs) | 10 | 新可执行文件名、选项、终端授权和错误信息。 | 模拟请求、X11 和 AT-SPI 由 Linux CI 执行 |

## 组件对应关系

共 39 个旧名称、37 个新定义。键帽与模式选择分别合并为跨页面共用的组件。脚本检查新定义、引用和旧定义是否残留。实际布局另用离屏窗口和系统控件测试。

| 基线名称 | 新定义 | 对应位置 |
|---|---|---:|
| `DropMark` | [SeedMark](../../app/Sources/FreefallClient/UI/SeedMark.swift#L26) | 5 |
| `Keycap` | [SeedKeycap](../../app/Sources/FreefallApp/Components.swift#L8) | 6 |
| `ModeSegments` | [ModeRail](../../app/Sources/FreefallApp/Components.swift#L54) | 3 |
| `StepGlyph` | [ActionGlyph](../../app/Sources/FreefallApp/Components.swift#L104) | 4 |
| `SectionHeader` | [SectionTitle](../../app/Sources/FreefallApp/Components.swift#L136) | 4 |
| `PrimaryButton` | [SeedPrimaryButton](../../app/Sources/FreefallApp/Components.swift#L149) | 3 |
| `SecondaryButton` | [SeedSecondaryButton](../../app/Sources/FreefallApp/Components.swift#L164) | 7 |
| `LinkButton` | [SeedActionLink](../../app/Sources/FreefallApp/Components.swift#L180) | 18 |
| `CanopySwitch` | [SeedSwitch](../../app/Sources/FreefallApp/Components.swift#L218) | 2 |
| `FormHeader` | [SeedFormCaption](../../app/Sources/FreefallApp/Components.swift#L242) | 21 |
| `DropShape` | [SeedOrbit](../../app/Sources/FreefallClient/UI/SeedMark.swift#L7) | 8 |
| `BuddyGlyph` | [PointerMedallion](../../app/Sources/FreefallClient/UI/BuddyViews.swift#L21) | 2 |
| `BuddyView` | [GuidePointer](../../app/Sources/FreefallClient/UI/BuddyViews.swift#L51) | 5 |
| `ShimmerBand` | [PulseTrace](../../app/Sources/FreefallClient/UI/BuddyViews.swift#L39) | 2 |
| `LabelPill` | [ActivityBadge](../../app/Sources/FreefallClient/UI/BuddyViews.swift#L93) | 3 |
| `ConfirmPill` | [DecisionBar](../../app/Sources/FreefallClient/UI/BuddyViews.swift#L140) | 2 |
| `PillTextButton` | [DecisionButton](../../app/Sources/FreefallClient/UI/BuddyViews.swift#L202) | 3 |
| `BubbleShape` | [CaptionOutline](../../app/Sources/FreefallClient/UI/BuddyViews.swift#L213) | 2 |
| `SpeechBubble` | [VoiceCaption](../../app/Sources/FreefallClient/UI/BuddyViews.swift#L222) | 2 |
| `FloatingSurface` | [LayeredPanel](../../app/Sources/FreefallClient/UI/Theme.swift#L198) | 2 |
| `ArkModes` | [ModeRail](../../app/Sources/FreefallApp/Components.swift#L54) | 2 |
| `ArkMicLevel` | [IslandMark](../../app/Sources/FreefallApp/IslandMark.swift) | 2 |
| `OB` | [SetupTheme](../../app/Sources/FreefallApp/OnboardingStyle.swift#L9) | 141 |
| `OBProgressBar` | [SetupProgressBar](../../app/Sources/FreefallApp/OnboardingVoiceStep.swift#L183) | 2 |
| `SkyChip` | [ScopeChip](../../app/Sources/FreefallApp/OnboardingArt.swift#L45) | 3 |
| `MiniWindow` | [PreviewSurface](../../app/Sources/FreefallApp/OnboardingArt.swift#L56) | 2 |
| `ShareArt` | [ScopeIllustration](../../app/Sources/FreefallApp/OnboardingArt.swift#L72) | 2 |
| `PermissionsArt` | [PermissionIllustration](../../app/Sources/FreefallApp/OnboardingArt.swift#L100) | 2 |
| `PracticeStage` | [PracticeScene](../../app/Sources/FreefallApp/OnboardingArt.swift#L124) | 2 |
| `OBFieldLook` | [SetupField](../../app/Sources/FreefallApp/OnboardingView.swift#L599) | 4 |
| `OBChoiceCard` | [SetupChoice](../../app/Sources/FreefallApp/OnboardingStyle.swift#L141) | 1 |
| `OBSegments` | [SetupSegments](../../app/Sources/FreefallApp/OnboardingStyle.swift#L174) | 5 |
| `OBSwitch` | [SetupSwitch](../../app/Sources/FreefallApp/OnboardingStyle.swift#L217) | 4 |
| `OBStatusTag` | [SetupStatus](../../app/Sources/FreefallApp/OnboardingStyle.swift#L234) | 7 |
| `OBKeycap` | [SeedKeycap](../../app/Sources/FreefallApp/Components.swift#L8) | 7 |
| `OBPrimaryButton` | [SetupPrimaryButton](../../app/Sources/FreefallApp/OnboardingStyle.swift#L121) | 3 |
| `OBSecondaryButton` | [SetupSecondaryButton](../../app/Sources/FreefallApp/OnboardingStyle.swift#L127) | 10 |
| `OBTextButton` | [SetupTextButton](../../app/Sources/FreefallApp/OnboardingStyle.swift#L133) | 10 |
| `Hatch` | [WaitPattern](../../app/Sources/FreefallApp/HistoryView.swift#L285) | 3 |

## 无需视觉替换的位置

下列位置因命名与控件或样式相同而被记录。保留逻辑可避免改变辅助功能查询、焦点与系统输入行为。

- [LiveSupport.swift](../../app/Sources/FreefallClient/LiveSupport.swift)　辅助功能焦点查询
- [Commands.swift](../../app/Sources/FreefallCore/Commands.swift)　协议中的绘制命令
- [ElementTable.swift](../../app/Sources/FreefallCore/ElementTable.swift)　控件表排序索引
- [input.rs](../../clients/windows/src/win/input.rs)　系统输入结构
- [terminal.py](../../src/freefall/safety/terminal.py)　终端输入回调
- [telemetry.py](../../src/freefall/telemetry.py)　运行日志写入失败回执

## 复现

在 macOS 的完整 Git 检出中，先运行 `python3 scripts/design/inventory.py` 读取基线语法树。只核对新组件和文件可直接从仓库根目录执行以下命令。

```sh
python3 scripts/design/verify.py --check
mkdir -p .scratch
python3 scripts/design/verify.py --check --csv .scratch/ui-check.csv
app/scripts/render-stardive.sh .scratch/visual-check
```

渲染命令只生成应用自己的模拟界面。系统隐私页、真实麦克风、网络模型和其他应用的执行结果不在截图验收范围内。安装器、终端与正常用户流程各有独立测试。原生系统菜单及钥匙串面板继续由系统绘制。
