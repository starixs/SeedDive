<h1 align="center"><img src="assets/stardive-og.jpg" width="100%" alt="StarDive · 豆包桌面助手"></h1>

<p align="center">用中文语音操作 Mac。先让它指给你看，再决定哪一步交给它。</p>
<p align="center"><a href="README.en.md">English</a>　·　<a href="DOUBAO.zh-CN.md">首次设置</a>　·　<a href="docs/design/README.md">设计规范</a>　·　<a href="MCP-CLIENTS.md">MCP 接入</a>　·　<a href="NOTICE.md">许可与致谢</a></p>

<p align="center"><img width="348" src="assets/stardive-island-zh.png" alt="Agent Island 正在听，可随时开口打断"></p>

**StarDive 0.0.14** 由 [Starixs](https://github.com/starixs/StarDive) 维护。macOS 客户端支持中文按住说话、连续语音、屏幕指引和经授权的桌面操作；Windows 与 Linux 提供桌面与命令行客户端。桌面端安装包、CLI 和 MCP 均统一通过**星图锐识账号**登录，按积分计费，无需自行配置第三方 API 密钥。

在「指导」模式下，等 Agent Island 显示「正在听」，试着说 **「搜索框在哪儿？指给我看。」** StarDive 会在共享画面上标出位置。它回答时，你可以直接插话，追问「那筛选按钮呢？」

**点「停止」或连按两次 Esc 可以随时紧急停止。**

<a id="install"></a>

## 在 Mac 上试用

推荐 Apple 芯片、macOS 14 及以上、Xcode 或命令行工具、Python 3.12 或 3.13。以下命令从当前 `main` 构建，生成 `app/build/StarDive.app`。旧发行包和网站录像使用早期界面。

```sh
git clone https://github.com/starixs/StarDive.git
cd StarDive
make app-adhoc
make open
```

- **登录锐识账号**　在首次设置中点击「登录 / 注册锐识账号」，按浏览器提示完成注册并登录即可使用（按锐识积分计费，无需配置任何第三方 API 密钥）。需要长期重建时可参考[本机签名说明](DOUBAO.zh-CN.md#签名与升级)。
- **限定范围**　用 `open -g app/build/FixtureApp.app` 打开测试窗口，选择「仅一个应用」并指定 FixtureApp。确认接收方和内容后再继续。全屏共享可能包括所有可见窗口。
- **开始说话**　锐识账号默认开启连续语音，按 Shift + Command + 空格唤出 Agent Island 即可。看到「正在听」后直接说，停顿后自动处理，回复时可以插话；也可在「设置 → 语音」改用本机离线转写模型（SenseVoice / Qwen3-ASR / 本机 Whisper 服务）。单句提问仍可按住 Control + 空格，松开提交。快捷键冲突时可在设置的「快捷键」页更改。

本项目原名 SeedDive。从旧版 SeedDive、0.5.x 或 `base` 升级时，应用名称、钥匙串服务和存储目录均已更换（`com.starixs.StarDive`）。请重新授权并配置密钥。新版不会自动复制旧密钥、同意记录或历史。先退出占用同一端口的旧版服务。

## 选一种工作方式

| 模式 | 可以这样说 | 谁来操作 |
|---|---|---|
| 指导 | 「第二条结果在哪儿？指给我看。」 | 模型讲解和标注，你来点击。 |
| 预演 | 「演示一下如何导出 PDF。」 | 展示计划，不向目标窗口发送键鼠操作。 |
| 后台 | 「在搜索框输入苹果，然后搜索。」 | 通过目标应用的控件实际执行，取决于其辅助功能支持。 |
| 前台 | 「只点击一次搜索。」 | 需要单独允许前台控制并选中该模式，使用真实键盘和鼠标。 |

连续语音开启时，StarDive 会在停顿后把录音片段发给星图锐识识别，确认是请求后再取当前画面和控件文字规划；如需语音完全留在本机，可在「设置 → 语音」切换本机离线转写模型或本机 Whisper 服务。直接说话可以打断，单独说「停一下」可取消当前任务。**要关麦，请点「停止」或连按两次 Esc。** 已经执行的操作不会自动撤销。语音识别无法核验说话人，请留意周围人声和外放。[了解数据去向](SECURITY.md)

任务记录可按标题、结果或应用搜索，支持复制结果、查看步骤和核对已批准的操作。旧记录缺失的应用或审批不会补写。下次保存历史时，旧步骤中的键入原文会替换为操作类别。

**多屏联动（macOS）**　在「设置 → 隐私与共享 → 多屏联动」选择操作屏和只读参考屏。镜像显示器共用一个画面。可以问「比较第 1 屏和第 2 屏的金额」，或者先把需要输入的屏幕选为操作屏。布局变化后请重新确认。[共享范围与测试方法](docs/linked-displays.md)

## 在 Mac 上试玩 2048

在只有一个窗口的浏览器里打开 [2048 Classic](https://classic.play2048.co/)，关掉弹窗，确保地址、棋盘和计分器全部可见。选择「仅一个应用」，指定该浏览器并使用「后台」模式。退出地址栏编辑，点一下棋盘。按住 Control + 空格说 **「帮我玩到 2048」**，或在连续语音显示「正在听」时说出同样的话。也可以直接输入文字。

锐识用当前请求选择策略。StarDive 在本机计算方向，并用新画面和辅助功能读数核对每一步。只有看见胜利画面和 2048 方块才会报告成功。游戏有随机性，每局最多操作 1,300 步，默认限时 20 分钟。共享变化、焦点不符或结果不清时会停止。点击「停止」或连按两次 Esc 可以随时接管。详见[执行与隐私边界](docs/adr/0001-native-input.md#逐步验证的本机策略)。

## 复现 macOS 浮窗问题

按 ⇧⌘4，再按空格，点 StarDive 浮窗可单独截图。无需开启「让模型看到 StarDive」。这个开关控制共享屏幕时发给模型的画面，切换会重建当前屏幕共享会话。发图前请检查其中的指令、回答和确认信息。

开发时先在仓库根目录运行一次 `make venv`。之后按问题选择检查方式。

| 想确认什么 | 在仓库根目录运行 |
| --- | --- |
| 系统能否截到浮窗 | `make ui-check` 增量构建，用模拟数据打开真实浮窗，只截这个窗口。退出码为 0 表示生成了可解码且有内容的 PNG。 |
| 某个页面的深色外观 | `app/scripts/ui-shots.sh check privacy dark`。可选 `island`、`popover`、`settings`、`privacy`、`history` 和 `light`、`dark`。 |
| 浮窗何时出现或消失 | 先在另一个终端运行 `make ui-log`，复现后按 Ctrl+C。只看浮窗创建和切换状态的 macOS 调试事件，不包含对话正文。 |
| 界面布局或文案 | `app/scripts/render-stardive.sh` 从模拟数据渲染中英文界面，无需录屏权限。 |
| 实时语音执行到了哪一步 | `make seed-trace` 在本机查看最近一次语音记录，`make test-seed-trace` 跑[离线场景](DOUBAO.zh-CN.md#复盘实时语音操作)。 |

交接给同事或 AI 时，附上预期与实际差异、命令打印的 `.scratch/ui-check-*/report.json` 和同目录的模拟截图。报告里的 `rerun` 可以复跑，`dirty` 为真时还要提供对应代码改动。失败先查 `failure_stage`。如果卡在 `capture`，检查终端的录屏权限和窗口共享属性，脚本不会退回全屏截图。布局要看图确认，模拟窗口不验证真实模型或键鼠操作。

## 跨平台

| 平台 | 入口 | 支持范围 |
|---|---|---|
| macOS | `StarDive.app`、`stardive-client` | 菜单栏、浮窗、语音、设置、历史、屏幕标注和四种操作模式 |
| Windows x64 | `stardive-windows.exe`、开始菜单 StarDive | 命令行预览、模拟客户端、指定应用的后台操作及 MSI 工程 |
| Linux x86_64 | `stardive-linux`、AppImage | 命令行预览、X11、Wayland、AT-SPI。功能受桌面环境和授权限制 |

[Windows 安装与开发](clients/windows/README.md)　·　[Linux 与共用参数](clients/README.md)　·　[模型配置与试用步骤](DOUBAO.zh-CN.md)

<a id="use-it-from-other-agents-mcp"></a>

## 连接其他 Agent

`make venv` 后，先运行 `.venv/bin/stardive login` 登录锐识账号，再用 `.venv/bin/stardive mcp` 启动标准输入输出服务。当前提供 11 个工具，保留 `freefall_*` 调用名。未登录时仅可调用 `freefall_status` 查询会话与登录状态；其余操作与模型工具均要求已登录锐识账号并统一走锐识积分调用。先用 `freefall_status` 检查模式和会话，该调用不读取截图。授权观察后，再使用 `freefall_observe`。任务超时先查状态，避免重复执行。命令行回放用 [skipped repeat] 标出跳过的重复命令。

[连接示例与工具清单](MCP-CLIENTS.md)　·　[首击评测](scripts/bench_click.md)　·　[工具轨迹评测](scripts/bench_tools.md)　·　[回归方法](scripts/bench_regressions.md)

<a id="credits"></a>

## 版本与来源

- [main](https://github.com/starixs/StarDive/tree/main) 是 StarDive 0.0.14。参见[设计规范](docs/design/README.md)、[控件与样式清单](docs/design/inventory.md)和[实现核对表](docs/design/implementation.md)。
- [base](https://github.com/starixs/StarDive/tree/base) 保留界面更换前的 0.6.0 基线，以 [Freefall v0.3.0](https://github.com/walidboulanouar/freefall/releases/tag/v0.3.0) 及其后 6 个主线提交为基础。124 项公开提案经选择整合，部分采用移植或适配。逐项来源和署名见[整合记录](docs/base/upstream.md)。
- [0.5.4 及更早版本](https://github.com/starixs/StarDive/tree/6cef0d7097869ab5fb561db0526790f887a751a3)保留早期实现。[四轮相册演示](docs/seeddive/DEMO.md)、[语音测试](docs/seeddive/voice-checks.json)和[原始基准报告](BENCHMARKS.md)都有各自的实验环境，不能据此推断当前版本的成功率或耗时。

感谢 [Freefall 项目](https://github.com/walidboulanouar/freefall)及其贡献者。StarDive 由参与[豆包适配](https://github.com/walidboulanouar/freefall/pull/396)的 [@jiangjiangshishi123](https://github.com/jiangjiangshishi123) 发起，是独立维护的社区项目。品牌名称只说明兼容性。

Starixs 有权许可的新增部分采用 [PolyForm Noncommercial 1.0.0](LICENSE)。上游及既有 [MIT](LICENSES/Freefall-MIT.txt) 授权继续有效。[许可范围与商业使用](NOTICE.md)
