"""Tie the design-time list to real source files without rewriting the immutable baseline."""

from __future__ import annotations

import argparse
import csv
import re
from collections import Counter
from pathlib import Path

from inventory import CUSTOM, ROOT

APP = "app/Sources/FreefallApp/"
UI = "app/Sources/FreefallClient/UI/"
CORE = "app/Sources/FreefallCore/"
DESIGN = ROOT / "docs/design"

# A single region can be split between several files. These are entry
# points to review, not a promise of one old line per new line.
AREAS = {
    "设置": (
        APP + "SettingsView.swift",
        "侧栏、分区表单、当前服务信息。隐私和语音独立成页。",
        "七页明暗预览、窗口尺寸",
    ),
    "菜单栏指令面板": (
        APP + "PopoverView.swift",
        "先显示范围、输入、模式和停止，再列状态、回复与记录。",
        "60 步长任务、短屏滚动",
    ),
    "首次设置": (
        APP + "OnboardingView.swift",
        "左右分栏，步骤、标题和下一步固定，长内容滚动。",
        "重启恢复、必经步骤、读屏",
    ),
    "Python 服务和命令行": (
        "src/freefall/cli.py",
        "更新命令名、帮助、提示、应用检测和语音唤名，保留模块导入。",
        "版本一致性、停止词及反例",
    ),
    "账号和模型": (
        APP + "OnboardingAgentStep.swift",
        "突出豆包和方舟；其他模型、订阅账号、离线体验共用选择流程。",
        "保存密钥、替换、拒绝、失联",
    ),
    "标注和答案卡": (
        UI + "DrawLayer.swift",
        "双描边、双弧小标、数字标注、可滚动回答和复制。",
        "命中区域、长文、链接不可点击",
    ),
    "引导组件": (
        APP + "OnboardingStyle.swift",
        "分段选择、按键、下载进度及状态标识。",
        "文字对比、焦点、VoiceOver 提示",
    ),
    "语音设置": (
        APP + "SettingsVoice.swift",
        "麦克风、语言、本机模型、连续语音与本机朗读。",
        "下载取消、断线恢复、无音频",
    ),
    "引导插图": (APP + "OnboardingArt.swift", "双弧模型、共享范围、授权进度及模拟通讯录。", "静态图与本机预演"),
    "指针与确认": (
        UI + "BuddyViews.swift",
        "指针、收音、状态、字幕、独立确认与拒绝。",
        "超时、悬停、注入阻断、首击保护",
    ),
    "预览与演示": (APP + "CatalogRender.swift", "离屏渲染与独立模拟数据。", "深浅色、中英文、空状态与错误"),
    "通用控件": (APP + "Components.swift", "按钮、图标键、开关、输入、模式选择和状态。", "锁定前台模式、按下与禁用"),
    "历史与时间线": (
        APP + "HistoryView.swift",
        "分组搜索、六阶段耗时、确认斜纹、日志与预演回放。",
        "缺失时长、排队和搜索选择",
    ),
    "豆包浮窗": (APP + "ArkBar.swift", "独立浮窗、收音波形、输入框、停止和目标选择。", "连接、关麦、重试、长应用名"),
    "颜色字体与动效": (UI + "Theme.swift", "共用色板、字体、圆角及减少动态效果。", "明暗配对和文字对比"),
    "系统回执与诊断": (CORE + "InputReadiness.swift", "区分应用和终端授权，保留外部错误原文。", "权限就绪、诊断脱敏"),
    "应用窗口与菜单": (
        APP + "main.swift",
        "单色菜单栏标志、带图标的菜单和沉浸式标题栏。",
        "原生窗口、快捷键和备用面板",
    ),
    "测试窗口": (
        "app/Sources/FixtureApp/main.swift",
        "重绘搜索、结果和按钮，保留可访问名称与固定定位。",
        "离屏模拟控件与标注",
    ),
    "桌面覆盖层": (
        UI + "Overlay.swift",
        "按可用显示区域摆放，边缘折返，隐藏指针后仍能确认。",
        "双屏归属、屏幕边缘、点击穿透",
    ),
    "Windows 安装与入口": (
        "clients/windows/packaging/StarDive.wxs",
        "独立安装标识、快捷方式、图标、横幅、完成页和启动提示。",
        "WiX 资源、MSI 文件与卸载",
    ),
    "macOS 安装与授权": (
        "app/Resources/StarDive-Info.plist",
        "独立包标识、服务标识、应用目录和双语权限说明。",
        "构建、自检、升级、回退",
    ),
    "共享与授权": (APP + "ShareView.swift", "用独立面板列出接收方、内容和共享范围。", "范围切换、未确认禁止发送"),
    "应用图标": (
        "app/scripts/make_icon.swift",
        "原生路径与 Blender 渲染，生成 ICNS、ICO、SVG、BMP 和预览。",
        "小尺寸、分辨率与文件头",
    ),
    "Rust 客户端": (
        "clients/core/src/runner.rs",
        "单独的帮助页与版本查询，保留程序输出和协议。",
        "跨目标编译、模拟客户端",
    ),
    "Linux 安装与入口": (
        "clients/linux/packaging/build-appimage.sh",
        "桌面名称、中文说明、图标、入口和 portal 标识。",
        "AppRun、信号、PipeWire 依赖",
    ),
    "诊断与更新": (
        APP + "UpdateController.swift",
        "菜单状态、下载与重启确认、失败后回退。",
        "本地模拟发布与损坏包拒绝",
    ),
    "图形资产": ("app/Resources/StarDive/Orbit.png", "替换首页及安装图形，移除旧版推广图。", "检查图标与首页文件"),
    "任务状态和提示": (
        APP + "AppState.swift",
        "显示共享目标、收音与停止状态，按会话记录结果。",
        "麦克风警示、语音中断、任务回执",
    ),
    "Windows 命令行": (
        "clients/windows/src/lib.rs",
        "新可执行文件名、共享说明、停止提示及服务连接说明。",
        "模拟请求、真实后端由 Windows CI 执行",
    ),
    "快捷键录制": (APP + "ShortcutRecorder.swift", "录制态键帽、冲突反馈、取消和清除。", "系统保留组合键和重复组合"),
    "辅助命令行": (
        "app/Sources/stardive-client/main.swift",
        "更新工具名称与命令行提示。",
        "帮助、诊断、绘制和更新测试",
    ),
    "历史实测": ("docs/seeddive/DEMO.md", "原始录像、截屏和测试数据作为历史记录保留。", "独立标注版本，不归入新界面"),
    "Linux 命令行": (
        "clients/linux/src/lib.rs",
        "新可执行文件名、选项、终端授权和错误信息。",
        "模拟请求、X11 和 AT-SPI 由 Linux CI 执行",
    ),
}
# These lexical matches do not draw a view. Keep the original logic.
RETAIN = {
    "LiveSupport.swift": "辅助功能焦点查询",
    "Commands.swift": "协议中的绘制命令",
    "ElementTable.swift": "控件表排序索引",
    "clients/windows/src/win/input.rs": "系统输入结构",
    "src/freefall/safety/terminal.py": "终端输入回调",
    "src/freefall/telemetry.py": "运行日志写入失败回执",
}


def declarations() -> dict[str, tuple[str, int]]:
    found = {}
    regex = re.compile(r"\b(?:class|struct|enum|typealias|protocol)\s+(\w+)")
    components = set(CUSTOM.values())
    referenced = Counter()
    for swift in sorted((ROOT / "app/Sources").rglob("*.swift")):
        for line, raw in enumerate(swift.read_text(encoding="utf-8").splitlines(), 1):
            if raw.strip().startswith("//"):
                continue
            referenced.update(re.findall(r"\b\w+\b", raw))
            for symbol in regex.findall(raw):
                if symbol in CUSTOM:
                    raise ValueError(f"Old component declaration: {swift}:{line}: {symbol}")
                if symbol in components:
                    found[symbol] = str(swift.relative_to(ROOT).as_posix()), line
    missing = components.difference(found)
    if missing or any(referenced[name] < 2 for name in components):
        raise ValueError(f"Incomplete component declarations or references: {missing}")
    return found


def link(path, label):
    return f"[{label}](../../{path})"


def report(details: Path | None = None) -> str:
    with (DESIGN / "base-elements.csv").open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    totals = Counter(row["区域"] for row in rows)
    symbols = Counter(row["元素"] for row in rows)
    if set(totals) != set(AREAS):
        raise ValueError("The region matrix no longer matches the design inventory.")
    found = declarations()
    notes = {}
    disposition = Counter()
    records = []
    for row in rows:
        area, path = row["区域"], row["源文件"]
        symbol = CUSTOM.get(row["元素"])
        destination, method, verify = AREAS[area]
        keep = RETAIN.get(path) or RETAIN.get(Path(path).name)
        if area == "历史实测":
            kind = "历史资料"
            destination = path
        elif keep:
            kind = "保留共用逻辑"
            method = keep
            notes[path] = keep
            destination = path
        elif symbol:
            kind = "对应新组件"
            target, line = found[symbol]
            destination = f"{target}#L{line}"
            method = f"{symbol} · {method}"
        else:
            kind = "按区域核对"
        if not (ROOT / destination.split("#")[0]).is_file():
            raise ValueError(f"Missing source {destination}")
        disposition[kind] += 1
        records.append(
            [row["编号"], area, row["类别"], path, row["行"], row["元素"], kind, destination, method, verify]
        )
    if details:
        with details.open("w", newline="", encoding="utf-8-sig") as dest:
            writer = csv.writer(dest)
            writer.writerow(
                [
                    "基线编号",
                    "区域",
                    "类别",
                    "原文件",
                    "原行",
                    "原元素",
                    "核对方式",
                    "新实现入口",
                    "方案或保留原因",
                    "验证重点",
                ]
            )
            writer.writerows(records)
    lines = [
        "# StarDive 0.7.0 界面实现与检查",
        "",
        "从[设计规范](README.md)和[基线清单](base-elements.csv)追溯到本版实现。原始表按代码位置统计，"
        "同一个控件的构造、颜色和布局会分别计数。下面的文件是核对入口，界面重排后没有逐行一一对应的关系。",
        "",
        f"共 {len(rows):,} 个位置，{len(totals)} 个区域。{disposition['对应新组件']} 个位置直接命中自定义组件映射，"
        f"{disposition['按区域核对']:,} 个位置按所属区域核对，{disposition['保留共用逻辑']} 个位置是共用逻辑，"
        f"{disposition['历史资料']} 项为保留原貌的历史资料。",
        "",
        "## 分区核对",
        "",
        "| 区域与源码 | 基线位置数 | 本版处理 | 验证重点 |",
        "|---|---:|---|---|",
    ]
    for area, (source, description, check) in AREAS.items():
        lines.append(f"| {link(source, area)} | {totals[area]} | {description} | {check} |")
    lines += [
        "",
        "## 组件对应关系",
        "",
        f"共 {len(CUSTOM)} 个旧名称、{len(found)} 个新定义。键帽与模式选择分别合并为跨页面共用的组件。"
        "脚本检查新定义、引用和旧定义是否残留。实际布局另用离屏窗口和系统控件测试。",
        "",
        "| 基线名称 | 新定义 | 对应位置 |",
        "|---|---|---:|",
    ]
    for old, new in CUSTOM.items():
        path, line = found[new]
        lines.append(f"| `{old}` | {link(f'{path}#L{line}', new)} | {symbols[old]} |")
    lines += [
        "",
        "## 无需视觉替换的位置",
        "",
        "下列位置因命名与控件或样式相同而被记录。保留逻辑可避免改变辅助功能查询、焦点与系统输入行为。",
        "",
    ]
    for source, role in sorted(notes.items()):
        lines.append(f"- {link(source, Path(source).name)}　{role}")
    lines += [
        "",
        "## 复现",
        "",
        "在 macOS 的完整 Git 检出中，先运行 `python3 scripts/design/inventory.py` 读取基线语法树。"
        "只核对新组件和文件可直接从仓库根目录执行以下命令。",
        "",
        "```sh",
        "python3 scripts/design/verify.py --check",
        "mkdir -p .scratch",
        "python3 scripts/design/verify.py --check --csv .scratch/ui-check.csv",
        "app/scripts/render-stardive.sh .scratch/visual-check",
        "```",
        "",
        "渲染命令只生成应用自己的模拟界面。系统隐私页、真实麦克风、网络模型和其他应用的执行结果不在截图验收范围内。"
        "安装器、终端与正常用户流程各有独立测试。原生系统菜单及钥匙串面板继续由系统绘制。",
        "",
    ]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--csv", type=Path)
    args = parser.parse_args()
    body = report(args.csv)
    target = DESIGN / "implementation.md"
    if args.check:
        if target.read_text(encoding="utf-8") != body:
            raise SystemExit("Refresh implementation.md with python3 scripts/design/verify.py")
    else:
        target.write_text(body, encoding="utf-8")
    print(f"Verified {len(AREAS)} regions, {len(CUSTOM)} mappings and {len(set(CUSTOM.values()))} definitions.")


if __name__ == "__main__":
    main()
