param([string]$MakeNSIS=(Get-Command makensis.exe -ErrorAction Stop).Source)
$ErrorActionPreference='Stop'
Set-Location -LiteralPath (Split-Path $PSScriptRoot)
$env:TEMP=$env:TMP=(New-Item -ItemType Directory -Force -Path .\clients\windows\packaging\out\ui-temp).FullName
$stage=(Resolve-Path -LiteralPath .\clients\windows\packaging\out\stage).Path
$items=Get-ChildItem -LiteralPath $stage -Recurse -Force
if($items.Count -eq 0 -or ($items | Where-Object {$_.Attributes -band [IO.FileAttributes]::ReparsePoint})){throw 'Invalid stage'}
$files=@($items | Where-Object {-not $_.PSIsContainer})
if(Test-Path -LiteralPath "$stage\demo.txt"){throw "Unexpected demo content"}
foreach($required in @("StarDiveDesktop.exe","DesktopUpdate.py","desktop.toml","bin\stardive-windows.exe","brain\python\python.exe","brain\python\Lib\site-packages\freefall\server\windows_ui.py","brain\models\sensevoice-small\model.int8.onnx","brain\models\sensevoice-small\tokens.txt","LICENSE.txt","NOTICE.md","Freefall-MIT.txt")){
 if(!(Test-Path -LiteralPath (Join-Path $stage $required) -PathType Leaf)){throw "Missing $required"}
}
$commands=foreach($f in $files){
 $rel=$f.FullName.Substring($stage.Length+1)
 if($rel -ne 'StarDiveDesktop.exe'){'Delete "$INSTDIR\'+$rel.Replace('$','$$')+'"'}
}
$commands+=foreach($d in ($items | Where-Object PSIsContainer | Sort-Object {$_.FullName.Length} -Descending)){
 'RMDir "$INSTDIR\'+$d.FullName.Substring($stage.Length+1).Replace('$','$$')+'"'
}
[IO.File]::WriteAllLines("$env:TEMP\files.nsh",[string[]]$commands,[Text.UTF8Encoding]::new($true))
# Only move paths owned by this payload. Keep unrelated files in place.
$payload=@('Uninstall.exe')+@($files | ForEach-Object {$_.FullName.Substring($stage.Length+1).Replace('$','$$')})
$save=@()
$restore=@()
$discard=@()
for($i=0;$i -lt $payload.Length;$i++){
 $path='$INSTDIR\'+$payload[$i]
 $backup='$INSTDIR\.stardive-rollback\'+$i
 $save+=@(('IfFileExists "'+$path+'" 0 +3'),('Rename "'+$path+'" "'+$backup+'"'),'IfErrors restore')
 $restore+=@(('IfFileExists "'+$backup+'" 0 +3'),('Delete "'+$path+'"'),('Rename "'+$backup+'" "'+$path+'"'))
 $discard+=('Delete "'+$backup+'"')
}
foreach($part in 'save','restore','discard'){
 [IO.File]::WriteAllLines("$env:TEMP\$part.nsh",[string[]](Get-Variable -Name $part -ValueOnly),[Text.UTF8Encoding]::new($true))
}
New-Item -ItemType Directory -Path .\dist -Force | Out-Null
& $MakeNSIS /INPUTCHARSET UTF8 /V3 windows-ui\Setup.nsi
if($LASTEXITCODE){throw '打包失败'}
Get-FileHash -LiteralPath .\dist\StarDive-windows-x64.exe | Format-List
