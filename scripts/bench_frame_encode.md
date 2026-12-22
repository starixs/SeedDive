# Realtime frame encoding

How long a screenshot takes to become the picture the live paths send or
compare: the Seed view (`seed_view.encode_view`), the scene comparison
(`seed_view.same_scene`), the Seed-Realtime picture (`seed_realtime._jpeg`)
and the Live frame thumbnail (`live.agent.LiveAgent._prepare_frame` with no
baseline yet). Run from a checkout with the Python environment active.

```sh
python scripts/bench_frame_encode.py
PYTHONPATH=../before/src python scripts/bench_frame_encode.py > before.json
PYTHONPATH=../after/src python scripts/bench_frame_encode.py > after.json
python scripts/bench_frame_encode.py --compare before.json after.json
```

No screen, keys, models or network are used. Each size in `--sizes` (default
2880x1800, 3024x1964, 2560x1600, 3840x2160 and 1440x900) is one synthetic
screenshot — a title bar, text rows and colour panels — encoded with Pillow
at quality 85. Every timed call starts again from those JPEG bytes, so the
view pixel cache is never hit. `--runs` sets the samples per metric; the
report prints the median in milliseconds, plus the view's dimensions and
JPEG size. `--compare` prints both files side by side and requires the same
sizes in each.

A run on an Apple-silicon Mac with Python 3.12, medians in milliseconds:

| size | encode_view | same_scene | seed_jpeg | live_thumb |
| --- | ---: | ---: | ---: | ---: |
| 2880x1800 | 26.4 -> 11.8 | 12.8 -> 12.9 | 25.7 -> 11.4 | 6.4 -> 2.5 |
| 3024x1964 | 28.8 -> 12.5 | 14.7 -> 14.7 | 28.2 -> 12.2 | 7.3 -> 2.8 |
| 2560x1600 | 22.3 -> 10.4 | 10.7 -> 10.5 | 21.8 -> 9.9 | 5.2 -> 2.1 |
| 3840x2160 | 38.8 -> 16.9 | 20.1 -> 20.1 | 38.3 -> 16.3 | 9.9 -> 3.7 |
| 1440x900 | 10.2 -> 10.2 | 3.5 -> 3.5 | 9.7 -> 9.6 | 1.9 -> 0.8 |

The before column decoded the whole JPEG before resizing; the after column
asks the decoder for a reduced scale first (`Image.draft`) in the view paths.
The 16x12 `same_scene` check deliberately keeps its full decode so its exact
threshold decisions and Windows click-history behavior do not change (hence
about 1.0x). At 1440x900 the 720 px view needs only a 2x reduction and
decoding was already a small part of the total, so `encode_view` and
`seed_jpeg` stay about the same; the 160 px Live thumbnail is much smaller
and gains 2.3-2.7x. The Live crop path keeps a single full decode when a
baseline may need a crop, so crop pixels and crop latency are unchanged.
