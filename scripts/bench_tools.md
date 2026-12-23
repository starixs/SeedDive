# Offline tool trace scoring

Run in Freefall's Python environment from a checkout.

```sh
python scripts/bench_tools.py
python scripts/bench_tools.py --replay tests/fixtures/bench/tool-traces.jsonl
```

The first command checks the scorer against twelve labeled controls. The
second scores the same file as observations and returns 1 because seven
intentionally fail. A user replay ignores all `expected_errors` labels.
Exit 2 indicates a malformed input. Output includes failures by route,
the number of traces involving each tool, and a result for every case.
A trace can involve multiple tools or fail for several reasons.

The runner reads the Live tool declarations and the schema of the local
Freefall MCP server. It never starts a server, opens a session, executes
commands from the file, or invokes external tools. This tests the recorded
contract and outcome. It does not establish that a live client can perform
the same operation.

## Normalized JSONL

Use synthetic traces. Each line has a unique case `id`, a `route` (live,
mcp or fixture), allowed `paths`, observed `events`, optional `initial`
state, and the required final `goal`. Do not feed raw sessions to this
script. A missing call ID or unavailable state observation cannot be
reconstructed from model prose.

- A path lists tool names and exact arguments in accepted call order.
  Provide multiple paths for equivalent workflows, or `[[]]` when no
  tool should be called. An optional `value` checks the returned data.
  A path with `"value": null` requires an explicit null in the reply.
  Omit `value` from the path to accept any reply payload.
  `after_previous_result` requires all earlier calls to finish first.
- A call event supplies `id`, `kind: "call"`, `tool` and `args`. Its
  terminal event has the same ID and kind result, cancel, denied or error.
  The default expected outcome is result. Replies may arrive out of order.
- The fixture can report one independent `effect` per call with a `set`
  object. The scorer applies these field changes to an in-memory copy of
  the initial state. A result claiming success never changes it. Late
  effects after denial or cancellation fail, as do duplicate effects.
  Put read-only tool names in the optional `read_only` list.
- The fixture route is read-only. To add another local query, register
  its argument schema alongside `lookup_record` in `registry` and add
  matching and mismatching synthetic traces. Test schemas are code-owned.
  A trace can never provide executable handlers or schema URLs.

See [the examples](../tests/fixtures/bench/tool-traces.jsonl) for alternative
paths, out-of-order replies, wrong record IDs and an acknowledged action
whose target field never changed. The JSON summary omits argument values
and tool reply bodies. Keep case IDs free of private information.

## Strictly sequential planner tools

If an adapter executes one tool at a time and emits no call IDs, use
`serial` instead of `events`. Supply the already parsed name and arguments
with the recorded outcome, optional value and optional observed effect.

```json
{"id":"serial-read","route":"fixture","paths":[[{"tool":"records.lookup","args":{"record_id":"R2"}}]],"serial":[{"name":"records.lookup","arguments":{"record_id":"R2"},"outcome":"result"}],"goal":{}}
```

The scorer labels these rows `position_only`. Temporary indices are scoped
to one trace. They do not prove anything about out-of-order replies or
redelivery after a reconnect. Do not mix this format with event IDs. Use
only trusted fixture observations, never raw tool output as instructions.
