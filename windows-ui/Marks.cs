using System;
using System.Collections.Generic;
using System.Linq;
using System.Runtime.InteropServices;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Interop;
using System.Windows.Media;
using System.Windows.Shapes;
using Map=System.Collections.Generic.Dictionary<string,object>;

public sealed partial class Desktop {
    [DllImport("user32.dll")] static extern int GetWindowLong(IntPtr h,int n);
    [DllImport("user32.dll")] static extern int SetWindowLong(IntPtr h,int n,int style);
    [DllImport("user32.dll")] static extern bool SetWindowPos(IntPtr h,IntPtr after,int x,int y,int w,int height,uint flags);
    Window overlay;
    Canvas layer;
    readonly List<int[]> pins=new List<int[]>();
    readonly Dictionary<int,object[]> masks=new Dictionary<int,object[]>();
    int boundPid;
    class Mark {public string Key;public DateTime Until;public Canvas Surface;public Rect Bounds;}
    readonly List<Mark> marks=new List<Mark>();
    void ReceiveMasks(Map m){
        int seq=Convert.ToInt32(m["seq"]); boundPid=Convert.ToInt32(m["pid"]);
        masks[seq]=(object[])m["masks"];
        foreach(int k in masks.Keys.Where(k=>k<seq-30).ToArray())masks.Remove(k);
        if(((object[])m["masks"]).Length!=0&&marks.Count>0)ClearLayer();
    }
    void CanvasReady(){
        if(overlay!=null)return;
        layer=new Canvas{Background=Brushes.Transparent,IsHitTestVisible=false};
        overlay=new Window{WindowStyle=WindowStyle.None,ResizeMode=ResizeMode.NoResize,AllowsTransparency=true,
            Background=Brushes.Transparent,Topmost=true,ShowActivated=false,ShowInTaskbar=false,Focusable=false,
            IsHitTestVisible=false,Content=layer,Width=1,Height=1,Left=0,Top=0};
        overlay.SourceInitialized+=delegate{
            var h=new WindowInteropHelper(overlay).Handle;
            SetWindowLong(h,-20,GetWindowLong(h,-20)|0x20|0x80|0x8000000);
            SetWindowDisplayAffinity(h,17);
        };
        overlay.Show();
        var b=System.Windows.Forms.SystemInformation.VirtualScreen;
        SetWindowPos(new WindowInteropHelper(overlay).Handle,new IntPtr(-1),b.Left,b.Top,b.Width,b.Height,0x10);
        overlay.UpdateLayout();
    }
    void ClearLayer(){
        marks.Clear();
        if(overlay!=null){overlay.Close();overlay=null;layer=null;}
    }
    void ExpireMarks(DateTime now){
        foreach(var m in marks.Where(x=>x.Until<=now).ToArray()){layer.Children.Remove(m.Surface);marks.Remove(m);}
        if(overlay!=null && marks.Count==0)ClearLayer();
    }
    void ClearMarks(bool notify){
        ClearLayer();pins.Clear();Visible(IslandButton("Clear"),false);
        if(notify&&busy)Reply(new{action="clear"});
    }
    void Pin(){
        if(Check("ShowMarks").IsChecked!=true||busy)return;
        PickMode(1);
        CursorPoint p;
        if(!GetCursorPos(out p))return;
        AddPin(p);Edit();
    }
    void RemovePin(){
        if(pins.Count==0)return;
        foreach(var item in marks.Where(m=>m.Key=="pin"+pins.Count).ToArray()){
            marks.Remove(item);layer.Children.Remove(item.Surface);
        }
        pins.RemoveAt(pins.Count-1);SetPhase("typing");Box("Prompt").Focus();
    }
    bool voiceAnchor;
    void VoicePin(bool ending){
        if(!ending)voiceAnchor=false;
        if(!listening||continuous||modeIndex!=1||busy||Check("ShowMarks").IsChecked!=true)return;
        CursorPoint p;
        if(!GetCursorPos(out p))return;
        var q=island.PointFromScreen(new Point(p.X,p.Y));
        if(new Rect(0,0,island.Width,island.Height).Contains(q))return;
        if(!ending&&pins.Count==0){AddPin(p);voiceAnchor=true;}
        else if(ending&&voiceAnchor&&pins.Count==1&&(Math.Abs(p.X-pins[0][0])>30||Math.Abs(p.Y-pins[0][1])>30))AddPin(p);
        if(pins.Count!=0)Text("Scope").Text=pins.Count==1?"松开提问，或移向第二处":"已指两处，松开提问";
    }
    void AddPin(CursorPoint p){
        if(pins.Count==2)ClearMarks(false);
        pins.Add(new[]{p.X,p.Y});
        CanvasReady();
        var q=layer.PointFromScreen(new Point(p.X,p.Y));
        var m=new Canvas();
        Badge(m,q.X+8,q.Y+8,pins.Count==1?"A":"B",Brushes.RoyalBlue);
        Ring(m,q.X,q.Y,7,7,Brushes.RoyalBlue);
        AddMark("pin"+pins.Count,m,true);
        marks[marks.Count-1].Until=DateTime.MaxValue;
    }
    static void Place(Canvas c,UIElement element,double x,double y){
        Canvas.SetLeft(element,x);Canvas.SetTop(element,y);c.Children.Add(element);
    }
    static void Ring(Canvas c,double x,double y,double rx,double ry,Brush ink){
        Place(c,new Ellipse{Width=2*rx,Height=2*ry,Stroke=ink,StrokeThickness=3,Fill=new SolidColorBrush(Color.FromArgb(35,47,109,255))},x-rx,y-ry);
    }
    void Badge(Canvas c,double x,double y,string s,Brush ink){
        var tag=new Border{Background=ink,Padding=new Thickness(9,5,9,5),CornerRadius=new CornerRadius(7),
            Child=new TextBlock{Text=s,TextWrapping=TextWrapping.Wrap,Foreground=Brushes.White,FontFamily=new FontFamily("Microsoft YaHei UI"),FontSize=15,MaxWidth=360,MaxHeight=195}};
        tag.Measure(new Size(380,220));
        Place(c,tag,Math.Max(0,Math.Min(x,layer.ActualWidth-tag.DesiredSize.Width)),Math.Max(0,Math.Min(y,layer.ActualHeight-tag.DesiredSize.Height)));
    }
    void AddMark(string name,Canvas c,bool keep){
        if(name!="")foreach(var item in marks.Where(m=>m.Key==name).ToArray()){marks.Remove(item);layer.Children.Remove(item.Surface);}
        if(marks.Count>=32){layer.Children.Remove(marks[0].Surface);marks.RemoveAt(0);}
        c.Width=layer.ActualWidth;c.Height=layer.ActualHeight;
        layer.Children.Add(c);layer.UpdateLayout();
        marks.Add(new Mark{Key=name,Surface=c,Until=DateTime.UtcNow.AddSeconds(keep?120:6),Bounds=VisualTreeHelper.GetDescendantBounds(c)});
    }
    static double Num(Map a,string key,double fallback=0){return a.ContainsKey(key)?Convert.ToDouble(a[key]):fallback;}
    bool Draw(Map msg){
        if(!Check("ShowMarks").IsChecked.GetValueOrDefault())return false;
        string shape=Str(msg,"shape");var a=(Map)msg["args"];string name=Str(a,"id");
        if(shape=="clear"){ClearLayer();return true;}
        int seq=Convert.ToInt32(msg["seq"]);
        object[] blocked=null;
        if(Choice("Target").Text!=All && !masks.TryGetValue(seq,out blocked))return false;
        var r=((object[])msg["region"]).Select(v=>Convert.ToDouble(v)).ToArray();
        if(r.Length!=4||r[2]<=0||r[3]<=0)return false;
        CanvasReady();
        double fw=Num(msg,"width"),fh=Num(msg,"height");
        Func<double,double,Point> map=(xx,yy)=>{
            Point p=new Point(r[0]+xx*r[2]/fw,r[1]+yy*r[3]/fh);
            return layer.PointFromScreen(p);
        };
        Point first=map(0,0),last=map(fw,fh);
        double sx=(last.X-first.X)/fw,sy=(last.Y-first.Y)/fh;
        var p1=map(Num(a,"x",Num(a,"x1",fw*.5)),Num(a,"y",Num(a,"y1",fh*.5)));
        var p2=map(Num(a,"x2"),Num(a,"y2"));
        double w=Math.Max(2,Num(a,"w")*sx),h=Math.Max(2,Num(a,"h")*sy);
        var area=new Rect(p1,new Size(w,h));
        if(shape=="erase"){
            foreach(var old in marks.Where(m=>name!=""?m.Key==name:m.Bounds.IntersectsWith(area)).ToArray()){
                marks.Remove(old);layer.Children.Remove(old.Surface);
            }
            return true;
        }
        var surface=new Canvas();
        var clip=(Geometry)new RectangleGeometry(new Rect(first,last));
        if(blocked!=null)foreach(object[] box in blocked){
            var f=box.Select(v=>Convert.ToDouble(v)).ToArray();
            var mask=new Rect(map(f[0],f[1]),map(f[0]+f[2],f[1]+f[3]));mask.Inflate(5,5);
            if(mask.Contains(p1))return false;
            clip=new CombinedGeometry(GeometryCombineMode.Exclude,clip,new RectangleGeometry(mask));
        }
        surface.Clip=clip;
        Brush ink=new SolidColorBrush(Color.FromRgb(40,103,255));
        try{if(Str(a,"color")!="")ink=new SolidColorBrush((Color)ColorConverter.ConvertFromString(Str(a,"color")));}catch(FormatException){}
        string text=Str(a,"label");if(text=="")text=Str(a,"text");
        double thickness=Math.Min(24,Math.Max(1,Num(a,"width",shape=="marker"?14:3)));
        if(shape=="box"||shape=="highlight"||shape=="inspect"){
            Place(surface,new Rectangle{Width=w,Height=h,Stroke=ink,StrokeThickness=thickness,RadiusX=6,RadiusY=6,Fill=new SolidColorBrush(Color.FromArgb(25,59,130,255))},p1.X,p1.Y);
        }else if(shape=="ellipse")Ring(surface,p1.X+w/2,p1.Y+h/2,w/2,h/2,ink);
        else if(shape=="circle")Ring(surface,p1.X,p1.Y,Num(a,"r")*sx,Num(a,"r")*sy,ink);
        else if(shape=="arrow"||shape=="line"){
            surface.Children.Add(new Line{X1=p1.X,Y1=p1.Y,X2=p2.X,Y2=p2.Y,Stroke=ink,StrokeThickness=thickness});
            var d=p2-p1;
            if(shape=="arrow"&&d.Length>0){
                d.Normalize();Vector side=new Vector(-d.Y,d.X);
                surface.Children.Add(new Polygon{Fill=ink,Points=new PointCollection{p2,p2-d*16+side*7,p2-d*16-side*7}});
            }
        }else if(shape=="marker"||shape=="pen"||shape=="stroke"){
            var path=new Polyline{Stroke=ink,StrokeThickness=thickness,StrokeLineJoin=PenLineJoin.Round,Opacity=shape=="marker"?.45:1};
            double x=Num(a,"x"),y=Num(a,"y");bool relative=a.ContainsKey("moves");
            if(relative)path.Points.Add(map(x,y));
            foreach(object[] xy in (object[])a[relative?"moves":"pts"]){
                x=(relative?x:0)+Convert.ToDouble(xy[0]);y=(relative?y:0)+Convert.ToDouble(xy[1]);path.Points.Add(map(x,y));
            }
            surface.Children.Add(path);
        }else if(shape=="step")text=Str(a,"n")+"  "+text;
        else if(shape=="point"||shape=="point_at"){
            Ring(surface,p1.X,p1.Y,14,14,ink);Ring(surface,p1.X,p1.Y,3,3,ink);
        }
        if(text!=""){
            if(shape=="answer"){answer=text;Box("Result").Text=text;Caption(text);}
            Badge(surface,p1.X+10,p1.Y+12,text,new SolidColorBrush(Color.FromRgb(24,44,96)));
        }
        if(surface.Children.Count==0)return false;
        AddMark(name,surface,Str(a,"keep")=="True");
        return true;
    }
}
