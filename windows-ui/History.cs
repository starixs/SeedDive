using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Security.Cryptography;
using System.Text;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;

public sealed partial class Desktop {
    public sealed class Entry{
        public string When{get;set;}
        public string Title{get;set;}
        public string Scope{get;set;}
        public string Actions{get;set;}
        public string Result{get;set;}
        public override string ToString(){return When+"   "+Scope+"   "+Title.Replace("\n"," ");}
    }
    List<Entry> records=new List<Entry>();
    readonly List<Entry> saved=new List<Entry>();
    static readonly string Home=typeof(Desktop).Assembly!=System.Reflection.Assembly.GetEntryAssembly()?Path.Combine(Path.GetTempPath(),"ui-check"):Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),"SeedDiveIsland");
    static string Vault(string name){return Path.Combine(Home,name+".bin");}
    static string ReadVault(string name){
        if(!File.Exists(Vault(name)))return "";
        return Encoding.UTF8.GetString(ProtectedData.Unprotect(File.ReadAllBytes(Vault(name)),null,DataProtectionScope.CurrentUser));
    }
    static void WriteVault(string name,string raw){
        Directory.CreateDirectory(Home);
        byte[] encrypted=ProtectedData.Protect(Encoding.UTF8.GetBytes(raw),null,DataProtectionScope.CurrentUser);
        string path=Vault(name),file=path+"."+Guid.NewGuid().ToString("N")+".tmp";
        File.WriteAllBytes(file,encrypted);
        if(File.Exists(path))File.Replace(file,path,null);else File.Move(file,path);
    }
    void LoadHistory(){
        try{
            string raw=ReadVault("history");
            if(raw!=""){records=json.Deserialize<List<Entry>>(raw);saved.AddRange(records);}
        }catch(Exception){Label("VoiceNote").Text="读取历史失败，原记录将保留。";records=null;}
    }
    void Remember(string title,string scope){
        if(records==null || title.Length==0)return;
        records.Insert(0,new Entry{When=DateTime.Now.ToString("MM-dd HH:mm"),Title=title,Scope=scope,
            Actions=steps,Result=Box("Result").Text});
        if(Check("SaveHistory").IsChecked==true){
            saved.Insert(0,records[0]);
            try{WriteVault("history",json.Serialize(saved.Take(150).ToList()));}
            catch(Exception){Label("VoiceNote").Text="无法写入加密历史，本次记录仅在窗口内保留。";}
        }
    }
    void ShowHistory(){
        if(records==null){MessageBox.Show("本地历史无法解密。");return;}
        var panel=new DockPanel{Margin=new Thickness(20)};
        var window=new Window{Title="任务记录 · SeedDive",Width=690,Height=540,MinWidth=450,MinHeight=360,Content=panel,
            WindowStartupLocation=WindowStartupLocation.CenterOwner,Owner=View,FontFamily=View.FontFamily,Icon=View.Icon,Background=View.Background,FontSize=14};
        var title=new TextBlock{Text="按任务、应用或结果搜索",Margin=new Thickness(0,0,0,8)};
        var query=new TextBox{Padding=new Thickness(7)};
        var items=new ListBox{Margin=new Thickness(0,10,0,10),Height=148};
        var detail=new TextBox{Padding=new Thickness(10),TextWrapping=TextWrapping.Wrap,IsReadOnly=true,VerticalScrollBarVisibility=ScrollBarVisibility.Auto};
        var buttons=new StackPanel{Orientation=Orientation.Horizontal,Margin=new Thickness(0,12,0,0)};
        var copy=new Button{Content="复制结果",Padding=new Thickness(16,7,16,7)};
        var fill=new Button{Content="填回指令",Padding=copy.Padding,Margin=new Thickness(10,0,0,0)};
        var clear=new Button{Content="清空记录",Padding=copy.Padding,Margin=fill.Margin};
        foreach(var control in new Control[]{copy,fill,clear})buttons.Children.Add(control);
        foreach(var e in new UIElement[]{title,query,items,buttons,detail}){DockPanel.SetDock(e,e==buttons?Dock.Bottom:Dock.Top);panel.Children.Add(e);}
        items.SelectionChanged+=delegate{
            var x=items.SelectedItem as Entry;
            detail.Text=x==null?"没有匹配记录。":x.Title+"\n\n"+x.Scope+"   "+x.When+"\n"+x.Actions+"\n\n"+x.Result;
        };
        Action search=delegate{
            items.ItemsSource=records.Where(x=>(x.Title+x.Scope+x.Result).IndexOf(query.Text,StringComparison.OrdinalIgnoreCase)>=0).ToArray();
            items.SelectedIndex=0;if(items.Items.Count==0)detail.Text="还没有记录。";
        };
        query.TextChanged+=delegate{search();};search();
        copy.Click+=delegate{var x=items.SelectedItem as Entry;if(x!=null)try{Clipboard.SetText(x.Result);}catch(Exception){copy.Content="请重试";}};
        fill.Click+=delegate{var x=items.SelectedItem as Entry;if(x!=null&&!busy){Box("Prompt").Text=x.Title;window.Close();Edit();}};
        clear.Click+=delegate{
            if(MessageBox.Show(window,"要清空本机的全部任务记录吗？此操作无法撤销。","清空记录",MessageBoxButton.YesNo,MessageBoxImage.Warning,MessageBoxResult.No)==MessageBoxResult.Yes){
                try{WriteVault("history","[]");saved.Clear();records.Clear();search();}catch(Exception){MessageBox.Show("无法更新历史文件。");}
            }
        };
        window.ShowDialog();
    }
}
