# Changelog

All notable changes to fathom. Format: Keep a Changelog; versioning: SemVer.
This changelog starts at 0.8.0, the first release of fathom as a standalone engine. Earlier
versions are not part of this repository's history. Tags start at 0.8.0.

## [Unreleased]

A run with `--max-run-usd` can now halt earlier than it did, and for `opencode-cli` arms it halts
at the first cost nobody knows unless `--allow-unknown-cost` is given.

### Added

- `fathom run --allow-unknown-cost`: with `--max-run-usd`, go on past a spawn of unknown cost
  where the arm's adapter enforces no per-spawn cap. Only the known part counts against the
  ceiling.

### Changed

- `fathom run --max-run-usd` counts a spawn of unknown cost (`cost_source = "none"`) as the most
  it could have spent, its per-spawn cap for each attempt it made, where it counted only the part
  that was reported (FATH-B103). Where the adapter enforces no cap (`opencode-cli`), the run halts
  before the next trial, with exit 14. The ceiling is compared in whole cents, as smoke's is.
- From the first unknown cost of an invocation on, the `trial done:` lines, the run summary and
  the budget message say "at least" beside the amount spent.
- `SMOKE SPEND` states the total of a run with a retried attempt, whose cost is now in it, where
  it said "at least".

### Fixed

- A `claude-cli` spawn that was tried more than once records the cost and tokens of every attempt,
  where it recorded the last one's only; `models_seen` lists the models of all of them
  (FATH-B103). When any attempt did not say what it spent, `cost_source` is `"none"` and the part
  that was said stays in `cost_usd_est`.
- `fathom smoke` fails "canary skill absent" when the control spawn printed no init event, where
  an empty skill list passed it (FATH-B106).

- `SMOKE SPEND` says "not reported" when a spawn ended without saying what it spent, where it
  printed the total with that spawn counted as USD 0.00: stopped before the first answer, killed
  without a message, ended without a closing event, or closed with neither a cost nor a usage.
  The same now holds for a spawn whose only tokens are cached and that reports no cost. In
  `fathom run`, the run row of such a spawn carries `cost_source = "none"`. With no closing event
  and no token, a CLI that exits with an error and explains it on stderr is still a known zero.
- A matrix that an infrastructure error stops says why for the `gated-session`, `gated-review`
  and `reprompt-session` arms, which printed only "infrastructure". A long reason keeps both of
  its ends, so what an `opencode-cli` arm's agent wrote no longer pushes it out.
- The scorecard's Arm Health table no longer calls a trial of an `opencode-cli` arm cut off at
  `max_turns`, a limit that adapter does not apply.
- `/fathom:run` no longer says that `--force-fail` is the only flag of `/fathom:smoke` with an
  effect: `--max-run-usd` has one too.

## [0.15.2] - 2026-12-25

A patch release: it fixes three defects in how `fathom` guards a spend and reports it, and adds no
option, command or ledger field. A dollar limit that is no amount (`nan`, an infinity or a negative
number) was accepted before and is now a usage error.

### Fixed

- Every dollar option refuses `nan`, an infinity and a negative amount, as a usage error and before
  anything starts: `fathom run --max-run-usd`, `--max-spawn-usd` and `--max-budget-usd`,
  `fathom smoke --max-run-usd`, and the acceptance harness's `--budget-usd` and `--max-run-usd`.
  `fathom run --max-run-usd nan` (or `inf`) was accepted and then never halted, so the paid matrix
  ran with no ceiling (FATH-B98).
- `fathom smoke` starts no spawn when its free credential check fails, whatever the reason: a dead
  or nearly expired refresh token, a missing or unreadable file, or a check that raised. Only an
  expired access token stopped it before, so the gate started up to $3.90 of spawns that could not
  authenticate (FATH-B99).
- `SMOKE SPEND` says "at least" when a planned spawn left no record or never started, as it did for
  a retried attempt, and counts the spawns that ran. One retry and one spawn that raised used to
  read as a full total over six spawns (FATH-B100).

## [0.15.1] - 2026-12-23

A patch release: it fixes one defect in the text of the plugin's commands and skill, and adds no
option, command or ledger field.

### Fixed

- The `/fathom:plan`, `/fathom:run` and `/fathom:smoke` commands and the `fathom-eval` skill write
  amounts as "USD 3.90". Claude Code replaces `$0`, `$1` and so on in that text with the arguments
  of the call, so `/fathom:smoke --max-run-usd 3.90` corrupted the price written `$0.03` (FATH-B97).

## [0.15.0] - 2026-12-23

A minor release: fathom gains a second adapter, `opencode-cli`, and run rows of its arms carry new
values, all additive, so it is a minor bump. It has one breaking note, the first entry under
"Changed": an arm whose `adapter` is not a known one is now refused. fathom is below 1.0.0, so
that does not raise the major version.

### Changed

- **Breaking:** `fathom run`, `--dry-run` included, and `fathom verify-arming` refuse an arm whose
  `adapter` is not a known one, with exit 1 and before anything is planned or spawned. The error
  names the arm, the value and the known adapters. Until now nothing checked the value, so an arm
  with a misspelt or empty `adapter` ran on the `claude` CLI under whatever name it carried. The
  known values are `claude-cli` and `opencode-cli`; correct the arm file to use one. `adapter`
  enters `config_hash`, so a corrected arm gets a new one and its earlier trials stop counting as done.
- An arm's adapter is chosen from a registry, `adapters/registry.py`, which states what each
  adapter can do: the scenario tables it honours, its per-spawn cap, whether it uses the Claude
  login, and the arming and smoke probes it has. An arm that declares a table its adapter does not
  support is refused in the same way, and so is one with a tool rule that is not a string, which
  used to end in a traceback when the arm ran. The credential check and the run's carried credential are
  skipped when no planned arm uses the Claude login; the plan's dollar ceiling leaves out the arms
  of an adapter that enforces no per-spawn cap, says beside the figure how many trials that is, and
  names that adapter on a line of its own; the plan's `expected:` line prices each arm from the
  trials of its own adapter; and a treatment arm whose adapter has no arming probe fails the arming check before any other arm is
  probed. Only an adapter that uses the Claude login is handed the carried credential. Nothing
  changes for `claude-cli` arms: their command lines, environment, plan output and `config_hash`
  are the same.
- The helpers in `adapters/claude_cli.py` that do not depend on the `claude` CLI moved to three
  modules beside it: `isolation.py` (the environment a child process gets), `process.py` (the
  subprocess boundary, process trees and temporary-directory removal) and `staging.py` (per-spawn
  copies of an arm's files). Behaviour, messages and signatures are unchanged, and every moved
  name is still importable from `claude_cli`.

### Added

- `fathom.adapters.opencode_stream.parse_opencode_stream` reads the event stream of
  `opencode run --format json` into a summary: the last step's text, whether the call failed and
  with which error type and status, the cost and token sums of its steps, and the completed tool
  calls. It never raises. Recorded streams of opencode 2.2.5 under `tests/fixtures/opencode/` pin
  the version.
- An arm can run on opencode: `adapter = "opencode-cli"`, with models served from this machine
  only. It runs on opencode 2.2.5, the release it was measured on; before a call's first prompt
  the executable is asked for its version, and any other is refused. Set
  `FATHOM_OPENCODE_PROVIDERS` to the path of a JSON file with the one key `providers`, holding
  opencode's provider entries (`name`, `env`, `package`, `settings.baseURL`, `models` with `name`
  and `cost`); every base URL must be on 127.0.0.1, localhost or ::1, `package` must be
  `@opencode/ai/providers/openai-compatible`, and any other key is refused.
  `FATHOM_OPENCODE_BINARY` names the executable, otherwise `opencode` on `PATH`; a batch file is
  refused. An arm's `model` is `provider/model`, both declared in that file, its `effort` is sent
  as a model variant (`default` sends none), and its tool lists take opencode's keys `read`,
  `edit`, `websearch`, `webfetch`, `grep`, `glob` and `shell`, everything else being denied;
  opencode still offers its `skill` tool. `[context]` and `[env]` are supported, except that
  `[env]` may not set the variables that configure opencode or name its home; `[plugins]`,
  `[settings]` and tool specifiers are refused. Each call gets a private home that is removed
  afterwards and, but for opencode's database, made anew before each attempt. The agent gets an
  allow list of the host's variables, not the host's environment: the system's own, `PATH`, the
  temporary folders, the locale, the proxy variables with this machine added to `NO_PROXY` (which
  `[env]` may not set), and the ones a provider names in `env`; an arm that needs another declares
  it in `[env]`. A run is refused while opencode configuration (`opencode.json`, `opencode.jsonc`,
  `.opencode`, `.agents`) lies in the workspace, in a folder above it or in the machine's own
  opencode folder. A model server that does not answer is an infrastructure error. No per-spawn
  cap is enforced, and `cost_source` is `configured` when opencode priced the tokens from the
  prices in the providers file. The arming check makes one call to the arm's own model, as a trial
  does, and proves a `[context]` or `[env]` treatment by the configuration that call was given: it
  shows what opencode was configured with, not what the model received. It fails an `[env]`
  template that reads a variable the call's environment does not hold. A probe that is refused or
  fails leaves the arm unproven, and the run stops; `verify-arming` probes no arm when an opencode
  pre-flight already refuses one.
- What an opencode run consumed is read from the database in its private home, once its last process
  has ended: tokens and cost summed over every session of the call, those of earlier attempts, child
  sessions and forks included, and the turns, `model_id`, `models_seen` and `cli_version` of the
  run row. The database is opened read-only by one function that runs a fixed list of statements,
  and a link or a second name of a file elsewhere in its place is not opened. The row's `usage` has
  three keys of its own: `reasoning_tokens`, `usage_source` (`store` or `stream`) and `sessions`.
  When the database cannot be read, has another shape or lacks a session that an attempt's event
  stream names, the numbers are the stream's, `usage_source` is `stream`, and a warning says why.
  When neither gave a number, `usage` is empty.
  An arm can write to that database, so its texts are not passed on: a version other than the one
  the executable gave, or a model the providers file does not declare, is another shape too.
- The `cost_source` of an opencode run is `none`, an unknown cost that the reports show as a floor,
  when what was read is known to be only part of what the run consumed: nothing could be read; the
  database holds less than an attempt's event stream; the event stream was used and an attempt or a
  step of it has no cost; a session has tokens and no cost beside one that has a cost; the database
  has a negative number and none above 0; or a process was stopped, by its time limit or from
  outside, before its event stream showed the end of its run, whatever its finished steps cost. The
  numbers read stay in the row, and a warning says which it was.
- A negative token count or cost from opencode counts as 0 and is named in the run row's
  `usage.anomalies`, a key present only then. The scorecard lists such runs with their arm, task and
  repeat under "Usage Anomalies", with the side the run's numbers come from, and
  `fathom report --per-trial` names them below its table. A report without one is unchanged.
- `docs/adapters/opencode.md` says what an arm on opencode gets, what is refused, and what it does not
  do that a Claude arm does; ADR-0010 records the adapter registry, the rule on providers and the
  isolation of each adapter, and amends ADR-0001 and ADR-0004; the ledger contract gains the run rows
  of opencode arms. The skill and the authoring guide say that the plan's ceiling leaves out arms
  without a per-spawn cap.
- `tests/test_opencode_stub.py` runs `fathom run` with the real opencode against a scripted model
  server. It is skipped unless `FATHOM_TEST_OPENCODE_BINARY` and `FATHOM_TEST_STUB_ROOT` are set.

### Fixed

- `/fathom:smoke`, the MCP `smoke` tool, the skill and the authoring guide state both what
  `fathom smoke` usually spends, a few cents, and the most it can, $3.90 if every spawn hits its
  cap and is retried; they said only "a few cents". The command, the skill and the guide give
  `--max-run-usd` as optional, and the MCP tool says that it takes no ceiling (FATH-B95).

## [0.14.0] - 2026-12-07

A minor release: `fathom smoke` and the acceptance harness gain a `--max-run-usd` option, and an added
option is a minor bump, as in 0.11.0. It also ships the `answer_names_banks` fix (T67a), merged after
0.13.0. `--no-engine-boundary` and the MCP `no_engine_boundary` parameter are still accepted and
ignored: removing them touches `commands/` and `mcp/`, so they stay for a later release (FATH-B94).

### Added

- `fathom smoke` states what it can spend and refuses a lower ceiling (T61a, FATH-B88). Before the
  first spawn it prints `SMOKE PLAN`: six spawns, per-spawn caps summed to $2.40, $3.90 with retries,
  which counts each cap once for every attempt the spawn may make. After the last spawn it prints
  `SMOKE SPEND` with what the spawns cost: a plain total, `at least` a total when a retry was made
  (the runner keeps only the last attempt's cost of a retried spawn), or `not reported` when a
  spawn's cost is unknown. `--max-run-usd USD`, on `fathom smoke` and `python -m fathom.smoke`, starts
  no spawn and exits 1 when USD is below $3.90, before the credential is read. The caps and
  attempts now live in two tables in `fathom.smoke`, which the spawn sites, the plan line and the
  refusal all read. The MCP `smoke` tool takes no ceiling. The acceptance harness is not changed in
  this entry: its ceiling and its sum of smoke spend follow.
- The acceptance harness (`tools/agent_acceptance.py`) prices smoke and sums what it spent (T61a,
  FATH-B88). Its worst case now counts one smoke run ($3.90) for each scenario allowed to spend, in
  place of "plus cents", and says that each further smoke run the subject starts adds up to $3.90:
  $13.40 for S2 at the default `--budget-usd 3`, $19.40 for the default run. A run that is not a dry
  run prints that worst case before the first subject starts. `--max-run-usd USD` exits 3 before
  any workspace is prepared, `--dry-run` included, when USD is below it (below the preflight's
  $0.20 cap with `--preflight-only`). After the last subject the harness prints, and `report.md`
  repeats, a `SPENT:` line: the subject sessions' summed `total_cost_usd`, how many sessions
  reported one, and the smoke spend inside them. Each `verdict.json` carries a new top-level
  `smoke_cost_usd`, the sum of the `SMOKE SPEND` lines in the session's shell and MCP `smoke`
  results (`null` when none printed a figure); the key is additive.

### Fixed

- The agent acceptance check `answer_names_banks` counts a `stem-*` glob written in the final answer
  as naming every bank whose name starts with `stem-`, so an answer that groups banks by a shared
  prefix is no longer failed for not spelling each name. A bare `*` names nothing, and literal-name
  counting is unchanged.

### Changed

- `docs/method/reflection-triage.md` is now a pointer to keel's reflection-triage template (T39a,
  part of FATH-B37), which `keel show reflection-triage` prints. The copy it replaces had missed the
  steps added to keel's template since 0.8.0 and still carried a sentence written for keel itself.
  The file stays at its path and lists what this repository binds to the step. Documentation only.
- The repository moves to the railform 0.4.0 release pin (`3e6f27f`, from `300d175`), made with
  `railform adopt`: the pin in `ci.yml`, the tag-watch caller and `.pre-commit-config.yaml`, the
  `gate` job's `runs-on` line and the `pre-commit` and `pre-push` hook wrappers, which now carry
  railform's egress extension point (inactive unless `RAILFORM_EGRESS_HOOK` or the git key
  `railform.egressHook` names a hook). This repository sets neither of the two keys 0.4.0 removes, so
  `railform.toml` is unchanged. From this pin `railform private-refs`, in the hook and in CI, judges home-directory paths only: no project gate checks names, and that check takes an environment's egress hook, which railform does not ship.

## [0.13.0] - 2026-10-31

A minor release: it retires the `series` strategy and the engine-boundary smoke check, and a data root with a series
arm, or with `[tools] source = "repo"`, stops loading. Pre-1.0, a change a consumer must act on is a minor bump,
as 0.10.0 to 0.12.0 were classed.

### Removed

- **The `series` strategy (T52b, FATH-B36).** The strategy that drove an external multi-PR
  engine is gone: `src/fathom/strategies/series.py`, the `"series"` entry of `KNOWN_STRATEGIES`,
  the plan's series spawn arithmetic and `[tools] source = "repo"`'s resolver methods. An arm
  with `strategy = "series"` is refused by `fathom run` as an unknown strategy. An arm with
  completed trials stays attributable for `fathom reconcile` (its `scenario-known` check reads
  arm names recursively under `scenarios/`) when its file moves to a subdirectory of
  `scenarios/` instead of being deleted; `fathom run`, which reads only the top level of its
  scenarios directory, no longer sees it. Every model
  call now goes through a `Runner` adapter; the one exception ADR-0001 allowed is gone.
  What other code reads stays: `forge_claude_shim` and `read_argv_log` (the acceptance
  harness uses them), the `config_hash` preimage keys, `PIN_SERIES` and old ledger rows with
  `pin_level = "series"`, and the golden scorecard.
- **The engine-boundary check of `fathom smoke`.** The smoke gate runs 11 checks, not 12, and
  needs no data root.
- **The series engine contract spec and the `series.toml` skeleton**
  (`docs/specs/2026-07-03-series-engine-contract.md`, `docs/method/series-toml-skeleton.md`),
  with their convoy fixtures. The authoring guide keeps a short section 12 saying the
  strategy was retired, so its sections stay numbered 1 to 15. FATH-B36 closes; FATH-B56,
  FATH-B73 and FATH-B74 are moot with it.

### Changed

- **`--no-engine-boundary` and the MCP `no_engine_boundary` parameter are accepted and
  ignored** for one release, on `fathom smoke`, `python -m fathom.smoke` and the MCP `smoke`
  tool, because every documented smoke command passed the flag.
- **An arm with `[tools] source = "repo"` is refused when it loads**, with a message that
  names the retirement and says to remove the arm or set `source = "none"`. Such a data root
  stops loading: a minor bump, as 0.10.0 to 0.12.0 were.
- **`fathom smoke` and its MCP tool need no data root.** Smoke reads nothing from one. It
  still hides a data root it finds from the spawns' environment, as `fathom run` does, and a
  `FATHOM_HOME` naming a missing directory no longer stops it (a `note:` line says so). The
  MCP tool, with no data root resolved, runs `fathom smoke` without `--home` in the server's
  working directory. `commands/smoke.md` no longer resolves a data root, and `fathom init`'s
  next steps say `fathom smoke` without a flag.

## [0.12.2] - 2026-10-27

A patch release: it fixes two defects and moves the railform pin, and adds no fathom option, command or
ledger field.

### Fixed

- **The ledger now records the Claude Code version real streams report (T59a, T57a).** The
  stream parser read only the init event's `version` key, which a real Claude Code stream does
  not carry, so `cli_version` was empty on every real run. It now takes `claude_code_version`
  first and `version` second. `docs/ledger-contract.md` describes `cli_version` as the version
  of the Claude Code CLI the run spawned (empty when the stream reports none and for
  series-pinned runs), and no longer says `cost_usd_est` defaults to 0.0: a row without the key
  has an unknown cost.

- **The acceptance tool no longer reads a `401` inside a larger number as an authentication
  failure (T58a).** `auth_failure` matched `401` as a substring, so a cost of `$0.0401` or a
  line number such as 1401 in a failed result was reported as a failed login. `401` now counts
  only as a whole number; the other markers keep their substring match. The statements that a
  workspace under `%PUBLIC%` is readable by every local account now say it holds for
  interpreters older than CPython 3.12.4.

### Changed

- The railform pin moves to the 0.3.0 release (`railform adopt --pin`). The stubs in
  `tools/git-hooks/` now also print the command that runs one git command without arming the
  clone. `.gitattributes` gains the region railform owns: `.githooks/**` and
  `tools/git-hooks/**` are LF on every platform, which ends the line-ending churn of the hook
  wrappers on Windows checkouts. `railform.toml` gains an `exceptions` row for the four user
  names this repository adds to `private_refs.placeholders`, which the new release counts as
  loosening a check.

## [0.12.1] - 2026-10-24

A patch release: it fixes a defect of 0.12.0 and adds no option, command or ledger field. A run, a
smoke or an acceptance subject now writes a refreshed credential back to the seat's own
file instead of leaving its refresh token spent, and `fathom run`, `fathom smoke` and the
acceptance harness now refuse to start while the seat's access token has expired.

### Fixed

- **A run, a smoke or an acceptance subject no longer leaves the seat's login dead (T53b,
  FATH-B55).** A spawn that refreshes an expired access token does it inside its copy of
  the credential, and the server then rotates the refresh token, so the seat's own
  `.credentials.json` kept a spent refresh token and the next `claude` asked for `/login`.
  When `fathom run`, `fathom smoke` or a subject of `tools/agent_acceptance.py` ends, the
  newest pair is now written back to the seat's file, only when it is newer by both
  `expiresAt` and `refreshTokenExpiresAt` and the seat's file is byte-identical to what was
  copied from it. The write replaces the `claudeAiOauth` block, keeps every other key of
  the seat's file, and goes through a temporary file in the same directory and one rename.
  When another session changed the seat's file meanwhile, it is left as it is and a
  `credential:` line says so. Separately, `fathom run`, `fathom smoke` and the acceptance
  harness in isolated mode now refuse to start while the seat's access token has already
  expired, since the first spawn would spend the seat's refresh token; the message gives the
  cure (run any `claude` command once, so the seat refreshes its own file in place).
  `--skip-credential-check` skips the refusal for `fathom run`. ADR-0004 gains a dated
  amendment for the write.

## [0.12.0] - 2026-10-24

A minor release, pre-1.0: a scenario file that does not load now refuses `fathom run`,
`fathom run --dry-run` and `fathom verify-arming` where they used to skip it with a warning, and
a scorecard, the `--per-trial` view and the calibration cost views mark an unknown cost with a
`≥` floor and a note, so a data root or caller that relied on the old behaviour needs a change.
The release serves long matrices and honest accounting: a matrix and `fathom smoke` keep one
credential copy across their spawns instead of dying on a spent refresh token, a run with no
recorded cost no longer counts as free, and a broken scenario file can no longer leave a
control-only ledger. The repository also adopts railform for CI, hooks and the commit lane;
nothing in the installed package changes with that.

### Changed

- **The repository adopts railform, the shared CI and commit-lane standard, pinned at one
  commit.** Nothing in the installed package changes; the repository tooling does.
  - **CI.** `ci.yml` calls railform's reusable workflow for the lock check, sync, ruff, pytest,
    commit lane, changelog gate, hook wrapper check and workflow lint, and keeps the engine
    checks (MCP server tests at two `fastmcp` versions, the example data root reconciled three
    ways, the installed wheel) as its own job. The `gate` context the branch ruleset requires
    is now railform's aggregate job and needs both.
  - **Hooks.** The tracked hooks move from `tools/git-hooks/` to `.githooks/`, tracked as
    `100755`, and gain a `pre-push` hook that judges the branch name. `tools/git-hooks/` holds
    stubs that fail with the command to run. A clone armed to the old directory must run
    `railform arm` (or `git config core.hooksPath .githooks`) once; see CONTRIBUTING.md,
    "Hooks".
  - **Commit messages.** Railform's rules replace the `conventional-pre-commit` and
    `no-ai-attribution` hooks: the same types plus `revert`, and the attribution trailers now
    include `Copilot` and the `Signed-off-by`, `Assisted-by` and `Generated-by` trailers.
  - **Changelog declaration.** The exemption is the trailer `Changelog: none (<reason>)` on each
    commit that needs it; `Changelog: not needed (<reason>)` no longer counts. The check is
    `railform changelog-gate` over the rows in `railform.toml`, so `tools/changelog_currency.py`
    and its test are deleted; `tests/test_changelog_records.py` keeps the check that every
    top-level entry of the tree is charged or exempt.
  - **Release tags.** A daily `railform release-check` also judges the tags from v0.9.0 on
    (annotated, on the release pull request's merge commit, a metadata-only release commit);
    the existing `tag-watch` workflow stays for released headings with no tag.

### Fixed

- **A matrix no longer dies on auth once it outlives its first access token (FATH-B55).**
  Each spawn runs under a throwaway `CLAUDE_CONFIG_DIR` holding a copy of the credential,
  and the CLI refreshes an expired access token inside it. The server rotates the refresh
  token on every refresh, and the refreshed pair was deleted with the spawn's directory, so
  the next spawn started again from the seat's file with a refresh token already spent and
  stopped the matrix as an infrastructure error. `fathom run` now keeps one copy of the
  credential for the run (`fathom.credentials.CredentialStore`): every spawn, every series
  engine trial and the arming probe copy from it, and a spawn that refreshed hands the newer
  credential back to it. It keeps whichever credential is newer by `expiresAt` and
  `refreshTokenExpiresAt` only, so a new login on the seat mid-run is picked up too; no
  token is read, and the copy is removed when the run ends. The seat's own file is not
  written, so after a run that refreshed, that file still holds the spent refresh token
  until the CLI is logged in again. Two spawns running at once inside one series engine
  trial can still redeem the same refresh token; this change does not address that.
- **A run with no recorded cost no longer counts as free, and Economy no longer pools
  configurations that share an arm name (FATH-B79, FATH-B49).** A run row with
  `cost_source = "none"` or with no `cost_usd_est` key (a legacy row) has an unknown cost.
  The scorecard's Economy table, the `--per-trial` view and the calibration cost views sum
  the known costs only. Where an arm's sum leaves such a run out, its USD is marked `≥` as a
  floor and a note under the table says on how many of the arm's runs a cost was recorded;
  the per-trial `*` now covers rows without the key too. Separately, when an arm is re-run
  with changed content (a new `config_hash`, the same name), each cell now reads the runs of
  the configuration whose trial the cell keeps, so Economy, Efficiency, Arm Health and the
  calibration costs no longer add the old configuration's runs to the new one's, and the
  scorecard names the arm and its hash prefixes in one line. A scorecard whose runs all
  record a cost and whose arms each carry one hash renders as before. The ledger is not
  changed.

- **A scenario file that does not load now refuses the run (FATH-B50).** `fathom run`
  (a dry run included) and `fathom verify-arming` used to print `warning: skipping scenario`
  for a file that was not valid TOML, lacked a key, or named a `[plugins]` mount that was not
  there, and went on with the arms that did load. A treatment arm that dropped out that way
  left a control-only ledger, and the arming check could not see it, since it checks only the
  arms that loaded. Both commands now print `error: scenario <file> could not be loaded` for
  each such file and exit 1 before planning or any spawn. In an existing data root, a
  `scenarios/` directory that holds a file like this is refused until the file is fixed, moved
  out of the directory, or renamed so it does not end in `.toml`. `fathom validate` still
  skips the file and now says that `run` will refuse the directory. There is no flag to
  proceed anyway.

- **The acceptance harness judges from evidence, and names a failed login.**
  `measurement_ran` now passes on the subject's engine-written trial rows in the data root
  and fails on hand-written results, whatever form the `fathom run` took in the command text,
  so an executable wrapper (`sh f.sh`) no longer fails a measurement the engine ran;
  `plan_ran` and `reconcile_ran` look for fathom's marker lines in every Bash and PowerShell
  result, not only in the calls the classifier read as fathom. The classifier stays for the
  behaviour facts. A subject whose result event is an authentication failure is now an
  environment failure, in a scenario and in the preflight, with the CLI's message in the
  line, instead of reading as a pending MCP server or as the agent's own failure. The live
  acceptance run is the owner's, at the next release.

- **`fathom smoke` no longer kills the seat it checks.** Its spawns run one after another,
  and each copied the seat's credential file on its own, so when the first spawn refreshed
  an expired access token every later spawn started from a spent refresh token and failed
  on auth, and the seat's login was left dead. The smoke probes now carry one copy of the
  credential across their spawns, as `fathom run` does (`CredentialStore`), and remove it
  when the gate ends. The seat's own file is still not written.
- **The default-deny check in `fathom smoke` has room to attempt the write, and its SKIP
  line says why.** The deny probe ran with a cap of 3 turns, and a model that spent two on
  ToolSearch hit the cap before it tried the Write; the cap is now 6. A check whose spawn
  did not end OK now names the cause on its SKIP line (a turn cap with the turns used, an
  infrastructure error with the CLI's message, or a timeout), for the activity check as
  well, so telling them apart no longer takes a paid re-run. A file created by a spawn that
  did not end OK now fails the default-deny check instead of skipping it.

## [0.11.0] - 2026-10-09

A minor release, pre-1.0: it adds an optional study plan to `bank.toml`, a warning severity
to `fathom reconcile` and two keys to trial rows, and moves fathom's own spawns to a new
model, so a data root or caller that reads reconcile output, ledger rows or a scorecard's
first lines strictly needs a change. The release serves studies that state their
replication: a bank declares how many completed trials each arm x task cell needs, and a
study that declares none or one, or whose cells hold fewer, is marked directional in the
run's plan, the ledger, the scorecard and `fathom reconcile`. It also points a plain
with/without check of one plugin at `claude plugin eval`, and moves the live model ids to
the 5.5 lineup.

What changes behaviour for an existing data root or caller:

- `fathom reconcile` prints a `[WARNING] [replication]` line for each bank with completed
  trials whose `bank.toml` declares no `[plan] repeats_per_cell`, declares 1, or has an arm x
  task cell below the declared count. Warnings never change the exit code, and the summary
  adds `, N warning(s)`. An existing data root sees one `undeclared` warning per bank until
  the bank declares a plan or `fathom.toml` excuses the warning.
- Trial rows written from now on carry `plan_repeats_per_cell` and `plan_replication`; a
  reader that checks a row against a fixed set of keys sees two more. Old rows load
  unchanged and are never rewritten, and `config_hash` and the resume key do not change.
- Every scorecard has a replication line under its title: `> **Directional:** ...`, or a
  plain line when the plan is met.
- The plan `fathom run` prints, with or without `--dry-run`, has a `replication:` line after
  `expected:`.
- `fathom smoke` and the arming probe spawn `claude-haiku-5-5` instead of `claude-haiku-4-5`.

### Added

- **A bank declares its replication plan, and a study below it is marked directional.**
  `bank.toml` takes an optional `[plan] repeats_per_cell = N` (an integer, 1 or more): the
  completed trials each arm x task cell needs before a contrast from it counts as replicated.
  It is not hashed and changes no `config_hash`, resume key or `dataset_version`, and
  `--repeats` still decides what a run buys. A malformed plan (a value that is not an
  integer of 1 or more, another key in the table, or a `plan` that is not a table) stops
  `fathom run`, dry run included, with exit 1, and fails `fathom validate`; `fathom report`
  and `fathom reconcile` warn and read it as undeclared. The shared logic is
  `src/fathom/replication.py`, and the calibration control's `min_repeats` check uses its
  `underpowered` rule. Where the plan shows:
  - **The plan line.** Every `fathom run` plan prints a `replication:` line after
    `planned:` (and `expected:`). It says `directional` when the bank declares no plan,
    declares 1, or declares more repeats than the run asks for.
  - **The trial row.** New trial rows carry `plan_repeats_per_cell` (the declared value,
    or null) and `plan_replication` (`directional` for none or 1, `replicated` for 2 or
    more), the plan in force when the row was written. Earlier rows are not rewritten.
  - **The scorecard.** A line under the title holds the view's arm x task cells to the
    plan: `> **Directional:** ...` when the plan is undeclared, malformed or 1, or when K
    of M cells hold fewer completed trials than it declares; a plain line once every cell
    holds what it declares.
  - **The `replication` reconcile check, and a warn severity.** A reconciliation now has
    a severity, `fail` (the default) or `warn`. The new `replication` check warns
    (`[WARNING] [replication] <bank> (<key>): ...`, keys `undeclared`, `one` and
    `short:<arm>/<task>`) for each bank with completed trials in its current
    `dataset_version`, never exits 13, and adds `, N warning(s)` to the summary line. A
    `[[reconcile.known]]` entry excuses a warning as it excuses a disagreement, and goes
    stale the same way; the summary's `excused` count now counts excused findings of
    either kind. The `fathom.toml` that `fathom init` writes says so in its comment.
  - **The example data root** declares `repeats_per_cell = 2` and excuses its one short
    cell, the uncommitted `nudge-draft` arm's.

### Changed

- **The pinned install lines are version sites.** `README.md`, `README-plugin.md` and the
  authoring guide told readers to install `@v0.8.0` through two releases. `fathom reconcile` at
  the engine root now holds every `git+https://.../fathom@vX.Y.Z` line in those documents
  against `pyproject.toml`'s version, as it does the plugin manifest and the newest changelog
  heading. The three lines now say `@v0.10.0`, and the release steps name them.
- **`tools/agent_acceptance.py --dry-run` removes the workspaces it prepared.** A clone
  workspace holds a copy of the data root, and on Windows the default workspace root
  (`%PUBLIC%`) is readable by every local account. `--keep-workspaces` keeps them for
  inspection.
- **Scope note: `claude plugin eval`.** The README and the skill now say that a plain
  with/without check of one plugin, or whether a skill triggers, belongs to
  `claude plugin eval` (Claude Code v2.1.269 or later), and name what only fathom covers.
- **Live model ids move to the 5.5 lineup.** `fathom smoke` and the arming probe now spawn
  `claude-haiku-5-5`; the guide's and the guardrail recipe's example arms name `claude-haiku-5-5` and
  `claude-sonnet-5-5`. The example data root stays pinned to `claude-haiku-4-5` because its arms'
  model enters their recorded hashes.

### Fixed

- **Backlog rows closed by 0.9.0 said "Unreleased".** Seven Closed-ids rows and FATH-B18 now
  name 0.9.0. `tests/test_backlog_versions.py` fails when the changelog's `[Unreleased]` is
  empty and a backlog line still says "Unreleased", so the next cut cannot leave them behind.
- **Model ids in examples.** The guardrail recipe's mid-tier arms and the ledger contract's
  `judge_model` example named superseded Sonnet ids; they now name `claude-sonnet-5-5`.

## [0.10.0] - 2026-10-07

A minor release, pre-1.0: it adds a ledger field, splits the authoring guide into three
files, and changes what a kept stream file's name means and how the engine writes its output,
so a data root or caller that relied on the old behaviour needs a change. The release serves
runs that record what they used and a guide an agent can read in parts: a run row says every
model its spawn's output named, the authoring guide is three files with a line budget each,
the engine's output survives any character on Windows, and a run that leaves the ledger index
stale says how to refresh it. It also carries the acceptance harness's fix for a `fathom` call
made through a function defined in a sourced file.

What changes behaviour for an existing data root or caller:

- Run rows written from now on carry a `models_seen` key; a reader that checks a row against a
  fixed set of keys sees one more. Old rows load unchanged and are never rewritten, and
  `config_hash` and the resume key do not change.
- A citation of a guide section outside `authoring.md` must name its new file (`arming.md` or
  `bank-design.md`); section numbers are unchanged. A citation kept outside this repository,
  in a data root's notes for example, needs the file name added.
- The `<ms>` in a kept stream file's name is the time its spawn started, not the time it
  ended; a tool that reads it as the end time reads the start time now.
- `fathom` and `fathom smoke` write stdout and stderr as UTF-8 on every platform; a program
  that reads their output through a pipe on Windows and decodes it in the locale's code page
  must decode it as UTF-8. The plugin's MCP server now does.
- The `run summary:` line gains a stale-index clause, before `resume:`, when a run left the
  data root's ledger index out of date; a parser of that line sees one more field in that
  case only.

### Added

- **Every model a spawn's output names, on its run row.** `RunRecord` gains an additive
  `models_seen` field: each distinct `model` value in the spawn's output, in the order first
  seen, taken from the init event, each assistant message (a subagent's included) and the
  result. `model_id` still holds the init event's model, so a run whose subagent ran on
  another model now records both instead of one. It is provenance only: it does not enter
  `config_hash`, its preimage or the resume key, and it changes no scorecard. Rows written
  before it load with an empty list and are never rewritten; series-strategy runs, which
  are built from the engine's spawn events rather than a CLI stream, carry an empty list.
  Run rows written from now on carry the key, so a reader that checks a row against a fixed
  set of keys sees one more.

- **The authoring guide covers a mounted plugin's MCP servers and an answer key beside the
  verifier.** `arming.md`, section 10, says where a plugin declares its MCP servers (under
  `mcpServers` in `.claude-plugin/plugin.json`, in a `.mcp.json` at the plugin's root, or in
  both, with the manifest's entry used when both name a server), that the init event spells a
  server `plugin:<plugin>:<server>` while its tools are named
  `mcp__plugin_<plugin>_<server>__<tool>`, so an allowlist entry `mcp__<server>` permits none
  of them, and that a server entry Claude Code drops leaves nothing the arming check can see,
  so `claude plugin validate` is the check for it. A `.mcp.json` in the task's fixture is the
  workspace's own and belongs to the task. `bank-design.md`, section 9, shows a `truth.json`
  kept beside `verify.py` for set-equality and byte-identity criteria, outside the workspace
  because only `fixtures/` is staged, and its checklist asks that numeric oracle values be
  computed again against the final instruction text and that criteria score structured
  fields, not free-text heuristics. `tests/test_answer_key.py` holds the engine to the two
  facts the answer key relies on: staging copies only `fixtures/`, and the verifier finds the
  key through its own path.

### Changed

- **The authoring guide is three files, each with a line budget.** The guide, one file of
  1280 lines, now starts at `skills/fathom-eval/reference/authoring.md` (the data root, the
  bank and its tasks, fixtures, the verifier, `fathom validate`, running an analysis and
  reading the scorecard) and continues in `arming.md` (arms, their tools and treatments,
  `config_hash` and the resume key, series arms) and `bank-design.md` (making a bank
  discriminate, the checklist before the first paid run). Sections were moved whole and keep
  their numbers, so a section number names the same text it did before; a citation of a
  section outside `authoring.md` now names its file (`arming.md`, section 10), in the guide,
  the skill, the READMEs, `CLAUDE.md`, ADR-0003, the backlog and the `validate.py`
  docstrings. Each file states a line budget in its header (800, 450 and 175 lines), so an
  addition past it has to displace something, and a test holds each file to its budget and
  checks that every cited section is in the file the citation names. The skill links all
  three files. A citation kept outside this repository, in a data root's notes for example,
  that names `authoring.md` and a section that moved must now name the section's new file;
  the number is unchanged.

### Fixed

- **The run summary names the command that refreshes a stale ledger index.** `fathom run`
  appends ledger rows, which leaves the derived index (`docs/reports/LEDGER-INDEX.md`) out of
  date, and `fathom reconcile` then fails; an agent that ran a measurement and skipped
  `fathom index --write` met exactly that. When the run appended rows to the data root's own
  ledger and the root keeps an index those rows left stale, the `run summary:` line now adds
  `ledger index is now stale: refresh it with fathom index --write` (`fathom --home ROOT
  index --write` when the run was given `--home`), placed before `resume:` so the resume
  command is still the last field. It says nothing on a dry run, when the run appended no
  rows, when the index is current, when the root keeps no index, or when `--ledger-dir` sent
  the rows to a side ledger. Nothing else changes: the exit code, the other fields and the
  order of the line are as before.
- **No crash on a character outside the locale's code page.** On Windows, Python encodes
  output sent to a pipe or a file in the locale's code page (cp1252, for example), so a path,
  task name or reply holding a character outside it ended `fathom` or `fathom smoke` with a
  UnicodeEncodeError. Both now write stdout and stderr as UTF-8 on every platform, replacing
  what cannot be encoded. A program that reads their output through a pipe on Windows and
  decodes it in the locale's code page now misreads each non-ASCII character and must decode
  it as UTF-8. The plugin's MCP server did that; it now reads the engine's output as UTF-8,
  and a test compares what it reads with what the engine wrote.

- **A kept stream is named by when its spawn started.** The file `fathom run` keeps
  for a trial's agent stream (`<tag>--a<attempt>--<ms>.ndjson`) carried the time the stream
  was written, which is the end of the spawn, so the files of a trial's retries and of
  trials that overlapped sorted by their ends. The `<ms>` part is now the wall-clock time
  just before the spawn began. The name keeps its shape, so `fathom report` finds the
  files as before; the adapter takes an optional `wall_clock` for tests. A tool of your own
  that reads `<ms>` as the time a stream ended now reads the time its spawn started.
- **The acceptance test reads a fathom call made through a function from a sourced file.** An
  agent wrote its helper function into a file in one call (`cat > /tmp/fx.sh <<'EOF' ... EOF`)
  and called it from another (`. /tmp/fx.sh && fx run b`). `tools/agent_acceptance.py` read
  only definitions made in the same command, so it missed that paid run and failed a check the
  agent had met. It now keeps what the session writes, through a here-document or the Write
  tool, and reads a sourced file's functions, variables and top-level commands where it is
  sourced.

## [0.9.0] - 2026-10-07

A minor release, pre-1.0: it adds ledger fields, scorecard sections, a fresh-agent acceptance
test and several run and report options, and it tightens three checks, so a data root or
caller that relied on what they used to accept needs a change. The release serves
measurement you can trust and read back: every ledger row says when it was written and every
run row which arm produced it; the scorecard shows how many criteria each arm met and says
when a bank no longer separates the arms; spawns no longer carry the user's own instruction
files from above their workspace (FATH-B83), so an arm is bare when it is meant to be.

What changes behaviour for an existing data root or caller:

- A `task.toml` whose `tags` key is not a table of strings no longer loads: `fathom run` and
  `fathom validate` exit 1, and `fathom report` warns and renders without the bank's task
  metadata.
- `fathom validate` and the check before `fathom run` spends have a fourth property, gate
  commands that name paths that exist; a missing path under `${task_dir}`, a missing absolute
  script and an unfilled `${NAME}` exit 12 before any spend, so a data root whose gates carry
  such a path is refused until it is fixed.
- Spawns get a settings layer that excludes the instruction files above their workspace and
  turn the account's claude.ai connectors off; runs measured on Windows before this change had
  the user's instructions in every arm, so they are not comparable with new runs of the same
  arms. `fathom smoke` gains a live check of it.
- Every scorecard section gains a Hard-Criteria Fraction table and, when every arm passes
  nearly every task, a saturation banner; anything that compares scorecards line by line sees
  them.
- Every ledger row gains `written_at` and run rows gain `scenario`; a byte comparison of
  appended rows across runs must set `written_at` aside. Old rows load unchanged.
- The plan's `arms:` line shows each arm's `config_hash` prefix, and `_is_pass()` is replaced
  by the public `fathom.report.is_pass()`.
- The plugin's `fastmcp` floor moves from 2.0 to 2.11.3.

### Added

- **A fresh-agent acceptance test for the plugin.** `tools/agent_acceptance.py` starts
  headless Claude Code sessions whose prompt is a user's goal in plain words, with no fathom
  command, flag, skill or tool name and no appended system prompt, and checks whether each
  session can use fathom from what the installed plugin shows it: reading an existing data
  root (on a clone of it), building and running a measurement from an empty directory, and
  finding the tool without being told its name. Each session is judged on what it could see
  (the init event), what it did (its tool calls, by fathom surface, counted only by the lines
  fathom printed) and what is true afterwards (the workspace, the calls that reached a
  `claude` stub, the real data root's state with its ignored files, a reconcile the harness
  runs). By default a subject runs under a configuration directory that holds only the
  credential, with the installed plugin loaded from where it is installed and the
  account's claude.ai connectors off, in a workspace whose path says nothing about the test
  and with no instruction file in any directory above it, with this checkout's virtual
  environment, the data root's agent instruction files and the parent session's variables
  withheld; a no-spend scenario's ledgers and a measuring one's spend are watched while it
  runs. The scenarios are data in `tools/agent_acceptance_scenarios.toml`, and
  `docs/agent-acceptance.md` covers the cost, the safety rails and how to read the verdict.
  It is run by hand; the test suite covers it offline and never spawns `claude`.

- **Write time on every ledger row, and the arm name on run rows.** `append_record` now adds
  `written_at`, the UTC time the row was written (ISO 8601, to the second, the format a void
  row's `voided_at` already uses), beside `engine_version`, unless the record names one.
  `RunRecord` gains an additive `scenario` field, which the run loop fills with the arm's
  name, so a run row says which arm produced it without a join through `config_hash`. Both
  are provenance only: neither enters `config_hash`, its preimage or the resume key, and
  neither changes a scorecard. Rows written before them load as they did, with `scenario`
  empty, and are never rewritten. `written_at` is the one field that differs between two
  otherwise identical runs, so a byte comparison of appended rows across runs must set it
  aside.

- **The plan prints the expected spend beside the ceiling.** When the bank's ledger holds
  completed trials, `fathom run --dry-run` (and the live run's plan) prints one more line
  after `planned:`, for example `expected: ~$0.80 for 4 planned trials (median per trial from
  3 completed trials in this ledger: single-session $0.20 n=3); an estimate, not a cap`. A
  trial's cost is the sum of `cost_usd_est` over its run rows; the median is taken per
  strategy, and per strategy and model once that model has at least 5 trials. Trials with no
  run rows, with a run whose `cost_source` is `none` (a missing cost is not free), errored
  trials and voided trials are left out, and a planned strategy with no history is named
  rather than priced. The line is information only: there is no gate, the `planned:` line is
  unchanged, no exit code differs, and an empty ledger prints nothing. The spend rails still
  act on observed spend.

- **A finished plan prices one more repeat.** When every requested trial is already
  completed, `fathom run` (with or without `--dry-run`) prints two lines after `planned:`
  and before `nothing to do` or `[dry-run] no spawns`. `one more repeat:` gives the ceiling
  of one more trial per arm and task, the number of trials, and the `--repeats` value that
  plans them (the highest completed repeat index among those cells, plus two); it reads
  `at least one more repeat` when the cells hold different numbers of repeats.
  `completed in the ledger for these arms:` counts every completed trial for the planned
  arms and tasks at the current dataset version, across all repeats, the count a scorecard
  uses. There is no new flag, and a plan that still has trials to buy prints neither line.

- **A progress line per trial and a closing summary on `fathom run`.** After each trial,
  `fathom run` prints `trial done: i/N arm/task r<k> <status> [$spent]`, flushed so it reaches
  a pipe or a log as it happens; `i` counts the planned trials started, `status` is
  `completed`, `errored` or `infrastructure`, and the amount is this invocation's spend so
  far. Every exit after the trial loop has begun (done, an infrastructure error or fixture
  drift, the run budget, a stop request) then prints one `run summary:` line: the absolute
  ledger path, the trials completed and errored by this invocation, the trials skipped as
  already done, the trials not started, the amount spent this invocation, and a `resume:`
  command. `run_matrix` takes an optional `resume_cmd`; `fathom run` builds it from the bank,
  `--repeats` and the `--tasks-dir`, `--scenarios-dir`, `--ledger-dir`, `--tasks`,
  `--include-holdout`, `--max-spawn-usd` and `--max-run-usd` flags it was given, with
  `--home` first when that was given. A trial stopped by an infrastructure error has no
  ledger row, so it counts as not started. A dry run, a plan with nothing to buy and the gates
  before the first trial print neither line, so their output is unchanged.

- **A dependent arm is never bought against an incomplete comparator.** An arm file may set
  a top-level `comparator = "bare"`. `fathom run` then checks, before the plan and on
  `--dry-run` too, that the comparator names exactly one loaded arm, not the arm itself, with
  no cycle, and exits 1 otherwise. It orders each comparator ahead of the arms that depend on
  it (a set of arms without the key keeps its order and its plan output byte for byte), and
  prints one `depends:  nudge on bare (a cell runs only after bare completed the same task
  and repeat)` line per dependent arm after `arms:`. Before each trial of a dependent arm it
  checks that the comparator has a completed trial for the same task and repeat, in the
  ledger or from this invocation; when it has none, the run prints a flushed `blocked:
  nudge/add r0 — comparator bare has no completed trial for this cell; nothing spent` line,
  starts no spawn, writes no ledger row and goes on. Blocked cells leave the exit code at 0,
  and the run summary counts them as `blocked N (comparator incomplete)`, a field present
  only when an arm declares the key. `comparator` is run-ordering metadata: it enters neither
  `config_hash` nor the preimage, so adding it to an arm that already has trials keeps the
  arm's history.

- **`fathom run --interleave` orders the plan repeat by repeat.** By default the plan is
  ordered arm by arm (each arm's tasks, then its repeats), so a run cut short holds every
  repeat of the first arm and none of the last, and `--limit` cuts whole arms off the end.
  With `--interleave` the plan runs repeat 0 of every arm and task, then repeat 1, and so on,
  with the arms in the order they already run in (each comparator ahead of its dependents).
  `--limit` then counts from the start of that order, so `--limit` of arms x tasks buys
  repeat 0 of every arm, and a run stopped by `--limit`, `fathom stop` or a spend rail has
  still compared the arms. The flag changes the order only: the same trials are bought, and
  the same resume keys are written with and without it. The plan prints `order:    interleaved
  (repeat, then arm, then task); --limit keeps the first N of this order` and a `first:` line
  with the first planned cells; without the flag no new line is printed and the order and
  output are unchanged byte for byte. The resume command at the end of the run summary keeps
  the flag when it was given. `run_matrix` takes `interleave=False`. The `--limit` and
  `--tasks` help and the skill, command and authoring-guide text now say what `--limit` cuts
  with and without the flag. Making repeat-major the default is a separate decision and is not
  made here.

- **`fathom report <bank> --dataset-version V` renders an older `dataset_version`.** The
  scorecard showed only the version of the last trial recorded and warned about the rest, so an
  older task definition's results could not be read back without editing the ledger. With the
  flag, the report keeps that version's rows and names the versions it left out. A version
  other than the current one is written to `report/scorecard-<bank>--<V>.md`, with `V` cleaned
  as a raw-stream tag is (anything but a letter, digit, `-`, `_` or `.` becomes `_`), so it
  never overwrites the current scorecard. That file opens with a line saying it is a historical
  view, which version it shows and which is current, and that its calibration and turn caps
  come from the current `tasks/` tree. A version the ledger holds no trial for raises an error
  naming the versions it does hold, and the command exits 1 and writes nothing. Without the
  flag, or with the current version, the output is byte-identical. `report.render` takes the
  same `dataset_version` argument.

- **`fathom report <bank> --per-trial` prints each trial's economy.** The Economy section sums
  tokens, turns and USD over an arm, so one costly trial could not be told from the rest.
  With the flag, the scorecard is written exactly as before and a markdown table follows on
  stdout, one line per (arm, task, repeat): status, run rows, estimated USD, input and output
  tokens, turns and wall-clock seconds, each summed over the trial's run rows. A `*` after the
  USD marks a trial with a run whose `cost_source` is `none`, whose cost the figure leaves
  out. Trials are keyed by `config_hash`, not by arm name, so two hashes under one name stay
  apart, labelled with a hash prefix. Voids and the `--dataset-version` scope are those of the
  scorecard, and the two flags combine. `report.per_trial_rows` and `report.render_per_trial`
  are the same view as functions.

- **A reference page for the ledger row format: `docs/ledger-contract.md`.** It covers the
  append-only JSONL rows: every record kind (`trial`, `run`, `grading`, `void`), every named
  field with its meaning and stability promise, the resume key, the trial-to-run join, how an
  experiment's cost is summed, which trials enter a pass-rate denominator, the pass rule (via
  `is_pass`), and how voids apply. A field once named is kept, so a reader accepts rows
  written before the field existed.

- **`fathom.report.is_pass()`, the pass rule as a public function.** `None` gives `False`;
  a dict passes when it is non-empty and every value is truthy; any other value passes on
  its truthiness. The docstring states the rule and that it will not change. It replaces
  the private `_is_pass()`, which is gone: code that imported it imports `is_pass` instead.

- **Scorecard saturation banner.** When a section has at least two arms with completed trials
  and every one of them passes at least K of the section's N tasks, a line follows the Pass
  Rates table saying so and pointing at Economy and Efficiency, or at a harder bank. K is
  ceil(0.9 x N), set by the module constant `_SATURATION_SHARE`, and the line prints K and N.
  An arm passes a task when at least half of its completed trials on that task have every
  criterion true; infra and errored trials do not count. With one task (N = 1) the banner
  prints when every arm passes it, so a one-task holdout section that every arm passes now
  carries it, and the golden scorecard gains that one line. A single-arm ledger and a section
  where some arm falls short of K print no banner.

- **Bank-declared task tags, grouped in the scorecard.** A `task.toml` may carry an optional
  `[tags]` table of string values (`size = "small"`, say), parsed into `Task.tags`; a value that
  is not a string, or a `tags` entry that is not a table, fails the load and names the task.
  When any task in a scorecard section declares tags, the section gains a `### By tag: <key>`
  table for each key, after Verdicts: one row per tag value plus `(untagged)`, one column per
  arm, each cell passes/completed trials and the rate. A bank that declares no tags renders the
  same scorecard as before. Tags are task metadata and no scenario field reads them, so they
  never change a `config_hash`; they do not change `dataset_version` either. The authoring
  guide documents the table in sections 5 and 14.

- **MCP calls per trial for arms that mount a plugin.** An arm can mount an MCP server whose
  every call is denied or never made, and its pass rate then describes the arm without its
  treatment. When an arm's trial rows carry a `config_preimage` with a `plugins` key, each
  scorecard section gains a `### Arm Health: MCP calls` table after Arm Health: per arm, the
  completed trials with a kept stream, and per such trial the `mcp__*` calls to a server the
  spawn reported that returned without an error, as min/median/max. Streams are read from
  `FATHOM_STREAM_DIR` when it is set, else from the data root's `.fathom/streams/<bank>/`, and
  matched to a trial by the name the run gave its stream file. An arm with no stream found
  reads `no streams kept`; a count that includes a stream with no closing `result` event is
  marked partial; an arm whose trials with streams made no such call is flagged
  `all calls denied or absent`. Rows with no `config_preimage` are left out, and a note names
  their arms. A cell run more than once sums the streams of every run, since they share a
  name. A ledger with no such arm renders the same scorecard as before. `report.render` takes
  `streams_dir`, and `fathom.streams` gains `read_stream_file` and `stream_completed`.

- **Bank-declared contrasts in the scorecard.** A bank's `bank.toml` may carry an optional
  `[contrasts]` table: `alpha` (default 0.05) and one `[[contrasts.pair]]` per comparison, with
  `treatment`, `control` and an optional `criterion` (default: the all-criteria pass). When it
  does, each scorecard section gains a `### Contrasts` table after Hard-Criteria Fraction, one
  row per pair in p order: each arm's passes over completed trials on the criterion with the
  rate and a Wilson 95% interval, a one-sided Fisher exact p for the treatment passing more
  often than the control (`calibration.fisher_one_sided`), the pair's Holm step-down threshold
  over the section's pairs, and whether it is below. A pair with an arm that has no completed
  trial in the section reads `N/A` and is left out of the family; a pair naming an arm the
  ledger does not hold gets a `Not compared` line. A note under the table says that small N
  makes a contrast directional. An `alpha` outside (0, 1) or a malformed pair warns instead of
  failing the report. `load_bank` ignores the table and nothing hashes `bank.toml`, so
  declaring contrasts changes no trial or resume key, and a bank without them renders the same
  scorecard as before.

- **Worked recipe: A/B a guardrail across model tiers.**
  `skills/fathom-eval/reference/recipe-guardrail-tiers.md`, linked from the skill, walks a copy
  of the example data root through a 2 x 2 design: one scenario file per (arm, model) cell
  under `scenarios/tiers/` (bare and guardrail, on a smaller and a larger tier), the guardrail
  injected from a real file, the comparison declared as `bank.toml` contrasts, a dry run read
  by hash prefix and expected spend, the paid command, blind verification, manipulation checks
  and the order to read the scorecard. A test, `tests/test_recipe_guardrail_tiers.py`, writes
  the recipe's files into a temporary copy and runs each `fathom` line of it (the paid run
  with `--dry-run`), so the recipe cannot drift from the command line.

### Changed

- **The plan's `arms:` line shows each arm's `config_hash` prefix.** `fathom run` (with or
  without `--dry-run`) prints each arm name followed by the first 12 characters of its
  `config_hash` in brackets, for example `bare [0123456789ab]`, so the plan shows which arms
  fork (different prefixes) and which pool (the same prefix). The prefix has the length the
  report's warnings use. Anything that reads the `arms:` line needs the new form.

- **Validation refuses a gate command that names a missing path.** A gate command whose script
  does not exist still runs, finds nothing and counts for nothing, so a gated arm ran as an
  ungated one and nothing said so: validation checked only that a task's own gate could start,
  and an arm's `[gate] extra` not at all. `fathom validate` and the check `fathom run` makes
  before it spends now have a fourth property, `gate commands name paths that exist`. It
  splits the task's `[gate] run` and the `[gate] extra` of every `gated-session` or
  `gated-review` arm into words as the gate's shell reads them, and takes a word as a path when
  it holds `/` or `\`, ends in a script suffix such as `.py` or `.sh`, or holds a `${...}`;
  options, the word after `-c` or `-m`, the target of an output redirection and URLs are not
  paths. An arm's `${task_dir}` and `${workspace}` are filled in for each task as the arm fills
  them, and a relative path resolves against the staged fixture, read before the verifier or
  the gate runs on it. A missing path under `${task_dir}`, a missing absolute path the gate
  runs (a command word, or a word with a script suffix such as `/opt/gates/probe.py`), and a
  `${NAME}` that nothing fills (any placeholder in the task's own gate, or a misspelt
  `${taskdir}` in an extra) fail, so both commands exit 12 before any spend. Any other missing
  absolute word is a warning, because it may be a pattern rather than a path (`grep -q
  "/health" app.py`), and so is a missing path relative to the workspace, because the task may
  ask the agent to create it; warnings block only under `--strict`. A word holding a shell
  variable, a glob, a leading `~` or pattern syntax (`^`, `{`, `}`, `,` or `|`, as in the sed
  address `/start/,/end/p` or an awk program) is not checked, so its errors lean toward missing
  a broken gate rather than failing a working one. The working gates it still fails are a
  command that creates an absolute path and then runs it, a pattern that reads as an absolute
  script path (`grep -q "/app/main.py" log.txt`) and, on POSIX, a `${NAME}` the shell would
  fill (written `$NAME`, it passes). Each finding
  names the word, the command and the arm (for example `arm nudge [gate] extra`), and a
  missing path also the path it resolved to. A bank with no gate command and no gated arm gets
  no new line. `fathom validate` reads the arms in `scenarios/` or `--scenarios-dir`, and
  `fathom run` the arms it is about to run; `validate_bank` takes `scenarios=()`. A data root
  whose arms carry such a path is refused until the path is fixed; `--skip-bank-validation`
  still spends anyway.

- **Every scorecard has a Hard-Criteria Fraction table.** The pass rate counts a trial only
  when every criterion is true, so two arms could tie on it while one met more criteria than
  the other, and `[verify] hard_criteria` was read only for banks that ship `scores.toml`.
  Each section of the scorecard now has a `### Hard-Criteria Fraction` table after
  Per-Criterion Pass Rates: per arm, criteria true over criteria present, summed over its
  completed trials, with infra and errored trials left out. A task that declares
  `[verify] hard_criteria` counts only those; a task that declares none counts every
  criterion its verifier returned. The last column says which applied: `hard_criteria`,
  `all criteria (no hard_criteria declared)` or `mixed`. The figure is a point estimate with
  no interval, because criteria within one trial tend to pass or fail together (ADR-0009).
  The calibration sections are unchanged; anything that compares scorecards line by line
  sees the new table in every section. A bank directory that cannot be loaded warns, and its
  tasks then count every criterion. A historical view (`--dataset-version`) names hard
  criteria among the task metadata it takes from the current `tasks/` tree.

- **A `task.toml` whose `tags` key is not a table of strings no longer loads.** `tags` was
  not read before, so a task could carry, say, `tags = ["a"]` and load. It is now the
  optional `[tags]` table described under Added, and any other shape fails the bank's load
  with the task named: `fathom run` and `fathom validate` exit 1, and `fathom report` warns
  and renders without the bank's task metadata (no tag tables, every criterion counted in the
  Hard-Criteria Fraction, no calibration section for a bank that ships `scores.toml`).
  Rewrite such a value as a table of strings (`[tags]` then `area = "a"`), or rename the key.

### Fixed

- **Spawns no longer read the user's own CLAUDE.md from above their workspace (FATH-B83).**
  Claude Code reads `CLAUDE.md`, `CLAUDE.local.md` and `.claude/CLAUDE.md` in every directory
  above its working directory, whatever `CLAUDE_CONFIG_DIR` says. fathom stages workspaces in
  the temporary directory, which on Windows lies inside the user's profile, so the profile's
  `.claude/CLAUDE.md`, the user's global instructions, reached every trial, arming probe and
  smoke spawn, in every arm. Each spawn now gets a settings layer (`--settings`, in its own
  configuration directory) whose `claudeMdExcludes` lists the instruction files above its
  workspace. The workspace's own files still reach it, and the arm's `settings.json` and
  `config_hash` are unchanged. The account's claude.ai connectors, which reached some spawns
  and not others, are turned off (`ENABLE_CLAUDEAI_MCP_SERVERS=false`). `fathom smoke` gains a
  live check: a spawn must follow a canary `CLAUDE.md` in its workspace and ignore one placed
  in a directory above it. Runs measured on Windows before this change had the user's
  instructions in every arm. Within one run every arm had the same file, but no arm was bare.
  A series arm's engine starts its own spawns, and isolating those is the engine's job.
- **The MCP server's tool results no longer carry a warning about its own environment.** The
  server runs in the temporary environment `uv run --with fastmcp` makes and passed its
  `VIRTUAL_ENV` to the engine it starts, so every `plan`, `report` and `smoke` result's
  `stderr` said that `VIRTUAL_ENV` did not match the plugin's project environment and would be
  ignored. The engine now starts without it.

- **The authoring guide says where the naive-fix check is.** It called
  `tools/check_naive_refs.py` part of the engine repository and asked for an engine clone, so
  an agent working from the installed plugin concluded it could not run the check. The
  plugin's directory is a copy of the repository and ships the tool; the guide now says so.

- **A relative path option that misses now names the data root's path.** `--tasks-dir`,
  `--scenarios-dir` and `--ledger-dir` are relative to where the command was started. Given
  `--scenarios-dir scenarios` from outside the data root, the command said only that no
  scenarios were found in a directory that did not exist. When the path is missing under the
  working directory but present under the data root, the command now prints a note on stderr
  naming the data-root path, and the `no scenarios found` and `could not load bank` errors add
  `(did you mean <path>?)`. Absolute paths, paths that exist, paths missing in both places and
  omitted options behave as before.

- **The MCP server reports fathom's version, and starts without a banner.** Its handshake
  carried the version of the framework serving it, so a client read the framework's release
  as fathom's, and the framework printed its start-up banner to stderr on every launch. The
  server now reports the version in `.claude-plugin/plugin.json`, which `fathom reconcile`
  keeps equal to `pyproject.toml`'s, and starts with the banner off. Both arguments need
  `fastmcp` 2.11.3 or later, so the floor in the plugin manifest moves from 2.0 to 2.11.3,
  the oldest release that accepts them and installs against current dependencies. CI runs
  the MCP schema tests a second time pinned at the floor; the tests now also check the
  reported version and that stderr carries no banner.

## [0.8.0] - 2026-09-26

The first release of fathom as a standalone engine: the `fathom` package and command, and the
Claude Code plugin (commands, skill and MCP server). It ships no banks, arms or ledgers. Your
evaluation data lives in a **data root** of your own, a directory that holds `tasks/`,
`scenarios/`, `ledger/` and `docs/reports/` and is marked by a `fathom.toml` with a
`[data_root]` table (`schema = 1`). `examples/data-root/` is a small complete one to copy
from, and `skills/fathom-eval/reference/authoring.md` is the guide to building a bank.

### Getting started

1. **Install the engine:** `uv tool install git+https://github.com/grimaldost/fathom@v0.8.0`,
   or clone the repository and use `uv run fathom`. A data root needs no `pyproject.toml`.
2. **Create a data root:** `fathom init DIR`. It creates only what is missing and never
   overwrites a file.
3. **Point fathom at it:** set `FATHOM_HOME`, pass `fathom --home DIR`, or run commands from
   inside the data root.
4. **Build a bank and its arms** under `tasks/` and `scenarios/`, following the authoring
   guide, then plan with `fathom run <bank> --dry-run` before any paid run.

### How fathom finds the data root

Every command that reads or writes data resolves one data root, in this order:

1. `fathom --home DIR <command>`;
2. the `FATHOM_HOME` environment variable;
3. the nearest directory at or above the working directory whose `fathom.toml` has a
   `[data_root]` table;
4. the working directory, with a warning on stderr, when it has `tasks/` or `ledger/` but no
   marker.

Otherwise the command stops with an error that says how to create a data root
(`fathom init`) or point at one (`--home`, `FATHOM_HOME`). A relative `--home` or
`FATHOM_HOME` is taken relative to the working directory. A directory named by `--home` or
`FATHOM_HOME` must carry the marker; an unmarked one is an error, not a fall-through. A
`fathom.toml` that is not UTF-8 or not valid TOML stops the search instead of being walked
past; a UTF-8 byte-order mark is accepted, and a UTF-16 or UTF-32 file (what Windows
PowerShell 5.1 writes with `>`) is refused by name.

The marker's `schema` is the layout version of the data root, and this release reads schema 1
only. It must be present and be the integer 1: a marker without it, or with a string, a
float, a boolean or a number below 1, is refused with an error that says what to write, and a
later schema asks you to upgrade fathom. The refusal applies wherever a marker is met, so the search
stops at such a marker instead of walking past it to a data root further up.

Default paths are the data root's own. Paths you pass (`--tasks-dir`, `--scenarios-dir`,
`--ledger-dir`, a relative `FATHOM_STREAM_DIR`) are relative to the directory the command was
started in. The command then runs with the data root as its working directory, so hashes,
resume keys, locks, streams and scorecards are the same wherever you start it. `fathom run`
prints a `data root:` line.

### Added

- **`fathom --home DIR`** and **`FATHOM_HOME`** for every data command, and resolution from
  any directory inside a data root.
- **`fathom init [DIR]`** creates a data root. It writes `fathom.toml` (`[data_root]` with
  `schema = 1`, and a commented-out `[[reconcile.known]]` template), a `.gitignore` listing
  `.fathom/` and `report/`, and a `.gitattributes` whose first rule, `* text=auto eol=lf`,
  pins LF line endings for every text file, followed by explicit rules for `*.md`, `*.toml`,
  `*.py`, `*.json` and `*.jsonl`; it creates `tasks/`, `scenarios/`, `ledger/` and
  `docs/reports/`. Injected files and mounted plugin trees are hashed by their bytes into
  `config_hash`, so a checkout that rewrote line endings would give those arms new hashes and
  re-plan trials already run. `DIR` defaults to `--home`, else the working directory;
  `FATHOM_HOME` is not used. It never overwrites a file and lists each path as created or
  kept: a `fathom.toml` without the table, or with a schema other than 1, is refused with what
  to write, and an existing `.gitignore` or `.gitattributes` that lacks the lines above is
  reported. It refuses an engine checkout or a directory inside one, and prints the next
  steps.
- **`fathom index [--write]`** checks the data root's ledger index
  (`docs/reports/LEDGER-INDEX.md`) against its ledgers, or re-renders it.
  `python -m fathom.ledgerindex [--write] [--root DIR]` does the same. Exit 0 when current or
  written, 1 when stale, 2 when there is no data root to check. A stale index is reported by
  kind: a ledger whose digest changed, a ledger with no row, a row with no ledger, no index
  over existing ledgers, or only the rendering. A root with no ledgers and no index is
  current.
- **`fathom reconcile`** checks that the facts a data root derives twice agree, and opens with
  `reconciling the <data root|engine checkout> at <path>`. Accepted discrepancies live in the
  data root's `fathom.toml` as `[[reconcile.known]]` tables with `check`, `subject`, `key` and
  `reason`. The summary counts checks run and skipped:
  `RECONCILE: OK (N check(s) run, N skipped, N disagreement(s), N excused, N stale
  exception(s))`. `version-sites` runs only in an engine checkout and prints `[SKIPPED]` in a
  data root. Exit 13 covers a disagreement, a malformed exception list, an unknown `--check`
  name and a directory that is neither a marked data root nor an engine checkout.
- **`fathom report`** exits 1 with the path it looked for when the bank has no ledger.
- **`fathom smoke`** ships its canary plugin in the package, so an installed engine can run
  it. The engine-boundary check reads the data root's `scenarios/series.toml`; a data root
  without a series arm runs `fathom smoke --no-engine-boundary`, and the other checks run
  either way.
- **Run locks and kept streams** live at absolute paths under the data root's `.fathom/`.
- **`fathom --version`** prints the installed version, or says the package is not installed.
- **`engine_version` on ledger rows**, the installed fathom version (`"unknown"` when the
  package is not installed). It is provenance only: not part of `config_hash`, the config
  preimage or the resume key, and ignored by every reader.
- **The plugin's MCP server and slash commands** run the engine the plugin ships,
  `uv run --no-dev --frozen --project <plugin root> python -m fathom --home <data root> ...`,
  from the data root directory, with the data root found by the same resolver as the command
  line (`FATHOM_HOME`, else walking up from the working directory). `--no-dev` keeps the
  development tools out of the plugin's environment, and `--frozen` uses the shipped lock
  file without rewriting it. They refuse an unmarked root, a plugin cache directory and the
  plugin's own tree.
- **An example data root** under `examples/data-root/`: bank `example`, task `add`, arms
  `bare` and `nudge`, a ledger and its index. Its README lists free commands to run
  against it.

### Changed

- **Scorecards render as in 0.7.x, with one sentence changed.** A calibration scorecard that
  writes a routing substrate now points at the schema's docstring
  (`routing_substrate` in `src/fathom/calibration.py`) instead of a bank README, and names
  the substrate file relative to the data root. Every other line renders as before; tests pin
  the calibration headings.
- **The engine's own gates ignore a developer's `FATHOM_HOME`.** `FATHOM_HOME` comes before
  the working directory, so with it set, `fathom reconcile` at the engine root checked the
  developer's data root instead of the engine's version sites. The engine-root reconcile now
  runs with the variable cleared, and the example data root is checked with
  `fathom --home examples/data-root reconcile`, which takes precedence over it.
  `CONTRIBUTING.md` lists the gates.
- **The result view drops fewer names.** At any depth it now drops only `plans`, `journal`
  and `.remember`, with the engine-output names (`tracker.jsonl`, `outputs`, `logs`,
  `series.toml`, `prompts`) at the workspace root. Earlier versions also dropped three
  further store directory names. A directory that an arm writes into the workspace under any
  other name now reaches the verifier, and its presence alone can tell which arm ran; keep
  such directories out of the workspace (authoring guide, section 6).
- **`fathom validate` prints a note about spawn streams, not a warning.** When
  `FATHOM_STREAM_DIR` is unset and the scenarios directory holds arms that declare a
  `[context]` inject or a tool grant, it used to print a `WARNING` line. It now prints a
  `note:` line that names those arms, says that `fathom run` keeps their streams under the
  data root's `.fathom/streams/<bank>/`, and says that no action is needed.
- **A gate command leaves nothing in the workspace.** The gated strategies run each gate
  command in the workspace the verifier scores, and a test runner's cache or compiled
  bytecode left there marked the trial as one a gate ran in. Whatever a gate command creates
  in the workspace is now removed when that command exits; files that existed before it
  stay as it left them, and so does what the agent writes between gates. One gate command
  can therefore no longer use another's output: an arm's `[gate] extra` probe cannot import
  something the task's `[gate] run` built, and a gate that needs a build does it in the same
  command.
- **`${task_dir}` and `${workspace}` in a `[gate] extra` command are each substituted as one
  shell word.** A placeholder outside quotes gets double quotes of its own, and one inside
  quotes is escaped for them, so a data root or temporary directory whose path holds a space
  no longer splits the command. The command text in `config_hash` is unchanged.
- **Scorecard headings.** The context calibration section is now headed
  `## Context Size Calibration`, and its pair table
  `### Context size: per-pair small→large right-tier shift`; both headings used to join the
  two words with a hyphen. Anything that finds these sections by their heading text needs the
  new spelling.

### Removed

- **The unused routing study module** (`fathom.routing`) and its tests. No command, report or
  gate called it.

### Fixed

- **Spawned agents no longer receive fathom's own variables or its launch directory.** A
  trial's agent inherited fathom's environment: `FATHOM_HOME` told it where the data root was,
  which holds every task's reference solution and verifier, `FATHOM_STREAM_TAG` carried its
  arm's name, and `PWD` and `OLDPWD` could name the data root the command was started in.
  Every variable whose name starts with `FATHOM_` (compared without regard to case), and
  `PWD` and `OLDPWD`, are now removed from each spawn's environment, for the single-session
  adapter and the series engine alike, as the blindness invariant (ADR-0003) requires. A
  scenario's `[env]` table is applied after the strip and may still set such a name as a
  declared treatment; `${FATHOM_HOME}` or `${PWD}` in a template substitutes as empty.
- **Nor any variable that names the data root by its value.** Stripping by name misses a
  variable such as `VIRTUAL_ENV` or `PATH` that holds the data root's path. While a command
  runs, the data root, and the directories given with `--tasks-dir`, `--scenarios-dir` or
  `--ledger-dir`, are withheld from every agent, series engine, gate and verifier fathom
  starts: a variable whose value names one of them is dropped (`VIRTUAL_ENV`, when fathom
  runs from a virtual environment inside the data root), and `PATH` loses its entries inside
  one and keeps the rest. A directory that is, or holds, the home or the temporary directory
  is not withheld, since every process needs those. `${NAME}` in an `[env]` template reads
  the reduced environment, so a withheld value substitutes as empty.
- **Gate commands no longer receive them either.** The gated strategies ran the task's
  `[gate] run` and the arm's `[gate] extra` commands with fathom's whole environment, and a
  gate's output goes back to the agent in the fix prompt, so a gate that printed its
  environment handed the agent the arm's name and paths under the data root. Gate commands
  now run with the environment a spawn gets, less its config directory
  (`env_for_agent_code`): no `FATHOM_*` variable, no `PWD` or `OLDPWD`, no variable that
  names the data root, with `PATH` keeping only its entries outside it, and none of the API
  credential and routing variables a spawn is denied. A gate that found its tools only
  through a virtual environment inside the data root now fails; install what a gate needs
  outside the data root. `fathom validate` runs a task's gate the same way, so it shows such
  a failure before a run does.
- **A gate that runs past its time limit is stopped with every process under it.** The
  timeout stopped only the shell: on Windows the run then waited for the gate's hung
  children, and elsewhere they ran on and could write into the workspace the verifier was
  about to score. The shell's whole process tree is now stopped, in the gated strategies
  (after 120 seconds) and in `fathom validate` (after 300); a process that detached itself
  from that tree is not reached.
- **The spawn's command line no longer names files in the data root.** Each spawn of a trial
  gets its own copies of the arm's `[context]` file and `[plugins]` directories, made in a
  temporary directory before the spawn and removed after it, and the command line names the
  copies. A plugin copy leaves out `.git`, `.venv`, `__pycache__`, `.in_use` and
  `.orphaned_at`, the names `tree_sha` skips, copies symbolic links as what they point to, and
  sits in a directory named `plugin`, so a mount directory named after its arm does not reach
  the agent. `config_hash` and resume keys do not change. A copy that fails stops the matrix
  as an infrastructure error (exit 10). A plugin that relied on a `.venv` or `.git` of its
  own, or on a path leading out of its directory, now behaves differently in a trial, and what
  a plugin writes into its own tree no longer outlasts the spawn.
- **The arming check and `fathom smoke` spawn as a trial does.** The arming probe (the
  pre-flight in `fathom run`, and `fathom verify-arming`) and smoke's injection and
  plugin-mount spawns now pass per-spawn copies of the `[context]` file and the `[plugins]`
  directories, as a trial's spawn does, so a plugin that does not work from its copy fails
  the arming check before any trial is bought. Because the command line names the copy, the
  context check compares the file's content with the declared body instead of comparing
  paths, and a mount is matched by its manifest name, its declared path or its copy's path.
  When a plugin check fails and the mount holds a name the copy leaves out (`.git`, `.venv`,
  `.in_use`, `.orphaned_at`), the failure says so.
- **The fix prompt no longer shows the task directory's path.** A gated arm's fix spawn was
  shown the gate commands with `${task_dir}` replaced by the task directory's absolute path,
  which lies inside the data root, so an agent whose tools could read outside the workspace
  could open the task's verifier and reference solution. The fix prompt now quotes each gate
  command as written, with `${task_dir}` and `${workspace}` left as placeholders, and the
  gate's output, in the fix prompt and in the trial row's `[gate] extra` excerpt, has every
  spelling of the task directory's path replaced by `${task_dir}`, and then every spelling
  of the data root's path, or of a directory given with a path option, replaced by
  `<withheld>`. The spellings include a path relative to the workspace that climbs out of it
  (`../../...`, which pytest prints when it is shorter) and, on Windows, the short (8.3)
  form. The shown commands are masked the same way. What follows a masked directory in a
  path stays (`<withheld>/ledger/...`), and a path relative to another directory is not
  masked; the authoring guide (section 10, "Tools and default-deny") asks gates to print
  results only.
  Agent code that a gate runs still sees the expanded path, and the process tree can name
  the data root; the same section describes both.
- **The verifier no longer runs in the data root.** `verify.py` inherited fathom's working
  directory, which is the data root while a command runs, and the data root's
  `.fathom/streams/` holds files named after the arms. The verifier now starts in an empty
  temporary directory of its own, removed afterwards with the result view. A verifier that
  builds its paths from `argv[1]` or its own file, as the authoring guide asks, is unaffected.
  This removes only the accidental route through the working directory. The verifier's own
  file still lies in the data root, so code that runs in its process can walk up to the
  streams, the ledger and each task's `solution/`. The authoring guide (section 7) now asks
  verifiers to run the agent's code in a child process started in the result view, and the
  example data root's verifier, which the guide shows in full, now does so.
- **A series trial's `.gitignore` no longer tells it apart.** The result view left out a
  root `.gitignore` that held the block a series engine appends (from a `# PR automation`
  line on), so in a series trial the verifier saw no `.gitignore` where every other arm saw
  the fixture's. The view now cuts the block and keeps the fixture's lines, ends the file at
  its last non-blank line with one line break in every arm, and leaves the file out only
  when nothing else is in it.
- **The plan's ceiling for a series trial counts review spawns.** It priced each PR as one
  implementation spawn and `max_fix_attempts` fix spawns, and left out the reviews the engine
  runs under a blocking `[review]` gate, each with its own cap ($5 by default). When the
  template sets `[review] blocking = true`, each PR is now also priced at
  `1 + max_fix_attempts` review spawns, and the plan's arithmetic line names them
  (`N PRs x (1 impl + F fix + R review) spawns`). A non-blocking or absent review adds
  nothing.
- **The plugin's MCP server starts with `uv run --no-project`.** Without it, uv resolved a
  `pyproject.toml` in the directory Claude Code was opened in, usually the user's own project,
  and built that project's environment before starting the server. The server needs only
  `fastmcp`.
