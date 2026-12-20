# Live event schedules

Run from a checkout with the Freefall environment active.

```sh
python scripts/bench_live_events.py
python scripts/bench_live_events.py --scenario lost_reply --seed 1 --seed 9
```

This runs the real Live event and tool handlers with a fake backend and
an in-memory client. No Live connection is opened. The only action is a
fixed Tab command recorded in a list. A pass requires the expected number
of changes and replies with the correct call ID and outcome. A deliberately
lost reply is expected to be recorded as a delivery error. The same call
must not apply the action twice when redelivered. Each lost-reply trial
then sends the same Tab command under a new ID to the same agent. It must
apply a second change and reply to that new ID. This distinguishes a
genuine retry from two independent requests with identical arguments.

For cancellation, redelivery and a lost reply, phase 0 is before scheduling
the tool body, 1 is after entering it, 2 is after the simulated state
change and 3 is after the first result. Retries in phases 0–2 must not
send a reply while the original call is running. In phase 3 the first
reply has already succeeded or been lost, and each retry must add one
cached reply before the next retry. A simulated delivery failure must be
recorded before replay begins. A cancellation before the change
must leave zero effects. A cancellation after it cannot undo that effect
and a resent call must not repeat it. Before cancellation, the wire must
have received no replies in phases 0–2 and exactly one in phase 3.
Cancellation must leave that count unchanged. Replaying the call must
add one reply in every phase. Closing the agent must not add a reply or
another action.

The other scenarios interrupt a partial transcript with a synthetic
user utterance, with and without a following turn-complete, and feed
bursts of synthetic JPEGs to the real frame pump. The phase varies the
number of fragments or bursts. The seed varies call IDs, redelivery counts
and burst sizes. A fresh client, agent and backend are created for every
trial.

Each trial has three seconds to run. Closing the agent and waiting for
its workers share a separate three seconds, even after a trial timeout.
If cleanup times out, the trial fails with `cleanup_timeout` and the
matrix continues. An earlier `timeout` stays visible.

The default matrix is five scenarios, four phases and three seeds. The
JSON records per-trial counts, reply IDs, ordered fixture events and failures.
Each external Live backend is marked `not_run` in `vendor_sessions`.
Exit 1 flags a failed expectation or timeout. The clock orders fixture events.
Do not interpret it as network latency or the frame rate of a real model.
This does not test a vendor's actual reconnection protocol.
