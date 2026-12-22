# StarDive Windows 本地测试版 0.0.7

双击便携目录中的 `StarDiveDesktop.exe`，保留同目录的 `bin`、`brain`、Python 文件与配置。系统需要 Windows x64 和 WebView2。程序启动后显示设置和小岛。关闭设置会保留托盘，选择「退出」才能关闭程序。

小岛收起时只显示圆环和当前状态。将鼠标移到小岛上可查看详细信息和停止按钮。输入指令时移开鼠标，输入框会保持展开。Windows 开启减少动画后，圆环和展开动效会停用。

## 点击反馈与本地计时

前台操作的玻璃光标跟随系统鼠标位置。按下前核对物理像素、目标窗口和用户接管状态。波纹表示执行端已返回点击回执，应用是否完成还要看操作后的新画面。后台操作和指导仍可显示位置提示，不移动系统鼠标。

桌面版在本机服务目录的 `.stardive/timelines` 下保留最近 12 次运行的时序文件。按 `cmd_id` 核对派发、落点检查、按下和回执。`at_ms` 从运行开始计时，`delta_ms` 表示相邻事件间隔。事件不保存语音、指令原文、画面或光标坐标。

## 本机人声与个人声纹

Windows 语音输入使用 WebView2 的回声消除、噪声抑制和自动增益请求。具体效果取决于音频设备与 WebView2。
构建时下载并校验 Silero VAD，在本机检测人声。单次转写和锐识连续语音按完整语句处理，连续语音沿用动态底噪检测并保留约半秒开头。
锐识在起音时暂停派发，核对有效转写后才中断原任务。用户停止和键鼠接管保持独立。

「模型与语音 → 语音 → 个人声纹」仅用于单次转写和豆包实时语音，默认关闭。锐识连续语音使用独立的说话人校验和原有档案。两个模型的声纹特征不能互换。点击「准备声纹模型」后，按需下载约 30 MB 的 CAM++ 和
Pyannote 模型到用户目录的 `.stardive/voice-filter-v1`，校验值在 `src/freefall/audio/windows_frontend.py`。
准备模型不会录音。点击「开始录制」后独自朗读 12 秒，取消或离开页面会释放麦克风。
本机用 Windows DPAPI 加密保存一份声纹向量，原始样本不落盘。每次录制成功后需要手动打开「只响应我的声音」。
关闭开关保留档案，确认删除移除档案，下载的通用模型保留。录音样本和声纹特征不会交给云端。

启用后，按原语音服务的共享范围发送通过核对的语音。多人或过短的片段可能被漏听，混音和录音回放可能被误接受。
声纹不能用来授权，紧急停止仍可点停止或连按两次 Esc。豆包实时语音按固定节奏输出带上下文的音频片段，
未通过的片段以等长静音代替。输入缓冲约 0.47 秒，启用声纹时约 1.24 秒，另计模型推理耗时。

离线检查使用 `tests/settings.cjs` 的模拟界面、`tests/voice_filter.py` 的合成音频和仓库
`tests/test_ark_live.py` 的模拟转写与任务。不可将这些结果当成真人麦克风或云端语音验收。

## 选择任务模型

在「模型与语音 → 模型与服务」选择任务模型。更换服务商对下一次任务生效。请求失败时不会切换到另一家服务。

- 「锐识网关」为初始选择。通过锐识账号使用 `doubao-seed-2-2-turbo`，可能消耗锐识积分。
- 如果旧配置选择了已移除的测试服务，请先重新选择服务。旧凭据仍在本机。不同便携包共用偏好和账号。
- 「火山方舟直连」使用北京区 `coze-2-2-turbo-261215`。输入自己有权使用的方舟 API Key 原文并保存。任务由方舟账号计费。保存只写入本机，无法证明密钥有效或账号已开通该模型。
- 保存后点击「验证密钥」并在系统对话框确认，可单独查询一次北京区模型列表。验证不发送屏幕或指令。模型列表返回 401 时请检查完整密钥、项目和 IP 限制。列表可见性和推理权限需要分别确认。
- 方舟密钥使用当前 Windows 用户的 DPAPI 加密，保存在 `%LOCALAPPDATA%\StarDiveIslandTest007\Service\.stardive\ark_key.bin`，与锐识登录凭据分开。点击「移除密钥」并确认可移除本机副本。更换或退出锐识账号不会移除方舟密钥。
- 锐识连续语音可选豆包播报，默认关闭。开启后将回复文字交给豆包语音直连合成，需要单独保存语音密钥，可能另行计费。
- 语音转写保持独立。要在输入任务前避免上传声音，请在「语音」中使用本机 SenseVoice。
- 选择「实时对话 · 豆包直连」需配合火山方舟直连和单独的豆包语音密钥。点击麦克风后持续传输所选画面和声音，最长 5 分钟。停止或双击 Esc 结束。前台整屏模式可执行语音任务。

### 说话人校验（Windows 试用版）

在「模型与语音 → 语音 → 连续语音 · 锐识网关」选择模式。只对新通话生效。键盘、本地转写和豆包直连不使用此过滤器。

- **仅本次通话**默认开启。开始后请先独自说一句完整的指令。锁定前，足够长的候选语音会交给原有网关转写并判断是否在对助手说话。首条有效指令的说话人成为本次参考，结束通话即清除。旁人先说出有效指令也可能被锁定，遇到这种情况请停止并重开。
- **使用本机声纹**需要点「录入 6 秒」并独自连续说话。声纹向量由当前 Windows 用户的 DPAPI 加密，存放在 `%LOCALAPPDATA%\StarDiveIslandTest007\Service\.stardive\speaker-cam-v1.bin`，与本机同一 Windows 用户的锐识账号共用。原始录音不写入文件。选择「删除本机声纹」并再次确认可移除它。关闭校验不会删除已保存的声纹。
- **关闭校验**沿用原有网关语音流程。校验启用时，Silero VAD 检测语音，CAM++ 在本地计算相似度。已锁定后，不匹配的独立语句不送网关。等待校验时会暂缓下一次键鼠操作，并在继续前核对画面。若转写期间又说话，最多合并四段中的有效指令。

此功能不能验证真实身份或分离同时说话的声音。短句、回放、重叠说话和环境噪声都可能误判。语音停止也受识别影响，紧急停止请连按两次 Esc 或点停止。原有共享、授权及任务执行规则不变。

整屏操作和单应用操作使用仓库的通用命令。Windows 客户端暂不支持通过 open 命令直接启动应用或文件夹。任务执行结果需要结合实际画面核实。

## 使用

1. 选择任务模型。若使用锐识，请刷新或登录账号。两个版本共用锐识登录状态，退出账号也会影响旧测试版。
2. 在「隐私与安全」选择整块显示器，或选择一个可见进程。切换到单应用或重新选择屏幕时，需要明确选择目标。如果目标已失效，本次任务停止。
3. 默认预演。后台操作通过 UI Automation 和窗口消息工作。整屏后台需要先点击目标再输入，滚动不会授权后续键盘输入。前台控制需先在设置中启用，在小岛核对范围和接收方后提交即授权本轮。敏感操作确认默认开启。管理员窗口、使用自定义输入的游戏和部分浏览器控件可能拒绝后台消息。
4. 点击小岛键盘或按 Ctrl + Shift + Space，先核对共享范围和服务，输入后回车提交。使用本机 SenseVoice 时录音在本机转写，切到锐识转写则单独确认。转写文本可先编辑。
5. 运行任务期间可用小岛、托盘「停止」或连按两次 Esc。管理员窗口可能拦截 Esc。停止不能撤销已执行的操作。

## 本机记忆与应用备注

在「隐私与安全 → 隐私与共享」管理记忆。锐识网关和火山方舟直连各有一份本机记忆，默认开启。开启时，任务模型会收到记忆摘要和可用的近期上下文。请勿在偏好或备注中填写凭据和敏感信息。

- **近期上下文**。在相同服务和共享目标下，可以追问刚才的操作结果。执行模式只沿用同模式的最近 6 条任务，每条从记录结果时起算 30 分钟。后续追问不会为旧结果续期。完全退出 StarDive 会丢弃这些结果。
- **重启后保留的记忆**。最多保存 12 条用户发起的任务和 12 条偏好，每条最多 200 字符。可以在小岛输入「请记住，默认用中文回复」，也可以手动添加偏好。摘要优先包含偏好，最多 1,500 字符。关闭开关会停止记录和使用。已有条目可逐条删除或清空。清空不会改变开关状态。
- **数据范围**。任务和偏好使用当前 Windows 用户的 DPAPI 加密，位于 `%LOCALAPPDATA%\StarDiveIslandTest007\Service\.stardive` 下的 `memory-raixis.bin` 和 `memory-ark.bin`。同一 Windows 用户切换同一服务的账号时仍共用这份记忆。
- **应用备注**。在正在运行的应用中选择一个，添加单行备注。备注单独保存在同目录的 `app-notes.json`，仅在应用名称匹配前台或指定目标时使用。不同服务共用备注，关闭或清空本机记忆后仍会使用匹配的备注。可按应用移除。

## 结构

- Tauri 2 独立工作区、WebView2 本地页面、托盘和快捷键放在 `src-tauri` 与 `ui`。结构参考 [freefall-windows](https://github.com/lingdujieshuo/freefall-windows/tree/c82914b05135a308e14cb09ea63f05deb3792c80/clients/windows-app)。图标来自本仓库。图形入口不加载 WPF。
- `bridge.py` 用独立管道启动仓库的 Python 服务和 Rust 控制客户端，检查一次性所有者证明和唯一接收方。操作确认沿用本机安全设置。模型输出作为数据呈现。子进程继承的模型配置由 Rust 启动器清理。
- `native.py` 枚举物理显示器和应用实例。所选显示器绑定句柄和边界，单应用额外核对 PID 与进程启动时间。单应用捕获失败不会退回整屏。
- 原 `windows-ui` 的 WPF 代码和发布流程保留。便携版沿用原桌面配置模板，安装包复用 NSIS 脚本并使用独立安装目录。

## 本地构建与验证

使用 PowerShell 7、Rust MSVC、Windows SDK 和已经准备好的可信 Windows 0.0.7 内嵌 Python 运行时。参数 Brain 指向包含 python 和 models 的目录。构建脚本复用依赖并单独复制本仓库 src/freefall，要求输出目录未被占用。产物使用本地 dev 配置，未经签名。

```powershell
# 先按下方说明准备本地模型。
$runtime = 'clients/windows/packaging/out/stage/brain'
$out = 'dist/StarDive-Windows-0.0.7-Tauri'
& ./clients/windows-app/build.ps1 -Brain $runtime -Output $out
& "$out/brain/python/python.exe" -I -B -X utf8 -u clients/windows-app/tests/offline.py
cargo test --manifest-path clients/Cargo.toml --locked -p freefall-windows -p freefall-client-core --lib
```

把 [sherpa-onnx 说话人模型发布页](https://github.com/k2-fsa/sherpa-onnx/releases/tag/speaker-recongition-models)的 `3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx`、[Silero VAD v5.1.2](https://github.com/snakers4/silero-vad/tree/v5.1.2) 的 `src/silero_vad/data/silero_vad.onnx` 和许可证（命名为 `SILERO-LICENSE.txt`）放在仓库的 `.scratch/voice-tests` 或用 `-SpeakerModels` 指定目录。构建时用内嵌 Python 核验模型摘要并加载。应用运行时不会自动下载。

离线验证时另将发布页中 fangjun、leijun、liudehua 的 14 个测试 WAV 放到 `.scratch/voice-tests`。用便携包的 `brain/python/python.exe -I -B -X utf8` 分别运行 `clients/windows-app/tests/speaker_session.py` 和 `clients/windows-app/tests/speaker_pipe.py`。仅使用公开录音和临时配置，网关及任务为测试替身。录音不包含在便携包里。

`tests/webview.cjs` 使用本机 Playwright 和临时 WebView2 用户目录。传入便携目录、尚不存在的配置目录、截图输出目录。仅在没有其他 Tauri 实例时运行。它只操作测试界面。

`tests/vision.py` 仅在用户授权的空闲桌面上运行。先在专门的测试副本中把内嵌 python.exe 复制成同目录的 VisionSample0.exe 和 VisionSample1.exe，设置进程级 STARDIVE_TEST_BACKGROUND=1。用该副本内嵌 Python 加 -I -B 运行脚本并分别传入 full、private、stop。样例会短暂覆盖主屏。测试专用本地颜色检测器只读内存帧，不依赖云模型。不要把这个测试当作锐识模型验收。

## 本地安装包

使用 PowerShell 7 和 NSIS 3，将 makensis.exe 放入 PATH。仅从刚构建、可信且未经运行的便携目录打包，输出文件必须位于该目录之外且尚不存在。在上面的构建命令后运行以下命令。

~~~powershell
& ./windows-ui/package.ps1 -CaptionStage $out -CaptionOutput 'dist/StarDive-Caption-Setup.exe'
~~~

生成当前用户安装程序和 SHA-256 校验文件，不签名、不发布。安装目标机仍需 WebView2。离线用例覆盖合成画面和模拟回执，混合 DPI、真实语音打断和各应用的窗口关闭效果需要实机复核。
