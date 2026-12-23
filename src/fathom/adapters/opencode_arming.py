"""The arming probe of opencode arms: one call of the arm, and what it was configured with.

opencode announces nothing about its configuration when it starts, as the ``claude`` CLI does
with its init event, so there is no event to check a treatment against. What can be observed is
what the call was given: its command line, its environment, the files of its private
configuration folder and the context file its configuration names. The observation says so with
``source="config"``, and :mod:`fathom.arming` then checks the axes this can prove (``context``
and ``env``) and fails the others. It proves the configuration, not what the model received.

The call goes through :class:`~fathom.adapters.opencode_cli.OpencodeCliRunner`, so it has the
private home, the environment, the check of the executable's version and every refusal a trial
has, whether or not a pre-flight ran before it. The arm's own model answers it, since the variants
and models of an arm are part of what must work; providers are held to this machine, so it costs
nothing.

Stdlib only; the subprocess boundary is injectable.
"""

from __future__ import annotations

import dataclasses
import json
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fathom.adapters import opencode_cli
from fathom.adapters.base import ExitStatus
from fathom.adapters.process import cleanup_dir
from fathom.arming import ArmingObservation, file_sha256
from fathom.armingprobe import (
    PROBE_PROMPT,
    PROBE_TIMEOUT_S,
    _empty_observation,
    _probe_scenario,
)

if TYPE_CHECKING:
    from fathom.adapters.process import Spawn
    from fathom.credentials import CredentialStore
    from fathom.scenario import ResolvedScenario


def _instructions_path(env: Mapping[str, str]) -> str | None:
    """The context file the configuration in *env* names, or ``None`` when it names no one file."""
    try:
        named = json.loads(env["OPENCODE_CONFIG_CONTENT"])["instructions"]
    except (KeyError, TypeError, ValueError):
        return None
    if isinstance(named, list) and len(named) == 1 and isinstance(named[0], str):
        return named[0]
    return None


def _names_before_env(env: Mapping[str, str]) -> tuple[str, ...]:
    """The names the environment of the call with *env* held before the arm's ``[env]``.

    Its templates read those only, and *env* holds ``[env]``'s own names too. Made again by the
    runner's own functions, from the same providers file and for the same private home.
    """
    providers = opencode_cli.load_providers(os.environ.get(opencode_cli.PROVIDERS_VAR))
    before = opencode_cli.make_opencode_env(
        opencode_cli.PrivateHome(Path(env["OPENCODE_CONFIG_DIR"]).parent),
        config={},
        provider_variables=opencode_cli._provider_variables(providers),
    )
    return tuple(before)


class OpencodeArmingProbe:
    """Makes one call per scenario; the result is kept per ``config_hash``, as the Claude probe's.

    ``credential_store`` is the Claude login of the command, which an opencode arm never uses.
    ``spawn`` replaces the subprocess boundary (tests pass a stub); ``None`` is the runner's own.
    """

    def __init__(
        self,
        *,
        credential_store: CredentialStore | None = None,
        timeout_s: float = PROBE_TIMEOUT_S,
        spawn: Spawn | None = None,
    ) -> None:
        self.timeout_s = timeout_s
        self._spawn = spawn
        self._cache: dict[str, ArmingObservation] = {}

    def observe(self, scenario: ResolvedScenario) -> ArmingObservation:
        cached = self._cache.get(scenario.config_hash)
        if cached is None:
            cached = dataclasses.replace(self._observe_uncached(scenario), source="config")
            self._cache[scenario.config_hash] = cached
        return cached

    def _observe_uncached(self, scenario: ResolvedScenario) -> ArmingObservation:
        spawn = self._spawn or opencode_cli.opencode_spawn
        seen: dict[str, Any] = {}

        def _recording_spawn(argv, *, input, timeout, env, cwd):  # type: ignore[no-untyped-def]
            # The runner first asks the executable for its version, which is not the arm's call.
            # Everything is read before the process starts: the home it lies in is removed when
            # the call ends, and what the agent then does there is not what it was given.
            if list(argv[1:2]) == ["run"]:
                context_path = _instructions_path(env)
                seen.update(
                    argv=tuple(str(a) for a in argv),
                    spawn_env=dict(env),
                    env_names_before=_names_before_env(env),
                    config_dir_files=tuple(sorted(os.listdir(env["OPENCODE_CONFIG_DIR"]))),
                    context_path=context_path,
                    context_sha=file_sha256(context_path) if context_path else None,
                )
            return spawn(argv, input=input, timeout=timeout, env=env, cwd=cwd)

        # The arm's declarations as `make_opencode_runner` passes them; only the prompt, the time
        # limit and the number of attempts differ from a trial's call.
        runner = opencode_cli.OpencodeCliRunner(
            allowed_tools=scenario.tools.allowed,
            disallowed_tools=scenario.tools.disallowed,
            context_file=scenario.context.inject,
            max_attempts=1,
            spawn=_recording_spawn,
        )
        call = _probe_scenario(scenario, scenario.model, scenario.effort, self.timeout_s)
        workspace = Path(tempfile.mkdtemp(prefix="fathom-arming-"))
        try:
            record = runner.execute(PROBE_PROMPT, workspace, call)
        except Exception as exc:
            return _empty_observation(f"{type(exc).__name__}: {exc}")
        finally:
            cleanup_dir(str(workspace))

        detail = f"status={record.status.value} turns={record.num_turns}"
        if record.status is not ExitStatus.OK:
            detail += f": {(record.result_text or 'no reason given')[:600]}"
        return dataclasses.replace(
            _empty_observation(detail), spawn_ok=record.status is ExitStatus.OK, **seen
        )
