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
- `x-media`, `x-modes` (`dry-run` is the default), `x-capabilities`,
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
| Python brain | `tests/test_protocol_spec.py`: the events the brain receives and emits match the spec, emitted keyword fields are known, every frame of a fake dry-run session validates, the media header and modes match |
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

- Dry-run is the default mode: plan every event, post nothing.
- Guide mode never acts: the client itself refuses every input-posting line
  (click, press, type, element lines) in a guide session, whatever the brain sends.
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
or an uncertain acknowledgment ends the run. Guide never acts. Clients
without this capability keep the ordinary task flow.

### Scoped directory lookup (macOS, ax.directory)

Only with the advertised capability, send an ax.query with
directory_frame and either directory_names plus directory_gesture (open, double,
shortcut) or a previous directory_token for readback. No app override.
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
Use open_folder {table: token, n: 1} on the corresponding point, preview, double,
or select then Command-O. The client checks the process instance, window, row,
frame and gesture again. Never replay an uncertain input. Other clients never
advertise this capability and receive only ordinary queries.
