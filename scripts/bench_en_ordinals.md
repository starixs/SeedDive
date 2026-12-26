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

The default set has 40 cases. Eighteen ask for positions past tenth: eight
numeric forms from `11th` to `31st`, six single-word forms from `eleventh` to
`hundredth`, and four compound forms (`twenty-first`, `twenty second`,
`forty-second`, `ninety-ninth`). Sixteen guard cases keep the boundary honest:
a position past the end of the list, `0th`, a malformed suffix, a role
mismatch, missing literal names (`25th Avenue`, `twenty-first Avenue`) that
resemble ordinals but must not become positions, and two literal numbered
names that do exist stay clickable. Fourteen review-boundary cases cover an
ordinal that would cross into a different action label (`11th result` and
`eleventh result` after ten `View result` buttons and one `Remove result`),
an ordinal that stays inside the repeated label (`10th result`), the three
numbered-list forms (`21st`, `twenty-first`, `twenty first`) next to a
`Remove result` row, conflicting ordinals (`not the 11th, the 12th result`,
`11th or 12th result`), and rows that carry both a title and a description
(`View result` / `Remove result` titles with `Search result N` descriptions):
crossing into `Remove result` abstains and eleven `View result` titles still
resolve, with the same checks when rows have no title and only a description.

With the fix, the expected summary is 24 resolved, 16 abstained and 0 wrong
target. On main before the original fix, the 26-case core set reported 2
resolved, 19 abstained and 5 wrong target: ordinals past ten are not
recognized, and compound spoken forms are split, so `twenty-first result`
clicks the first result, `forty-second result` clicks the second,
`ninety-ninth result` clicks the ninth, and a missing `twenty-first Avenue`
label clicks the first row. The added boundary guards catch the follow-up
cases found in review: crossing into a different action, compound spoken
ordinals skipping the numbered-list check, picking the first of two
conflicting ordinals, and a shared description hiding a different action
title.

The cases are synthetic and verify ordinal parsing only. They do not estimate
grounding accuracy on real accessibility trees.
