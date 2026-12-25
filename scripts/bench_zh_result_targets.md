# Chinese result targets

Measure Chinese result-target grounding (`结果`, `点击结果`, `第二个结果`,
`倒数第二个结果`) against synthetic control lists. Run from a checkout with the
Freefall environment active:

```sh
python scripts/bench_zh_result_targets.py
```

This calls the real `match_ax` on in-memory element tables. It opens no
screen, uses no network, model, key or input device, and always exits 0.
The JSON lists every case with the selected control index and the expected
index, and a summary with three exclusive outcomes:

- `resolved`: the requested control was selected.
- `abstained`: no point was returned.
- `wrong_target`: a different control was selected.

The default set has seventeen cases. Twelve ask for a control visibly named
`结果` by its own name or by a position (Chinese numerals, Arabic digits,
`最后一个`, `倒数第二个`, a click verb in front, and a mixed list that also
holds `下载` rows), and for two lists with a hidden `id`/`value` decoy. Five
guard cases must abstain: a position past the end, rows without any `结果`
label, a decoy with no visible `结果` label, a link request against buttons,
and `第0个`.

With the fix, the expected summary is 12 resolved, 5 abstained and 0 wrong
target. On main before it, the same script reports 1 resolved, 15 abstained
and 1 wrong target: `结果` was dropped from the spoken content, so ordinal
result requests found nothing, while `第2个结果` kept `个结果` as content and
counted a hidden `id="结果"` decoy as the first result.

The cases are synthetic and verify target parsing only. They do not estimate
grounding accuracy on real accessibility trees.
