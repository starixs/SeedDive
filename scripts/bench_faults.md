# Planner fault replay

Run with a Freefall development checkout. The task needs exactly one
left click at (24, 32) in a 128 × 96 frame. The harness feeds positioned
chunks to Freefall's StreamGuard and LineParser and records accepted
actions in memory. It does not issue requests or dispatch commands.

```sh
python scripts/bench_faults.py
python scripts/bench_faults.py --emit-demo > fault-controls.jsonl
python scripts/bench_faults.py --replay fault-controls.jsonl
```

Each line has a unique id and one to three attempts. An attempt contains a
non-sensitive provider alias, chunks with zero-based text offsets, an end
event and the event's elapsed time in milliseconds. The end can be complete,
timeout, rate_limit, service_error, protocol_error, disconnect or cancel.
Record offsets within an attempt. Do not put keys, user text or real session
logs into the input. A cancellation can include a late list whose length is
counted without sending the contents to the parser.

Set `deadline_ms` on the trace to check a total elapsed-time budget across
all its attempts. The last event can land exactly on the deadline. Later
events invalidate the trace even if the requested action succeeded. The
report still counts observed effects. This checks recorded elapsed times,
not wall-clock replay speed. Traces without a deadline leave it null.

For a failed attempt, an optional `origin` identifies where the fixture
injected the fault: `provider`, `adapter`, `fixture` or `user`. Missing
attribution stays `unknown`. The report groups by the first fault.
The demo sets a 500 ms budget and assigns explicit origins. For example,
it simulates a transport disconnect on the fixture side. A real disconnect
cannot be attributed from its event name alone.

The controls cross six failures with three prefixes (empty, incomplete line
and complete click) and two endings. They model recovery or exhaustion.
The two cancellation cases model silence and a late delivery. All timings
in these generated traces are simulated. A retry is supplied in the trace,
not selected by any production policy.

`acting_provider` names the provider that produced the first action, even
if the stream later fails. `finishing_provider` names the provider that
completed a valid stream. It is null for cancelled, exhausted and invalid
trials. A retry after cancellation or completion flags
`retry_after_terminal`. The attempt count, elapsed time and deadline check
stop at the terminal event.

The guard still sees a new attempt that starts with an empty chunk.
Its offset alone cannot confirm an unfinished line from an earlier attempt.

Switching providers after output, restarting with conflicting text, ending
with a gap or repeating the action also violates the fixture. A repeated
chunk at the same offset is not another action. An exhausted stream never
flushes its unfinished last line. A complete line accepted before failure
is still counted, even when no recovery follows.

Exit 0 means the expected control outcomes matched, or an imported replay
showed no fixture violation. Recoveries and clean failures are both valid
observations. Exit 1 indicates an unexpected outcome. Invalid input exits 2.
