using System;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media;
using System.Windows.Media.Animation;
using System.Windows.Threading;
public sealed partial class Desktop {
    string phase="";
    bool heldMouse;
    void SetPhase(string next){
        if(shutting)return;
        if(pending!=null)next="approval";
        if(next=="ready"&&listening)next="listening";
        phase=next;
        bool ready=next=="ready",typing=next=="typing",talk=next=="listening",waiting=next=="approval";
        bool picking=next=="chooseApp";
        bool working=next=="working",reading=next=="reply"||next=="problem",light=reading||waiting||picking;
        var shell=At<Border>("Shell");
        shell.Background=Paint(light?"#FCFBF8":"#101729");
        shell.BorderBrush=Paint(light?"#CBCDCB":"#3A4557");
        shell.CornerRadius=new CornerRadius(light?19:typing||working?32:29);
        var area=SystemParameters.WorkArea;
        double center=phaseInitialized?island.Left+island.Width/2:area.Left+area.Width/2;
        island.Width=waiting||next=="reply"?486:typing||reading||picking?456:working?416:talk?348:368;
        island.Height=waiting?212:next=="reply"?268:reading||picking?168:typing||working?64:58;
        At<DockPanel>("Headline").Height=light?56:island.Height-2;
        island.Left=Math.Max(area.Left,Math.Min(area.Right-island.Width,center-island.Width/2));
        island.Top=phaseInitialized?Math.Max(area.Top,Math.Min(area.Bottom-island.Height,island.Top)):area.Top+10;
        phaseInitialized=true;
        Visible(At<Grid>("Body"),typing);Visible(At<StackPanel>("Grip"),!ready&&!typing);
        Visible(At<StackPanel>("Approval"),waiting);Visible(At<DockPanel>("Reading"),reading);
        Visible(At<StackPanel>("AppChoice"),picking);
        bool point=modeIndex==1&&Check("ShowMarks").IsChecked==true&&(ready||typing);
        Visible(At<UIElement>("Wing"),point);Visible(At<Grid>("Orbit"),working||talk);
        Visible(At<Image>("Emblem"),!point&&!working&&!talk);
        Text("HoldTitle").Text=point?"指着问":"按住说话";
        Visible(IslandButton("Hold"),ready);Visible(IslandButton("Live"),ready);
        Visible(IslandButton("Keyboard"),ready||talk||reading||picking);Visible(IslandButton("Go"),typing);
        Visible(IslandButton("Clear"),typing&&pins.Count>0);
        IslandButton("Clear").Content=pins.Count>1?"A B ×":"A ×";
        Visible(IslandButton("Main"),!waiting);Visible(IslandButton("Dismiss"),!listening&&(reading||typing||ready||picking));
        IslandButton("Dismiss").Foreground=Paint(light?"#50595D":"#BDCAE3");
        Visible(IslandButton("Stop"),talk||working||waiting||listening);
        IslandButton("Main").Foreground=Paint(light?"#50595D":"#BDCAE3");
        Text("State").Foreground=Paint(light?"#191F21":"#F9FBFF");
        Text("Scope").Foreground=Paint(light?"#50595D":"#B7C5DE");
        Text("State").Text=waiting?"请你决定":talk?"正在听":next=="problem"?"需要你处理":reading?"回复":Label("State").Text;
        Text("Scope").Text=talk?(continuous?"说完稍停，随时开口打断":"松开后提交"):Names[modeIndex]+"  ·  "+(CurrentTarget==""?"尚未选择应用":CurrentTarget);
        if(picking){
            Text("State").Text="选择本次操作的应用";
            Text("Scope").Text=Names[modeIndex]+"  ·  仅本次有效，继续后仍需确认";
        }
        if(listening&&!talk)Text("Scope").Text="麦克风已开启  ·  "+Text("Scope").Text;
        At<Grid>("Orbit").BeginAnimation(UIElement.OpacityProperty,working||talk?
            new DoubleAnimation(.45,1,TimeSpan.FromMilliseconds(720)){AutoReverse=true,RepeatBehavior=RepeatBehavior.Forever}:null);
        if(reading)At<TextBox>("Caption").ScrollToHome();
        InputChanged();
    }
    bool phaseInitialized;
    void InputChanged(){
        Visible(Text("Hint"),Box("Prompt").Text.Length==0);
        IslandButton("Go").IsEnabled=!busy&&!String.IsNullOrWhiteSpace(Box("Prompt").Text);
        Text("Hint").Text=pins.Count==0?(modeIndex==1&&Check("ShowMarks").IsChecked==true?"输入问题，或拖出左侧的翼来指位置":"输入指令"):pins.Count==1?"想问什么？再拖一次可加 B":"想比较什么？";
    }
    void Edit(){
        if(busy||pending!=null||onboarding||shutting)return;
        StopVoice();StopSpeech();ShowIsland();SetPhase("typing");
        island.Activate();
        island.Dispatcher.BeginInvoke(DispatcherPriority.Input,new Action(delegate{
            if(phase=="typing"){var input=Box("Prompt");input.Focus();Keyboard.Focus(input);input.CaretIndex=input.Text.Length;}
        }));
    }
    void VoiceError(string message){
        StopVoice();Label("VoiceNote").Text=message;
        if(!busy){Caption(message);SetPhase("problem");}
    }
    void IslandEvents(){
        At<Image>("Emblem").Source=View.Icon;
        var input=Box("Prompt");
        input.TextChanged+=delegate{InputChanged();};
        input.KeyDown+=async delegate(object sender,KeyEventArgs e){
            if(e.Key==Key.Enter){e.Handled=true;if(IslandButton("Go").IsEnabled)await Execute();}
            if(e.Key==Key.Escape){e.Handled=true;SetPhase("ready");}
        };
        IslandButton("Go").Click+=async delegate{await Execute();};
        IslandButton("RefreshApps").Click+=delegate{RefreshTaskApps();};
        At<ComboBox>("TaskApp").SelectionChanged+=delegate{UpdateChoiceHint();};
        IslandButton("ContinueTask").Click+=async delegate{
            if(phase!="chooseApp"||busy)return;
            var app=At<ComboBox>("TaskApp").SelectedItem as string;
            if(app!=null)await ExecuteFor(app);
        };
        IslandButton("Keyboard").Click+=delegate{Edit();};
        IslandButton("Dismiss").Click+=delegate{if(phase=="ready")island.Hide();else SetPhase("ready");};
        IslandButton("Copy").Click+=delegate{try{Clipboard.SetText(At<TextBox>("Caption").Text);}catch(Exception){IslandButton("Copy").Content="请重试";}};
        IslandButton("Retry").Click+=delegate{if(phase=="reply")input.Clear();Edit();};
        IslandButton("Main").Click+=delegate{if(phase=="typing")SetPhase("ready");ShowMain();};
        Button("Float").Click+=delegate{Edit();};
        var mark=At<Grid>("Mark");
        mark.MouseLeftButtonDown+=delegate{
            if(modeIndex==1&&(phase=="typing"||phase=="ready")&&!busy&&Check("ShowMarks").IsChecked==true){mark.CaptureMouse();mark.Cursor=Cursors.Cross;}
            else island.DragMove();
        };
        mark.MouseLeftButtonUp+=delegate{
            if(!mark.IsMouseCaptured)return;
            mark.ReleaseMouseCapture();mark.Cursor=Cursors.SizeAll;
            var p=Mouse.GetPosition(island);
            if(!busy&&!new Rect(0,0,island.Width,island.Height).Contains(p))Pin();
        };
        At<Grid>("Center").MouseLeftButtonDown+=delegate(object sender,MouseButtonEventArgs e){
            if(e.OriginalSource==sender)island.DragMove();
        };
        SetPhase("ready");
    }
}
