# Chinese countdown positions

Measure Chinese countdown grounding (`倒数第一个`, `倒数第二个`, `倒数第12个`)
against synthetic control lists. Run from a checkout with the Freefall
environment active:

```sh
python scripts/bench_zh_countdown_positions.py
```

This calls the real `match_ax` on in-memory element tables. It opens no
screen, uses no network, model, key or input device, and always exits 0.
The JSON lists every case with the selected control index and the expected
index, and a summary with three exclusive outcomes:

- `resolved`: the requested control was selected.
- `abstained`: no point was returned.
- `wrong_target`: a different control was selected.

The default set has eleven cases. Eight ask for positions counted from the
end of eight- or twelve-button lists, including Arabic digits, a named button
and link role. Three guard cases must abstain: a position before the start,
`倒数第0个`, and a link request against buttons only.

With the fix that reads `倒数第N` as a negative position, the expected summary
is 8 resolved, 3 abstained and 0 wrong target. On main before it, the same
script reports 0 resolved, 10 abstained and 1 wrong target: a countdown phrase
is not recognized as an ordinal, and `倒数第二个保存按钮` is read as `第二个`
and clicks the second button instead of the second from the end.

The cases are synthetic and verify ordinal parsing only. They do not estimate
grounding accuracy on real accessibility trees.
