"""Per-scenario arming VERIFICATION — proof a treatment arm is actually armed.

fathom used to validate *declarations*: the inject file exists, the mount dir is
non-empty.  Nothing checked that the treatment reached the spawn and functioned.
An entirely unarmed arm therefore scored as armed, burning money on signal-less trials.

The rule this module enforces: **a declared arming axis must be observed live, or
the run does not start.**  Nothing here infers arming from the absence of
evidence; an axis that cannot be observed reports ``present`` (the treatment
demonstrably reached the spawn boundary) rather than ``verified``, and an axis
that was expected to announce itself and did not is a hard FAIL.

Four axes, each with its own live observation:

===========  ================================================================
``plugins``  every declared mount appears in the init event's ``plugins``
             array; any MCP server the mount serves is healthy AND at least
             one of its registered ``mcp__*`` tools is permitted by the arm's
             own allow-list (if tools are named ``mcp__plugin_<plugin>_<server>__<tool>``
             an allow-list saying ``mcp__<plugin>`` will deny them all)
``settings`` the arm's ``settings.json`` is present in the live spawn's
             isolated config dir with a matching sha256, and a declared
             ``SessionStart`` / ``UserPromptSubmit`` hook actually fired
``env``      each declared variable is present and non-empty in the real
             spawn environment, with no ``${...}`` template left unsubstituted
``context``  ``--append-system-prompt-file`` is in the real argv, and the file
             it names, read while the spawn ran, has the declared non-empty
             body's sha256
===========  ================================================================

The probe spawns the way a trial does: from per-spawn copies of the arm's
``[context]`` body and ``[plugins]`` mounts (``stage_files``), which leave out
``.git``, ``.venv``, ``__pycache__`` and Claude Code's cache markers. So the argv
and the init event name the copies, not the declared paths: the context axis
compares content, and a mount is matched by its manifest name, its declared path
or the path of its copy (the i-th ``--plugin-dir``). A plugin that needs a name
the copy leaves out fails here, as it would fail in every trial.

An observation says where it comes from. ``source="init"`` is a ``claude`` spawn, whose init
event lists what the session loaded; the table above describes it. ``source="config"`` is a
call of opencode, which announces nothing, so it is held to the configuration it was given: the
context file that configuration names takes the place of the argv's; ``env`` is checked the same
way, and no template there may read a name the call's environment does not hold; ``plugins`` and
``settings`` cannot be proven, so they fail.

Pure functions over an :class:`ArmingObservation`; the probe that produces the
observation lives in :mod:`fathom.armingprobe` (for opencode, in
:mod:`fathom.adapters.opencode_arming`) so this module stays stdlib-only and
unit-testable without a spawn.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fathom.scenario import ResolvedScenario
from fathom.streams import MCP_TOOL_PREFIX

# Axes whose treatment must be proven live before a paid matrix starts.
ARMING_AXES = ("plugins", "settings", "env", "context")

# Hook events that fire unprompted in any live spawn.  A settings arm declaring
# one of these has no excuse for silence, so silence is a FAIL.  Everything else
# (PreToolUse, PostToolUse, Stop) needs an action the probe's single no-tool turn
# does not perform, so those arms report `present`, never a green they did not earn.
SELF_FIRING_HOOK_EVENTS = ("SessionStart", "UserPromptSubmit")

# MCP server statuses that mean the server is usable.  Anything else — `failed`,
# `needs-auth`, a `pending` that never resolved — means the arm's tools are not there.
HEALTHY_MCP_STATUSES = ("connected", "ready", "ok")

# The axes an observation of ``source="config"`` can prove. A list of what can be proven, not of
# what cannot, so that an axis added later fails there until someone says how it is shown.
_CONFIG_PROVABLE_AXES = ("env", "context")

_TEMPLATE_RE = re.compile(r"\$\{[^}]*\}")


@dataclasses.dataclass(frozen=True)
class ArmingCheck:
    """One assertion about one axis.

    ``level`` is ``verified`` when the treatment was observed doing its job and
    ``present`` when it was observed reaching the spawn but could not be provoked
    into acting.  Both are passes; the distinction is reported so a reader can see
    which half of the gate is load-bearing rather than assuming the strong one.
    """

    axis: str
    name: str
    ok: bool
    detail: str = ""
    level: str = "present"


@dataclasses.dataclass(frozen=True)
class ArmingObservation:
    """What one real probe spawn observed about a scenario's arming.

    Produced by :mod:`fathom.armingprobe` from a single cheap spawn carrying the
    scenario's OWN mount, allow-list, settings and env, staged the way a trial's
    spawn stages them — a probe with different wiring would prove nothing about the
    arm.
    """

    spawn_ok: bool
    init_present: bool
    plugins: tuple[Mapping[str, Any], ...]
    skills: tuple[str, ...]
    tools: tuple[str, ...]
    mcp_servers: tuple[Mapping[str, Any], ...]
    hooks_fired: tuple[str, ...]
    successful_mcp_calls: tuple[str, ...]
    denied_tools: tuple[str, ...]
    argv: tuple[str, ...]
    spawn_env: Mapping[str, str]
    config_dir_files: tuple[str, ...]
    settings_sha: str | None
    detail: str = ""
    # sha256 of the file the argv's --append-system-prompt-file named, or of context_path
    # when source is "config", read while the spawn ran: the probe's copy is removed when
    # the spawn ends.
    context_sha: str | None = None
    # What the arming is proven by: "init", the init event of the spawn's stream, or
    # "config", the configuration the call was given, for a CLI that announces nothing.
    source: str = "init"
    # The context file the call's configuration names; only with source "config".
    context_path: str | None = None
    # With source "config", the names the call's environment held before [env] was applied,
    # which are all a template can read; None: the names of spawn_env.
    env_names_before: tuple[str, ...] | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def file_sha256(path: str | Path) -> str | None:
    """sha256 of *path*'s bytes, or None if it cannot be read."""
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def _norm(path: str) -> str:
    """A comparable spelling of a filesystem path (case- and separator-insensitive).

    The init event echoes the mount path the CLI resolved, which on Windows may
    differ from the scenario's spelling in drive-letter case and separators.
    Comparing raw strings would report a correctly-mounted plugin as missing.
    """
    try:
        resolved = Path(path).resolve()
    except OSError:
        resolved = Path(path)
    return str(resolved).replace("\\", "/").rstrip("/").lower()


def plugin_name_of(mount_dir: str) -> str | None:
    """The plugin's declared name from ``<mount>/.claude-plugin/plugin.json``."""
    try:
        meta = json.loads(
            (Path(mount_dir) / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None
    name = meta.get("name")
    return str(name) if name else None


def declared_axes(scenario: ResolvedScenario) -> tuple[str, ...]:
    """The arming axes *scenario* declares, in :data:`ARMING_AXES` order."""
    present = {
        "plugins": bool(scenario.plugins.mount),
        "settings": bool(scenario.settings.inject),
        "env": bool(scenario.env.vars),
        "context": bool(scenario.context.inject),
    }
    return tuple(axis for axis in ARMING_AXES if present[axis])


def needs_verification(scenario: ResolvedScenario) -> bool:
    """True when *scenario* declares any treatment that must be proven live."""
    return bool(declared_axes(scenario))


def allowlist_permits(tool: str, allowed: Sequence[str], disallowed: Sequence[str] = ()) -> bool:
    """Would the headless permission layer let *tool* run under these lists?

    Segment-aware on purpose.  A rule matches a tool when it is the tool's exact
    name, when it is a ``__``-delimited PREFIX of it (``mcp__srv`` permits
    ``mcp__srv__call``), or when it carries a parenthesised specifier for the same
    base name (``Bash(python:*)`` permits ``Bash``).  It must NOT match on a bare
    string prefix: ``mcp__codenav`` is a string prefix of nothing useful and is
    emphatically not a segment prefix of ``mcp__plugin_codenav_codenav__find_symbol``
    — treating it as one would bless the exact run this module exists to refuse.
    Under default-deny an empty allow-list permits nothing.
    """

    def _matches(rule: str, name: str) -> bool:
        base = rule.split("(", 1)[0].strip()
        if not base:
            return False
        return base == name or name.startswith(base + "__")

    if any(_matches(rule, tool) for rule in disallowed):
        return False
    return any(_matches(rule, tool) for rule in allowed)


def mcp_tools_in(tools: Sequence[str]) -> list[str]:
    """The ``mcp__*`` entries of a registered-tool list."""
    return [t for t in tools if t.startswith(MCP_TOOL_PREFIX)]


def server_tool_prefix(server_name: str) -> str:
    """The ``mcp__<slug>`` prefix the tools of *server_name* carry.

    The CLI slugifies a server's display name by collapsing every run of
    non-alphanumerics to a single underscore, so ``plugin:codenav:codenav`` serves
    ``mcp__plugin_codenav_codenav__*`` and an account-level connector named
    ``claude.ai Docs`` serves ``mcp__claude_ai_Docs__*``.  Attribution matters:
    ambient account-level connectors can leak into the isolated spawn and register
    tools no arm asked for.  Charging those to an arm is a false positive that fails
    a correctly-armed arm, and a gate that cries wolf is how an operator learns to
    pass the override.
    """
    return MCP_TOOL_PREFIX + re.sub(r"[^A-Za-z0-9]+", "_", server_name).strip("_")


def tools_served_by(servers: Sequence[Mapping[str, Any]], tools: Sequence[str]) -> list[str]:
    """The entries of *tools* attributable to one of *servers*."""
    prefixes = tuple(server_tool_prefix(str(s.get("name", ""))) + "__" for s in servers)
    return [t for t in tools if t.startswith(prefixes)]


def _declared_hook_events(settings_path: str) -> list[str]:
    """Hook event kinds the arm's settings.json declares."""
    try:
        data = json.loads(Path(settings_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    hooks = data.get("hooks") if isinstance(data, dict) else None
    return sorted(str(k) for k in hooks) if isinstance(hooks, dict) else []


def _argv_value(argv: Sequence[str], flag: str) -> str | None:
    for i, tok in enumerate(argv):
        if tok == flag and i + 1 < len(argv):
            return argv[i + 1]
    return None


def _argv_values(argv: Sequence[str], flag: str) -> list[str]:
    """Every value *flag* takes in *argv*, in order (``--plugin-dir`` repeats)."""
    return [argv[i + 1] for i, tok in enumerate(argv[:-1]) if tok == flag]


def _left_out_note(mounts: Sequence[str]) -> str:
    """Which names at the top of each mount the spawn's copy left out, as a hint.

    ``__pycache__`` is not named: no plugin needs it, and naming it would send a
    reader after the wrong cause.
    """
    from fathom.adapters.staging import _STAGE_SKIP

    notes = []
    for mount in mounts:
        names = sorted(n for n in _STAGE_SKIP if n != "__pycache__" and (Path(mount) / n).exists())
        if names:
            notes.append(f"{mount} without {', '.join(names)}")
    if not notes:
        return ""
    return (
        "; the probe spawned from a copy of "
        + "; ".join(notes)
        + ", as every trial does, and a plugin that needs a left-out name does not work "
        "from the copy"
    )


# ---------------------------------------------------------------------------
# Per-axis assertions
# ---------------------------------------------------------------------------


def _check_plugins(sc: ResolvedScenario, obs: ArmingObservation) -> list[ArmingCheck]:
    checks = _check_plugins_unnoted(sc, obs)
    failed = [i for i, c in enumerate(checks) if not c.ok]
    if failed:
        note = _left_out_note(sc.plugins.mount)
        if note:
            first = checks[failed[0]]
            checks[failed[0]] = dataclasses.replace(first, detail=first.detail + note)
    return checks


def _check_plugins_unnoted(sc: ResolvedScenario, obs: ArmingObservation) -> list[ArmingCheck]:
    checks: list[ArmingCheck] = []

    # The name the spawn registered each path under. A mount without a manifest name
    # is named after its directory, and matched by path only.
    name_at_path = {
        _norm(str(p.get("path", ""))): str(p.get("name", "")) for p in obs.plugins if p.get("path")
    }
    registered_names = {str(p.get("name", "")) for p in obs.plugins if p.get("name")}
    # The probe spawns from copies, and the i-th --plugin-dir is the copy of the i-th
    # mount. Paired only when the counts agree, so a copy is never charged to the
    # wrong mount.
    spawned = _argv_values(obs.argv, "--plugin-dir")
    paired = len(spawned) == len(sc.plugins.mount)

    missing: list[str] = []
    matched_names: list[str] = []
    for index, mount in enumerate(sc.plugins.mount):
        name = plugin_name_of(mount)
        paths = [_norm(mount), *([_norm(spawned[index])] if paired else [])]
        by_path = next((name_at_path[p] for p in paths if p in name_at_path), None)
        if by_path is not None or (name and name in registered_names):
            registered_as = name or by_path
            if registered_as:
                matched_names.append(registered_as)
        else:
            missing.append(name or mount)

    checks.append(
        ArmingCheck(
            "plugins",
            "plugins registered in the spawn",
            not missing,
            (
                f"declared={len(sc.plugins.mount)} registered={sorted(registered_names)}"
                + (f" MISSING={missing}" if missing else "")
            ),
            level="verified" if not missing else "present",
        )
    )
    if missing:
        # Everything below reads the mount's tools; without a mount there are none.
        return checks

    # --- MCP servers the mounted plugins serve -----------------------------
    # Attribute by the `plugin:<plugin>:<server>` spelling the init event uses, so
    # ambient account-level connectors (routinely `pending` / `needs-auth`) are
    # never charged to an arm that did not ask for them.
    owned = [
        s
        for s in obs.mcp_servers
        if any(str(s.get("name", "")).startswith(f"plugin:{n}:") for n in matched_names)
    ]
    if owned:
        unhealthy = [
            f"{s.get('name')}={s.get('status')}"
            for s in owned
            if str(s.get("status", "")).lower() not in HEALTHY_MCP_STATUSES
        ]
        checks.append(
            ArmingCheck(
                "plugins",
                "plugin-served MCP servers are healthy",
                not unhealthy,
                f"servers={[s.get('name') for s in owned]}"
                + (f" UNHEALTHY={unhealthy}" if unhealthy else ""),
                level="verified" if not unhealthy else "present",
            )
        )

    # Only the tools the ARM's own servers serve. Ambient account-level connectors
    # register mcp__* tools in every spawn; default-deny already refuses them, and
    # they are no part of this arm's treatment.
    mcp_tools = tools_served_by(owned, obs.tools)
    if owned and not mcp_tools:
        checks.append(
            ArmingCheck(
                "plugins",
                "plugin-served MCP tools registered",
                False,
                f"servers={[s.get('name') for s in owned]} registered NO mcp__* tools — "
                f"the arm's tools are absent from the spawn "
                f"(ambient tools present: {mcp_tools_in(obs.tools)})",
            )
        )
        return checks

    if mcp_tools:
        permitted = [
            t for t in mcp_tools if allowlist_permits(t, sc.tools.allowed, sc.tools.disallowed)
        ]
        ok = bool(permitted)
        detail = f"registered={len(mcp_tools)} permitted={len(permitted)}"
        if not ok:
            # An allow-list that misspells the tool prefix, named precisely enough to fix
            # in one edit.
            detail += (
                f"; the allow-list {list(sc.tools.allowed)} permits NONE of them — e.g. "
                f"{mcp_tools[0]} is registered but every call would be denied. "
                f"Allow the server prefix, e.g. "
                f'"{mcp_tools[0].rsplit("__", 1)[0]}"'
            )
        checks.append(
            ArmingCheck(
                "plugins",
                "registered MCP tools are permitted by the arm's allow-list",
                ok,
                detail,
                level="verified" if ok else "present",
            )
        )

    if obs.denied_tools:
        checks.append(
            ArmingCheck(
                "plugins",
                "no tool call was refused during the probe",
                False,
                f"permission-denied during probe: {list(obs.denied_tools)}",
            )
        )
    return checks


def _check_settings(sc: ResolvedScenario, obs: ArmingObservation) -> list[ArmingCheck]:
    path = sc.settings.inject or ""
    expected = file_sha256(path)
    reached = "settings.json" in obs.config_dir_files and obs.settings_sha is not None
    matches = reached and expected is not None and obs.settings_sha == expected
    checks = [
        ArmingCheck(
            "settings",
            "arm settings.json reached the live spawn config dir",
            bool(matches),
            (
                f"config_dir={list(obs.config_dir_files)} "
                f"observed_sha={(obs.settings_sha or 'none')[:12]} "
                f"expected_sha={(expected or 'unreadable')[:12]}"
            ),
        )
    ]
    if not matches:
        return checks

    declared = _declared_hook_events(path)
    self_firing = [e for e in declared if e in SELF_FIRING_HOOK_EVENTS]
    if self_firing:
        ok = bool(obs.hooks_fired)
        checks.append(
            ArmingCheck(
                "settings",
                "declared session hook fired in the spawn",
                ok,
                f"declares={declared} fired={list(obs.hooks_fired)}"
                + ("" if ok else " — a SessionStart hook that never fires is not wired"),
                level="verified" if ok else "present",
            )
        )
    else:
        checks.append(
            ArmingCheck(
                "settings",
                "settings hooks declared (firing not provokable by the probe)",
                True,
                f"declares={declared or 'no hooks'}; the probe's single no-tool turn "
                "cannot provoke these, so this axis is PRESENT, not VERIFIED",
            )
        )
    return checks


def _names_not_in_call(sc: ResolvedScenario, obs: ArmingObservation) -> list[str]:
    """The names the ``[env]`` templates read that the call's environment did not hold."""
    from fathom.adapters.isolation import _ENV_VAR_RE

    held = obs.spawn_env if obs.env_names_before is None else obs.env_names_before
    read = (name for _, template in sc.env.vars for name in _ENV_VAR_RE.findall(template))
    return [name for name in dict.fromkeys(read) if name != "workspace" and name not in held]


def _check_env(sc: ResolvedScenario, obs: ArmingObservation) -> list[ArmingCheck]:
    missing: list[str] = []
    empty: list[str] = []
    unsubstituted: list[str] = []
    for name, _template in sc.env.vars:
        if name not in obs.spawn_env:
            missing.append(name)
            continue
        value = obs.spawn_env[name]
        if not value.strip():
            empty.append(name)
        elif _TEMPLATE_RE.search(value):
            unsubstituted.append(f"{name}={value}")

    problems = []
    if missing:
        problems.append(f"MISSING={missing}")
    if empty:
        problems.append(f"EMPTY={empty}")
    if unsubstituted:
        problems.append(f"UNSUBSTITUTED={unsubstituted}")
    # A name the call is not given substitutes as empty, and what is left can look like a value.
    # An opencode arm is given a short list of the host's variables, so this befalls set ones.
    if obs.source == "config" and (not_held := _names_not_in_call(sc, obs)):
        problems.append(
            f"NOT_IN_CALL={not_held} (an opencode arm sees only the listed host variables)"
        )
    ok = not problems
    return [
        ArmingCheck(
            "env",
            "declared env vars reach the spawn environment",
            ok,
            f"declared={[n for n, _ in sc.env.vars]}"
            + ("; " + "; ".join(problems) if problems else ""),
            level="verified" if ok else "present",
        )
    ]


def _check_context(sc: ResolvedScenario, obs: ArmingObservation) -> list[ArmingCheck]:
    # The spawn reads a copy of the declared body (a trial's does too), so the path the
    # spawn was given is the copy's and says nothing; the content is what reaches the model.
    if obs.source == "config":
        named = obs.context_path
        label, where = "configured_file", "configuration"
        absent = "no instructions file in the configuration the call was given"
    else:
        named = _argv_value(obs.argv, "--append-system-prompt-file")
        label, where = "argv_file", "argv"
        absent = "--append-system-prompt-file absent from the real argv"
    declared = sc.context.inject or ""
    expected = file_sha256(declared)
    same = named is not None and obs.context_sha is not None and obs.context_sha == expected
    try:
        size = Path(declared).stat().st_size
    except OSError:
        size = -1
    ok = same and size > 0
    detail = (
        f"{label}={named!r} declared={declared!r} body_bytes={size} "
        f"observed_sha={(obs.context_sha or 'none')[:12]} "
        f"expected_sha={(expected or 'unreadable')[:12]}"
    )
    if named is None:
        detail += f" — {absent}"
    elif obs.context_sha is None:
        detail += f" — the file the {where} names could not be read while the spawn ran"
    elif expected is None:
        detail += " — the declared body is unreadable"
    elif not same:
        detail += " — the spawn's file has DIFFERENT content than the arm declares"
    elif size <= 0:
        detail += " — the injected body is empty"
    return [
        ArmingCheck(
            "context",
            f"injected context body reaches the spawn {where}",
            ok,
            detail,
            level="verified" if ok else "present",
        )
    ]


def _not_provable(axis: str) -> list[ArmingCheck]:
    """The failed check of an axis nothing in a configured call can show."""
    return [
        ArmingCheck(
            axis,
            f"declared {axis} observed in the spawn",
            False,
            "not provable on adapter opencode-cli: its calls announce nothing about it",
        )
    ]


_AXIS_CHECKERS = {
    "plugins": _check_plugins,
    "settings": _check_settings,
    "env": _check_env,
    "context": _check_context,
}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def verify_arming(scenario: ResolvedScenario, observation: ArmingObservation) -> list[ArmingCheck]:
    """Every arming check *scenario* earns, given what the probe *observation* saw.

    Returns ``[]`` for an arm declaring no treatment axis — there is nothing to
    prove, and inventing a check for it would be the vacuous-gate failure mode
    this module exists to remove.
    """
    axes = declared_axes(scenario)
    if not axes:
        return []

    if not observation.spawn_ok:
        return [
            ArmingCheck(
                "probe",
                "arming probe spawn completed",
                False,
                f"probe spawn failed: {observation.detail or 'unknown error'} — "
                "arming is UNKNOWN, which is not the same as armed",
            )
        ]
    if observation.source == "config":
        # Both are written for every call, so without them nothing was captured.
        if not (
            observation.config_dir_files and observation.spawn_env.get("OPENCODE_CONFIG_CONTENT")
        ):
            return [
                ArmingCheck(
                    "probe",
                    "arming probe captured the call's configuration",
                    False,
                    "the configuration of the probe's call was not captured — nothing about "
                    "this arm's arming could be observed",
                )
            ]
    elif observation.source != "init":
        return [
            ArmingCheck(
                "probe",
                "arming probe names a known source",
                False,
                f"observation source {observation.source!r} is not known — arming is UNKNOWN, "
                "which is not the same as armed",
            )
        ]
    elif not observation.init_present:
        return [
            ArmingCheck(
                "probe",
                "arming probe observed an init event",
                False,
                "no init event in the probe stream — nothing about this arm's "
                "configuration could be observed",
            )
        ]

    checks: list[ArmingCheck] = []
    for axis in axes:
        if observation.source == "config" and axis not in _CONFIG_PROVABLE_AXES:
            checks.extend(_not_provable(axis))
        else:
            checks.extend(_AXIS_CHECKERS[axis](scenario, observation))
    return checks


def all_ok(checks: Sequence[ArmingCheck]) -> bool:
    """True when every check passed (vacuously true for an unarmed arm)."""
    return all(c.ok for c in checks)


def verify_all(scenarios: Sequence[ResolvedScenario], probe: Any) -> tuple[bool, str]:
    """Verify every arm that declares a treatment; return ``(ok, rendered report)``.

    Probes only the arms that declare an axis, so a matrix of plain arms costs
    nothing to gate.  A probe that raises is a FAILURE, never a skip: "the probe
    broke" and "the arm is armed" must never render the same.
    """
    lines: list[str] = []
    ok = True
    for sc in scenarios:
        if not needs_verification(sc):
            continue
        try:
            observation = probe.observe(sc)
            checks = verify_arming(sc, observation)
        except Exception as exc:
            checks = [
                ArmingCheck(
                    "probe",
                    "arming probe ran",
                    False,
                    f"{type(exc).__name__}: {exc}",
                )
            ]
        ok = ok and all_ok(checks)
        lines.append(render_checks(sc.name, checks))
    return ok, "\n".join(lines)


def render_checks(scenario_name: str, checks: Sequence[ArmingCheck]) -> str:
    """Human-readable block for one scenario's arming verdict."""
    if not checks:
        return f"  {scenario_name}: no arming axis declared — nothing to verify"
    lines = [f"  {scenario_name}:"]
    for c in checks:
        mark = f"PASS/{c.level}" if c.ok else "FAIL"
        lines.append(f"    [{mark}] ({c.axis}) {c.name}")
        if c.detail:
            lines.append(f"           {c.detail}")
    return "\n".join(lines)
