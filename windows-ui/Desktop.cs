using System;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Net;
using System.Net.Sockets;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Markup;
using System.Windows.Media;
using System.Windows.Media.Imaging;
[assembly: AssemblyTitle("StarDive 智能助手")]
[assembly: AssemblyVersion("0.0.5.0")]

public sealed partial class Desktop {
    static readonly string Root = Path.GetDirectoryName(typeof(Desktop).Assembly.Location);
    public readonly Window View;
    T Get<T>(string name) where T : class { return (T)View.FindName(name); }
    TextBox Box(string name) {return name=="Prompt"?At<TextBox>("Input"):Get<TextBox>(name);}
    TextBlock Label(string name) {return Get<TextBlock>(name);}
    ComboBox Choice(string name) {return Get<ComboBox>(name);}
    Button Button(string name) {return Get<Button>(name);}
    Process brain, client;
    bool cancelled, busy;
    string token, url, secret;
    static readonly string[] Modes={"dry-run","guide","background","dry-run"};
    static readonly string[] Names={"预演","指导","后台操作","前台控制"};
    static readonly string[] KeyVars={"ARK_API_KEY","OPENROUTER_API_KEY"};
    static readonly string[] Providers={"火山方舟（豆包）","OpenRouter 及所选模型的服务商"};
    static readonly string[] Models={"coze-2-2-turbo-261215","anthropic/claude-haiku-5.5"};
    [STAThread] public static int Main() {
        try {
            try{SetProcessDpiAwarenessContext(new IntPtr(-4));}catch(EntryPointNotFoundException){}
            var app=new Application{ShutdownMode=ShutdownMode.OnMainWindowClose};
            var ui=new Desktop();
            return app.Run(ui.View);
        } catch(Exception e) {
            MessageBox.Show("启动失败，请检查安装目录是否完整。\n"+e.GetBaseException().Message,"StarDive 桌面助手");
            return 1;
        }
    }
    public Desktop() {
        using(var x=typeof(Desktop).Assembly.GetManifestResourceStream("Main.xaml"))
            View=(Window)XamlReader.Load(x);
        var img=new BitmapImage();
        img.BeginInit(); img.StreamSource=typeof(Desktop).Assembly.GetManifestResourceStream("mark.png");
        img.CacheOption=BitmapCacheOption.OnLoad; img.EndInit(); img.Freeze();
        View.Icon=img; Get<Image>("Logo").Source=img;
        View.Height=Math.Min(View.Height,SystemParameters.WorkArea.Height-16);
        Choice("Target").DropDownOpened+=delegate {RefreshTargets();};
        Choice("Provider").SelectionChanged+=delegate {SetProvider();};
        Get<PasswordBox>("Key").PasswordChanged+=delegate {Label("KeyHint").Visibility=Get<PasswordBox>("Key").SecurePassword.Length==0?Visibility.Visible:Visibility.Hidden;};

        Button("Stop").Click+=delegate {Cancel();};
        RefreshTargets();SetupIsland();SetProvider();SettingsEvents();SetupUpdates();
    }
    static string[] OpenApps(){
        var names=new System.Collections.Generic.SortedSet<string>(StringComparer.OrdinalIgnoreCase);
        foreach(var p in Process.GetProcesses()) using(p) {
            try {if(p.MainWindowHandle!=IntPtr.Zero && !p.ProcessName.Equals("StarDiveDesktop",StringComparison.OrdinalIgnoreCase)
                && !p.ProcessName.Equals("SeedDiveDesktop",StringComparison.OrdinalIgnoreCase)) names.Add(p.ProcessName);}
            catch(Exception) { /* Window closed during enumeration. */ }
        }
        return names.ToArray();
    }
    void RefreshTargets(){
        var list=Choice("Target");
        string last=list.Text;
        list.ItemsSource=OpenApps().Concat(new[]{All}).ToArray(); list.Text=last;
    }
    string taskTarget;
    string CurrentTarget {get{return taskTarget??Choice("Target").Text.Trim();}}
    static string SuggestApp(string[] apps,string prompt,string foreground){
        bool feishu=prompt.Contains("飞书")||prompt.IndexOf("Feishu",StringComparison.OrdinalIgnoreCase)>=0;
        var hits=apps.Where(name=>feishu?
            name.Equals("Feishu",StringComparison.OrdinalIgnoreCase)||name.Equals("Lark",StringComparison.OrdinalIgnoreCase):
            name.Length>=3&&prompt.IndexOf(name,StringComparison.OrdinalIgnoreCase)>=0).ToArray();
        if(hits.Length==1)return hits[0];
        if(hits.Length>1||feishu)return null;
        return apps.FirstOrDefault(name=>name.Equals(foreground,StringComparison.OrdinalIgnoreCase));
    }
    void RefreshTaskApps(bool reset=false){
        var list=At<ComboBox>("TaskApp");
        var previous=reset?null:list.SelectedItem as string;
        var apps=OpenApps();
        var prompt=Box("Prompt").Text.Trim();
        list.ItemsSource=apps;
        list.SelectedItem=previous!=null?apps.FirstOrDefault(x=>x==previous):SuggestApp(apps,prompt,LastAppName());
        Text("TaskPreview").Text=prompt.Replace('\r',' ').Replace('\n',' ');
        UpdateChoiceHint();
    }
    void UpdateChoiceHint(){
        var name=At<ComboBox>("TaskApp").SelectedItem as string;
        IslandButton("ContinueTask").IsEnabled=name!=null;
        Text("ChoiceHint").Text=name==null?"请选择一个应用。找不到时，请打开它的窗口后点刷新。":
            (name.Equals("Feishu",StringComparison.OrdinalIgnoreCase)?"已找到飞书。":"")+"请核对应用，点“继续”使用原指令。";
    }
    void SetMode(){
        int mode=modeIndex;
        Label("ModeNote").Text=new[]{"预演只生成计划，不向应用点击或输入。请先打开目标窗口并保持可见。","助手提供文字指引和标注，由你操作。可标记一至两个位置后提问。","会在指定应用中实际点击或输入。操作无法自动撤销。","需要单独授权真实键鼠操作，仅限选中应用。请让目标窗口保持在前。"}[mode];
        Label("ModeNote").Foreground=mode>=2?Brushes.DarkRed:Brushes.SlateGray;
        if(mode!=1)pins.Clear();
    }
    void SetProvider(){
        int i=Choice("Provider").SelectedIndex;
        if(i<0)return;
        Check("CloudVoice").IsChecked=false;
        Box("Model").Text=Models[i]; Get<PasswordBox>("Key").Clear();
        Label("KeyHint").Text=String.IsNullOrWhiteSpace(Environment.GetEnvironmentVariable(KeyVars[i]))?
            "输入接口密钥（"+KeyVars[i]+"）":"已检测到 "+KeyVars[i]+"，留空即可使用";
        Label("KeyNote").Text="密钥只在本次使用，点击保存可在此电脑加密记住。";
        try{
            string key=ReadVault("provider"+i);
            if(key!=""){Get<PasswordBox>("Key").Password=key;Label("KeyNote").Text="已读取当前用户加密保存的密钥。";}
        }catch(Exception){Label("KeyNote").Text="无法读取已保存的密钥。请重新输入。";}
        UpdateInfo();
    }
    static string Quote(string s){
        // Windows argv quoting. Do not run tasks through a shell.
        return "\""+Regex.Replace(s,@"(\\*)(""|$)",m=>new string('\\',2*m.Groups[1].Length)+(m.Groups[2].Length==0?"":"\\\""))+"\"";
    }
    Process Launch(string file,string args,bool server,string variable){
        var ps=new ProcessStartInfo(Path.Combine(Root,file),args){
            WorkingDirectory=Root,UseShellExecute=false,CreateNoWindow=true,RedirectStandardInput=true,
            RedirectStandardOutput=true,RedirectStandardError=true,StandardOutputEncoding=Encoding.UTF8,StandardErrorEncoding=Encoding.UTF8
        };
        var env=ps.EnvironmentVariables;
        foreach(string k in env.Keys.Cast<string>().ToArray()){
            if(k.StartsWith("FREEFALL_",StringComparison.OrdinalIgnoreCase)||k.EndsWith("_API_KEY",StringComparison.OrdinalIgnoreCase)||k.EndsWith("_BASE_URL",StringComparison.OrdinalIgnoreCase))
                env.Remove(k);
        }
        env["FREEFALL_OWNER_TOKEN"]=token; env["FREEFALL_OWNER_BRAIN"]=url;
        env["STARDIVE_DESKTOP_UI"]="1";env.Remove("STARDIVE_GUIDE_POINTS");
        if(server){
            env["FREEFALL_EXIT_WITH_APP"]="1";
            env["STARDIVE_PACE"]=((int)Get<Slider>("Speed").Value).ToString();
            if(variable!=null) env[variable]=secret;
            // Keep the helper's runtime metadata separate from the command-line edition.

            if(pins.Count!=0)env["STARDIVE_GUIDE_POINTS"]=json.Serialize(pins);
            string home=Path.Combine(Home,"Service");
            Directory.CreateDirectory(home);
            env["USERPROFILE"]=home;
        }
        return Process.Start(ps);
    }
    static void End(Process p){
        if(p==null)return;
        try {if(!p.HasExited){p.Kill();p.WaitForExit(1200);}} catch(InvalidOperationException){} catch(System.ComponentModel.Win32Exception){}
    }
    void Cancel(){
        StopVoice();StopSpeech();ClearMarks(true);CancelRun();
        if(!busy&&!shutting)Status("已停止","语音和屏幕标注已关闭。");
    }
    void CancelRun(){
        cancelled=true;Decide(false);
        if(client!=null){
            try{client.StandardInput.Close();}catch(Exception){}
        }
        End(brain);
        if(shutting&&client!=null){if(!client.WaitForExit(2500))End(client);}
    }
    string Clean(string s){
        if(!String.IsNullOrEmpty(secret))s=s.Replace(secret,"[密钥]");
        if(!String.IsNullOrEmpty(token))s=s.Replace(token,"[会话]");
        return s.Trim();
    }
    async Task<string> Call(string args,int timeout){
        string drive=args.Contains("--private ")&&modeIndex==3?"--desktop-drive ":"";
        client=Launch(@"bin\stardive-windows.exe",drive+"--brain "+url+" "+args,false,null);
        var output=client.StandardOutput.ReadToEndAsync(); var errors=ReadPipe(client,client.StandardError,false,generation);
        Process current=client;
        if(!await Task.Run(()=>current.WaitForExit(timeout))) {CancelRun();if(!current.WaitForExit(2200))End(current);cancelled=false;throw new Exception("客户端连接超时，请重试。");}
        var text=Clean((await output)+"\n"+(await errors));
        int code=current.ExitCode; current.Dispose(); client=null;
        if(cancelled)throw new OperationCanceledException();
        if(code!=0) {Box("Log").Text=text; throw new Exception("客户端报告错误，请展开运行详情，检查目标窗口、模型编号与密钥。");}
        if(!text.Contains("brain verified:"))throw new Exception("未能验证本机服务，本次任务已停止。");
        return text;
    }
    void Status(string state,string text,bool failed=false){
        Label("State").Text=state; Label("State").Foreground=failed?Brushes.Firebrick:Brushes.Teal;
        Box("Result").Text=text;Caption(text);
        SetPhase(failed?"problem":state=="已完成"?"reply":state=="已停止"?"ready":"working");
    }
    public Task Execute(){return ExecuteFor(null);}
    async Task ExecuteFor(string selected){
        if(busy||onboarding||finishing)return;
        int i=Choice("Provider").SelectedIndex,mode=modeIndex;
        string target=selected??Choice("Target").Text.Trim(),text=Box("Prompt").Text.Trim(),model=Box("Model").Text.Trim();
        bool full=target==All;
        Box("Log").Clear();Get<Expander>("Details").Visibility=Visibility.Collapsed;
        {
            if(text.Length==0){Status("待填写","请先输入任务指令。",true);Box("Prompt").Focus();return;}
            if((mode>=2&&(full||target.Length==0))||(selected!=null&&!OpenApps().Contains(selected,StringComparer.OrdinalIgnoreCase))){
                StopVoice();
                Label("State").Text="待选择";
                RefreshTaskApps(true);ShowIsland();SetPhase("chooseApp");
                if(selected!=null)Text("ChoiceHint").Text="原应用窗口已关闭，请重新选择或打开后刷新。";
                return;
            }
            if(target.EndsWith(".exe",StringComparison.OrdinalIgnoreCase))target=target.Substring(0,target.Length-4);
            if(target.Length==0 || target.IndexOfAny(Path.GetInvalidFileNameChars())>=0 || target.Equals("StarDiveDesktop",StringComparison.OrdinalIgnoreCase)){
                Status("待选择","请点更多 → 隐私与安全，展开应用列表，选择要共享的应用。也可以填写进程名，例如 notepad。",true);return;}
            if(!Regex.IsMatch(model,@"^[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,159}$")){Status("待填写","请检查模型编号或接入点。",true);return;}
            secret=Get<PasswordBox>("Key").Password.Trim();
            if(String.IsNullOrEmpty(secret))secret=Environment.GetEnvironmentVariable(KeyVars[i]);
            if(String.IsNullOrWhiteSpace(secret)){Status("缺少密钥","请点更多 → 模型与语音，填写 "+KeyVars[i]+"，再提交任务。",true);return;}
        }
        taskTarget=target;
        busy=true; cancelled=false;generation++;boundPid=0;
        masks.Clear();DrawCount=0;answer=steps=problem="";ClearLayer();ShowIsland();

        At<TextBox>("Input").IsReadOnly=true;IslandButton("Go").IsEnabled=false;
        Get<Grid>("Options").IsEnabled=false;
        Task<string> bout=null,berr=null;
        try{
            Status("正在连接","正在启动随安装包提供的本机服务…");
            var random=new byte[32]; using(var rng=RandomNumberGenerator.Create())rng.GetBytes(random);
            token=BitConverter.ToString(random).Replace("-","").ToLowerInvariant();
            var listener=new TcpListener(IPAddress.Loopback,0); listener.Start();
            int port=((IPEndPoint)listener.LocalEndpoint).Port; listener.Stop();
            url="ws://127.0.0.1:"+port+"/v1/session";
            string spec=(i==0?"ark:":"openrouter:")+model;
            brain=Launch(@"brain\python\python.exe","-I -B -X utf8 -u -m freefall.cli serve --host 127.0.0.1 --port "+port+
                " --only-named-hosted --config desktop.toml --stt off --provider "+spec,true,KeyVars[i]);
            bout=ReadPipe(brain,brain.StandardOutput,true,generation);berr=brain.StandardError.ReadToEndAsync();
            var timer=Stopwatch.StartNew();
            while(true){
                if(cancelled)throw new OperationCanceledException();
                if(brain.HasExited)throw new Exception("本机服务启动失败，请查看运行详情。");
                if(timer.ElapsedMilliseconds>60000)throw new Exception("本机服务启动超时，请重试。");
                if(System.Net.NetworkInformation.IPGlobalProperties.GetIPGlobalProperties().GetActiveTcpListeners().Any(ep=>ep.Port==port && ep.Address.Equals(IPAddress.Loopback)))break;
                await Task.Delay(180);
            }
            string probe=await Call("",12000);
            string recipients=probe.Split('\n').FirstOrDefault(s=>s.StartsWith("hosted services"))??"";
            {
                if(!recipients.Contains(i==0?"Volcengine Ark":"OpenRouter"))throw new Exception("接收方与所选模型不符，已取消共享。");
                Status("等待确认","请在对话框中确认本次共享范围和接收方。");
                string note=(full?"共享整个主屏幕，包括可见的其他窗口。":"共享应用　"+target+"（同一进程的多个窗口都可能被读取）")+"\n接收方　"+Providers[i]+"\n模型　"+model+"\n操作模式　"+Names[mode]+
                    "\n\n任务内容\n"+text.Substring(0,Math.Min(text.Length,300))+(text.Length>300?"…（请在主界面核对全文）":"")+
                    "\n\n将发送任务文字、画面和控件信息，可能产生模型费用。\n"+
                    (mode>=2?"会实际点击或输入，无法自动撤销。":"本次不会向应用点击或输入。")+
                    "\n\n服务报告\n"+recipients+"\n\n是否同意并继续？";
                if(MessageBox.Show(island,note,"确认本次任务",MessageBoxButton.YesNo,MessageBoxImage.Question,MessageBoxResult.No)!=MessageBoxResult.Yes||cancelled)
                    throw new OperationCanceledException();
                if(brain.HasExited)throw new Exception("本机服务已退出，请重试。");
            }
            Status("运行中","正在处理 "+target+" 的任务，请保持窗口可见。");
            string result=await Call(
                (full?"":"--private "+Quote(target))+" --mode "+Modes[mode]+" --seconds 150 --yes --text "+Quote(text),190000);
            Box("Log").Text=result;
            var replies=result.Split('\n').Where(s=>s.StartsWith("say: ")).Select(s=>s.Substring(5).Trim());
            int count=Regex.Matches(result,@"(?m)^c_\d+ ok=true").Count;
            if(result.Contains("stopped:"))throw new OperationCanceledException();

            if(problem!="")throw new Exception(problem);
            if(result.Contains(" ok=false")||result.Contains("first capture sent no frame"))
                throw new Exception("部分步骤未完成，请查看运行详情。");
            string reply=String.Join("\n",replies);
            Status("已完成",
                (answer.Length>0?answer:reply.Length>0?reply:"已处理 "+count+" 条指令。")+(steps==""?"":"\n"+steps));
        }catch(Exception e){
            if(cancelled || e is OperationCanceledException) Status("已停止","已取消本次任务。已发生的操作不会自动撤销。");
            else{
                if(berr!=null && berr.Status==TaskStatus.RanToCompletion)Box("Log").Text+="\n"+Clean(berr.Result);
                Status("未完成",Clean(problem==""?e.Message:problem),true);
            }
        }finally{
            Decide(false);End(client);End(brain);
            generation++;pins.Clear();Remember(text,target+" · "+Names[mode]);
            At<TextBox>("Input").IsReadOnly=false;IslandButton("Go").IsEnabled=true;
            if(client!=null)client.Dispose();if(brain!=null)brain.Dispose();
            client=null;brain=null;secret=token=taskTarget=null;busy=false;
            Get<Grid>("Options").IsEnabled=true;
            Get<Expander>("Details").Visibility=Box("Log").Text.Trim().Length>0?Visibility.Visible:Visibility.Collapsed;
        }
    }
}
