# Arms on opencode

What an arm with `adapter = "opencode-cli"` does, and what it does not do that a `claude-cli` arm
does. How to write one is in the authoring guide
([`arming.md`](../../skills/fathom-eval/reference/arming.md), section 10, "Arms on opencode");
why the adapter has this shape is in
[ADR-0010](../adr/0010-opencode-runner-adapter.md).

Everything here was measured on **opencode 2.2.5, on Windows, with a scripted model server** that
counts one input and one output token per request. No real model has been run through this adapter,
and no opencode has been started on Linux or macOS. Where a statement rests on less than a
measurement, it says so.

## What the operator sets

| Variable | What it names |
|---|---|
| `FATHOM_OPENCODE_PROVIDERS` | A JSON file with the one key `providers`, in opencode's own form. Required. |
| `FATHOM_OPENCODE_BINARY` | The opencode executable. Without it, `opencode` on `PATH`. A batch file is refused. |

A provider entry may hold `name`, `env`, `package`, `settings` and `models`; `settings` holds
`baseURL` alone, and a model `name` and `cost`. Any other key is refused. `env` lists the variables
that carry the provider's key, so the file holds no secret. The file does not enter `config_hash`:
changing a price or a server does not start an arm's history afresh.

```json
{"providers": {"local": {
  "name": "Local",
  "env": ["LOCAL_MODEL_KEY"],
  "package": "@opencode/ai/providers/openai-compatible",
  "settings": {"baseURL": "http://127.0.0.1:8080/v1"},
  "models": {"small": {"name": "Small", "cost": {"input": 3, "output": 15}}}
}}}
```

## What a call gets

- **A private home**, made under the temporary folder for the call and removed after it: `HOME`,
  the `XDG_*` folders, opencode's configuration folder and its database. Every attempt of a call
  uses the same home. Before each attempt everything opencode reads there is made anew, except the
  database, which holds what the earlier attempts consumed.
- **A list of the host's variables**, not the host's environment: the system's own, `PATH`, the
  temporary folders, `APPDATA` and `LOCALAPPDATA`, the locale and time zone, the proxy variables,
  and the ones a provider names in `env`. On Linux and macOS also `USER`, `SHELL` and `TERM`. An arm
  that needs another declares it in `[env]`, which enters `config_hash`.
- **One agent whose permissions deny everything** the arm does not allow. The same rules also stand
  at the top level of the configuration, so they hold for every agent opencode knows.
- **The arm's context file**, as an entry of `instructions` that names a copy in the private home.
  It is added to opencode's own system text, which stays.
- **The version check.** Before a call's first prompt, the executable is asked for its version in
  that home, and any other than 2.2.5 is refused: another release may ignore this form of the
  permissions without a word.

## What is refused

Before anything is planned, in a dry run too: a tool name that is not one of the seven keys, a tool
specifier, a model that is not written `provider/model`, an effort beside a model that already
names a variant, `[plugins]`, `[settings]`, and an `[env]` that sets a variable the adapter sets
itself (`OPENCODE_*`, `XDG_*`, `HOME`, `USERPROFILE`, `PWD`, `NO_PROXY`).

Before a run plans (exit 1), and again before each call (the run stops with exit 10): a providers
file that breaks the rules above, a base URL off this machine, a provider or model the file does not
declare, a named variable that is not set, a missing executable, and opencode configuration in
reach.

**Opencode configuration in reach** is `opencode.json`, `opencode.jsonc`, `.opencode` or `.agents`
in the workspace or in any folder above it, or the machine's own opencode folder
(`%ProgramData%\opencode`, `/etc/opencode`, `/Library/Application Support/opencode`). opencode reads
them whatever its home says, and an agent file there replaces its system text. That was measured
for `opencode.json` and `.opencode`; the other names were read in the executable. So a bank whose
fixtures carry one of these cannot run an opencode arm, and neither can a machine that has one above
its temporary folder, until the file is moved or `TMPDIR`, `TEMP` and `TMP` name a folder without one
above it. opencode's own switch for ignoring such files is not used, because it also hides the
workspace's `AGENTS.md`.

## What a Claude arm has and an opencode arm does not

### Spending and stopping

- **No cap on a spawn.** `opencode run` takes no budget and no turn limit, and fathom enforces none
  in their place: `--max-spawn-usd` and a task's `max_turns` have no effect on these arms. The time
  limit (`[limits] trial_timeout_s`) is the only bound of a call. The plan's ceiling leaves these
  arms out and says so. `--max-run-usd` still works between trials, but with no cap there is no figure
  to count for a spawn of unknown cost: the run halts before the next trial (exit 14), unless
  `--allow-unknown-cost` is given, and then only the known part of such a cost counts.
- **Only model servers on this machine.** The base URL must be on `127.0.0.1`, `localhost` or
  `::1`, so no call of an arm asks a provider that bills, unless the server there passes requests on.
- **That rule covers the model request alone.** An arm that allows `webfetch`, `websearch` or
  `shell` gives its agent tools that can leave the machine.
- **No smoke gate.** `fathom smoke` starts `claude` only. For opencode the check on a real process
  is the test module `tests/test_opencode_stub.py`, which the engine's developers run by hand
  (`CONTRIBUTING.md`).
- **A model server that keeps answering 503 is slow to fail.** opencode repeats the request by
  itself, 11 requests in about a minute, and then exits with 1. fathom takes that for a passing
  fault and makes up to three attempts, each of which repeats opencode's own retries: about 33
  requests and several minutes for one call (the count of one attempt was measured, the total is
  that times three) before the run is an error.

### Arming and treatments

- **Arming proves the configuration, not what the model received.** opencode announces nothing when
  it starts, so the check reads what the call was given: its configuration, its environment and the
  context copy's hash.
- **`[plugins]` and `[settings]` arms are refused.** `[context]` and `[env]` are the treatments an
  opencode arm can carry.
- **An `[env]` template sees the short list.** `${NAME}` of a host variable that is not on it is
  empty; the arming check fails such an arm and names the variable.

### Tools

- **Claude Code's tool names are not accepted.** The keys are opencode's: `read`, `edit`, `grep`,
  `glob`, `shell`, `webfetch` and `websearch`.
- **No rule per command.** A specifier such as `Bash(git diff:*)` has no counterpart; `shell` is
  allowed whole or not at all.
- **`edit` always brings `write`, and `opencode_worktree_remove` with it.** Denying `write` alone
  also takes `edit` away, so `write` is not a key.
- **`skill` stays offered** to the model, whatever an arm denies.
- **No subagents.** A child session does not inherit the permissions of the agent that starts it,
  and the event stream does not carry what it consumed, so an arm that names `subagent` is refused,
  and a call to it finds no such tool.
- **The folders outside the workspace are denied to the file tools only.** A `shell` command can
  name any path the user can reach.

### Comparing the two harnesses

An arm on opencode against an arm on Claude Code compares more than the two programs:

- **The environment.** An opencode agent sees the list above; a Claude agent sees the host's
  environment less a few names. A tool that a host variable configures works in one and not in the
  other.
- **Instruction files.** The workspace's `AGENTS.md` reaches an opencode call and its `CLAUDE.md`
  does not. A bank whose fixtures carry a `CLAUDE.md` gives its Claude arms context that its
  opencode arms lack. (opencode also reads an `AGENTS.md` in its configuration folder; in a private
  home there is none.)
- **`turns`** counts opencode's model steps, not Claude Code's turns.
- **Tokens** may not mean the same. opencode counts input without the cached part and output without
  reasoning, which has its own key, `usage.reasoning_tokens`. How a real provider fills these is
  not known.
- **`effort`** becomes a variant of the model (`provider/model#low`). On the scripted server it
  arrived as `reasoning_effort`; what a real model does with it was not measured.

### Consumption and reports

The row's fields are in the [ledger contract](../ledger-contract.md), "Run rows of opencode arms".

- **`cost_source = "configured"` is not a bill.** opencode multiplied the tokens by the prices in
  the providers file. Without prices the cost is unknown (`"none"`).
- **A stopped call has an unknown cost.** When the time limit ends a process, or something else
  does, before its stream shows the end of its run, a step may have been open. The numbers read stay
  in the row and the reports treat the cost as unknown.
- **The numbers come from opencode's database, in the form of 2.2.5.** When it cannot be read or has
  another form, they come from the event stream (`usage_source = "stream"`), which leaves out every
  session but the main one. No arm of this release starts another: subagents are refused, and the
  fixed title saves the call that would write one. A database that another process still holds,
  such as one that was just stopped, is tried again for up to three seconds before the stream is used.
- **An arm with a shell can write to that database.** Texts in it are checked against what fathom
  knows and never passed on, but a number changed to another possible number cannot be told.
- **The scorecard's MCP-call counts are empty**: they read Claude Code's stream events.
- **An arm has no model tier in the calibration views** unless its name carries a Claude family's
  (`haiku`, `sonnet`, `opus`, `fable`), which is the only thing they read it from.

### What reaches past the call

- **A provider's key reaches gate commands.** A gated arm's gate runs with the host's environment
  less fathom's own variables and a few of Claude's, so the variable a provider names in `env` is
  in it, and code the agent wrote can read it. Harmless with the made-up key of a local server; to
  be closed before a real key is used.
- **opencode leaves files in the temporary folder.** It unpacks libraries (`.bun-*`) and makes a
  folder `opencode` there, outside the private home, and fathom does not remove them.
