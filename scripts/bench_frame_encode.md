# Realtime frame encoding

How long a screenshot takes to become the picture the Seed realtime paths
send: the Seed view (`seed_view.encode_view`), the scene comparison
(`seed_view.same_scene`) and the Seed-Realtime picture (`seed_realtime._jpeg`).
Run from a checkout with the Python environment active.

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

| size | encode_view | same_scene | seed_jpeg |
| --- | ---: | ---: | ---: |
| 2880x1800 | 28.1 -> 12.9 | 13.6 -> 5.2 | 27.5 -> 12.4 |
| 3024x1964 | 30.2 -> 13.5 | 15.4 -> 6.0 | 29.4 -> 13.2 |
| 2560x1600 | 23.0 -> 11.2 | 11.2 -> 4.5 | 22.5 -> 10.8 |
| 3840x2160 | 40.7 -> 18.2 | 21.5 -> 7.7 | 41.6 -> 17.1 |
| 1440x900 | 10.8 -> 10.5 | 3.8 -> 1.6 | 10.7 -> 10.0 |

The before column decoded the whole JPEG before resizing; the after column
asks the decoder for a reduced scale first (`Image.draft`). Captures that are
not at least twice the view size (1440x900 here) cannot use a reduced decode
and stay unchanged.
