# Compare speech backends on the same commands

Run in Freefall's Python environment. The default checks the scorer on 12
English, Russian and Mandarin prompt triplets using the answer key. It does
not synthesize audio or load a model. The phrases are starter fixtures for
contributors to review, not a validated language benchmark.

```sh
python scripts/bench_speech.py
python scripts/bench_speech.py --manifest references.jsonl --results a.jsonl --results b.jsonl
python scripts/bench_speech.py --manifest references.jsonl --local sensevoice:small --endpoint 40
```

For the last example, only models already installed through Freefall can run.
Missing engines are marked not installed. If a model fails to initialize,
only that backend reports initialization_error. Other saved results and
local backends are still scored. This script never installs a model.
Use saved results for other engines. It does not call an external provider
or require a microphone.

## Compare continuous voice endpoints

Run this offline check without recordings, a microphone or a speech model.

```sh
python scripts/bench_speech.py --compare-endpoints
```

The command replays five generated PCM16 clips at 20, 30 and 40 ms per packet.
The same 480 ms tone runs with English and Chinese hints. Two tones separated
by 560 ms represent a single Chinese request with a pause before a negation
(#1017). A 720 ms gap represents two requests. Silence should never trigger.
Each replay adds three seconds of silence and lets the detector close on its
own. This measures segmentation only. The tones contain no actual words.

Both detectors receive the same whole-sample packets as Freefall's voice
sources. At 22,050 Hz, for example, a 30 ms packet has 661 samples. The
older `--endpoint` option keeps rounding to 662 for reproducibility. At
such rates the two commands can give different times and even split a
near-threshold pause differently.

Each `speech-endpoints-v1` report compares the default `EnergyVAD` (`energy`)
with the detector returned by Freefall's `make_voice_vad` (`voice`). When the
installed package lacks that factory, `voice_policy` is `"unsupported"` and
the voice results and differences are null. To check an unmerged voice
change, run this script with that checkout's `src` first on the Python path.

```sh
PYTHONPATH=/path/to/voice-checkout/src python scripts/bench_speech.py --compare-endpoints
```

For a regression that requires the production policy, assert
`voice_policy == "available"` before checking the results. A successful exit
means the report was produced. For example, a Python check for #1017 can use
the parsed JSON directly.

```python
assert report["voice_policy"] == "available"
assert report["summary"]["trials"] == 15
for ms in ("20", "30", "40"):
    trial = report["cases"]["pause-zh"]["chunks"][ms]
    assert trial["energy"]["cut_off"] is True
    assert trial["voice"]["count_ok"] and trial["voice"]["cut_off"] is False
    assert report["cases"]["two-zh"]["chunks"][ms]["voice"]["count_ok"]
```

To replay local recordings instead, add `--manifest references.jsonl`.
Use the same manifest as below. The optional integer `expected_utterances`
defaults to one for speech and zero for a silence control. Use two for a
pair of separate requests. This mode cannot be combined with `--results`,
`--local` or the single-size `--endpoint` option.

- `triggered` means a start was detected. `count_ok` requires both start and
  end counts to match the expected utterances. `no_end` means no end arrived.
- `cut_off` compares the end at the expected utterance count with
  `last_voiced_ms`. This checks the first end for one request and the second
  end for two. It is null without the label or the corresponding end.
- `boundaries_changed` covers start and end positions. `last_end_delta_ms`
  subtracts the last raw end from the last voice end, or is null if either
  is missing. Summary counts refer to recording and packet-size pairs.
  Only confirmed cuts count towards `cut_off`.

## Make a manifest

Start with [the prompt set](../tests/fixtures/bench/speech-prompts.jsonl).
Keep each recording in a separate row. Give variants unique IDs. For each,
supply a path relative to the manifest, the SHA-256 of the WAV bytes, and
the duration in milliseconds. Use the same audio hashes across backends.
Only use audio you have permission to process. Keep local audio and
transcripts outside the repository.

A reference row before adding the audio digest looks like this:

```json
{"id":"open-2","language":"en","text":"Open the second result.","slots":[["open"],["second","2nd"]],"condition":"clean","wav":"audio/2.wav","duration_ms":1500,"last_voiced_ms":1180}
```

Add the field `sha256` with 64 lowercase hex characters. Use PCM16 WAVs.
Each inner slot list contains acceptable phrases. A slot matches a sequence
of normalized units. The slot check catches errors in ordinals, names and
negation but cannot prove semantic equivalence. Use empty text, an empty
slot list and `"silence": true` for silence controls. Give each result
file a distinct name and one JSON object per line containing the same
`id` and `sha256`, recognized `text` and optional `elapsed_ms`. For a
failed call supply `"error": true` instead of text.

## Reading the report

- Scores are grouped by language and condition. Normalization uses NFKC,
  case folding and punctuation removal. English and Russian use words.
  Chinese uses characters after removing whitespace. The pooled error
  rate divides total edit distance by total reference units for observed
  transcripts only. Each group labels this observed-only WER or observed-only
  CER next to planned and observed counts. One correct transcript plus a
  missing row and an outage gives 0% observed-only WER at 1/3 coverage.
  With no observed transcripts, the error rate is null. It can exceed
  100%. Empty text on a speech trial counts as deletions. Missing results,
  outages, silence and false starts are reported separately.
- Compare all-slot hits against the planned slot count, including failures.
  Compare recognition latency only at similar coverage. Local runs warm the
  model once. The real-time factor is elapsed time divided by audio length.
- `--endpoint` feeds each recording and three seconds of silence into
  Freefall's EnergyVAD using the selected chunk size. It reports every end
  time. If the independently labeled `last_voiced_ms` is supplied, a negative
  first-end difference shows an early cut. This does not imply a downstream
  action was taken.
- Exit 1 indicates missing results, transcription errors or an unavailable
  model. Exit 2 indicates invalid data or arguments. Differences in quality
  are observations, not CI failures. Raw recognized text is omitted.
