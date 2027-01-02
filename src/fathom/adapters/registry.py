"""The adapters fathom can run an arm on, and what each one can do.

A scenario's ``adapter`` names an entry of :data:`ADAPTERS`. The ``Runner`` protocol
(:mod:`fathom.adapters.base`) stays the same for every adapter; what differs between them (the
scenario tables they honour, whether they enforce a per-spawn cap, whether they spend the
Claude seat, how an arm is proven armed) is declared once here, so the command line reads it
instead of branching on a name.

An adapter that is not listed is refused before anything is planned, as an unknown strategy
is: run as Claude, a misspelt adapter would score one CLI under the name of another. So is an
arm that declares a table its adapter does not support, which would run without its treatment.

Stdlib only.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

from fathom.adapters.claude_cli import make_claude_runner
from fathom.adapters.opencode_arming import OpencodeArmingProbe
from fathom.adapters.opencode_cli import arm_refusal, make_opencode_runner, opencode_preflight
from fathom.armingprobe import RealArmingProbe
from fathom.smoke import RealProbes

if TYPE_CHECKING:
    from fathom.adapters.base import Runner
    from fathom.armingprobe import ArmingProbe
    from fathom.scenario import ResolvedScenario
    from fathom.smoke import SmokeProbes

# What a scenario can declare that an adapter may be unable to honour. The first four are
# scenario tables; ``tool_specifiers`` is a parenthesised rule in ``tools.allowed`` or
# ``tools.disallowed`` (``Bash(python:*)``), as against a plain tool name.
SCENARIO_TABLES = ("context", "plugins", "settings", "env", "tool_specifiers")


@dataclasses.dataclass(frozen=True)
class AdapterSpec:
    """What one adapter can do, and how to build what runs and checks its arms."""

    name: str
    # (scenario, *, max_budget_usd, credential_store) -> Runner. max_budget_usd is the
    # per-spawn cap asked for, None for the adapter's own default; credential_store is the
    # run's carried Claude login, None unless needs_claude_seat.
    make_runner: Callable[..., Runner]
    # The names from SCENARIO_TABLES the adapter honours.
    supports: frozenset[str]
    # Whether a spawn is stopped at a dollar cap, and at which one by default. The plan's
    # ceiling counts only the arms of an adapter that enforces one.
    enforces_spawn_cap: bool
    default_spawn_cap_usd: float | None
    # Whether a spawn uses the Claude login: the credential check and the carried
    # credential run only when a planned arm needs it.
    needs_claude_seat: bool
    # (this adapter's arms) -> the problems that stop the run, one sentence each; none lets
    # it go on. Called before planning, never in a dry run. None: nothing to check here.
    preflight: Callable[[Sequence[ResolvedScenario]], Sequence[str]] | None = None
    # (*, credential_store) -> ArmingProbe, with the same rule for credential_store. None:
    # no arm of this adapter can be proven armed, so one that declares a treatment fails the
    # arming check before any other arm is probed.
    make_arming_probe: Callable[..., ArmingProbe] | None = None
    # () -> SmokeProbes. None: the smoke gate does not cover this adapter.
    make_smoke_probes: Callable[..., SmokeProbes] | None = None
    # The rule that limits which model providers the adapter's arms may name, if any.
    provider_rule: str | None = None
    # (scenario) -> why the adapter cannot run it as declared, or None. For what the arm file
    # alone shows and a table's presence does not, such as a tool name the adapter does not have.
    arm_refusal: Callable[[ResolvedScenario], str | None] | None = None
    # Whether a spawn is stopped at the task's turn limit. The scorecard calls a trial cut
    # off only where it is; unless an adapter says otherwise, it keeps that warning.
    applies_turn_cap: bool = True


ADAPTERS: dict[str, AdapterSpec] = {
    "claude-cli": AdapterSpec(
        name="claude-cli",
        make_runner=make_claude_runner,
        supports=frozenset(SCENARIO_TABLES),
        enforces_spawn_cap=True,
        default_spawn_cap_usd=5.0,
        needs_claude_seat=True,
        # The credential check stays in `fathom run`, behind needs_claude_seat.
        preflight=None,
        make_arming_probe=RealArmingProbe,
        make_smoke_probes=RealProbes,
        provider_rule=None,
        applies_turn_cap=True,
    ),
    "opencode-cli": AdapterSpec(
        name="opencode-cli",
        make_runner=make_opencode_runner,
        supports=frozenset({"context", "env"}),
        # opencode takes no spending cap; its arms run only against loopback providers.
        enforces_spawn_cap=False,
        default_spawn_cap_usd=None,
        needs_claude_seat=False,
        preflight=opencode_preflight,
        make_arming_probe=OpencodeArmingProbe,
        provider_rule="loopback-only",
        arm_refusal=arm_refusal,
        applies_turn_cap=False,
    ),
}

# The values a scenario's ``adapter`` may carry: a view, so it always agrees with ADAPTERS.
KNOWN_ADAPTERS = ADAPTERS.keys()


def _known(adapter: object) -> bool:
    # The type is checked first: a TOML array reaches here unhashable.
    return isinstance(adapter, str) and adapter in ADAPTERS


def adapter_for(scenario: ResolvedScenario) -> AdapterSpec:
    """The spec of *scenario*'s adapter; ``ValueError`` naming the value when it is unknown."""
    if not _known(scenario.adapter):
        raise ValueError(
            f"unknown adapter {scenario.adapter!r} in scenario {scenario.name!r}; "
            f"known adapters: {', '.join(sorted(ADAPTERS))}"
        )
    return ADAPTERS[scenario.adapter]


def _tool_rules(scenario: ResolvedScenario) -> tuple[object, ...]:
    # As the arm file wrote them: a TOML list may hold values that are not strings.
    return (*scenario.tools.allowed, *scenario.tools.disallowed)


def declared_tables(scenario: ResolvedScenario) -> tuple[str, ...]:
    """The names from :data:`SCENARIO_TABLES` that *scenario* declares, in that order."""
    present = {
        "context": bool(scenario.context.inject),
        "plugins": bool(scenario.plugins.mount),
        "settings": bool(scenario.settings.inject),
        "env": bool(scenario.env.vars),
        "tool_specifiers": any(
            isinstance(rule, str) and "(" in rule for rule in _tool_rules(scenario)
        ),
    }
    return tuple(table for table in SCENARIO_TABLES if present[table])


def refusal(scenario: ResolvedScenario) -> str | None:
    """Why no adapter can run *scenario* as it is declared, or ``None`` when one can."""
    if not _known(scenario.adapter):
        return (
            f"scenario '{scenario.name}' has unknown adapter {scenario.adapter!r}; "
            f"known: {', '.join(sorted(ADAPTERS))}"
        )
    not_strings = [repr(rule) for rule in _tool_rules(scenario) if not isinstance(rule, str)]
    if not_strings:
        return (
            f"scenario '{scenario.name}' has a tool rule that is not a string in [tools]: "
            f"{', '.join(not_strings)}"
        )
    spec = ADAPTERS[scenario.adapter]
    supports = spec.supports
    unsupported = [table for table in declared_tables(scenario) if table not in supports]
    if not unsupported:
        return spec.arm_refusal(scenario) if spec.arm_refusal is not None else None
    return (
        f"scenario '{scenario.name}' declares {', '.join(unsupported)}, which adapter "
        f"'{scenario.adapter}' does not support; supported: "
        f"{', '.join(sorted(supports)) or 'none'}"
    )
