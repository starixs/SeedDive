# Chinese whole-label choice in the offline decider

Measure how `LocalDecider` chooses between synthetic options when a visible
label sits directly against Han characters in a Mandarin request. Run from a
checkout with the Freefall environment active:

```sh
python scripts/bench_zh_label_boundary.py
```

This calls the real `LocalDecider.decide` on in-memory questions. It opens no
screen, uses no network, model, key or input device, and always exits 0.
The JSON lists every case with the selected option and the expected one, and
a summary with two exclusive outcomes:

- `correct`: the requested option was selected.
- `wrong_target`: a different option was selected. Every `wrong_target` here
  is a pick of the first listed distractor, so Live would click or report the
  wrong control.

The default set has 19 cases. Twelve request cases put the expected option
behind a distractor that shares a sub-phrase with it: a CJK name inside a
fuller Chinese request (`点击项目2`, `打开保存`, `项目2按钮`), including
an AX role-prefixed option (`Button '项目2'`) and a Latin name next to Han
characters (`点击Save`, `点击Download`). Seven guard cases keep the old
boundary rules: a label inside a longer number (`项目2` in `项目20`) or a
clean space-separated request (`点击 Save As`) must still choose correctly.

With the fix that treats only non-CJK word characters as label edges, the
expected summary is 19 correct and 0 wrong targets (12/12 requests, 7/7
guards). On main before it, the same script reports 7 correct and 12 wrong
targets: every request case ties on shared bigrams and returns the first
listed option, while all seven guards already pass.

The cases are synthetic and verify choice scoring only. They do not estimate
recognition accuracy on real accessibility trees or speech transcripts.
