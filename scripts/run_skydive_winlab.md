# Skydive developer benchmarks

Use the source checkout and project Python environment with `PYTHONPATH=$PWD/src`.
`python -m freefall.skydive --help` lists the commands. `replay EPISODE_DIR` reads
a local timeline offline and never executes the recorded actions.

All six experiments require an open-source build and explicit `--allow-paid`.
They can send rendered images and audio to metered providers. Select models
deliberately. The default can run multiple providers. Use a dedicated
`--env-file`. Existing environment variables take precedence.

- `grounding` uses a generated image and text prompts.
- `eval` uses a mock desktop with 10 `feishu` and 2 `betatest` cases.
  Speech defaults to local synthesis. For recordings, use `--wav-dir DIR`
  and supply one regular `<case_id>.wav` per selected case, mono 16 kHz PCM16.
  Missing or invalid files stop the run. The full clip goes to the adapter.
  `SKYDIVE_AUDIO_CACHE` selects a complete Preview 6 synthetic cache when
  `--wav-dir` is absent. Review IDs and prompts offline with
  `python -c 'from freefall.skydive.eval.audio_e2e import build_eval_cases as cases; print(*((c.case_id, c.utterance) for c in cases()), sep="\n")'`.
- `eval --suite navigation` opts into four additional mock tasks. Two require
  waiting for search results and checking a detail among similar entries.
  Two require reaching the bottom of one page, following the next page and
  reading the last entry there. Wrong clicks and unwanted submissions count
  as failures even after a correction. Use the offline command above with
  `cases("navigation")` to see the four prompts. Supply recordings with
  `--wav-dir`. This suite never falls back to synthesis or the cache. Each
  selected adapter can use up to 16 steps per case. The default 12 cases
  and the WinLab helper keep their original scope.
- `chrome-eval` requires a trusted, self-contained local simulator via `--html`.
  Its checks use the fixture's controls and log. `advanced-eval` simulates tabs
  and voice interruptions and optionally uses that HTML for overlays.
- `play-2048` drives a local game through Chrome. Set `--max-seconds` and
  `--max-keys` to limit a run. `osworld-bench` uses five local HTML simulations.
  Both use synthetic speech, as do the other Chrome experiments.

## Windows host

`python scripts/run_skydive_winlab.py --check-only --config HOST.toml` probes SSH
only. It cannot verify an interactive session, model access or helper execution.
There is no native Windows action replay.

A remote run requires `--allow-paid --config HOST.toml --env-file FILE` and
a trusted external `--helper PATH/TO/win_lab.py` supporting `sync` and
`run-scenario` for this checkout. The default lookup is `scripts/win_lab.py`.
Check the helper's sync root and target first. It is distributed separately.
Windows paths such as the default `D:/winlab` and `D:/Win Lab` are supported
for `remote_lab` and `remote_repo`. The helper must preserve command quoting.

The wrapper uploads the env file and optionally all 12 case clips from
`--wav-dir` or a complete `--audio-cache`, runs the mock desktop suite once
and checks the downloaded JSON in `runs/`. It expects `audio_source` to match
the selected input. `--audio-cache` preserves Preview 6 filenames and sets
`SKYDIVE_AUDIO_CACHE` remotely (`cached_synthetic`). Only `--wav-dir` selects
recordings (`wav`). Missing recordings stop the run before SSH, even if a
cache is available. With neither option the expected source is `synthetic`.
A valid report can contain failed
cases. Keep reports private. If cleanup fails, use the printed run ID to
check the temporary env and audio paths on the selected host.
