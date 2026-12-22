<h1 align="center"><img src="assets/stardive-og.jpg" width="100%" alt="StarDive · Voice control for Mac"></h1>

<p align="center">Ask by voice or text. See the next step, decide who clicks, and take over whenever you need to.</p>
<p align="center"><a href="README.md">中文</a> · <a href="MCP-CLIENTS.md">MCP clients</a> · <a href="docs/design/README.md">Design</a> · <a href="NOTICE.md">License and credits</a></p>

<p align="center"><img width="348" src="assets/stardive-island-en.png" alt="Agent Island listening, with a Stop button"></p>

**StarDive 0.0.13** is a desktop assistant maintained by [Starixs](https://github.com/starixs/StarDive). Packaged desktop apps (macOS, Windows, Linux), the CLI, and the MCP server all use **Raixis account sign-in** and Raixis credits — no third-party API keys are required.

In Guide mode, wait for Agent Island to show **Listening**, then ask “Where’s the search box? Point it out.” StarDive marks it on the shared screen. You can interrupt the reply with a follow-up like “What about the filter button?”

## Playing 2048 on a Mac

Open [2048 Classic](https://classic.play2048.co/) in a single browser window. Dismiss dialogs and keep the address, scores and full board visible. Choose private app sharing and Background mode, select the browser, focus the board and say or type **“Win 2048”**. Raixis classifies the request once. StarDive chooses moves locally and verifies the result of each arrow key. The default limit is 20 minutes and 1,300 moves. You can stop at any time by pressing Esc twice. A win is not guaranteed.

## Start on a Mac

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

## Work by voice or text

| Mode | What happens |
|---|---|
| Guide | Get an explanation, pointer or annotation. You click. |
| Dry run | Preview the plan without posting input. |
| Background | Use controls in the selected app, subject to its Accessibility support. |
| Drive | Use real mouse and keyboard input after separately allowing and selecting Drive. Move the pointer to take over. |

With Raixis hands-free voice enabled, press Shift + Command + Space to open Agent Island and wait for **Listening**. Clips are sent to Raixis after a pause. You can ask follow-up questions or interrupt a reply without pressing Send. For an accepted task it uses a fresh frame and app text. To keep audio on-device, enable a local speech model (SenseVoice / Qwen3-ASR) or local Whisper server in Settings → Voice (this keeps hands-free voice off). Spoken replies use the system voice. For a single question, hold Control + Space and release to send.

Voice recognition does not identify the speaker. **Use Stop or press Esc twice to end the task and turn off the mic.** Stopping cannot undo actions already sent. Saying “stop” can interrupt a task while leaving hands-free voice available.

**Linked displays on macOS.** Open Settings → Privacy → Linked displays. Choose one input display and optional read-only views. Mirrors share a single capture. Try “Compare the totals on screen 1 and screen 2.” Review the selection after a layout change. [Sharing and verification](docs/linked-displays.md)

## Other platforms and integrations

- [Windows x64](clients/windows/README.md) ships a preview client and MSI build. The Start menu launcher defaults to a dry run. [Linux x86_64](clients/README.md) includes an AppImage build with X11, Wayland and AT-SPI support. Both clients accept `--fake` to use synthetic backends.
- To run the local MCP server from source, use `make venv`, sign in once with `.venv/bin/stardive login`, and run `.venv/bin/stardive mcp`. There are 11 tools. Existing `freefall_*` identifiers are retained. While signed out only `freefall_status` can be called; all operational tools require a signed-in Raixis account and consume Raixis credits. Check the session with `freefall_status` before requesting a frame, then pair `freefall_run_task` with `freefall_wait_task`. See [client setups](MCP-CLIENTS.md).
- To build and verify a self-contained macOS image on Apple silicon, use `make dmg` then `make dmg-check`. Without a developer certificate and notarization, macOS may prevent launch. Check the origin and checksum before installing.

## Upgrading and attribution

StarDive was formerly named SeedDive. The app identifier and Keychain service are `com.starixs.StarDive`. Configure permissions and credentials for this app. Prior SeedDive or Freefall keys, history and approvals are left in their original locations. Close any service using the same port. The shared input lock prevents two versions from controlling the desktop concurrently.

The [base branch](https://github.com/starixs/StarDive/tree/base) preserves the pre-redesign source based on [Freefall v0.3.0](https://github.com/walidboulanouar/freefall/releases/tag/v0.3.0), six subsequent mainline commits and selected contributions. Consult the [integration ledger](docs/base/upstream.md) for pinned sources and author credits. The [original benchmarks](BENCHMARKS.md) and [earlier album demonstration](docs/seeddive/DEMO.md) describe their own builds.

This is an independent community project. Starixs additions are subject to [PolyForm Noncommercial 1.0.0](LICENSE) where applicable. Existing [MIT grants](LICENSES/Freefall-MIT.txt) remain in force. See [NOTICE](NOTICE.md).
