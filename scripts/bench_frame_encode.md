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
| 2880x1800 | 27.2 -> 12.2 | 13.2 -> 4.8 | 26.9 -> 11.8 | 6.6 -> 2.5 |
| 3024x1964 | 29.7 -> 12.9 | 15.3 -> 5.5 | 29.1 -> 12.5 | 7.7 -> 2.9 |
| 2560x1600 | 22.8 -> 10.7 | 10.9 -> 4.2 | 22.5 -> 10.1 | 5.3 -> 2.2 |
| 3840x2160 | 39.7 -> 17.4 | 20.5 -> 7.4 | 39.2 -> 16.8 | 10.0 -> 3.8 |
| 1440x900 | 10.5 -> 10.5 | 3.6 -> 1.5 | 10.2 -> 10.0 | 1.9 -> 0.8 |

The before column decoded the whole JPEG before resizing; the after column
asks the decoder for a reduced scale first (`Image.draft`). At 1440x900 the
720 px view needs only a 2x reduction and decoding was already a small part
of the total, so `encode_view` and `seed_jpeg` stay about the same; the 16x12
scene check and the 160 px Live thumbnail are much smaller and still gain
2.3-2.5x. The Live crop path reopens the full JPEG when a small change needs
a crop, so its crop pixels are unchanged.
