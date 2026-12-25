# Numbered AX choices in the offline decider

Measure how `LocalDecider` chooses between the numbered, role-prefixed options
the live resolver sends to its chooser (`1. AXButton '保存' = '草稿'`). Run from
a checkout with the Freefall environment active:

```sh
python scripts/bench_numbered_choices.py
```

This calls the real `LocalDecider.decide` on in-memory questions. It opens no
screen, uses no network, model, key or input device, and always exits 0. The
JSON lists every case with the selected option and the expected one, and a
summary with three exclusive outcomes:

- `correct`: the requested option was selected.
- `abstained`: `none of these` (or a clarification option) was selected. Live
  asks again or falls back to the grounder instead of clicking a wrong point.
- `wrong_target`: a different control was selected.

The default set has 22 cases: 11 numbered options in the resolver's format
(including a trailing ` = value` and single-character labels such as `是`,
`否` and `好`), 4 plain single-character CJK options, and 7 guard cases for
existing boundaries (`项目2` in `项目20`, `Save` in `点击 Save As`, an unrelated
request keeping `none of these`, and whole labels beside Han characters).

With the fix that reads the visible name past the list number, role and value,
and counts a whole label even when a one-character CJK label has no shared
bigram token, the expected summary is 22 correct, 0 abstained and 0 wrong
targets (11/11 numbered, 4/4 plain, 7/7 guards). On main before it, the same
script reports 8 correct, 10 abstained and 4 wrong targets: ten of the eleven
numbered requests fall back to `none of these` (they tie on a shared token or
share none at all), and all four plain single-character requests return the
first listed option (for example `否` for `点击是`).

The cases are synthetic and verify choice scoring only. They do not estimate
grounding accuracy on real accessibility trees or speech transcripts.
