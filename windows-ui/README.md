# StarDive Windows 图形助手

本目录包含 WPF 小岛、中文设置、语音、标注和简体中文 NSIS 安装向导。它复用仓库的 Rust 客户端、Python 服务和 [Windows 打包脚本](../clients/windows/packaging/build-msi.ps1)。原有 MSI 和命令行入口仍可独立构建。此目录的构建不会发布版本或上传文件。

## 选择本次操作的应用

在前台控制或后台操作模式下，如果共享范围仍为整个主屏幕，或尚未选择应用，提交指令时小岛会保留原文并列出已打开的应用。确认应用名称后点“继续”，再核对本次共享范围、模型和指令。飞书在列表中显示为 Feishu。刚打开的窗口可点“刷新”查找。点击键盘可返回编辑。选择仅对本次任务有效，不会改写设置里的共享范围。指导与预演仍可使用整个主屏幕。

## 构建

使用 Windows x64、PowerShell 7、.NET Framework 4.8、Rust MSVC、Windows SDK、.NET SDK、Python 3.13 和 Unicode NSIS 3（验证版本 3.04）。在仓库根目录运行，确保 makensis.exe 在 PATH 中，或传入 -MakeNSIS。

```powershell
pwsh -File windows-ui/build.ps1 -HostPython python
```

脚本先执行原有 MSI 构建和依赖检查，再把 WPF 入口加入暂存目录，生成并核对 `dist/StarDive-windows-x64.exe`。请使用干净的构建目录，原有 MSI 脚本会重新创建暂存目录。本地默认构建未签名，仅供非商业使用。正式版在打包前需要为暂存区内的 StarDiveDesktop.exe、bin/stardive-windows.exe 做 Authenticode 签名和时间戳，运行 package.ps1、verify.py 后再签安装程序。

## 启动与更新

在“通用与快捷键 → 通用 → 启动与更新”里可选择登录启动和每天检查一次更新，两项都默认关闭。也可以从设置、首次设置或通知区域点“检查更新”。检查只读取官网签名清单。下载需确认，任务或语音运行中暂停安装。更新助手要求 Ed25519、文件长度、SHA-256、Windows 信任链、时间戳、发布者和版本全部匹配。中文向导复用已登记的图形版安装目录，保留个人设置。旧命令行 MSI 使用独立目录，不在这个升级通道内。

Windows 图形版独立编号，当前为 0.0.6，核心版本由 pyproject.toml 决定。发布前确认 WPF、NSIS 文件版本与发布号相符。将签名 EXE 上传到 StarDive 的发布草稿。合入后在对应提交上建立形如 `vwindows-0.0.6` 的专用标签，针对该标签手动运行 `Publish Windows desktop EXE`，提供草稿资产 ID 及独立核验的 SHA-256。通过 release 环境审批后，工作流只发布到 `stardive/windows/`。核对线上清单签名、版本化 EXE 的 SHA-256 与 Authenticode 后再切换下载页。无需修改 Mac 或 MSI 清单。

如果需要修复发布脚本并重试同一个已签名的安装包，可以在修复提交上创建带修订号的标签，例如 `vwindows-0.0.6-r1`。仅用于尚未正式发布的版本，保留原标签和安装包版本号。发布任务需经 release 审批，只有该任务使用 GitHub 的发布编辑权限读取未公开草稿，不公开 GitHub Release。任务完成前会使用内置公钥从公开地址校验清单并下载核对 EXE。

## 验证

- 运行 `pwsh -File windows-ui/test.ps1` 检查首次设置、小岛输入、模式切换和未配置保护。测试使用独立临时偏好目录，不开启麦克风。
- 运行 `python -I -B windows-ui/probe.py` 检查两个模型配置的本机握手。该命令需要已登录的 Windows 桌面，不提交指令或发送屏幕。
- 运行 `python -m pytest tests/test_windows_ui.py` 检查会话归属、单次审批、超时、语音接口和指点换算。
- 仅在干净测试账户中使用 `pwsh -File windows-ui/check-setup.ps1`。该测试实际安装到临时中文目录，核对快捷方式、窗口和文件后卸载。

## 使用与边界

首次打开选择模型和共享范围，也可稍后设置。点键盘展开输入，点更多打开设置。默认预演。指导模式支持拖翼定位 A 和 B，或在指针所在处按住说话快捷键。Esc 清除标注，连续两次 Esc 停止并关麦。前台控制限单应用，每次任务另需本机授权。后台与前台均可能修改应用数据。

默认使用 Windows 中文识别，系统朗读可选。连续语音按句提交，方舟转写需要另行开启并确认。在线任务会向所选服务发送指令和共享画面，可能收费。密钥与历史按用户选择使用 DPAPI 加密保存。卸载会保留用户数据。端到端语音、真实服务商鉴权及不同缩放比例的多屏配置需要在目标机器验证。
