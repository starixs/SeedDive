# Chinese standalone requests: multi-character verbs keep their target

Measure how `standalone_request` in `freefall/live/hosted_tasks.py` splits a
Chinese action verb from its target. A bare multi-character verb such as
`点击` (click), `点开` (open), `按下` (press) or `切换到` (switch to) has no
target and must stay a fragment, while the same verb followed by a name must
still open a standalone task. Run from a checkout with the Freefall
environment active:

```sh
python scripts/bench_zh_standalone_verbs.py
```

This calls the real `standalone_request(..., scoped=True)` on text only. It
opens no screen, uses no network, model, key or input device, and always exits
0. The JSON lists every phrase with whether it was accepted, plus a summary
with two pairs of counts:

- `requests_accepted` / `requests_total`: 24 spoken requests that place an
  explicit target after the verb and must be accepted.
- `fragments_accepted` / `fragments_total`: 19 bare verbs, polite lead-ins and
  scoped phrases with no target left, which must stay out of a new task.

The default set covers the longer verb spellings that share a prefix with a
shorter one (`点击`/`点`, `点开`/`点`, `按下`/`按`, `切换到`/`切换`), with and
without polite lead-ins (`帮我`, `麻烦`, `请`, `再`) and with a scoped location
(`在对话框`).

On main before the fix, the regex tries the shorter verb when the longer one
is left without a target: `点击` becomes verb `点` plus target `击`, `点开`
becomes `点` plus `开`, `按下` becomes `按` plus `下`, and `切换到` becomes
`切换` plus `到`. The script reports 24 of 24 requests accepted but 9 of 19
fragments accepted: `点击`, `点开`, `按下`, `切换到`, `帮我点击`, `麻烦点开`,
`请按下`, `再切换到` and `在对话框点击`.

With the verb matched longest-first without regex backtracking, the expected
summary is 24 of 24 requests accepted and 0 of 19 fragments accepted.

The cases are synthetic and verify request classification only. They do not
estimate recognition accuracy on real speech transcripts.
