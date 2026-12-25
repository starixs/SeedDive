# StarDive command-line clients for Windows and Linux

For voice control on Windows, see the [desktop app on main](windows-app/README.md).

Rust workspace: `core` (shared, OS-neutral), `windows`, `linux`. The macOS app is the Swift package in `app/`. Cargo package names keep the upstream prefix. Built executables use the StarDive name.

```
make test-clients       # every Rust test, plus end-to-end runs against the real brain with the fake model
make test-windows       # Windows crate only
make check-windows      # type-check the real Windows backends from any OS (needs the msvc target in rustup)
make test-linux         # Linux crate only
make check-linux        # type-check the Linux backends for x86_64 Linux from any OS (rustup target)
make e2e-linux          # Linux only: real backends against Xvfb, at-spi2-core and GTK windows
make appimage-linux     # Linux x86_64 or aarch64, native AppImage with the bundled brain
make build-clients      # release binaries
```

The Windows client's real backends, its fixture app, end-to-end test and MSI
packaging: `windows/README.md`.

Every test runs on any OS: the OS seams (`core/src/backend.rs`: capture,
accessibility, input, process identity) have fakes (`core/src/fakes.rs`) that
never capture the real screen or touch the real pointer or keyboard. The
end-to-end tests start the brain with the scripted fake model
(`scripts/fake_brain.py`, loopback only, no key) when `FREEFALL_PYTHON` points
at a Python with the brain installed; `make test-clients` sets it.

Try a client against a local brain, with the fakes:

```
cargo run --manifest-path clients/Cargo.toml -p freefall-linux -- --fake --text "find the search button"
```

Modes: `drive` (the default; foreground input) and `background` (needs `--private`: it acts only on the bound app). Use `--fake` for simulated capture/input without touching the real desktop.

Both clients accept up to 256 Unicode characters for `--private`, the
limit for `target_app` in `session.create`. A longer value fails before
the client connects. The client never shortens the target name.

With `--text`, the Windows and Linux clients wait up to 30 seconds for the
task by default. A local vision model can take longer to read the first
frame. Set `--seconds 120` on the client to allow two minutes for the task.
This is separate from the brain's model request timeout. A client timeout
does not tell you which actions already ran. Check before repeating a task.

## Linux client

Linux Background mode acts on accessibility elements. If the first
captured frame has no usable elements, the client says so. The capture
succeeded, and controls can still appear in later frames.

Background typing requires both AT-SPI EditableText and Text. The client marks
fields missing either interface with (no type #N). Other supported actions
remain available. The client sends the UTF-8 byte length to InsertText and
checks the resulting character count and inserted range. If a field clips or
reformats the text, or verification fails, check its contents before trying
again. The client never retries the edit with global keystrokes.

```
stardive-linux [--brain URL] [--text TEXT | --stay SECONDS]
               [--mode drive|background] [--private NAME|pid:N] [--max-width N]
```

Screenshots are scaled down by a whole factor to at most 1920 px wide.
`--max-width N` (320 to 7680) sets another cap. A vision model on this
computer (Ollama, LM Studio, vLLM) can take over a minute to read a 1920 px
screenshot on a small GPU or the CPU; `--max-width 1280` sends 960 px on a
1920-wide screen and answers much sooner (public #1225). The brain gives a
model server on this computer up to 300 s per read, and a timeout with one
names this flag.

`--stay SECONDS` keeps the session open for an MCP driver
(`freefall_observe`/`freefall_act`). A positive duration starts screen
capture unless you use `--fake`. See the Windows
client's README for details. Both binaries share the runner.

| Part | X11 | Wayland |
|---|---|---|
| Full screen (default) | root window, RandR monitors | ScreenCast portal, monitor source, PipeWire (`pipewire` feature) |
| Private mode (fail closed) | the target's own window pixmaps (Composite) on a black frame; windows by `_NET_WM_PID` plus /proc start time; a window shows only after Damage reports the app redrew all of it since its pixmap was made (first redirect, map, resize) | ScreenCast portal, window source (the compositor streams that one window) |
| Accessibility (Private mode only) | AT-SPI over zbus, only connections whose pid (and start time) is the target, checked again for every bus name met while walking; password text never read; full-screen runs never touch AT-SPI | same |
| Background mode | AT-SPI Action (a press-like action only, never "action 0"), EditableText, Component.GrabFocus; pointer and keyboard untouched; coordinate input refused | same |
| Drive mode | XTest (refused while the user holds a modifier) | RemoteDesktop portal |
| Esc twice | XInput2 raw events; XTest input is tagged as the agent's | GlobalShortcuts portal stop shortcut (default Super+Esc), stops everything at once; counts only when the compositor reports the keys it bound. [GNOME 46 option](#optional-stop-shortcut-on-gnome-shell-46) |

Active sessions need a working stop monitor: without one (no XInput2, or a
stop shortcut the compositor did not bind) the client refuses to start live input.
If the Wayland stop shortcut is removed or loses its keys, the shortcut
session closes, or the portal restarts, the monitor stops the run. Rebinding
the shortcut to another key combination keeps the session alive.
Portal calls time out (10 s for a call, 120 s for a dialog answer).
On Wayland, StarDive requests an embedded cursor only when the portal
reports support for it. Cancelling source selection ends the request.
After the Wayland portal opens the stream, StarDive waits up to 5 seconds
for the first usable PipeWire frame. If the portal omits the stream size
or reports an empty size, StarDive uses the frame dimensions.
The capture links only to the portal's own stream: by its `pipewire-serial`
(ScreenCast v6), or, from an older portal, by the node id that session
returned, and only when the portal's PipeWire remote lists that node. If it
does not, capture is refused; it never falls back to another node, such as
a camera.
Frames come as 32-bit RGB in shared memory or, for compositors that share
only DMA-BUFs and require a modifier (niri), as linear DMA-BUFs, which the
CPU reads directly. Tiled DMA-BUF layouts are not offered. If the compositor
and StarDive find no format in common, PipeWire's error ("no more input
formats") stops capture at once instead of after the 5 seconds.

`--private NAME` matches /proc comm, the executable name, X11 WM_CLASS or the
AT-SPI application name; two running instances are refused (use `pid:N`).
The client sends `platform: "linux"` in session.create (the core derives it
from the client name).

What has run where:

- macOS: every pure part (pixels and JPEG, window ownership, paint tracking,
  the AT-SPI walk over a scripted bus, key maps, XInput2 mapping, portal
  parsing, target resolution, the stop-monitor rule) is unit-tested;
  `make check-linux` type-checks and clippy-checks all Linux code except the
  `pipewire` module.
- Real Linux (Ubuntu 24.04, Xvfb, throwaway machine): `scripts/e2e.sh`
  passes, and `pw.rs` type-checks against libpipewire. The Wayland portals
  at runtime have not run; the AppImage script has run there (see the PR).
- Wayland Private mode: the portal does not say which process owns the
  window the user picked, so the binding is the user's pick in the dialog.

### Optional stop shortcut on GNOME Shell 46

On GNOME 46 Wayland systems without a working GlobalShortcuts portal, the
Linux client can use **Ctrl+Super+Escape** for Background mode. This requires
the bundled local extension and an explicit choice for each invocation.
The extension runs inside GNOME Shell. Review the files in
`clients/linux/gnome/stop-stardive@local` before installing them.
Use the extension from the same checkout as the client. An incompatible
D-Bus interface prevents the client from starting Background mode.

From the repository root, run the following commands as your desktop user.

```sh
extension_id=stop-stardive@local
gnome-extensions pack "clients/linux/gnome/${extension_id}"
gnome-extensions install "./${extension_id}.shell-extension.zip"
```

Sign out and back in to let Shell discover the extension. Enable it and
test the key combination without starting a capture or a brain session.

```sh
gnome-extensions enable stop-stardive@local
cargo run --locked --manifest-path clients/Cargo.toml -p freefall-linux --example check_gnome_stop
```

Press **Ctrl+Super+Escape** within 15 seconds of the prompt. Only a key
press passes this check. After the check succeeds, use a PipeWire build
and replace `NAME` and `TASK` with your application and instruction.

```sh
STARDIVE_GNOME_STOP=1 stardive-linux --mode background --private NAME --text TASK
```

Screen sharing still requires the portal and the normal consent flow.
The extension reserves the shortcut for one session at a time and releases
it on exit. A failed binding prevents Background mode from starting.
Pressing the shortcut, disabling the extension or losing the connection
stops the session. The default portal path never switches to the extension
after a cancellation or failure. To remove the extension, run
`gnome-extensions disable stop-stardive@local` followed by
`gnome-extensions uninstall stop-stardive@local`.

### Building a Linux AppImage

Run `make appimage-linux` on a Linux x86_64 or ARM64 (`aarch64`) host
with a native Rust toolchain. Use the version in [CONTRIBUTING.md](../CONTRIBUTING.md).
On Ubuntu, install `build-essential pkg-config libpipewire-0.3-dev clang curl file`.
The release workflow and Linux installer still target x86_64.

After the build, check both entry points offline. These commands print the
client and brain help without signing in, starting a server or sharing a
screen. The client still needs the host's PipeWire library.

```sh
image=".scratch/appimage/StarDive-$(uname -m).AppImage"
"$image" --appimage-extract-and-run --help
"$image" --appimage-extract-and-run brain --help
```

`--fake` simulates the desktop. Self-built AppImages and MSIs accept a local
model or provider key without a Raixis login. For example, set
`FREEFALL_PROVIDER=ollama:qwen3-vl:4b-instruct` after starting Ollama and
loading that model. Official packages require a Raixis login. The release
workflow builds all installers with `STARDIVE_EDITION=official`.

The AppImage script remaps build paths in the binary (`--remap-path-prefix`),
drops pip's `direct_url.json`, and fails if the home or repo path appears in
the client, the brain or its metadata.

Hosted services (public #1250): the brain the AppImage or the Windows client
starts by itself keeps the shell's keys but runs with `serve
--only-named-hosted`, so the safety check and speech-to-text use a hosted
model only when you named one (`decider` / `stt` in the config file,
`FREEFALL_DECIDER` / `FREEFALL_STT`, `--decider` / `--stt`). Both
clients print at the start of every run which hosted services the brain sends
the screen, text or audio to, from its `session.created`; a job an older brain
does not report is printed as "an unknown service". `StarDive.AppImage brain`
and `stardive-brain.cmd` run by hand do not add the flag.

For a connection check, omit both `--text` and `--stay`. The client prints
"connected, no screen sent" and exits without opening a capture backend.
`--stay 0` has the same effect as omitting `--stay`.

With `--text` or a positive `--stay` duration, a real run names the hosted
services and any remote brain before sending the first frame. On Wayland,
the screen or window picker and the stop shortcut dialog can appear before
the terminal prompt. Remembering the recipients does not save a screen or
window selection.

The client asks you to press Enter unless you already accepted these
recipients or passed `--yes`. If it needs to ask and has no terminal, it
sends no frame. After acceptance it prints what is shared and how to stop.
Acceptance is kept per recipient in `~/.stardive/client-consent.json`
(`%USERPROFILE%\.stardive` on Windows), and a run that names a service not
accepted yet asks again, as the Mac app's disclosure does. `--fake` uses
synthetic frames and skips the prompt.

Owner proof: a launcher that starts the brain (AppRun, `stardive.cmd`, the
Windows client's own start) gives it a fresh 32-byte token in
`FREEFALL_OWNER_TOKEN`, and the client the same token with
`FREEFALL_OWNER_BRAIN` naming that brain's URL. The client proves the token
with HMAC-SHA256 over a fresh nonce in `session.create` and stops with "brain
not verified" before any frame unless the brain proves it back in
`session.created` (the Mac app's handshake, `core/src/owner.rs`). A brain the
launch did not start is used but named: "brain not verified: this launch did
not start the brain". The Windows client starts its brain on the next free
port when another program (not a StarDive brain) holds the asked one.
`FREEFALL_OWNER_BRAIN` names the brain the token is for, so a token in the
environment is never offered to a brain at another address. Until the proof
matches, the client acts on nothing the brain sends. A brain started with a
token serves only the StarDive that started it, so a second launch while it
runs (a second AppImage, Start menu entry or terminal run) is refused: the
client says another StarDive is running and to close it first, and exits 3.

Dependencies are pinned exactly in `Cargo.toml` and fixed with checksums in
`Cargo.lock`; build with `--locked`. Add one only pinned, with a reason.
Linux: `x11rb` 0.13.2, `zbus` 5.13.2 (pure Rust), `jpeg-encoder` 0.6.1 (pure
Rust, all OSes), `pipewire` 0.9.2 (optional, needs libpipewire-0.3 and clang).
