"""Trace visual call sites at the pre-redesign commit. Requires macOS and SwiftSyntax.

Run with "python3 scripts/design/inventory.py". The catalog is a list of source
locations. One location can produce multiple rendered instances or none.
"""

from __future__ import annotations

import csv
import json
import re
import subprocess
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REF = "87be6269ad294a7c56573858537beeb07c0d9c2d"
FILES = [
    "app/Sources",
    "app/scripts",
    "app/Resources",
    "assets",
    "clients/core/src",
    "clients/windows/src",
    "clients/linux/src",
    "clients/linux/packaging",
    "clients/windows/packaging",
    "docs/seeddive",
    "src/freefall",
    "scripts/install.sh",
    "packaging/homebrew",
]
LAYERS = {
    "OnboardingView": "首次设置",
    "OnboardingStyle": "引导组件",
    "OnboardingArt": "引导插图",
    "OnboardingAgentStep": "账号和模型",
    "OnboardingVoiceStep": "语音设置",
    "OnboardingRender": "预览与演示",
    "ShareView": "共享与授权",
    "SettingsView": "设置",
    "ChatGPTPlanOption": "账号和模型",
    "AppState+FirstModel": "账号和模型",
    "AppState+Report": "诊断与更新",
    "SpeechModel": "语音设置",
    "ShortcutRecorder": "快捷键录制",
    "HistoryView": "历史与时间线",
    "ArkBar": "豆包浮窗",
    "PopoverView": "菜单栏指令面板",
    "Components": "通用控件",
    "Theme": "颜色字体与动效",
    "BuddyViews": "指针与确认",
    "BuddyModel": "指针与确认",
    "Flight": "指针与确认",
    "Overlay": "桌面覆盖层",
    "DrawLayer": "标注和答案卡",
    "DrawOverlay": "标注和答案卡",
    "DrawShots": "预览与演示",
    "DemoStage": "预览与演示",
    "UpdateController": "诊断与更新",
    "SelfTest": "预览与演示",
    "Shots": "预览与演示",
    "make_icon": "应用图标",
    "main": "应用窗口与菜单",
    "AppState": "任务状态和提示",
}
CUSTOM = {
    "DropMark": "SeedMark",
    "Keycap": "SeedKeycap",
    "ModeSegments": "ModeRail",
    "StepGlyph": "ActionGlyph",
    "SectionHeader": "SectionTitle",
    "PrimaryButton": "SeedPrimaryButton",
    "SecondaryButton": "SeedSecondaryButton",
    "LinkButton": "SeedActionLink",
    "CanopySwitch": "SeedSwitch",
    "FormHeader": "SeedFormCaption",
    "DropShape": "SeedOrbit",
    "BuddyGlyph": "PointerMedallion",
    "BuddyView": "GuidePointer",
    "ShimmerBand": "PulseTrace",
    "LabelPill": "ActivityBadge",
    "ConfirmPill": "DecisionBar",
    "PillTextButton": "DecisionButton",
    "BubbleShape": "CaptionOutline",
    "SpeechBubble": "VoiceCaption",
    "FloatingSurface": "LayeredPanel",
    "ArkModes": "ModeRail",
    "ArkMicLevel": "MicWave",
    "OB": "SetupTheme",
    "OBProgressBar": "SetupProgressBar",
    "SkyChip": "ScopeChip",
    "MiniWindow": "PreviewSurface",
    "ShareArt": "ScopeIllustration",
    "PermissionsArt": "PermissionIllustration",
    "PracticeStage": "PracticeScene",
    "OBFieldLook": "SetupField",
    "OBChoiceCard": "SetupChoice",
    "OBSegments": "SetupSegments",
    "OBSwitch": "SetupSwitch",
    "OBStatusTag": "SetupStatus",
    "OBKeycap": "SeedKeycap",
    "OBPrimaryButton": "SetupPrimaryButton",
    "OBSecondaryButton": "SetupSecondaryButton",
    "OBTextButton": "SetupTextButton",
    "Hatch": "WaitPattern",
}
CONTROLS = {
    "操作": "Button Link NSButton NSMenu NSMenuItem Menu MenuButton DisclosureGroup NSStatusBar NSStatusItem",
    "文本": "Text Label LabeledContent TextEditor AttributedString NSAttributedString NSTextField",
    "输入": "TextField SecureField NSSecureTextField NSTextView SearchField",
    "选择": "Picker Toggle Slider Stepper ColorPicker SpacerSwitch NSPopUpButton NSSwitch",
    "状态": "ProgressView Gauge TimelineView",
    "图标": "Image NSImage LabelStyle",
    "布局": "HStack VStack ZStack Grid GridRow LazyVGrid LazyHGrid LazyVStack LazyHStack Spacer Group Section "
    "GeometryReader ViewThatFits ScrollView ScrollViewReader NavigationSplitView List Form ForEach Divider AnyView "
    "TabView NavigationStack GroupBox NSStackView",
    "图形": "RoundedRectangle UnevenRoundedRectangle Capsule Circle Rectangle Ellipse Path Canvas Arc Shape "
    "NSBezierPath CGPath StrokeStyle LinearGradient RadialGradient AngularGradient Gradient NSGradient Shadow",
    "窗口": "NSWindow NSPanel NSPopover NSAlert NSHostingView NSHostingController NSView NSVisualEffectView",
    "颜色": "Color NSColor CGColor",
    "字体": "Font NSFont CTFont",
}
STYLES = {
    "颜色": "foregroundStyle foregroundColor backgroundColor fill tint accentColor colorMultiply opacity blendMode "
    "saturation brightness colorScheme materialTint ink ink2 ink3 canopy canopyHi canopySoft canopyDeep stratos "
    "hairline hairlineStrong surface surfaceSunken cutaway sky landed holdDeep",
    "字体": "font fontWeight fontDesign kerning tracking italic monospaced monospacedDigit textCase lineSpacing "
    "lineLimit minimumScaleFactor multilineTextAlignment truncationMode textSelection underline",
    "尺寸": "padding frame fixedSize layoutPriority offset position alignmentGuide navigationSplitViewColumnWidth "
    "aspectRatio scaleEffect rotationEffect resizable scaledToFit scaledToFill allowsTightening ignoresSafeArea "
    "listRowInsets",
    "层次": "background overlay cornerRadius stroke strokeBorder border clipShape clipped mask shadow contentShape "
    "blur drawingGroup compositingGroup zIndex visualEffect material floatingSurface listStyle formStyle",
    "动效": "animation transition spring easeIn easeInOut easeOut symbolEffect contentTransition transaction",
    "交互": "help keyboardShortcut focused focusable disabled allowsHitTesting onTapGesture onSubmit onHover "
    "contextMenu confirmationDialog alert sheet popover toolbar buttonStyle toggleStyle pickerStyle textFieldStyle "
    "controlSize labelsHidden symbolRenderingMode imageScale labelStyle progressViewStyle menuStyle commands "
    "addButton addItem addItemWithTitle separator",
    "绘制": "addLine addCurve addQuadCurve strokePath fillPath fillEllipse strokeEllipse addEllipse addRect "
    "strokeLineSegments drawLinearGradient drawRadialGradient drawImage setStrokeColor setFillColor strokeLine "
    "draw drawLayer addPath lineWidth setLineWidth setLineCap setLineDash",
}
GROUPS = {name: group for group, words in CONTROLS.items() for name in words.split()}
MODS = {name: group for group, words in STYLES.items() for name in words.split()}
REFERENCE = {
    "操作": ("Button、Menu / ButtonStyle", "主次按钮、文本动作或系统菜单", "button"),
    "文本": ("Typography / SwiftUI Text", "分级排版与本地化文案", "typography"),
    "输入": ("Input / TextField", "有焦点轮廓的输入区和安全字段", "input"),
    "选择": ("Radio、Select、Switch", "模式条、下拉选择或自绘开关", "radio"),
    "状态": ("Progress / ProgressView", "进度、状态文字和真实音量", "progress"),
    "图标": ("SF Symbols / 原生模板图", "单色线性图标和原创双弧标识", "icon"),
    "布局": ("Grid、Space / SwiftUI Layout", "4 pt 网格，按当前区域重排层级", "grid"),
    "图形": ("Canvas / Shape", "按双弧几何与语义色重绘", "canvas"),
    "窗口": ("AppKit / NSPanel", "重排标题和窗口，保留原生交互", "window"),
    "颜色": ("Arco Color / NSColor", "统一浅色深色与状态色", "palette"),
    "字体": ("Typography / SwiftUI Font", "系统中文、Avenir Next 与等宽数据", "typography"),
    "尺寸": ("Space / Layout", "重新设定内外距、点击区与约束", "space"),
    "层次": ("Card / ShapeStyle", "分组边界、表面、阴影和选中状态", "card"),
    "动效": ("SwiftUI Animation", "短过渡与减少动态效果", "animation"),
    "交互": ("SwiftUI Control / AppKit", "保留原绑定，恢复键盘与焦点反馈", "interaction"),
    "辅助": ("VoiceOver / Accessibility", "可读名称、状态和操作顺序", "accessibility"),
    "绘制": ("Core Graphics / Canvas", "重绘轨迹、标记、图标和笔触", "canvas"),
    "组件": ("SwiftUI 原生组合", "按页面规范重组", "swiftui"),
    "品牌": ("Bundle / 本地化资源", "替换展示名，保留接口与许可", "bundle"),
    "安装": ("系统安装器 / 桌面文件", "独立产品名称、入口、安装与升级标识", "bundle"),
    "终端": ("原生终端 / stdio", "统一可见品牌和提示，保留协议字段", "terminal"),
    "资产": ("自绘标志 / 原生界面渲染", "生成新图标或使用应用实拍", "icon"),
    "历史": ("历史实测档案", "保留既有证据，标明原始版本", "archive"),
    "测试": ("原生测试载体", "保留基准定位与操作契约", "swiftui"),
}
SOURCES = {
    "icon": "https://developer.apple.com/sf-symbols/",
    "canvas": "https://developer.apple.com/documentation/swiftui/canvas",
    "window": "https://developer.apple.com/documentation/appkit/nspanel",
    "palette": "https://arco.design/docs/spec/palette",
    "animation": "https://developer.apple.com/documentation/swiftui/animation",
    "interaction": "https://developer.apple.com/documentation/swiftui/buttonstyle",
    "accessibility": "https://developer.apple.com/design/human-interface-guidelines/accessibility",
    "swiftui": "https://developer.apple.com/documentation/swiftui/",
    "bundle": "https://developer.apple.com/documentation/bundleresources/information-property-list",
    "terminal": "https://docs.python.org/3/library/argparse.html",
    "archive": f"https://github.com/starixs/StarDive/tree/{REF}/docs/seeddive",
}
for key in ["button", "typography", "input", "radio", "progress", "grid", "space", "card"]:
    SOURCES[key] = "https://arco.design/react/components/" + key


def surface(f):
    if "/FixtureApp/" in f or "fixture" in f.lower():
        return "测试窗口"
    if "/freefall-client/" in f:
        return "辅助命令行"
    return LAYERS.get(Path(f).stem, "系统回执与诊断")


def classified(r, views):
    f, name, role, sample = (r[k] for k in ("file", "name", "role", "sample"))
    if role == "product":
        return "品牌"
    if role == "color":
        return "颜色" if "/UI/" in f or "Onboarding" in f or "icon" in f or "Color" in sample else None
    if role in ("struct", "class", "enum") and name in views:
        return "组件"
    if role in ("function", "binding") and re.search(r"(?:some|any) View\b|@ViewBuilder|: [^ ]*ButtonStyle\b", sample):
        return "组件"
    if role == "binding" and Path(f).stem in {"Theme", "OnboardingStyle"} and "static let " in sample:
        return "组件"
    if role == "reference":
        if name in views:
            return "组件"
        if re.search(r"\b" + re.escape(name) + r"\b\s*(?:\(|\{|<|\.)", sample):
            return GROUPS.get(name)
    if role == "member":
        if name.startswith(("accessibility", "setAccessibility", "obControl", "obLabel", "obHeading")):
            return "辅助"
        if name in ("frame", "draw", "fill", "color", "position") and f".{name}(" not in sample:
            return None
        if name in MODS:
            return MODS[name]
        if name in (
            "title",
            "toolTip",
            "messageText",
            "informativeText",
            "titleVisibility",
            "titlebarAppearsTransparent",
        ):
            if re.search(r"\." + name + r"\s*=", sample):
                return "窗口"
    return None


def collect(source, nodes):
    views = set(CUSTOM)
    for r in nodes:
        if r["role"] in ("struct", "class", "enum") and re.search(
            r":\s*(View|ViewModifier|Shape|ButtonStyle|ToggleStyle|NS\w*View|NSPanel|NSWindow|NSMenuItem)\b",
            r["sample"],
        ):
            views.add(r["name"])
    rows = []

    def add(area, group, path, line, column, name, scope, sample):
        library, plan, key = REFERENCE[group]
        if name in CUSTOM and group == "组件":
            plan = CUSTOM[name]
        if name in ("Picker", "Toggle", "Slider", "TextField", "SecureField"):
            key = {"Picker": "select", "Toggle": "switch", "Slider": "slider"}.get(name, "input")
        if area == "测试窗口":
            plan = "更新测试窗口外观，保留标签和定位"
        if name == "NSAlert":
            plan = "系统对话框替换标识、操作与说明"
        if name in ("NSMenu", "NSMenuItem", "Menu"):
            key, plan = "menu", "原生菜单、分组、图标和快捷键"
        if name == "Button" and area == "指针与确认":
            plan = "独立确认与拒绝动作，保留超时"
        if path.startswith("clients/windows/packaging"):
            key = "wix"
        if path.startswith("clients/linux/packaging"):
            key = "desktop"
        sample = re.sub(r"\s+", " ", sample).strip()
        rows.append((area, group, path, line, column, name, scope, library, plan, key, sample[:155]))

    for r in nodes:
        group = classified(r, views)
        if group:
            add(surface(r["file"]), group, r["file"], r["line"], r["column"], r["name"], r["scope"], r["sample"])
    for p in sorted(source.rglob("*")):
        if not p.is_file() or p.suffix == ".swift":
            continue
        path = str(p.relative_to(source))
        if p.suffix in {".png", ".gif", ".jpg", ".mp4", ".icns", ".svg"}:
            archive = path.startswith("docs/seeddive/") and p.stem != "mark"
            g = "历史" if archive else "资产"
            add("历史实测" if archive else "图形资产", g, path, 1, 1, p.name, "", f"{p.stat().st_size} bytes")
            continue
        if (
            p.suffix not in {".rs", ".py", ".cmd", ".plist", ".ps1", ".sh", ".desktop", ".wxs", ".rb"}
            and p.name != "AppRun"
        ):
            continue
        if path.startswith("app/scripts") and p.name not in ("bundle.sh", "local-identity.sh"):
            continue
        package = any(s in path for s in ("packaging/", "/Resources/", ".sh", ".rb"))
        area = (
            "Windows 安装与入口"
            if "windows/packaging" in path
            else "Linux 安装与入口"
            if "linux/packaging" in path
            else "macOS 安装与授权"
            if package
            else "Windows 命令行"
            if "clients/windows/" in path
            else "Linux 命令行"
            if "clients/linux/" in path
            else "Rust 客户端"
            if path.startswith("clients/")
            else "Python 服务和命令行"
        )
        for num, line in enumerate(p.read_text(encoding="utf-8-sig").splitlines(), 1):
            s = line.strip()
            if not s or s.startswith(("#", "//", "<!--", "REM ", "::", '"""')):
                continue
            if package:
                if re.search(
                    r"Name=|Manufacturer=|Message=|Value=|Shortcut|WixUI|^Icon=|^Comment=|^Exec=|<string>|echo |Freefall|freefall\.",
                    s,
                ):
                    add(area, "安装", path, num, 1, p.suffix or p.name, p.name, s)
            elif m := re.search(
                r"\b(e?println!|print|print_report|eprint!|add_parser|add_argument|TextContent|output|report_lines|input)\s*\(",
                s,
            ):
                add(area, "终端", path, num, m.start() + 1, m.group(1), p.name, s)
            elif re.search(r"['\"].*(?:Freefall|freefall )", s):
                add(area, "品牌", path, num, 1, "display", p.name, s)
    return sorted(rows, key=lambda r: (r[2], r[3], r[4], r[1]))


SOURCES.update(
    select="https://arco.design/react/components/select",
    switch="https://arco.design/react/components/switch",
    slider="https://arco.design/react/components/slider",
    menu="https://arco.design/react/components/menu",
    wix="https://docs.firegiant.com/wix/tools/wixext/wixui/",
    desktop="https://specifications.freedesktop.org/desktop-entry-spec/latest/",
)


def write(rows, dest):
    dest.mkdir(parents=True, exist_ok=True)
    with (dest / "base-elements.csv").open("w", encoding="utf-8", newline="") as f:
        out = csv.writer(f, lineterminator="\n")
        out.writerow(
            [
                "编号",
                "区域",
                "类别",
                "源文件",
                "行",
                "列",
                "元素",
                "所属组件",
                "候选组件",
                "替换方案",
                "参考项",
                "基线片段",
            ]
        )
        for i, row in enumerate(rows, 1):
            out.writerow(
                [
                    f"UI-{i:05d}",
                    *(("'" + v) if isinstance(v, str) and v[:1] in ("=", "+", "-", "@") else v for v in row),
                ]
            )
    items = Counter(r[0] for r in rows)
    families = Counter(r[1] for r in rows)
    refs = Counter(r[9] for r in rows)
    text = [
        "# 基线 UI 元素和样式清单",
        "",
        f"[完整记录](base-elements.csv)按代码位置列出 {len(rows):,} 项，涉及 {len({r[2] for r in rows})} 个文件。来源为 [base {REF[:7]}](https://github.com/starixs/StarDive/tree/{REF})。",
        "",
        "统计单位为源码出现位置。一个组件可在列表中生成多行，条件分支也可能不显示。组件声明、调用、样式、辅助功能和品牌文字分别记录。列号为 UTF-8 字节位置。片段仅供定位，跨行调用请查看源文件。图片与安装文件按文件或展示配置统计。旧实测单列为档案。",
        "",
        "Swift 部分通过 SwiftParser 和 SwiftSyntax 读取语法树。安装器、命令行用可见入口和输出语句匹配。动态模型回复、第三方登录页和操作系统自行绘制的权限界面不计入静态控件。后端、测试与协议中的工程标识不等同于可见产品名。重新生成请在有完整 Git 历史的 macOS 检出中运行 `python3 scripts/design/inventory.py`。",
        "",
        "## 按区域统计",
        "",
        "| 区域 | 文件数 | 记录数 |",
        "|---|---:|---:|",
        *(f"| {area} | {len({r[2] for r in rows if r[0] == area})} | {n} |" for area, n in items.most_common()),
        "",
        "## 按类型选择实现",
        "",
        "| 类别 | 数量 | 候选 | 处理 |",
        "|---|---:|---|---|",
        *(f"| {g} | {n} | {REFERENCE[g][0]} | {REFERENCE[g][1]} |" for g, n in families.most_common()),
        "",
        "## 组件资料",
        "",
        "同类位置共用一次资料比对。Arco 用于信息层级和控件行为参考，系统控件保留语义。品牌、浮窗、指针、确认面板、标注和时间线单独绘制。",
        "",
        "| 参考项 | 位置数 | 核对入口 |",
        "|---|---:|---|",
        *(f"| {k} | {n} | [{k}]({SOURCES[k]}) |" for k, n in refs.most_common()),
    ]
    (dest / "inventory.md").write_text("\n".join(text) + "\n", encoding="utf-8")


def main():
    swiftc = Path(subprocess.check_output(["xcrun", "--find", "swiftc"], text=True).strip())
    lib = swiftc.parent.parent / "lib/swift/host"
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        parser = tmp / "scan"
        subprocess.run(
            [
                "xcrun",
                "swiftc",
                "-I",
                lib,
                "-L",
                lib,
                "-Xlinker",
                "-rpath",
                "-Xlinker",
                lib,
                Path(__file__).with_name("Inventory.swift"),
                "-o",
                parser,
            ],
            check=True,
        )
        archive = subprocess.check_output(["git", "archive", REF, "--", *FILES], cwd=ROOT)
        subprocess.run(["tar", "-xf", "-"], cwd=tmp, input=archive, check=True)
        paths = sorted(str(f.relative_to(tmp)) for f in (tmp / "app/Sources").rglob("*.swift"))
        paths.append("app/scripts/make_icon.swift")
        raw = subprocess.check_output([parser, *paths], cwd=tmp)
        rows = collect(tmp, [json.loads(x) for x in raw.splitlines()])
        write(rows, ROOT / "docs/design")
        print(len(rows), "source positions")


if __name__ == "__main__":
    main()
