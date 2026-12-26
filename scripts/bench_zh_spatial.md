# Chinese spatial qualifiers

Measure Chinese spatial-qualifier grounding (`左上角`, `右上角`, `最上面`,
`最下面`, `最左边`, `最右边` and synonyms) against synthetic control lists. Run
from a checkout with the Freefall environment active:

```sh
python scripts/bench_zh_spatial.py
```

This calls the real `match_ax` on in-memory element tables. It opens no screen,
uses no network, model, key or input device, and always exits 0. The JSON lists
every case with the selected control index and the expected index, and a summary
with three exclusive outcomes: `resolved`, `abstained`, `wrong_target`.

The default set has twenty-two cases. Sixteen ask for one control among several
sharing the same visible name: the four corners (`点击左上角的关闭按钮`,
`右上角的关闭按钮`, `左下角的关闭按钮`, `右下角那个关闭按钮`, plus a polite
`请帮我点…` lead-in), the four edges (`最上面` / `最下面` / `最左边` /
`最右边`), two synonyms (`最上方`, `右侧`), a list of `下载` rows with
`最上面` / `最下面`, a single control, a disabled extreme control that is
skipped, and a `保存` next to a similarly named `保存草稿` that must not win.
Five guard cases must abstain: equal top/left extremes on a 2x2 grid, a bare
`点击关闭按钮` with no direction, a wrong name, and a role mismatch
(`关闭链接` against buttons). The remaining case checks that a disabled
extreme control is skipped and a unique enabled answer is still chosen.

With the fix, the expected summary is 17 resolved, 5 abstained and 0 wrong
target. On main before it, the same script reports 1 resolved, 21 abstained and
0 wrong target: a spatial word in front of a button name was only accepted as a
benign prefix, so with several same-name controls the resolver always tied and
abstained instead of reading the requested corner or edge.

The cases are synthetic and verify target parsing only. They do not estimate
grounding accuracy on real accessibility trees.
