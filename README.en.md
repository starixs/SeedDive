<h1 align="center"><img src="assets/stardive-og.jpg" width="100%" alt="StarDive · Mandarin voice control for Mac and Windows"></h1>

<p align="center"><strong>Control your Mac or Windows PC in Mandarin.</strong> Ask for a pointer, preview the steps, or let StarDive click and type.</p>
<p align="center"><a href="README.md">中文</a> · <a href="https://www.starixs.com/downloads/stardive/en">Download</a> · <a href="MCP-CLIENTS.md">MCP clients</a> · <a href="docs/design/README.md">Design</a> · <a href="NOTICE.md">License and credits</a></p>

<p align="center"><img width="348" src="assets/stardive-island-en.png" alt="Agent Island on macOS listening, with a Stop button"></p>

[Starixs](https://github.com/starixs/StarDive) built **StarDive** on [Freefall](https://github.com/walidboulanouar/freefall) and optimized it for Mandarin voice control on macOS and Windows. Speak or type a request to find a button, preview the steps or authorize a click or keystroke.

StarDive uses ByteDance’s Doubao Seed 2.2 Turbo to interpret the screen you share and plan actions. To keep recordings on your device, you can choose Alibaba’s Qwen3-ASR for local transcription.

<a id="install"></a>

## Download and get started

| Platform | Download | Raixis sign-in |
|---|---|---|
| macOS 14 or later, Apple silicon | [Download for Mac (DMG)](https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/StarDive-macOS.dmg) | Sign in with a Raixis account. Usage is billed in credits. Allow screen recording, Accessibility and microphone access as needed. |
| Windows 10 or 11, x64 | [Windows desktop app (EXE)](https://www.starixs.com/downloads/stardive/en) | The [desktop build from main](clients/windows-app/README.md) supports Raixis. Check the version before downloading. The older 0.0.6 installer lacks Raixis sign-in. |

On Mac, open the DMG, drag **StarDive** to Applications and open it there. Starting with StarDive 0.0.15, you can bring the running app back from the Dock or the menu bar.

Share one app without sensitive content. In Guide, ask **“搜索框在哪儿？指给我看。”** (“Where’s the search box? Point it out.”) Switch to Dry run and ask it to type “apple” and search. Both modes can send real screen data to the model. Neither clicks or types.

**Press Esc twice to end the task and turn off the mic.** In hands-free mode on Mac, Stop Task keeps the mic on. Choose Stop Listening to mute it. Stopping cannot undo actions already sent. On Windows, an elevated window may block the shortcut, so use Stop in the floating panel. [Privacy and safety](SECURITY.md)

## Work by voice or text

| Mode | What happens |
|---|---|
| Guide | Get an explanation, pointer or annotation. You click. |
| Dry run | Preview the plan without posting input. |
| Background | Use controls in the selected app, subject to its Accessibility support. |
| Drive | Use real mouse and keyboard input after separately allowing and selecting Drive. Move the pointer to take over. |

## Get started on Windows

1. **Sign in with Raixis.** [Build StarDive from main](clients/windows-app/README.md) and make sure WebView2 is installed. Open 模型与语音 → 模型与服务, click 登录 / 注册锐识账号 and finish signing in through your browser. The app uses Raixis credits with no third-party API key required.
2. **Choose what to share.** Select one visible app under 隐私与安全. Check the recipient and sharing scope, then try Guide or Dry run.
3. **Speak a command.** Click the microphone to record, click again to finish, then review the transcript and press Enter. Continuous speech works in Guide, Dry run and Drive. Use a single recording or text for Background.

If you see 模型与密钥, check whether you installed the [older 0.0.6 release](windows-ui/README.md). The [command-line installer (MSI)](clients/windows/README.md) has no voice panel.

## Build and try the Mac app

Use an Apple silicon Mac with macOS 14 or later, Xcode or Command Line Tools and Python 3.12 or 3.13. From a new checkout, run

```sh
git clone https://github.com/starixs/StarDive.git
cd StarDive
make app-adhoc
open -g app/build/FixtureApp.app
make open
```

The build creates `app/build/StarDive.app`. The ad hoc signature can require new permissions on each rebuild. For recurring local builds, `make app` uses the stable-signing flow and can create a dedicated local signing keychain.

1. **Sign up or sign in with Raixis.** Click “Sign in / Sign up with Raixis” during setup to authenticate in your browser. Screen understanding, voice, and desktop actions run on Raixis credits with no API keys to configure.
2. **Share one app.** Choose FixtureApp, read the recipient list, then confirm. With full-screen sharing, the model may receive any visible window. Guide and Dry run can also use real screen data.
3. **Check permissions.** Grant screen recording, Accessibility and microphone access to StarDive as needed. Follow the macOS relaunch request if one appears.
4. **Find the search field.** In Guide, ask “Where is Search? Point to it.” Then try “Type apple and search” in Background. The test window should show `Results for apple`. Verify the result before retrying a task.

Choose System, 简体中文 or English in Settings → General → Interface language. The choice applies at next launch. Speech recognition has a separate language setting.

With Raixis hands-free voice enabled, press Shift + Command + Space to open Agent Island and wait for **Listening**. In clip mode, audio goes to Raixis after a pause. You can ask follow-up questions or interrupt a reply without pressing Send. For an accepted task it uses a fresh frame and app text. To keep audio on-device, enable a local speech model (SenseVoice / Qwen3-ASR) or local Whisper server in Settings → Voice (this keeps hands-free voice off). Spoken replies use the system voice. For a single question, hold Control + Space and release to send.

Voice recognition does not identify the speaker. On macOS, Stop cancels the current task and keeps hands-free voice on. Use Stop Listening or Freeze Listening to turn off the mic. Press Esc twice to stop both.

**Linked displays on macOS.** Open Settings → Privacy → Linked displays. Choose one input display and optional read-only views. Mirrors share a single capture. Try “Compare the totals on screen 1 and screen 2.” Review the selection after a layout change. [Sharing and verification](docs/linked-displays.md)

**Raixis real-time voice and video on macOS.** For eligible accounts, after you confirm sharing, local speech detection connects to Raixis. Raixis forwards the selected view and audio to Doubao, including up to half a second of preceding audio. Calls are billed by duration. After work and replies finish, StarDive tries to disconnect after about five quiet seconds while keeping the desktop session open. Click the snowflake to freeze listening and stop streaming immediately.

## Playing 2048 on a Mac

Open [2048 Classic](https://classic.play2048.co/) in a single browser window. Dismiss dialogs and keep the address, scores and full board visible. Choose private app sharing and Background mode, select the browser, focus the board and say or type **“Win 2048”**. Raixis classifies the request once. StarDive chooses moves locally and verifies the result of each arrow key. The default limit is 20 minutes and 1,300 moves. You can stop at any time by pressing Esc twice. A win is not guaranteed.

## Other platforms and integrations

- The [Linux x86_64 CLI](clients/README.md) ships as an AppImage with X11, Wayland and AT-SPI support. Both the Linux and Windows CLIs accept `--fake` to use synthetic backends.
- To run the local MCP server from source, use `make venv`, sign in once with `.venv/bin/stardive login`, and run `.venv/bin/stardive mcp`. There are 11 tools. Existing `freefall_*` identifiers are retained. While signed out only `freefall_status` can be called; all operational tools require a signed-in Raixis account and consume Raixis credits. Check the session with `freefall_status` before requesting a frame, then pair `freefall_run_task` with `freefall_wait_task`. See [client setups](MCP-CLIENTS.md).
- To build and verify a self-contained macOS image on Apple silicon, use `make dmg` then `make dmg-check`. Without a developer certificate and notarization, macOS may prevent launch. Check the origin and checksum before installing.

## Upgrading and attribution

StarDive was formerly named SeedDive. On macOS, the app identifier and Keychain service are `com.starixs.StarDive`. Configure permissions and credentials for this app. Prior SeedDive or Freefall keys, history and approvals are left in their original locations. Close any service using the same port. The shared input lock prevents two versions from controlling the desktop concurrently.

The [base branch](https://github.com/starixs/StarDive/tree/base) preserves the pre-redesign source based on [Freefall v0.3.0](https://github.com/walidboulanouar/freefall/releases/tag/v0.3.0), six subsequent mainline commits and selected contributions. Consult the [integration ledger](docs/base/upstream.md) for pinned sources and author credits. The [original benchmarks](BENCHMARKS.md) and [earlier album demonstration](docs/seeddive/DEMO.md) describe their own builds.

This is an independent community project. Starixs additions are subject to [PolyForm Noncommercial 1.0.0](LICENSE) where applicable. Existing [MIT grants](LICENSES/Freefall-MIT.txt) remain in force. See [NOTICE](NOTICE.md).
