using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Threading;

// 100 ms PCM buffers. No audio file, network client or model key in the command line.
internal sealed class Microphone : IDisposable {
    [StructLayout(LayoutKind.Sequential,Pack=2)]
    struct Format {public ushort type,channels; public uint rate,bytes;public ushort block,bits,extra;}
    [StructLayout(LayoutKind.Sequential)]
    struct Header {public IntPtr buffer;public uint size,used;public IntPtr user;public uint flags,loops;public IntPtr next,reserved;}
    [DllImport("winmm.dll")] static extern int waveInOpen(out IntPtr handle,uint id,ref Format fmt,IntPtr cb,IntPtr arg,uint mode);
    [DllImport("winmm.dll")] static extern int waveInPrepareHeader(IntPtr h,IntPtr header,int size);
    [DllImport("winmm.dll")] static extern int waveInAddBuffer(IntPtr h,IntPtr header,int size);
    [DllImport("winmm.dll")] static extern int waveInStart(IntPtr h);
    [DllImport("winmm.dll")] static extern int waveInReset(IntPtr h);
    [DllImport("winmm.dll")] static extern int waveInUnprepareHeader(IntPtr h,IntPtr header,int size);
    [DllImport("winmm.dll")] static extern int waveInClose(IntPtr h);
    IntPtr handle;
    readonly int size=Marshal.SizeOf(typeof(Header));
    readonly List<IntPtr> slots=new List<IntPtr>();
    int cursor;
    static void Check(int result){if(result!=0)throw new IOException("麦克风不可用，请检查录音设备和权限（"+result+"）。");}
    Header Get(IntPtr ptr){return (Header)Marshal.PtrToStructure(ptr,typeof(Header));}
    public Microphone(){
        var fmt=new Format{type=1,channels=1,rate=24000,bytes=48000,block=2,bits=16};
        Check(waveInOpen(out handle,UInt32.MaxValue,ref fmt,IntPtr.Zero,IntPtr.Zero,0));
        try{
            for(int i=0;i<12;i++){
                var ptr=Marshal.AllocHGlobal(size);
                Marshal.StructureToPtr(new Header{buffer=Marshal.AllocHGlobal(4800),size=4800},ptr,false);
                slots.Add(ptr);
                Check(waveInPrepareHeader(handle,ptr,size));Check(waveInAddBuffer(handle,ptr,size));
            }
            Check(waveInStart(handle));
        }catch{Dispose();throw;}
    }
    public byte[] Read(){
        var ptr=slots[cursor];var head=Get(ptr);
        if((head.flags&1)==0)return null;
        byte[] pcm=new byte[Math.Min(head.used,4800u)];Marshal.Copy(head.buffer,pcm,0,pcm.Length);
        Check(waveInAddBuffer(handle,ptr,size));
        cursor=(cursor+1)%slots.Count;return pcm;
    }
    public void Dispose(){
        if(handle==IntPtr.Zero)return;
        waveInReset(handle);
        foreach(var slot in slots){
            if(waveInUnprepareHeader(handle,slot,size)!=0)continue;
            Marshal.FreeHGlobal(Get(slot).buffer);Marshal.FreeHGlobal(slot);
        }
        waveInClose(handle);handle=IntPtr.Zero;
    }
}

public sealed partial class Desktop {
    Microphone recording;
    Process transcription;
    readonly DispatcherTimer sampleTimer=new DispatcherTimer{Interval=TimeSpan.FromMilliseconds(54)};
    readonly MemoryStream phrase=new MemoryStream();
    string arkSecret,arkModel;
    bool localSpeech;
    int speakingFrames,silentFrames,voiceSession;
    bool HasBundledSenseVoice(){
        string bundledDir=Path.Combine(Root,@"brain\models\sensevoice-small");
        string userDir=Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile),@".stardive\models\sensevoice-small");
        return (File.Exists(Path.Combine(bundledDir,"model.int8.onnx"))&&File.Exists(Path.Combine(bundledDir,"tokens.txt")))
            ||(File.Exists(Path.Combine(userDir,"model.int8.onnx"))&&File.Exists(Path.Combine(userDir,"tokens.txt")));
    }
    bool StartLocalSpeech(bool live){
        localSpeech=true;arkSecret=null;arkModel="sensevoice:small";
        try{
            recording=new Microphone();sampleTimer.Start();
            VoiceState(true,live?"正在连续聆听 · 本机 SenseVoice 识别，说“停止”可关麦。":"正在听 · 松开后本机转写，录音留在本机。");
            return true;
        }catch(Exception e){VoiceError(e.Message);return false;}
    }
    void ConfigureCloud(){
        sampleTimer.Tick+=ReadCloud;
        Check("CloudVoice").Checked+=delegate{
            StopVoice();
            if(MessageBox.Show(View,"开启后，按住说话时的录音或连续语音中的每句录音会发送给火山方舟（北京）转写，可能产生费用。仅在主动开麦期间录音。是否启用？","豆包语音",MessageBoxButton.YesNo,MessageBoxImage.Question,MessageBoxResult.No)!=MessageBoxResult.Yes)
                Check("CloudVoice").IsChecked=false;
        };
        Check("CloudVoice").Unchecked+=delegate{StopVoice();};
    }
    bool StartCloud(bool live){
        localSpeech=false;
        if(Choice("Provider").SelectedIndex!=0){VoiceError("豆包转写需要先选择火山方舟。");return false;}
        arkSecret=Get<PasswordBox>("Key").Password.Trim();
        if(arkSecret.Length==0)arkSecret=Environment.GetEnvironmentVariable("ARK_API_KEY");
        arkModel=Box("Model").Text.Trim();
        if(String.IsNullOrWhiteSpace(arkSecret)||!Regex.IsMatch(arkModel,@"^(coze-|doubao-seed-|ep-)[a-zA-Z0-9._-]{1,150}$")){
            VoiceError("请先配置支持语音的豆包模型和方舟密钥。");return false;
        }
        try{
            recording=new Microphone();sampleTimer.Start();
            VoiceState(true,live?"正在听 · 停顿后发送本句录音给火山方舟。":"正在听 · 松开后发送录音给火山方舟。");
            return true;
        }catch(Exception e){VoiceError(e.Message);return false;}
    }
    void CloseCloud(){
        voiceSession++;sampleTimer.Stop();
        if(recording!=null)recording.Dispose();
        recording=null;phrase.SetLength(0);silentFrames=speakingFrames=0;
        if(transcription!=null)End(transcription);
        transcription=null;arkSecret=null;localSpeech=false;
    }
    void ReadCloud(object sender,EventArgs args){
        try{
            for(int j=0;recording!=null && j<12;j++){
                byte[] b=recording.Read();if(b==null)break;
                if(transcription!=null||DateTime.UtcNow<spokenUntil||pending!=null)continue;
                long energy=0;
                for(int k=0;k+1<b.Length;k+=2){long sample=BitConverter.ToInt16(b,k);energy+=sample*sample;}
                if(energy>420L*420*(b.Length/2)){speakingFrames++;silentFrames=0;}else silentFrames++;
                if(continuous&&speakingFrames==0&&phrase.Length>=14400)phrase.SetLength(0);
                phrase.Write(b,0,b.Length);
                if((continuous&&silentFrames>=7&&speakingFrames>0)||phrase.Length>=48000*25){FinishCloud();break;}
            }
        }catch(Exception e){StopVoice();VoiceError(e.Message);}
    }
    async void FinishCloud(){
        if(recording==null||transcription!=null)return;
        bool live=continuous;int version=voiceSession;
        if(!live){sampleTimer.Stop();recording.Dispose();recording=null;finishing=true;VoiceState(false,"正在转写，麦克风已关闭。");}
        byte[] clip=phrase.ToArray();phrase.SetLength(0);int voiced=speakingFrames;speakingFrames=silentFrames=0;
        if(voiced<2||clip.Length<9600){if(!live)VoiceError("录音太短或声音太轻，请重试。");return;}
        Process p=null;string heard="";
        try{
            var ps=new ProcessStartInfo(Path.Combine(Root,@"brain\python\python.exe"),"-I -B -X utf8 -m freefall.server.windows_ui --transcribe "+arkModel){
                WorkingDirectory=Root,UseShellExecute=false,CreateNoWindow=true,RedirectStandardInput=true,RedirectStandardOutput=true,RedirectStandardError=true,StandardOutputEncoding=Encoding.UTF8};
            foreach(string k in ps.EnvironmentVariables.Keys.Cast<string>().ToArray())
                if(k.StartsWith("FREEFALL_")||k.EndsWith("_API_KEY"))ps.EnvironmentVariables.Remove(k);
            if(!localSpeech&&!String.IsNullOrEmpty(arkSecret))ps.EnvironmentVariables["ARK_API_KEY"]=arkSecret;
            ps.EnvironmentVariables["FREEFALL_EXIT_WITH_APP"]="1";
            if(!live)Text("State").Text=localSpeech?"本机正在转写…":"火山方舟正在转写…";
            transcription=p=Process.Start(ps);
            var output=p.StandardOutput.ReadToEndAsync();var errors=p.StandardError.ReadToEndAsync();
            await p.StandardInput.BaseStream.WriteAsync(clip,0,clip.Length);p.StandardInput.Close();
            if(!await Task.Run(()=>p.WaitForExit(42000)))End(p);
            heard=(await output).Trim();await errors;
            if(p.ExitCode!=0||heard.Length==0)throw new IOException();
        }catch(Exception){
            if(version==voiceSession){
                bool wasLocal=localSpeech;
                StopVoice();
                VoiceError(wasLocal?"本机转写未完成，请检查麦克风后重试。":"转写未完成。请检查声音、模型权限和网络连接。");
            }
            return;
        }finally{
            Array.Clear(clip,0,clip.Length);
            if(transcription==p)transcription=null;
            if(p!=null){End(p);p.Dispose();}
        }
        if(version!=voiceSession)return;
        if(!live)StopVoice();
        Heard(heard);
    }
}
