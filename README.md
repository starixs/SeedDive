<h1 align="center"><img src="assets/stardive-og.jpg" width="100%" alt="StarDive · Mac 和 Windows 中文语音助手"></h1>

<p align="center"><strong>用中文语音控制 Mac 和 Windows。</strong> 先让它指给你看，再决定哪一步交给它。</p>
<p align="center"><a href="README.en.md">English</a>　·　<a href="https://www.starixs.com/downloads/stardive">下载桌面版</a>　·　<a href="DOUBAO.zh-CN.md">首次设置</a>　·　<a href="#community">交流群</a>　·　<a href="#contribute">一起提 PR</a>　·　<a href="docs/design/README.md">设计规范</a>　·　<a href="MCP-CLIENTS.md">MCP 接入</a>　·　<a href="NOTICE.md">许可与致谢</a></p>

<p align="center"><img width="348" src="assets/stardive-island-zh.png" alt="macOS 上的 Agent Island 正在听，可随时开口打断"></p>

**StarDive** 由 [Starixs](https://github.com/starixs/StarDive) 基于 [Freefall](https://github.com/walidboulanouar/freefall) 独立开发，针对 macOS 和 Windows 上的中文语音操作做了优化。你可以用语音或文字让它指出按钮、预演步骤，也可以授权它帮你点击和输入。

> **两个版本与登录方式**
> - **开源自编译版**：支持所有登录和使用方式（自有 API Key、本地模型、自定义 OpenAI 兼容接口及可选自定义 Base URL 等），**锐识登录为可选**。
> - **官方发行版**：使用锐识账号登录，按积分计费，内置通过锐识调用字节跳动豆包 Seed 2.2 Turbo 理解画面并规划操作（语音如需留在本机，可选用阿里通义千问 Qwen3-ASR 本地转写）。
>
> **许可与历史说明**：本仓库完整保留上游 [Freefall](https://github.com/walidboulanouar/freefall) 的提交历史与 [MIT 许可](LICENSES/Freefall-MIT.txt)（独立发布前的既有提交继续按 MIT 公开）；Starixs 在此之上新增的 StarDive 原创代码与改动采用 [PolyForm Noncommercial 1.0.0](LICENSE) 非商业许可，详见 [许可与致谢](NOTICE.md)。

<a id="contribute"></a>

## 致开发者的倡议书

从[为 Freefall 适配豆包](https://github.com/walidboulanouar/freefall/pull/396)到发起 StarDive，我们一直在探索怎样让国产大模型听懂中文、看懂屏幕，在用户授权下完成日常电脑操作。

这是 Starixs 对每一位参与者的四项承诺。

1. **Stardive项目源码永久全部公开。**
2. 我们将长期投入人力和资源，负责项目的维护、更新与优化。
3. 我们会认真审阅每一个 PR，及时反馈，持续合并有价值的改进。
4. 我们将持续适配国产大模型，让语音识别、屏幕理解和操作执行更可靠。

我们也会向所有开发者分享技术、算法和工程经验，并提供技术支持。

安装时在哪一步卡住过？把那一步写清楚，就可以是你的第一个 PR。也欢迎你为一句容易听错的指令补一个离线测试、接入你常用的国产大模型，或加入我们即将启动的 **Intel 芯片 Mac（macOS 14+）适配计划**。

**我们相信，好的技术应当服务于社会。** 欢迎一起建设 StarDive！

[阅读贡献指南](CONTRIBUTING.md)　·　[挑一个想解决的问题](https://github.com/starixs/StarDive/issues)　·　**[一起提 PR](https://github.com/starixs/StarDive/compare)**

<a id="install"></a>

## 下载与首次使用

**官方发行版**使用锐识账号登录，按积分计费。**开源自编译版**支持所有登录和使用方式：默认进入「自有密钥 / 本地模型 / 自定义」，可使用全部内置云端厂商的自有 API Key（支持自定义模型 ID 与可选自定义 Base URL）、本地模型（Ollama / LM Studio / llama-server / vLLM）或任意 OpenAI 兼容接口（API Key 可选），**锐识账号为可选**，无需强制登录。参见 [Mac 构建与模型设置](DOUBAO.zh-CN.md)和 [Windows 构建说明](clients/windows-app/README.md)。

| 平台 | 下载 | 锐识账号登录 |
|---|---|---|
| macOS 14 及以上，Apple 芯片 | [下载 Mac 版（DMG）](https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/StarDive-macOS.dmg) | [登录星图锐识账号](DOUBAO.zh-CN.md)，按积分计费。按需允许屏幕录制、辅助功能和麦克风。 |
| Windows 10 / 11 x64 | [Windows 桌面版（EXE）](https://www.starixs.com/downloads/stardive) | [主分支桌面版](clients/windows-app/README.md)支持锐识账号。下载前请核对版本，旧版 0.0.6 不支持账号登录。 |

> **macOS 系统支持说明与适配计划**
> - **当前支持范围**：Mac 版目前仅支持 **macOS 14 及以上版本（Apple 芯片 / M 系列）**，暂不适配 macOS 14 以下系统及 Intel 芯片 Mac。
> - **后续适配计划**：我们计划于下个月（2027 年 1 月）起逐步推进 **Intel 芯片 Mac（macOS 14+）** 的适配工作。
> - **欢迎开发者加入适配计划**：如果你手头有 Intel Mac，或熟悉 macOS `x86_64` 构建、打包与兼容性测试，欢迎通过 [GitHub Issues](https://github.com/starixs/StarDive/issues) 或直接提交 [Pull Request](https://github.com/starixs/StarDive/compare) 加入我们的适配计划，一起把 StarDive 带给更多 Mac 用户。

在 Mac 上，打开 DMG，把 **StarDive** 拖入「应用程序」，再双击打开。从 0.0.15 起，运行时点击程序坞或菜单栏里的 StarDive 图标就能唤起应用。

初次试用时，只共享一个不含敏感信息的应用。选「指导」，问 **「搜索框在哪儿？指给我看。」** 看清标注后，切到「预演」，说「在搜索框输入苹果并搜索」。这两种模式都不会点击或输入，但仍可能把共享画面发给模型。

**连按两次 Esc 可停止任务和语音传输。** 在 Mac 上使用连续语音时，「停止任务」后仍可收音，点「停止监听」结束监听。若已在开源版手动录制，点菜单栏红色计时器结束本机录制。已执行的操作不会自动撤销。Windows 管理员窗口可能拦截快捷键，此时请点浮窗上的「停止」。[了解数据去向](SECURITY.md)

<a id="community"></a>

## 💬 交流与反馈

使用 StarDive 遇到问题？欢迎加入 StarDive QQ 交流群，一起交流使用技巧、反馈问题、提出功能建议。

使用 QQ 扫描下方二维码加入群聊。

<p align="center"><img width="280" src="assets/stardive-qq-group.jpg" alt="StarDive QQ 交流群二维码"></p>

也欢迎通过 [GitHub Issues](https://github.com/starixs/StarDive/issues) 提交问题和建议。

## 选一种工作方式

| 模式 | 可以这样说 | 谁来操作 |
|---|---|---|
| 指导 | 「第二条结果在哪儿？指给我看。」 | 模型讲解和标注，你来点击。 |
| 预演 | 「演示一下如何导出 PDF。」 | 展示计划，不向目标窗口发送键鼠操作。 |
| 后台 | 「在搜索框输入苹果，然后搜索。」 | 通过目标应用的控件实际执行，取决于其辅助功能支持。 |
| 前台 | 「只点击一次搜索。」 | 需要单独允许前台控制并选中该模式，使用真实键盘和鼠标。 |

## 在 Windows 上试用

1. **选择模型**　确保已安装 WebView2。在「模型与语音」中，官方发行版使用锐识账号登录。[自行构建的开源桌面版](clients/windows-app/README.md)默认提供「自有密钥 / 本地模型 / 自定义」，支持本机或远程 Ollama、自定义 OpenAI 兼容接口（API Key 可选）及火山方舟、DeepSeek、千问、OpenAI、Anthropic、Gemini、OpenRouter 自有密钥与可选自定义 Base URL；星图锐识账号为可选项。
2. **选择共享应用**　在「隐私与安全」中选一个可见的应用，确认共享范围和接收方，先用「指导」或「预演」。
3. **开始说话**　点小岛麦克风录音，再点一次结束，核对转写后按回车。自备密钥和 Ollama 可用本机单次转写或文字。连续语音需要锐识账号，支持指导、预演和前台模式。

[旧版 0.0.6](windows-ui/README.md) 的设置与当前版本不同。[命令行版（MSI）](clients/windows/README.md)只提供终端入口，不含语音浮窗。

## 在 Mac 上试用

当前仅支持 Apple 芯片、macOS 14 及以上（Intel 芯片 Mac 的 macOS 14+ 适配计划预计于下个月即 2027 年 1 月起逐步推进），需要 Xcode 或命令行工具、Python 3.12 或 3.13。以下命令从当前 `main` 构建，生成 `app/build/StarDive.app`。网站上的早期录像使用旧版界面。

```sh
git clone https://github.com/starixs/StarDive.git
cd StarDive
make app-adhoc
make open
```

- **选择模型**　开源自编译版在首次设置中默认选「自有密钥 / 本地模型」，支持 OpenAI、Anthropic、Gemini、OpenRouter、火山方舟、千问、DeepSeek 自有密钥（均可自定义模型 ID 与可选自定义 Base URL）、自定义 OpenAI 兼容接口（API Key 可选）、本地模型（Ollama 等）以及 ChatGPT 订阅（经 Codex CLI）；也提供「锐识账号（可选）」。需要长期重建时可参考[本机签名说明](DOUBAO.zh-CN.md#签名与升级)。
- **限定范围**　用 `open -g app/build/FixtureApp.app` 打开测试窗口，选择「仅一个应用」并指定 FixtureApp。确认接收方和内容后再继续。全屏共享可能包括所有可见窗口。
- **发出指令**　按 Shift + Command + 空格唤出 Agent Island，可以直接打字。启用连续语音后，看到「正在听」再说话。单句提问需先配置语音识别，再按住 Control + 空格，松开提交。快捷键冲突时可在设置的「快捷键」页更改。

本项目原名 SeedDive。从旧版 SeedDive、0.5.x 或 `base` 升级时，应用名称、钥匙串服务和存储目录均已更换（`com.starixs.StarDive`）。请重新授权并选择模型。新版不会自动复制旧密钥、同意记录或历史。先退出占用同一端口的旧版服务。

使用锐识按句识别时，StarDive 会在停顿后把录音片段发给星图锐识识别，确认是请求后再取当前画面和控件文字规划。如需将录音留在本机，可在「设置 → 语音」切换到 SenseVoice、Qwen3-ASR 或本机 Whisper 服务。直接说话可以打断，单独说「停一下」可取消当前任务。Mac 上停止任务后仍可继续说话。点「停止监听」或「冻结监听」可关麦，连按两次 Esc 可同时停止任务和语音传输。语音识别无法核验说话人，请留意周围人声和外放。

任务记录可按标题、结果或应用搜索，支持复制结果、查看步骤和核对已批准的操作。旧记录缺失的应用或审批不会补写。下次保存历史时，旧步骤中的键入原文会替换为操作类别。

**多屏联动（macOS）**　在「设置 → 隐私与共享 → 多屏联动」选择操作屏和只读参考屏。镜像显示器共用一个画面。可以问「比较第 1 屏和第 2 屏的金额」，或者先把需要输入的屏幕选为操作屏。布局变化后请重新确认。[共享范围与测试方法](docs/linked-displays.md)

**锐识实时语音（macOS）**　在官方版打开「账号与语音 → 语音」，开源版打开「模型与语音 → 语音」。如果显示「千问实时语音」，确认共享并开启监听后，锐识会把麦克风声音和所选画面转发给阿里云千问。可以在多步任务中直接改口，回复显示在小岛。实际可用的语音通道以账号设置显示为准。

**锐识实时音视频（macOS，豆包通道）**　账号开通并确认共享后，本机检测到语音才连接锐识，向豆包转发所选画面和声音，包括开口前最多半秒的音频。连接期间按时长计费。任务和回复结束后，连续静默约 5 秒会尝试断开云端，桌面会话保留。点雪花键「冻结监听」可立即停止传输。

## 在 Mac 上试玩 2048

在只有一个窗口的浏览器里打开 [2048 Classic](https://classic.play2048.co/)，关掉弹窗，确保地址、棋盘和计分器全部可见。选择「仅一个应用」，指定该浏览器并使用「后台」模式。退出地址栏编辑，点一下棋盘。按住 Control + 空格说 **「帮我玩到 2048」**，或在连续语音显示「正在听」时说出同样的话。也可以直接输入文字。

这个示例需要选择锐识服务。锐识用当前请求选择策略。StarDive 在本机计算方向，并用新画面和辅助功能读数核对每一步。只有看见胜利画面和 2048 方块才会报告成功。游戏有随机性，每局最多操作 1,300 步，默认限时 20 分钟。共享变化、焦点不符或结果不清时会停止。点击「停止」或连按两次 Esc 可以随时接管。详见[执行与隐私边界](docs/adr/0001-native-input.md#逐步验证的本机策略)。

## 复现 macOS 浮窗问题

按 ⇧⌘4，再按空格，点 StarDive 浮窗可单独截图。无需开启「让模型看到 StarDive」。这个开关控制共享屏幕时发给模型的画面，切换会重建当前屏幕共享会话。发图前请检查其中的指令、回答和确认信息。

开发时先在仓库根目录运行一次 `make venv`。之后按问题选择检查方式。

| 想确认什么 | 在仓库根目录运行 |
| --- | --- |
| 系统能否截到浮窗 | `make ui-check` 增量构建，用模拟数据打开真实浮窗，只截这个窗口。退出码为 0 表示生成了可解码且有内容的 PNG。 |
| 某个页面的深色外观 | `app/scripts/ui-shots.sh check privacy dark`。可选 `island`、`popover`、`settings`、`privacy`、`history` 和 `light`、`dark`。 |
| 浮窗何时出现或消失 | 先在另一个终端运行 `make ui-log`，复现后按 Ctrl+C。只看浮窗创建和切换状态的 macOS 调试事件，不包含对话正文。 |
| 界面布局或文案 | `app/scripts/render-stardive.sh` 从模拟数据渲染中英文界面，无需录屏权限。 |
| 查看 Seed-Realtime 诊断记录 | `make seed-trace` 读取本机最近一次 Seed-Realtime 记录，按句语音不生成此记录，`make test-seed-trace` 跑[离线场景](DOUBAO.zh-CN.md#复盘实时语音操作)。 |

交接给同事或 AI 时，附上预期与实际差异、命令打印的 `.scratch/ui-check-*/report.json` 和同目录的模拟截图。报告里的 `rerun` 可以复跑，`dirty` 为真时还要提供对应代码改动。失败先查 `failure_stage`。如果卡在 `capture`，检查终端的录屏权限和窗口共享属性，脚本不会退回全屏截图。布局要看图确认，模拟窗口不验证真实模型或键鼠操作。

## 跨平台

| 平台 | 入口 | 支持范围 |
|---|---|---|
| macOS | `StarDive.app`、`stardive-client` | 菜单栏、浮窗、语音、设置、历史、屏幕标注和四种操作模式 |
| Windows x64 桌面版 | [主分支桌面版](clients/windows-app/README.md)、[旧版 0.0.6](windows-ui/README.md) | 语音浮窗、文字指令、屏幕标注、指导、预演、后台和前台操作 |
| Windows x64 命令行版 | [`stardive-windows.exe`（MSI）](clients/windows/README.md) | 默认预演，支持指导、指定应用的后台操作和模拟桌面 |
| Linux x86_64 | `stardive-linux`、AppImage | 命令行预览、X11、Wayland、AT-SPI。功能受桌面环境和授权限制 |

[Linux 与共用参数](clients/README.md)　·　[Mac 设置与试用步骤](DOUBAO.zh-CN.md)

<a id="use-it-from-other-agents-mcp"></a>

## 连接其他 Agent

在源码目录运行 `make venv` 和 `.venv/bin/stardive mcp` 即可启动标准输入输出服务。独立运行时可用 `FREEFALL_PROVIDER` 指定本地模型或自备密钥的服务。选择锐识时先运行 `.venv/bin/stardive login`。官方发行版未登录时仅可调用 `freefall_status`。当前提供 11 个工具，保留 `freefall_*` 调用名。先用 `freefall_status` 检查模式和会话，该调用不读取截图。授权观察后，再使用 `freefall_observe`。任务超时先查状态，避免重复执行。命令行回放用 [skipped repeat] 标出跳过的重复命令。

[连接示例与工具清单](MCP-CLIENTS.md)　·　[首击评测](scripts/bench_click.md)　·　[工具轨迹评测](scripts/bench_tools.md)　·　[回归方法](scripts/bench_regressions.md)

<a id="credits"></a>

## 版本与来源

- [main](https://github.com/starixs/StarDive/tree/main) 是 StarDive 0.0.22。参见[设计规范](docs/design/README.md)、[控件与样式清单](docs/design/inventory.md)和[实现核对表](docs/design/implementation.md)。
- [base](https://github.com/starixs/StarDive/tree/base) 保留界面更换前的 0.6.0 基线，以 [Freefall v0.3.0](https://github.com/walidboulanouar/freefall/releases/tag/v0.3.0) 及其后 6 个主线提交为基础。124 项公开提案经选择整合，部分采用移植或适配。逐项来源和署名见[整合记录](docs/base/upstream.md)。
- [0.5.4 及更早版本](https://github.com/starixs/StarDive/tree/6cef0d7097869ab5fb561db0526790f887a751a3)保留早期实现。[四轮相册演示](docs/seeddive/DEMO.md)、[语音测试](docs/seeddive/voice-checks.json)和[原始基准报告](BENCHMARKS.md)都有各自的实验环境，不能据此推断当前版本的成功率或耗时。

感谢 [Freefall 项目](https://github.com/walidboulanouar/freefall)及其贡献者。StarDive 由参与[豆包适配](https://github.com/walidboulanouar/freefall/pull/396)的 [@jiangjiangshishi123](https://github.com/jiangjiangshishi123) 发起，是独立维护的社区项目。品牌名称只说明兼容性。

Starixs 有权许可的新增部分采用 [PolyForm Noncommercial 1.0.0](LICENSE)。上游及既有 [MIT](LICENSES/Freefall-MIT.txt) 授权继续有效。[许可范围与商业使用](NOTICE.md)

## Star History

<a href="https://www.star-history.com/?repos=starixs%2FStarDive&type=date&legend=top-left">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=starixs/StarDive&type=date&theme=dark&legend=top-left" />
   <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/svg?repos=starixs/StarDive&type=date&legend=top-left" />
   <img alt="Star History Chart" src="https://api.star-history.com/svg?repos=starixs/StarDive&type=date&legend=top-left" />
 </picture>
</a>
