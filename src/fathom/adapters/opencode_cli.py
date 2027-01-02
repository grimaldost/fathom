"""The ``opencode`` CLI adapter: arms run by ``opencode run`` against a loopback provider.

What keeps an arm from being anything but what its file declares:

* a private home per call (:class:`PrivateHome`): ``HOME``, the ``XDG_*`` folders, the database
  and the configuration folder all lie in it, and what opencode reads there is made anew before
  every attempt;
* an environment made from a list of names (:func:`make_opencode_env`): a variable of the host
  that is not on it could configure the arm from outside ``config_hash``, or hand its agent a
  secret, whatever the variable is called;
* one agent per call, whose permissions deny everything the arm does not allow
  (:func:`render_agent_config`), checked in the one form that was measured to hold, before
  planning and again before every spawn (:func:`agent_config_problem`);
* no configuration from outside: opencode reads its configuration files in the workspace and in
  every folder above it, and in a folder of the machine, whatever its home says, so a run with
  one of those in reach is refused (:func:`outside_configuration`). opencode has a switch that
  ignores them, but it also takes away the workspace's own ``AGENTS.md``;
* only loopback providers, declared by the operator in a file whose every key is known
  (:func:`load_providers`), so no arm's model requests can reach a provider that bills;
* only the release all of this was measured on (:data:`MEASURED_VERSIONS`), asked of the
  executable before a call's first prompt.

What a call consumed is read from the home's database when its last process has ended
(:func:`_read_consumed`), and from the event streams when that cannot be read. The run says which,
in ``usage.usage_source``.

A refusal is an infrastructure outcome, and no model call is made once it stands. It may still
follow a process: a refused version has started ``--version``, and a refusal between attempts
comes after the attempts already made. ``fathom run`` makes the same checks before it plans
(:func:`opencode_preflight`), and refuses there what it can see without a workspace.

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
from fathom.adapters.isolation import HARNESS_ENV_PREFIX, apply_env_template, withhold_hidden_dirs
from fathom.adapters.opencode_store import (
    StoreReading,
    StoreSession,
    StoreShapeError,
    read_store,
)
from fathom.adapters.opencode_stream import OpencodeStream, parse_opencode_stream
from fathom.adapters.process import Spawn, terminate_process_tree
from fathom.adapters.staging import stage_arm_files

if TYPE_CHECKING:
    from fathom.credentials import CredentialStore
    from fathom.scenario import ResolvedScenario

# The operator's inputs, read in fathom's own process only: the FATHOM_ prefix is stripped from
# every child's environment.
BINARY_VAR = "FATHOM_OPENCODE_BINARY"
PROVIDERS_VAR = "FATHOM_OPENCODE_PROVIDERS"

_NOT_FOUND = "opencode CLI not found"

# The releases the permission form was measured on. Another one may not know it, and opencode
# ignores in silence a form it does not know.
MEASURED_VERSIONS = ("2.2.5",)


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


def _is_reserved(name: str) -> bool:
    return name.upper().startswith(_RESERVED_PREFIXES) or name.upper() in _RESERVED_NAMES


def arm_refusal(scenario: ResolvedScenario) -> str | None:
    """Why this adapter cannot run *scenario* as it is declared, or ``None``.

    Reads the arm alone, so ``fathom run --dry-run`` and ``verify-arming`` refuse it too.
    """
    problem = _unknown_tools(scenario.tools.allowed, scenario.tools.disallowed)
    provider, _, name = str(scenario.model).partition("/")
    reserved = [n for n, _ in scenario.env.vars if _is_reserved(n)]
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
# The one implementation measured to send its requests to the base URL. opencode can load others,
# from a registry or a file, and nothing holds those to it.
PROVIDER_PACKAGE = "@opencode/ai/providers/openai-compatible"
# What a provider's `env` may not name, besides what [env] may not: a variable passed on as its key
# would carry fathom's own state, or Claude Code's configuration, into the call.
_WITHHELD_PREFIXES = (HARNESS_ENV_PREFIX, "CLAUDE_")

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
    if not isinstance(entry.get("name", ""), str):
        return "has a name that is not text"
    if entry.get("package") != PROVIDER_PACKAGE:
        return f"must have the 'package' {PROVIDER_PACKAGE!r}, the one that was measured"
    names = entry.get("env", [])
    if not isinstance(names, list) or not all(isinstance(n, str) and n for n in names):
        return "has an 'env' that is not a list of variable names"
    withheld = [n for n in names if _is_reserved(n) or n.upper().startswith(_WITHHELD_PREFIXES)]
    if withheld:
        return f"names variables no opencode process is given in its 'env': {', '.join(withheld)}"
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
        if not isinstance(model.get("name", ""), str):
            return f"has a model {model_id!r} whose name is not text"
        cost = model.get("cost", {})
        if not isinstance(cost, dict) or not all(map(_is_price, cost.values())):
            return f"has a model {model_id!r} whose 'cost' is not an object of finite prices"
    return None


def _is_price(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        price = float(value)
    except OverflowError:
        return False
    return math.isfinite(price) and price >= 0


def _provider_variables(providers: Mapping[str, Mapping[str, Any]]) -> list[str]:
    return list(dict.fromkeys(n for entry in providers.values() for n in entry.get("env", ())))


def _undeclared(arm: ResolvedScenario, providers: Mapping[str, Mapping[str, Any]]) -> str | None:
    """Why the providers file does not cover *arm*'s model, or ``None`` when it does."""
    provider, _, rest = arm.model.partition("/")
    if provider not in providers:
        return (
            f"scenario {arm.name!r} names provider {provider!r}, which {PROVIDERS_VAR} does not "
            f"declare; declared: {', '.join(sorted(providers))}"
        )
    models = providers[provider].get("models", {})
    model = rest.partition("#")[0]
    if model in models:
        return None
    return (
        f"scenario {arm.name!r} names model {model!r}, which {PROVIDERS_VAR} does not declare for "
        f"provider {provider!r}; declared: {', '.join(sorted(models)) or 'none'}"
    )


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

    def rebuild(self, providers: Mapping[str, Any]) -> None:
        """Make anew everything opencode reads in the home, except its database.

        Run before every spawn: an attempt can have left configuration, agents or plugins there
        for the next one. The database stays because it holds what each attempt consumed.
        ``OSError`` when something cannot be cleared, or when the home itself is now a link.
        """
        # First: through a link in the home's place, everything below would act on what is behind.
        if _is_link(self.path):
            raise OSError(f"{self.path} was replaced by a link")
        # Top down, so that a link left in place of a folder is gone before anything under it is
        # touched.
        for folder in (self.xdg, self.xdg / "data"):
            if not folder.is_dir() or _is_link(folder):
                _clear(folder)
                folder.mkdir()
        databases = {self.database.name + end for end in ("", "-wal", "-shm")}
        for entry in list(os.scandir(self.xdg / "data")):
            if entry.name not in databases or not entry.is_file(follow_symlinks=False):
                _clear(Path(entry.path))
        fresh = [self.xdg / name for name in ("config", "state", "cache")]
        for folder in (self.profile, self.config_dir, *fresh):
            _clear(folder)
            folder.mkdir()
        config = {"update": "disable", "providers": providers}
        (self.config_dir / "opencode.json").write_text(
            json.dumps(config, indent=2) + "\n", encoding="utf-8"
        )

    def database_problem(self) -> str | None:
        """Why the database is not a file of this home alone, or ``None`` when it is.

        An arm with a shell can leave a link in its place, or a second name of a file elsewhere:
        reading through one would count another store's sessions, and change that store's
        ``-shm`` file.
        """
        if any(_is_link(folder) for folder in (self.path, self.xdg, self.xdg / "data")):
            return "a folder that holds it is a link"
        for end in ("", "-wal", "-shm"):
            file = f"{self.database}{end}"
            try:
                info = os.lstat(file)
            except OSError:
                if not end:
                    return "there is none"
                continue
            if _is_link(file) or not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
                return "one of its files is not a file of the private home alone"
        return None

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


# The variables of the host an opencode process is given, and no others: what a program needs of
# the system, the temporary folders and the locale.
_HOST_NAMES = frozenset(
    {
        "SYSTEMROOT",
        "WINDIR",
        "SYSTEMDRIVE",
        "COMSPEC",
        "PATHEXT",
        "OS",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
        "PROCESSOR_IDENTIFIER",
        "PROCESSOR_LEVEL",
        "PROCESSOR_REVISION",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMW6432",
        "COMMONPROGRAMFILES",
        "COMMONPROGRAMFILES(X86)",
        "COMMONPROGRAMW6432",
        "ALLUSERSPROFILE",
        "PUBLIC",
        "COMPUTERNAME",
        "USERDOMAIN",
        "USERNAME",
        "APPDATA",
        "LOCALAPPDATA",
        "PATH",
        "TMPDIR",
        "TEMP",
        "TMP",
        "LANG",
        "TZ",
    }
    | (set() if os.name == "nt" else {"USER", "SHELL", "TERM"})
)
_LOCALE_PREFIX = "LC_"
# Written in either case on every system.
_PROXY_NAMES = frozenset({"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"})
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
    """What an opencode process is given of the host environment.

    The names listed above, the locale, the proxy variables, and the variables the providers file
    names; everything else stays out, whatever it is called. A value that names a directory
    fathom withholds from its children, the data root first, stays out too, and ``PATH`` loses its
    entries there. ``OpencodeRefusal`` when a variable the providers file names is not there.
    """
    named = list(provider_variables)
    passed = _HOST_NAMES | {_variable(n) for n in named}
    env = withhold_hidden_dirs(
        {
            name: value
            for name, value in os.environ.items()
            if _variable(name) in passed
            or _variable(name).startswith(_LOCALE_PREFIX)
            or name.upper() in _PROXY_NAMES
        }
    )
    held = {_variable(name) for name, value in env.items() if value}
    missing = [n for n in named if _variable(n) not in held]
    if missing:
        raise OpencodeRefusal(
            f"{PROVIDERS_VAR} names variables that are not set, or whose value names a directory "
            f"fathom withholds: {', '.join(missing)}"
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
    return _except_loopback(_inherited_env(provider_variables)) | own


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


def _planned_problem(
    arm: ResolvedScenario, providers: Mapping[str, Mapping[str, Any]] | None
) -> str | None:
    refusal = arm_refusal(arm)
    if refusal is None and providers is not None:
        refusal = _undeclared(arm, providers)
    if refusal is not None:
        return refusal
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


# ---------------------------------------------------------------------------
# Removing a private home
# ---------------------------------------------------------------------------

# How often a removal that met a locked file is tried again, and how long it waits before each.
_REMOVE_RETRIES = 3
_REMOVE_WAIT_S = 0.5


def _is_link(path: str | Path) -> bool:
    return os.path.islink(path) or os.path.isjunction(path)


def _remove_tree(path: str | Path) -> None:
    """Remove *path*, a folder of a private home or the home itself, and nothing outside it.

    An agent can leave a link or a junction there to any folder of the machine: each is removed as
    the entry it is, and nothing behind one is read, changed or removed. A file or a folder that
    is read-only is made removable first, and only that one (:func:`_make_removable`). A locked
    file is waited for. Never raises: whoever needs *path* gone looks afterwards.
    """
    path = str(path)
    retries = _REMOVE_RETRIES
    while os.path.lexists(path):
        freed: list[bool] = []

        def _on_error(_func: object, entry: str, _exc: BaseException, freed=freed) -> None:
            freed.append(_make_removable(entry, path))

        if os.path.isdir(path) and not _is_link(path):
            shutil.rmtree(path, onexc=_on_error)
        else:
            try:
                os.unlink(path)
            except OSError as exc:
                _on_error(os.unlink, path, exc)
        # Every entry is freed at most once, so the passes this adds come to an end.
        if any(freed):
            continue
        if retries == 0 or not os.path.lexists(path):
            return
        retries -= 1
        time.sleep(_REMOVE_WAIT_S)


def _make_removable(entry: str, root: str) -> bool:
    """Give the permission that removing *entry* takes; whether that changed anything.

    On Windows it is the entry's own read-only mark. Elsewhere it is the folder that holds the
    entry that must be writable, and a folder itself that must be readable. Never through a link,
    and never on a file with a second name, whose mark the file outside would lose with it.
    """
    changed = False
    holder = [] if entry == root or os.name == "nt" else [os.path.dirname(entry)]
    # Where the system can, the change itself refuses to follow a link too.
    follow = os.chmod not in os.supports_follow_symlinks
    for target in (*holder, entry):
        try:
            info = os.lstat(target)
            if _is_link(target):
                continue
            folder = stat.S_ISDIR(info.st_mode)
            if not folder and (os.name != "nt" or info.st_nlink > 1):
                continue
            mode = stat.S_IMODE(info.st_mode)
            wanted = mode | (stat.S_IRWXU if folder else stat.S_IWUSR)
            if wanted != mode:
                os.chmod(target, wanted, follow_symlinks=follow)
                changed = True
        except OSError:
            continue
    return changed


def _clear(path: Path) -> None:
    """:func:`_remove_tree`, and ``OSError`` when something of *path* is still there."""
    _remove_tree(path)
    if os.path.lexists(path):
        raise OSError(f"{path} could not be removed")


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------

# Error types opencode gives a provider's failure. Only `provider.no-route` (an unknown model, or
# a provider with no route) was recorded; the others are read from its executable.
_NO_ROUTE = "provider.no-route"
# The local model server does not answer.
_NO_SERVER = "provider.transport"
_AUTH_TYPE = re.compile(r"auth|forbidden|credential", re.IGNORECASE)
_LIMIT_TYPE = re.compile(r"\.quota$|\.(?!rate-)[a-z-]*limit$", re.IGNORECASE)
_RATE_TYPE = "provider.rate-limit"
# A provider's words for a rate limit, which a retry clears, that the shared pattern of a used-up
# subscription would take for one.
_RATE_LIMIT_WORDS = re.compile(r"rate.?limit (?:reached|exceeded)", re.IGNORECASE)


def _is_infrastructure(parsed: OpencodeStream, stderr: str) -> bool:
    """A failure no retry clears and no arm caused. What the agent wrote is not looked at."""
    kind = parsed.error_type or ""
    if parsed.error_status in (401, 403, 404) or kind in (_NO_ROUTE, _NO_SERVER):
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
        """Make the home anew for the next spawn, and say what still stands against it, read from
        what the process would get."""
        try:
            self.home.rebuild(self.providers)
        except OSError as exc:
            return f"the private home could not be made anew for the next attempt: {exc}"
        outside = outside_configuration(self.workspace, self.env)
        if outside is not None:
            return _outside_refusal(outside)
        config = json.loads(self.env["OPENCODE_CONFIG_CONTENT"])
        problem = agent_config_problem(config, injects=self.staged is not None, staged=self.staged)
        return None if problem is None else _config_refusal(problem)


# How long the executable has to give its version, and the line it gives it in.
_VERSION_TIMEOUT_S = 60.0
_VERSION_LINE = re.compile(r"opencode v(\S+)")


def _not_started(binary: str, exc: OSError) -> str:
    if isinstance(exc, FileNotFoundError):
        return f"{_NOT_FOUND}: {binary}"
    return f"{binary} could not be started: {exc}"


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

        A refusal is an infrastructure record, and no model call follows it. The private home,
        which every attempt of the call shares, is removed however the call ends; one that cannot
        be removed stays, and a warning names it.
        """
        home: str | None = None
        try:
            refusal = arm_refusal(scenario)
            if refusal is not None:
                raise OpencodeRefusal(refusal)
            binary = resolve_binary(self.binary)
            providers = load_providers(self.providers_file or os.environ.get(PROVIDERS_VAR))
            undeclared = _undeclared(scenario, providers)
            if undeclared is not None:
                raise OpencodeRefusal(undeclared)
            home = tempfile.mkdtemp(prefix="fathom_oc_")
            call = self._prepare(
                PrivateHome(Path(home)), binary, providers, prompt, workspace, scenario
            )
            return self._run(call)
        except OpencodeRefusal as exc:
            return RunRecord(status=ExitStatus.INFRASTRUCTURE, result_text=str(exc))
        finally:
            if home is not None:
                _remove_tree(home)
                if os.path.lexists(home):
                    warnings.warn(
                        f"the private home {home} could not be removed and is left there",
                        stacklevel=2,
                    )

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
        home.context_dir.mkdir()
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

    def _accepted_version(self, call: _Call) -> str:
        """The release the executable gives, or a refusal when it is not a measured one.

        Asked in the private home with the environment of the call, so that the answer is about
        the program the call starts; bounded, and stopped with its whole tree, as a call is.
        """
        binary = call.argv[0]
        accepted = f"opencode-cli arms run only on opencode {', '.join(MEASURED_VERSIONS)}"
        try:
            proc = self._spawn(
                [binary, "--version"],
                input="",
                timeout=_VERSION_TIMEOUT_S,
                env=call.env,
                cwd=str(call.home.profile),
            )
        except subprocess.TimeoutExpired:
            raise OpencodeRefusal(
                f"{binary} did not give its version in {_VERSION_TIMEOUT_S:g}s; {accepted}"
            ) from None
        except OSError as exc:
            raise OpencodeRefusal(_not_started(binary, exc)) from exc
        said = (proc.stdout or "").strip()
        answer = _VERSION_LINE.fullmatch(said)
        if proc.returncode == 0 and answer is not None and answer[1] in MEASURED_VERSIONS:
            return answer[1]
        found = answer[1] if answer is not None else said or "none"
        if proc.returncode != 0:
            found = f"exit {proc.returncode}, {(proc.stderr or '').strip() or found}"
        raise OpencodeRefusal(f"{binary} gives the version {found[:200]}; {accepted}")

    def _run(self, call: _Call) -> RunRecord:
        problem = call.problem()
        if problem is not None:
            raise OpencodeRefusal(problem)
        version = self._accepted_version(call)
        start = self._clock()
        attempts: list[_Attempt] = []

        def _record(status: ExitStatus, detail: str = "", **fields: Any) -> RunRecord:
            fields = {"duration_s": self._clock() - start, **fields}
            return _build_record(status, attempts, call, version, detail, **fields)

        for attempt in range(1, self.max_attempts + 1):
            # Every time, not only the first: what ran before may have left a file behind.
            problem = call.problem()
            if problem is not None:
                return _record(ExitStatus.INFRASTRUCTURE, problem)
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
                stream = parse_opencode_stream(_text(exc.stdout))
                attempts.append(_Attempt(stream, stopped=True))
                return _record(
                    ExitStatus.TIMEOUT,
                    f"[TIMEOUT after {call.timeout}s]",
                    duration_s=float(call.timeout),
                )
            except OSError as exc:
                return _record(ExitStatus.INFRASTRUCTURE, _not_started(call.argv[0], exc))
            stdout, stderr = proc.stdout or "", proc.stderr or ""
            _tee_stream(stdout, attempt, spawn_started_at)
            parsed = parse_opencode_stream(stdout)
            # opencode names its own failures in an error event; an exit without one is a process
            # that something stopped.
            silent = proc.returncode != 0 and parsed.error_message is None
            attempts.append(_Attempt(parsed, stopped=silent))
            if proc.returncode == 0 and not parsed.is_error:
                return _record(ExitStatus.OK)
            detail = parsed.error_message or stderr[:500]
            if _is_infrastructure(parsed, stderr):
                return _record(ExitStatus.INFRASTRUCTURE, detail)
            if attempt == self.max_attempts or not _is_transient(parsed, stderr):
                return _record(ExitStatus.ERROR, detail)
            self._sleep(min(10 * 2 ** (attempt - 1), 120) + random.uniform(0, 5))
        return _record(ExitStatus.ERROR)


@dataclasses.dataclass(frozen=True)
class _Attempt:
    """One process that was started, by what it left: its stream, and whether it was stopped (by
    its time limit, or without a word) rather than ended by itself."""

    stream: OpencodeStream
    stopped: bool


# Each key of a run row's token usage, with its total in the store and its count in the stream.
_COUNTS = {
    "input_tokens": ("tokens_input", "input"),
    "output_tokens": ("tokens_output", "output"),
    "cache_read_input_tokens": ("tokens_cache_read", "cache_read"),
    "cache_creation_input_tokens": ("tokens_cache_write", "cache_write"),
    "reasoning_tokens": ("tokens_reasoning", "reasoning"),
}


def _stored(sessions: Iterable[StoreSession]) -> tuple[dict[str, int], float]:
    """The tokens and the cost of *sessions*."""
    sessions = list(sessions)
    tokens = {k: sum(getattr(s, total) for s in sessions) for k, (total, _) in _COUNTS.items()}
    return tokens, sum((s.cost for s in sessions), 0.0)


def _streamed(streams: Iterable[OpencodeStream]) -> tuple[dict[str, int], float]:
    """The tokens and the cost of *streams*."""
    streams = list(streams)
    tokens = {
        k: sum(getattr(s.tokens, count) for s in streams) for k, (_, count) in _COUNTS.items()
    }
    return tokens, sum((s.cost_usd or 0.0 for s in streams), 0.0)


def _gave_a_number(stream: OpencodeStream) -> bool:
    """Whether *stream* has a cost or a token count, a 0 or a negative one included."""
    counts = dataclasses.astuple(stream.tokens)
    return stream.cost_usd is not None or any(counts) or bool(stream.anomalies)


def _read_consumed(call: _Call, version: str, attempts: Sequence[_Attempt]) -> StoreReading | None:
    """The reading of the call's store, or ``None``, with a warning, when it cannot stand for what
    every attempt consumed.

    It cannot when it has another shape, and when it lacks a session that an attempt's stream
    names: what that attempt consumed would then be missing from the sums. An arm can write to it,
    so its texts are held to what is known here: the version is the one the executable gave, and a
    model one that the providers file declares. The ids of sessions are compared and not passed on.
    """
    named = [a.stream.native_session_id for a in attempts]
    declared = {
        (name, model) for name, entry in call.providers.items() for model in entry.get("models", ())
    }
    try:
        problem = call.home.database_problem()
        if problem is not None:
            raise StoreShapeError(problem)
        reading = read_store(call.home.database, named[-1])
        held = {s.id for s in reading.sessions}
        if gone := {id for id in named if id is not None} - held:
            raise StoreShapeError(f"it lacks {len(gone)} of the sessions the streams name")
        if odd := sum(s.version != version for s in reading.sessions):
            raise StoreShapeError(f"{odd} of its sessions are not of opencode {version}")
        if odd := sum(model not in declared for model in reading.assistant_models):
            raise StoreShapeError(f"{odd} of its steps name a model the providers file does not")
    except StoreShapeError as exc:
        if any(_gave_a_number(a.stream) for a in attempts):
            instead = (
                "The run's tokens and cost are those of its event stream, which leaves out every "
                "session but the main one; recorded as usage_source=stream"
            )
        else:
            instead = "Its event stream gave no number either; recorded as an empty usage"
        warnings.warn(f"opencode's database could not be used: {exc}. {instead}", stacklevel=2)
        return None
    if named[-1] is None and reading.top_session_id in named:
        # The only session is an earlier attempt's, and the last one left none.
        reading = dataclasses.replace(
            reading, top_session_id=None, top_model=None, assistant_rows_top=0
        )
    return reading


def _unread_part(reading: StoreReading | None, attempts: Sequence[_Attempt]) -> str | None:
    """Why the cost of a call is not all of what it consumed, or ``None`` when nothing says so."""
    streams = [a.stream for a in attempts]
    # A stream shows the end of its run by a last step that finished with an answer. Without it a
    # step may be open, or a request may wait: opencode writes a step's start only when the provider
    # begins to answer.
    if any(a.stopped and a.stream.is_error for a in attempts):
        return "a process was stopped before its event stream showed the end of its run"
    if reading is None:
        tokens, cost = _streamed(streams)
        if any(s.cost_usd is None or s.unpriced_steps for s in streams):
            return "its event stream has an attempt or a step without a cost"
        if cost and any(any(t.values()) and not c for t, c in (_streamed([s]) for s in streams)):
            return "its event stream has an attempt with tokens and without a cost"
        if not cost and not any(tokens.values()):
            return "its database could not be read, and its event stream gave no tokens either"
        return None
    sessions = reading.sessions
    tokens, cost = _stored(sessions)
    # Session by session: a child's or a fork's tokens are in no stream, and would hide a gap.
    for id in {s.native_session_id for s in streams}:
        seen, seen_cost = _streamed(s for s in streams if s.native_session_id == id)
        kept, kept_cost = _stored(s for s in sessions if id is None or s.id == id)
        less = seen_cost > kept_cost and not math.isclose(seen_cost, kept_cost, rel_tol=1e-9)
        if less or any(kept[name] < count for name, count in seen.items()):
            return "its database holds less than its event stream gave"
    if cost and any(any(t.values()) and not c for t, c in (_stored([s]) for s in sessions)):
        return "its database has a session with tokens and no cost beside one with a cost"
    if reading.anomalies and not cost and not any(tokens.values()):
        return "every number its database gives is 0 or negative"
    return None


def _build_record(
    status: ExitStatus,
    attempts: Sequence[_Attempt],
    call: _Call,
    version: str,
    detail: str,
    *,
    duration_s: float,
) -> RunRecord:
    """The record of a call: tokens and cost of every attempt, turns, model and text of the last.

    The numbers are the store's when it can be read, and else the streams'; ``usage`` is empty when
    neither gave one, so that nobody takes it for a consumption of 0. A cost that is known to
    be only a part keeps its number, and ``cost_source`` says that the whole is unknown.
    """
    streams = [a.stream for a in attempts]
    last = streams[-1] if streams else None
    # Without an attempt no process ran a model, and there is nothing to read.
    reading = _read_consumed(call, version, attempts) if attempts else None
    usage: dict[str, Any] = {}
    if reading is not None:
        tokens, cost = _stored(reading.sessions)
        usage = {**tokens, "usage_source": "store", "sessions": len(reading.sessions)}
    else:
        tokens, cost = _streamed(streams)
        if any(_gave_a_number(s) for s in streams):
            usage = {**tokens, "usage_source": "stream"}
    anomalies = [f"store, {a}" for a in (reading.anomalies if reading is not None else ())]
    anomalies += [
        f"stream, attempt {n}, {a}" for n, s in enumerate(streams, 1) for a in s.anomalies
    ]
    if anomalies:
        usage["anomalies"] = anomalies
    unread = _unread_part(reading, attempts) if attempts else None
    if unread is not None:
        cost_source = "none"
        warnings.warn(
            f"no cost reported for all that a spawn consumed: {unread}; recorded as "
            "cost_source=none",
            stacklevel=2,
        )
    elif cost > 0:
        # opencode multiplied the tokens by the price the providers file declares.
        cost_source = "configured"
    elif any(tokens.values()):
        cost_source = "none"
        warnings.warn(
            f"no cost reported for a spawn that consumed {tokens['input_tokens']} in / "
            f"{tokens['output_tokens']} out tokens; recorded as cost_source=none. Declare the "
            f"model's prices in {PROVIDERS_VAR} to have one",
            stacklevel=2,
        )
    else:
        cost_source = "reported"
    turns = last.step_count if last is not None else 0
    model_id, cli_version, models = "", "", ()
    if reading is not None:
        models = reading.assistant_models
        if reading.top is not None:
            turns, cli_version = reading.assistant_rows_top, version
        if reading.top_model is not None:
            model_id = "/".join(reading.top_model)
    said = (last.result_text or "") if last is not None else ""
    return RunRecord(
        status=status,
        tokens_in=tokens["input_tokens"],
        tokens_out=tokens["output_tokens"],
        tokens_cache=tokens["cache_read_input_tokens"] + tokens["cache_creation_input_tokens"],
        num_turns=turns,
        duration_s=duration_s,
        cost_usd_est=cost,
        cost_source=cost_source,
        model_id=model_id,
        models_seen=list(dict.fromkeys("/".join(model) for model in models)),
        cli_version=cli_version,
        result_text="\n".join(part for part in (said, detail) if part),
        usage=usage,
        attempts=len(attempts),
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
