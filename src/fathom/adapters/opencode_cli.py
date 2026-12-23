"""The ``opencode`` CLI adapter: arms run by ``opencode run`` against a loopback provider.

What keeps an arm from being anything but what its file declares:

* a private home per call (:class:`PrivateHome`): ``HOME``, the ``XDG_*`` folders, the database
  and the configuration folder all lie in it, and every inherited ``OPENCODE_*``, ``XDG_*`` and
  ``CLAUDE_*`` variable is dropped, since one of them could configure the arm from outside
  ``config_hash`` (:func:`make_opencode_env`);
* one agent per call, whose permissions deny everything the arm does not allow
  (:func:`render_agent_config`), checked in the one form that was measured to hold, before
  planning and again before every spawn (:func:`agent_config_problem`);
* no configuration from outside: opencode reads its configuration files in the workspace and in
  every folder above it, and in a folder of the machine, whatever its home says, so a run with
  one of those in reach is refused (:func:`outside_configuration`). opencode has a switch that
  ignores them, but it also takes away the workspace's own ``AGENTS.md``;
* only loopback providers, declared by the operator in a file whose every key is known
  (:func:`load_providers`), so no arm can reach a provider that bills.

A refusal is an infrastructure outcome and spawns nothing. ``fathom run`` makes the same checks
before it plans (:func:`opencode_preflight`), and refuses there what it can see without a
workspace.

The behaviour described here was measured on opencode 2.2.5, the version of the recorded streams
under ``tests/fixtures/opencode/``. Stdlib only; the subprocess boundary is injectable.
"""

from __future__ import annotations

import dataclasses
import json
import math
import os
import random
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import warnings
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fathom.adapters.base import ExitStatus, RunRecord
from fathom.adapters.claude_cli import _TRANSIENT, _USAGE_LIMIT
from fathom.adapters.isolation import apply_env_template, env_for_agent_code
from fathom.adapters.opencode_stream import OpencodeStream, parse_opencode_stream
from fathom.adapters.process import Spawn, cleanup_dir, terminate_process_tree
from fathom.adapters.staging import stage_arm_files

if TYPE_CHECKING:
    from fathom.credentials import CredentialStore
    from fathom.scenario import ResolvedScenario

# The operator's inputs, read in fathom's own process only: the FATHOM_ prefix is stripped from
# every child's environment.
BINARY_VAR = "FATHOM_OPENCODE_BINARY"
PROVIDERS_VAR = "FATHOM_OPENCODE_PROVIDERS"

_NOT_FOUND = "opencode CLI not found"


class OpencodeRefusal(ValueError):
    """Why a call may not be made as declared. The message is for the operator."""


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------

# The one agent of a call, as the configuration names it and the command picks it.
_AGENT = "worker"
# The effort that asks for no model variant.
_DEFAULT_EFFORT = "default"


def build_opencode_command(*, binary: str, model: str, effort: str) -> list[str]:
    """The ``opencode run`` argv. Pure. The prompt is not in it: it goes on standard input.

    *effort* is a variant of the model (``provider/model#low``). The fixed title saves the extra
    model call that would write one.
    """
    if effort != _DEFAULT_EFFORT and "#" not in model:
        model = f"{model}#{effort}"
    return [
        binary,
        "run",
        "--standalone",
        "--auto",
        "--format",
        "json",
        "--model",
        model,
        "--agent",
        _AGENT,
        "--title",
        "task",
    ]


def resolve_binary(binary: str | None = None) -> str:
    """The executable to spawn: *binary*, else ``FATHOM_OPENCODE_BINARY``, else ``opencode`` on
    PATH, as an absolute path. A batch file is refused: ``cmd.exe`` would parse the arguments
    again."""
    found = binary or os.environ.get(BINARY_VAR) or shutil.which("opencode")
    if not found:
        raise OpencodeRefusal(f"{_NOT_FOUND}: name it in {BINARY_VAR} or put it on PATH")
    # Windows ignores trailing dots and spaces in a file name.
    if found.rstrip(". ").lower().endswith((".cmd", ".bat")):
        raise OpencodeRefusal(
            f"{found} is a batch file, whose arguments cmd.exe parses again; name opencode's own "
            f"executable in {BINARY_VAR}"
        )
    return os.path.abspath(found)


# ---------------------------------------------------------------------------
# The per-call agent and its permissions
# ---------------------------------------------------------------------------

# opencode's permission keys an arm may name. `edit` brings the `write` tool with it, and denying
# `write` alone withdraws both, so `write` is not a key of its own. `subagent` is left out because
# a subagent's session does not inherit its agent's permissions and its usage is not in the stream.
KNOWN_TOOL_KEYS: frozenset[str] = frozenset(
    {"read", "edit", "websearch", "webfetch", "grep", "glob", "shell"}
)
_EVERYTHING = "*"
_OUTSIDE = "external_directory"


def _unknown_tools(allowed: Iterable[str], disallowed: Iterable[str]) -> str | None:
    # The type is checked first: an arm file can hold a value that is not text.
    unknown = [
        t for t in (*allowed, *disallowed) if not (isinstance(t, str) and t in KNOWN_TOOL_KEYS)
    ]
    if not unknown:
        return None
    return (
        f"names tools opencode-cli arms may not: {', '.join(map(repr, unknown))}; "
        f"known: {', '.join(sorted(KNOWN_TOOL_KEYS))} (edit includes writing files; subagents "
        "are not available, because they do not inherit the agent's permissions)"
    )


def render_agent_config(
    *,
    allowed: Sequence[str],
    disallowed: Sequence[str] = (),
    context_path: Path | None = None,
) -> dict[str, Any]:
    """The configuration of one call: its agent, the permissions, the arm's context file.

    Everything is denied, then each *allowed* tool is allowed and each *disallowed* one denied:
    rules apply in order and the last match wins. The same map also stands at the top level,
    where it holds every other agent opencode knows. No system text is given: it would replace
    opencode's own. ``OpencodeRefusal`` when a tool is not a known key.
    """
    unknown = _unknown_tools(allowed, disallowed)
    if unknown is not None:
        raise OpencodeRefusal(f"the arm {unknown}")
    permission = {_EVERYTHING: "deny"}
    permission |= dict.fromkeys(allowed, "allow")
    permission |= dict.fromkeys(disallowed, "deny")
    permission[_OUTSIDE] = "deny"
    config: dict[str, Any] = {
        "agent": {_AGENT: {"mode": "primary", "permission": permission}},
        "permission": dict(permission),
    }
    if context_path is not None:
        config["instructions"] = [context_path.as_posix()]
    return config


@dataclasses.dataclass(frozen=True)
class StagedContext:
    """The arm's context file as this call staged it: in *home*, holding *content*."""

    home: Path
    content: bytes


def agent_config_problem(
    config: object, *, injects: bool, staged: StagedContext | None = None
) -> str | None:
    """What makes *config* another form than the measured one, or ``None``.

    An allow list, because opencode ignores a form it does not know in silence and the denied
    tool then runs: ``agents`` in place of ``agent`` with the same map, for one. *injects* says
    whether the arm declares a context; *staged*, once there is a home, is what its file must be.
    """
    if not isinstance(config, dict):
        return "it is not an object"
    expected = {"agent", "permission"} | ({"instructions"} if injects else set())
    if set(config) != expected:
        return f"its keys are {sorted(config)}, not {sorted(expected)}"
    agents = config["agent"]
    if not isinstance(agents, dict) or set(agents) != {_AGENT}:
        return f"it does not define the one agent {_AGENT!r}"
    agent = agents[_AGENT]
    if (
        not isinstance(agent, dict)
        or set(agent) != {"mode", "permission"}
        or agent["mode"] != "primary"
    ):
        return "its agent is not a primary one with permissions alone"
    permission = agent["permission"]
    if not isinstance(permission, dict):
        return "its permissions are not a map"
    if list(permission)[:1] != [_EVERYTHING] or permission[_EVERYTHING] != "deny":
        return "its first permission does not deny everything"
    if permission.get(_OUTSIDE) != "deny":
        return "it does not deny the folders outside the workspace"
    for key, value in permission.items():
        if key not in KNOWN_TOOL_KEYS | {_EVERYTHING, _OUTSIDE}:
            return f"its permission {key!r} is not a known one"
        if value not in ("allow", "deny"):
            return f"its permission {key!r} is neither allow nor deny"
    top = config["permission"]
    if not isinstance(top, dict) or list(top.items()) != list(permission.items()):
        return "its top-level permissions are not the agent's"
    return _instructions_problem(config["instructions"], staged) if injects else None


def _instructions_problem(value: object, staged: StagedContext | None) -> str | None:
    if not isinstance(value, list) or len(value) != 1 or not isinstance(value[0], str):
        return "its instructions are not one file"
    if staged is None:
        return None
    try:
        path = Path(value[0]).resolve()
        if not path.is_relative_to(staged.home.resolve()):
            return "its instructions file is outside the private home"
        content = path.read_bytes()
    except (OSError, ValueError):
        return "its instructions file cannot be read"
    if content != staged.content:
        return "its instructions file is not what was written there"
    return None


def _config_refusal(problem: str) -> str:
    return f"the permission configuration of this call is not in the form that holds: {problem}"


# ---------------------------------------------------------------------------
# What an arm may declare
# ---------------------------------------------------------------------------

# Variables an arm's [env] may not set: each would undo the isolation the runner gives every
# arm. opencode takes its configuration, permissions and home from them, and its working folder
# from PWD when that is set; NO_PROXY keeps its requests to this machine off a host proxy.
_RESERVED_PREFIXES = ("OPENCODE_", "XDG_")
_RESERVED_NAMES = frozenset({"HOME", "USERPROFILE", "PWD", "NO_PROXY"})


def _provider_of(model: str) -> str:
    return model.partition("/")[0]


def arm_refusal(scenario: ResolvedScenario) -> str | None:
    """Why this adapter cannot run *scenario* as it is declared, or ``None``.

    Reads the arm alone, so ``fathom run --dry-run`` and ``verify-arming`` refuse it too.
    """
    problem = _unknown_tools(scenario.tools.allowed, scenario.tools.disallowed)
    provider, _, name = str(scenario.model).partition("/")
    reserved = [
        n
        for n, _ in scenario.env.vars
        if n.upper().startswith(_RESERVED_PREFIXES) or n.upper() in _RESERVED_NAMES
    ]
    if problem is not None:
        pass
    elif not provider or not name:
        problem = f"has model {scenario.model!r}; an opencode-cli arm writes it as provider/model"
    elif "#" in scenario.model and scenario.effort != _DEFAULT_EFFORT:
        problem = (
            f"asks for effort {scenario.effort!r} on model {scenario.model!r}, which names a "
            f"variant already; write one of them, with effort {_DEFAULT_EFFORT!r} for the second"
        )
    elif reserved:
        problem = f"sets {', '.join(reserved)} in [env], which the opencode-cli adapter sets itself"
    elif scenario.plugins.mount or scenario.settings.inject:
        problem = "declares plugins or settings, which adapter 'opencode-cli' does not support"
    return None if problem is None else f"scenario {scenario.name!r} {problem}"


# ---------------------------------------------------------------------------
# The providers file
# ---------------------------------------------------------------------------

_PROVIDER_KEYS = frozenset({"name", "env", "package", "settings", "models"})
_MODEL_KEYS = frozenset({"name", "cost"})

# Written out rather than taken apart with a URL parser: opencode's may read an unusual spelling
# (a user part, a backslash, a tab) as another host than Python's does.
_LOOPBACK_URL = re.compile(
    r"https?://(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]{1,5})?(?:/[A-Za-z0-9._~/-]*)?",
    re.IGNORECASE | re.ASCII,
)
# opencode replaces these in its configuration's text with a variable's or a file's content.
_SUBSTITUTION = re.compile(r"\{(?:env|file):", re.IGNORECASE)


def load_providers(path: str | None) -> dict[str, dict[str, Any]]:
    """The ``providers`` object of the operator's file, every key of it known.

    ``OpencodeRefusal`` when the file is missing or malformed, holds anything else, or names a
    provider whose base URL is not on this machine. A key that is not known is refused rather
    than passed on: it might carry a second URL that opencode would honour.
    """
    if not path:
        raise OpencodeRefusal(f"{PROVIDERS_VAR} is not set: it names the file of providers")
    where = f"{PROVIDERS_VAR} ({os.path.abspath(path)})"
    try:
        value = json.loads(
            Path(path).read_text(encoding="utf-8-sig"),
            object_pairs_hook=_without_repeats,
            parse_constant=_no_constant,
        )
    except (OSError, ValueError, RecursionError) as exc:
        raise OpencodeRefusal(f"{where} cannot be read: {type(exc).__name__}: {exc}") from exc
    problem = _providers_problem(value)
    if problem is not None:
        raise OpencodeRefusal(f"{where} is refused: {problem}")
    return value["providers"]


def _without_repeats(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("a key is repeated in one object")
    return value


def _no_constant(name: str) -> None:
    raise ValueError(f"{name} is not a number JSON has")


def _providers_problem(value: object) -> str | None:
    if not isinstance(value, dict) or set(value) != {"providers"}:
        return "it must hold one object with the one key 'providers'"
    providers = value["providers"]
    if not isinstance(providers, dict) or not providers:
        return "'providers' must be an object with at least one provider"
    if _SUBSTITUTION.search(json.dumps(providers, ensure_ascii=False)):
        return "it asks opencode to put a variable or a file in the configuration"
    for provider_id, entry in providers.items():
        problem = _provider_problem(entry)
        if problem is not None:
            return f"provider {provider_id!r} {problem}"
    return None


def _provider_problem(entry: object) -> str | None:
    if not isinstance(entry, dict):
        return "is not an object"
    unknown = sorted(set(entry) - _PROVIDER_KEYS)
    if unknown:
        return f"has keys that are not known: {unknown}; known: {sorted(_PROVIDER_KEYS)}"
    if not all(isinstance(entry.get(key, ""), str) for key in ("name", "package")):
        return "has a name or a package that is not text"
    names = entry.get("env", [])
    if not isinstance(names, list) or not all(isinstance(n, str) and n for n in names):
        return "has an 'env' that is not a list of variable names"
    settings = entry.get("settings")
    if not isinstance(settings, dict) or set(settings) != {"baseURL"}:
        return "must have 'settings' with the one key 'baseURL'"
    url = settings["baseURL"]
    if not isinstance(url, str) or not _LOOPBACK_URL.fullmatch(url):
        return (
            f"has the base URL {url!r}; opencode arms run only against this machine: "
            "http(s)://, then 127.0.0.1, localhost or [::1], a port and a plain path"
        )
    models = entry.get("models", {})
    if not isinstance(models, dict):
        return "has 'models' that are not an object"
    for model_id, model in models.items():
        if not isinstance(model, dict) or not set(model) <= _MODEL_KEYS:
            return f"has a model {model_id!r} with more than {sorted(_MODEL_KEYS)}"
        if not isinstance(model.get("name", ""), str) or not _is_prices(model.get("cost", {})):
            return f"has a model {model_id!r} whose name is not text or whose cost is not prices"
    return None


def _is_prices(cost: object) -> bool:
    return isinstance(cost, dict) and all(
        isinstance(p, (int, float)) and not isinstance(p, bool) and math.isfinite(p) and p >= 0
        for p in cost.values()
    )


def _provider_variables(providers: Mapping[str, Mapping[str, Any]]) -> list[str]:
    return list(dict.fromkeys(n for entry in providers.values() for n in entry.get("env", ())))


# ---------------------------------------------------------------------------
# The private home and the environment
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class PrivateHome:
    """The folders one call's opencode process lives in; removed when the call ends."""

    path: Path

    @property
    def profile(self) -> Path:
        return self.path / "profile"

    @property
    def xdg(self) -> Path:
        return self.path / "xdg"

    @property
    def database(self) -> Path:
        return self.xdg / "data" / "opencode.db"

    @property
    def config_dir(self) -> Path:
        return self.path / "opencode-config"

    @property
    def context_dir(self) -> Path:
        return self.path / "context"

    def create(self) -> None:
        folders = [self.profile, self.config_dir, self.context_dir]
        folders += [self.xdg / name for name in ("config", "data", "state", "cache")]
        for folder in folders:
            folder.mkdir(parents=True)

    def write_providers(self, providers: Mapping[str, Any]) -> None:
        config = {"update": "disable", "providers": providers}
        (self.config_dir / "opencode.json").write_text(
            json.dumps(config, indent=2) + "\n", encoding="utf-8"
        )

    def variables(self) -> dict[str, str]:
        return {
            "HOME": str(self.profile),
            "USERPROFILE": str(self.profile),
            "OPENCODE_TEST_HOME": str(self.profile),
            "XDG_CONFIG_HOME": str(self.xdg / "config"),
            "XDG_DATA_HOME": str(self.xdg / "data"),
            "XDG_STATE_HOME": str(self.xdg / "state"),
            "XDG_CACHE_HOME": str(self.xdg / "cache"),
            "OPENCODE_DB": str(self.database),
            "OPENCODE_CONFIG_DIR": str(self.config_dir),
        }


_DROPPED_PREFIXES = ("OPENCODE_", "XDG_", "CLAUDE_")
_SECRET_NAME = re.compile(r"(_KEY$|_TOKEN$|_SECRET$|_PASSWORD$|^GH_|^GITHUB_)", re.IGNORECASE)
_SWITCHES = {
    "OPENCODE_DISABLE_MODELS_FETCH": "1",
    # Without it opencode reads the skills under the person's own .claude folder.
    "OPENCODE_DISABLE_CLAUDE_CODE_SKILLS": "1",
    "OPENCODE_DISABLE_AUTOUPDATE": "1",
}


def _variable(name: str) -> str:
    """*name* as the system compares it: Windows ignores the case of a variable's name."""
    return name.upper() if os.name == "nt" else name


def _inherited_env(provider_variables: Iterable[str]) -> dict[str, str]:
    """What an opencode process keeps of the host environment.

    :func:`env_for_agent_code`, which already leaves out fathom's own state and the billing
    variables, without the names that configure opencode and without any that looks like a
    secret, except the ones the providers file names. ``OpencodeRefusal`` when one of those is
    not there to pass on.
    """
    named = list(provider_variables)
    kept = {_variable(n) for n in named}
    env = {
        name: value
        for name, value in env_for_agent_code().items()
        if not name.upper().startswith(_DROPPED_PREFIXES)
        and (_variable(name) in kept or not _SECRET_NAME.search(name))
    }
    held = {_variable(name) for name, value in env.items() if value}
    missing = [n for n in named if _variable(n) not in held]
    if missing:
        raise OpencodeRefusal(
            f"{PROVIDERS_VAR} names variables that are not set, or that no child of fathom is "
            f"given: {', '.join(missing)}"
        )
    return env


# The hosts a provider's base URL may name, as a proxy exception list writes them.
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def _except_loopback(env: Mapping[str, str], *, one_name: bool = os.name == "nt") -> dict[str, str]:
    """*env* with this machine added to the host's proxy exceptions, in every spelling of them.

    The host's proxy variables are inherited, and without the exception a proxy could carry a
    request, prompt included, off the machine. opencode 2.2.5 left loopback hosts out of the
    proxy with or without it; the exception does not leave that to opencode. The host's own
    entries stay, from ``NO_PROXY`` and ``no_proxy`` alike. Programs differ in which of the two
    they read, so both get the one list, except where they are one variable (*one_name*: Windows).
    """
    lists = [value for name, value in env.items() if name.upper() == "NO_PROXY"]
    entries = [entry.strip() for value in lists for entry in value.split(",")]
    exceptions = ",".join(dict.fromkeys(e for e in (*entries, *_LOOPBACK_HOSTS) if e))
    out = {name: value for name, value in env.items() if name.upper() != "NO_PROXY"}
    return out | dict.fromkeys(("NO_PROXY",) if one_name else ("NO_PROXY", "no_proxy"), exceptions)


def make_opencode_env(
    home: PrivateHome, *, config: Mapping[str, Any], provider_variables: Iterable[str]
) -> dict[str, str]:
    """The environment of an opencode process, before the arm's own ``[env]``.

    ``TMPDIR``, ``TEMP``, ``TMP``, ``APPDATA`` and ``LOCALAPPDATA`` stay as inherited.
    """
    own = {
        **home.variables(),
        **_SWITCHES,
        "OPENCODE_CONFIG_CONTENT": json.dumps(config),
    }
    env = {k: v for k, v in _inherited_env(provider_variables).items() if k.upper() not in own}
    return _except_loopback(env) | own


# ---------------------------------------------------------------------------
# Configuration from outside
# ---------------------------------------------------------------------------

_PROJECT_CONFIG_NAMES = ("opencode.json", "opencode.jsonc", ".opencode", ".agents")
# The folder a machine's administrator configures opencode in, where no variable names it.
_FIXED_MACHINE_FOLDERS: tuple[str, ...] = {
    "win32": (),
    "darwin": ("/Library/Application Support/opencode",),
}.get(sys.platform, ("/etc/opencode",))


def _folders_from(folder: Path) -> list[Path]:
    """*folder* and every folder above it, up to the root, as given and with links resolved."""
    starts = (Path(os.path.abspath(folder)), folder.resolve())
    return list(dict.fromkeys(f for start in starts for f in (start, *start.parents)))


def _machine_folders(env: Mapping[str, str]) -> list[Path]:
    """The machine's own opencode folders for a process with *env*."""
    named = [value for name, value in env.items() if name.upper() == "PROGRAMDATA" and value]
    if not named and os.name == "nt":
        named = ["C:/ProgramData"]
    return [Path(value) / "opencode" for value in named] + [Path(f) for f in _FIXED_MACHINE_FOLDERS]


def outside_configuration(folder: Path, env: Mapping[str, str]) -> Path | None:
    """The first configuration opencode would read besides the call's own, started in *folder*.

    By name alone, whatever it holds: a configuration above a workspace takes effect on top of
    the call's, and an agent file there replaces opencode's own prompt.
    """
    candidates = [f / name for f in _folders_from(folder) for name in _PROJECT_CONFIG_NAMES]
    return next((p for p in (*candidates, *_machine_folders(env)) if os.path.lexists(p)), None)


def _outside_refusal(path: Path) -> str:
    return (
        f"opencode would read {path}, which is not part of the arm; move it away, or point the "
        "temporary folder, where workspaces are staged, somewhere without one above it"
    )


# ---------------------------------------------------------------------------
# The pre-flight
# ---------------------------------------------------------------------------


def opencode_preflight(arms: Sequence[ResolvedScenario]) -> list[str]:
    """What stops a run of these opencode arms, one sentence each. Spawns nothing.

    The runner checks all of it again before a spawn; here it stops the run before it plans.
    """
    problems: list[str] = []
    try:
        binary = resolve_binary()
        if not os.path.isfile(binary):
            problems.append(f"{_NOT_FOUND}: {binary} is not a file")
    except OpencodeRefusal as exc:
        problems.append(str(exc))
    providers: dict[str, dict[str, Any]] | None = None
    env: Mapping[str, str] = os.environ
    try:
        providers = load_providers(os.environ.get(PROVIDERS_VAR))
        env = _inherited_env(_provider_variables(providers))
    except OpencodeRefusal as exc:
        problems.append(str(exc))
    for arm in arms:
        problem = _planned_problem(arm, providers)
        if problem is not None:
            problems.append(problem)
    outside = outside_configuration(Path(tempfile.gettempdir()), env)
    if outside is not None:
        problems.append(_outside_refusal(outside))
    return problems


def _planned_problem(arm: ResolvedScenario, providers: Mapping[str, object] | None) -> str | None:
    refusal = arm_refusal(arm)
    if refusal is not None:
        return refusal
    if providers is not None and _provider_of(arm.model) not in providers:
        return _undeclared(arm, providers)
    inject = arm.context.inject
    if inject and not Path(inject).is_file():
        return f"scenario {arm.name!r} declares a [context] file that is missing: {inject}"
    config = render_agent_config(
        allowed=arm.tools.allowed,
        disallowed=arm.tools.disallowed,
        context_path=Path(inject) if inject else None,
    )
    problem = agent_config_problem(config, injects=bool(inject))
    return None if problem is None else f"scenario {arm.name!r}: {_config_refusal(problem)}"


def _undeclared(arm: ResolvedScenario, providers: Iterable[str]) -> str:
    return (
        f"scenario {arm.name!r} names provider {_provider_of(arm.model)!r}, which "
        f"{PROVIDERS_VAR} does not declare; declared: {', '.join(sorted(providers))}"
    )


# ---------------------------------------------------------------------------
# The process
# ---------------------------------------------------------------------------

# How long a stopped process's output is drained. Only a process that left the tree can hold
# the pipes past the stop.
_DRAIN_S = 30.0


def opencode_spawn(
    argv: Sequence[str],
    *,
    input: str,
    timeout: float | None,
    env: Mapping[str, str],
    cwd: str | None,
) -> subprocess.CompletedProcess:
    """The default :class:`~fathom.adapters.process.Spawn`: the prompt goes in byte for byte.

    The shared boundary opens the pipes in text mode, which on Windows writes every newline of
    the prompt as CRLF. This one encodes the prompt itself. Otherwise the two agree: a timeout
    stops the whole process tree and raises ``TimeoutExpired`` with what streamed before it.
    """
    session = {} if os.name == "nt" else {"start_new_session": True}
    proc = subprocess.Popen(
        list(argv),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=dict(env),
        cwd=cwd,
        **session,
    )
    try:
        out, err = proc.communicate(input=input.encode("utf-8"), timeout=timeout)
    except subprocess.TimeoutExpired:
        terminate_process_tree(proc.pid)
        try:
            out, err = proc.communicate(timeout=_DRAIN_S)
        except subprocess.TimeoutExpired as drained:
            proc.kill()
            out, err = drained.stdout, drained.stderr
        raise subprocess.TimeoutExpired(
            list(argv), timeout or 0.0, output=_text(out), stderr=_text(err)
        ) from None
    except BaseException:
        terminate_process_tree(proc.pid)
        proc.kill()
        raise
    return subprocess.CompletedProcess(list(argv), proc.returncode, _text(out), _text(err))


def _text(output: str | bytes | None) -> str:
    if isinstance(output, bytes):
        output = output.decode("utf-8", errors="replace").replace("\r\n", "\n")
    return output or ""


def _remove_home(path: str) -> None:
    """Remove a private home. :func:`cleanup_dir` leaves a tree that holds a read-only file on
    Windows, and git, which opencode keeps a store of, writes its objects read-only."""
    for folder, _, names in os.walk(path):
        for name in names:
            try:
                os.chmod(os.path.join(folder, name), stat.S_IREAD | stat.S_IWRITE)
            except OSError:
                continue
    cleanup_dir(path)


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------

# Error types opencode gives a provider's failure. Only `provider.no-route` (an unknown model, or
# a provider with no route) was recorded; the others are read from its executable.
_NO_ROUTE = "provider.no-route"
_AUTH_TYPE = re.compile(r"auth|forbidden|credential", re.IGNORECASE)
_LIMIT_TYPE = re.compile(r"\.quota$|\.(?!rate-)[a-z-]*limit$", re.IGNORECASE)
_RATE_TYPE = "provider.rate-limit"
# A provider's words for a rate limit, which a retry clears, that the shared pattern of a used-up
# subscription would take for one.
_RATE_LIMIT_WORDS = re.compile(r"rate.?limit (?:reached|exceeded)", re.IGNORECASE)


def _is_infrastructure(parsed: OpencodeStream, stderr: str) -> bool:
    """A failure no retry clears and no arm caused. What the agent wrote is not looked at."""
    kind = parsed.error_type or ""
    if parsed.error_status in (401, 403, 404) or kind == _NO_ROUTE:
        return True
    if _AUTH_TYPE.search(kind) or _LIMIT_TYPE.search(kind):
        return True
    said = _RATE_LIMIT_WORDS.sub("", f"{parsed.error_message or ''}\n{stderr}")
    return bool(_USAGE_LIMIT.search(said))


def _is_transient(parsed: OpencodeStream, stderr: str) -> bool:
    status = parsed.error_status
    if status is not None and (status == 429 or 500 <= status <= 599):
        return True
    return parsed.error_type == _RATE_TYPE or bool(_TRANSIENT.search(stderr))


# ---------------------------------------------------------------------------
# The Runner adapter
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class _Call:
    """One ``execute``, ready to spawn."""

    argv: list[str]
    prompt: str
    workspace: Path
    timeout: float
    env: Mapping[str, str]
    home: PrivateHome
    providers: Mapping[str, Any]
    staged: StagedContext | None

    def problem(self) -> str | None:
        """What stands against the next spawn, read from what the process would get."""
        outside = outside_configuration(self.workspace, self.env)
        if outside is not None:
            return _outside_refusal(outside)
        config = json.loads(self.env["OPENCODE_CONFIG_CONTENT"])
        problem = agent_config_problem(config, injects=self.staged is not None, staged=self.staged)
        return None if problem is None else _config_refusal(problem)


class OpencodeCliRunner:
    """Runs an arm's prompts through ``opencode run`` (see the module's description).

    *binary* and *providers_file* default to the operator's variables, read at each call.
    opencode has no turn limit and no spending cap, so ``max_turns`` has no effect.
    """

    def __init__(
        self,
        *,
        allowed_tools: Sequence[str] = (),
        disallowed_tools: Sequence[str] = (),
        context_file: str | None = None,
        binary: str | None = None,
        providers_file: str | None = None,
        max_attempts: int = 3,
        default_timeout_s: float = 1800.0,
        spawn: Spawn = opencode_spawn,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.allowed_tools = tuple(allowed_tools)
        self.disallowed_tools = tuple(disallowed_tools)
        self.context_file = context_file
        self.binary = binary
        self.providers_file = providers_file
        self.max_attempts = max_attempts
        self.default_timeout_s = default_timeout_s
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

        A refusal is an infrastructure record and spawns nothing. The private home, which every
        attempt of the call shares, is removed however the call ends.
        """
        home: str | None = None
        try:
            refusal = arm_refusal(scenario)
            if refusal is not None:
                raise OpencodeRefusal(refusal)
            binary = resolve_binary(self.binary)
            providers = load_providers(self.providers_file or os.environ.get(PROVIDERS_VAR))
            if _provider_of(scenario.model) not in providers:
                raise OpencodeRefusal(_undeclared(scenario, providers))
            home = tempfile.mkdtemp(prefix="fathom_oc_")
            call = self._prepare(
                PrivateHome(Path(home)), binary, providers, prompt, workspace, scenario
            )
            return self._run(call)
        except OpencodeRefusal as exc:
            return RunRecord(status=ExitStatus.INFRASTRUCTURE, result_text=str(exc))
        finally:
            if home is not None:
                _remove_home(home)

    # -- internals ----------------------------------------------------------

    def _prepare(
        self,
        home: PrivateHome,
        binary: str,
        providers: Mapping[str, Any],
        prompt: str,
        workspace: Path,
        scenario: ResolvedScenario,
    ) -> _Call:
        home.create()
        context_path, staged = self._stage_context(home)
        config = render_agent_config(
            allowed=self.allowed_tools,
            disallowed=self.disallowed_tools,
            context_path=context_path,
        )
        env = make_opencode_env(
            home, config=config, provider_variables=_provider_variables(providers)
        )
        return _Call(
            argv=build_opencode_command(
                binary=binary, model=scenario.model, effort=scenario.effort
            ),
            prompt=prompt,
            workspace=workspace,
            timeout=scenario.limits.trial_timeout_s or self.default_timeout_s,
            env=apply_env_template(env, scenario.env.vars, workspace=str(workspace)),
            home=home,
            providers=providers,
            staged=staged,
        )

    def _stage_context(self, home: PrivateHome) -> tuple[Path | None, StagedContext | None]:
        """Copy the arm's context into the home. Without it the arm would run as the control, so
        a copy that cannot be made is refused."""
        if not self.context_file:
            return None, None
        try:
            content = Path(self.context_file).read_bytes()
            copy, _ = stage_arm_files(home.context_dir, inject=self.context_file, plugin_dirs=())
        except OSError as exc:
            raise OpencodeRefusal(
                f"could not copy the arm's [context] file: {type(exc).__name__}: {exc}"
            ) from exc
        assert copy is not None  # noqa: S101 - stage_arm_files gives a path for a path
        return Path(copy), StagedContext(home=home.path, content=content)

    def _run(self, call: _Call) -> RunRecord:
        start = self._clock()
        streams: list[OpencodeStream] = []

        def _record(status: ExitStatus, detail: str = "", **fields: Any) -> RunRecord:
            return _build_record(
                status, streams, detail, **{"duration_s": self._clock() - start, **fields}
            )

        for attempt in range(1, self.max_attempts + 1):
            # Every time, not only the first: an attempt may have left a file behind.
            problem = call.problem()
            if problem is not None:
                return _record(ExitStatus.INFRASTRUCTURE, problem)
            call.home.write_providers(call.providers)
            spawn_started_at = self._wall_clock()
            try:
                proc = self._spawn(
                    call.argv,
                    input=call.prompt,
                    timeout=call.timeout,
                    env=call.env,
                    cwd=str(call.workspace),
                )
            except subprocess.TimeoutExpired as exc:
                streams.append(parse_opencode_stream(_text(exc.stdout)))
                return _record(
                    ExitStatus.TIMEOUT,
                    f"[TIMEOUT after {call.timeout}s]",
                    duration_s=float(call.timeout),
                )
            except FileNotFoundError:
                return _record(ExitStatus.INFRASTRUCTURE, f"{_NOT_FOUND}: {call.argv[0]}")
            except OSError as exc:
                return _record(
                    ExitStatus.INFRASTRUCTURE, f"{call.argv[0]} could not be started: {exc}"
                )
            stdout, stderr = proc.stdout or "", proc.stderr or ""
            _tee_stream(stdout, attempt, spawn_started_at)
            parsed = parse_opencode_stream(stdout)
            streams.append(parsed)
            if proc.returncode == 0 and not parsed.is_error:
                return _record(ExitStatus.OK)
            detail = parsed.error_message or stderr[:500]
            if _is_infrastructure(parsed, stderr):
                return _record(ExitStatus.INFRASTRUCTURE, detail)
            if attempt == self.max_attempts or not _is_transient(parsed, stderr):
                return _record(ExitStatus.ERROR, detail)
            self._sleep(min(10 * 2 ** (attempt - 1), 120) + random.uniform(0, 5))
        return _record(ExitStatus.ERROR)


def _build_record(
    status: ExitStatus, streams: Sequence[OpencodeStream], detail: str, *, duration_s: float
) -> RunRecord:
    """The record of a call: tokens and cost of every attempt, turns and text of the last."""
    usage = {
        "input_tokens": sum(s.tokens.input for s in streams),
        "output_tokens": sum(s.tokens.output for s in streams),
        "cache_read_input_tokens": sum(s.tokens.cache_read for s in streams),
        "cache_creation_input_tokens": sum(s.tokens.cache_write for s in streams),
        "reasoning_tokens": sum(s.tokens.reasoning for s in streams),
    }
    cost = sum(max(s.cost_usd or 0.0, 0.0) for s in streams)
    if cost > 0:
        # opencode multiplied the tokens by the price the providers file declares.
        cost_source = "configured"
    elif any(usage.values()):
        cost_source = "none"
        warnings.warn(
            f"no cost reported for a spawn that consumed {usage['input_tokens']} in / "
            f"{usage['output_tokens']} out tokens; recorded as cost_source=none. Declare the "
            f"model's prices in {PROVIDERS_VAR} to have one",
            stacklevel=2,
        )
    else:
        cost_source = "reported"
    last = streams[-1] if streams else None
    said = (last.result_text or "") if last is not None else ""
    return RunRecord(
        status=status,
        tokens_in=usage["input_tokens"],
        tokens_out=usage["output_tokens"],
        tokens_cache=usage["cache_read_input_tokens"] + usage["cache_creation_input_tokens"],
        num_turns=last.step_count if last is not None else 0,
        duration_s=duration_s,
        cost_usd_est=cost,
        cost_source=cost_source,
        result_text="\n".join(part for part in (said, detail) if part),
        usage=usage,
    )


def _tee_stream(stdout: str, attempt: int, started_at: float) -> None:
    """Keep an attempt's raw stream when ``FATHOM_STREAM_DIR`` is set, as the Claude adapter does.

    ``FATHOM_STREAM_TAG``, which the run loop sets per trial, names the file, with the attempt and
    the time the spawn began. Best effort: a file that cannot be written never affects the trial.
    """
    stream_dir = os.environ.get("FATHOM_STREAM_DIR")
    if not stream_dir or not stdout:
        return
    tag = os.environ.get("FATHOM_STREAM_TAG", "untagged")
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in tag)
    try:
        folder = Path(stream_dir)
        folder.mkdir(parents=True, exist_ok=True)
        name = f"{safe}--a{attempt}--{round(started_at * 1000)}.ndjson"
        (folder / name).write_text(stdout, encoding="utf-8", newline="\n")
    except OSError:
        return


def make_opencode_runner(
    scenario: ResolvedScenario,
    *,
    max_budget_usd: float | None,
    credential_store: CredentialStore | None,
) -> OpencodeCliRunner:
    """The runner a trial of *scenario* uses.

    ``max_budget_usd`` has no effect, since opencode takes no cap (the plan says so), and neither
    has ``credential_store``, which holds the Claude login.
    """
    if not scenario.tools.allowed:
        print(
            f"WARNING: scenario '{scenario.name}' has an empty tools.allowed list; "
            "every tool is denied, so the agent cannot read or write the workspace",
            file=sys.stderr,
        )
    return OpencodeCliRunner(
        allowed_tools=scenario.tools.allowed,
        disallowed_tools=scenario.tools.disallowed,
        context_file=scenario.context.inject,
    )
