"""What a child process started by fathom is given of the host environment.

Holds the variables stripped from every child (fathom's own state, and the ones that would
reroute a spawn's billing), the directories withheld from all of them, and a scenario's
``[env]`` overrides. Stdlib only. What one CLI needs on top, such as its configuration
directory, is its adapter's part.
"""

from __future__ import annotations

import contextlib
import os
import re
import tempfile
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path

# Host env vars that would divert a spawn OFF the copied subscription credential:
# an API key / auth token bills the API account instead of the plan, and a base-URL
# override or Bedrock/Vertex routing sends the spawn to a different backend entirely.
# Any of them present in the host env would silently change WHO pays and WHAT model
# actually answers — breaking both the isolation claim (ADR-0004) and USD comparability
# across arms — so they are stripped from every spawn env.
_SPAWN_ENV_STRIP: frozenset[str] = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_BEDROCK_BASE_URL",
        "ANTHROPIC_VERTEX_BASE_URL",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "AWS_BEARER_TOKEN_BEDROCK",
    }
)


# fathom's own variables. fathom passes itself state through them — FATHOM_HOME names the
# data root, which holds every task's reference material; FATHOM_STREAM_DIR and
# FATHOM_STREAM_TAG tell the adapter where to keep a trial's raw stream, and the tag
# carries the arm's name — and none of it is for the agent under test: an agent that can
# read the data root can read the answers, and one that knows its arm can write it into
# the workspace the blind verifier scores. So every variable under the prefix is stripped
# from every spawn env, including names fathom does not use yet. Names are compared
# case-insensitively, as Windows compares them.
HARNESS_ENV_PREFIX = "FATHOM_"

# The directory fathom was started in, as the starting shell recorded it. One way fathom
# finds its data root is by being started inside it, and moving into the data root for a
# command (`contextlib.chdir`) changes the process's working directory but not these
# variables, so PWD — and OLDPWD, after a `cd` — often name the data root. A shell the
# agent starts sets them afresh for its own directory, but the claude process itself, and
# any MCP server it starts, keeps what it inherits. They are stripped with the FATHOM_*
# variables; a child's shell sets them again from its own working directory.
HARNESS_DIR_VARS: frozenset[str] = frozenset({"PWD", "OLDPWD"})


def without_harness_vars(
    env: Mapping[str, str], *, hidden: Iterable[str | os.PathLike[str]] | None = None
) -> dict[str, str]:
    """A copy of *env* without fathom's own state.

    Drops every variable whose name starts with ``FATHOM_`` and the working-directory
    variables in :data:`HARNESS_DIR_VARS`, comparing names case-insensitively, and then
    withholds the hidden directories (:func:`withhold_hidden_dirs`): *hidden*, or, when
    it is ``None``, the ones registered with :func:`hidden_from_children`. Any child
    process that runs code fathom does not control should start from this.
    """
    named = {
        k: v
        for k, v in env.items()
        if not (k.upper().startswith(HARNESS_ENV_PREFIX) or k.upper() in HARNESS_DIR_VARS)
    }
    return withhold_hidden_dirs(named, hidden=hidden)


# Directories a child must not learn the location of: the data root, while a command
# runs against it (the CLI registers it with `hidden_from_children`). Stripping by name
# does not cover a variable that names one by VALUE: when fathom runs from a virtual
# environment inside the data root (`uv run fathom` in a data repository that pins it),
# VIRTUAL_ENV names that environment and PATH starts with its scripts directory.
_HIDDEN_DIRS: list[Path] = []


@contextlib.contextmanager
def hidden_from_children(*paths: str | os.PathLike[str]) -> Iterator[None]:
    """While the block runs, :func:`without_harness_vars` also withholds *paths*."""
    entries = [Path(os.path.abspath(p)) for p in paths]
    _HIDDEN_DIRS.extend(entries)
    try:
        yield
    finally:
        for entry in entries:
            with contextlib.suppress(ValueError):
                _HIDDEN_DIRS.remove(entry)


def hidden_dirs() -> tuple[Path, ...]:
    """The directories registered with :func:`hidden_from_children`, oldest first."""
    return tuple(_HIDDEN_DIRS)


def _comparable(text: str) -> str:
    """*text* with forward slashes, and lower-cased on Windows, where paths ignore case."""
    text = text.replace("\\", "/")
    return text.lower() if os.name == "nt" else text


def _dir_spellings(path: Path) -> set[str]:
    """Comparable spellings of *path*: as given and resolved, and on a drive, the form
    Git Bash and MSYS tools use (``/c/...``)."""
    forms: set[str] = set()
    candidates = [Path(os.path.abspath(path))]
    with contextlib.suppress(OSError):
        candidates.append(Path(path).resolve())
    for candidate in candidates:
        form = _comparable(str(candidate)).rstrip("/")
        if not form or Path(candidate).parent == Path(candidate):
            continue
        forms.add(form)
        drive = re.match(r"([A-Za-z]):/", form)
        if drive:
            forms.add(f"/{drive.group(1).lower()}/{form[3:]}")
    return forms


def _withholdable(path: Path) -> bool:
    """False for a directory that holds the home or the temporary directory.

    Every process is handed those through variables it cannot run without (HOME,
    USERPROFILE, TEMP, and the PATH entries under them), so such a directory cannot be
    withheld, and trying would break every child instead.
    """
    here = _dir_spellings(path)
    for needed in (Path.home(), Path(tempfile.gettempdir())):
        for form in _dir_spellings(needed):
            if any(form == h or form.startswith(h + "/") for h in here):
                return False
    return True


def withhold_hidden_dirs(
    env: Mapping[str, str], *, hidden: Iterable[str | os.PathLike[str]] | None = None
) -> dict[str, str]:
    """A copy of *env* that names none of the *hidden* directories.

    PATH keeps every entry that does not lie in one; any other variable whose value
    names one, anywhere in it, is dropped. *hidden* defaults to the directories
    registered with :func:`hidden_from_children`. A directory that holds the home or the
    temporary directory is left alone (:func:`_withholdable`).
    """
    dirs = [Path(p) for p in (hidden if hidden is not None else _HIDDEN_DIRS)]
    forms = sorted(
        {f for d in dirs if _withholdable(d) for f in _dir_spellings(d)}, key=len, reverse=True
    )
    if not forms:
        return dict(env)
    # A spelling followed by a separator, a list delimiter, a quote or the end: the
    # directory itself or a path in it, and not a sibling that shares a prefix with it.
    named = re.compile("(?:" + "|".join(re.escape(f) for f in forms) + r")(?=$|[/;:,\"'\s])")

    def _inside(entry: str) -> bool:
        entry = _comparable(entry.strip().strip('"')).rstrip("/")
        return any(entry == f or entry.startswith(f + "/") for f in forms)

    out: dict[str, str] = {}
    for name, value in env.items():
        if name.upper() == "PATH":
            out[name] = os.pathsep.join(e for e in value.split(os.pathsep) if not _inside(e))
        elif not named.search(_comparable(value)):
            out[name] = value
    return out


def env_for_agent_code(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """*env* (default: the host environment) as a process running the agent's code gets it.

    Without fathom's own state (:func:`without_harness_vars`) and without the billing and
    routing variables in :data:`_SPAWN_ENV_STRIP`, which include the API credentials.
    A spawn gets this plus its config dir (:func:`make_spawn_env`); a gate, which runs
    code the agent wrote and whose output goes back to the agent, gets it as it is, so
    nothing the spawn itself is denied reaches the agent's code by that route.
    """
    out = without_harness_vars(os.environ if env is None else env)
    for name in _SPAWN_ENV_STRIP:
        out.pop(name, None)
    return out


# ---------------------------------------------------------------------------
# Per-scenario environment injection ([env] table — non-secret config only)
# ---------------------------------------------------------------------------

_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def apply_env_template(
    env: dict[str, str], template: Sequence[tuple[str, str]], *, workspace: str
) -> dict[str, str]:
    """Apply per-scenario ``[env]`` overrides to a copy of *env*.

    Substitutes ``${workspace}`` -> *workspace* and ``${VAR}`` -> the inherited
    value of VAR (empty if unset), reading from the pre-override *env* so a
    PATH-prepend like ``<dir>;${PATH}`` works.  Non-secret config only.

    *env* is the spawn env from :func:`make_spawn_env`, so the overrides land after
    the ``FATHOM_*`` strip.  A scenario may set any name, a ``FATHOM_*`` one included
    (say, ``FATHOM_HOME`` pointing into the workspace for an arm that evaluates a tool
    which reads it): the value is written in the arm file and its template enters
    ``config_hash``, so it is a declared treatment rather than a leak.  What a scenario
    cannot do is forward the host's value — ``${FATHOM_HOME}`` (or ``${PWD}``) reads
    the stripped env and substitutes as empty.
    """
    out = dict(env)
    for key, value_template in template:
        out[key] = _subst_env(value_template, env, workspace)
    return out


def _subst_env(template: str, env: Mapping[str, str], workspace: str) -> str:
    def _repl(m: re.Match[str]) -> str:
        name = m.group(1)
        return workspace if name == "workspace" else env.get(name, "")

    return _ENV_VAR_RE.sub(_repl, template)
