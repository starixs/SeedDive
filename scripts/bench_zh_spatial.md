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

The default set has twenty-seven cases. Twenty-one resolve to the expected
control: the four corners (`点击左上角的关闭按钮`, `右上角的关闭按钮`,
`左下角的关闭按钮`, `右下角那个关闭按钮`, plus a polite `请帮我点…` lead-in),
the four edges (`最上面` / `最下面` / `最左边` / `最右边`), two synonyms
(`最上方`, `右侧`), a list of `下载` rows with `最上面` / `最下面`, a single
control, a disabled extreme control that is skipped, and a `保存` next to a
similarly named `保存草稿` that must not win. A spoken `按钮` role excludes a
same-name `AXLink` or `AXTab` on the right, and a corner whose candidates share
one row one pixel apart resolves in both input orders.

Six guard cases must abstain: equal top/left extremes on a 2x2 grid, a bare
`点击关闭按钮` with no direction, a wrong name, a role mismatch (`关闭链接`
against buttons), a fuzzy partial name (`最右边的下载链接` against two `取消下载`
links, which must stay a miss like on main instead of clicking the opposite
action), and corner candidates sharing the rightmost extreme on one row.

With the fix, the expected summary is 21 resolved, 6 abstained and 0 wrong
target. On main before it, the same script reports 1 resolved, 26 abstained and
0 wrong target: a spatial word in front of a button name was only accepted as a
benign prefix, so with several same-name controls the resolver always tied and
abstained instead of reading the requested corner or edge. An earlier revision
of this change failed the last three guards (opposite action, mixed role and
one-pixel corner jitter); the spatial retry now requires the exact visible name,
narrows the spoken role before ranking, and groups overlapping rows for
corners.

The cases are synthetic and verify target parsing only. They do not estimate
grounding accuracy on real accessibility trees.
