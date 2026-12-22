param(
 [string]$MakeNSIS=(Get-Command makensis.exe -ErrorAction Stop).Source,
 [string]$CaptionStage,
 [string]$CaptionOutput,
 [string]$CaptionVersion=''
)
$ErrorActionPreference='Stop'
$options=@()
if($CaptionStage){
 if(!$CaptionOutput){throw 'Specify -CaptionOutput for the Tauri installer'}
 $stage=(Resolve-Path -LiteralPath $CaptionStage).Path
 $outputPath=[IO.Path]::GetFullPath($CaptionOutput,(Get-Location).Path)
 if((Test-Path -LiteralPath $outputPath) -or (Test-Path -LiteralPath "$outputPath.sha256") -or
    $outputPath.StartsWith("$stage\",[StringComparison]::OrdinalIgnoreCase) -or
    [IO.Path]::GetExtension($outputPath) -ne '.exe'){throw 'Choose a fresh .exe outside the stage'}
 New-Item -ItemType Directory -Force -Path (Split-Path -Parent $outputPath) | Out-Null
 $manifestDir=Join-Path $env:TEMP ("caption-nsis-"+[guid]::NewGuid().ToString('N'))
 New-Item -ItemType Directory -Path $manifestDir | Out-Null
 $options=@("/DCAPTION_STAGE=$stage","/DCAPTION_MANIFESTS=$manifestDir","/DCAPTION_OUTPUT=$outputPath")
 if($CaptionVersion){
  $v4 = if($CaptionVersion -match '^\d+\.\d+\.\d+$'){"$CaptionVersion.0"}else{$CaptionVersion}
  $options += "/DCAPTION_VERSION=$v4"
 }
 $specific=@('bridge.py','native.py','LICENSE','LICENSES\Freefall-MIT.txt','brain\python\Lib\site-packages\freefall\server\windows_caption.py')
}else{
 if($CaptionOutput){throw 'Specify -CaptionStage for the Tauri installer'}
 $root=Split-Path $PSScriptRoot
 $stage=(Resolve-Path -LiteralPath "$root\clients\windows\packaging\out\stage").Path
 $manifestDir=(New-Item -ItemType Directory -Force -Path "$root\clients\windows\packaging\out\ui-temp").FullName
 $env:TEMP=$env:TMP=$manifestDir
 $specific=@('DesktopUpdate.py','LICENSE.txt','Freefall-MIT.txt')
 $outputPath="$root\dist\StarDive-windows-x64.exe"
 New-Item -ItemType Directory -Path "$root\dist" -Force | Out-Null
}
$items=Get-ChildItem -LiteralPath $stage -Recurse -Force
if($items.Count -eq 0 -or ($items | Where-Object {$_.Attributes -band [IO.FileAttributes]::ReparsePoint})){throw 'Invalid stage'}
$files=@($items | Where-Object {-not $_.PSIsContainer})
if($CaptionStage){
 foreach($file in $files){
  $relative=$file.FullName.Substring($stage.Length+1)
  if($relative -notmatch '^(brain\\(python|models)\\.+|brain\\boot\.py|brain\\manifest\.json|bin\\stardive-windows\.exe|StarDiveDesktop\.exe|bridge\.py|native\.py|desktop\.toml|LICENSE|LICENSES\\(Freefall-MIT|SILERO-LICENSE)\.txt|NOTICE\.md)$' -or
     $relative -match '(^|\\)(\.stardive|\.env|\.git|__pycache__)(\\|$)|\.(log|jsonl|db|sqlite|key|pyc|bin|wav)$'){
    throw "Unexpected file in Caption stage: $relative"
  }
 }
}
if(Test-Path -LiteralPath "$stage\demo.txt"){throw "Unexpected demo content"}
foreach($required in @("StarDiveDesktop.exe","desktop.toml","bin\stardive-windows.exe","brain\python\python.exe","brain\python\Lib\site-packages\freefall\server\windows_ui.py","brain\models\sensevoice-small\model.int8.onnx","brain\models\sensevoice-small\tokens.txt","NOTICE.md")+$specific){
 if(!(Test-Path -LiteralPath (Join-Path $stage $required) -PathType Leaf)){throw "Missing $required"}
}
$commands=foreach($f in $files){
 $rel=$f.FullName.Substring($stage.Length+1)
 if($rel -ne 'StarDiveDesktop.exe'){'Delete "$INSTDIR\'+$rel.Replace('$','$$')+'"'}
}
$commands+=foreach($d in ($items | Where-Object PSIsContainer | Sort-Object {$_.FullName.Length} -Descending)){
 'RMDir "$INSTDIR\'+$d.FullName.Substring($stage.Length+1).Replace('$','$$')+'"'
}
[IO.File]::WriteAllLines("$manifestDir\files.nsh",[string[]]$commands,[Text.UTF8Encoding]::new($true))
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
 [IO.File]::WriteAllLines("$manifestDir\$part.nsh",[string[]](Get-Variable -Name $part -ValueOnly),[Text.UTF8Encoding]::new($true))
}
& $MakeNSIS /INPUTCHARSET UTF8 /V3 @options "$PSScriptRoot\Setup.nsi"
if($LASTEXITCODE){throw '打包失败'}
$checksum=Get-FileHash -LiteralPath $outputPath
if($CaptionStage){
 $line=$checksum.Hash.ToLowerInvariant()+'  '+(Split-Path -Leaf $outputPath)
 Set-Content -LiteralPath "$outputPath.sha256" -Value $line -Encoding ascii
 foreach($part in 'save','restore','discard','files'){
  Remove-Item -LiteralPath "$manifestDir\$part.nsh"
 }
 [IO.Directory]::Delete($manifestDir)
}
$checksum | Format-List
