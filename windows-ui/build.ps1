# Run in PowerShell 7. Reuse the signed Python runtime, Rust binary, locked
# dependencies and licenses staged by the repository's Windows build.
param(
    [string]$HostPython = "python",
    [string]$MakeNSIS = (Get-Command makensis.exe -ErrorAction Stop).Source
)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath (Split-Path $PSScriptRoot)
New-Item -ItemType Directory -Path .\dist -Force | Out-Null
& .\clients\windows\packaging\build-msi.ps1 -HostPython $HostPython
& .\windows-ui\compile.ps1
& .\windows-ui\package.ps1 -MakeNSIS $MakeNSIS
& $HostPython -I -B -X utf8 .\windows-ui\verify.py
if ($LASTEXITCODE) { throw '安装包校验失败' }
