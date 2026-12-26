# English ordinals past tenth

Measure English ordinal grounding (`11th`, `twenty-first`, `twelfth`) against
synthetic result lists. Run from a checkout with the Freefall environment
active:

```sh
python scripts/bench_en_ordinals.py
```

This calls the real `match_ax` on in-memory element tables. It opens no
screen, uses no network, model, key or input device, and always exits 0.
The JSON lists every case with the selected control index and the expected
index, and a summary with three exclusive outcomes:

- `resolved`: the requested control was selected.
- `abstained`: no point was returned.
- `wrong_target`: a different control was selected.

The default set has 26 cases. Eighteen ask for positions past tenth: eight
numeric forms from `11th` to `31st`, six single-word forms from `eleventh` to
`hundredth`, and four compound forms (`twenty-first`, `twenty second`,
`forty-second`, `ninety-ninth`). Eight guard cases keep the boundary honest:
a position past the end of the list, `0th`, a malformed suffix, a role
mismatch, and missing literal names (`25th Avenue`, `twenty-first Avenue`)
that resemble ordinals but must not become positions. Two literal numbered
names that do exist stay clickable.

With the fix, the expected summary is 20 resolved, 6 abstained and 0 wrong
target. On main before it, the same script reports 2 resolved, 19 abstained
and 5 wrong target: ordinals past ten are not recognized, and compound
spoken forms are split, so `twenty-first result` clicks the first result,
`forty-second result` clicks the second, `ninety-ninth result` clicks the
ninth, and a missing `twenty-first Avenue` label clicks the first row.

The cases are synthetic and verify ordinal parsing only. They do not estimate
grounding accuracy on real accessibility trees.
