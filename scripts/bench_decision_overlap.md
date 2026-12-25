# How much does an early completion check add to a task?

After an action, Freefall can ask whether the task is complete while the
planner starts another turn. That turn can prepare a reply, but its commands
wait for the answer. If the task is already complete, the brain discards the
turn. In that case even a fully overlapping check can delay completion.

Run the fixture from the repository root with the development environment
active. It is independent of the decision-quality benchmark in #873.

```sh
python scripts/bench_decision_overlap.py
python scripts/bench_decision_overlap.py --pairs 10 --check-ms 100 --prefill-ms 250 --json > overlap.json
```

## What changes in each pair

Both trials run the same script on fresh copies of an in-memory menu.
Only the delayed trial adds a wait to the **first** `step_done` answer.
The order alternates between baseline first and delayed first. Each case
runs with zero added time to the second turn's first token and again with
`--prefill-ms`. Defaults are four pairs per setting, 100 ms for the
extra check delay and 250 ms for the second prefill. That is 64 trials.
Both delay options take integer milliseconds from 1 through 5000.

| Case | Request | First check | Expected independent result |
| --- | --- | --- | --- |
| `continue` | Archive the item | 0.60 | The second click selects Archive. Completed. |
| `early_finish` | Open the menu | 0.95 | Opening the menu suffices. Completed with the second turn discarded. |
| `false_early_finish` | Archive the item | 0.95 | The brain says done, but only the menu opened. Incorrect. |
| `cancel` | Archive the item | Held without an answer | The caller cancels the run once the check and second planner call have both started. No second click. |

The menu changes state only on a recorded pointer release inside the
corresponding control. Its state determines correctness independently of
the reported status. A discarded turn may have finished streaming. The
JSON distinguishes a first token that never arrived (`first_token_ms` is
null), a stream that ran to exhaustion, and a turn whose action ran.

## Reading the output

- Counts are per trial. Only pairs with **both** controls satisfied and both
  requests correctly completed contribute to the timing columns. An expected
  false finish is still counted as incorrect. A missing early answer cannot
  qualify a completed pair, even if the final verification succeeds.
- `check` and `overlap` are medians for delayed trials in qualifying pairs.
  Overlap is the intersection between the early check and the second planner
  call up to its first token or cancellation. It need not equal time saved.
- `delta` is the median of each pair's delayed elapsed time minus its own
  baseline. It may be negative due to scheduling noise. A group without
  qualifying pairs shows `n/a` (null in JSON).
- JSON includes all trials in execution order. Start times are relative to
  the run start. First-token time is relative to the second planner call.
  An interrupted check records the time until cancellation and no probability.
- Exit 0 means all controls behaved as specified, including the intentional
  wrong verdict. Exit 1 means an unexpected outcome or execution failure.
  Invalid arguments exit 2. No pass condition depends on a wall-clock speedup.

## Scope

The measured interval covers the real `Brain.run` loop, including its
normal lock and cleanup. Setup and rendering of the three fixtures happen
outside it. The CLI uses a temporary home for the lock. The brain takes its
ordinary scheduling path while the executor always uses `RecordingBackend`
with live input disabled. Confirmation remains enabled and an unanswered
request is refused. Neither the decision thresholds nor the stop rules change.

All frames, provider responses and decisions are synthetic. The experiment
measures scheduling, with no model calls, desktop input, capture or network.
It cannot estimate accuracy or predict savings from removing a model.
