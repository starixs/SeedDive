<h1 align="center"><img src="assets/stardive-mark.png" alt="" width="40" align="absmiddle"> StarDive</h1>

<p align="center">Ask by voice or text. See the next step, decide who clicks, and take over whenever you need to.</p>
<p align="center"><a href="README.md">中文</a> · <a href="MCP-CLIENTS.md">MCP clients</a> · <a href="docs/design/README.md">Design</a> · <a href="NOTICE.md">License and credits</a></p>

<p align="center"><picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/seeddive-desktop-en-dark.png">
  <img src="assets/seeddive-desktop-en-light.png" width="980" alt="StarDive showing a desktop command, scope, mode and progress using sample data.">
</picture></p>

**StarDive 0.0.10** is a desktop assistant maintained by [Starixs](https://github.com/starixs/StarDive). This source revision includes a bilingual macOS app and Windows and Linux command-line previews. The images show the earlier desktop interface with sample data. Agent Island now brings voice, commands and approvals together. Release packages and recordings from the 0.5.x series show the previous interface.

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

1. **Try an offline preview.** Choose “Use offline demo model” during setup to preview a plan without a model key.
2. **Choose Raixis Dive.** Open [Volcengine Ark](https://ark.volcengine.com/region:cn-beijing/apiKey) in the Beijing region. Save your own API key to the local Keychain and check access to `coze-2-2-turbo-261215`. This profile works without an OpenAI key. Other provider profiles have different requirements.
3. **Share one app.** Choose FixtureApp, read the recipient list, then confirm. With full-screen sharing, the model may receive any visible window. Guide and Dry run can also use real screen data.
4. **Check permissions.** Grant screen recording, Accessibility and microphone access to StarDive as needed. Follow the macOS relaunch request if one appears.
5. **Find the search field.** In Guide, ask “Where is Search? Point to it.” Then try “Type apple and search” in Background. The test window should show `Results for apple`. Verify the result before retrying a task.

Choose System, 简体中文 or English in Settings → General → Interface language. The choice applies at next launch. Speech recognition has a separate language setting.

## Work by voice or text

| Mode | What happens |
|---|---|
| Guide | Get an explanation, pointer or annotation. You click. |
| Dry run | Preview the plan without posting input. |
| Background | Use controls in the selected app, subject to its Accessibility support. |
| Drive | Use real mouse and keyboard input after separately allowing and selecting Drive. Move the pointer to take over. |

With Doubao Live enabled in Settings, press Shift + Command + Space to open Agent Island and wait for **Listening**. The Ark clips option sends a clip to Ark after a pause. You can ask follow-up questions or interrupt a reply without pressing Send. For an accepted task it uses a fresh frame and app text. A local speech model keeps hands-free voice off. Ark clips uses system speech for spoken replies. For a single question, hold Control + Space and release to send.

<p align="center"><img width="312" src="assets/stardive-island-en.png" alt="Agent Island listening, with a Stop button"></p>

For a sensitive step, read the action before approving it. On Doubao Live, only cards showing the voice prompt accept “allow once” or “reject”. The phrase must start after the card appears. Voice recognition does not identify the speaker. Live approvals time out after 30 seconds by default and decline on timeout. Hovering pauses the countdown. **Use Stop or press Esc twice to end the task and turn off the mic.** Stopping cannot undo actions already sent. Saying “stop” can interrupt a task while leaving hands-free voice available.

**Optional Doubao Live A/V on macOS** requires a separate Doubao Voice key with [Seed-Realtime](https://docs.volcengine.com/docs/doubao-voice/seedrealtime?lang=zh) access. Select it under Models & Voice. After confirmation, an active session continuously sends microphone audio and the selected view to Doubao Voice, even in silence. In Background and Drive modes the local service executes actions, including sending messages, without asking for approval at each step. If you enable Jev, StarDive may send interruption transcripts, target descriptions, control details or the shared view to TypeSafe. Click Stop or press Esc twice to end streaming.

**Linked displays in the macOS source build.** Open Settings → Privacy → Linked displays. Choose one input display and optional read-only views. Mirrors share a single capture. Try “Compare the totals on screen 1 and screen 2.” Review the selection after a layout change. [Sharing and verification](docs/linked-displays.md)

## Other platforms and integrations

- [Windows x64](clients/windows/README.md) ships a preview client and MSI build. The Start menu launcher defaults to a dry run. [Linux x86_64](clients/README.md) includes an AppImage build with X11, Wayland and AT-SPI support. Both clients accept `--fake` to use synthetic backends.
- To run the local MCP server from source, use `make venv` and `.venv/bin/stardive mcp`. There are 11 tools. Existing `freefall_*` identifiers are retained. Check the session with `freefall_status` before requesting a frame, then pair `freefall_run_task` with `freefall_wait_task`. See [client setups](MCP-CLIENTS.md).
- To build and verify a self-contained macOS image on Apple silicon, use `make dmg` then `make dmg-check`. Without a developer certificate and notarization, macOS may prevent launch. Check the origin and checksum before installing.

## Upgrading and attribution

StarDive was formerly named SeedDive. The app identifier and Keychain service are `com.starixs.StarDive`. Configure permissions and credentials for this app. Prior SeedDive or Freefall keys, history and approvals are left in their original locations. Close any service using the same port. The shared input lock prevents two versions from controlling the desktop concurrently.

The [base branch](https://github.com/starixs/StarDive/tree/base) preserves the pre-redesign source based on [Freefall v0.3.0](https://github.com/walidboulanouar/freefall/releases/tag/v0.3.0), six subsequent mainline commits and selected contributions. Consult the [integration ledger](docs/base/upstream.md) for pinned sources and author credits. The [original benchmarks](BENCHMARKS.md) and [earlier album demonstration](docs/seeddive/DEMO.md) describe their own builds.

This is an independent community project. Starixs additions are subject to [PolyForm Noncommercial 1.0.0](LICENSE) where applicable. Existing [MIT grants](LICENSES/Freefall-MIT.txt) remain in force. See [NOTICE](NOTICE.md).
