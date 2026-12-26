# Choice scoring uses only the visible name

Measure whether `LocalDecider` scores the visible control name or also the
list number, role and current value in the numbered options the live resolver
sends (`1. AXButton '保存' = '发送'`). Run from a checkout with the Freefall
environment active:

```sh
python scripts/bench_choice_visible_name.py
```

This calls the real `LocalDecider.decide` on in-memory questions. It opens no
screen, uses no network, model, key or input device, and always exits 0. The
JSON lists every case with the selected option and the expected one, and a
summary with three exclusive outcomes: `correct`, `abstained` (`none of these`
or a clarification option, so Live asks again or falls back instead of
clicking) and `wrong_target`.

The default set has ten cases: three `decoy` cases where the spoken text only
matches an element's current value (`点击最终版` against a field whose value is
`最终版`, `点击草稿` against `草稿`, and `点击发送` against a Save button whose
value is `发送`), and seven `guard` cases where visible names must keep winning
(`点击名称` / `点击备注` against the same two fields, a whole label over a
longer option, a digit inside a name, a single-character CJK label, a
value-decorated name and an unrelated request).

With the fix, the expected summary is 10 correct, 0 abstained and 0 wrong
targets (3/3 decoys abstain through `none of these`, 7/7 guards pass). On main
before it, the same script reports 7 correct, 0 abstained and 3 wrong targets:
all three decoys pick a control because its value contains the spoken words.
In the live resolver's chooser tier, the same leak lets `blue send file` pick a
`Store` button whose value is `Send` instead of abstaining.

The cases are synthetic and verify choice scoring only. They do not estimate
grounding accuracy on real accessibility trees or speech transcripts.
