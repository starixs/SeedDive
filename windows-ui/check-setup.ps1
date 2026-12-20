$ErrorActionPreference='Stop'
Set-Location -LiteralPath (Split-Path $PSScriptRoot)
$env:TEMP=$env:TMP=(New-Item -ItemType Directory -Force -Path .\clients\windows\packaging\out\ui-temp).FullName
$testDir=Join-Path $env:TEMP '中文 路径\桌面助手'
$desktop=Join-Path ([Environment]::GetFolderPath('DesktopDirectory')) 'StarDive 智能助手.lnk'
$start=Join-Path ([Environment]::GetFolderPath('Programs')) 'StarDive 智能助手.lnk'
$key='HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\StarDiveIslandLocal'
foreach($p in @($testDir,$start,$desktop,$key)){if(Test-Path -LiteralPath $p){throw "Test needs clean path $p"}}
Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;
public static class SetupTest {
 delegate bool EnumProc(IntPtr window, IntPtr arg);
 [DllImport("user32.dll")] static extern bool EnumWindows(EnumProc f,IntPtr a);
 [DllImport("user32.dll")] static extern bool EnumChildWindows(IntPtr w,EnumProc f,IntPtr a);
 [DllImport("user32.dll")] static extern int GetWindowThreadProcessId(IntPtr w,out int p);
 [DllImport("user32.dll",CharSet=CharSet.Unicode)] static extern IntPtr SendMessageTimeout(IntPtr w,int msg,IntPtr wp,StringBuilder lp,int flags,int ms,out IntPtr result);
 [DllImport("user32.dll")] public static extern IntPtr GetDlgItem(IntPtr w,int id);
 [DllImport("user32.dll")] public static extern bool PostMessage(IntPtr w,int msg,IntPtr wp,IntPtr lp);
 [DllImport("user32.dll")] public static extern bool IsWindowEnabled(IntPtr w);
 public static string Text(IntPtr w){
  var b=new StringBuilder(1024);IntPtr res;
  SendMessageTimeout(w,13,(IntPtr)b.Capacity,b,2,500,out res); return b.ToString();
 }
 public static IntPtr Window(int pid){
  IntPtr found=IntPtr.Zero;
  EnumWindows(delegate(IntPtr w,IntPtr a){int p; GetWindowThreadProcessId(w,out p);
   if(p==pid && Text(w).Contains("StarDive") && GetDlgItem(w,1)!=IntPtr.Zero)found=w;
   return true;},IntPtr.Zero);
  return found;
 }
 public static Dictionary<IntPtr,string> Labels(IntPtr w){
  var d=new Dictionary<IntPtr,string>();
  if(w==IntPtr.Zero)return d;
  EnumChildWindows(w,delegate(IntPtr child,IntPtr a){string t=Text(child);if(t.Length>0)d[child]=t;return true;},IntPtr.Zero);return d;
 }
 public static void Click(IntPtr w){if(w==IntPtr.Zero || !IsWindowEnabled(w))throw new Exception("Unavailable control");PostMessage(w,245,IntPtr.Zero,IntPtr.Zero);}
}
'@
$setup=(Resolve-Path -LiteralPath .\dist\StarDive-Assistant-0.0.2.0-zh-CN-x64.exe).Path
$process=Start-Process -FilePath $setup -ArgumentList "/D=$testDir" -WindowStyle Hidden -PassThru
try{
 for($i=0;$i -lt 100;$i++){
  Start-Sleep -Milliseconds 200
  if($process.HasExited){throw "Installer exited $($process.ExitCode)"}
  $hw=[SetupTest]::Window($process.Id)
  $labels=[SetupTest]::Labels($hw)
  if($labels.Values -contains $testDir){break}
 }
 $labels.Values | Select-Object -First 25
 if($labels.Values -notcontains $testDir -or $labels.Values -notcontains '选择安装目录'){throw 'Chinese directory page was not found'}
 [SetupTest]::Click([SetupTest]::GetDlgItem($hw,1))
 for($i=0;$i -lt 160;$i++){
  Start-Sleep -Milliseconds 500
  $labels=[SetupTest]::Labels($hw)
  if($labels.Values -contains '打开安装目录'){break}
 }
 $labels.Values | Select-Object -First 30
 if($labels.Values -notcontains $testDir -or $labels.Values -notcontains '打开安装目录'){throw 'Missing completion page'}
 $launch=($labels.GetEnumerator() | Where-Object Value -eq '打开 StarDive 智能助手').Key
 [SetupTest]::Click($launch)
 Start-Sleep -Milliseconds 300
 [SetupTest]::Click([SetupTest]::GetDlgItem($hw,1))
 if(!$process.WaitForExit(5000) -or $process.ExitCode){throw 'Setup failed'}
 $shell=New-Object -ComObject WScript.Shell
 foreach($link in @($desktop,$start)){
  $target=$shell.CreateShortcut($link).TargetPath
  if($target -ne "$testDir\StarDiveDesktop.exe"){throw "Bad shortcut $link -> $target"}
  "$link -> $target"
 }
 if((Get-ItemProperty -LiteralPath $key).InstallLocation -ne $testDir){throw 'Bad uninstall location'}
 $stage=(Resolve-Path -LiteralPath '.\clients\windows\packaging\out\stage').Path
 $files=Get-ChildItem -LiteralPath $stage -Recurse -File
 foreach($file in $files){
  $copy=$testDir+$file.FullName.Substring($stage.Length)
  if((Get-FileHash -LiteralPath $file.FullName).Hash -ne (Get-FileHash -LiteralPath $copy).Hash){throw "Bad file $copy"}
 }
 "Matched $($files.Count) file hashes."
 & .\windows-ui\test.ps1 -Directory $testDir
}finally{
 if(!$process.HasExited){$process.Kill();$null=$process.WaitForExit(3000)}
 if((Test-Path -LiteralPath "$testDir\Uninstall.exe") -and (Get-ItemProperty -LiteralPath $key -ErrorAction SilentlyContinue).InstallLocation -eq $testDir){
  $un=Start-Process -FilePath "$testDir\Uninstall.exe" -ArgumentList '/S' -WindowStyle Hidden -Wait -PassThru
  for($i=0;$i -lt 50 -and (Test-Path -LiteralPath $testDir);$i++){Start-Sleep -Milliseconds 200}
  foreach($p in @($testDir,$start,$desktop,$key)){if(Test-Path -LiteralPath $p){throw "Uninstall left $p"}}
  'Temporary installation removed.'
 }
}
