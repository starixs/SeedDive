# 基线 UI 元素和样式清单

[完整记录](base-elements.csv)按代码位置列出 5,164 项，涉及 153 个文件。来源为 [base 87be626](https://github.com/starixs/StarDive/tree/87be6269ad294a7c56573858537beeb07c0d9c2d)。

统计单位为源码出现位置。一个组件可在列表中生成多行，条件分支也可能不显示。组件声明、调用、样式、辅助功能和品牌文字分别记录。列号为 UTF-8 字节位置。片段仅供定位，跨行调用请查看源文件。图片与安装文件按文件或展示配置统计。旧实测单列为档案。

Swift 部分通过 SwiftParser 和 SwiftSyntax 读取语法树。安装器、命令行用可见入口和输出语句匹配。动态模型回复、第三方登录页和操作系统自行绘制的权限界面不计入静态控件。后端、测试与协议中的工程标识不等同于可见产品名。重新生成请在有完整 Git 历史的 macOS 检出中运行 `python3 scripts/design/inventory.py`。

## 按区域统计

| 区域 | 文件数 | 记录数 |
|---|---:|---:|
| 设置 | 1 | 502 |
| 菜单栏指令面板 | 1 | 439 |
| 首次设置 | 1 | 431 |
| Python 服务和命令行 | 26 | 369 |
| 账号和模型 | 3 | 304 |
| 标注和答案卡 | 2 | 297 |
| 引导组件 | 1 | 291 |
| 语音设置 | 2 | 261 |
| 引导插图 | 1 | 250 |
| 指针与确认 | 2 | 238 |
| 预览与演示 | 5 | 231 |
| 通用控件 | 1 | 169 |
| 历史与时间线 | 1 | 166 |
| 豆包浮窗 | 1 | 165 |
| 颜色字体与动效 | 1 | 164 |
| 系统回执与诊断 | 32 | 160 |
| 应用窗口与菜单 | 1 | 98 |
| 测试窗口 | 1 | 93 |
| 桌面覆盖层 | 1 | 85 |
| Windows 安装与入口 | 6 | 80 |
| macOS 安装与授权 | 6 | 76 |
| 共享与授权 | 1 | 64 |
| 应用图标 | 1 | 41 |
| Rust 客户端 | 4 | 36 |
| Linux 安装与入口 | 3 | 36 |
| 诊断与更新 | 1 | 19 |
| 图形资产 | 18 | 18 |
| 任务状态和提示 | 1 | 18 |
| Windows 命令行 | 5 | 15 |
| 快捷键录制 | 1 | 13 |
| 辅助命令行 | 5 | 13 |
| 历史实测 | 12 | 12 |
| Linux 命令行 | 5 | 10 |

## 按类型选择实现

| 类别 | 数量 | 候选 | 处理 |
|---|---:|---|---|
| 颜色 | 1067 | Arco Color / NSColor | 统一浅色深色与状态色 |
| 组件 | 616 | SwiftUI 原生组合 | 按页面规范重组 |
| 尺寸 | 418 | Space / Layout | 重新设定内外距、点击区与约束 |
| 布局 | 362 | Grid、Space / SwiftUI Layout | 4 pt 网格，按当前区域重排层级 |
| 字体 | 353 | Typography / SwiftUI Font | 系统中文、Avenir Next 与等宽数据 |
| 品牌 | 322 | Bundle / 本地化资源 | 替换展示名，保留接口与许可 |
| 文本 | 301 | Typography / SwiftUI Text | 分级排版与本地化文案 |
| 终端 | 295 | 原生终端 / stdio | 统一可见品牌和提示，保留协议字段 |
| 层次 | 260 | Card / ShapeStyle | 分组边界、表面、阴影和选中状态 |
| 图形 | 217 | Canvas / Shape | 按双弧几何与语义色重绘 |
| 交互 | 202 | SwiftUI Control / AppKit | 保留原绑定，恢复键盘与焦点反馈 |
| 安装 | 192 | 系统安装器 / 桌面文件 | 独立产品名称、入口、安装与升级标识 |
| 辅助 | 173 | VoiceOver / Accessibility | 可读名称、状态和操作顺序 |
| 操作 | 113 | Button、Menu / ButtonStyle | 主次按钮、文本动作或系统菜单 |
| 绘制 | 68 | Core Graphics / Canvas | 重绘轨迹、标记、图标和笔触 |
| 窗口 | 58 | AppKit / NSPanel | 重排标题和窗口，保留原生交互 |
| 图标 | 48 | SF Symbols / 原生模板图 | 单色线性图标和原创双弧标识 |
| 选择 | 34 | Radio、Select、Switch | 模式条、下拉选择或自绘开关 |
| 资产 | 18 | 自绘标志 / 原生界面渲染 | 生成新图标或使用应用实拍 |
| 动效 | 17 | SwiftUI Animation | 短过渡与减少动态效果 |
| 历史 | 12 | 历史实测档案 | 保留既有证据，标明原始版本 |
| 输入 | 10 | Input / TextField | 有焦点轮廓的输入区和安全字段 |
| 状态 | 8 | Progress / ProgressView | 进度、状态文字和真实音量 |

## 组件资料

同类位置共用一次资料比对。Arco 用于信息层级和控件行为参考，系统控件保留语义。品牌、浮窗、指针、确认面板、标注和时间线单独绘制。

| 参考项 | 位置数 | 核对入口 |
|---|---:|---|
| palette | 1067 | [palette](https://arco.design/docs/spec/palette) |
| typography | 654 | [typography](https://arco.design/react/components/typography) |
| swiftui | 616 | [swiftui](https://developer.apple.com/documentation/swiftui/) |
| space | 418 | [space](https://arco.design/react/components/space) |
| bundle | 398 | [bundle](https://developer.apple.com/documentation/bundleresources/information-property-list) |
| grid | 362 | [grid](https://arco.design/react/components/grid) |
| terminal | 295 | [terminal](https://docs.python.org/3/library/argparse.html) |
| canvas | 285 | [canvas](https://developer.apple.com/documentation/swiftui/canvas) |
| card | 260 | [card](https://arco.design/react/components/card) |
| interaction | 202 | [interaction](https://developer.apple.com/documentation/swiftui/buttonstyle) |
| accessibility | 173 | [accessibility](https://developer.apple.com/design/human-interface-guidelines/accessibility) |
| button | 96 | [button](https://arco.design/react/components/button) |
| wix | 80 | [wix](https://docs.firegiant.com/wix/tools/wixext/wixui/) |
| icon | 65 | [icon](https://developer.apple.com/sf-symbols/) |
| window | 58 | [window](https://developer.apple.com/documentation/appkit/nspanel) |
| desktop | 37 | [desktop](https://specifications.freedesktop.org/desktop-entry-spec/latest/) |
| menu | 17 | [menu](https://arco.design/react/components/menu) |
| switch | 17 | [switch](https://arco.design/react/components/switch) |
| animation | 17 | [animation](https://developer.apple.com/documentation/swiftui/animation) |
| select | 14 | [select](https://arco.design/react/components/select) |
| archive | 12 | [archive](https://github.com/starixs/StarDive/tree/87be6269ad294a7c56573858537beeb07c0d9c2d/docs/seeddive) |
| input | 10 | [input](https://arco.design/react/components/input) |
| progress | 8 | [progress](https://arco.design/react/components/progress) |
| slider | 2 | [slider](https://arco.design/react/components/slider) |
| radio | 1 | [radio](https://arco.design/react/components/radio) |
