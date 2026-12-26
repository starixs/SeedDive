# StarDive Windows 桌面版（主分支）

从 `main` 自行构建的 Tauri 桌面版默认进入「自有密钥 / 本地模型 / 自定义」入口，支持本机或远程 Ollama、自定义 OpenAI 兼容服务（任意 Base URL + 可选 API Key）以及火山方舟、DeepSeek、千问、OpenAI、Anthropic、Gemini、OpenRouter 的自有 API Key 与可选自定义 Base URL。星图锐识账号为可选项，仅选择锐识服务时需要登录。官方安装包仅使用锐识账号和积分。[构建与验证](#本地构建与验证) · [使用步骤](#使用)

在[官方下载页](https://www.starixs.com/downloads/stardive)查看 EXE 版本。[旧版 0.0.6](../../windows-ui/README.md) 不支持锐识账号。MSI 用户请看[命令行版说明](../windows/README.md)。

双击便携目录中的 `StarDiveDesktop.exe`，保留同目录的 `bin`、`brain`、Python 文件与配置。系统需要 Windows x64 和 WebView2。程序启动后显示设置和小岛。关闭设置会保留托盘，选择「退出」才能关闭程序。

小岛收起时默认只显示当前状态。加载语音时显示旋转圆环，开始聆听或录音后改为橙色实心麦克风。背景在独立的画布绘制，文字和按钮保持原生网页渲染。透明区域的点击会交给下方窗口。将鼠标移到悬浮条上可查看详细信息和停止按钮。输入指令时移开鼠标，输入框会保持展开。Windows 开启减少动画后，圆环和展开动效会停用。

## 点击反馈与本地计时

前台操作的玻璃光标跟随系统鼠标位置。按下前核对物理像素、目标窗口和用户接管状态。波纹表示执行端已返回点击回执，应用是否完成还要看操作后的新画面。后台操作仍可显示位置提示，不移动系统鼠标。

桌面版在本机服务目录的 `.stardive/timelines` 下保留最近 12 次运行的时序文件。按 `cmd_id` 核对派发、落点检查、按下和回执。`at_ms` 从运行开始计时，`delta_ms` 表示相邻事件间隔。事件不保存语音、指令原文、画面或光标坐标。

如需跨重启复盘，开发者可在编译前将 `STARDIVE_PRIVATE_LOG_DIR` 指向仓库外已创建、仅当前用户可访问的绝对目录。该选项默认关闭，仅供本机诊断构建。每次会话追加一份 JSONL，包含转写、模型请求、动作回执、对话角色与界面绘制时间，不保存正文。上传完成指客户端写完请求体，界面可见时间不能证明用户已经看到内容。诊断文件不会自动轮换，用完请自行清理，勿分发带个人路径的构建。

## 朗读回复

在「模型与语音 → 语音」开启「朗读回复」，即可听到语音回复。文字任务和按句处理使用 Windows 本机声音，实时音视频播放服务返回的音频。默认关闭，沿用已有的文字朗读偏好。关闭后仍会显示文字，不会结束通话。声音和语速设置只影响本机朗读。按 Esc 可停止当前朗读。

「试听」只读固定示例，不打开麦克风。只列出本机安装的声音，没有可用声音时请在 Windows 语音设置中安装语音包。朗读不另行调用云端语音合成服务。

## 本机人声与个人声纹

Windows 语音输入使用 WebView2 的回声消除、噪声抑制和自动增益请求。具体效果取决于音频设备与 WebView2。
单次转写时，在「正在连接麦克风」阶段再次点麦克风即可取消。看到「正在听」后再次点击会结束录音并转写。要丢弃录音，请点「停止」。
连续语音等待麦克风授权时，点「停止」即可改用文字或重新发起通话。之后再允许上一次的麦克风请求，也不会启动已取消的通话。
构建时下载并校验 Silero VAD，在本机检测人声。所选麦克风断开时，请重新连接设备或在语音设置中改选「系统默认」。

选择锐识云端转写和连续语音后，客户端根据登录账号返回的实时权限自动选择通道。未开通时按句处理。已开通时本机检测到说话后才连接锐识，转发声音和所选画面，包括开口前最多半秒的声音。实时通话按时长计费，语音回复结束后静默约 5 秒断开语音连接，进行中的任务继续。停用朗读不会停止计费，要结束共享请停止通话。

账号页可以在浏览器登录、取消登录、刷新积分和打开充值页面。检查更新时图形版核对独立的 Windows EXE 签名清单，后台热更新仍使用公共更新源。
锐识在起音时暂停派发，核对有效转写后才中断原任务。用户停止和键鼠接管保持独立。

「模型与语音 → 语音 → 个人声纹」由单次录音与连续语音统一共用，默认关闭。点击录制后按需下载 `ERes2NetV2`（68.1 MB）到用户目录的 `models/speaker-eres2netv2-v1`，校验值在 `src/freefall/audio/speaker_embedding.py`；流式人声检测由安装包内置的 `FireRedVAD`（`brain/models/firered-vad/`）在本地运行，零降级。
准备模型不会录音。点击「开始录制」后独自朗读 10 秒，取消或离开页面会释放麦克风。
本机用 Windows DPAPI 加密保存一份统一声纹向量（`%LOCALAPPDATA%\StarDiveIslandTest007\Service\.stardive\speaker-eres2netv2-v1.bin`），原始样本不落盘。关闭开关保留档案，确认删除移除档案并同步清理历史旧档案。录音样本和声纹特征不会交给云端。

启用后，按原语音服务的共享范围发送通过核对的语音。多人或过短的片段可能被漏听，混音和录音回放可能被误接受。
声纹不能用来授权，紧急停止仍可点停止或连按两次 Esc。

离线检查使用 `tests/settings.cjs` 的模拟界面、`tests/voice_filter.py` 的合成音频和仓库
`tests/test_ark_live.py` 的模拟转写与任务。不可将这些结果当成真人麦克风或云端语音验收。

## 任务模型与语音服务

在「模型与语音 → 模型与服务」选择任务模型。自编译版与官方版分别保存模型选择和共享范围，切换版本时请重新核对。

- **本机 Ollama / 本地兼容服务**　启动 Ollama、LM Studio、llama-server 或 vLLM，在设置中填写已安装且支持看图的模型名称，例如 `qwen3-vl:4b-instruct`。服务地址留空默认连接 `http://localhost:11434/v1`，也支持自定义本地或 HTTPS 远程地址。
- **自定义（OpenAI 兼容）**　填写兼容服务（中转站、自建网关、vLLM、OneAPI 等）的 `/v1` 地址或完整的 `/v1/chat/completions` 地址和模型 ID。验证连接时会查询同一路径前缀下的 `/models`，保留网关查询参数。API Key 为可选，无鉴权服务可留空验证和使用。
- **自备 API Key**　支持火山方舟北京区、DeepSeek、千问、OpenAI、Anthropic、Gemini、OpenRouter，可自定义模型 ID 与可选自定义接口地址（Base URL）。密钥由 Windows DPAPI 分别加密。手动验证时经确认后只查询模型列表。执行任务时，指令、所选画面和控件信息会直接发送给所选服务，费用由该服务收取。
- **星图锐识（可选）**　开源版中的可选接入方式，登录锐识账号使用网关的 `doubao-seed-2-2-turbo`，可能消耗锐识积分。官方版仅提供此入口，不读取或删除已保存的第三方密钥。

本机 Ollama 和自备密钥支持文字任务和本机单次语音转写。连续语音和锐识云端转写需要选择星图锐识并登录。
语音设置中的麦克风选择应用于下一次录音、声纹录入和通话。指定设备不可用时请重新选择，不会自动换到其他设备。设备标识只在本机 WebView 中使用。

在「模型与语音 → 语音」分别选择语音服务和交互方式。单次录音和连续语音均可选本机识别或锐识转写。本机默认使用内置 SenseVoice。千问 Qwen3-ASR 0.6B、1.7B 权重不随安装包分发，选择时仅检查本机状态。点击下载后才会向 Hugging Face 请求固定版本的社区 ONNX 文件，逐文件校验 SHA-256，再由 sherpa-onnx 加载。0.6B 可复制校验相符的 Blurt 缓存。千问自动识别语言，连续语音的本机预览仍使用 SenseVoice。

本机识别失败不会把录音转发给云端。连续语音需要登录锐识，按授权发送任务文字、画面和控件。支持前台（默认）和后台模式，支持静默超时自动暂停聆听并关麦（默认 5 分钟，可在语音设置中调整或关闭），点击停止或连按两次 Esc 结束。单次录音还可用本机 Whisper 服务，需要先启动兼容服务，固定使用 `http://127.0.0.1:8178/v1/audio/transcriptions`。

### 说话人校验（Windows 试用版）

在「模型与语音 → 语音 → 连续语音 · 锐识网关」选择模式。只对新通话生效。键盘和单次转写不使用此过滤器。

- **仅本次通话**默认开启。开始后请先独自说一句完整的指令。锁定前，足够长的候选语音会交给原有网关转写并判断是否在对助手说话。首条有效指令的说话人成为本次参考，结束通话即清除。旁人先说出有效指令也可能被锁定，遇到这种情况请停止并重开。
- **使用本机声纹**需要独自连续朗读 10 秒。声纹向量由当前 Windows 用户的 DPAPI 加密，存放在 `%LOCALAPPDATA%\StarDiveIslandTest007\Service\.stardive\speaker-eres2netv2-v1.bin`，与单次转写及本机同一 Windows 用户的锐识账号共用。原始录音不写入文件。选择「删除声纹」并再次确认可移除它。关闭校验不会删除已保存的声纹。
- **关闭校验**沿用原有网关语音流程。校验启用时，Silero VAD 检测语音，CAM++ 在本地计算相似度。已锁定后，不匹配的独立语句不送网关。等待校验时会暂缓下一次键鼠操作，并在继续前核对画面。若转写期间又说话，最多合并四段中的有效指令。

此功能不能验证真实身份或分离同时说话的声音。短句、回放、重叠说话和环境噪声都可能误判。语音停止也受识别影响，紧急停止请连按两次 Esc 或点停止。原有共享、授权及任务执行规则不变。

### 前台应用启动和操作复查

在已授权的整屏前台模式，锐识连续语音正式转写后，明确的打开应用、切换应用和滚动口令可复用 Instant 本地解析。复合任务仍交给规划模型。共享范围、语音校验、风险判断和紧急停止保持有效。

客户端按 Windows 应用列表的完整显示名称匹配应用。只有位于所选显示器的前台窗口与目标一致才确认打开。没有唯一匹配、未确认焦点或用户接管时停止，不补发启动。原生启动不接受模型提供的路径、网址、参数或文件夹。单应用与后台模式不会用该能力切出当前窗口。

标准输入框的 UIA 聚焦、写入会回读焦点或非密码字段的值。未能确认时停止，不重复写入。普通定时 `wait` 仍按指令执行，整屏画面变化复查沿用共用后台。

## 使用

1. 在「模型与语音 → 模型与服务」确认任务接收方。使用锐识时请登录账号。退出账号也会影响共用登录状态的旧测试版。
2. 在「隐私与安全」选择整块显示器，或选择一个可见进程。切换到单应用或重新选择屏幕时，需要明确选择目标。如果目标已失效，本次任务停止。
3. 默认前台模式（使用真实键鼠，响应物理接管与双击 Esc）。后台操作通过 UI Automation 和窗口消息工作。整屏后台需要先点击目标再输入，滚动不会授权后续键盘输入。敏感操作确认默认开启，两个版本分别保存选择。旧版保存的关闭状态可能来自默认值，升级后会先询问，请在「隐私与安全 → 安全」复核。普通任务默认等待 3 秒，可调 1–10 秒，实时语音最多等待 30 秒。服务端要求的时间更短时按较短时间等待。确认卡出现后前半秒不能批准，超时自动拒绝。管理员窗口、使用自定义输入的游戏和部分浏览器控件可能拒绝后台消息。
4. 点击小岛键盘或按 Ctrl + Shift + Space，先核对共享范围和服务，输入后回车提交。使用本机 SenseVoice 时录音在本机转写，切到锐识转写则单独确认。转写文本可先编辑。
5. 运行任务期间可用小岛、托盘「停止」或连按两次 Esc。管理员窗口可能拦截 Esc。停止不能撤销已执行的操作。

在「通用与快捷键 → 快捷键」可修改连续语音开关。Windows 用于新建、切换和关闭虚拟桌面的 Win + Ctrl + D、←、→、F4 组合不可用作语音快捷键。旧设置若使用这些组合，启动时会回到默认的左 Shift + Z。

## 本机记忆与应用备注

在「隐私与安全 → 隐私与共享」管理记忆。锐识网关和火山方舟各自使用独立的本机记忆，默认开启。开启时，任务模型会收到记忆摘要和可用的近期上下文。请勿在偏好或备注中填写凭据和敏感信息。

- **近期上下文**。在相同服务和共享目标下，可以追问刚才的操作结果。执行模式只沿用同模式的最近 6 条任务，每条从记录结果时起算 30 分钟。后续追问不会为旧结果续期。完全退出 StarDive 会丢弃这些结果。
- **重启后保留的记忆**。最多保存 12 条用户发起的任务和 12 条偏好，每条最多 200 字符。可以在小岛输入「请记住，默认用中文回复」，也可以手动添加偏好。摘要优先包含偏好，最多 1,500 字符。关闭开关会停止记录和使用。已有条目可逐条删除或清空。清空不会改变开关状态。
- **数据范围**。任务和偏好使用当前 Windows 用户的 DPAPI 加密，位于 `%LOCALAPPDATA%\StarDiveIslandTest007\Service\.stardive` 下的 `memory-raixis.bin` 或 `memory-ark.bin`。同一 Windows 用户切换同一服务的账号时仍共用这份记忆。
- **应用备注**。在正在运行的应用中选择一个，添加单行备注。备注单独保存在同目录的 `app-notes.json`，仅在应用名称匹配前台或指定目标时使用。不同服务共用备注，关闭或清空本机记忆后仍会使用匹配的备注。可按应用移除。

## 结构

- Tauri 2 独立工作区、WebView2 本地页面、托盘和快捷键放在 `src-tauri` 与 `ui`。结构参考 [freefall-windows](https://github.com/lingdujieshuo/freefall-windows/tree/c82914b05135a308e14cb09ea63f05deb3792c80/clients/windows-app)。图标来自本仓库。图形入口不加载 WPF。
- `bridge.py` 用独立管道启动仓库的 Python 服务和 Rust 控制客户端，检查一次性所有者证明和唯一接收方。操作确认沿用本机安全设置。模型输出作为数据呈现。子进程继承的模型配置由 Rust 启动器清理。
- `native.py` 枚举物理显示器和应用实例。所选显示器绑定句柄和边界，单应用额外核对 PID 与进程启动时间。单应用捕获失败不会退回整屏。
- 原 `windows-ui` 的 WPF 代码和发布流程保留。便携版沿用原桌面配置模板，安装包复用 NSIS 脚本并使用独立安装目录。

## 本地构建与验证

在 Windows x64 上准备 PowerShell 7、Python 3.13、Rust MSVC、C++ 构建工具与 Windows SDK。在仓库根目录运行以下命令，输出目录须尚不存在。构建后可双击输出目录的 `StarDiveDesktop.exe`。

```powershell
$out = 'dist/StarDive-Windows'
& ./clients/windows-app/build.ps1 -Output $out -HostPython python
```

脚本默认构建未签名的自编译版，`-Profile release` 只决定优化级别。官方发布流程在构建前设置 `$env:STARDIVE_EDITION = 'official'`，将版本写入桌面程序和内置 Python 服务。运行时不能通过环境变量切换版本。

脚本从 `pyproject.toml` 读取版本。未指定 `-Brain` 时，优先使用 `clients/windows/packaging/out/stage/brain` 下已有的内嵌 Python 运行时，缺失时自动准备。构建会下载并校验缺少的说话人和人声检测模型。也可用 `-SpeakerModels` 指定包含模型和许可证的目录。

构建完成后，在同一 PowerShell 窗口运行离线检查。

```powershell
& "$out/brain/python/python.exe" -I -B -X utf8 -u clients/windows-app/tests/offline.py
cargo test --manifest-path clients/Cargo.toml --locked -p freefall-windows -p freefall-client-core --lib
cargo test --manifest-path clients/windows-app/src-tauri/Cargo.toml --locked --bin StarDiveDesktop confirmation::
python -X utf8 clients/windows-app/tests/approval.py
node clients/windows-app/tests/compose.cjs
# 使用安装了 Playwright 的环境，将模拟设置页和小岛截图存入已有的验收目录。
node clients/windows-app/tests/settings.cjs $evidence
node clients/windows-app/tests/confirmation.cjs $evidence
```

测试说话人校验时，另将 [sherpa-onnx 说话人模型发布页](https://github.com/k2-fsa/sherpa-onnx/releases/tag/speaker-recongition-models)中 fangjun、leijun、liudehua 的 14 个测试 WAV 放到 `.scratch/voice-tests`。用便携包的 `brain/python/python.exe -I -B -X utf8` 分别运行 `clients/windows-app/tests/speaker_session.py` 和 `clients/windows-app/tests/speaker_pipe.py`。仅使用公开录音和临时配置，网关及任务为测试替身。录音不包含在便携包里。

`tests/webview.cjs` 使用本机 Playwright 和临时 WebView2 用户目录。传入便携目录、尚不存在的配置目录、截图输出目录。仅在没有其他 Tauri 实例时运行。它只操作测试界面。

`tests/vision.py` 仅在用户授权的空闲桌面上运行。先在专门的测试副本中把内嵌 python.exe 复制成同目录的 VisionSample0.exe 和 VisionSample1.exe，设置进程级 STARDIVE_TEST_BACKGROUND=1。用该副本内嵌 Python 加 -I -B 运行脚本并分别传入 full、private、stop。样例会短暂覆盖主屏。测试专用本地颜色检测器只读内存帧，不依赖云模型。不要把这个测试当作锐识模型验收。

## 本地安装包

使用 PowerShell 7 和 NSIS 3，将 makensis.exe 放入 PATH。仅从刚构建、可信且未经运行的便携目录打包，输出文件必须位于该目录之外且尚不存在。在上面的构建命令后运行以下命令。

~~~powershell
& ./windows-ui/package.ps1 -CaptionStage $out -CaptionOutput 'dist/StarDive-Caption-Setup.exe'
~~~

生成当前用户安装程序和 SHA-256 校验文件，不签名、不发布。安装目标机仍需 WebView2。离线用例覆盖合成画面和模拟回执，混合 DPI、真实语音打断和各应用的窗口关闭效果需要实机复核。
