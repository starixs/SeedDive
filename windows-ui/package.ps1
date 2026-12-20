param([string]$MakeNSIS=(Get-Command makensis.exe -ErrorAction Stop).Source)
$ErrorActionPreference='Stop'
Set-Location -LiteralPath (Split-Path $PSScriptRoot)
$env:TEMP=$env:TMP=(New-Item -ItemType Directory -Force -Path .\clients\windows\packaging\out\ui-temp).FullName
$stage=(Resolve-Path -LiteralPath .\clients\windows\packaging\out\stage).Path
$items=Get-ChildItem -LiteralPath $stage -Recurse -Force
if($items.Count -eq 0 -or ($items | Where-Object {$_.Attributes -band [IO.FileAttributes]::ReparsePoint})){throw 'Invalid stage'}
$files=@($items | Where-Object {-not $_.PSIsContainer})
if(Test-Path -LiteralPath "$stage\demo.txt"){throw "Unexpected demo content"}
foreach($required in @("SeedDiveDesktop.exe","desktop.toml","bin\seeddive-windows.exe","brain\python\python.exe","brain\python\Lib\site-packages\freefall\server\windows_ui.py","LICENSE.txt","NOTICE.md","Freefall-MIT.txt")){
 if(!(Test-Path -LiteralPath (Join-Path $stage $required) -PathType Leaf)){throw "Missing $required"}
}
$commands=foreach($f in $files){
 $rel=$f.FullName.Substring($stage.Length+1)
 if($rel -ne 'SeedDiveDesktop.exe'){'Delete "$INSTDIR\'+$rel.Replace('$','$$')+'"'}
}
$commands+=foreach($d in ($items | Where-Object PSIsContainer | Sort-Object {$_.FullName.Length} -Descending)){
 'RMDir "$INSTDIR\'+$d.FullName.Substring($stage.Length+1).Replace('$','$$')+'"'
}
[IO.File]::WriteAllLines("$env:TEMP\files.nsh",[string[]]$commands,[Text.UTF8Encoding]::new($true))
& $MakeNSIS /INPUTCHARSET UTF8 /V3 windows-ui\Setup.nsi
if($LASTEXITCODE){throw '打包失败'}
Get-FileHash -LiteralPath .\dist\SeedDive-Assistant-0.0.2.0-zh-CN-x64.exe | Format-List
