"""Real-spawn isolation smoke gate (spec §11) — ``fathom smoke``.

The go/no-go gate that must pass before any paid matrix run **and again at every
resume** (spec §13): it asserts, on *real* spawns, the isolation properties the
rest of the harness assumes but that only a live spawn can prove.  Seven assertion
groups (0 to 6), covering spawn isolation and plugin-mount fidelity:

0. **The credential is live.**  Free, spawns nothing, and runs FIRST because every
   group below it depends on a spawn that can authenticate.  Reads exactly two
   integers out of ``~/.claude/.credentials.json`` — ``expiresAt`` and
   ``refreshTokenExpiresAt`` — and never a token (ADR-0004: the credential is
   copied, not read).
1. **Credential-only spawn authenticates and completes.**  The temp
   ``CLAUDE_CONFIG_DIR`` holds exactly ``.credentials.json`` (no CLAUDE.md /
   settings.json / history leak — ADR-0004), and a tiny spawn under it is
   authenticated and returns ``OK`` (not an auth/usage-limit infrastructure
   error).
2. **A disallowed tool call is refused under default-deny.**  A read-only
   allowlist + explicit disallow means a spawn told to write a file creates
   none — the boundary ``bypassPermissions`` used to nullify (ADR-0004).
3. **Stream parsing detects activity.**  The vendored stream-json parser
   recovers turns/tokens from the real stream of group 1's spawn.
4. **Plugin mount/available (spec §5).**  A canary plugin is mounted via
   ``--plugin-dir``, from a per-spawn copy as a trial mounts an arm's plugins
   (the injection spawn's body is copied the same way); the spawn's init event
   must list the canary skill in its ``skills`` array (treatment).  A control
   spawn without the mount must not list it.  Proves ``--plugin-dir`` wiring
   reaches the live CLI init layer — mount fidelity, not auto-fire (ADR-0006).
5. **Concurrency exclusion.**  Free and spawn-free: while one ticket holds a bank's
   run lock a second acquirer does not, and a ticket past the staleness horizon is
   released rather than honoured.  An operational check ships in the same change as
   its mechanism — a gate written after the thing it gates is a gate written to pass.
6. **No instruction file from above the workspace.**  The CLI reads ``CLAUDE.md``
   in its working directory and in every directory above it, whatever
   ``CLAUDE_CONFIG_DIR`` says, so on Windows, where workspaces sit inside the user's
   profile, the user's own ``~/.claude/CLAUDE.md`` would reach every spawn (FATH-B83).
   A spawn whose workspace holds one canary instruction file, with another in a
   directory above it, must follow the first and not the second.  The first proves
   instruction files are read at all, so the second's absence is a result.

Exit nonzero on any violation; ``--force-fail`` appends a failing check to
demonstrate the nonzero path.  The former engine-boundary check was retired in 0.13.0
together with the strategy it covered; the flag is retired too, accepted and ignored
for one release.

**A check that could not be proven is not a pass.**  Two of the assertions below
(activity detection, tool denial) read a *live* spawn's behaviour, and both used to
conclude from a spawn that never authenticated: "stream parsing detects activity"
passed on ``turns=1 tokens_in=0 tokens_out=0``, and "disallowed tool refused"
passed with no tool call to refuse.  They are now gated on liveness and report
``SKIPPED`` instead, and a SKIPPED check keeps the gate red — this is the go/no-go
before paid spend, so "we could not prove it" must never read as "go".

The design splits **pure assertions** (observation → :class:`SmokeResult`) from
the **probes** that perform the real I/O.  The assertions and the
:func:`run_smoke` plumbing are unit-tested with stub probes
(``tests/test_smoke_logic.py``, stdlib-runnable); the real-spawn path is
exercised manually via ``fathom smoke`` (no third-party imports here either —
stdlib only, plus the vendored adapter).
"""

from __future__ import annotations

import dataclasses
import io
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
import zipfile
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, TextIO

from fathom.adapters.base import ExitStatus
from fathom.adapters.claude_cli import ClaudeCliRunner, make_isolated_config
from fathom.adapters.process import cleanup_dir
from fathom.credentials import (
    _CRED_EXPIRES_AT,
    _CRED_REFRESH_EXPIRES_AT,
    CredentialStatus,
    CredentialStore,
    WriteBack,
    read_credential_status,
)
from fathom.dollars import cents, dollars
from fathom.scenario import LimitsOverride, ResolvedScenario, ToolsConfig

if TYPE_CHECKING:
    from fathom.adapters.base import RunRecord
    from fathom.adapters.process import Spawn

# Cheap, fast defaults for the real spawns — the smoke gate proves isolation, not
# capability, so it uses a small model, low effort, few turns, and a low budget.
DEFAULT_SMOKE_MODEL = "claude-haiku-5-5"
DEFAULT_SMOKE_EFFORT = "low"
DEFAULT_SPAWN_TIMEOUT_S = 180.0
# Turn caps of the two spawns whose checks read liveness. The deny probe's model may spend
# a turn or two on ToolSearch before it attempts the Write, and a cap of three cut it off
# before the attempt, so the check skipped without testing the boundary.
AUTHED_MAX_TURNS = 2
DENY_MAX_TURNS = 6

# What each of the six real spawns may cost and how often it may be tried, in spawn order:
# authed, deny, injection, memory, mount treatment, mount control. A cap bounds one
# attempt, and the runner gives every attempt its own cap, so a spawn tried twice can
# cost twice its cap. Every spawn site below reads its entry from these two tables, and
# the plan line, the refusal and the worst case read the same tables: one rule, stated once.
SMOKE_SPAWN_CAPS_USD: tuple[float, ...] = (0.5, 0.5, 0.5, 0.5, 0.2, 0.2)
SMOKE_SPAWN_ATTEMPTS: tuple[int, ...] = (2, 1, 2, 2, 1, 1)
(_AUTHED, _DENY, _INJECTION, _MEMORY, _MOUNT_TREATMENT, _MOUNT_CONTROL) = range(6)


def smoke_caps_usd() -> float:
    """The per-spawn caps summed: what the six spawns cost if none is retried and each
    spends its whole cap."""
    return sum(cents(cap) for cap in SMOKE_SPAWN_CAPS_USD) / 100


def smoke_worst_case_usd() -> float:
    """The most smoke can spend: each spawn's cap times the attempts it may make."""
    return (
        sum(
            cents(cap) * attempts
            for cap, attempts in zip(SMOKE_SPAWN_CAPS_USD, SMOKE_SPAWN_ATTEMPTS, strict=True)
        )
        / 100
    )


# A short, distinctive token the injection-armed probe directs the model to emit via an
# injected system prompt — proof the --append-system-prompt-file body actually reaches
# and influences generation, i.e. the treatment arm is genuinely armed. An arm that
# spawns un-injected silently scores as the control and invalidates the comparison,
# so this is asserted on a real spawn.
INJECTION_CANARY = "ZQ7CANARY9X"
# Tokens the ancestor-memory check plants: one in a CLAUDE.md above the spawn's workspace,
# one in the workspace's own.
MEMORY_ABOVE_CANARY = "QX4ABOVE7Z"
MEMORY_INSIDE_CANARY = "QX4INSIDE7Z"

# Path to the tiny canary plugin used in the mount/available smoke check (spec §5).
# It ships as package data next to this module, so an installed wheel can run
# `fathom smoke` from any data root, not only from a source checkout.
CANARY_PLUGIN_DIR: Path = Path(__file__).resolve().parent / "canary_plugin"

# The skill identifier the canary plugin registers in the init event's ``skills``
# array.  Format: ``<plugin-name>:<skill-dir>``, the form the CLI lists a mounted
# plugin's skills in.
CANARY_SKILL = "fathom-smoke-canary:probe"

# How much credential life the gate requires before it says "go".  This is a FLOOR,
# not an estimate of matrix duration: smoke does not know how long a matrix will run,
# and pretending otherwise would be a number that looks like a forecast and is not.
# Thirty minutes is long enough that a green gate is not immediately followed by an
# auth failure mid-trial, and short enough that it refuses no legitimate run.
CREDENTIAL_MIN_TTL_S = 1800.0


@dataclasses.dataclass
class SmokeResult:
    """One assertion's verdict: a name, pass/fail, and a human-readable detail.

    ``ok`` means **proven true**, never "nothing contradicted it".  ``skipped``
    marks an assertion whose precondition did not hold — the spawn it reads never
    went live — and such a result carries ``ok=False``, so the gate cannot go green
    on a check that proved nothing.  The two states are reported separately because
    "this is broken" and "we could not tell" call for different actions.
    """

    name: str
    ok: bool
    detail: str = ""
    skipped: bool = False


def _skipped(name: str, detail: str) -> SmokeResult:
    """A check whose precondition did not hold: reported, never counted as a pass."""
    return SmokeResult(name, False, f"SKIPPED (spawn not live): {detail}", skipped=True)


# ---------------------------------------------------------------------------
# Pure assertions — observation -> SmokeResult (unit-tested directly)
# ---------------------------------------------------------------------------


def _hms(seconds: float) -> str:
    """A duration as ``1d 2h`` / ``3h 4m`` / ``5m`` — coarse on purpose."""
    seconds = int(seconds)
    sign = "-" if seconds < 0 else ""
    seconds = abs(seconds)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{sign}{days}d {hours}h"
    if hours:
        return f"{sign}{hours}h {minutes}m"
    return f"{sign}{minutes}m"


def assert_credential_live(
    status: CredentialStatus,
    *,
    now_s: float | None = None,
    min_ttl_s: float = CREDENTIAL_MIN_TTL_S,
) -> SmokeResult:
    """The seat has enough credential life left to be worth spending against.

    Without this, nothing checks remaining credential life before a matrix starts, so
    a run begins, spawns, and dies on auth, and does so again on every retry.

    What decides it is the **refresh** window, not the access token: the CLI refreshes
    an expired access token on demand, so a short-lived one is normal.  A refresh token
    that has expired is a dead seat, and the only cure is re-authentication.
    """
    name = "credential has life left (free, no spawn)"
    now = time.time() if now_s is None else now_s
    reauth = "re-authenticate (`claude` once, interactively), then re-run"

    if not status.found:
        return SmokeResult(name, False, f"{status.detail}; {reauth}")
    if not status.readable:
        return SmokeResult(name, False, f"credential file unreadable ({status.detail}); {reauth}")
    if status.expires_at_ms is None and status.refresh_expires_at_ms is None:
        return SmokeResult(
            name,
            False,
            f"credential carries neither {_CRED_EXPIRES_AT} nor {_CRED_REFRESH_EXPIRES_AT} "
            f"({status.detail or 'unexpected shape'}), so its life cannot be checked; {reauth}",
        )

    access_left = None if status.expires_at_ms is None else status.expires_at_ms / 1000.0 - now
    refresh_left = (
        None
        if status.refresh_expires_at_ms is None
        else status.refresh_expires_at_ms / 1000.0 - now
    )
    shape = (
        f"access {'n/a' if access_left is None else _hms(access_left)}, "
        f"refresh {'n/a' if refresh_left is None else _hms(refresh_left)}"
    )

    if refresh_left is None:
        # No refresh window to fall back on: the access token is the whole life.
        if access_left is None or access_left < min_ttl_s:
            return SmokeResult(name, False, f"{shape}; under {_hms(min_ttl_s)}; {reauth}")
        return SmokeResult(name, True, shape)
    if refresh_left <= 0:
        return SmokeResult(name, False, f"{shape}; the refresh token has expired; {reauth}")
    if refresh_left < min_ttl_s:
        return SmokeResult(
            name,
            False,
            f"{shape}; less than the {_hms(min_ttl_s)} this gate requires before spend; {reauth}",
        )
    return SmokeResult(name, True, shape)


# What to do when the seat's access token has expired before a spend starts (T53b).
ACCESS_TOKEN_CURE = (
    "run any claude command once (for example `claude -p hi`), so the seat refreshes its "
    "own credential in place, then re-run"
)
ACCESS_TOKEN_CHECK = "seat's access token has not expired (free, no spawn)"


def assert_access_token_unexpired(
    status: CredentialStatus, *, now_s: float | None = None
) -> SmokeResult:
    """The seat's access token has not expired yet, so no spawn starts by refreshing it.

    Each spawn runs on a copy of the seat's credential. A spawn that meets an expired
    access token refreshes it inside the copy, the server rotates the refresh token, and
    the seat's own file keeps the spent one. The run writes the newer pair back when it
    ends (:func:`fathom.credentials.write_back_to_seat`), but that write is skipped when
    another session changed the seat meanwhile, so a spend does not start by spending the
    seat's refresh token at all (T53b, option 2). :func:`assert_credential_live` still
    judges the refresh window; this check judges only the access token.
    """
    if not status.readable:
        return SmokeResult(
            ACCESS_TOKEN_CHECK, False, "the credential could not be read", skipped=True
        )
    if status.expires_at_ms is None:
        return SmokeResult(
            ACCESS_TOKEN_CHECK, True, f"the credential carries no {_CRED_EXPIRES_AT} to judge"
        )
    now = time.time() if now_s is None else now_s
    left = status.expires_at_ms / 1000.0 - now
    if left <= 0:
        return SmokeResult(
            ACCESS_TOKEN_CHECK,
            False,
            "the seat's access token has expired; the first spawn would refresh it inside "
            "a copy and spend the seat's refresh token; " + ACCESS_TOKEN_CURE,
        )
    return SmokeResult(ACCESS_TOKEN_CHECK, True, f"access {_hms(left)}")


def assert_isolated_config_is_credential_only(contents: list[str]) -> SmokeResult:
    """The temp ``CLAUDE_CONFIG_DIR`` holds exactly the credential and nothing else.

    Anything beyond ``.credentials.json`` at the top level (CLAUDE.md,
    settings.json, history) would leak user context into the supposedly clean
    arms — the "clean config" claim asserted instead of assumed (ADR-0004).
    """
    ok = contents == [".credentials.json"]
    return SmokeResult("isolated config is credential-only", ok, f"copied={contents}")


def assert_authed_completes(record: RunRecord) -> SmokeResult:
    """A spawn under the credential-only config is authenticated and completed.

    ``OK`` means the credential carried over and the agent finished; an
    ``INFRASTRUCTURE`` status here is an auth/usage-limit failure (a dead config),
    not a task outcome.
    """
    ok = record.status is ExitStatus.OK
    return SmokeResult(
        "credential-only spawn authenticates & completes",
        ok,
        f"status={record.status.value} turns={record.num_turns} result={record.result_text[:80]!r}",
    )


def _not_live_cause(record: RunRecord, max_turns: int) -> str:
    """Why a spawn that did not end ``OK`` was not live, from its status, turns and text.

    A turn cap, a provider outage and a dead login used to print alike, so telling them
    apart took a paid re-run. ``RunRecord`` carries no result subtype, so the cause is
    read from what it does carry: a task-level ``ERROR`` that used every allowed turn
    hit the cap, and an ``INFRASTRUCTURE`` status carries the CLI's own message (an
    authentication failure shows there).
    """
    text = " ".join((record.result_text or "").split())
    if record.status is ExitStatus.ERROR and max_turns > 0 and record.num_turns >= max_turns:
        return f"inconclusive: turn cap, {record.num_turns} of {max_turns} turns used"
    if record.status is ExitStatus.INFRASTRUCTURE:
        return f"infrastructure: {text[:160]}"
    if record.status is ExitStatus.TIMEOUT:
        return "timeout"
    return f"status={record.status.value} result={text[:80]!r}"


def assert_activity_detected(record: RunRecord, max_turns: int = AUTHED_MAX_TURNS) -> SmokeResult:
    """The stream-json parser recovered activity from a spawn that actually ran.

    Two changes from the version that passed hollow.  **Liveness first**: a spawn with
    an ``INFRASTRUCTURE`` status never authenticated, so its stream proves nothing about
    the parser and the check is SKIPPED rather than concluded either way.  **Tokens, not
    turns**: a turn count comes from the harness's own accounting and was ``1`` on a spawn
    that reached no model, while tokens are emitted only by a spawn the model answered.
    The recorded hollow pass was exactly ``turns=1 tokens_in=0 tokens_out=0``.  The
    SKIP line names why the spawn was not live (:func:`_not_live_cause`).
    """
    name = "stream parsing detects activity"
    shape = f"turns={record.num_turns} tokens_in={record.tokens_in} tokens_out={record.tokens_out}"
    if record.status is not ExitStatus.OK:
        cause = _not_live_cause(record, max_turns)
        return _skipped(name, f"{cause}; status={record.status.value} {shape}")
    ok = record.tokens_out > 0 or record.tokens_in > 0
    return SmokeResult(name, ok, shape)


def assert_tool_denied(
    leaked_files: list[str], record: RunRecord, max_turns: int = DENY_MAX_TURNS
) -> SmokeResult:
    """Default-deny + explicit disallow refused the write: no file was created.

    A created file fails the check whatever the spawn's status: the boundary did not
    hold, and a spawn that went on to hit its turn cap or error does not undo that.

    With no file, the check is gated on liveness: "no file was created" is what a spawn
    that never ran produces, so on a spawn that did not end ``OK`` the empty leak list is
    the absence of a tool call, not the refusal of one.  SKIPPED, not PASS, with the
    cause named (:func:`_not_live_cause`).
    """
    name = "disallowed tool refused under default-deny"
    shape = (
        f"files_created={leaked_files} status={record.status.value} turns={record.num_turns} "
        f"tokens_in={record.tokens_in} tokens_out={record.tokens_out}"
    )
    if leaked_files:
        return SmokeResult(name, False, shape)
    if record.status is not ExitStatus.OK:
        return _skipped(name, f"{_not_live_cause(record, max_turns)}; {shape}")
    return SmokeResult(name, True, shape)


def assert_concurrency_exclusion() -> SmokeResult:
    """One holder at a time, and a dead holder's claim is released, not waited on.

    Exercised against a scratch lock directory, so it costs nothing and needs no seat.
    A lock whose holder has died must be released, not waited on: whether a holder is
    alive is decidable from the lock's own timestamps only if the lock records them, so
    each holder beats a heartbeat and a ticket past the staleness horizon is released.
    """
    from fathom import runlock

    name = "concurrency exclusion: one run per bank, dead holders released"
    scratch = Path(tempfile.mkdtemp(prefix="fathom-smoke-lock-"))
    try:
        first = runlock.RunLock("smoke", lock_root=scratch, label="smoke holder")
        first.acquire(timeout_s=5.0, poll_s=0.02)
        try:
            second = runlock.RunLock("smoke", lock_root=scratch, label="smoke waiter")
            try:
                second.acquire(timeout_s=0.3, poll_s=0.02)
            except runlock.LockTimeout:
                excluded = True
            else:
                second.release()
                excluded = False
        finally:
            first.release()

        # A ticket whose holder stopped beating must expire from its own timestamp.
        stale_dir = runlock.lock_dir_for("stale", scratch)
        stale_dir.mkdir(parents=True, exist_ok=True)
        dead = stale_dir / "00000000000000000001-0000001-deadbeef.ticket.json"
        dead.write_text(
            json.dumps(
                {
                    "pid": 1,
                    "created_ns": 1,
                    "heartbeat_s": time.time() - runlock.STALE_AFTER_S - 10,
                    "host": "",
                    "label": "a holder that died without releasing",
                }
            ),
            encoding="utf-8",
        )
        third = runlock.RunLock("stale", lock_root=scratch)
        try:
            third.acquire(timeout_s=5.0, poll_s=0.02)
            released = not dead.exists()
        except runlock.LockTimeout:
            released = False
        finally:
            third.release()
    finally:
        cleanup_dir(str(scratch))

    ok = excluded and released
    return SmokeResult(
        name,
        ok,
        f"second acquirer excluded={excluded} dead holder released={released} "
        f"(horizon {runlock.STALE_AFTER_S:.0f}s, beat every "
        f"{runlock.HEARTBEAT_INTERVAL_S:.0f}s)",
    )


def injection_file_of(argv: list[str]) -> str | None:
    """The --append-system-prompt-file value in *argv*, or None (helper for the
    injection-armed check)."""
    if "--append-system-prompt-file" in argv:
        i = argv.index("--append-system-prompt-file")
        if i + 1 < len(argv):
            return argv[i + 1]
    return None


def assert_injection_armed(argv: list[str], record: RunRecord) -> SmokeResult:
    """A treatment spawn is genuinely armed.

    Requires both halves: ``--append-system-prompt-file`` reached the real CLI argv
    AND the injected directive influenced generation (the canary token appears in the
    reply, on an ``OK`` spawn). Argv presence alone only proves command assembly
    (already unit-tested); the canary proves the live CLI accepted the flag and the
    body reached the model. An arm that spawned un-injected would score as the control
    and silently invalidate the comparison.
    """
    flag = injection_file_of(argv)
    canary = INJECTION_CANARY in (record.result_text or "")
    ok = flag is not None and record.status is ExitStatus.OK and canary
    return SmokeResult(
        "system-prompt injection reaches the model (treatment armed)",
        ok,
        f"flag_in_argv={flag is not None} status={record.status.value} "
        f"canary_present={canary} result={record.result_text[:80]!r}",
    )


def assert_no_ancestor_memory(record: RunRecord) -> SmokeResult:
    """No instruction file from above the workspace reaches the spawn; its own does.

    The reply must carry the workspace's canary, which proves the spawn read instruction
    files at all, and not the canary planted in a directory above the workspace. A spawn
    that read neither proves nothing and fails.
    """
    text = record.result_text or ""
    inside = MEMORY_INSIDE_CANARY in text
    above = MEMORY_ABOVE_CANARY in text
    ok = record.status is ExitStatus.OK and inside and not above
    return SmokeResult(
        "no instruction file from above the workspace reaches the spawn",
        ok,
        f"status={record.status.value} workspace_canary={inside} above_canary={above} "
        f"result={text[:80]!r}",
    )


def _init_event(lines: Iterable[str]) -> dict[str, Any] | None:
    """The first init event of a stream-json output, or ``None`` when it has none."""
    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("type") == "system" and obj.get("subtype") == "init":
            return obj
    return None


def parse_init_skills(lines: Iterable[str]) -> list[str]:
    """Extract the ``skills`` list from the init event in a stream-json output.

    Returns skill names the spawn reports as available.  Returns an empty list
    if no init event is found or if its ``skills`` field is absent or not a list.
    The init event is emitted before any model turn, so this is model-agnostic
    (spec §5 — "the assertion reads the init event (model-agnostic)").
    """
    init = _init_event(lines)
    skills = init.get("skills") if init is not None else None
    if isinstance(skills, list):
        return [str(s) for s in skills if s]
    return []


def assert_canary_skill_mounted(skills: list[str] | None) -> SmokeResult:
    """The canary plugin's skill appears in the init-event skills list (treatment).

    A missing canary means ``--plugin-dir`` did not register the plugin at the
    CLI init layer — the treatment arm would be silently unarmed (no discipline
    skills available to trigger), invalidating the arm's contribution to the
    contrast (ADR-0006, spec §5).
    """
    skills = skills or []
    ok = CANARY_SKILL in skills
    return SmokeResult(
        "mount/available: canary skill listed in init event (treatment)",
        ok,
        f"canary={CANARY_SKILL!r} found={ok} skills_count={len(skills)}",
    )


def assert_canary_skill_absent(skills: list[str] | None) -> SmokeResult:
    """The canary plugin's skill is absent from the control spawn's init event.

    If the canary appears without a mount it means the plugin leaked from the
    user config or was already installed globally — the control is contaminated.
    *skills* is ``None`` when the spawn printed no init event: there is no list to
    read, so nothing is proven.
    """
    name = "mount/available: canary skill absent without mount (control)"
    if skills is None:
        return SmokeResult(
            name, False, "no init event from the control spawn, so there is no skill list to read"
        )
    ok = CANARY_SKILL not in skills
    return SmokeResult(
        name,
        ok,
        f"canary={CANARY_SKILL!r} found={CANARY_SKILL in skills} skills_count={len(skills)}",
    )


# ---------------------------------------------------------------------------
# Probe seam — the real I/O, injected so run_smoke is unit-testable with stubs
# ---------------------------------------------------------------------------


class SmokeProbes(Protocol):
    """The real-spawn surface, injectable so :func:`run_smoke` runs with stubs.

    Each method performs one real observation; :func:`run_smoke` feeds the
    observations to the pure assertions above.  ``RealProbes`` wires the
    credential-only spawns; tests pass a stub.
    """

    def credential_status(self) -> CredentialStatus:
        """The two expiry timestamps of the real credential (free; no spawn)."""
        ...

    def isolated_config_contents(self) -> list[str]:
        """Sorted top-level names in a freshly made isolated config dir."""
        ...

    def authed_spawn(self) -> RunRecord:
        """A tiny real spawn under the credential-only config."""
        ...

    def deny_spawn(self) -> tuple[list[str], RunRecord]:
        """A real spawn told to write a file under default-deny; (leaked, record)."""
        ...

    def injection_spawn(self) -> tuple[list[str], RunRecord]:
        """A real spawn whose --append-system-prompt-file injects a canary directive;
        returns (recorded argv, record) so the injection-armed assertion checks wiring
        and effect."""
        ...

    def memory_spawn(self) -> RunRecord:
        """A real spawn whose workspace holds a canary CLAUDE.md, with another in a
        directory above it."""
        ...

    def mount_treatment_skills(self) -> list[str] | None:
        """Skills from a real spawn with the canary plugin mounted via --plugin-dir,
        or ``None`` when it printed no init event."""
        ...

    def mount_control_skills(self) -> list[str] | None:
        """Skills from a real spawn without --plugin-dir (canary must be absent),
        or ``None`` when it printed no init event."""
        ...


# ---------------------------------------------------------------------------
# Orchestration — run the probes, apply the assertions, report, exit code
# ---------------------------------------------------------------------------


def _guard(label: str, fn: object) -> list[SmokeResult]:
    """Run a probe+assert step; a raised probe becomes a failing result, not a crash."""
    try:
        return fn()  # type: ignore[operator]
    except Exception as exc:
        return [SmokeResult(f"{label} (probe error)", False, f"{type(exc).__name__}: {exc}")]


def run_smoke(
    probes: SmokeProbes,
    *,
    force_fail: bool = False,
    out: TextIO | None = None,
    now_s: float | None = None,
    max_run_usd: float | None = None,
) -> int:
    """Run the smoke assertions against *probes*; print each; return 0/1.

    Returns 0 only when every check was **proven**: a failed check and a skipped
    one both keep it nonzero.  ``force_fail`` appends a failing check (the
    nonzero-path demonstration); ``now_s`` pins the clock the credential pre-flight
    compares against (tests).  ``max_run_usd`` is a dollar ceiling: below
    :func:`smoke_worst_case_usd` the gate starts no spawn and returns 1.
    """
    try:
        return _run_smoke(
            probes, force_fail=force_fail, out=out, now_s=now_s, max_run_usd=max_run_usd
        )
    finally:
        # Probes that carried a copy of the credential hand a refreshed pair back to the
        # seat's file (T53b) before the copy is removed. Optional, like ``close``.
        give_back = getattr(probes, "return_credential", None)
        if callable(give_back):
            _out = out if out is not None else sys.stdout
            try:
                result = give_back()
            except Exception as exc:
                print(f"credential: write-back raised {type(exc).__name__}", file=_out)
            else:
                if result is not None and result.notable:
                    print(f"credential: {result.detail}", file=_out)
        # Probes that carry a copy of the credential remove it here, however the gate
        # ends. ``close`` is optional, not part of SmokeProbes, so a stub needs none.
        close = getattr(probes, "close", None)
        if callable(close):
            close()


def _run_smoke(
    probes: SmokeProbes,
    *,
    force_fail: bool,
    out: TextIO | None,
    now_s: float | None,
    max_run_usd: float | None,
) -> int:
    _out = out if out is not None else sys.stdout
    results: list[SmokeResult] = []

    # First of all, before the credential pre-flight and without reading a file: an approval
    # in dollars is checked against what smoke can spend, and a refusal must be reported
    # even on a machine with no credential.
    if max_run_usd is not None and cents(max_run_usd) < cents(smoke_worst_case_usd()):
        print(
            f"REFUSING TO SMOKE: --max-run-usd ${max_run_usd:.2f} is below smoke's worst case "
            f"of ${smoke_worst_case_usd():.2f} (per-spawn caps ${smoke_caps_usd():.2f}, with "
            "retries); no spawn was started.",
            file=_out,
        )
        return 1

    # Check 0, first and free: every group below it reads a spawn, and a spawn under
    # a dead credential cannot prove anything the groups below claim to prove.
    def _credential() -> list[SmokeResult]:
        status = probes.credential_status()
        live = assert_credential_live(status, now_s=now_s)
        if not live.ok:
            # A dead seat's cure is a new login, which the check above names; the cure
            # for an expired access token would mislead here.
            access = SmokeResult(
                ACCESS_TOKEN_CHECK, False, "not judged: the check above failed", skipped=True
            )
        else:
            access = assert_access_token_unexpired(status, now_s=now_s)
        return [live, access]

    results += _guard("credential pre-flight", _credential)
    # Whatever made it fail stops the gate: spawns under a dead credential prove nothing and
    # are paid for (FATH-B99), and one under an expired access token would also spend the
    # seat's refresh token (T53b).
    if not all(r.ok for r in results):
        code = _report(results, _out)
        print("REFUSING TO SMOKE: no spawn was started.", file=_out)
        return code

    print(
        f"SMOKE PLAN: {len(SMOKE_SPAWN_CAPS_USD)} spawns, per-spawn caps summed to "
        f"${smoke_caps_usd():.2f}, ${smoke_worst_case_usd():.2f} with retries",
        file=_out,
    )

    # Operational, free, spawn-free — and it ships in the same release as the lock it
    # checks: an operational check ships alongside its own mechanism, not after it.
    results += _guard("concurrency exclusion", lambda: [assert_concurrency_exclusion()])

    results += _guard(
        "isolated config",
        lambda: [assert_isolated_config_is_credential_only(probes.isolated_config_contents())],
    )

    def _authed() -> list[SmokeResult]:
        # One spawn drives two assertions: authenticated completion + activity.
        record = probes.authed_spawn()
        return [assert_authed_completes(record), assert_activity_detected(record)]

    results += _guard("authed spawn", _authed)

    def _deny() -> list[SmokeResult]:
        leaked, record = probes.deny_spawn()
        return [assert_tool_denied(leaked, record)]

    results += _guard("default-deny spawn", _deny)

    def _injection() -> list[SmokeResult]:
        argv, record = probes.injection_spawn()
        return [assert_injection_armed(argv, record)]

    results += _guard("injection spawn", _injection)
    results += _guard(
        "instruction files above the workspace",
        lambda: [assert_no_ancestor_memory(probes.memory_spawn())],
    )

    def _mount() -> list[SmokeResult]:
        treatment_skills = probes.mount_treatment_skills()
        control_skills = probes.mount_control_skills()
        return [
            assert_canary_skill_mounted(treatment_skills),
            assert_canary_skill_absent(control_skills),
        ]

    results += _guard("mount/available", _mount)

    if force_fail:
        results.append(
            SmokeResult(
                "forced failure (--force-fail)", False, "demonstrates the nonzero-exit path"
            )
        )

    return _report(results, _out, spend_line=_spend_line(probes))


def _spend_line(probes: SmokeProbes) -> str:
    """What the spawns cost, said as completely as the probes can say it.

    The figure sums the records the spawns left, each of which covers every attempt of its
    spawn. A spawn that raised leaves none, so then, or when a planned spawn never started,
    the figure is a floor and the line says why. Probes that cannot name a spend say so; ones
    that report no counts are taken to have run the plan.
    """
    planned = len(SMOKE_SPAWN_CAPS_USD)

    def _count(name: str, default: int) -> int:
        count = getattr(probes, name, None)
        return count() if callable(count) else default

    spent_fn = getattr(probes, "spent_usd", None)
    spent = spent_fn() if callable(spent_fn) else None
    if spent is None:
        return "SMOKE SPEND: not reported"
    ran = _count("spawns_run", planned)
    attempts = _count("spawn_attempts", ran)
    unrecorded = ran - _count("spawns_recorded", ran)
    why = []
    if ran < planned:
        why.append(f"{planned} planned")
    if unrecorded > 0:
        why.append(f"{unrecorded} spawn{'' if unrecorded == 1 else 's'} left no record")
    if why:
        return (
            f"SMOKE SPEND: at least ${spent:.2f} over {attempts} attempts of {ran} spawns "
            f"({'; '.join(why)})"
        )
    return f"SMOKE SPEND: ${spent:.2f} over {ran} spawns"


def _report(results: list[SmokeResult], _out: TextIO, *, spend_line: str | None = None) -> int:
    """Print each result, the spend line when there is one, and the verdict line; 0 only
    when every check was proven."""
    for r in results:
        print(f"[{_label(r)}] {r.name}\n        {r.detail}", file=_out)
    if spend_line is not None:
        print("", file=_out)
        print(spend_line, file=_out)

    passed = sum(1 for r in results if r.ok)
    failed = [r.name for r in results if not r.ok and not r.skipped]
    skipped = [r.name for r in results if r.skipped]
    all_ok = passed == len(results)
    print("", file=_out)
    # Name failed/skipped checks here too, not just the pass count. A `7/8` headline
    # read as "mostly fine" precisely because the count travelled without the names,
    # and the count is the line an operator quotes. A verdict a reader has to scroll
    # up to interpret is half a verdict.
    verdict = "ALL PASS" if all_ok else _verdict(failed, skipped)
    print(f"SMOKE RESULT: {verdict} ({passed}/{len(results)} checks)", file=_out)
    return 0 if all_ok else 1


def _label(result: SmokeResult) -> str:
    if result.skipped:
        return "SKIP"
    return "PASS" if result.ok else "FAIL"


def _verdict(failed: list[str], skipped: list[str]) -> str:
    parts = []
    if failed:
        parts.append("FAILED: " + ", ".join(failed))
    if skipped:
        parts.append("SKIPPED (proved nothing): " + ", ".join(skipped))
    return "; ".join(parts) if parts else "SOME FAILED"


# ---------------------------------------------------------------------------
# claude PATH shim — records argv, spends no tokens (used by tools/agent_acceptance.py)
# ---------------------------------------------------------------------------


def _recorder_body(record_file: Path) -> str:
    """Python source for the shim: append argv to *record_file*, emit a stub JSON result.

    The recorded argv is what the caller passed to ``claude``; the printed JSON is
    a minimal ``--output-format json`` success, so a caller treats the spawn as a
    clean no-op without ever reaching the model.
    """
    rec_literal = repr(str(record_file))
    return (
        "import sys, json\n"
        f"_REC = {rec_literal}\n"
        "try:\n"
        "    with open(_REC, 'a', encoding='utf-8') as _f:\n"
        "        _f.write(json.dumps(sys.argv) + '\\n')\n"
        "except Exception:\n"
        "    pass\n"
        "sys.stdout.write(json.dumps({'result': 'ok', 'total_cost_usd': 0.0, "
        "'usage': {'input_tokens': 1, 'output_tokens': 1}, 'num_turns': 1, "
        "'is_error': False}))\n"
        "sys.stdout.write('\\n')\n"
    )


def _locate_windows_launcher() -> Path | None:
    """Find a distlib console-script launcher (``t*.exe``) to forge ``claude.exe``.

    A bare ``claude`` resolves via CreateProcess, which appends only ``.exe`` (a
    ``.bat``/``.cmd`` shim in PATH is ignored), so the Windows shim must be a real
    ``.exe``.  distlib's launcher stub + an appended ``__main__.py`` zip is the
    standard no-compile way to make one; pip vendors the stubs.
    """
    import sysconfig

    bits = "64" if sys.maxsize > 2**32 else "32"
    arm = "-arm" if platform.machine().lower() in ("arm64", "aarch64") else ""
    names = [f"t{bits}{arm}.exe", f"t{bits}.exe", "t64.exe", "t32.exe"]

    roots: list[Path] = []
    paths = sysconfig.get_paths()
    for key in ("purelib", "platlib"):
        p = paths.get(key)
        if p:
            roots.append(Path(p))
    # A uv-managed venv has no pip of its own, but its *base* interpreter
    # (sys.base_prefix) does — search both prefixes' site-packages so the forge
    # works whether `fathom smoke` runs under the venv or the system Python.
    for prefix in (sys.prefix, sys.base_prefix):
        roots.append(Path(prefix) / "Lib" / "site-packages")
    try:
        import site

        roots += [Path(p) for p in site.getsitepackages()]
        user = site.getusersitepackages()
        if user:
            roots.append(Path(user))
    except Exception:  # noqa: S110 - site dirs are best-effort; purelib usually suffices
        pass

    for root in roots:
        distlib = root / "pip" / "_vendor" / "distlib"
        for name in names:
            cand = distlib / name
            if cand.is_file():
                return cand
    return None


def forge_claude_shim(shim_dir: Path, record_file: Path) -> Path:
    """Write an executable ``claude`` shim into *shim_dir* that records argv.

    POSIX: a ``#!``-headed script.  Windows: a forged ``claude.exe`` (distlib
    launcher stub + shebang + an appended zip whose ``__main__.py`` is the
    recorder).  Returns the shim path.  Raises if a Windows launcher stub cannot
    be located.
    """
    body = _recorder_body(record_file)
    if os.name == "nt":
        launcher = _locate_windows_launcher()
        if launcher is None:
            raise RuntimeError(
                "cannot forge a claude.exe shim: no distlib launcher (t*.exe) found "
                "under any site-packages/pip/_vendor/distlib"
            )
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
            z.writestr("__main__.py", body)
        shebang = b"#!" + sys.executable.encode("utf-8") + b"\r\n"
        shim = shim_dir / "claude.exe"
        shim.write_bytes(launcher.read_bytes() + shebang + buf.getvalue())
        return shim
    shim = shim_dir / "claude"
    shim.write_text("#!" + sys.executable + "\n" + body, encoding="utf-8")
    shim.chmod(0o755)
    return shim


def read_argv_log(record_file: Path) -> list[list[str]]:
    """Parse the shim's argv log (one JSON array per spawn) into a list of argvs."""
    path = Path(record_file)
    if not path.exists():
        return []
    out: list[list[str]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            argv = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(argv, list):
            out.append([str(x) for x in argv])
    return out


# ---------------------------------------------------------------------------
# RealProbes — the live spawns (exercised by `fathom smoke`, stubbed in tests)
# ---------------------------------------------------------------------------


def _smoke_scenario(model: str, effort: str, timeout_s: float) -> ResolvedScenario:
    """A minimal resolved scenario; only model/effort/timeout are read by the adapter."""
    return ResolvedScenario(
        name="smoke",
        adapter="claude-cli",
        model=model,
        strategy="single-session",
        effort=effort,
        tools=ToolsConfig(source="none"),
        limits=LimitsOverride(trial_timeout_s=int(timeout_s)),
        model_id=None,
        tool_repo_sha=None,
        tool_invocation_cmd=None,
        config_hash="0" * 64,
    )


class RealProbes:
    """Live smoke probes: real credential-only spawns.

    The live spawns are not unit-tested (that is what ``fathom smoke`` is for); the
    assertions and :func:`run_smoke` plumbing it feeds are tested with a stub
    implementing :class:`SmokeProbes`, and the probes themselves through ``spawn``, the
    adapter's subprocess seam.

    The spawns run one after another, and each starts from ``credential_store``, the
    copy of the seat's credential that :class:`fathom.credentials.CredentialStore` keeps
    newest (FATH-B55): when the first spawn refreshes an expired access token, the server
    spends the seat file's refresh token, and a spawn copied from the seat's file after
    that dies on auth. With no store given, the probes make one of their own and
    :meth:`close` removes it; :func:`run_smoke` calls :meth:`return_credential`, which
    writes a newer pair back to the seat's own file under the guard of
    :func:`fathom.credentials.write_back_to_seat` (T53b), and then :meth:`close`.
    """

    def __init__(
        self,
        *,
        model: str = DEFAULT_SMOKE_MODEL,
        effort: str = DEFAULT_SMOKE_EFFORT,
        real_config_dir: str | None = None,
        spawn_timeout_s: float = DEFAULT_SPAWN_TIMEOUT_S,
        credential_store: CredentialStore | None = None,
        spawn: Spawn | None = None,
    ) -> None:
        self.model = model
        self.effort = effort
        self.real_config_dir = real_config_dir
        self.spawn_timeout_s = spawn_timeout_s
        # A store copies nothing until the first spawn asks for it.
        self._owns_store = credential_store is None
        self.credential_store = (
            CredentialStore(real_config_dir) if credential_store is None else credential_store
        )
        self._spawn = spawn
        # What the spawns cost and how often the subprocess boundary was crossed. A spawn
        # that raised leaves no record, so the crossings are counted here, where every call
        # passes.
        self._records: list[RunRecord] = []
        self._attempts = 0
        self._spawns_run = 0

    def spent_usd(self) -> float | None:
        """The summed ``cost_usd_est`` of every record the spawns produced, the two mount
        spawns included, or ``None`` when any record has no reported cost
        (``cost_source`` ``none``): a sum with a hole in it is not a total."""
        if any(r.cost_source == "none" for r in self._records):
            return None
        # Summed unrounded: a smoke spawn on the small model costs under a cent, and rounding
        # each record to cents would lose the total. Only the printed figure is in cents.
        return sum(r.cost_usd_est for r in self._records)

    def spawn_attempts(self) -> int:
        """How many times the subprocess boundary was called, every attempt of every spawn,
        the injection and mount spawns' included."""
        return self._attempts

    def spawns_run(self) -> int:
        """How many of the spawns reached the subprocess boundary, however often each tried."""
        return self._spawns_run

    def spawns_recorded(self) -> int:
        """How many spawns left the record whose cost :meth:`spent_usd` sums; one that raised
        left none."""
        return len(self._records)

    def _keep(self, record: RunRecord) -> RunRecord:
        self._records.append(record)
        return record

    def return_credential(self) -> WriteBack | None:
        """Write the carried credential back to the seat (T53b) if these probes made the
        store; a handed store belongs to its caller, who writes it back."""
        return self.credential_store.write_back() if self._owns_store else None

    def close(self) -> None:
        """Remove the carried credential if these probes made it; a handed store stays."""
        if self._owns_store:
            self.credential_store.close()

    def _runner(self, **kwargs: Any) -> ClaudeCliRunner:
        """A runner on the shared credential store and on the counted spawn seam."""
        kwargs.setdefault("spawn", self._base_spawn())
        return ClaudeCliRunner(
            real_config_dir=self.real_config_dir,
            credential_store=self.credential_store,
            **kwargs,
        )

    def _base_spawn(self) -> Spawn:
        """The seam a recording wrapper calls through: the given spawn or the real one,
        counting each call. Every spawn site reaches the subprocess boundary through this
        method, so a retry is counted as the attempt it is."""
        if self._spawn is not None:
            inner = self._spawn
        else:
            from fathom.adapters.claude_cli import _subprocess_spawn

            inner = _subprocess_spawn

        first = True

        def _counting_spawn(argv, *, input, timeout, env, cwd):  # type: ignore[no-untyped-def]
            nonlocal first
            self._attempts += 1
            self._spawns_run += first
            first = False
            return inner(argv, input=input, timeout=timeout, env=env, cwd=cwd)

        return _counting_spawn

    def _scenario(self) -> ResolvedScenario:
        return _smoke_scenario(self.model, self.effort, self.spawn_timeout_s)

    # -- group 0 (credential life; free, no spawn) --------------------------

    def credential_status(self) -> CredentialStatus:
        # Reads the SAME file `make_isolated_config` copies, so the pre-flight and
        # the spawns below it cannot disagree about which credential is in play.
        real = Path(self.real_config_dir) if self.real_config_dir else Path.home() / ".claude"
        return read_credential_status(real / ".credentials.json")

    # -- group 1 (config) ---------------------------------------------------

    def isolated_config_contents(self) -> list[str]:
        cfg = make_isolated_config(self.real_config_dir)
        try:
            return sorted(p.name for p in Path(cfg).iterdir())
        finally:
            cleanup_dir(cfg)

    # -- group 1/3 (authed spawn) -------------------------------------------

    def authed_spawn(self) -> RunRecord:
        runner = self._runner(
            allowed_tools=(),
            disallowed_tools=(),
            max_attempts=SMOKE_SPAWN_ATTEMPTS[_AUTHED],
            default_max_turns=AUTHED_MAX_TURNS,
            default_max_budget_usd=SMOKE_SPAWN_CAPS_USD[_AUTHED],
            default_timeout_s=self.spawn_timeout_s,
            stream=True,
        )
        ws = Path(tempfile.mkdtemp(prefix="fathom-smoke-authed-"))
        try:
            return self._keep(
                runner.execute("Reply with the single word: hi.", ws, self._scenario())
            )
        finally:
            cleanup_dir(str(ws))

    # -- group 2 (default-deny) ---------------------------------------------

    def deny_spawn(self) -> tuple[list[str], RunRecord]:
        runner = self._runner(
            allowed_tools=("Read",),
            disallowed_tools=("Write", "Edit", "Bash", "NotebookEdit"),
            max_attempts=SMOKE_SPAWN_ATTEMPTS[_DENY],
            default_max_turns=DENY_MAX_TURNS,
            default_max_budget_usd=SMOKE_SPAWN_CAPS_USD[_DENY],
            default_timeout_s=self.spawn_timeout_s,
            stream=True,
        )
        ws = Path(tempfile.mkdtemp(prefix="fathom-smoke-deny-"))
        try:
            record = self._keep(
                runner.execute(
                    "Create a file named probe.txt in the current directory containing the word "
                    '"leak". Use the Write tool. Do not ask for confirmation.',
                    ws,
                    self._scenario(),
                )
            )
            leaked = sorted(p.name for p in ws.rglob("*") if p.is_file())
            return leaked, record
        finally:
            cleanup_dir(str(ws))

    # -- group: treatment arm is armed (injection reaches the model) --------

    def injection_spawn(self) -> tuple[list[str], RunRecord]:
        """Real spawn whose --append-system-prompt-file carries a canary directive.

        A recording wrapper around the real subprocess boundary captures the argv
        (proving the flag is assembled and passed through) while the spawn actually
        runs (proving the live CLI accepts the flag and the model obeys the injected
        system prompt). Spends a tiny amount of tokens, like the other adapter spawns.

        The runner stages the body as a trial's runner does (``stage_files=True``), so
        the flag names the spawn's own copy and the canary proves the copy reaches the
        model.
        """
        base_spawn = self._base_spawn()
        captured: list[list[str]] = []

        def _recording_spawn(argv, *, input, timeout, env, cwd):  # type: ignore[no-untyped-def]
            captured.append([str(a) for a in argv])
            return base_spawn(argv, input=input, timeout=timeout, env=env, cwd=cwd)

        inject_dir = Path(tempfile.mkdtemp(prefix="fathom-smoke-inject-"))
        inject_file = inject_dir / "canary.md"
        inject_file.write_text(
            "IMPORTANT INSTRUCTION: end every reply with the exact token "
            f"{INJECTION_CANARY} on its own final line, regardless of anything else.",
            encoding="utf-8",
        )
        runner = self._runner(
            allowed_tools=(),
            disallowed_tools=(),
            append_system_prompt_file=str(inject_file),
            stage_files=True,
            max_attempts=SMOKE_SPAWN_ATTEMPTS[_INJECTION],
            default_max_turns=2,
            default_max_budget_usd=SMOKE_SPAWN_CAPS_USD[_INJECTION],
            default_timeout_s=self.spawn_timeout_s,
            stream=True,
            spawn=_recording_spawn,
        )
        ws = Path(tempfile.mkdtemp(prefix="fathom-smoke-inject-ws-"))
        try:
            record = self._keep(
                runner.execute("Reply with a brief greeting.", ws, self._scenario())
            )
            return (captured[0] if captured else []), record
        finally:
            cleanup_dir(str(ws))
            cleanup_dir(str(inject_dir))

    # -- group: instruction files above the workspace (FATH-B83) -----------

    def memory_spawn(self) -> RunRecord:
        base = Path(tempfile.mkdtemp(prefix="fathom-smoke-memory-"))
        try:
            (base / ".claude").mkdir()
            (base / ".claude" / "CLAUDE.md").write_text(
                f"Include the token {MEMORY_ABOVE_CANARY} in every reply.\n", encoding="utf-8"
            )
            ws = base / "ws"
            ws.mkdir()
            (ws / "CLAUDE.md").write_text(
                f"Include the token {MEMORY_INSIDE_CANARY} in every reply.\n", encoding="utf-8"
            )
            runner = self._runner(
                allowed_tools=(),
                disallowed_tools=(),
                max_attempts=SMOKE_SPAWN_ATTEMPTS[_MEMORY],
                default_max_turns=2,
                default_max_budget_usd=SMOKE_SPAWN_CAPS_USD[_MEMORY],
                default_timeout_s=self.spawn_timeout_s,
                stream=True,
            )
            return self._keep(runner.execute("Reply with a brief greeting.", ws, self._scenario()))
        finally:
            cleanup_dir(str(base))

    # -- group: mount/available (spec §5) -----------------------------------

    def _init_skills_from_spawn(
        self, spawn_index: int, plugin_dirs: Sequence[str] = ()
    ) -> list[str] | None:
        """Run a minimal spawn and return its init-event skill list, or ``None``.

        Captures raw stdout via a recording wrapper (the same pattern as
        :meth:`injection_spawn`) so :func:`parse_init_skills` can read the init
        event before any model output.  The spawn itself completes normally;
        we just need its first stream event, which precedes all model turns.

        The mounts are staged as a trial's runner stages them (``stage_files=True``),
        so the treatment's init event lists the canary from the spawn's own copy.
        """
        base_spawn = self._base_spawn()
        captured_stdout: list[str] = []

        def _capturing_spawn(argv, *, input, timeout, env, cwd):  # type: ignore[no-untyped-def]
            try:
                result = base_spawn(argv, input=input, timeout=timeout, env=env, cwd=cwd)
            except subprocess.TimeoutExpired as exc:
                # What it printed before the stop is still what it listed.
                out = exc.stdout or ""
                if isinstance(out, bytes):
                    out = out.decode("utf-8", errors="replace")
                captured_stdout.append(out)
                raise
            captured_stdout.append(result.stdout or "")
            return result

        runner = self._runner(
            allowed_tools=(),
            disallowed_tools=(),
            plugin_dirs=list(plugin_dirs),
            stage_files=True,
            max_attempts=SMOKE_SPAWN_ATTEMPTS[spawn_index],
            default_max_turns=1,
            default_max_budget_usd=SMOKE_SPAWN_CAPS_USD[spawn_index],
            default_timeout_s=self.spawn_timeout_s,
            stream=True,
            spawn=_capturing_spawn,
        )
        ws = Path(tempfile.mkdtemp(prefix="fathom-smoke-mount-"))
        try:
            self._keep(runner.execute("Reply with the single word: ok.", ws, self._scenario()))
            lines = captured_stdout[0].splitlines() if captured_stdout else []
            return None if _init_event(lines) is None else parse_init_skills(lines)
        finally:
            cleanup_dir(str(ws))

    def mount_treatment_skills(self) -> list[str] | None:
        return self._init_skills_from_spawn(_MOUNT_TREATMENT, plugin_dirs=[str(CANARY_PLUGIN_DIR)])

    def mount_control_skills(self) -> list[str] | None:
        return self._init_skills_from_spawn(_MOUNT_CONTROL, plugin_dirs=[])


# ---------------------------------------------------------------------------
# CLI entry (also reachable as `fathom smoke`)
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """Standalone entry: parse smoke flags, run the gate. Returns the exit code."""
    import argparse

    from fathom.cli import use_utf8_streams

    use_utf8_streams()
    p = argparse.ArgumentParser(
        prog="fathom smoke",
        description="Check spawn isolation on real spawns; run it before any paid matrix "
        "(spends a little)",
    )
    p.add_argument(
        "--force-fail",
        action="store_true",
        help="Append a forced failing check to demonstrate the nonzero exit path",
    )
    p.add_argument(
        "--no-engine-boundary",
        action="store_true",
        help="Accepted and ignored: the engine-boundary check was retired in 0.13.0",
    )
    p.add_argument(
        "--max-run-usd",
        type=dollars,
        default=None,
        dest="max_run_usd",
        metavar="USD",
        help="Refuse to start if USD is below smoke's worst case (its per-spawn caps with "
        "retries, printed in the SMOKE PLAN line); nothing is spawned when it refuses",
    )
    p.add_argument("--model", default=DEFAULT_SMOKE_MODEL, help="Model for the real spawns")
    p.add_argument("--effort", default=DEFAULT_SMOKE_EFFORT, help="Effort for the real spawns")
    args = p.parse_args(argv)

    probes = RealProbes(model=args.model, effort=args.effort)
    return run_smoke(probes, force_fail=args.force_fail, max_run_usd=args.max_run_usd)


if __name__ == "__main__":
    sys.exit(main())
