# StarDive for Windows (CLI and MSI)

For voice control with a Raixis account, see the
[Windows desktop app on main](../windows-app/README.md).

The Windows client: the shared Rust core (`../core`) plus real Windows
backends. One binary, `stardive-windows`, talks to the brain over the loopback
WebSocket like the macOS app does.

```
stardive-windows [--brain ws://127.0.0.1:8765/v1/session]
                 [--text "..." | --stay SECONDS] [--seconds N]
                 [--mode dry-run|background|guide] [--private APP]
stardive-windows --fake ...      # fake backends, any OS: nothing captured or touched
```

Dry-run is the default. Full screen is the default capture scope; `--private
APP` (the executable name, e.g. `notepad`) binds the session to the topmost
running instance of that app (pid plus process creation time). Background
mode needs `--private APP`: it only acts on the bound app, and a full-screen
session binds none. When a usable name is available, the Background planner
gets the bound app's file name as an untrusted hint, even when another window
is in front. The run log omits this hint.

The client prints what it shares before the first
frame, and Windows draws its yellow capture border around it while the run
lasts. `--private WindowsTerminal` is refused: its tabs can hold other
programs, so the agent could see or type into the wrong one. Start a shell in
a console window of its own (`conhost.exe powershell`) and name the shell.
A Store app is found by its own executable (`Notepad`, `CalculatorApp`), not by
ApplicationFrameHost, which draws every Store app's frame:
`--private ApplicationFrameHost` is refused for that reason. When no window
matches, the error lists the visible windows it considered (title, executable
file name, and why each did not count); titles can name your files, so edit
them before sharing that list.
Esc twice stops everything.

Background refuses explicit focus requests and disables automatic focus
before UI Automation pattern actions. If StarDive cannot verify that setting,
the session stops before running any actions. A control may still take focus
while handling a click.

In Background mode, if Windows reports that an element takes no text
before an insert starts, StarDive waits up to five seconds for a newer
frame and an updated or reconfirmed element list. If either is missing,
the task stops. Otherwise the planner can choose a different field on
its next turn. The client never automatically resends
the text. An error during the write still stops the task because some
text may already have reached the app.

For a connection check without screen capture, omit both `--text` and
`--stay`. A zero `--stay` duration is the same as omitting it.

A positive `--stay` duration keeps capture active even in dry-run. Use
`--fake` for synthetic frames. The client sends no task of its own, so an
external driver can use the session. The MCP tool `freefall_observe`
returns the newest frame and accessibility element table (`#N` ids).
`freefall_act` sends commands down the same socket. Frames refresh about
once a second. You cannot combine a positive `--stay` with `--text`.

Command results and replies go to stdout. The client exits 0 when a task
finishes, you stop it with Esc twice, a connection check succeeds, or the
stay duration runs out. It exits 1 on a timeout or failure, 2 for bad
arguments such as a blank `--text`, and 3 when another StarDive instance's
brain refuses the connection. Errors go to stderr. The Linux client
(`stardive-linux`) shares this runner.

If every build script fails on Windows with `LNK1104: cannot open file
...build_script_build-*.exe`, the checkout path is too long: files under
`clients\target` add about 130 characters, and the linker cannot open paths
over 260. Clone to a shorter path, or point Cargo at a short folder for the
session:

```powershell
$env:CARGO_TARGET_DIR = "C:\ft"
```

## What each part does

| Part | Windows API | Decisions (tested on any OS) |
|---|---|---|
| Process identity, window list | `OpenProcess` + `GetProcessTimes` (exited processes refused), `EnumWindows`, `IsWindowVisible`, `IsIconic`, `DWMWA_CLOAKED`, `DWMWA_EXTENDED_FRAME_BOUNDS` | `winlist.rs` |
| Capture, full screen | Windows.Graphics.Capture monitor item, D3D11 staging readback, WIC JPEG | `frame.rs` (crop, fit the longer edge to 1920) |
| Capture, Private mode | one capture item per top-level window of the target, composited on black; no window or a failed window capture means no frame; `Frame.owner` is the target | `frame.rs` (composite), `winlist.rs` (paint order) |
| Accessibility | `IUIAutomation`, `ElementFromHandleBuildCache` on the target's windows, one cache request (control view, subtree) | `uia.rs` (`to_ax`, rect mapping, re-locating an element) |
| Secure fields | `IsPassword` cached; the value is never in the cache request and is read afterwards for plain fields only, never for a password field or under one; a password field is never acted on by element | `uia.rs` (`reads_value`, `plan_act`) |
| Act, background | `InvokePattern`, `TogglePattern`, `SelectionItemPattern`, `ExpandCollapsePattern`, `ValuePattern.SetValue`; raw lines as messages posted to the target's own windows (`WindowFromPoint` checked against the target; keys go to the target thread's focus window, or, when Windows reports none because the app is in the background, its caret window, active window, then topmost window). The pointer never moves. Shortcuts with modifiers need drive mode. | `uia.rs` (`plan_act`), `background.rs`, `winlist.rs` (`first_window`) |
| Act, drive | `SendInput`, every record tagged `EVENT_TAG` in `dwExtraInfo`; typed text goes one character per call with a 15 ms pause at every length (one burst lost and repeated characters in Windows 11 Notepad, and squeezing long lines down to 6 ms still corrupted 2,000-character runs, public #939); the brain refuses a Drive `type` line over 1,000 characters (about 15 s) and tells the model to split it; before each character after the first, a user key or button press, a scroll, lost hooks, a held modifier or another window in front stops the line and lets go of held keys; refused while the user holds left or right Shift, Ctrl, Alt or Win (keys the agent holds itself are left out); in Private mode every point and press must be on the target's window and keys go out only while it is in front; punctuation through `VkKeyScanExW` on the foreground layout | `keys.rs` (`drive`, `pace_typing`, `modifier_guard`, `require_on_target`) |
| Held keys and buttons | what the agent holds (`hold control`, `hold mouse`) is tracked and let go of on Esc twice, takeover, `release all`, a `SendInput` that Windows cuts short (including a character left half typed) and exit; `computer.input.nack` lists what was released | core `plan::Held`, `Input::release_all`; `keys.rs` |
| Esc twice, takeover | `WH_KEYBOARD_LL` and `WH_MOUSE_LL` on their own thread, never swallowing input; the session polls them between brain messages and before every command; if the hook loop fails (`GetMessageW` returns -1) the session stops as if Esc was pressed twice | `hooks.rs`, core `safety.rs`, `session.rs` (`poll_user`) |

Esc twice stops the session in every mode. Takeover (user input interrupting
the agent) applies while commands run or the agent holds a key or button,
and not in background or guide mode, as in the macOS app: the rest of the
batch never runs and held keys are let go.

Esc twice may not reach StarDive while a window running as administrator
has focus: Windows does not pass input meant for an elevated window to a
non-elevated process's hooks. Click a normal window first, or close the
terminal running `stardive-windows`. The client says so before the first frame.

Drive mode needs a consent UI the headless binary does not have, so
`stardive-windows` refuses `--mode drive` today (TODO in
`clients/core/src/runner.rs`). The drive fixes above are tested with fakes on
any OS and, on the Windows runner, by `tests/e2e_windows.rs`; none has run on
a real desktop yet.

The session sends `platform: "windows"` in `session.create`, so the brain plans
ctrl shortcuts (`cmd` is the Windows key there), the safety gate confirms
Shift+Delete and checks other combos for risk, and typed text goes through
the Windows shell deny rules.

Coordinates: the client is per-monitor DPI aware (v2), so global points are
physical pixels and every display reports scale 1. Full-screen capture uses
the primary monitor (display 1). At startup, `--private APP` picks the monitor
showing the largest part of the app's topmost visible window. It stays on
that monitor for the session. If you move the app to another monitor, start
a new session there. If the selected display moves, changes size or disappears
during a capture, StarDive stops before sending that frame. Retry the task
after the display layout settles.

A `window item` error means Windows could not create a capture item for
one of the target's windows. The number counts the windows selected for
that frame from back to front. Overlapping regions count once per window.
`foreground just after failure` reports whether that exact window was in
front when checked immediately afterward (`yes`, `no` or `unknown`).
Focus can change between the failure and the check.
With `--text`, an `initial capture` error means the request was never sent.
A `capture refresh` error means it was sent. Check the app before retrying.
With `--stay`, the client labels both stages separately and sends no task text of its own.

## Tests

```
make test-windows      # every decision above, on any OS
make check-windows     # the real backends type-check for x86_64-pc-windows-msvc, warnings denied
make test-clients      # plus the real brain: tests/brain_platform.rs checks ctrl is planned for this client
```

`tests/e2e_windows.rs` runs on a real Windows desktop only (the
`windows-latest` CI job sets `FREEFALL_WINDOWS_E2E=1`): it starts the brain
with a scripted fake model and the fixture app (`src/bin/fixture.rs`: a Name
field, a Password field holding a known secret, a button), binds to the
fixture in Private mode, types into the field and presses the button through
UI Automation, and checks that the fixture saw the press, the secret never
appeared in any tree, every read and frame was the fixture's, a full-screen
frame is a JPEG of the primary display, and the hooks turn the user's Esc
twice into a stop while ignoring the agent's own tagged Esc.

## Windows CI coverage

The [CI workflow](../../.github/workflows/ci.yml) runs Clippy and the Rust
client tests on a Windows runner, then the desktop end-to-end tests against
the fixture app: capture, UI Automation and the hooks. The separate `msi` job
builds the installer, then installs, checks and removes it.

Try the release on your own setup and report differences, especially for
particular apps, Windows versions and display configurations.

## Packaging

`packaging/build-msi.ps1` builds `StarDive-<version>-x64.msi` (WiX 5, pinned):
the release client in `bin\` (added to PATH), the python.org Windows
embeddable Python in `brain\python\` (version and SHA-256 pinned in the
script), the brain and its dependencies next to it, `stardive-brain.cmd`
to start it on loopback, and `stardive.cmd`, the Start menu entry. Only
`bin\` goes on PATH, so `bin\stardive-brain.cmd` runs the brain launcher one
folder up: `stardive-brain.cmd` (arguments pass through, e.g. `--port 8799`)
and `stardive-windows` both work by name in a new terminal (public #1105).

- **Start menu or terminal.** Open `stardive.cmd` without arguments for the
  task prompt. With arguments it exits with code 2 before checking the
  connection. In a new terminal, run `stardive-windows.exe --help` for client
  options or `stardive-brain.cmd --help` for server options. The client's
  `--fake` option simulates the desktop only. It does not select a model.
  `run` and `doctor` are Python CLI commands.

- **Started by hand.** `stardive-windows` run from a terminal, without
  `--fake`, starts the bundled brain itself when nothing listens at `--brain`
  (public #1213: it used to stop at "connection refused"). It finds the brain
  one folder above its own `bin\` (`brain\python\python.exe`), runs it the
  way `stardive-brain.cmd` does on the `--brain` port, waits up to a minute
  for it to listen, prints its notes and stops it when the run ends.
  The brain also exits when the client's pipe to it closes.
  If the brain exits before it listens, never listens, or dies
  during the run, the error ends with the brain's own output, one `brain:`
  line each. `--fake` never starts one (it is the Start menu entry's check),
  and a client outside an install adds how to start a brain to "cannot reach
  the brain".

  When starting a brain by hand, pass its printed WebSocket URL to
  `--brain`. For example, to check an IPv6 loopback connection on a free
  port, run `stardive-brain.cmd --host ::1 --port 8799` (from source,
  `stardive serve --host ::1 --port 8799`). In a second terminal run
  `stardive-windows --fake --brain ws://[::1]:8799/v1/session`. The brackets
  belong only in the URL. Passing just `--port` leaves the brain on IPv4.

- **The brain proves it is ours.** A brain the client or the Start menu entry
  starts gets a fresh 32-byte owner token in `FREEFALL_OWNER_TOKEN` (the
  entry makes it with the bundled Python). Every client run sends a fresh
  nonce and HMAC-SHA256(token, "freefall owner app\n" + nonce) in
  `session.create` and needs HMAC-SHA256(token, "freefall owner brain\n" +
  nonce) back in `session.created`: the Mac app's handshake. Until then the
  client acts on nothing the brain sends (no command, element table or
  confirmation reply), and without it the run stops with "brain not
  verified" before any frame. The token never crosses the socket. If another
  program (not a StarDive brain) holds the asked port, the client starts its
  brain on the next free one, up to 10 ports on. A brain started by hand
  (`stardive-brain.cmd`, no token) is used as it is, and the run prints
  "brain not verified: this launch did not start the brain".

- **A second launch.** A brain started with a token serves only the
  StarDive that started it. A second Start menu launch, or
  `stardive-windows` in a terminal, while that brain runs is refused by
  it: the client says "another StarDive is running ... Close that StarDive
  first (on Windows, the "StarDive brain" window on the taskbar)" and exits
  3, and the Start menu entry prints "StarDive is already running" at once
  instead of waiting a minute for a second brain that cannot get the port.
  If the first launch's brain window was closed, `stardive-windows` starts
  its own brain with a fresh token.

- **Choose a model.** Self-built MSIs can use a local Ollama model or a provider key through
  `FREEFALL_PROVIDER` and the matching key environment variable. The official MSI requires Raixis sign-in. The MSI puts only the Windows client and the
  brain launcher on PATH. `stardive-brain.cmd` always runs `serve`. To sign
  in to Raixis, open Command Prompt in the installation folder shown by the
  installer and run this command. Then start StarDive again.

  ```cmd
  .\brain\python\python.exe -I -B -m freefall.cli login
  ```

  The client and Start menu entry start the brain with `--only-named-hosted`.
  With the default settings, the safety checker runs locally and push to
  talk stays off. Review the listed services before sharing your screen,
  text or audio.
  Running `stardive-brain.cmd` by hand does not add this flag.

- **What a user sees.** The installer shows the license, its progress and a
  last page that says where StarDive was installed and that it is in the
  Start menu (WiX's UI extension, pinned to the WiX version). The Start menu
  entry "StarDive" (all users) runs `stardive.cmd`. It first says that the
  launcher previews each task in Dry run mode and does not
  click or type yet. It starts the brain in its own minimized window through
  `stardive-brain.cmd`, unless a brain already answers. It waits up to a
  minute for the connection check to pass (`stardive-windows --fake` with no
  task: fake backends, so the check installs no input hooks and captures no
  screen), then asks for tasks and runs each one with `stardive-windows` in
  dry-run. `cmd.exe` runs both launchers, so no new program ships for them;
  the build writes them with CRLF line ends. Apps and features lists StarDive
  with links to the project and its issues, and removes it.
- **Package check.** Before installing anything, the `msi` CI job and the
  release job run `scripts/ci/check_msi.py tables` on the built MSI. It reads
  the MSI's own database and fails unless it ships `stardive.cmd`, both
  `stardive-brain.cmd` copies, the client, the brain's `python.exe` and
  `LICENSE.txt`, the Start menu entry running `stardive.cmd`, the PATH entry,
  the setup pages and the upgrade code. The v0.2.0 MSI had no launchers, no
  Start menu entry and no setup pages (public #1440, #1462). The same script
  runs locally with msitools: `python3 scripts/ci/check_msi.py tables <msi>`.
- **No Visual C++ runtime needed.** The client links the C runtime in
  (`+crt-static`): a clean Windows has no Visual C++ runtime, and the
  v0.2.0 client needed `VCRUNTIME140.dll`. The CI runners have that runtime,
  so the build checks the client's imports (`check_msi.py imports`) instead.
- **Install check.** The `msi` CI job and the release job run
  `packaging/check-msi.ps1` on the runner after the build. It installs the
  MSI silently and checks the Apps and features entry (name, version,
  publisher, uninstall command), the Start menu entry and its target, the
  installed files, that the installed brain imports, and, with the PATH a
  new terminal gets, that `stardive-brain.cmd` and `stardive-windows` are
  found by name and the brain starts by name. Then it uninstalls
  and checks that the entry, the Start menu entry and the folder are gone.

- **Signed Python.** Windows Smart App Control, which runs only signed or
  reputable code, blocked the unsigned `_asyncio.pyd` and `_overlapped.pyd` of
  the earlier standalone CPython, so the brain could not start (public #810).
  python.org's embeddable Python is signed, and the build fails unless every
  `.exe`, `.dll` and `.pyd` in it has a valid signature from an exact,
  expected signer, matched by certificate thumbprint and common name: the
  Python Software Foundation for everything except `vcruntime140.dll` and
  `vcruntime140_1.dll`, which are Microsoft's: their own signature ("Microsoft
  Windows Software Compatibility Publisher"), or the Windows system catalog's
  ("Microsoft Windows"), which Windows can report instead because it ships the
  same DLLs. The SHA-256 pin on the archive fixes the files themselves. A
  failed check lists every file that did not match.
- **Hash-locked dependencies,** as the macOS DMG does: every dependency is an
  exact pin in `pyproject.toml` (with `pywin32`, mcp's Windows-only
  dependency, under a `sys_platform == 'win32'` marker), installed from
  `scripts/brain-lock-windows.txt` (`python3 scripts/dmg_brain.py lock`
  regenerates it with `uv pip compile --python-platform x86_64-pc-windows-msvc
  --generate-hashes`) with `--require-hashes --no-deps`, wheels only, from
  PyPI only, with `PIP_CONFIG_FILE` set to the null device and no `PIP_*`
  variable from the build machine. The build fails if the lock and the pins
  differ or if pip installed anything that is not an exact pin. The embeddable
  Python has no pip, so a host Python of the same minor version installs into
  its `Lib\site-packages` through a throwaway build venv, and the brain itself
  is built offline (`--no-build-isolation --no-index`) with the locked
  setuptools.
- **Only what the brain runs,** as the macOS DMG does (`PRUNE_SITE` in
  `scripts/dmg_brain.py`). setuptools is left out after the build: its
  unsigned launchers would ship, and its `distutils-precedence.pth` would run
  at every brain start. Of pywin32 only what mcp imports stays: `pywintypes`,
  `win32api`, `win32con` and `win32job` (with `_win32sysloader` and the
  pywintypes DLL). Pythonwin, COM, ISAPI, the service host, the demos, tests,
  headers and the other extension modules are left out. The build, and the
  install check on the installed copy, import these modules and fail if they
  do not load.
- **Still unsigned:** the client and the compiled parts of some dependency
  wheels (cffi, cryptography, msgpack, pillow, pydantic-core, pywin32,
  rpds-py, websockets). The build prints them; Smart App Control judges those
  by reputation.
- **Isolated brain:** `stardive-brain.cmd` runs `python.exe -I -B`, so user
  site-packages, `PYTHONPATH` and `PYTHONUSERBASE` cannot load code into it.
- **No build-machine paths:** the client is built with `--remap-path-prefix`
  for the checkout and the cargo home, pip installs with `--no-compile`,
  `direct_url.json` and the console-script launchers are removed, byte-code is
  compiled once with
  `python -B -m compileall -f -s <stage> -p brain\python --invalidation-mode unchecked-hash`,
  and the build fails if any staged file still names the checkout, the stage
  folder or the cargo home.

It builds a file; it does not sign, upload or publish. The `msi` CI job runs it
on every pull request, with Python 3.13 as the host.

```
pwsh clients/windows/packaging/build-msi.ps1 -HostPython python
```
