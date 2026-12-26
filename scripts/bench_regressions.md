# Offline benchmark regression checks

Run from a checkout with the Freefall development environment active.

```sh
python scripts/bench_regressions.py
make bench-check
python scripts/bench_regressions.py --suite local/controls.json
python -m pytest tests/test_bench_regressions.py
```

The default checks the set of published raw files against the sections in
the report, the planned count within each recorded scenario, run IDs,
timing values, success flags and endpoint outcomes. It regenerates both
`BENCHMARKS.md` and `src/freefall/model_picks.json` in memory and checks each
against the checkout. A missing or stale picks file fails `published-model-picks`
even when the page is current. Repeated JSON keys in a planner trial are
rejected before scoring. The check leaves both files untouched and does
not execute the printed reproduction commands.
Those commands preserve custom client execution, rendering and accessibility
delays (milliseconds) and the per-run timeout (seconds).

A failed task is useful data. It increments recorded_failures without
failing the integrity check. Removing that row, duplicating a run, losing
a required field or recording a non-finite time does fail the check.
The checker also verifies the five scenarios in a published all-scenario
run and the nine inputs in an endpoint replay. Dropping an entire group
fails even after regenerating the page. Single-scenario files retain their
declared scope. These checks assume the recorded plan itself is trustworthy.
A null clock and a zero observation are different. Existing timing
conventions are preserved. No local wall clock or live model determines
whether a regression passes.

## Semantic release checks

For a candidate evaluated against a local human-calibrated v3 recording, give
the checker the original HTML index. Keep the recording outside the checkout.

```sh
make bench-check SEMANTIC_INDEX="/path to local benchmark/index.html"
python scripts/bench_regressions.py --semantic-index "/path to local benchmark/index.html"
```

The checker reads the inline JSON without running page scripts, following
links or opening any answer file. It reconciles speech segments with tasks,
excludes noise, and recounts understanding, grounding, completion, misoperation
and efficiency by segment, task and task type. It checks the denominators for
known and applicable outcomes and counts primary and secondary causes separately
across all six layers. A single task can have several primary causes. It also
checks the development split and the declared size of the sealed split. The
output contains aggregate counts.

A passing check establishes the integrity of the baseline counts. Score each
candidate separately on the same tasks. Count only a calibrated pass as complete.
Keep partial results, unknowns and major misoperations visible. A command receipt
or a model's completion message alone cannot establish success. Report short
tasks and long-horizon tasks separately, and reserve the blind split for the
frozen candidate. Do not publish recordings, transcripts or screen contents.

## Speech release checks

With the speech comparison tool (#851) and the continuous voice policy
(#1047) installed in the checkout, generate the five fixed synthetic
controls before testing a voice change or preparing a release.

```sh
mkdir -p .scratch
python scripts/bench_speech.py --compare-endpoints > .scratch/endpoints.json
make bench-check SPEECH_CONTROLS=.scratch/endpoints.json
```

The last command is also available as
`python scripts/bench_regressions.py --speech-controls .scratch/endpoints.json`.
It reads a report without loading any provider or executing commands from
the file. Missing support for the production voice policy fails the explicit
check. Raw detector observations cannot stand in for it. The default
archive check does not depend on either speech change.

The extra 15 rows cover 20, 30 and 40 ms packets. Each English or Chinese
single request must trigger once. A 560 ms pause must keep both clauses
together and a 720 ms gap must separate two requests. Silence must not
trigger. The checker verifies counts, the timing of each start and end
relative to the generated signal, and the consistency of the observation
flags. For example, adding a second end to the 30 ms pause case must fail
`speech/pause-zh/30`, even with a clean aggregate summary. Use `--suite`
for custom recordings. The fixed controls check segmentation only.

When the speech comparison script is present, the regular pytest suite
also feeds its generated controls to the checker. If the voice policy is
missing, the test verifies that the checker reports it as unavailable.
Only the explicit release command above requires a working voice policy.

## Add deterministic expectations

A local suite file can reference JSON reports beneath its directory.
For example, with a report containing a summary and a list of trials:

```json
{
  "checks": [
    {
      "id": "fixed-pointer-control",
      "file": "reports/control.json",
      "values": [
        {"path": ["trials"], "length": 12},
        {"path": ["summary", "passed"], "equals": 1},
        {"path": ["trials", 0, "first_correct"], "equals": false}
      ]
    }
  ]
}
```

A path contains object keys or zero-based array indices. Use an empty
path to check the whole document. Length checks accept lists and objects.
Equality distinguishes booleans from numbers. Give every check a unique
ID. There are no command strings, imports or expressions in a suite.
Keep the expected values independent of the outputs being checked. Prefer
fixed fixture counts and reason codes to hardware-dependent times. Record
the case and seed needed to reproduce each failure in its check ID.

Exit 0 means every check passed. Exit 1 identifies failed checks and, where
possible, their assertion or trial index. Exit 2 indicates invalid suite
configuration or missing published inputs. No GitHub workflow changes are
needed. The offline pytest suite already runs the accounting tests.
