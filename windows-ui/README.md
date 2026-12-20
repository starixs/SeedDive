# SeedDive Windows 图形助手

本目录包含 WPF 小岛、中文设置、语音、标注和简体中文 NSIS 安装向导。它复用仓库的 Rust 客户端、Python 服务和 [Windows 打包脚本](../clients/windows/packaging/build-msi.ps1)。原有 MSI 和命令行入口仍可独立构建。此目录的构建不会发布版本或上传文件。

## 构建

使用 Windows x64、PowerShell 7、.NET Framework 4.8、Rust MSVC、Windows SDK、.NET SDK、Python 3.13 和 Unicode NSIS 3（验证版本 3.04）。在仓库根目录运行，确保 makensis.exe 在 PATH 中，或传入 -MakeNSIS。

```powershell
pwsh -File windows-ui/build.ps1 -HostPython python
```

脚本先执行原有 MSI 构建和依赖检查，再把 WPF 入口加入暂存目录，生成并核对 `dist/SeedDive-Assistant-0.0.2.0-zh-CN-x64.exe`。请使用干净的构建目录，原有 MSI 脚本会重新创建暂存目录。安装包未签名，仅供非商业使用。

## 验证

- 运行 `pwsh -File windows-ui/test.ps1` 检查首次设置、小岛输入、模式切换和未配置保护。测试使用独立临时偏好目录，不开启麦克风。
- 运行 `python -I -B windows-ui/probe.py` 检查两个模型配置的本机握手。该命令需要已登录的 Windows 桌面，不提交指令或发送屏幕。
- 运行 `python -m pytest tests/test_windows_ui.py` 检查会话归属、单次审批、超时、语音接口和指点换算。
- 仅在干净测试账户中使用 `pwsh -File windows-ui/check-setup.ps1`。该测试实际安装到临时中文目录，核对快捷方式、窗口和文件后卸载。

## 使用与边界

首次打开选择模型和共享范围，也可稍后设置。点键盘展开输入，点更多打开设置。默认预演。指导模式支持拖翼定位 A 和 B，或在指针所在处按住说话快捷键。Esc 清除标注，连续两次 Esc 停止并关麦。前台控制限单应用，每次任务另需本机授权。后台与前台均可能修改应用数据。

默认使用 Windows 中文识别，系统朗读可选。连续语音按句提交，方舟转写需要另行开启并确认。在线任务会向所选服务发送指令和共享画面，可能收费。密钥与历史按用户选择使用 DPAPI 加密保存。卸载会保留用户数据。端到端语音、真实服务商鉴权及不同缩放比例的多屏配置需要在目标机器验证。
