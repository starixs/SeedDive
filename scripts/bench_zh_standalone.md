# Chinese standalone requests with bare 点 verbs

Measure how many spoken Chinese click requests open a standalone task when the
realtime session is idle, through `standalone_request` in
`freefall/live/hosted_tasks.py`. Run from a checkout with the Freefall
environment active:

```sh
python scripts/bench_zh_standalone.py
```

This calls the real `standalone_request(..., scoped=True)` on text only. It
opens no screen, uses no network, model, key or input device, and always exits
0. The JSON lists every phrase with whether it was accepted, plus a summary
with two pairs of counts:

- `requests_accepted` / `requests_total`: 20 spoken requests that name an
  explicit target and must be accepted.
- `fragments_accepted` / `fragments_total`: 12 fragments, questions and
  negated phrases that must stay out of a new task.

The default set covers the verb spellings Chinese speakers actually use for
clicking — `点`, `点一下`, `点开`, `轻点` — next to the forms the list already
had (`点击`, `单击`, `双击`, `按下`, `按`, `选择`), with and without polite
lead-ins (`帮我`, `请`, `再`, `然后`) and with a scoped location (`在对话框`).

With bare 点 verbs read as click verbs, the expected summary is 20 of 20
requests accepted and 0 of 12 fragments accepted. On main before the fix, the
same script reports 6 of 20 accepted and 0 of 12 fragments accepted: every
`点`/`点一下`/`点开`/`轻点` request is rejected, including `点保存`, while
`点击保存`, `单击保存`, `双击保存`, `按下回车`, `按保存` and `选择保存` pass.

The cases are synthetic and verify request classification only. They do not
estimate recognition accuracy on real speech transcripts.
