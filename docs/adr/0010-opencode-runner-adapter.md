# ADR-0010 — A second runner adapter, opencode, chosen by a registry and held to local model servers

- **Status:** Accepted
- **Date:** 2026-12-23
- **Amends:** ADR-0001 (the "exactly one adapter" of its decision) and ADR-0004 (its isolation
  invariant, which now has a form per adapter)

## Context

ADR-0001 put every model call behind a `Runner` protocol so that fathom would not be tied to one
command line, and shipped one adapter, `claude-cli`. Until a second one existed the claim was
untested, and parts of the engine outside the protocol had grown around Claude Code: the plan priced
every arm at its per-spawn cap, a run always read the Claude login, the arming check read Claude's
init event, and an arm's `adapter` value was never read, so any value ran on `claude`.

opencode's `run` command can be driven the same way: a prompt in, an event stream out. It differs in
what it can promise. It has no spending cap and no turn limit, announces nothing at its start, reads
configuration from the folders above its working folder, names its tools differently, and keeps what
a call consumed in a database. It talks to any provider, and no provider has been chosen for paid
opencode arms.

## Decision

**A registry of adapters beside an unchanged protocol.** `Runner`, the strategies and the judge do not
change. `src/fathom/adapters/registry.py` holds one entry per adapter with what it can do: the
scenario tables it honours, whether it enforces a per-spawn cap, whether it uses the Claude login,
its pre-flight, its arming and smoke probes, and its rule on providers. The command line reads that
entry instead of branching on a name. An `adapter` value that is not in the registry is refused
before planning, and so is an arm that declares what its adapter does not support.

**opencode arms run only against model servers on this machine.** Every provider an operator declares
must have a base URL on `127.0.0.1`, `localhost` or `::1`, in the one key that was measured; any other
key of a provider entry is refused, since it might carry a second address. An arm's model must name a
provider and a model of that file. The rule is checked before planning and again before the first
spawn. While it holds, an opencode call asks no provider that bills, which is why an adapter without a
cap is acceptable. Lifting it is a decision of its own.

**Isolation has a form per adapter.** The invariant of ADR-0004, that nothing of the person's own
configuration reaches an arm and that tools are denied by default, holds for both. For opencode it is
kept by:

- a private home for each call, with what opencode reads there made anew before each attempt;
- an environment made from a list of allowed names, not the host's less a list of denied ones;
- one agent whose permissions deny everything the arm does not allow, checked before every spawn
  against the one form that was measured to hold, because opencode ignores a form it does not know
  without a word;
- a refusal when opencode configuration lies in the workspace, above it or in the machine's folder;
- a refusal of every release but the measured one.

**What an opencode row and command line say:**

- `effort` is sent as a variant of the model. Dropping it would make two arms that differ only in
  effort identical.
- `--auto` stays on the command line, since every recorded measurement used it. The permissions hold
  the tools, not the absence of that flag.
- `usage` keeps the key names the reports already sum, with keys of its own for what only opencode
  gives. `cost_source` gains the value `configured`: opencode multiplied tokens by a price the
  operator declared.
- The copy of the raw event stream under `FATHOM_STREAM_DIR` is written by each adapter's own code;
  the helpers the two share stayed a pure move.

## Alternatives considered

- **Widen the `Runner` protocol** with the capabilities. Every test double and every caller that
  brings its own runner would change, for facts that do not depend on a call.
- **Branch on the adapter's name where it matters.** Fewer lines today, but no single place would say
  what an adapter can prove or enforce, and a third adapter would have to find every branch.
- **Allow any provider and warn.** A run without a cap against a provider that bills has no upper
  bound, and a warning is not one.
- **Turn off opencode's project configuration** with its own switch instead of refusing it. The
  switch also hides the workspace's `AGENTS.md`, so the arm would silently receive less.
- **Allow subagents.** A child session does not inherit its parent's permissions, and the event
  stream leaves its consumption out.

## Consequences

- ADR-0001's claim is exercised: a second command line runs behind the same protocol. Its decision now
  reads "one adapter per registry entry"; the rule that no code outside `adapters/` starts a model is
  unchanged.
- `fathom smoke` covers `claude-cli` only. For opencode the check of ADR-0004's invariant on a real
  process is `tests/test_opencode_stub.py`, run by hand against a scripted model server; hosted CI
  skips it.
- What an opencode arm cannot do, and what makes it hard to compare with a Claude arm, is listed in
  [`docs/adapters/opencode.md`](../adapters/opencode.md). A change that closes or opens one of those
  changes that page.
- A new opencode release needs its measurements again: the recorded streams, the permission form, the
  database's columns, and the live test. Until then it is refused.
- Before a real provider: a cap in fathom's own process, a smoke gate, and a provider key kept out of
  gate commands.
- New invariant: **a capability an adapter lacks is declared in the registry and refused or stated,
  never ignored**. A review-checklist item for any new adapter.
