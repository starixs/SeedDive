param([string]$Target="clients\windows\packaging\out\stage")
$ErrorActionPreference="Stop"
$base=Split-Path $PSScriptRoot
Set-Location -LiteralPath $base
$env:TEMP=$env:TMP=(New-Item -ItemType Directory -Force -Path .\clients\windows\packaging\out\ui-temp).FullName
$target=(Resolve-Path -LiteralPath $Target).Path
$net=Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319'
$refs=@('PresentationCore','PresentationFramework','WindowsBase') | ForEach-Object {"/r:$net\WPF\$_.dll"}
$speech=(Get-ChildItem "$env:WINDIR\Microsoft.NET\assembly\GAC_MSIL\System.Speech\*\System.Speech.dll" | Select-Object -First 1).FullName
if(!$speech){throw '缺少 .NET Framework System.Speech'}
$refs+=@("/r:$speech","/r:System.Drawing.dll","/r:System.Windows.Forms.dll","/r:System.Security.dll","/r:System.Web.Extensions.dll")
& "$net\csc.exe" /nologo /target:winexe /platform:x64 /optimize+ /codepage:65001 /r:System.Xaml.dll @refs /resource:windows-ui\Main.xaml,Main.xaml /resource:windows-ui\Island.xaml,Island.xaml /resource:assets\stardive-mark.png,mark.png /win32icon:clients\windows\packaging\StarDive.ico "/out:$target\StarDiveDesktop.exe" windows-ui\Desktop.cs windows-ui\Voice.cs windows-ui\Island.cs windows-ui\History.cs windows-ui\Marks.cs windows-ui\ArkVoice.cs windows-ui\Settings.cs windows-ui\Phases.cs windows-ui\Updates.cs
if($LASTEXITCODE){throw "桌面程序编译失败"}
Copy-Item -LiteralPath windows-ui\desktop.toml,windows-ui\DesktopUpdate.py -Destination $target -Force
