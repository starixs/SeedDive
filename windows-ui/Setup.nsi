Unicode True
RequestExecutionLevel user
ManifestDPIAware true
!ifdef CAPTION_STAGE
 SetCompressor /SOLID zlib
!else
 SetCompressor /SOLID lzma
!endif
!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "x64.nsh"
!include "nsDialogs.nsh"
!include "WordFunc.nsh"
!ifdef CAPTION_STAGE
 !define APP "StarDive"
 !define APP_DIR "StarDiveDesktop"
 !ifndef CAPTION_VERSION
  !define CAPTION_VERSION "0.0.14.0"
 !endif
 !define APP_VERSION "${CAPTION_VERSION}"
 !define APP_STAGE "${CAPTION_STAGE}"
 !define MANIFESTS "${CAPTION_MANIFESTS}"
 !define INSTALL_NOTE "为当前用户安装，需要 Windows x64 和 WebView2 运行时。"
 !define FINISH_NOTE "启动前请从托盘退出其他版本的 StarDive。登录和偏好设置沿用当前 Windows 用户的配置。"
 OutFile "${CAPTION_OUTPUT}"
!else
 !define APP "StarDive 智能助手"
 !define APP_DIR "StarDiveIsland"
 !define APP_VERSION "0.0.6.0"
 !define APP_STAGE "..\clients\windows\packaging\out\stage"
 !define MANIFESTS "..\clients\windows\packaging\out\ui-temp"
 !define INSTALL_NOTE "为当前用户安装，无需单独安装运行环境。"
 !define FINISH_NOTE "点击“完成”进入首次设置。设置完成后，屏幕顶部会出现深色小岛。"
 OutFile "..\dist\StarDive-windows-x64.exe"
!endif
!define REG "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APP_DIR}Local"
!define ICON "..\clients\windows\packaging\StarDive.ico"
!define MUI_ICON "${ICON}"
!define MUI_UNICON "${ICON}"
Name "${APP}"
Caption "安装 ${APP}"
UninstallCaption "卸载 ${APP}"
BrandingText "StarDive   ·   中文桌面版   ${APP_VERSION}"
InstallDir "$LOCALAPPDATA\Programs\${APP_DIR}"
VIProductVersion "${APP_VERSION}"
VIAddVersionKey /LANG=2052 "ProductName" "${APP}"
VIAddVersionKey /LANG=2052 "FileDescription" "StarDive 中文桌面版安装程序"
VIAddVersionKey /LANG=2052 "FileVersion" "${APP_VERSION}"
VIAddVersionKey /LANG=2052 "LegalCopyright" "StarDive · 原项目版权归原作者所有"
!define MUI_ABORTWARNING
!define MUI_PAGE_HEADER_TEXT "选择安装目录"
!define MUI_PAGE_HEADER_SUBTEXT "${INSTALL_NOTE}"
!define MUI_DIRECTORYPAGE_TEXT_TOP "首次安装请选择空文件夹。更新会沿用原安装目录并保留个人设置。安装后会在桌面和开始菜单创建快捷方式。$\r$\n$\r$\n仅供非商业使用。安装包包含原项目的许可与署名文件。"
!define MUI_DIRECTORYPAGE_TEXT_DESTINATION "安装目录"
!define MUI_PAGE_CUSTOMFUNCTION_LEAVE CheckFolder
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
Page custom Finish FinishLeave
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "SimpChinese"
Var LaunchApp
Var ShowFolder
Var FinishPage
Var Previous
Function .onInit
 SetShellVarContext current
 ${IfNot} ${RunningX64}
  MessageBox MB_ICONSTOP "此安装包需要 64 位 Windows 系统。" /SD IDOK
  Abort
 ${EndIf}
 ReadRegStr $0 HKCU "${REG}" "InstallLocation"
 StrCmp $0 "" done
 IfFileExists "$0\Uninstall.exe" 0 done
 IfFileExists "$0\StarDiveDesktop.exe" 0 done
 StrCpy $Previous "$0"
 StrCpy $INSTDIR "$0"
 ReadRegStr $1 HKCU "${REG}" "DisplayVersion"
 ${VersionCompare} "$1" "${APP_VERSION}" $2
 StrCmp $2 1 0 done
 MessageBox MB_ICONSTOP "电脑上已安装更高版本，已取消本次安装。" /SD IDOK
 Abort
 done:
FunctionEnd
Function CheckFolder
 StrCmp $Previous "" fresh
 StrCmp $Previous $INSTDIR reuse
 MessageBox MB_ICONEXCLAMATION "更新时请保留原安装目录 $Previous。如需更换目录，请先卸载已有版本。" /SD IDOK
 Abort
 reuse:
 IfFileExists "$INSTDIR\.stardive-rollback" 0 done
 MessageBox MB_ICONSTOP "此目录中有上次中断的安装备份。请先检查并恢复备份，避免覆盖文件。" /SD IDOK
 Abort
 fresh:
 StrLen $0 $INSTDIR
 IntCmp $0 115 check check longpath
 longpath:
 MessageBox MB_ICONEXCLAMATION "安装路径过长。请选择不超过 115 个字符的路径。" /SD IDOK
 Abort
 check:
 IfFileExists "$INSTDIR\*.*" 0 done
 FindFirst $0 $1 "$INSTDIR\*.*"
 loop:
 StrCmp $1 "" empty
 StrCmp $1 "." next
 StrCmp $1 ".." next
 FindClose $0
 MessageBox MB_ICONEXCLAMATION "这个文件夹中已有文件，请另选一个空文件夹，以免覆盖原有文件。" /SD IDOK
 Abort
 next:
 FindNext $0 $1
 Goto loop
 empty:
 FindClose $0
 done:
FunctionEnd
Function Finish
 !insertmacro MUI_HEADER_TEXT "安装完成" "请使用“${APP}”快捷方式打开中文窗口。"
 nsDialogs::Create 1018
 Pop $FinishPage
 ${NSD_CreateLabel} 0 5u 100% 14u "已安装到以下目录"
 Pop $0
 ${NSD_CreateText} 0 22u 100% 15u "$INSTDIR"
 Pop $0
 SendMessage $0 ${EM_SETREADONLY} 1 0
 ${NSD_CreateCheckbox} 0 54u 100% 14u "打开 ${APP}"
 Pop $LaunchApp
 ${NSD_Check} $LaunchApp
 ${NSD_CreateCheckbox} 0 74u 100% 14u "打开安装目录"
 Pop $ShowFolder
 ${NSD_CreateLabel} 0 102u 100% 26u "${FINISH_NOTE}"
 Pop $0
 GetDlgItem $0 $HWNDPARENT 1
 SendMessage $0 ${WM_SETTEXT} 0 "STR:完成"
 nsDialogs::Show
FunctionEnd
Function FinishLeave
 ${NSD_GetState} $ShowFolder $0
 ${If} $0 == ${BST_CHECKED}
  ExecShell "open" "$INSTDIR"
 ${EndIf}
 ${NSD_GetState} $LaunchApp $0
 ${If} $0 == ${BST_CHECKED}
  Exec '"$INSTDIR\StarDiveDesktop.exe"'
 ${EndIf}
FunctionEnd
Section
 Call CheckFolder
 SetOutPath "$INSTDIR"
 StrCmp $Previous "" extract
 ClearErrors
 CreateDirectory "$INSTDIR\.stardive-rollback"
 IfErrors report
 !include "${MANIFESTS}\save.nsh"
 extract:
 SetOverwrite off
 ClearErrors
 File /r "${APP_STAGE}\*.*"
 WriteUninstaller "$INSTDIR\Uninstall.exe"
 IfErrors failed
 SetOutPath "$INSTDIR"
 CreateShortcut "$SMPROGRAMS\${APP}.lnk" "$INSTDIR\StarDiveDesktop.exe"
 CreateShortcut "$DESKTOP\${APP}.lnk" "$INSTDIR\StarDiveDesktop.exe"
 WriteRegStr HKCU "${REG}" "DisplayName" "${APP}"
 WriteRegStr HKCU "${REG}" "DisplayIcon" "$INSTDIR\StarDiveDesktop.exe"
 WriteRegStr HKCU "${REG}" "DisplayVersion" "${APP_VERSION}"
 WriteRegStr HKCU "${REG}" "InstallLocation" "$INSTDIR"
 WriteRegStr HKCU "${REG}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
 WriteRegDWORD HKCU "${REG}" "NoModify" 1
 WriteRegDWORD HKCU "${REG}" "NoRepair" 1
 WriteRegStr HKCU "${REG}" "Publisher" "Beijing Starixs Technology Co., Ltd"
 IfErrors failed
 StrCmp $Previous "" done
 !include "${MANIFESTS}\discard.nsh"
 RMDir "$INSTDIR\.stardive-rollback"
 Goto done
 failed:
 StrCmp $Previous "" report
 restore:
 !include "${MANIFESTS}\restore.nsh"
 RMDir "$INSTDIR\.stardive-rollback"
 report:
 MessageBox MB_ICONSTOP "未能完成安装。请先退出 StarDive，再检查目录权限和磁盘空间后重试。" /SD IDOK
 Abort
 done:
SectionEnd
Section "Uninstall"
 SetShellVarContext current
 ReadRegStr $0 HKCU "${REG}" "InstallLocation"
 StrCmp $0 $INSTDIR safe
 MessageBox MB_ICONSTOP "安装位置不匹配，请从系统的“已安装的应用”中卸载。" /SD IDOK
 Abort
 safe:
 ClearErrors
 Delete "$INSTDIR\StarDiveDesktop.exe"
 IfErrors 0 proceed
 MessageBox MB_ICONEXCLAMATION "请先退出 ${APP}，再卸载。" /SD IDOK
 Abort
 proceed:
 !include "${MANIFESTS}\files.nsh"
 Delete "$DESKTOP\${APP}.lnk"
 Delete "$SMPROGRAMS\${APP}.lnk"
 DeleteRegKey HKCU "${REG}"
 ReadRegStr $1 HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "${APP_DIR}"
 StrCmp $1 '"$INSTDIR\StarDiveDesktop.exe"' 0 +2
 DeleteRegValue HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "${APP_DIR}"
 Delete "$INSTDIR\Uninstall.exe"
 RMDir "$INSTDIR"
SectionEnd
