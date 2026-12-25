<h1 align="center"><img src="assets/stardive-og.jpg" width="100%" alt="StarDive · Mandarin voice control for Mac and Windows"></h1>

<p align="center"><strong>Control your Mac or Windows PC in Mandarin.</strong> Ask for a pointer, preview the steps, or let StarDive click and type.</p>
<p align="center"><a href="README.md">中文</a> · <a href="https://www.starixs.com/downloads/stardive/en">Download</a> · <a href="#community">Community</a> · <a href="#contribute">Contribute</a> · <a href="MCP-CLIENTS.md">MCP clients</a> · <a href="docs/design/README.md">Design</a> · <a href="NOTICE.md">License and credits</a></p>

<p align="center"><img width="348" src="assets/stardive-island-en.png" alt="Agent Island on macOS listening, with a Stop button"></p>

[Starixs](https://github.com/starixs/StarDive) built **StarDive** on [Freefall](https://github.com/walidboulanouar/freefall) and optimized it for Mandarin voice control on macOS and Windows. Speak or type a request to find a button, preview the steps or authorize a click or keystroke.

> **Editions and sign-in**
> - **Source-built open edition**: supports all sign-in and model options — your own API keys (all built-in cloud providers with optional custom Base URLs), local models, any custom OpenAI-compatible endpoint (API key optional), and **optional Raixis sign-in**.
> - **Official release**: uses Raixis account sign-in billed in credits, routing screen interpretation and planning to ByteDance’s Doubao Seed 2.2 Turbo (with Alibaba’s Qwen3-ASR available for on-device speech transcription).
>
> **License and history**: the full commit history and [MIT license](LICENSES/Freefall-MIT.txt) of upstream [Freefall](https://github.com/walidboulanouar/freefall) are preserved in full; StarDive additions and modifications by Starixs are licensed under the [PolyForm Noncommercial License 1.0.0](LICENSE). See [License and credits](NOTICE.md).

<a id="contribute"></a>

## An invitation to developers

We started by [contributing to Freefall’s Doubao integration](https://github.com/walidboulanouar/freefall/pull/396). We launched StarDive to help models developed in China understand spoken Mandarin, interpret what’s on screen and carry out everyday tasks with the user’s permission.

At Starixs, we make four commitments to everyone who contributes.

1. **All StarDive source code will always be public.**
2. We’ll dedicate people and resources to maintaining, updating and improving StarDive for the long term.
3. We’ll review every pull request, give timely feedback and merge valuable improvements.
4. We’ll keep integrating models developed in China and make speech recognition, screen understanding and desktop actions more reliable.

We’ll also share our techniques, algorithms and engineering experience with all developers and offer technical support.

Got stuck during setup? Clarifying that step makes a great first pull request. You could also add an offline test for a command StarDive often mishears, integrate a model you use, or join our upcoming **Intel Mac (macOS 14+) adaptation plan**.

**We believe good technology should serve society.** Come build StarDive with us!

[Read the contributing guide](CONTRIBUTING.md) · [Pick an issue](https://github.com/starixs/StarDive/issues) · **[Open a pull request](https://github.com/starixs/StarDive/compare)**

<a id="install"></a>

## Download and get started

**Official releases** use Raixis account sign-in and credits. **Source builds** default to “API key / Local model / Custom” and support all built-in cloud providers with custom model IDs and optional custom Base URLs, local servers (Ollama / LM Studio / llama-server / vLLM), and any OpenAI-compatible endpoint (API key optional); **Raixis sign-in is optional**. See [Mac setup](DOUBAO.zh-CN.md) and [Windows desktop guide](clients/windows-app/README.md).

| Platform | Download | Raixis sign-in |
|---|---|---|
| macOS 14 or later, Apple silicon | [Download for Mac (DMG)](https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/StarDive-macOS.dmg) | Sign in with a Raixis account. Usage is billed in credits. Allow screen recording, Accessibility and microphone access as needed. |
| Windows 10 or 11, x64 | [Windows desktop app (EXE)](https://www.starixs.com/downloads/stardive/en) | The [desktop build from main](clients/windows-app/README.md) supports Raixis. Check the version before downloading. The older 0.0.6 installer lacks Raixis sign-in. |

> **macOS compatibility notice & adaptation plan**
> - **Current support**: StarDive for Mac currently supports **macOS 14 or later on Apple silicon (M-series) only**. Earlier macOS versions and Intel-based Macs are not supported yet.
> - **Upcoming adaptation plan**: We plan to start working on **Intel Mac (macOS 14+)** support next month (starting January 2027).
> - **Join the adaptation plan**: If you have an Intel Mac or experience with macOS `x86_64` builds, packaging, or compatibility testing, we warmly invite you to join our adaptation plan via [GitHub Issues](https://github.com/starixs/StarDive/issues) or [Pull Requests](https://github.com/starixs/StarDive/compare).

On Mac, open the DMG, drag **StarDive** to Applications and open it there. You can bring the running app back from the Dock or the menu bar. In StarDive 0.0.22 for Mac, press Esc twice within one second to stop the task and end voice transmission.

Share one app without sensitive content. In Guide, ask **“搜索框在哪儿？指给我看。”** (“Where’s the search box? Point it out.”) Switch to Dry run and ask it to type “apple” and search. Both modes can send real screen data to the model. Neither clicks or types.

**Press Esc twice to stop the task and voice transmission.** In hands-free mode on Mac, Stop Task keeps the mic on. Choose Stop Listening to end voice transmission. If you started a local recording in the open-source Mac app, click the red menu bar timer to end it. Stopping cannot undo actions already sent. On Windows, an elevated window may block the shortcut, so use Stop in the floating panel. [Privacy and safety](SECURITY.md)

<a id="community"></a>

## 💬 Community and feedback

Running into trouble with StarDive? Join the StarDive QQ group to share tips, report issues, and suggest features.

Scan the QR code below with QQ to join the group.

<p align="center"><img width="280" src="assets/stardive-qq-group.jpg" alt="StarDive QQ group QR code"></p>

You are also welcome to submit bug reports and feature requests on [GitHub Issues](https://github.com/starixs/StarDive/issues).

## Work by voice or text

| Mode | What happens |
|---|---|
| Guide | Get an explanation, pointer or annotation. You click. |
| Dry run | Preview the plan without posting input. |
| Background | Use controls in the selected app, subject to its Accessibility support. |
| Drive | Use real mouse and keyboard input after separately allowing and selecting Drive. Move the pointer to take over. |

## Get started on Windows

1. **Choose a model.** Make sure WebView2 is installed. Open 模型与语音 and sign in to Raixis for an official release. [Build from source](clients/windows-app/README.md) to use local/remote Ollama, any custom OpenAI-compatible endpoint (API key optional), or your own API key for Ark, DeepSeek, Qwen, OpenAI, Anthropic, Gemini, or OpenRouter (all with custom model IDs and optional custom Base URLs); Raixis sign-in is optional.
2. **Choose what to share.** Select one visible app under 隐私与安全. Check the recipient and sharing scope, then try Guide or Dry run.
3. **Speak a command.** Click the microphone to record, click again to finish, then review the transcript and press Enter. With Ollama or your own key, use local transcription for single recordings or type your request. Continuous speech requires Raixis and works in Guide, Dry run and Drive.

The [older 0.0.6 release](windows-ui/README.md) has different settings. The [command-line installer (MSI)](clients/windows/README.md) has no voice panel.

## Build and try the Mac app

Currently requires an Apple silicon Mac with macOS 14 or later (Intel Mac support on macOS 14+ is planned starting January 2027), along with Xcode or Command Line Tools and Python 3.12 or 3.13. From a new checkout, run

```sh
git clone https://github.com/starixs/StarDive.git
cd StarDive
make app-adhoc
open -g app/build/FixtureApp.app
make open
```

The build creates `app/build/StarDive.app`. The ad hoc signature can require new permissions on each rebuild. For recurring local builds, `make app` uses the stable-signing flow and can create a dedicated local signing keychain.

1. **Choose a model.** Source builds default to “API key / Local model”. Use your own API key (OpenAI, Anthropic, Gemini, OpenRouter, Ark, Qwen, DeepSeek — each with optional custom Base URL), any custom OpenAI-compatible endpoint (API key optional), a local model (Ollama / LM Studio / llama-server / vLLM), or a ChatGPT plan via Codex CLI. “Raixis account (optional)” is also available if you prefer credit-based sign-in.
2. **Share one app.** Choose FixtureApp, read the recipient list, then confirm. With full-screen sharing, the model may receive any visible window. Guide and Dry run can also use real screen data.
3. **Check permissions.** Grant screen recording, Accessibility and microphone access to StarDive as needed. Follow the macOS relaunch request if one appears.
4. **Find the search field.** In Guide, ask “Where is Search? Point to it.” Then try “Type apple and search” in Background. The test window should show `Results for apple`. Verify the result before retrying a task.

Choose System, 简体中文 or English in Settings → General → Interface language. The choice applies at next launch. Speech recognition has a separate language setting.

With Raixis hands-free voice enabled, press Shift + Command + Space to open Agent Island and wait for **Listening**. In clip mode, audio goes to Raixis after a pause. You can ask follow-up questions or interrupt a reply without pressing Send. For an accepted task it uses a fresh frame and app text. To keep audio on-device, enable a local speech model (SenseVoice / Qwen3-ASR) or local Whisper server in Settings → Voice (this keeps hands-free voice off). Spoken replies use the system voice. For a single question, hold Control + Space and release to send.

Voice recognition does not identify the speaker. On macOS, Stop cancels the current task and keeps hands-free voice on. Use Stop Listening or Freeze Listening to end transmission. Press Esc twice to stop both.

**Linked displays on macOS.** Open Settings → Privacy → Linked displays. Choose one input display and optional read-only views. Mirrors share a single capture. Try “Compare the totals on screen 1 and screen 2.” Review the selection after a layout change. [Sharing and verification](docs/linked-displays.md)

**Live voice with Raixis on macOS.** Open Account & Voice → Voice in the official app or Models & Voice → Voice in a self-built app. If you see Qwen Live, Raixis forwards your voice and shared view to Alibaba Cloud Qwen once you confirm sharing and start listening. You can interrupt a task to correct it. Replies appear in Agent Island. Available voice services depend on your account.

**Raixis live audio and video with Doubao on macOS.** For eligible accounts, after you confirm sharing, local speech detection connects to Raixis. Raixis forwards the selected view and audio to Doubao, including up to half a second of preceding audio. Calls are billed by duration. After work and replies finish, StarDive tries to disconnect after about five quiet seconds while keeping the desktop session open. Click the snowflake to freeze listening and stop streaming immediately.

## Playing 2048 on a Mac with Raixis

Open [2048 Classic](https://classic.play2048.co/) in a single browser window. Dismiss dialogs and keep the address, scores and full board visible. Choose private app sharing and Background mode, select the browser, focus the board and say or type **“Win 2048”**. Raixis classifies the request once. StarDive chooses moves locally and verifies the result of each arrow key. The default limit is 20 minutes and 1,300 moves. You can stop at any time by pressing Esc twice. A win is not guaranteed.

## Other platforms and integrations

- The [Linux x86_64 CLI](clients/README.md) ships as an AppImage with X11, Wayland and AT-SPI support. Both the Linux and Windows CLIs accept `--fake` to use synthetic backends.
- To run the local MCP server from source, use `make venv` and run `.venv/bin/stardive mcp`. For standalone use, set `FREEFALL_PROVIDER` to your local model or a service with your own API key. Run `.venv/bin/stardive login` if you choose Raixis. There are 11 tools. Existing `freefall_*` identifiers are retained. Official builds expose only `freefall_status` while signed out. Check the session with `freefall_status` before requesting a frame, then pair `freefall_run_task` with `freefall_wait_task`. See [client setups](MCP-CLIENTS.md).
- To build and verify a self-contained macOS image on Apple silicon, use `make dmg` then `make dmg-check`. Without a developer certificate and notarization, macOS may prevent launch. Check the origin and checksum before installing.

## Upgrading and attribution

The main branch contains StarDive 0.0.22. To keep using your own keys or local models, rebuild from source when updating.

StarDive was formerly named SeedDive. On macOS, the app identifier and Keychain service are `com.starixs.StarDive`. Configure permissions and credentials for this app. Prior SeedDive or Freefall keys, history and approvals are left in their original locations. Close any service using the same port. The shared input lock prevents two versions from controlling the desktop concurrently.

The [base branch](https://github.com/starixs/StarDive/tree/base) preserves the pre-redesign source based on [Freefall v0.3.0](https://github.com/walidboulanouar/freefall/releases/tag/v0.3.0), six subsequent mainline commits and selected contributions. Consult the [integration ledger](docs/base/upstream.md) for pinned sources and author credits. The [original benchmarks](BENCHMARKS.md) and [earlier album demonstration](docs/seeddive/DEMO.md) describe their own builds.

This is an independent community project. Starixs additions are subject to [PolyForm Noncommercial 1.0.0](LICENSE) where applicable. Existing [MIT grants](LICENSES/Freefall-MIT.txt) remain in force. See [NOTICE](NOTICE.md).

## Star History

<a href="https://www.star-history.com/?repos=starixs%2FStarDive&type=date&legend=top-left">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=starixs/StarDive&type=date&theme=dark&legend=top-left" />
   <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/svg?repos=starixs/StarDive&type=date&legend=top-left" />
   <img alt="Star History Chart" src="https://api.star-history.com/svg?repos=starixs/StarDive&type=date&legend=top-left" />
 </picture>
</a>
