using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Data;
using System.Windows.Input;
using System.Windows.Interop;
using System.Windows.Markup;
using System.Windows.Media;
using System.Windows.Threading;
using Forms=System.Windows.Forms;
using Map=System.Collections.Generic.Dictionary<string,object>;

public sealed partial class Desktop {
    Window island;
    T At<T>(string id) where T:class {return (T)island.FindName(id);}
    Button IslandButton(string id){return At<Button>(id);}
    TextBlock Text(string id){return At<TextBlock>(id);}
    CheckBox Check(string id){return Get<CheckBox>(id);}
    readonly JavaScriptSerializer json=new JavaScriptSerializer();
    readonly DispatcherTimer pulse=new DispatcherTimer{Interval=TimeSpan.FromMilliseconds(65)};
    Forms.NotifyIcon tray;
    IntPtr hwnd;
    bool shutting,escDown,hotMic;
    int voiceKey=0x56;
    string voiceShortcut="Alt + Shift + V";
    DateTime lastEsc,expiry,readyToApprove;
    string pending,steps="",answer="",problem="",lastScope="";
    int generation;
    public int DrawCount;
    const string All="整个主屏幕（仅指导或预演）";
    [DllImport("user32.dll")] static extern bool RegisterHotKey(IntPtr h,int id,uint modifiers,uint key);
    [DllImport("user32.dll")] static extern bool UnregisterHotKey(IntPtr h,int id);
    [DllImport("user32.dll")] static extern short GetAsyncKeyState(int key);
    [DllImport("user32.dll")] static extern bool SetWindowDisplayAffinity(IntPtr h,uint flags);
    [DllImport("user32.dll")] static extern bool SetProcessDpiAwarenessContext(IntPtr ctx);
    [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr h);
    [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr h,out int pid);
    IntPtr lastApp,islandHandle;
    string LastAppName(){
        int pid;
        if(lastApp==IntPtr.Zero||GetWindowThreadProcessId(lastApp,out pid)==0)return null;
        try{using(var p=Process.GetProcessById(pid))return p.ProcessName;}
        catch(ArgumentException){return null;}
        catch(InvalidOperationException){return null;}
        catch(System.ComponentModel.Win32Exception){return null;}
    }
    [DllImport("user32.dll")] static extern bool GetCursorPos(out CursorPoint pt);
    [StructLayout(LayoutKind.Sequential)] struct CursorPoint {public int X,Y;}
    static string Str(Map data,string k){object value;return data.TryGetValue(k,out value)?Convert.ToString(value):"";}
    void SetupIsland(){
        using(var s=typeof(Desktop).Assembly.GetManifestResourceStream("Island.xaml"))
            island=(Window)XamlReader.Load(s);
        island.Icon=View.Icon;
        var area=SystemParameters.WorkArea;
        island.Left=Math.Max(area.Left,area.Right-island.Width-22); island.Top=area.Top+22;
        island.SourceInitialized+=delegate{
            islandHandle=new WindowInteropHelper(island).Handle;
            SetWindowDisplayAffinity(islandHandle,17);
        };
        island.Closing+=delegate(object sender,System.ComponentModel.CancelEventArgs e){if(!shutting){e.Cancel=true;Cancel();island.Hide();}};
        At<StackPanel>("Grip").MouseLeftButtonDown+=delegate{island.DragMove();};
        IslandEvents();
        Button("History").Click+=delegate{ShowHistory();};
        IslandButton("Clear").Click+=delegate{RemovePin();};
        IslandButton("Stop").Click+=delegate{Cancel();};
        IslandButton("Deny").Click+=delegate{Decide(false);};
        IslandButton("Allow").Click+=delegate{if(DateTime.UtcNow>=readyToApprove)Decide(true);};
        Check("ShowMarks").Unchecked+=delegate{ClearMarks(true);SetPhase(phase);};
        Check("ShowMarks").Checked+=delegate{SetPhase(phase);};
        SetupVoice();LoadHistory();
        View.SourceInitialized+=delegate{
            hwnd=new WindowInteropHelper(View).Handle;
            SetWindowDisplayAffinity(hwnd,17);
            HwndSource.FromHwnd(hwnd).AddHook(Hotkey);
            openShortcut=Bind(51,0x53,0x78,"S","F9");
            pinShortcut=Bind(52,0x50,0x79,"P","F10");
            voiceShortcut=Bind(53,0x56,0x7a,"V","F11");
            Label("HotHint").Text=openShortcut;
            Text("HoldLabel").Text=voiceShortcut.StartsWith("（")?"鼠标":voiceShortcut;
            Label("VoiceNote").Text="按住 "+voiceShortcut+" 说话。指导模式下，按 "+pinShortcut+" 标记鼠标所在位置。";
            Label("ShortcutList").Text="打开指令框　　　　"+openShortcut+"\n按住说话　　　　　"+voiceShortcut+"\n标记当前位置　　　"+pinShortcut+"\n清除标注　　　　　Esc\n停止并关麦　　　　Esc  Esc";
        };
        View.Loaded+=delegate{
            if(tray!=null)return;
            if(!onboarding){ShowIsland();View.Hide();}
            tray=new Forms.NotifyIcon{Text="StarDive 智能助手",Icon=System.Drawing.Icon.ExtractAssociatedIcon(Path.Combine(Root,"StarDiveDesktop.exe")),Visible=true};
            var menu=new Forms.ContextMenuStrip();
            menu.Items.Add("打开设置",null,delegate{ShowMain();});
            menu.Items.Add("检查更新",null,delegate{ShowMain();CheckUpdates(true);});
            menu.Items.Add("显示悬浮窗",null,delegate{ShowIsland();});
            menu.Items.Add("停止并关麦",null,delegate{Cancel();});
            menu.Items.Add("退出",null,delegate{ExitApp();});
            tray.ContextMenuStrip=menu;
            tray.DoubleClick+=delegate{ShowMain();};
            pulse.Tick+=Tick;pulse.Start();
        };
        View.Closing+=delegate(object sender,System.ComponentModel.CancelEventArgs e){
            if(!onboarding)SavePrefs(true);
            if(!quit&&!onboarding){e.Cancel=true;View.Hide();ShowIsland();return;}
            shutting=true;pulse.Stop();Cancel();
            for(int k=51;k<=53;k++)UnregisterHotKey(hwnd,k);
            if(tray!=null){tray.Visible=false;tray.Dispose();}
            if(island!=null)island.Close();
            if(speaker!=null)speaker.Dispose();
        };
    }
    string Bind(int id,uint key,uint fallback,string first,string second){
        if(RegisterHotKey(hwnd,id,0x4005,key))return "Alt + Shift + "+first;
        if(RegisterHotKey(hwnd,id,0x4006,fallback)){
            if(id==53)voiceKey=(int)fallback;
            return "Ctrl + Shift + "+second;
        }
        return "（快捷键被占用）";
    }
    void ShowMain(){View.Show();View.WindowState=WindowState.Normal;View.Activate();}
    void ShowIsland(){if(onboarding){ShowMain();return;}if(!shutting && !island.IsVisible)island.Show();}
    void Caption(string value){
        At<TextBox>("Caption").Text=value;
    }
    IntPtr Hotkey(IntPtr h,int msg,IntPtr arg,IntPtr l,ref bool handled){
        if(msg==0x312){
            int id=arg.ToInt32();handled=true;
            if(onboarding)return IntPtr.Zero;
            if(id==51&&!busy){if(Check("AutoListen").IsChecked==true)StartVoice(true);else Edit();}
            if(id==52&&!busy)Pin();
            if(id==53&&!hotMic){hotMic=StartVoice(false);if(hotMic)VoicePin(false);}
        }
        return IntPtr.Zero;
    }
    void Tick(object sender,EventArgs args){
        if(!busy&&modeIndex>=2){
            var front=GetForegroundWindow();
            if(front!=IntPtr.Zero&&front!=hwnd&&front!=islandHandle)lastApp=front;
        }
        if(heldMouse&&GetAsyncKeyState(1)>=0){heldMouse=false;ReleaseVoice();}
        if(hotMic&&GetAsyncKeyState(voiceKey)>=0){hotMic=false;VoicePin(true);ReleaseVoice();}
        bool down=GetAsyncKeyState(27)<0;
        var now=DateTime.UtcNow;
        if(down&&!escDown){
            if(pending!=null)Decide(false);
            ClearMarks(true);InputChanged();
            if((now-lastEsc).TotalMilliseconds<1000){Cancel();lastEsc=DateTime.MinValue;}else lastEsc=now;
        }
        escDown=down;
        string scope=Choice("Target").Text.Trim();
        if(scope!=lastScope){lastScope=scope;ClearMarks(false);InputChanged();}
        if(phase=="working"&&!finishing)Text("State").Text=Label("State").Text;
        if(pending!=null){
            int seconds=(int)Math.Ceiling((expiry-now).TotalSeconds);
            Text("Seconds").Text="确认这一步？   "+seconds+" 秒后自动拒绝";
            IslandButton("Allow").IsEnabled=now>=readyToApprove;
            if(seconds<=0)Decide(false);
        }
        ExpireMarks(now);
    }
    void Reply(object value){
        try{if(brain!=null&&!brain.HasExited){brain.StandardInput.WriteLine(json.Serialize(value));brain.StandardInput.Flush();}}catch(IOException){}catch(InvalidOperationException){}
    }
    void Decide(bool approve){
        if(pending==null)return;
        string id=pending;pending=null;
        bool accepted=approve&&DateTime.UtcNow<expiry&&DateTime.UtcNow>=readyToApprove;
        if(accepted&&modeIndex==3)FocusTarget();
        Reply(new{id=id,ok=accepted});
        steps+=(accepted?" · 已批准一步":" · 已拒绝一步");
        SetPhase(busy?"working":"ready");
    }
    void FocusTarget(){
        try{
            if(boundPid!=0)using(var p=Process.GetProcessById(boundPid))SetForegroundWindow(p.MainWindowHandle);
        }catch(Exception){}
    }
    async Task<string> ReadPipe(Process process,StreamReader stream,bool service,int run){
        var lines=new StringBuilder();
        string line;
        while((line=await stream.ReadLineAsync())!=null){
            if(generation!=run||shutting)continue;
            if(line.StartsWith(service?"SDUI ":"SDMASK ",StringComparison.Ordinal)){
                try{
                    var m=(Map)json.DeserializeObject(line.Substring(service?5:7));
                    if(service)Event(m);
                    else ReceiveMasks(m);
                }catch(Exception e){problem="无法显示助手事件。"+e.Message;}
            }else if(lines.Length<16000)lines.AppendLine(line);
        }
        return lines.ToString();
    }
    void Event(Map msg){
        if(cancelled)return;
        string id=Str(msg,"id"),v=Str(msg,"verb");
        switch(Str(msg,"event")){
            case "approve":
                if(pending!=null||String.IsNullOrEmpty(id)){Reply(new{id=id,ok=false});return;}
                StopSpeech();ShowIsland();pending=id;
                At<TextBox>("Summary").Text=Str(msg,"summary");
                expiry=DateTime.UtcNow.AddSeconds(Math.Min(60,Convert.ToDouble(msg["seconds"])));
                readyToApprove=DateTime.UtcNow.AddMilliseconds(900);
                IslandButton("Allow").IsEnabled=false;
                SetPhase("approval");
                break;
            case "dismiss":if(pending==id)Decide(false);break;
            case "say":
                var s=Clean(Str(msg,"text"));
                answer+=(answer.Length>0?"\n":"")+s; Caption(s);Box("Result").Text=answer;
                if(Check("ReadAloud").IsChecked==true)Speak(s);
                break;
            case "problem":problem=Clean(Str(msg,"text"));Caption(problem);break;
            case "status":
                if(Str(msg,"label")=="Working")Label("State").Text="处理中";
                break;
            case "draw":
                bool shown=false;
                try{shown=Draw(msg);if(shown)DrawCount++;}
                finally{Reply(new{id=id,ok=shown});}
                break;
            case "step":
                string[] verbs={"click","move","type","el_type","el_press","focus","el_focus","drag","scroll","press","inspect","double","hold","release","open"};
                string[] words={"点击","移动","输入","输入","按下控件","聚焦","聚焦","拖动","滚动","按键","查看","双击","按住","松开","打开"};
                int n=Array.IndexOf(verbs,v);
                if(n>=0){
                    string verb=words[n];
                    steps+=(steps.Length==0?"":" → ")+verb;
                    Caption(verb+"    "+CurrentTarget);
                }
                if(msg["point"]!=null&&msg["surface"]!=null){
                    var shape=(Map)msg["surface"];shape["shape"]="point";shape["args"]=msg["point"];
                    Draw(shape);
                }
                break;
        }
    }
}
