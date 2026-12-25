# Chinese ordinal positions

Measure how Chinese spoken positions (`第十一个`, `第12个`, `第一百个`) resolve
against synthetic control lists. Run from a checkout with the Freefall
environment active:

```sh
python scripts/bench_zh_positions.py
```

This calls the real `match_ax` on in-memory element tables. It opens no
screen, uses no network, model, key or input device, and always exits 0.
The JSON lists every case with the selected control index and the expected
index, and a summary with three exclusive outcomes:

- `resolved`: the requested control was selected.
- `abstained`: no point was returned.
- `wrong_target`: a different control was selected. This is worse than an
  abstention because Live would click the wrong point.

The default set has twelve cases. Nine ask for positions above ten in lists
of twelve to one hundred identical buttons. One places a separate button
labelled `12` before fifteen `下载` buttons and asks for the twelfth `下载`
button. Two ask for an ambiguous spoken numeral (`一百五` without `零`) or a
position past the end; both should abstain.

With the fix that reads the whole numeral after `第`, the expected summary is
10 resolved, 2 abstained and 0 wrong target. On main before it, the same
script reports 0 resolved, 11 abstained and 1 wrong target: every position
above ten abstains, and the numbered-label case clicks the first `下载`
button because `第12个` was read as `第1个` with a leftover `12`.

The cases are synthetic and verify ordinal parsing only. They do not estimate
grounding accuracy on real accessibility trees.
