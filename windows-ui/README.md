# StarDive Windows 安装包脚本（共享目录）

旧版 0.0.6 WPF 界面源码（`.cs` / `.xaml`）已清理下线。现行 Windows 桌面版（Tauri 2 + DirectComposition + 锐识登录）请参见 [clients/windows-app/README.md](../clients/windows-app/README.md)，命令行 MSI 请参见 [clients/windows/README.md](../clients/windows/README.md)。

本目录仅保留现行发布与测试流程仍复用的公共打包与更新文件：

- `package.ps1` / `Setup.nsi`：为 `clients/windows-app/out` 生成简体中文 NSIS 安装程序（由 `.github/workflows/release.yml` 调用）。
- `desktop.toml`：由 `clients/windows-app/build.ps1` 打包进运行目录。
- `DesktopUpdate.py`：Windows 桌面更新清单校验辅助模块。
