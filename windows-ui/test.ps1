param([string]$Directory='clients\windows\packaging\out\stage')
$ErrorActionPreference='Stop'
Set-Location -LiteralPath (Split-Path $PSScriptRoot)
New-Item -ItemType Directory -Path .\dist -Force | Out-Null
$env:TEMP=$env:TMP=(New-Item -ItemType Directory -Force -Path .\clients\windows\packaging\out\ui-temp).FullName
$net=Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319'
$refs=@('PresentationCore','PresentationFramework','WindowsBase') | ForEach-Object {"/r:$net\WPF\$_.dll"}
& "$net\csc.exe" /nologo /platform:x64 /codepage:65001 /r:System.Xaml.dll @refs "/out:$env:TEMP\Smoke.exe" windows-ui\Smoke.cs
if($LASTEXITCODE){throw "测试编译失败"}
$bin=(Resolve-Path -LiteralPath (Join-Path $Directory 'SeedDiveDesktop.exe')).Path
$p=Start-Process -FilePath "$env:TEMP\Smoke.exe" -ArgumentList "`"$bin`" `"$pwd\dist\preview.png`"" -WindowStyle Hidden -RedirectStandardOutput "$env:TEMP\smoke.log" -RedirectStandardError "$env:TEMP\smoke-error.log" -Wait -PassThru
Get-Content -Encoding utf8 -LiteralPath "$env:TEMP\smoke.log","$env:TEMP\smoke-error.log"
if($p.ExitCode){throw "窗口测试退出码 $($p.ExitCode)"}
