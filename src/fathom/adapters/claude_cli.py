"""Subscription Claude CLI adapter — vendored spawn core.

Vendored from an earlier eval harness's runner per
``docs/adr/0004-vendor-claude-runner-core.md``: the proven, debugged spawn
mechanics are *copied*, not depended on (that harness lives in a repository whose
tools fathom may itself measure), and refactored behind the ``Runner`` protocol
(ADR-0001).  The isolation properties are preserved:

* a temp ``CLAUDE_CONFIG_DIR`` holding only the copied credential — no CLAUDE.md,
  settings.json, or history leaks user context into the supposedly clean arms;
* no instruction file from above the workspace: the CLI also reads ``CLAUDE.md``,
  ``CLAUDE.local.md`` and ``.claude/CLAUDE.md`` in every directory above its working
  directory, whatever ``CLAUDE_CONFIG_DIR`` says, so each spawn gets a settings layer
  (``--settings``) whose ``claudeMdExcludes`` lists them (:func:`write_isolation_settings`),
  and the account's claude.ai connectors are turned off (:func:`make_spawn_env`);
* headless **default-deny**: the command carries no ``--permission-mode`` and no
  ``--dangerously-skip-permissions`` (``bypassPermissions`` auto-approves every
  tool and nullifies the allowlist, so a spawn could write outside its
  workspace); the explicit allow/disallow lists are the actual boundary;
* a spawn environment without the variables that would reroute billing, and
  without fathom's own state: its ``FATHOM_*`` variables, the ``PWD`` /
  ``OLDPWD`` it was started with, and any value naming the data root
  (:func:`make_spawn_env`);
* an argv that names no file under the data root: a trial's runner copies the
  arm's ``[context]`` body and ``[plugins]`` mounts into a directory of the
  spawn's own and passes the copies (:func:`stage_arm_files`);
* ``--output-format stream-json`` parsing that tolerates a stream cut off
  mid-line on timeout;
* retry with a cap on transient (server/network) failures only.

Divergence from the original is expected and managed deliberately, not synced
automatically.  Adaptations to fit the protocol: the skill-activation /
written-text extraction is dropped (the trigger axis is a v1 non-goal); a
``--effort`` flag is added (cross-arm parity, spec §5); auth and subscription
usage-limit responses are classified as **infrastructure** errors so they never
score and never burn a trial's error-retry budget; and a partial stream recovers
what economy it can from assistant messages.

The helpers that do not depend on the CLI live beside this module: the environment a
child gets in :mod:`fathom.adapters.isolation`, the subprocess boundary and process trees
in :mod:`fathom.adapters.process`, the per-spawn copies of an arm's files in
:mod:`fathom.adapters.staging`. Every one of those names stays importable from here.

Stdlib only.  The subprocess boundary is injectable so every test runs with a
stub — no real spawns here (that is the smoke gate's job, spec §11).
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import warnings

# `Iterator` and `Protocol` are no longer used here; they stay so that the names
# importable from this module do not change.
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence  # noqa: F401
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol  # noqa: F401

from fathom.adapters.base import ExitStatus, RunRecord

# Every name that moved to these modules is imported here, used below or not.
from fathom.adapters.isolation import (  # noqa: F401
    _ENV_VAR_RE,
    _HIDDEN_DIRS,
    _SPAWN_ENV_STRIP,
    HARNESS_DIR_VARS,
    HARNESS_ENV_PREFIX,
    _comparable,
    _dir_spellings,
    _subst_env,
    _withholdable,
    env_for_agent_code,
    hidden_dirs,
    hidden_from_children,
    withhold_hidden_dirs,
    without_harness_vars,
)
from fathom.adapters.isolation import apply_env_template as _apply_env_template
from fathom.adapters.process import (  # noqa: F401
    _SHELL_DRAIN_S,
    Spawn,
    _drain_stopped,
    _stop_shell_tree,
    cleanup_dir,
    pid_alive,
    run_shell_bounded,
    terminate_process_tree,
)

# An alias, not a call-through: tests and callers replace `_subprocess_spawn` here, and
# `ClaudeCliRunner` binds it as its default spawn.
from fathom.adapters.process import subprocess_spawn as _subprocess_spawn
from fathom.adapters.staging import (  # noqa: F401
    _STAGE_SKIP,
    STAGED_PLUGIN_DIRNAME,
    _staged_mount_name,
    stage_arm_files,
)

if TYPE_CHECKING:
    from fathom.credentials import CredentialStore
    from fathom.scenario import ResolvedScenario

# stderr/stdout signatures that justify a retry (transient server/network
# failures that a later attempt may clear).
_TRANSIENT = re.compile(
    r"(429|529|overloaded|rate.?limit|\b5\d\d\b|ECONNRESET|ETIMEDOUT|connection reset)",
    re.IGNORECASE,
)

# Auth/credential failures: the subscription login is broken or expired.  Never
# a task outcome and never retryable — more attempts cannot fix auth.
_AUTH = re.compile(
    r"(invalid api key"
    r"|authentication.{0,20}fail"
    r"|not logged ?in"
    r"|please run.{0,20}/?login"
    r"|unauthorized"
    r"|invalid.{0,20}credential"
    r"|oauth.{0,20}(expired|invalid)"
    r"|credit balance is too low)",
    re.IGNORECASE,
)

# Subscription usage-limit / quota exhaustion: a hard cap distinct from a
# transient 429.  Classified infrastructure so it stops the matrix cleanly
# (§10) instead of scoring or burning the trial's retry budget.
_USAGE_LIMIT = re.compile(
    r"(usage limit"
    r"|usage cap"
    r"|reached your (usage |monthly |weekly )?limit"
    r"|limit reached"
    r"|quota (exceeded|exhausted)"
    r"|out of (credits|quota)"
    r"|claude usage limit"
    # Session limit: without this the refusal scores as an ERRORED trial and
    # the matrix consumes many cells burning money unproductively.
    r"|session limit"
    r"|upgrade to (pro|max))",
    re.IGNORECASE,
)

# Auth needs exactly the credential file.  Everything else at the top level of
# ~/.claude leaks user context into the supposedly clean arms: CLAUDE.md carries
# real repo paths and discipline text, settings.json carries permission grants,
# history.jsonl carries past prompts.
_CONFIG_COPY_ALLOWLIST = frozenset({".credentials.json"})

# The instruction files the CLI reads in its working directory and in every directory
# above it, whatever CLAUDE_CONFIG_DIR says. On Windows the temporary directory, where
# workspaces are staged, lies inside the user's profile, so without an exclusion the
# profile's .claude/CLAUDE.md (the user's own global instructions) reaches every spawn as
# the memory of a directory above its workspace.
_MEMORY_FILES = ("CLAUDE.md", "CLAUDE.local.md", ".claude/CLAUDE.md")
# The per-spawn settings layer that excludes them, written into the spawn's own
# configuration directory and passed with --settings. The arm's settings.json is left
# byte-identical, so the arming check still compares it with the declared file.
ISOLATION_SETTINGS = "isolation-settings.json"


# ---------------------------------------------------------------------------
# Isolation — credential-only temp CLAUDE_CONFIG_DIR (vendored verbatim in spirit)
# ---------------------------------------------------------------------------


def make_isolated_config(real_config: str | None = None, settings_file: str | None = None) -> str:
    """Create a temp CLAUDE_CONFIG_DIR that is authenticated and nothing else.

    Only the credential file is copied FROM THE REAL CONFIG — no CLAUDE.md, no
    settings.json, no history, no plugins.  Caller cleans up with
    :func:`cleanup_dir`.

    ``settings_file`` is an OPTIONAL scenario-declared settings.json written into
    the dir as ``settings.json`` — an explicit per-arm treatment (e.g. a
    user-scope PreToolUse hook which, unlike a plugin hook, DOES fire in headless
    ``claude -p``). It is the arm's own declaration, not the user's real
    settings.json (which stays excluded — the point of the allowlist).
    """
    real = Path(real_config or (Path.home() / ".claude"))
    dest = Path(tempfile.mkdtemp(prefix="fathom_cfg_"))
    for name in _CONFIG_COPY_ALLOWLIST:
        src = real / name
        if src.is_file():
            # locked/unreadable; the smoke gate catches a dead config
            with contextlib.suppress(OSError):
                shutil.copy2(src, dest / name)
    if settings_file:
        # missing/unreadable; the factory warns and the arm degrades to control
        with contextlib.suppress(OSError):
            shutil.copy2(settings_file, dest / "settings.json")
    return str(dest)


def ancestor_memory_excludes(workspace: str | os.PathLike[str]) -> list[str]:
    """``claudeMdExcludes`` patterns for every instruction file above *workspace*.

    Absolute, with forward slashes, for each directory above the workspace in each of
    its spellings (as given and resolved: a Windows temporary directory can be an 8.3
    short path). The workspace's own files are not listed: a task's fixture may carry a
    CLAUDE.md, and it is part of the task.
    """
    folders: list[Path] = []
    candidates = [Path(os.path.abspath(workspace))]
    with contextlib.suppress(OSError):
        candidates.append(Path(workspace).resolve())
    for candidate in candidates:
        folders += [f for f in candidate.parents if f not in folders]
    return [
        f"{folder.as_posix().rstrip('/')}/{name}" for folder in folders for name in _MEMORY_FILES
    ]


def write_isolation_settings(config_dir: str, workspace: str | os.PathLike[str]) -> str:
    """Write the settings layer that keeps instruction files from above *workspace* out of
    a spawn into *config_dir*, and return its path for ``--settings``.

    Claude Code merges arrays across settings layers, so an arm's own
    ``claudeMdExcludes`` still applies alongside these.
    """
    path = Path(config_dir) / ISOLATION_SETTINGS
    body = {"claudeMdExcludes": ancestor_memory_excludes(workspace)}
    path.write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")
    return str(path)


def make_spawn_env(config_dir: str) -> dict[str, str]:
    """Base environment for an isolated spawn.

    The host environment minus the billing/routing diverters in
    :data:`_SPAWN_ENV_STRIP` and minus fathom's own state (every ``FATHOM_*``
    variable, the working-directory variables, and any value naming a hidden
    directory such as the data root, :func:`without_harness_vars`), which is
    :func:`env_for_agent_code`, with ``CLAUDE_CONFIG_DIR`` pinned to the
    credential-only temp dir.  Every spawn
    path builds its env here, so none can be rerouted off the copied subscription
    credential by a stray host variable, and none hands the agent fathom's own state.  The host
    environment itself is not modified: fathom still reads its variables in its own
    process.

    The account's claude.ai connectors are turned off
    (``ENABLE_CLAUDEAI_MCP_SERVERS=false``): they reach a session whatever its
    configuration directory, and whether they arrive in time for the init event varies
    from spawn to spawn, so an arm would otherwise carry their tool descriptions in
    some trials and not in others.

    A scenario's ``[env]`` is applied on top of this by :func:`_apply_env_template`.
    """
    env = env_for_agent_code()
    env["CLAUDE_CONFIG_DIR"] = config_dir
    env["ENABLE_CLAUDEAI_MCP_SERVERS"] = "false"
    return env


# ---------------------------------------------------------------------------
# Stream parsing — defensive NDJSON, with partial-stream tolerance
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class _Parsed:
    """Economy + outcome fields recovered from one spawn's output."""

    result_text: str = ""
    cost_usd: float = 0.0
    num_turns: int = 0
    is_error: bool = False
    usage: dict[str, Any] = dataclasses.field(default_factory=dict)
    model_id: str = ""
    models_seen: list[str] = dataclasses.field(default_factory=list)
    cli_version: str = ""
    duration_ms: float = 0.0
    saw_result: bool = False
    # Whether the stream said what the spawn spent: a cost or a usage on a closing event.
    spend_stated: bool = False

    def see_model(self, value: Any) -> None:
        """Add a ``model`` value to ``models_seen`` once; an empty or non-string one is skipped."""
        if isinstance(value, str) and value and value not in self.models_seen:
            self.models_seen.append(value)


def parse_stream(lines: Iterable[str]) -> _Parsed:
    """Parse ``--output-format stream-json`` NDJSON, defensively.

    Tolerates a stream cut off mid-line (the JSON fragment a timeout kill leaves
    behind is skipped).  When the stream ends before the ``result`` event, usage
    and turn count are recovered from the last assistant message so a timed-out
    run still reports the economy it burned.
    """
    p = _Parsed()
    last_assistant_usage: dict[str, Any] = {}
    assistant_turns = 0
    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue  # a stream cut off mid-line — tolerate it
        if not isinstance(obj, dict):
            continue
        # Every model the stream names, whichever event names it: the init event, each
        # assistant message (a subagent's included) and the result.
        p.see_model(obj.get("model"))
        msg = obj.get("message")
        if isinstance(msg, dict):
            p.see_model(msg.get("model"))
        kind = obj.get("type")
        if kind == "system" and obj.get("subtype") == "init":
            p.model_id = obj.get("model") or p.model_id
            # A real init event names the CLI version `claude_code_version`; `version`
            # is the older key some recorded streams carry.
            for key in ("claude_code_version", "version"):
                version = obj.get(key)
                if isinstance(version, str) and version:
                    p.cli_version = version
                    break
        elif kind == "result":
            p.saw_result = True
            p.spend_stated = p.spend_stated or _states_spend(obj)
            p.result_text = obj.get("result") or p.result_text
            p.cost_usd = obj.get("total_cost_usd") or p.cost_usd
            p.num_turns = obj.get("num_turns") or p.num_turns
            p.is_error = bool(obj.get("is_error", p.is_error))
            if isinstance(obj.get("usage"), dict):
                p.usage = obj["usage"]
            duration = obj.get("duration_ms")
            if isinstance(duration, (int, float)):
                p.duration_ms = float(duration)
            model = obj.get("model")
            if isinstance(model, str) and model and not p.model_id:
                p.model_id = model
        elif kind == "assistant":
            if isinstance(msg, dict) and isinstance(msg.get("usage"), dict):
                last_assistant_usage = msg["usage"]
                assistant_turns += 1
    if not p.saw_result:
        # Partial stream: recover what economy we can from assistant messages.
        p.usage = last_assistant_usage
        p.num_turns = assistant_turns
    return p


def _states_spend(result: Mapping[str, Any]) -> bool:
    """Whether a closing ``result`` object carries a cost or a usage, a zero included."""
    return result.get("total_cost_usd") is not None or isinstance(result.get("usage"), dict)


def parse_result_json(stdout: str) -> _Parsed:
    """Parse ``--output-format json`` (a single result object), defensively."""
    try:
        data = json.loads(stdout)
    except (json.JSONDecodeError, ValueError):
        return _Parsed(result_text=stdout)
    if not isinstance(data, dict):
        return _Parsed(result_text=stdout)
    p = _Parsed(saw_result=True, spend_stated=_states_spend(data))
    p.result_text = data.get("result") or ""
    p.cost_usd = data.get("total_cost_usd") or 0.0
    p.num_turns = data.get("num_turns") or 0
    p.is_error = bool(data.get("is_error", False))
    if isinstance(data.get("usage"), dict):
        p.usage = data["usage"]
    duration = data.get("duration_ms")
    if isinstance(duration, (int, float)):
        p.duration_ms = float(duration)
    model = data.get("model")
    if isinstance(model, str):
        p.model_id = model
    p.see_model(model)
    return p


# The counts of a CLI usage mapping that are tokens.
_TOKEN_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)


def _tokens(usage: Mapping[str, Any]) -> tuple[int, int, int]:
    """``(input, output, cache)`` token counts from a CLI usage mapping.

    Cache combines the read + creation buckets the CLI reports separately.
    """
    tin = int(usage.get("input_tokens") or 0)
    tout = int(usage.get("output_tokens") or 0)
    tcache = int(usage.get("cache_read_input_tokens") or 0) + int(
        usage.get("cache_creation_input_tokens") or 0
    )
    return tin, tout, tcache


# A per-family price table once backed a fallback for cases where the CLI reported
# zero cost. That case no longer occurs under subscription auth. What takes its place
# is not another estimate: an absent cost is REPORTED as absent (``cost_source``),
# because a plausible number wearing no label is worse than a gap that says so — the
# whole point of the economy axis.

COST_SOURCE_REPORTED = "reported"
COST_SOURCE_NONE = "none"


def cost_and_source(cost_usd: float, tokens_in: int, tokens_out: int) -> tuple[float, str]:
    """``(cost, source)`` for one spawn, never inventing a number.

    ``tokens_in`` counts the cached input too, which is billed.

    A spawn that consumed no tokens genuinely cost nothing, so zero there is
    ``reported``. A spawn that consumed tokens and reports zero is a GAP: the source
    says so and the caller warns, instead of a price table filling it in and every
    downstream sum reading as measured.
    """
    if cost_usd:
        return cost_usd, COST_SOURCE_REPORTED
    if tokens_in or tokens_out:
        return 0.0, COST_SOURCE_NONE
    return 0.0, COST_SOURCE_REPORTED


def _classify_infrastructure(text: str) -> bool:
    """True when ``text`` carries an auth or subscription usage-limit signature.

    The single-spawn adapter path uses :func:`_spawn_is_infrastructure`, which adds
    the success nuance.
    """
    return bool(_AUTH.search(text) or _USAGE_LIMIT.search(text))


def _spawn_is_infrastructure(stderr: str, result_text: str, *, success: bool) -> bool:
    """Adapter-path classification for a single spawn (auth / usage-limit).

    The CLI reports its OWN infrastructure failures — auth expiry, subscription cap —
    on stderr, or via a non-success result (nonzero exit / ``is_error``). A cleanly
    SUCCESSFUL spawn (``success=True``) completed the task, so any auth / quota /
    usage-limit phrasing in its OUTPUT is task content: an error handler the agent
    wrote, a test named ``test_quota_exceeded``, a CLI hint like "Upgrade to Pro", a
    data source reporting it needs an auth profile. Treating that as infrastructure
    discards a good trial, halts the matrix, and re-burns money on resume — so neither
    signature counts as infrastructure on a successful spawn's result text.

    Both signatures therefore key on the SAME rule: infrastructure iff the signature is
    on the CLI's own stderr, OR the spawn did not cleanly succeed. (Real caps/auth
    refusals carry ``is_error`` / a nonzero exit, so ``success`` is already False for
    them — e.g. the subscription usage-limit result event sets ``is_error: true``.)
    """
    if _USAGE_LIMIT.search(stderr or "") or _AUTH.search(stderr or ""):
        return True
    return bool(
        not success and (_USAGE_LIMIT.search(result_text or "") or _AUTH.search(result_text or ""))
    )


# ---------------------------------------------------------------------------
# Command assembly — pure (no I/O), headless default-deny
# ---------------------------------------------------------------------------


def build_command(
    *,
    model: str,
    effort: str,
    max_turns: int,
    max_budget_usd: float,
    allowed_tools: Sequence[str],
    disallowed_tools: Sequence[str] = (),
    append_system_prompt_file: str | None = None,
    plugin_dirs: Sequence[str] = (),
    stream: bool = True,
    isolation_settings: str | None = None,
) -> list[str]:
    """Assemble the ``claude -p`` argv.  Pure — no I/O.

    No ``--bare`` (it strips the config-bound subscription login); isolation
    comes from the clean ``CLAUDE_CONFIG_DIR`` passed to the spawn.  No
    ``--permission-mode`` and no ``--dangerously-skip-permissions``: bypass
    auto-approves every tool and turns ``--allowed-tools`` into decoration —
    headless default-deny plus the explicit allowlist is the real boundary, with
    ``--disallowed-tools`` as belt-and-braces.  ``--effort`` gives cross-arm
    parity with an orchestration engine (which always passes it; spec §5).
    """
    cmd = [
        "claude",
        "-p",
        "--no-session-persistence",
        "--model",
        model,
        "--effort",
        effort,
        "--max-turns",
        str(max_turns),
        "--allowed-tools",
        ",".join(allowed_tools),
    ]
    if disallowed_tools:
        cmd += ["--disallowed-tools", ",".join(disallowed_tools)]
    if append_system_prompt_file:
        cmd += ["--append-system-prompt-file", append_system_prompt_file]
    for plugin_dir in plugin_dirs:
        cmd += ["--plugin-dir", plugin_dir]
    if isolation_settings:
        cmd += ["--settings", isolation_settings]
    # `is not None`, not truthiness: a cap of 0 means "spend nothing on this spawn", and
    # truthiness silently dropped it — so the single most restrictive cap an operator can
    # ask for was the one value that fell back to the adapter's $5 default.
    if max_budget_usd is not None:
        cmd += ["--max-budget-usd", str(max_budget_usd)]
    cmd += (
        ["--output-format", "stream-json", "--verbose"] if stream else ["--output-format", "json"]
    )
    return cmd


# ---------------------------------------------------------------------------
# The Runner adapter
# ---------------------------------------------------------------------------


class ClaudeCliRunner:
    """Subscription Claude CLI Runner (ADR-0001 / ADR-0004).

    The allow/disallow tool lists are adapter configuration, not scenario
    fields: ``ResolvedScenario`` carries ``model``/``effort``/``limits``
    but no per-tool lists, and default-deny is an adapter-level isolation
    property (ADR-0004).  A strategy executor supplies the lists per arm.
    Per-spawn ``--max-turns`` / ``--max-budget-usd`` likewise default here and
    are overridden per task by the executor.

    ``stage_files`` copies the ``[context]`` body and the ``[plugins]`` mounts into a
    directory of each spawn's own and passes the copies in the argv
    (:func:`stage_arm_files`), so the agent cannot learn where the declared files, and
    so the data root, are. A trial's runner turns it on (``fathom run``); it is off by
    default, and the attributes keep the declared paths either way.

    ``credential_store`` is the run's carried credential
    (:class:`fathom.credentials.CredentialStore`, FATH-B55). When given, each spawn copies
    its credential from the store instead of from ``real_config_dir``, and the store
    keeps the credential the spawn leaves behind if the CLI refreshed it, so the next
    spawn does not start from a refresh token that is already spent. ``None`` (the
    default) copies from ``real_config_dir`` every time, as before.
    """

    def __init__(
        self,
        *,
        allowed_tools: Sequence[str] = (),
        disallowed_tools: Sequence[str] = (),
        append_system_prompt_file: str | None = None,
        plugin_dirs: Sequence[str] = (),
        stage_files: bool = False,
        settings_file: str | None = None,
        real_config_dir: str | None = None,
        credential_store: CredentialStore | None = None,
        max_attempts: int = 3,
        default_max_turns: int = 30,
        default_max_budget_usd: float = 5.0,
        default_timeout_s: float = 1800.0,
        stream: bool = True,
        cli_version: str = "",
        spawn: Spawn = _subprocess_spawn,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.allowed_tools = tuple(allowed_tools)
        self.disallowed_tools = tuple(disallowed_tools)
        self.append_system_prompt_file = append_system_prompt_file
        self.plugin_dirs = tuple(plugin_dirs)
        self.stage_files = stage_files
        self.settings_file = settings_file
        self.real_config_dir = real_config_dir
        self.credential_store = credential_store
        self.max_attempts = max_attempts
        self.default_max_turns = default_max_turns
        self.default_max_budget_usd = default_max_budget_usd
        self.default_timeout_s = default_timeout_s
        self.stream = stream
        self.cli_version = cli_version
        self._spawn = spawn
        self._sleep = sleep
        self._clock = clock
        self._wall_clock = wall_clock

    # -- Runner protocol ----------------------------------------------------

    def execute(
        self,
        prompt: str,
        workspace: Path,
        scenario: ResolvedScenario,
        max_turns: int | None = None,
    ) -> RunRecord:
        """Run ``prompt`` in ``workspace`` under ``scenario``; return a RunRecord.

        Builds the credential-only temp config (and, with ``stage_files``, the copies
        of the arm's files), runs with the retry/classify loop, and always tears both
        down.  ``max_turns`` overrides the adapter default for this spawn (the trial's
        turn budget); ``None`` keeps the default.

        A copy of the arm's files that fails is an infrastructure error: spawning
        without them would run the treatment arm as the control.
        """
        timeout = scenario.limits.trial_timeout_s or self.default_timeout_s
        turns = max_turns if max_turns else self.default_max_turns
        store = self.credential_store
        source = store.seed_dir() if store is not None else self.real_config_dir
        config_dir = make_isolated_config(source, settings_file=self.settings_file)
        stage_dir: str | None = None
        try:
            isolation = write_isolation_settings(config_dir, workspace)
            inject, mounts = self.append_system_prompt_file, self.plugin_dirs
            if self.stage_files and (inject or mounts):
                stage_dir = tempfile.mkdtemp(prefix="fathom_stage_")
                try:
                    inject, mounts = stage_arm_files(
                        Path(stage_dir), inject=inject, plugin_dirs=mounts
                    )
                except OSError as exc:
                    return RunRecord(
                        status=ExitStatus.INFRASTRUCTURE,
                        result_text=(
                            "could not copy the arm's [context]/[plugins] files for the "
                            f"spawn: {type(exc).__name__}: {exc}"
                        )[:500],
                        cli_version=self.cli_version,
                    )
            return self._run(
                prompt,
                str(workspace),
                scenario.model,
                scenario.effort,
                timeout,
                config_dir,
                turns,
                env_template=scenario.env.vars,
                append_system_prompt_file=inject,
                plugin_dirs=mounts,
                isolation_settings=isolation,
            )
        finally:
            if store is not None:
                # Before the directory goes: a credential the CLI refreshed in it is the
                # only one whose refresh token is still live.
                store.absorb(config_dir)
            cleanup_dir(config_dir)
            if stage_dir is not None:
                cleanup_dir(stage_dir)

    # -- internals ----------------------------------------------------------

    def _run(
        self,
        prompt: str,
        cwd: str,
        model: str,
        effort: str,
        timeout: float,
        config_dir: str,
        max_turns: int,
        env_template: Sequence[tuple[str, str]] = (),
        append_system_prompt_file: str | None = None,
        plugin_dirs: Sequence[str] = (),
        isolation_settings: str | None = None,
    ) -> RunRecord:
        cmd = build_command(
            model=model,
            effort=effort,
            max_turns=max_turns,
            max_budget_usd=self.default_max_budget_usd,
            allowed_tools=self.allowed_tools,
            disallowed_tools=self.disallowed_tools,
            append_system_prompt_file=append_system_prompt_file,
            plugin_dirs=plugin_dirs,
            stream=self.stream,
            isolation_settings=isolation_settings,
        )
        env = make_spawn_env(config_dir)
        if env_template:
            env = _apply_env_template(env, env_template, workspace=cwd)
        start = self._clock()
        attempts: list[_Parsed] = []
        for attempt in range(1, self.max_attempts + 1):
            spawn_started_at = self._wall_clock()
            try:
                proc = self._spawn(cmd, input=prompt, timeout=timeout, env=env, cwd=cwd)
            except subprocess.TimeoutExpired as exc:
                return self._timeout_record(exc, attempts, timeout, start)
            except FileNotFoundError:
                # Nothing ran this time; what earlier attempts spent stays.
                missing = _Parsed(result_text="claude CLI not found on PATH", spend_stated=True)
                return self._build_record([*attempts, missing], start, ExitStatus.INFRASTRUCTURE)
            self._tee_stream(proc.stdout or "", attempt, spawn_started_at)
            parsed = self._parse(proc.stdout or "")
            # No closing event, but the CLI exited with an error and said why: the request
            # was refused, not cut off. A kill leaves no message.
            if not parsed.saw_result and proc.returncode > 0 and (proc.stderr or "").strip():
                parsed.spend_stated = True
            attempts.append(parsed)
            success = proc.returncode == 0 and not parsed.is_error
            # Infrastructure (never scored, never retried). A usage-limit/quota signature is
            # never legitimate task content, so it is infrastructure wherever it appears; an
            # auth signature CAN be task content (an env-setup task reporting a profile needs
            # auth), so it is infrastructure only on the CLI's OWN stderr, or when the spawn
            # did not cleanly succeed — a SUCCESSFUL task that merely reports auth status is
            # scored, not misread as a spawn auth failure.
            if _spawn_is_infrastructure(
                proc.stderr or "", parsed.result_text or "", success=success
            ):
                return self._build_record(attempts, start, ExitStatus.INFRASTRUCTURE, proc.stderr)
            if success:
                return self._build_record(attempts, start, ExitStatus.OK, proc.stderr)
            if attempt < self.max_attempts and _TRANSIENT.search(proc.stderr or ""):
                # Exponential backoff with jitter, as in the original.
                self._sleep(min(10 * 2 ** (attempt - 1), 120) + random.uniform(0, 5))
                continue
            break
        if not attempts:
            return RunRecord(status=ExitStatus.ERROR, cli_version=self.cli_version)
        return self._build_record(attempts, start, ExitStatus.ERROR, proc.stderr)

    def _parse(self, stdout: str) -> _Parsed:
        return parse_stream(stdout.splitlines()) if self.stream else parse_result_json(stdout)

    @staticmethod
    def _tee_stream(stdout: str, attempt: int, started_at: float) -> None:
        """Persist the raw spawn stdout when FATHOM_STREAM_DIR is set (opt-in).

        The parsed RunRecord keeps only economy/result fields; post-hoc analyses
        (tool-invocation counts, skill-activation measurement) need the raw
        stream events, which are otherwise discarded. FATHOM_STREAM_TAG (set by
        the run loop per trial) names the file, with the attempt and the wall-clock time
        (seconds since the epoch, *started_at*) at which the spawn began, so files sort by
        when each spawn started, not by when its stream was written. Both variables are
        read here, in fathom's own process; the spawn's env never carries them
        (:func:`make_spawn_env`).
        Best-effort: a persistence failure must never affect the trial.
        """
        stream_dir = os.environ.get("FATHOM_STREAM_DIR")
        if not stream_dir or not stdout:
            return
        try:
            tag = os.environ.get("FATHOM_STREAM_TAG", "untagged")
            safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in tag)
            out = Path(stream_dir)
            out.mkdir(parents=True, exist_ok=True)
            name = f"{safe}--a{attempt}--{round(started_at * 1000)}.ndjson"
            (out / name).write_text(stdout, encoding="utf-8")
        except OSError:
            pass

    def _build_record(
        self,
        attempts: Sequence[_Parsed],
        start: float,
        status: ExitStatus,
        fallback_stderr: str | None = "",
    ) -> RunRecord:
        """The record of a spawn: cost and tokens of every attempt; turns, model and text of
        the last. One attempt that did not say what it spent makes the cost unknown, and what
        the others said stays in the number.
        """
        parsed = attempts[-1]
        tin = tout = tcache = 0
        cost_usd_est, cost_source = 0.0, COST_SOURCE_REPORTED
        for attempt in attempts:
            read, written, cached = _tokens(attempt.usage)
            cost, source = cost_and_source(attempt.cost_usd, read + cached, written)
            tin, tout, tcache = tin + read, tout + written, tcache + cached
            cost_usd_est += cost
            # No tokens seen is not no tokens used when the stream never said what was spent.
            if source == COST_SOURCE_NONE or not attempt.spend_stated:
                cost_source = COST_SOURCE_NONE
        usages = [attempt.usage for attempt in attempts if attempt.usage]
        # One attempt's object is kept whole. Of several, only the token counts can be summed.
        if len(usages) > 1:
            usage = {key: sum(int(u.get(key) or 0) for u in usages) for key in _TOKEN_KEYS}
        else:
            usage = dict(usages[0]) if usages else {}
        duration_s = parsed.duration_ms / 1000.0 if parsed.duration_ms else (self._clock() - start)
        result_text = parsed.result_text or (fallback_stderr or "")[:500]
        if cost_source == COST_SOURCE_NONE:
            consumed = (
                f"consumed {tin} in / {tout} out / {tcache} cached tokens"
                if tin or tout or tcache
                else "did not say what it spent"
            )
            spawn = "a spawn"
            if len(attempts) > 1:
                spawn = f"all {len(attempts)} attempts of a spawn"
            warnings.warn(
                f"no cost reported for {spawn} that {consumed} "
                f"on {parsed.model_id or 'an unnamed model'}; recorded as "
                "cost_source=none rather than estimated from a local price table",
                stacklevel=2,
            )
        return RunRecord(
            status=status,
            tokens_in=tin,
            tokens_out=tout,
            tokens_cache=tcache,
            num_turns=parsed.num_turns,
            duration_s=duration_s,
            cost_usd_est=cost_usd_est,
            cost_source=cost_source,
            model_id=parsed.model_id,
            models_seen=list(dict.fromkeys(m for a in attempts for m in a.models_seen)),
            cli_version=parsed.cli_version or self.cli_version,
            result_text=result_text,
            usage=usage,
            attempts=len(attempts),
        )

    def _timeout_record(
        self,
        exc: subprocess.TimeoutExpired,
        earlier: Sequence[_Parsed],
        timeout: float,
        start: float,
    ) -> RunRecord:
        # Parse whatever streamed before the kill: economy spent pre-timeout must
        # still count, or the report silently undercounts.
        out = exc.stdout or ""
        if isinstance(out, bytes):
            out = out.decode("utf-8", errors="replace")
        parsed = self._parse(out) if out.strip() else _Parsed()
        rec = self._build_record([*earlier, parsed], start, ExitStatus.TIMEOUT)
        # A partial stream has no result event, so prefer the known timeout value.
        rec.duration_s = parsed.duration_ms / 1000.0 if parsed.duration_ms else float(timeout)
        rec.result_text = (rec.result_text + f"\n[TIMEOUT after {timeout}s]").strip()
        return rec


def make_claude_runner(
    scenario: ResolvedScenario,
    *,
    max_budget_usd: float | None,
    credential_store: CredentialStore | None,
) -> ClaudeCliRunner:
    """The runner a trial of *scenario* uses, built from the arm's own declarations.

    Warns on stderr about an arm that would spawn without its tools or its treatment.
    ``max_budget_usd`` is the per-spawn cap; ``None`` keeps the runner's default.
    """
    inject = scenario.context.inject
    if not scenario.tools.allowed:
        # Under headless default-deny an empty allowlist leaves the agent with
        # no tools at all — the arm is unarmed, not evaluated.
        print(
            f"WARNING: scenario '{scenario.name}' has an empty tools.allowed list; "
            "under default-deny the agent cannot read or write the workspace",
            file=sys.stderr,
        )
    if inject is not None and not Path(inject).is_file():
        # The treatment arm declares an injection file that is missing/unreadable:
        # the spawn would carry no skill body and silently degrade to the control.
        print(
            f"WARNING: scenario '{scenario.name}' declares context.inject but the file is "
            f"missing/unreadable ({inject}); the treatment arm would spawn UN-SKILLED",
            file=sys.stderr,
        )
    settings_file = scenario.settings.inject
    if settings_file is not None and not Path(settings_file).is_file():
        # The treatment arm declares a settings.json that is missing/unreadable:
        # the spawn would carry no hook and silently degrade to the control.
        print(
            f"WARNING: scenario '{scenario.name}' declares settings.inject but the file is "
            f"missing/unreadable ({settings_file}); the treatment arm would spawn UN-HOOKED",
            file=sys.stderr,
        )
    for mount_dir in scenario.plugins.mount:
        p = Path(mount_dir)
        try:
            is_usable = p.is_dir() and any(p.iterdir())
        except OSError:
            is_usable = False
        if not is_usable:
            # The treatment arm declares a plugin dir that is missing/empty:
            # the spawn would carry no plugin skills and silently degrade to the control.
            print(
                f"WARNING: scenario '{scenario.name}' declares plugins.mount dir "
                f"'{mount_dir}' but it is missing or empty; "
                "the treatment arm would spawn UNARMED (plugin unavailable)",
                file=sys.stderr,
            )
    budget_kw = {} if max_budget_usd is None else {"default_max_budget_usd": max_budget_usd}
    return ClaudeCliRunner(
        allowed_tools=scenario.tools.allowed,
        disallowed_tools=scenario.tools.disallowed,
        append_system_prompt_file=inject,
        plugin_dirs=scenario.plugins.mount,
        # The declared files lie under the data root, and a path in the argv reaches the
        # agent: each spawn gets copies of its own (ADR-0003).
        stage_files=True,
        settings_file=settings_file,
        credential_store=credential_store,
        **budget_kw,
    )
