using System;
using System.IO;
using System.Linq;
using System.Speech.Recognition;
using System.Speech.Synthesis;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media;

public sealed partial class Desktop {
    SpeechRecognitionEngine mic;
    SpeechSynthesizer speaker;
    bool listening,continuous,finishing;
    string sentence="";
    bool uncertain;
    DateTime spokenUntil=DateTime.MinValue;
    void SetupVoice(){
        ConfigureCloud();
        IslandButton("Hold").PreviewMouseLeftButtonDown+=delegate(object sender,MouseButtonEventArgs e){
            e.Handled=true;heldMouse=StartVoice(false);
        };
        foreach(var b in new[]{Button("SpeakOnce")}){
            b.PreviewMouseLeftButtonDown+=delegate(object sender,MouseButtonEventArgs e){
                e.Handled=true;
                if(StartVoice(false))((Button)sender).CaptureMouse();
            };
            b.PreviewMouseLeftButtonUp+=delegate(object sender,MouseButtonEventArgs e){
                e.Handled=true;ReleaseVoice();((Button)sender).ReleaseMouseCapture();
            };
            b.LostMouseCapture+=delegate{if(!continuous&&!finishing)ReleaseVoice();};
        }
        foreach(var b in new[]{IslandButton("Live"),Button("ToggleVoice")})
            b.Click+=delegate{if(listening)StopVoice();else StartVoice(true);};
        Check("ReadAloud").Unchecked+=delegate{StopSpeech();};
    }
    void VoiceState(bool on,string text){
        listening=on;
        Label("VoiceNote").Text=text;
        Button("ToggleVoice").Content=on?"关闭麦克风":"开启连续语音";
        Button("SpeakOnce").Content=on&&!continuous?"松开提交":"按住说话";
        if(!busy)SetPhase(on?"listening":finishing?"working":"ready");
        if(finishing&&!on)Text("State").Text="正在转写";
    }
    public static SpeechRecognitionEngine Recognizer(){
        var installed=SpeechRecognitionEngine.InstalledRecognizers();
        var zh=installed.FirstOrDefault(x=>x.Culture.Name=="zh-CN")??installed.FirstOrDefault(x=>x.Culture.TwoLetterISOLanguageName=="zh");
        if(zh==null)throw new Exception("请在 Windows 语言设置里安装中文语音识别组件。");
        var engine=new SpeechRecognitionEngine(zh);
        engine.LoadGrammar(new DictationGrammar());
        engine.EndSilenceTimeout=TimeSpan.FromMilliseconds(700);
        engine.EndSilenceTimeoutAmbiguous=TimeSpan.FromMilliseconds(1000);
        return engine;
    }
    bool StartVoice(bool live){
        if(shutting || busy || onboarding || finishing || pending!=null)return false;
        if(listening||transcription!=null)StopVoice();
        StopSpeech();ShowIsland();
        continuous=live; sentence="";uncertain=false;
        if(Check("CloudVoice").IsChecked==true)return StartCloud(live);
        if(HasBundledSenseVoice())return StartLocalSpeech(live);
        try{
            mic=Recognizer();var source=mic;
            mic.SpeechRecognized+=delegate(object sender,SpeechRecognizedEventArgs e){
                string phrase=e.Result.Text.Trim();float score=e.Result.Confidence;
                View.Dispatcher.BeginInvoke(new Action(delegate{
                    if(mic!=source||phrase.Length==0)return;
                    if(score<.40f){
                        if(live)ReviewSpeech(phrase);else{sentence+=phrase;uncertain=true;}
                        return;
                    }
                    if(live)Heard(phrase);else{sentence+=phrase;Text("Scope").Text=sentence;}
                }));
            };
            mic.RecognizeCompleted+=delegate(object sender,RecognizeCompletedEventArgs e){
                View.Dispatcher.BeginInvoke(new Action(delegate{
                    if(mic!=source)return;
                    string done=sentence;StopVoice();
                    if(e.Error!=null){VoiceError("语音识别失败。"+e.Error.Message);return;}
                    if(!live&&done.Length!=0){if(uncertain)ReviewSpeech(done);else Heard(done);}
                    else VoiceError("没有听清，请检查麦克风后重试。");
                }));
            };
            mic.SetInputToDefaultAudioDevice();
            mic.RecognizeAsync(RecognizeMode.Multiple);
            VoiceState(true,live?"正在连续聆听 · 本机中文识别，说“停止”可关麦。":"正在听 · 松开后提交，录音留在本机。");
            return true;
        }catch(Exception e){
            VoiceError("无法开启语音。请检查麦克风权限和中文语音包。"+e.Message);
            return false;
        }
    }
    void ReleaseVoice(){
        if(recording!=null){if(!continuous)FinishCloud();return;}
        if(continuous || mic==null || finishing)return;
        finishing=true;
        try{mic.RecognizeAsyncStop();}catch(InvalidOperationException){StopVoice();}
    }
    void StopVoice(){
        CloseCloud();
        var old=mic;mic=null;sentence="";continuous=finishing=false;
        if(old!=null){
            try{old.RecognizeAsyncCancel();old.Dispose();}catch(InvalidOperationException){}
        }
        if(listening)VoiceState(false,"麦克风已关闭 · 按住 "+voiceShortcut+" 说话，松开提交。");
    }
    void ReviewSpeech(string text){
        if(busy||pending!=null||DateTime.UtcNow<spokenUntil)return;
        Box("Prompt").Text=text;Edit();Label("VoiceNote").Text="识别结果不确定，请核对文字后手动提交。";
    }
    async void Heard(string phrase){
        var word=phrase.Replace(" ","").Trim('。','，','！','？','.','!');
        if(word=="停止"||word=="停一下"||word=="取消任务"||word=="关闭麦克风"){Cancel();return;}
        if(pending!=null){
            if(word=="拒绝")Decide(false);
            return;
        }
        if(shutting||DateTime.UtcNow<spokenUntil||word.Length==0)return;
        if(busy){
            if(!continuous||Label("State").Text!="运行中")return;
            StopSpeech();CancelRun();
            for(int n=0;busy&&n<50;n++)await Task.Delay(100);
            if(busy||!listening)return;
        }
        Box("Prompt").Text=phrase;Caption(phrase);
        await Execute();
    }
    void StopSpeech(){
        if(speaker!=null)speaker.SpeakAsyncCancelAll();
        spokenUntil=DateTime.MinValue;
    }
    void Speak(string s){
        if(s.Length==0 || shutting)return;
        try{
            if(speaker==null){
                speaker=new SpeechSynthesizer();
                var voice=speaker.GetInstalledVoices().FirstOrDefault(v=>v.Enabled&&v.VoiceInfo.Culture.TwoLetterISOLanguageName=="zh");
                if(voice!=null)speaker.SelectVoice(voice.VoiceInfo.Name);
                speaker.SpeakCompleted+=delegate{spokenUntil=DateTime.UtcNow.AddMilliseconds(450);};
            }
            spokenUntil=DateTime.UtcNow.AddMinutes(3);
            speaker.SpeakAsync(s.Substring(0,Math.Min(1500,s.Length)));
        }catch(Exception e){spokenUntil=DateTime.MinValue;Label("VoiceNote").Text="系统朗读不可用。"+e.Message;}
    }
}
