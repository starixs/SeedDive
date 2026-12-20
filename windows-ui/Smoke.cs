using System;
using System.IO;
using System.Reflection;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Media.Imaging;

class Smoke {

 static void Click(Window w,string name){
    var b=(Button)w.FindName(name);
    if(!b.IsVisible||!b.IsEnabled)throw new Exception(name+" unavailable");
    b.RaiseEvent(new RoutedEventArgs(Button.ClickEvent));w.UpdateLayout();
 }
 static void Check(Window w,string id){
    var element=w.FindName(id) as UIElement;
    if(element==null||!element.IsVisible)throw new Exception("missing "+id);
    Console.WriteLine(id+" visible");
 }
 static void Shot(Window w,string path){
    w.UpdateLayout();
    var surface=(FrameworkElement)w.Content;
    var frame=new RenderTargetBitmap((int)Math.Round(surface.ActualWidth),(int)Math.Round(surface.ActualHeight),96,96,PixelFormats.Pbgra32);
    var paint=new DrawingVisual();
    using(var ctx=paint.RenderOpen()){
        var rect=new Rect(0,0,surface.ActualWidth,surface.ActualHeight);
        ctx.DrawRectangle(w.Background,null,rect);
        ctx.DrawRectangle(new VisualBrush(surface){ViewboxUnits=BrushMappingMode.Absolute,Viewbox=rect},null,rect);
    }
    frame.Render(paint);
    var png=new PngBitmapEncoder();png.Frames.Add(BitmapFrame.Create(frame));
    using(var f=File.Create(path))png.Save(f);
 }
 [STAThread] static int Main(string[] args) {
    Console.OutputEncoding=new System.Text.UTF8Encoding(false);
    Environment.SetEnvironmentVariable("ARK_API_KEY",null);Environment.SetEnvironmentVariable("OPENROUTER_API_KEY",null);
    var app=new Application{ShutdownMode=ShutdownMode.OnMainWindowClose};
    try{
    var type=Assembly.LoadFrom(Path.GetFullPath(args[0])).GetType("Desktop");
    var obj=Activator.CreateInstance(type);
    var w=(Window)type.GetField("View").GetValue(obj);
    if(w.FindName("Demo")!=null)throw new Exception("unexpected entry");
    var dir=Path.GetDirectoryName(args[1]);
    int code=1;
    bool started=false;
    w.ContentRendered+=async delegate{
      if(started)return;started=true;
      try{
        await Task.Delay(220);
        Check(w,"WizardHeader");Check(w,"WizardUpdate");Check(w,"ModelPage");
        if(((Button)w.FindName("Next")).IsEnabled)throw new Exception("empty key");
        Shot(w,args[1]);
        var box=(PasswordBox)w.FindName("Key");
        box.Password="layout-test";Click(w,"Next");Check(w,"PrivacyPage");
        Click(w,"Back");box.Clear();
        Click(w,"Skip");
        var island=(Window)type.GetField("island",BindingFlags.NonPublic|BindingFlags.Instance).GetValue(obj);
        await Task.Delay(180);
        Check(island,"Hold");Check(island,"Keyboard");Check(island,"Main");
        if(w.IsVisible||((Grid)island.FindName("Body")).IsVisible)throw new Exception("not compact");
        Shot(island,Path.Combine(dir,"island.png"));
        Click(island,"Keyboard");await Task.Delay(150);Check(island,"Input");
        if(((Button)island.FindName("Go")).IsEnabled)throw new Exception("empty submit enabled");
        Shot(island,Path.Combine(dir,"typing.png"));
        var input=(TextBox)island.FindName("Input");input.Text=" ";input.Clear();
        Click(island,"Main");await Task.Delay(240);
        Check(w,"General");Check(w,"Sidebar");Check(w,"CheckUpdate");Shot(w,Path.Combine(dir,"settings.png"));
        var scroll=(ScrollViewer)w.FindName("Scroll");
        scroll.ScrollToEnd();await Task.Delay(120);
        Check(w,"LaunchAtLogin");Check(w,"DailyUpdates");Check(w,"ManualUpdate");
        if(((CheckBox)w.FindName("DailyUpdates")).IsChecked==true)throw new Exception("opt-in");
        Shot(w,Path.Combine(dir,"updates.png"));scroll.ScrollToTop();
        Click(w,"Mode2");Click(w,"Mode1");Check(island,"Wing");
        Click(island,"Keyboard");await Task.Delay(100);
        Shot(island,Path.Combine(dir,"guide.png"));Click(island,"Dismiss");
        var target=(ComboBox)w.FindName("Target");
        Click(w,"Nav2");Click(w,"ScreenMode");Click(w,"Nav0");
        string screen=target.Text;
        Click(w,"Mode3");Check(w,"SafetyPage");
        ((CheckBox)w.FindName("DriveConsent")).IsChecked=true;
        if(!(type.GetField("modeIndex",BindingFlags.NonPublic|BindingFlags.Instance).GetValue(obj).Equals(3)))throw new Exception("drive");
        Click(island,"Keyboard");input.Text="在飞书中打开日历";Click(island,"Go");
        Check(island,"AppChoice");Check(island,"ContinueTask");
        var picker=(ComboBox)island.FindName("TaskApp");
        if(screen.Length==0||picker.Items.Contains(screen)||target.Text!=screen||input.Text!="在飞书中打开日历")throw new Exception("unsafe selection or lost prompt");
        var suggest=type.GetMethod("SuggestApp",BindingFlags.NonPublic|BindingFlags.Static);
        if((string)suggest.Invoke(null,new object[]{new[]{"notepad","Feishu"},input.Text,"notepad"})!="Feishu"||
           suggest.Invoke(null,new object[]{new[]{"notepad"},input.Text,"notepad"})!=null||
           suggest.Invoke(null,new object[]{new[]{"Feishu","Lark"},input.Text,"Feishu"})!=null||
           (string)suggest.Invoke(null,new object[]{new[]{"notepad"},"打开日历","notepad"})!="notepad")
            throw new Exception("incorrect app suggestion");
        if(picker.Items.Contains("Feishu")&&!picker.Items.Contains("Lark")&&(string)picker.SelectedItem!="Feishu")throw new Exception("missed Feishu window");
        Click(island,"RefreshApps");Check(island,"AppChoice");
        Shot(island,Path.Combine(dir,"choose.png"));
        picker.SelectedIndex=-1;
        if(((Button)island.FindName("ContinueTask")).IsEnabled)throw new Exception("no selection");
        if(picker.Items.Count>0){
            picker.SelectedIndex=picker.Items.Contains("Feishu")?picker.Items.IndexOf("Feishu"):0;
            Click(island,"ContinueTask");
            if(((TextBlock)w.FindName("State")).Text!="缺少密钥"||target.Text!=screen)throw new Exception("continue did not validate or changed settings");
        }
        Click(island,"Keyboard");Check(island,"Input");
        if(input.Text!="在飞书中打开日历")throw new Exception("lost prompt on edit");
        Click(island,"Dismiss");target.Text="";
        Click(w,"Mode2");Click(island,"Keyboard");Click(island,"Go");
        Check(island,"AppChoice");Click(island,"Dismiss");
        Click(w,"Mode1");target.Text=screen;Click(island,"Keyboard");Click(island,"Go");
        if(((TextBlock)w.FindName("State")).Text!="缺少密钥")throw new Exception("whole-screen guide");
        Click(island,"Dismiss");target.Text="";
        Click(w,"Mode0");Click(w,"Nav1");Click(w,"Tab1");Check(w,"VoicePage");
        Click(w,"Tab0");((ComboBox)w.FindName("Provider")).SelectedIndex=1;
        if(!((TextBox)w.FindName("Model")).Text.StartsWith("anthropic"))throw new Exception("provider");
        Click(w,"Nav3");Check(w,"AboutPage");
        Click(w,"Nav0");Click(w,"Tab1");Check(w,"ShortcutList");
        if(((Button)w.FindName("ManualUpdate")).IsVisible)throw new Exception("wrong settings page");
        Shot(w,Path.Combine(dir,"shortcuts.png"));
        Console.WriteLine(((TextBlock)w.FindName("ShortcutList")).Text);
        Click(island,"Keyboard");input.Text="验证未配置时的提交保护";
        Click(island,"Go");Check(island,"Reading");
        if(((TextBlock)w.FindName("State")).Text!="待选择")throw new Exception("missing scope validation");
        Click(island,"Dismiss");Check(island,"Hold");
        Click(island,"Dismiss");if(island.IsVisible)throw new Exception("hide");
        Click(w,"Float");Check(island,"Input");
        code=0;
      }catch(Exception e){Console.WriteLine(e);}
      finally{type.GetField("onboarding",BindingFlags.NonPublic|BindingFlags.Instance).SetValue(obj,true);type.GetMethod("ExitApp",BindingFlags.NonPublic|BindingFlags.Instance).Invoke(obj,null);}
    };
    app.Run(w);return code;
    }catch(Exception e){Console.WriteLine(e);return 2;}
 }
}
