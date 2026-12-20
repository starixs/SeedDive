using System;
using System.IO;
using System.Speech.Recognition;
using System.Speech.Synthesis;
using System.Reflection;
class VoiceTest {
    [STAThread] static int Main(string[] a){
        Console.OutputEncoding=new System.Text.UTF8Encoding(false);
        var app=Assembly.LoadFrom(a[0]).GetType("Desktop");
        using(var wave=new MemoryStream())
        using(var tts=new SpeechSynthesizer())
        using(var asr=(SpeechRecognitionEngine)app.GetMethod("Recognizer").Invoke(null,null)){
            tts.SelectVoiceByHints(VoiceGender.Female,VoiceAge.Adult,0,new System.Globalization.CultureInfo("zh-CN"));
            tts.SetOutputToWaveStream(wave);
            tts.Speak("请打开搜索框");
            tts.SetOutputToNull();
            Console.WriteLine("Voice="+tts.Voice.Name+"   Recognition="+asr.RecognizerInfo.Culture+"   WAV bytes="+wave.Length);
            wave.Position=0;
            asr.SetInputToWaveStream(wave);
            var recognized=asr.Recognize(TimeSpan.FromSeconds(8));
            if(recognized==null)return 1;
            Console.WriteLine("Transcript="+recognized.Text+" confidence="+recognized.Confidence);
            return recognized.Text.Contains("搜索")?0:2;
        }
    }
}
