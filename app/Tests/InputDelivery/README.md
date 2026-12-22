# macOS 事件接收检查

这个检查只向自己创建的子进程测试窗口投递事件。发送端与接收端分离，避免 AppKit 按本进程窗口换算坐标。它不操作访达、不接收外部目标参数，也不使用系统级鼠标通道。运行时请保持测试窗口可见。每类尝试 100 次，首次不匹配时停止该类并显示现场数据。缺少投递权限时退出码为 2，不能将它计入点击成功率。

在 app 目录下使用启用测试访问的本地调试构建。示例使用 SwiftPM 编译好的对象文件，命令行工具链没有 SwiftPM 时也可链接相同源码构建的 FreefallClient 和 FreefallCore 静态库。

```sh
swift build -c debug --target FreefallClient
bin=$(swift build -c debug --show-bin-path)
swiftc -swift-version 5 -I "$bin/Modules" -I "$bin/FreefallObjCBridge.build" \
  Tests/InputDelivery/main.swift "$bin"/FreefallCore.build/*.o \
  "$bin"/FreefallClient.build/*.o "$bin"/FreefallObjCBridge.build/*.o \
  -framework AppKit -framework ApplicationServices -framework Carbon \
  -framework Security -framework ScreenCaptureKit -framework Speech \
  -framework AVFoundation -framework CoreAudio -framework AudioToolbox \
  -framework ServiceManagement -o "$bin/StarDiveInputCheck"
"$bin/StarDiveInputCheck"
```

macOS 可能需要单独授予测试程序辅助功能权限。仅在本机测试时使用，结束后可撤销。可以将该二进制作为单独的测试应用启动，便于与正式客户端区分授权。

本检查直接验证 AppKit 队列里的测试事件标记、单击与双击按下和抬起的顺序、点击计数、窗口编号、落点以及组合键。它不验证其他应用的响应、菜单处理、跨屏路由或模型决策。需另用实际应用核对最终状态。
