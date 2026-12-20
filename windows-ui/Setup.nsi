Unicode True
RequestExecutionLevel user
ManifestDPIAware true
SetCompressor /SOLID lzma
!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "x64.nsh"
!include "nsDialogs.nsh"
!define APP "StarDive 智能助手"
!define REG "Software\Microsoft\Windows\CurrentVersion\Uninstall\StarDiveIslandLocal"
!define ICON "..\clients\windows\packaging\StarDive.ico"
!define MUI_ICON "${ICON}"
!define MUI_UNICON "${ICON}"
Name "${APP}"
Caption "安装 StarDive 智能助手"
UninstallCaption "卸载 StarDive 智能助手"
BrandingText "StarDive   ·   中文桌面版   0.0.2.0"
OutFile "..\dist\StarDive-Assistant-0.0.2.0-zh-CN-x64.exe"
InstallDir "$LOCALAPPDATA\Programs\StarDiveIsland"
VIProductVersion "0.0.2.0"
VIAddVersionKey /LANG=2052 "ProductName" "${APP}"
VIAddVersionKey /LANG=2052 "FileDescription" "StarDive 中文桌面版安装程序"
VIAddVersionKey /LANG=2052 "FileVersion" "0.0.2.0"
VIAddVersionKey /LANG=2052 "LegalCopyright" "本地适配版 · 原项目版权归原作者所有"
!define MUI_ABORTWARNING
!define MUI_PAGE_HEADER_TEXT "选择安装目录"
!define MUI_PAGE_HEADER_SUBTEXT "为当前用户安装，无需单独安装运行环境。"
!define MUI_DIRECTORYPAGE_TEXT_TOP "请直接填写安装路径，或点击“浏览”选择空文件夹。安装后会在桌面和开始菜单创建快捷方式。$\r$\n$\r$\n本地适配版仅供非商业使用。安装包包含原项目的许可与署名文件。"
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
Function .onInit
 SetShellVarContext current
 ${IfNot} ${RunningX64}
  MessageBox MB_ICONSTOP "此安装包需要 64 位 Windows 系统。" /SD IDOK
  Abort
 ${EndIf}
 ReadRegStr $0 HKCU "${REG}" "InstallLocation"
 StrCmp $0 "" done
 IfFileExists "$0\Uninstall.exe" 0 done
 MessageBox MB_ICONINFORMATION "已安装中文桌面版，位置为 $0。请先从系统的“已安装的应用”中卸载中文桌面版，再重新安装。" /SD IDOK
 Abort
 done:
FunctionEnd
Function CheckFolder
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
 !insertmacro MUI_HEADER_TEXT "安装完成" "请使用“StarDive 智能助手”快捷方式打开中文窗口。"
 nsDialogs::Create 1018
 Pop $FinishPage
 ${NSD_CreateLabel} 0 5u 100% 14u "已安装到以下目录"
 Pop $0
 ${NSD_CreateText} 0 22u 100% 15u "$INSTDIR"
 Pop $0
 SendMessage $0 ${EM_SETREADONLY} 1 0
 ${NSD_CreateCheckbox} 0 54u 100% 14u "打开 StarDive 智能助手"
 Pop $LaunchApp
 ${NSD_Check} $LaunchApp
 ${NSD_CreateCheckbox} 0 74u 100% 14u "打开安装目录"
 Pop $ShowFolder
 ${NSD_CreateLabel} 0 102u 100% 26u "点击“完成”进入首次设置。设置完成后，屏幕顶部会出现深色小岛。"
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
 SetOverwrite off
 ClearErrors
 File /r "..\clients\windows\packaging\out\stage\*.*"
 WriteUninstaller "$INSTDIR\Uninstall.exe"
 IfErrors failed
 SetOutPath "$INSTDIR"
 CreateShortcut "$SMPROGRAMS\${APP}.lnk" "$INSTDIR\StarDiveDesktop.exe"
 CreateShortcut "$DESKTOP\${APP}.lnk" "$INSTDIR\StarDiveDesktop.exe"
 WriteRegStr HKCU "${REG}" "DisplayName" "${APP}"
 WriteRegStr HKCU "${REG}" "DisplayIcon" "$INSTDIR\StarDiveDesktop.exe"
 WriteRegStr HKCU "${REG}" "DisplayVersion" "0.0.2.0"
 WriteRegStr HKCU "${REG}" "InstallLocation" "$INSTDIR"
 WriteRegStr HKCU "${REG}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
 WriteRegDWORD HKCU "${REG}" "NoModify" 1
 WriteRegDWORD HKCU "${REG}" "NoRepair" 1
 IfErrors failed
 Goto done
 failed:
 MessageBox MB_ICONSTOP "部分文件或快捷方式无法写入，请检查目录权限和磁盘空间。" /SD IDOK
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
 MessageBox MB_ICONEXCLAMATION "请先退出 StarDive 智能助手，再卸载。" /SD IDOK
 Abort
 proceed:
 !include "..\clients\windows\packaging\out\ui-temp\files.nsh"
 Delete "$DESKTOP\${APP}.lnk"
 Delete "$SMPROGRAMS\${APP}.lnk"
 DeleteRegKey HKCU "${REG}"
 Delete "$INSTDIR\Uninstall.exe"
 RMDir "$INSTDIR"
SectionEnd
