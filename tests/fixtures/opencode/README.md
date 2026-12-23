# opencode fixtures

Recorded from **opencode 2.2.5** against a public OpenAI-compatible stub model, on Windows. The stub
scripts the model's answers and reports one input and one output token per request, so the token
counts are small; no real model and no credential was used.

Each stream is the standard output of one call:

```
opencode run --standalone --auto --format json --model <provider/model>[#<variant>] \
  --agent <name> --title <title> < <prompt-file>
```

with the per-call agent in `OPENCODE_CONFIG_CONTENT`, a private home (`HOME`, the `XDG_*` folders,
`OPENCODE_DB`, `OPENCODE_CONFIG_DIR`) and `<workdir>`, a git work tree, as the working folder.
opencode ends these lines with CRLF on Windows; the files hold them with LF. Paths are written as
`<home>` and `<workdir>`.

| File | What the call did |
|---|---|
| `text-only.jsonl` | one step, one text answer |
| `write-then-answer.jsonl` | a `write` call, then a text answer |
| `error-404.jsonl` | the provider answered HTTP 404 (exit 1) |
| `killed.jsonl` | a `shell` call, then the process tree killed during the next one (exit 1) |
| `multi-step.jsonl` | a `read` call, a `subagent` call, a text answer; prices declared |
| `priced.jsonl` | a `read` call and a text answer, with prices declared for the model |
| `truncated.jsonl` | derived: `multi-step.jsonl` cut off in the middle of its last object |
| `non-json-line.jsonl` | derived: `text-only.jsonl` with a line that is not JSON before its last event |

A subagent's own events are not in the parent's stream, so the token and cost sums of a stream
leave the subagent out.

`store.sql` is a text dump of the columns a reader of the call's private database reads
(`session_v2` and `session_message`), from the database behind `multi-step.jsonl`: one session
and its child. `seq` orders the messages within a session.

A new pinned opencode version records these again.
