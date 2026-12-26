# Freefall protocol

`freefall-protocol.v1.json` is the client-brain wire contract as JSON Schema
(draft 2020-12). One WebSocket per session at `ws://127.0.0.1:8765/v1/session`.
Each text frame is one JSON envelope `{type, id, session, ts, data}` and
validates against the schema; binary frames carry media with a 13-byte header
(`x-media`).

## What the file holds

- `$defs/Envelope`: the envelope, the list of event types, and which `data`
  schema each type uses. Brain frames always carry `id`, `session` and `ts`.
- One `$defs` entry per payload, with `x-events` (the event names that use it),
  `x-direction` (`client-to-brain` or `brain-to-client`), `x-swift` (the
  Swift type) and `examples`.
- `x-media`, `x-modes` (`drive` is the default; only `drive` and `background` exist), `x-capabilities`,
  `x-client-errors` and `x-observed-via`: the enumerations clients share.
- `x-draw`: drawing on screen (shapes, ink, the answer card): the lines, options,
  limits and user controls. The macOS client implements it; Windows and Linux
  are marked TODO there and do not send the `draw` capability yet.

Unknown fields are rejected (`additionalProperties: false`), so a field added
on one side and not here fails the tests.

For `task.activate`, `task.dismiss` and `task.finish`, send the `task_id` from
`task.updated` as a positive integer or a string of ASCII decimal digits.
The brain treats malformed or out-of-range IDs as unknown tasks and leaves
the current task unchanged.

On macOS, a single-app Background or Drive task asking to open a folder may
attach an optional `open_folder` row reference to a double-click line.
The reference carries a table ID and row number. The client checks the
hit against the named directory row. Drive requires the shared app to be
already in front and dispatches a physical double-click. Background
selects the row alone before invoking the application's Open menu item
once. The title and the plain Command-O binding must agree. Drive also
binds an explicitly requested double-click without changing the gesture.
Explicit gestures in Background, live actions and linked-display commands
must omit this field. A client that recognizes the field must reject an unsupported or stale binding. Older clients can
ignore the field and execute the original gesture. Deploy the updated
client with the brain to use the new behavior. A receipt alone cannot
establish that the window entered the requested directory.

A Windows client can advertise `input.private_click` in an owner-bound
Background session sharing one app. For Qwen real-time voice via Raixis,
a single left click that refers to an earlier frame needs proof even
when the JPEGs match.
A window that covered the target may be absent from an app-only capture.
The brain checks the entire frame sequence, the scene, the 64×64 target
area and the control table. It sends the original
`seq` and `frame_seq` plus `private_click_seq`, the last frame checked.
The client requires that exact latest sequence, the original mapping and
continuous proof of the same window. It checks the receiver and user
takeover immediately before input. A missing or invalid proof stops the
click. Never retry it as an ordinary click. Older clients keep the full
image check.

Windows clients that also advertise `input.bound_type` can retain a
one-use reference to a focused, writable, non-password edit field at
the click point. The receipt includes `text_target: "bound"` and
`text_caret`, the insertion point in pixels of the click frame. No field
contents leave the device in the receipt. The click's `at` records OS
dispatch. The first view of the bound field must be captured strictly
after the result envelope's `ts`, once the client has confirmed focus
and the collapsed selection. The next background `type`
names the click command in `after_click`. The brain checks every frame
from the model's view through the latest capture. Only a blink at that
caret can differ. Both `seq` and `frame_seq` name the last frame checked.
If the client has already captured another frame it refuses the write.
A changed surface, a missing frame, a new input or user takeover also
invalidates the proof.

Before editing, the client rechecks the process instance, window,
element, focus, selection and original value. It attempts one write
through UI Automation and reports `ax_result: "insertion_verified"`
only after reading the expected value back from the same field.
Reject an invalid or expired reference without posting keystrokes.

For a plain arrow key that requires a single window, the brain must first
check for `input.single_window` in this session's capabilities. Only a Mac
client capturing one app in Background mode advertises it. Set
`single_window: true` on the command, include its `frame_seq`, and use
`press left`, `press right`, `press up` or `press down`. No modifiers,
element references or other targeting fields are allowed. Omit the field
for ordinary commands. Never send a guarded command to an older client.

Before key-down the client checks the same bound process, its sole visible
standard window and keyboard focus. Text entry, a dialog, a changed target
or an inconclusive check stops the action. A capture can include helper
surfaces, so its window count alone cannot establish this condition.
Clients without support reject the command. Never retry as a plain key
press. A successful receipt only confirms dispatch.

`strategy_frame_advanced` is a negative receipt for this guarded command
only. It guarantees that **no key event was posted**. A newer frame arrived
before key-down while the original frame was still timely and the process,
window, focus, permissions, sharing scope, display mapping and user control
checks all passed. The brain may inspect the new frame and decide again.
A missing receipt, timeout, takeover or any other refusal does not establish
that condition. Never replay a previous key on the strength of this code.

## Matching push-to-talk fallback requests

A client that keeps a recording for on-device transcription can advertise
`audio.fallback_id`. A supporting brain replies with `speech_fallback_id: true`
in `session.created`. For each press the client uses a fresh, opaque envelope
`id` on `input.audio.end` (1–128 ASCII letters, digits or `_.:-`). No new
identifier is added to the audio. Only an `audio` error requesting
`speech_fallback` echoes that ID in `audio_end_id`.

After negotiation, only a request for the same completed recording can consume
the local copy, once. A missing or stale ID must not start recognition or
discard a newer recording. Keep IDs session-local and out of logs. They do not
grant consent. With an older peer there is no acknowledgement and the existing
untagged fallback remains available.

Starting Live discards a pending push-to-talk retry.

A negotiated brain sends a Paused label for each stop, even if it was already
paused. For an Escape stop, it can include the corresponding computer.input.nack
envelope ID as nack_id. The client has already discarded the stopped recording.
Only its matching acknowledgement in the same session may preserve the copy
from a later press. Every pause still cancels recognition in progress and
releases held input. An unrelated stop must discard any new recording too.

## Who checks it

| Implementation | Test |
|---|---|
| Python brain | `tests/test_protocol_spec.py`: the events the brain receives and emits match the spec, emitted keyword fields are known, every frame of a fake session validates, the media header and modes match |
| Swift client | `tests/test_protocol_spec.py` reads `Protocol.swift` (events, fields, JSON types, what may be null); `ProtocolSpecTests.swift` decodes every example into the Swift types |
| Rust clients | `clients/core/tests/spec.rs`: events, media header, modes, client payload keys, brain examples parse |
| Rust brain | `clients/protocol/tests/spec.rs`: every client example decodes for each of its events, every payload accepts all of its schema's properties and rejects unknown ones |

`make test-protocol` runs all four.

## Changing the protocol

1. Edit the schema first, with an example for any new payload.
2. Update the brain, the Swift client and `clients/protocol/src/` (`lib.rs`
   for the clients, `brain.rs` for what the brain receives).
3. `make test-protocol`. A new optional field keeps v1; removing or renaming a
   field, or changing what a field means, needs v2 at a new path.

## Rules every client keeps

- Only two execution modes exist: `drive` (foreground, the default) and
  `background` (acts on the bound target app without moving the user's pointer).
  Read-only questions still carry `readonly_mode: true` on the wire so clients
  refuse mutating input while allowing screen annotations (`ink.draw` / `draw`).
- `session.create.platform` (`macos`, `windows`, `linux`; absent: the brain
  assumes its own OS) tells the brain which keyboard to plan for: ctrl
  shortcuts on Windows and Linux, where `cmd` is the Windows or Super key.
- Full-screen capture is the default; Private mode binds to one app instance
  (pid plus start time) and fails closed (no window, no frame; a foreign frame
  or a reused pid stops capture for good).
- Accessibility reads only the bound target. Secure text fields and everything
  under them are never read or listed. Another app's name never goes to the
  brain (`client.state.frontmost_app` is the target's name or null).
- Esc twice stops everything (`computer.input.nack` with scope `escape`). A client
  that draws clears its drawings on one Esc and says so (`draw.event` cleared).
- Drawings never post input and are never drawn over a password field.
- A client without UI denies every `confirm.request`.
- The brain listens on loopback only unless the user opts into a remote brain.

## Saved routines

A client that owns local routines advertises `routines` in `session.create`.
Wait for `session.created.routines == true` before sending `routines.set`.
That message replaces the named plans in this session only. An empty list
clears them. Registration never starts a task or reads another client's files.

In Private mode, the last `task.updated` for a successful, user-started
planner task can include a `routine` candidate. Offer it for review before
saving. A done status alone is insufficient. Each step names a role and
label, or explicitly returns control to the planner. A search step references
a one-based word in the original request. No element numbers, coordinates,
field values or raw typing commands belong in a routine. A single left click
can become a press on the named element under it. For other gestures the
element, when known, is only a hint for the planner.

The user can type or say `run <name>` in the same target app. An explicit Run
button sets `input.text.append.routine_only` to reject a missing routine
instead of treating the stale name as a new request. A unique,
enabled target in the current table goes through normal safety checks,
confirmation and client acknowledgment. An unresolved step passes the
original request and progress to the configured planner. A denial, a stop
or an uncertain acknowledgment ends the run. Clients
without this capability keep the ordinary task flow.

### Scoped directory lookup (macOS, ax.directory)

Only with the advertised capability, send an ax.query with
directory_frame and either directory_names plus directory_gesture (open, double,
shortcut) or a previous directory_token for readback. No app override.
Only with ax.directory.window, a lookup may narrow the existing scope by
directory_side (left/right/top/bottom) and directory_app (local application
name, 1–100 characters). Never drop constraints on unsupported clients.
Neither field grants access, changes the capture binding or applies to readback.
Screen capture searches only the input display. Private capture requires the
live capture binding and checks its process instance before any AX read. Responses
contain directory_status and, on a unique match, an opaque dir_ token and one
numbered rectangle. No URL or other window's text crosses the wire.
A Mac advertising ax.directory.local may mint a dir_local-<UUID> token for a verified ordinary local
directory in the system file browser. This is a narrower contract within
ax.directory. The client must revalidate that proof at action time and fail
closed on changes. Other dir_ tokens retain normal risk assessment.
Only for a user-started task, Drive may first activate the matched window.
Background can open that local folder without activation for an open gesture.
A newly opened window must be on the input display and in the bound process,
with matching directory evidence. Explicit double-clicks stay double-clicks.
Use open_folder {table: token, n: 1} on the corresponding point, double,
or select then Command-O. The client checks the process instance, window, row,
frame and gesture again. Never replay an uncertain input. Other clients never
advertise this capability and receive only ordinary queries.

With the optional `ax.controls` capability an owner task can request
`ax.query` with only `query_id` and `controls_frame`. The Mac answers with
the current bound application or the frontmost application on the shared
screen. Only hit-tested actionable controls are returned, without field values.
Their id joins a short-lived opaque reference and the AX identifier with
a vertical bar. The local gate checks the identifier and all label aliases.
Only the display name, role and position go into the planner's list. A complete result has `controls_table` for one
existing element command. No table means no authority to act on the reply.
Requery after clarification. Never use an old number on a new table.
Older peers keep their existing frame and element paths.

Example control request is `{"query_id":"ui_example","controls_frame":41}`.

Only an interactive client may advertise `ax.controls.confirm`. A single
uncertain button or link can then use one standard authorization card for
the named action. No proposed operation runs on a model reply alone.

With both capabilities for controls and local directories a missing or
ambiguous directory result may offer one to three opaque `directory_options`
in local display order. A user choice resends the original scoped query with
one `directory_choice`. The Mac revalidates the window, visible row and
filesystem identity. Tokens never grant permission or carry paths.

### Fast-brain timing, arbitration, and normalized overlays

`computer.commands` (`Commands` and `WireCommand`) carries optional fields for
fast-brain temporal fencing and arbitration: `frame_ts` (source frame timestamp
on the session or client clock), `epoch` (monotonic turn/arbitration epoch),
`elapsed_credit_ms` (already elapsed time credited toward a `wait` command),
`readonly_mode` (when true, the client refuses mutating desktop input), and
`sensitive_intent` (when true, the active user request involves payment or
deletion, letting clients require manual confirmation for icon-only or generic
targets).
Older clients ignore these optional fields. Strict guarded commands
(`private_click_seq`, `single_window`, and Windows `after_click`) must omit
them so their minimal wire proofs stay intact.

Windows desktop clients advertise `input.open_app` for native activation by
exact installed display name in owner-authenticated, full-screen Drive sessions.
After `open`, check the matching `windows-app` receipt and query `open_cmd_id`
on a fresh frame to confirm foreground focus before continuing.

Clients that advertise `ink.norm1000` accept `ink.draw` payloads with
`coord_space: "norm_1000"` (plus optional `frame_ts` and `epoch`), mapping the
0..1000 normalized screen grid directly to display coordinates in one step.
Without `ink.norm1000`, `ink.draw` continues to send screenshot pixel
coordinates (`coord_space` omitted or `"pixels"`).

`live.transcript` (agent turns) and `say` accept optional `kind: "question"`
and `options` (1 to 4 concise strings, <= 64 chars each) when the model asks
the user to disambiguate a target page or item. Interactive clients keep voice
listening active so the user can answer by speech first or click an option pill
to continue the same session directly. Older clients ignore these fields.

`live.transcript` (final user turns, `role: "user"` and `final: true`) also
accepts optional boolean flags `after_reply` and `acting`. When `after_reply`
is true, the user's delayed ASR transcript arrived after an agent reply in the
same turn, so clients preserve the visible reply, question options, and overlay
bubble instead of wiping them or triggering a new capture boundary. When
`acting` is true, the same turn is already dispatching desktop actions, so
clients may retire stale previous-turn replies while preserving in-turn task
feedback. Older clients ignore these fields.

`live.stop` accepts an optional `keep_task: true` flag to decouple ending audio
recording/upload from task interruption (`computer.input.nack`). When
`keep_task` is true, the brain discards unsubmitted audio/VAD buffers, stops
accepting new microphone input, and lets any already running task finish
uninterrupted (retiring the live stream automatically once the task ends, or
resuming audio seamlessly if `live.start` arrives again before it finishes).
To avoid overloading the `Listening` UI label with task-draining retirement,
`live.state` carries optional `audio_on` and `task_active` booleans: when audio
stops while a live task continues draining, the brain emits `live.state` with
`on: false, audio_on: false, task_active: true`, and emits `on: false,
audio_on: false, task_active: false` once that draining task finishes (or on a
hard stop). Older clients ignore these optional fields; omitting `keep_task`
(or setting it false) preserves the full stop for provider changes, sleep,
scope revocation, and Escape emergency stops.

Clients that advertise `vision.tile_grid` attach an optional 32x32 RGB tile
summary (`tile_grid`, base64-encoded 3072 raw bytes) and frame-to-frame change
ratios (`tile_diff_ratio` for luma, `tile_rgb_diff_ratio` for max-channel RGB)
to single-stream `media.frame.meta` events. They may also attach optional
sparse fine-grained per-tile pixel-diff summaries (`diff_tiles`: up to 32
entries of `[tile_idx, changed_px, max_delta, span_w, span_h]` sorted by
`changed_px` descending, plus `diff_tile_overflow: bool`) computed from the
same privacy-masked pixels against the client's previous committed baseline so
localized small UI updates (e.g., single digits, checkboxes, 1px focus rings)
can be confirmed without JPEG decoding. The client computes these values
strictly from privacy-masked pixels (after secure-field redaction and
Private-mode window masking) so no out-of-scope or password content leaves the
device. The brain validates the payload at the wire boundary and consumes it
without decoding the JPEG; clients without `vision.tile_grid` or `diff_tiles`
keep the existing server-side fallback. Multi-display `screen.segments.v1`
headers omit these fields to stay within their 2048-byte metadata limit.

### Declarative micro-surfaces (`ui.surface.v1`, `ui.pinned.v1`)

Clients advertising `ui.surface.v1` can render bounded declarative A2UI-style
micro-surfaces (`ui.surface` / `ui.surface.close`) natively inside their island
UI without accepting executable HTML, CSS, or scripts. Clients advertising
`ui.pinned.v1` also support pinned desktop widgets (`placement: "corner_pill"`,
`lifecycle: "pinned"`) such as locally ticking countdowns.

- `ui.surface` carries only whitelisted component definitions (at most 32 nodes
  per surface), optional `@path`-bound data, an optional `epoch` fence, and a
  required `fallback_text` used for accessibility and older/headless clients.
- Local widget operations (`local_op`, such as pausing/resetting a countdown or
  dismissing a surface) execute entirely on the client with zero round-trips.
- User interactions that need the brain (`ui.action`) carry `surface_id`,
  `action`, optional `epoch`, and resolved `context`. The brain validates the
  surface registration and epoch and routes the action as structured user input
  through the normal safety gates — never bypassing confirmations or
  `readonly_mode`.
- Hard security boundaries (`confirm.request`, sharing consent, OS permissions)
  remain native client-owned UI and are never rendered via `ui.surface`.
- On an Escape stop (`computer.input.nack` with `scope: "escape"`) or sharing
  scope change, clients clear ephemeral island surfaces and keep pinned visual
  widgets visible while invalidating any pending `on_finish` brain callbacks.
