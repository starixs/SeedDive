using System;
using System.Diagnostics;
using System.IO;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Input;
using Map=System.Collections.Generic.Dictionary<string,object>;

public sealed partial class Desktop {
    int modeIndex,section,setupStep;
    bool onboarding,quit;
    string openShortcut,pinShortcut;
    readonly string[] titles={"通用与快捷键","模型与语音","隐私与安全","高级与关于"};
    readonly string[,] tabs={{"通用","快捷键"},{"模型与服务","语音"},{"隐私与共享","安全"},{"高级与关于",""}};
    readonly string[,] pages={{"General","KeysPage"},{"ModelPage","VoicePage"},{"PrivacyPage","SafetyPage"},{"AboutPage","AboutPage"}};
    static SolidColorBrush Paint(string color){return new SolidColorBrush((Color)ColorConverter.ConvertFromString(color));}
    static void Visible(UIElement e,bool show){e.Visibility=show?Visibility.Visible:Visibility.Collapsed;}
    void Display(string id,bool show){Visible(Get<UIElement>(id),show);}
    static void SelectButton(Button b,bool on,bool outline){
        b.Background=on?Paint("#E0F5FA"):Brushes.Transparent;
        b.Foreground=Paint(on?"#006781":"#50595D");
        b.FontWeight=on?FontWeights.SemiBold:FontWeights.Normal;
        if(outline)b.BorderBrush=Paint(on?"#006781":"#E4E3DF");
    }
    void PickMode(int i){
        if(busy)return;
        if(i==3&&Check("DriveConsent").IsChecked!=true){
            Page(2,true);return;
        }
        modeIndex=i;SetMode();
        At<Grid>("Mark").ToolTip=i==1?"拖动到要提问的位置":"拖动小岛";
        for(int k=0;k<4;k++)SelectButton(Button("Mode"+k),k==i,true);
        if(i!=1)ClearMarks(false);
        if(phase=="chooseApp")SetPhase("typing");
        else if(phase=="ready"||phase=="typing")SetPhase(phase);
    }
    void Page(int index,bool secondary=false){
        section=index;
        Display("Sidebar",!onboarding);Display("SettingsHeader",!onboarding);Display("Tabs",!onboarding&&index!=3);
        Display("WizardHeader",onboarding);Display("WizardTitle",onboarding);Display("WizardFooter",onboarding);
        Label("WizardTitle").Text=setupStep==0?"模型与密钥":"权限与共享范围";
        Label("Stage1").Foreground=Paint(setupStep==0?"#006781":"#50595D");
        Label("Stage2").Foreground=Paint(setupStep==1?"#006781":"#50595D");
        Display("Back",setupStep==1);Button("Next").Content=setupStep==0?"继续   →":"同意并完成   ✓";
        Get<Grid>("Options").Margin=onboarding?new Thickness(0,0,0,14):new Thickness(26,8,26,26);
        string page=pages[index,secondary?1:0];
        foreach(var id in pages)Display(id,id==page);
        Label("SectionTitle").Text=titles[index];
        for(int i=0;i<4;i++)SelectButton(Button("Nav"+i),i==index,false);
        for(int i=0;i<2;i++){
            bool selected=(i==1)==secondary;
            Button("Tab"+i).Content=(selected?"✓  ":"")+tabs[index,i];
            SelectButton(Button("Tab"+i),selected,true);
        }
        UpdateInfo();Get<ScrollViewer>("Scroll").ScrollToTop();
    }
    string SelectedKey(){
        var value=Get<PasswordBox>("Key").Password.Trim();
        return value.Length>0?value:Environment.GetEnvironmentVariable(KeyVars[Choice("Provider").SelectedIndex]);
    }
    void UpdateInfo(){
        int i=Choice("Provider").SelectedIndex;
        if(i<0)return;
        string target=Choice("Target").Text.Trim();
        bool full=target==All;
        Label("CurrentModel").Text=Box("Model").Text;
        Label("Shared").Text=full?"整个屏幕":target==""?"选择应用":"仅 "+target;
        Label("KeyLabel").Text=i==0?"方舟 API 密钥":"OpenRouter API 密钥";
        Label("Recipient").Text="接收方为"+Providers[i]+"。模型调用可能产生费用。";
        Label("ShareRecipient").Text="接收方为"+Providers[i]+"。每次提交前确认共享，默认不录音。";
        Label("ShareNote").Text=full?"整个主屏幕的可见内容都会发送给模型。仅适用于预演和指导。":"仅发送所选应用的窗口和控件信息。请保持目标窗口可见。";
        Label("ArkSelected").Text=i==0?"✓":"";
        Get<Border>("ArkChoice").Background=Paint(i==0?"#E0F5FA":"#FCFBF8");
        Get<Border>("ArkChoice").BorderBrush=Paint(i==0?"#006781":"#E4E3DF");
        Display("KeyLink",i==0);
        Display("AppPicker",!full);
        SelectButton(Button("PrivateMode"),!full,true);SelectButton(Button("ScreenMode"),full,true);
        if(onboarding){
            bool missing=String.IsNullOrWhiteSpace(SelectedKey());
            Button("Next").IsEnabled=setupStep==0?!missing&&Box("Model").Text.Trim().Length>0:target.Length>0;
            Label("FooterNote").Text=setupStep==0?(missing?"请填写密钥，或稍后再设置。":"下一步选择共享范围。"):(target==""?"请选择共享应用。":"可随时在设置中更改。");
        }
    }
    void BeginSetup(){
        onboarding=true;setupStep=0;
        View.Title="设置 StarDive";View.Width=868;View.Height=Math.Min(680,SystemParameters.WorkArea.Height-16);
        Page(1);
    }
    void FinishSetup(bool persist){
        onboarding=false;View.Title="StarDive 设置";
        View.Width=880;Page(0);View.Hide();ShowIsland();SetPhase("ready");
        if(persist)SavePrefs(true);
        CheckIfDue();
    }
    void SavePrefs(bool onboarded){
        try{
            WriteVault("preferences",json.Serialize(new{onboarded=onboarded,provider=Choice("Provider").SelectedIndex,model=Box("Model").Text,
                target=Choice("Target").Text,mode=modeIndex==3?0:modeIndex,read=Check("ReadAloud").IsChecked==true,
                marks=Check("ShowMarks").IsChecked==true,history=Check("SaveHistory").IsChecked==true,speed=Get<Slider>("Speed").Value}));
        }catch(Exception){Label("KeyNote").Text="未能保存偏好设置。";}
    }
    bool LoadPrefs(){
        try{
            var raw=ReadVault("preferences");
            if(String.IsNullOrEmpty(raw))return false;
            var prefs=(Map)json.DeserializeObject(raw);
            Choice("Provider").SelectedIndex=Convert.ToInt32(prefs["provider"]);
            Box("Model").Text=Str(prefs,"model");Choice("Target").Text=Str(prefs,"target");
            Check("ReadAloud").IsChecked=Convert.ToBoolean(prefs["read"]);Check("ShowMarks").IsChecked=Convert.ToBoolean(prefs["marks"]);
            Check("SaveHistory").IsChecked=Convert.ToBoolean(prefs["history"]);
            Get<Slider>("Speed").Value=Num(prefs,"speed",1);
            PickMode(Math.Max(0,Math.Min(2,Convert.ToInt32(prefs["mode"]))));
            return Convert.ToBoolean(prefs["onboarded"]);
        }catch(Exception){return false;}
    }
    void OpenSystem(string url){
        try{Process.Start(new ProcessStartInfo(url){UseShellExecute=true});}
        catch(Exception e){MessageBox.Show(View,e.Message,"打开失败");}
    }
    void SettingsEvents(){
        Get<Image>("SetupLogo").Source=View.Icon;
        for(int i=0;i<4;i++){
            int k=i;
            Button("Nav"+k).Click+=delegate{Page(k);};
            Button("Mode"+k).Click+=delegate{PickMode(k);};
        }
        Button("Tab0").Click+=delegate{Page(section);};
        Button("Tab1").Click+=delegate{Page(section,true);};
        Button("Link0").Click+=delegate{Page(1);};
        Button("Link1").Click+=delegate{Page(2);};
        Button("Link2").Click+=delegate{Page(2);};
        Button("Link3").Click+=delegate{Page(0,true);};
        Button("Next").Click+=delegate{UpdateInfo();if(!Button("Next").IsEnabled)return;if(setupStep==0){setupStep=1;Page(2);}else FinishSetup(true);};
        Button("Skip").Click+=delegate{FinishSetup(false);};
        Button("Back").Click+=delegate{setupStep=0;Page(1);};
        Button("Rerun").Click+=delegate{if(!busy){StopVoice();island.Hide();BeginSetup();}};
        Button("Permission").Click+=delegate{OpenSystem("ms-settings:privacy-microphone");};
        Button("MicPermission").Click+=delegate{OpenSystem("ms-settings:privacy-microphone");};
        Button("Folder").Click+=delegate{OpenSystem(Root);};
        Button("Quit").Click+=delegate{ExitApp();};
        Button("KeyLink").Click+=delegate{OpenSystem("https://ark.volcengine.com/region:cn-beijing/apiKey");};
        Button("Refresh").Click+=delegate{RefreshTargets();Choice("Target").IsDropDownOpen=true;};
        Button("PrivateMode").Click+=delegate{if(Choice("Target").Text==All)Choice("Target").Text="";UpdateInfo();RefreshTargets();};
        Button("ScreenMode").Click+=delegate{Choice("Target").Text=All;if(modeIndex>=2)PickMode(0);UpdateInfo();};
        Get<Border>("ArkChoice").Cursor=Cursors.Hand;
        Get<Border>("ArkChoice").MouseLeftButtonUp+=delegate{Choice("Provider").SelectedIndex=0;};
        Choice("Target").AddHandler(TextBox.TextChangedEvent,new TextChangedEventHandler(delegate{View.Dispatcher.BeginInvoke(new Action(UpdateInfo));}));
        Box("Model").TextChanged+=delegate{UpdateInfo();};
        Get<PasswordBox>("Key").PasswordChanged+=delegate{UpdateInfo();};
        Button("KeepKey").Click+=delegate{
            string key=Get<PasswordBox>("Key").Password.Trim();
            if(key==""){Label("KeyNote").Text="请先输入密钥。";return;}
            try{WriteVault("provider"+Choice("Provider").SelectedIndex,key);Label("KeyNote").Text="已为当前 Windows 用户加密保存，尚未联网验证。";}
            catch(Exception){Label("KeyNote").Text="保存失败，密钥仅在本次打开期间有效。";}
        };
        Button("ForgetKey").Click+=delegate{
            if(MessageBox.Show(View,"清除当前服务商在助手中保存的密钥？系统环境变量不会更改。","清除密钥",MessageBoxButton.YesNo,MessageBoxImage.Question,MessageBoxResult.No)!=MessageBoxResult.Yes)return;
            try{WriteVault("provider"+Choice("Provider").SelectedIndex,"");Get<PasswordBox>("Key").Clear();Label("KeyNote").Text="已清除本地密钥。";}
            catch(Exception){Label("KeyNote").Text="未能清除本地密钥。";}
        };
        Check("DriveConsent").Checked+=delegate{PickMode(3);Page(0);};
        Check("DriveConsent").Unchecked+=delegate{if(modeIndex==3)PickMode(0);};
        PickMode(0);
        if(!LoadPrefs())BeginSetup();else {View.Title="StarDive 设置";Page(0);}
    }
    void ExitApp(){quit=true;View.Close();}
}
