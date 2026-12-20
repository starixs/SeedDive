using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Security.Cryptography;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Threading;
using Map=System.Collections.Generic.Dictionary<string,object>;

public sealed partial class Desktop {
    static readonly string CurrentVersion=typeof(Desktop).Assembly.GetName().Version.ToString(3);
    static readonly string LastCheck=Path.Combine(Home,"last-update-check");
    static readonly string OptIn=Path.Combine(Home,"daily-update-check");
    readonly DispatcherTimer updateTimer=new DispatcherTimer {Interval=TimeSpan.FromHours(1)};
    bool checking;

    const string RunKey=@"Software\Microsoft\Windows\CurrentVersion\Run";
    const string RunName="SeedDiveIsland";
    static string LoginCommand {get{return Quote(Path.Combine(Root,"SeedDiveDesktop.exe"));}}
    static bool StartsAtLogin(){
        try{
            using(var key=Microsoft.Win32.Registry.CurrentUser.OpenSubKey(RunKey))
                return key!=null&&String.Equals(key.GetValue(RunName) as string, LoginCommand,StringComparison.OrdinalIgnoreCase);
        }catch(Exception){return false;}
    }
    void SetupUpdates(){
        Check("LaunchAtLogin").IsChecked=StartsAtLogin();
        Check("LaunchAtLogin").Click+=delegate{
            try{
                using(var key=Microsoft.Win32.Registry.CurrentUser.CreateSubKey(RunKey)){
                    if(Check("LaunchAtLogin").IsChecked==true)key.SetValue(RunName,LoginCommand);
                    else if(StartsAtLogin())key.DeleteValue(RunName,false);
                }
            }catch(Exception){
                Check("LaunchAtLogin").IsChecked=StartsAtLogin();
                MessageBox.Show(View,"无法更改登录启动设置。","启动与更新");
            }
        };
        Label("UpdateVersion").Text="SeedDive  ·  Windows "+CurrentVersion;
        Button("ManualUpdate").Click+=delegate{CheckUpdates(true);};
        Button("CheckUpdate").Click+=delegate{CheckUpdates(true);};
        Button("WizardUpdate").Click+=delegate{CheckUpdates(true);};
        Check("DailyUpdates").IsChecked=File.Exists(OptIn);
        Check("DailyUpdates").Click+=delegate{
            try {
                Directory.CreateDirectory(Home);
                if(Check("DailyUpdates").IsChecked==true)File.WriteAllText(OptIn,"on");
                else File.Delete(OptIn);
                CheckIfDue();
            } catch(Exception){
                Check("DailyUpdates").IsChecked=File.Exists(OptIn);
                MessageBox.Show(View,"无法保存自动检查偏好。","检查更新");
            }
        };
        if(typeof(Desktop).Assembly!=Assembly.GetEntryAssembly())return;
        updateTimer.Tick+=delegate{CheckIfDue();};
        View.Loaded+=delegate{updateTimer.Start();CheckIfDue();};
        View.Closed+=delegate{updateTimer.Stop();};
    }
    void CheckIfDue(){
        if(typeof(Desktop).Assembly!=Assembly.GetEntryAssembly()||onboarding||busy||listening||shutting||Check("DailyUpdates").IsChecked!=true)return;
        try {
            var elapsed=DateTime.UtcNow-File.GetLastWriteTimeUtc(LastCheck);
            if(elapsed.TotalHours>=24||elapsed.TotalHours<0)CheckUpdates(false);
        } catch(IOException){} catch(UnauthorizedAccessException){}
    }
    static Map QueryUpdate(string target,string dir){
        string args="-I -B -X utf8 DesktopUpdate.py "+CurrentVersion;
        if(target!=null)args+=" "+Quote(target)+" "+Quote(dir);
        var start=new ProcessStartInfo(Path.Combine(Root,@"brain\python\python.exe"),args){
            UseShellExecute=false,WorkingDirectory=Root,CreateNoWindow=true,RedirectStandardOutput=true
        };
        using(var p=Process.Start(start)){
            var output=p.StandardOutput.ReadToEndAsync();
            if(!p.WaitForExit(target==null?45000:600000)){End(p);throw new TimeoutException();}
            if(p.ExitCode!=0)throw new InvalidDataException();
            return new System.Web.Script.Serialization.JavaScriptSerializer().Deserialize<Map>(output.Result);
        }
    }
    // Keep a read lock from digest verification through process creation.
    static FileStream VerifyInstaller(string file,string sha256,string version){
        var handle=File.Open(file,FileMode.Open,FileAccess.Read,FileShare.Read);
        try{
            using(var hash=SHA256.Create()){
                string actual=BitConverter.ToString(hash.ComputeHash(handle)).Replace("-","").ToLowerInvariant();
                if(actual!=sha256)throw new InvalidDataException();
            }
            const string script=@"$ErrorActionPreference='Stop'
$s=Get-AuthenticodeSignature -LiteralPath $env:SEEDDIVE_INSTALLER
if($s.Status -ne 'Valid' -or !$s.TimeStamperCertificate -or
   $s.SignerCertificate.GetNameInfo('SimpleName',$false) -cne 'Beijing Starixs Technology Co., Ltd'){exit 1}
exit 0";
            var start=new ProcessStartInfo(Path.Combine(Environment.SystemDirectory,@"WindowsPowerShell\v1.0\powershell.exe"),
                "-NoLogo -NoProfile -NonInteractive -Command "+Quote(script)){
                UseShellExecute=false,CreateNoWindow=true,WorkingDirectory=Environment.SystemDirectory
            };
            start.EnvironmentVariables["SEEDDIVE_INSTALLER"]=file;
            using(var p=Process.Start(start)){
                if(!p.WaitForExit(60000)){End(p);throw new TimeoutException();}
                if(p.ExitCode!=0)throw new InvalidDataException();
            }
            if(FileVersionInfo.GetVersionInfo(file).FileVersion!=version+".0")throw new InvalidDataException();
            return handle;
        }catch{handle.Dispose();throw;}
    }
    void UpdateText(string text){
        Button("ManualUpdate").Content=text.StartsWith("有新版本")||text=="检查更新"?"检查更新…":text;
        Label("UpdateVersion").Text="SeedDive  ·  Windows "+CurrentVersion+(text.StartsWith("有新版本")?"    "+text:"");
        Button("CheckUpdate").Content=text;
        Button("WizardUpdate").Content=text;
    }
    async void CheckUpdates(bool manual){
        if(checking||shutting)return;
        checking=true;
        UpdateText("正在检查…");
        Button("ManualUpdate").IsEnabled=Button("CheckUpdate").IsEnabled=Button("WizardUpdate").IsEnabled=false;
        string next="检查更新";
        try{
            var result=await Task.Run(()=>QueryUpdate(null,null));
            if(shutting)return;
            if((string)result["status"]=="mirror_only"){
                if(manual)MessageBox.Show(View,"Windows 专用更新服务暂不可用。官网公共清单已通过验证，未列出高于 "+CurrentVersion+" 的版本。稍后将重新检查。","检查更新");
                return;
            }
            try{Directory.CreateDirectory(Home);File.WriteAllText(LastCheck,CurrentVersion);}
            catch(IOException){}catch(UnauthorizedAccessException){}
            if((string)result["status"]=="current"){
                if(manual)MessageBox.Show(View,"你使用的已是最新版本，Windows "+CurrentVersion+"。","检查更新");
                return;
            }
            string version=(string)result["version"];
            if((string)result["status"]!="available"||new Version(version)<=new Version(CurrentVersion))throw new InvalidDataException();
            next="有新版本 "+version;
            if(!manual){
                if(tray!=null)tray.ShowBalloonTip(6000,"SeedDive 有新版本 "+version,"打开设置，点击“有新版本”即可更新。",System.Windows.Forms.ToolTipIcon.Info);
                return;
            }
            if(busy||listening||finishing){MessageBox.Show(View,"发现新版本 "+version+"。请先结束任务和语音，再检查更新。","检查更新");return;}
            if(MessageBox.Show(View,"发现 Windows "+version+"，当前为 "+CurrentVersion+"。\n下载并验证后，将退出助手并打开中文安装向导。继续吗？",
                "检查更新",MessageBoxButton.YesNo,MessageBoxImage.Question,MessageBoxResult.No)!=MessageBoxResult.Yes)return;
            UpdateText("正在下载并验证…");
            string dir=Path.Combine(Home,"Updates",Guid.NewGuid().ToString("N"));
            string file=Path.Combine(dir,"SeedDive-windows-x64.exe");
            var downloaded=await Task.Run(()=>QueryUpdate(version,dir));
            if((string)downloaded["status"]!="downloaded"||(string)downloaded["version"]!=version)throw new InvalidDataException();
            using(await Task.Run(()=>VerifyInstaller(file,(string)downloaded["sha256"],version))){
                if(shutting)return;
                if(busy||listening||finishing){MessageBox.Show(View,"任务或语音正在使用中，本次暂缓安装。请结束后重新检查。","检查更新");return;}
                Process.Start(new ProcessStartInfo(file){UseShellExecute=false,WorkingDirectory=dir}).Dispose();
                ExitApp();
            }
        }catch(Exception){
            if(manual&&!shutting)MessageBox.Show(View,"无法连接更新服务或验证更新文件。未安装任何更新，请稍后重试。","检查更新");
        }finally{
            checking=false;UpdateText(next);
            Button("ManualUpdate").IsEnabled=Button("CheckUpdate").IsEnabled=Button("WizardUpdate").IsEnabled=true;
        }
    }
}
