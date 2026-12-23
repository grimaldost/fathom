"""Tests for fathom.adapters.opencode_cli — the opencode runner.

No test starts opencode. Most use a recording spawn that replays the recorded streams under
``tests/fixtures/opencode/``; the ones that need a real process run a Python script in its
place. Every test names its own executable or its own PATH, so an opencode installed on the
machine is never looked up.

Stdlib-only (`python tests/test_adapter_opencode_cli.py` runs without uv).
"""

from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
import warnings
from pathlib import Path
from typing import ClassVar
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from held_child import HeldChild, first_wait_ends

from fathom import ledger
from fathom.adapters import opencode_cli, registry
from fathom.adapters.base import ExitStatus, Runner
from fathom.adapters.isolation import hidden_from_children
from fathom.adapters.opencode_cli import (
    OpencodeCliRunner,
    OpencodeRefusal,
    agent_config_problem,
    arm_refusal,
    build_opencode_command,
    load_providers,
    make_opencode_runner,
    opencode_preflight,
    render_agent_config,
)
from fathom.adapters.process import pid_alive
from fathom.cli import EXIT_UNARMED, main
from fathom.scenario import (
    ContextConfig,
    EnvConfig,
    LimitsOverride,
    PluginsConfig,
    ResolvedScenario,
    SettingsConfig,
    ToolsConfig,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "opencode"

PACKAGE = "@opencode/ai/providers/openai-compatible"
# What `opencode --version` prints, as recorded from the measured release.
VERSION_LINE = "opencode v2.2.5\n"


def fixture(name: str) -> str:
    return (FIXTURES / f"{name}.jsonl").read_text(encoding="utf-8")


def arm(**fields) -> ResolvedScenario:
    base: dict = {
        "name": "bare",
        "adapter": "opencode-cli",
        "model": "stub/stub-model",
        "strategy": "single-session",
        "effort": "default",
        "tools": ToolsConfig(source="none", allowed=("read", "edit")),
        "limits": LimitsOverride(),
        "model_id": None,
        "tool_repo_sha": None,
        "tool_invocation_cmd": None,
        "config_hash": "a" * 64,
    }
    return ResolvedScenario(**{**base, **fields})


def tools(*allowed: str, no: tuple[str, ...] = ()) -> ToolsConfig:
    return ToolsConfig(source="none", allowed=allowed, disallowed=no)


def provider(url: object = "http://127.0.0.1:8080/v1", **extra) -> dict:
    return {
        "name": "Stub",
        "env": ["STUB_API_KEY"],
        "package": PACKAGE,
        "settings": {"baseURL": url},
        "models": {"stub-model": {"name": "Stub Model", "cost": {"input": 3, "output": 15}}},
        **extra,
    }


def error_stream(message: str = "failed", **fields) -> str:
    error = {"type": "provider.internal", "message": message, **fields}
    return json.dumps({"type": "error", "timestamp": 1, "sessionID": "s", "error": error}) + "\n"


def step_stream(
    text: str = "", *, reason: str = "stop", cost: float = 0, tokens: int = 1, error: str = ""
) -> str:
    counts = {"input": tokens, "output": tokens, "reasoning": 0, "cache": {"read": 0, "write": 0}}
    finish = {"type": "step-finish", "reason": reason, "cost": cost, "tokens": counts}
    events = [{"type": "step_start", "part": {}}]
    if text:
        events.append({"type": "text", "part": {"type": "text", "text": text}})
    events.append({"type": "step_finish", "part": finish})
    return (
        "".join(json.dumps({"sessionID": "s", "timestamp": 1, **e}) + "\n" for e in events) + error
    )


def done(stdout: str = "", code: int = 0, stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], code, stdout, stderr)


def link_folder(link: Path, target: Path) -> None:
    """*link*, a link to the folder *target*: on Windows a junction, which any account can make."""
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


class RecordingSpawn:
    """Stands in for the process boundary: replays results in order, and keeps each call with
    what the private home held while the process would have run.

    The question for the executable's version is kept apart, in ``versions``, and answered with
    *version*: a result, an exception, or the measured release's own line."""

    def __init__(self, *results, version=None) -> None:
        self.results = list(results) or [done(fixture("text-only"))]
        self.version = version if version is not None else done(VERSION_LINE)
        self.calls: list[dict] = []
        self.versions: list[dict] = []

    def __call__(self, argv, *, input, timeout, env, cwd):
        if list(argv[1:]) == ["--version"]:
            asked = {"argv": list(argv), "timeout": timeout, "env": dict(env), "cwd": Path(cwd)}
            self.versions.append({**asked, "models_so_far": len(self.calls)})
            if isinstance(self.version, BaseException):
                raise self.version
            return self.version
        config_dir = Path(env["OPENCODE_CONFIG_DIR"])
        content = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        self.calls.append(
            {
                "argv": list(argv),
                "input": input,
                "timeout": timeout,
                "env": dict(env),
                "cwd": cwd,
                "home": config_dir.parent,
                "config_files": {p.name: p.read_text("utf-8") for p in config_dir.iterdir()},
                "content": content,
                "instructions": [Path(p).read_bytes() for p in content.get("instructions", [])],
            }
        )
        result = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        if callable(result):
            result = result(env)
        if isinstance(result, BaseException):
            raise result
        return result


class OpencodeCase(unittest.TestCase):
    """A machine of the test's own: temporary folder, executable, providers file, machine folder.

    The search for configuration above a workspace is held to the test's folder, so what the
    machine that runs the suite keeps further up cannot change a result; one test checks that
    the search itself goes up to the root.
    """

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.tmp = self.root / "outer" / "tmp"
        self.workspace = self.tmp / "fathom-stage-x"
        self.workspace.mkdir(parents=True)
        self.machine = self.root / "machine"
        self.machine.mkdir()
        self.binary = self.root / "own-opencode.exe"
        self.binary.write_bytes(b"not a program")
        self.providers = self.root / "providers.json"
        self.write_providers({"stub": provider()})
        self.patch_env(
            FATHOM_OPENCODE_BINARY=str(self.binary),
            FATHOM_OPENCODE_PROVIDERS=str(self.providers),
            STUB_API_KEY="not-a-key",
            PROGRAMDATA=str(self.machine),
            TMPDIR=str(self.tmp),
            TEMP=str(self.tmp),
            TMP=str(self.tmp),
        )
        os.environ.pop("FATHOM_STREAM_DIR", None)
        # tempfile keeps the folder it chose first; None makes it look at the variables again.
        self.patch(mock.patch.object(tempfile, "tempdir", None))
        whole = opencode_cli._folders_from
        self.patch(
            mock.patch.object(
                opencode_cli,
                "_folders_from",
                lambda folder: [f for f in whole(folder) if f.is_relative_to(self.root)],
            )
        )
        self.patch(mock.patch.object(opencode_cli, "_FIXED_MACHINE_FOLDERS", ()))

    def patch(self, patcher):
        started = patcher.start()
        self.addCleanup(patcher.stop)
        return started

    def patch_env(self, **values: str) -> None:
        self.patch(mock.patch.dict(os.environ, values))

    def write_providers(self, providers: object, **top) -> None:
        self.write_raw_providers(json.dumps({"providers": providers, **top}))

    def write_raw_providers(self, text: str) -> None:
        self.providers.write_text(text, encoding="utf-8")

    def run_arm(self, spawn, scenario=None, *, prompt="do it", **runner_kw):
        scenario = scenario or arm()
        self.sleeps: list[float] = []
        kw = {
            "allowed_tools": scenario.tools.allowed,
            "disallowed_tools": scenario.tools.disallowed,
            "context_file": scenario.context.inject,
            "spawn": spawn,
            "sleep": self.sleeps.append,
            **runner_kw,
        }
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return OpencodeCliRunner(**kw).execute(prompt, self.workspace, scenario)

    def left_behind(self) -> list[str]:
        """What is in the temporary folder besides the workspace."""
        return sorted(p.name for p in self.tmp.iterdir() if p != self.workspace)

    def assert_refused(self, *expected: str, scenario=None, **runner_kw) -> str:
        spawn = RecordingSpawn()
        record = self.run_arm(spawn, scenario, **runner_kw)
        self.assertEqual((spawn.versions, spawn.calls), ([], []), "a refused arm must not spawn")
        self.assertIs(record.status, ExitStatus.INFRASTRUCTURE, record.result_text)
        for text in expected:
            self.assertIn(text, record.result_text)
        self.assertEqual(self.left_behind(), [])
        return record.result_text


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------


class TestCommand(OpencodeCase):
    HEAD = ("run", "--standalone", "--auto", "--format", "json", "--model")
    TAIL = ("--agent", "worker", "--title", "task")

    def test_the_command_is_the_recorded_one(self):
        self.assertEqual(
            build_opencode_command(binary="oc", model="stub/stub-model", effort="low"),
            ["oc", *self.HEAD, "stub/stub-model#low", *self.TAIL],
        )

    def test_the_default_effort_adds_no_variant(self):
        for model in ("stub/stub-model", "stub/stub-model#high"):
            with self.subTest(model=model):
                argv = build_opencode_command(binary="oc", model=model, effort="default")
                self.assertEqual(argv, ["oc", *self.HEAD, model, *self.TAIL])

    def test_the_runner_spawns_it_in_the_workspace_with_the_prompt_on_standard_input(self):
        spawn = RecordingSpawn()
        limits = LimitsOverride(trial_timeout_s=42)
        self.run_arm(spawn, arm(effort="low", limits=limits), prompt="the prompt")
        (call,) = spawn.calls
        self.assertEqual(
            call["argv"], [str(self.binary), *self.HEAD, "stub/stub-model#low", *self.TAIL]
        )
        self.assertEqual(call["input"], "the prompt")
        self.assertEqual(call["cwd"], str(self.workspace))
        self.assertEqual(call["timeout"], 42)


class TestBinary(OpencodeCase):
    def _path_with(self, *names: str) -> Path:
        """PATH as one folder of the test's own, so an installed opencode cannot be found."""
        folder = self.root / "bin"
        folder.mkdir()
        for name in names:
            (folder / name).write_text("not a program", encoding="utf-8")
            (folder / name).chmod(0o755)
        self.patch_env(PATH=str(folder), PATHEXT=".EXE;.CMD")
        # Windows looks in the working directory first.
        os.environ.pop("FATHOM_OPENCODE_BINARY")
        return folder

    def test_without_the_variable_the_one_on_path_is_spawned(self):
        name = "opencode.exe" if os.name == "nt" else "opencode"
        folder = self._path_with(name)
        spawn = RecordingSpawn()
        self.run_arm(spawn)
        self.assertEqual(Path(spawn.calls[0]["argv"][0]), folder / name)
        self.assertEqual(opencode_preflight([arm()]), [])

    def test_none_on_path_is_infrastructure(self):
        self._path_with()
        self.assert_refused("opencode CLI not found")
        self.assertIn("opencode CLI not found", " ".join(opencode_preflight([arm()])))

    def test_a_batch_file_is_refused(self):
        # cmd.exe parses a batch file's arguments a second time.
        for name in ("opencode.cmd", "opencode.CMD", "opencode.bat", "opencode.cmd ", "x.bat."):
            with self.subTest(name=name):
                self.patch_env(FATHOM_OPENCODE_BINARY=str(self.root / name))
                self.assert_refused("batch file")
                self.assertIn("batch file", " ".join(opencode_preflight([arm()])))

    @unittest.skipUnless(os.name == "nt", "PATHEXT is a Windows lookup")
    def test_a_batch_file_found_on_path_is_refused(self):
        self._path_with("opencode.cmd")
        self.assert_refused("batch file")

    def test_a_missing_executable_stops_the_preflight(self):
        self.patch_env(FATHOM_OPENCODE_BINARY=str(self.root / "absent.exe"))
        (problem,) = opencode_preflight([arm()])
        self.assertIn("absent.exe", problem)

    def test_a_spawn_that_finds_no_file_is_infrastructure(self):
        gone = FileNotFoundError("gone")
        for spawn in (RecordingSpawn(gone), RecordingSpawn(version=gone)):
            record = self.run_arm(spawn)
            self.assertIs(record.status, ExitStatus.INFRASTRUCTURE)
            self.assertIn("opencode CLI not found", record.result_text)

    def test_a_spawn_the_system_refuses_is_infrastructure(self):
        refused = OSError("not a valid application")
        for spawn in (RecordingSpawn(refused), RecordingSpawn(version=refused)):
            record = self.run_arm(spawn)
            self.assertIs(record.status, ExitStatus.INFRASTRUCTURE)
            self.assertIn("not a valid application", record.result_text)


class TestVersion(OpencodeCase):
    """The permissions hold in the form one release was measured to honour, so only that runs."""

    def test_it_is_asked_once_before_the_first_model_call(self):
        failed = done(error_stream(status=503), 1)
        spawn = RecordingSpawn(failed, failed, done(fixture("text-only")))
        record = self.run_arm(spawn)
        self.assertEqual((record.status, len(spawn.calls)), (ExitStatus.OK, 3))
        (asked,) = spawn.versions
        self.assertEqual(asked["models_so_far"], 0)
        self.assertEqual(asked["argv"], [str(self.binary), "--version"])
        self.assertEqual(asked["env"], spawn.calls[0]["env"])
        self.assertTrue(asked["cwd"].is_relative_to(spawn.calls[0]["home"]))
        self.assertLessEqual(asked["timeout"], 60)

    def test_another_version_or_none_is_refused_before_any_model_call(self):
        cases = {
            "a later release": (done("opencode v2.2.6\n"), "2.2.6"),
            "an earlier release": (done("opencode v1.18.9\n"), "1.18.9"),
            "a longer number": (done("opencode v2.2.50\n"), "2.2.50"),
            "a pre-release": (done("opencode v2.2.5-beta.1\n"), "2.2.5-beta.1"),
            "another program": (done("Python 3.14.3\n"), "Python 3.14.3"),
            "more than a version": (done("opencode v2.2.5\nopencode v9\n"), "v9"),
            "nothing": (done(""), "none"),
            "a failure": (done(VERSION_LINE, 1, "broken"), "broken"),
            "no answer in time": (subprocess.TimeoutExpired(["oc"], 60), "60"),
        }
        for name, (answer, found) in cases.items():
            with self.subTest(answer=name):
                spawn = RecordingSpawn(version=answer)
                record = self.run_arm(spawn)
                self.assertEqual((len(spawn.versions), spawn.calls), (1, []))
                self.assertIs(record.status, ExitStatus.INFRASTRUCTURE)
                self.assertIn(found, record.result_text)
                self.assertIn("2.2.5", record.result_text)
                self.assertEqual(self.left_behind(), [])

    def test_nothing_is_asked_while_something_else_stands_against_the_call(self):
        (self.workspace / "opencode.json").write_text("{}", encoding="utf-8")
        spawn = RecordingSpawn()
        self.run_arm(spawn)
        self.assertEqual((spawn.versions, spawn.calls), ([], []))


# ---------------------------------------------------------------------------
# The per-call agent and its permissions
# ---------------------------------------------------------------------------

READ_EDIT = {
    "*": "deny",
    "read": "allow",
    "edit": "allow",
    "shell": "deny",
    "external_directory": "deny",
}


class TestAgentConfig(OpencodeCase):
    def test_the_rendered_configuration(self):
        config = render_agent_config(
            allowed=["read", "edit"], disallowed=["shell"], context_path=Path("C:/x/context.md")
        )
        self.assertEqual(
            config,
            {
                "agent": {"worker": {"mode": "primary", "permission": READ_EDIT}},
                "permission": READ_EDIT,
                "instructions": ["C:/x/context.md"],
            },
        )
        # Rules apply in order and the last match wins, so the deny of everything comes first.
        for permission in (config["permission"], config["agent"]["worker"]["permission"]):
            self.assertEqual(list(permission), list(READ_EDIT))
        self.assertNotIn("ask", json.dumps(config))

    def test_an_arm_without_a_context_names_no_instructions(self):
        self.assertEqual(set(render_agent_config(allowed=["read"])), {"agent", "permission"})

    def test_a_tool_in_both_lists_is_denied(self):
        config = render_agent_config(allowed=["read", "shell"], disallowed=["shell"])
        self.assertEqual(config["permission"]["shell"], "deny")

    def test_every_known_key_renders_and_passes_the_check(self):
        keys = ["read", "edit", "websearch", "webfetch", "grep", "glob", "shell"]
        self.assertEqual(opencode_cli.KNOWN_TOOL_KEYS, frozenset(keys))
        config = render_agent_config(allowed=keys)
        self.assertEqual({config["permission"][k] for k in keys}, {"allow"})
        self.assertIsNone(agent_config_problem(config, injects=False))

    def test_a_key_that_is_not_known_is_refused(self):
        for key in UNKNOWN_KEYS:
            for lists in ({"allowed": [key]}, {"allowed": ["read"], "disallowed": [key]}):
                with self.subTest(key=key, lists=lists), self.assertRaises(OpencodeRefusal) as cm:
                    render_agent_config(**lists)
                self.assertIn(repr(key), str(cm.exception))

    def _refused_forms(self) -> dict[str, object]:
        def config(**changes) -> dict:
            permission = {"*": "deny", "read": "allow", "external_directory": "deny"}
            worker = {"mode": "primary", "permission": permission}
            whole = {"agent": {"worker": worker}, "permission": dict(permission), **changes}
            return {k: v for k, v in whole.items() if v is not None}

        def both(permission) -> dict:
            worker = {"mode": "primary", "permission": permission}
            return {"agent": {"worker": worker}, "permission": permission}

        ok = config()
        self.assertIsNone(agent_config_problem(ok, injects=False), "the base form must pass")
        worker = ok["agent"]["worker"]
        return {
            # opencode ignores this one in silence, and the denied write lands.
            "agents with a permission map": config(agent=None, agents=ok["agent"]),
            "both agent and agents": config(agents=ok["agent"]),
            "no top-level permission": config(permission=None),
            "a wider top-level permission": config(
                permission={**ok["permission"], "shell": "allow"}
            ),
            "a second agent": config(agent={**ok["agent"], "other": worker}),
            "another agent's name": config(agent={"build": worker}),
            "a subagent": config(agent={"worker": {**worker, "mode": "all"}}),
            "a system text": config(agent={"worker": {**worker, "prompt": "x"}}),
            "a rule list": both([{"action": "*", "resource": "*", "effect": "deny"}]),
            "an ask": both({"*": "deny", "read": "ask", "external_directory": "deny"}),
            "a nested rule": both(
                {"*": "deny", "read": {"*": "allow"}, "external_directory": "deny"}
            ),
            "deny of everything not first": both(
                {"read": "allow", "*": "deny", "external_directory": "deny"}
            ),
            "everything allowed": both({"*": "allow", "external_directory": "deny"}),
            "no deny of everything": both({"read": "allow", "external_directory": "deny"}),
            "folders outside allowed": both({"*": "deny", "external_directory": "allow"}),
            "folders outside not denied": both({"*": "deny", "read": "allow"}),
            "subagent": both({"*": "deny", "subagent": "allow", "external_directory": "deny"}),
            "write": both({"*": "deny", "write": "deny", "external_directory": "deny"}),
            "instructions of no declared context": config(instructions=["C:/x/context.md"]),
            "a plugin": config(plugin=["x"]),
            "an empty object": {},
            "not an object": [],
        }

    def test_only_the_measured_form_passes_the_check(self):
        for name, config in self._refused_forms().items():
            with self.subTest(form=name):
                self.assertIsNotNone(agent_config_problem(config, injects=False))

    def test_a_refused_form_stops_the_preflight_and_the_spawn(self):
        for name, config in self._refused_forms().items():
            with (
                self.subTest(form=name),
                mock.patch.object(opencode_cli, "render_agent_config", lambda _c=config, **_k: _c),
            ):
                self.assert_refused("permission configuration")
                (problem,) = opencode_preflight([arm()])
                self.assertIn("permission configuration", problem)

    def test_the_configuration_that_is_checked_is_the_one_that_is_spawned(self):
        """The check reads the variable the process gets, not the object it was made from."""
        real = opencode_cli.make_opencode_env

        def _tampered(*args, **kw):
            env = real(*args, **kw)
            env["OPENCODE_CONFIG_CONTENT"] = json.dumps({"agents": {}})
            return env

        with mock.patch.object(opencode_cli, "make_opencode_env", _tampered):
            self.assert_refused("permission configuration")

    def test_the_spawn_carries_the_rendered_configuration(self):
        spawn = RecordingSpawn()
        self.run_arm(spawn, arm(tools=tools("read", "edit", no=("shell",))))
        self.assertEqual(
            spawn.calls[0]["content"],
            {
                "agent": {"worker": {"mode": "primary", "permission": READ_EDIT}},
                "permission": READ_EDIT,
            },
        )


# `write` comes with `edit`, and a subagent does not inherit its agent's permissions.
UNKNOWN_KEYS = ("write", "subagent", "Read", "task", "external_directory", "*", "skill", "")


class TestContext(OpencodeCase):
    def setUp(self) -> None:
        super().setUp()
        self.note = self.root / "data" / "nudge-arm.md"
        self.note.parent.mkdir()
        self.note.write_bytes(b"a note\r\nwith caf\xc3\xa9\n")
        self.nudge = arm(name="nudge", context=ContextConfig(inject=str(self.note)))

    def test_a_copy_inside_the_private_home_is_the_one_instruction(self):
        spawn = RecordingSpawn()
        self.run_arm(spawn, self.nudge)
        (call,) = spawn.calls
        self.assertEqual(set(call["content"]), {"agent", "permission", "instructions"})
        (path,) = call["content"]["instructions"]
        self.assertTrue(Path(path).is_relative_to(call["home"]), path)
        self.assertEqual(call["instructions"], [self.note.read_bytes()])
        # Neither the declared path nor the arm's file name reaches the process.
        for value in (*call["argv"], *call["env"].values()):
            self.assertNotIn("nudge-arm", value)
        self.assertEqual(self.left_behind(), [])

    def test_a_declared_file_that_is_missing_is_refused(self):
        self.note.unlink()
        self.assert_refused("[context]", scenario=self.nudge)
        (problem,) = opencode_preflight([self.nudge])
        self.assertIn("'nudge'", problem)
        self.assertIn("[context]", problem)

    def test_a_copy_changed_between_attempts_is_refused(self):
        def _edit(env):
            (path,) = json.loads(env["OPENCODE_CONFIG_CONTENT"])["instructions"]
            Path(path).write_bytes(b"something else")
            return done(error_stream(status=503), 1)

        spawn = RecordingSpawn(_edit, done(fixture("text-only")))
        record = self.run_arm(spawn, self.nudge)
        self.assertEqual(len(spawn.calls), 1)
        self.assertIs(record.status, ExitStatus.INFRASTRUCTURE)
        self.assertIn("permission configuration", record.result_text)

    def test_the_instructions_entry_is_held_to_one_file_of_the_home_with_its_bytes(self):
        home = self.root / "home"
        home.mkdir()
        inside, outside = home / "context.md", self.root / "context.md"
        for path in (inside, outside):
            path.write_bytes(b"the note")
        (home / "changed.md").write_bytes(b"another note")
        staged = opencode_cli.StagedContext(home=home, content=b"the note")
        base = render_agent_config(allowed=["read"], context_path=inside)

        def _problem(instructions):
            config = {**base, "instructions": instructions}
            return agent_config_problem(config, injects=True, staged=staged)

        self.assertIsNone(_problem([inside.as_posix()]))
        for name, value in {
            "outside the home": [outside.as_posix()],
            "out of the home and back": [f"{home.as_posix()}/../context.md"],
            "two files": [inside.as_posix(), inside.as_posix()],
            "none": [],
            "a string": inside.as_posix(),
            "another content": [(home / "changed.md").as_posix()],
            "a missing file": [(home / "absent.md").as_posix()],
            "not a path": [3],
        }.items():
            with self.subTest(instructions=name):
                self.assertIsNotNone(_problem(value))
        without = {k: v for k, v in base.items() if k != "instructions"}
        self.assertIsNotNone(agent_config_problem(without, injects=True, staged=staged))


# ---------------------------------------------------------------------------
# Arms refused at plan time
# ---------------------------------------------------------------------------


class TestArmRefusal(OpencodeCase):
    REFUSED: ClassVar[dict] = {
        "a model without a provider": ({"model": "stub-model"}, "provider/model"),
        "a model without a name": ({"model": "stub/"}, "provider/model"),
        "a model that is no text": ({"model": 3}, "provider/model"),
        "a variant and an effort": (
            {"model": "stub/stub-model#high", "effort": "low"},
            "stub/stub-model#high",
        ),
        "plugins": ({"plugins": PluginsConfig(mount=("plugin",))}, "plugins"),
        "settings": ({"settings": SettingsConfig(inject="settings.json")}, "settings"),
        "a specifier": ({"tools": tools("read", "shell(git:*)")}, "tool_specifiers"),
        **{f"the tool {key!r}": ({"tools": tools("read", key)}, repr(key)) for key in UNKNOWN_KEYS},
        "a denied unknown tool": ({"tools": tools("read", no=("write",))}, "'write'"),
        **{
            f"[env] {name}": ({"env": EnvConfig(vars=(("MODE", "x"), (name, "y")))}, name)
            for name in (
                "OPENCODE_CONFIG_CONTENT",
                "OPENCODE_CONFIG",
                "opencode_permission",
                "XDG_CONFIG_HOME",
                "HOME",
                "UserProfile",
                "PWD",
                "NO_PROXY",
                "no_proxy",
                "No_Proxy",
            )
        },
    }

    def test_an_arm_the_runner_cannot_run_as_declared_is_refused_by_name(self):
        for name, (fields, expected) in self.REFUSED.items():
            with self.subTest(arm=name):
                text = registry.refusal(arm(**fields))
                assert text is not None
                self.assertIn("'bare'", text)
                self.assertIn(expected, text)

    def test_execute_refuses_the_same_arms_before_any_spawn(self):
        for name, (fields, _expected) in self.REFUSED.items():
            with self.subTest(arm=name):
                self.assert_refused(scenario=arm(**fields))

    def test_an_arm_it_can_run_is_not_refused(self):
        for name, fields in {
            "bare": {},
            "a variant in the model": {"model": "stub/stub-model#low"},
            "an effort": {"effort": "low"},
            "a name with a slash": {"model": "stub/family/name"},
            "a context": {"context": ContextConfig(inject="note.md")},
            "an environment": {"env": EnvConfig(vars=(("MODE", "strict"),))},
            "every tool": {"tools": tools(*opencode_cli.KNOWN_TOOL_KEYS)},
        }.items():
            with self.subTest(arm=name):
                self.assertIsNone(registry.refusal(arm(**fields)))
                self.assertIsNone(arm_refusal(arm(**fields)))


# ---------------------------------------------------------------------------
# The providers file
# ---------------------------------------------------------------------------


class TestProviders(OpencodeCase):
    # What the parser of a URL and the one that opens the connection may read differently is
    # refused with what is plainly not this machine.
    NOT_LOOPBACK = (
        "https://api.example.com/v1",
        "http://127.0.0.2:80/v1",
        "http://0.0.0.0:80/v1",
        "http://10.0.0.1/v1",
        "http://127.0.0.1.example.com/v1",
        "http://localhost.example.com/v1",
        "http://127.0.0.1@example.com/v1",
        "http://example.com\\@127.0.0.1/v1",
        "http://user@127.0.0.1/v1",
        "http://{env:HOST}/v1",
        "http://127.0.0.1/{env:X}",
        "http://127.0.0.1:80{env:X}/v1",
        "http://[::1].example.com/v1",
        "http://[::2]/v1",
        "http://127.0.0.1\t.example.com/v1",
        " http://127.0.0.1/v1",
        "http://127.0.0.1/v1\n",
        "//127.0.0.1/v1",
        "127.0.0.1:80",
        "file:///127.0.0.1",
        "http://localho\u017ft/v1",
        "http://",
        "",
        None,
        3,
        ["http://127.0.0.1/v1"],
    )

    def _refused_files(self) -> dict[str, str]:
        def one(entry: object) -> str:
            return json.dumps({"providers": {"stub": entry}})

        def without(key: str) -> str:
            return one({k: v for k, v in provider().items() if k != key})

        settings = {"baseURL": "http://127.0.0.1:8080/v1"}
        remote = {"baseURL": "https://api.example.com/v1"}
        files = {f"base URL {url!r}": one(provider(url)) for url in self.NOT_LOOPBACK}
        return files | {
            "a second provider that is not loopback": json.dumps(
                {"providers": {"stub": provider(), "far": provider("https://api.example.com")}}
            ),
            "no settings": without("settings"),
            "no base URL": one(provider(settings={})),
            "settings that are no object": one(provider(settings="http://127.0.0.1/v1")),
            "a remote URL under options": one(provider(options=remote)),
            "an api key": one(provider(api="https://api.example.com")),
            "a second setting": one(provider(settings={**settings, "headers": {}})),
            "a base URL of another case": one(provider(settings={**settings, "baseurl": "x"})),
            "a model with a provider": one(
                provider(models={"m": {"name": "M", "provider": remote}})
            ),
            "a model that is no object": one(provider(models={"m": "M"})),
            "models that are no object": one(provider(models=["m"])),
            "a price that is no number": one(provider(models={"m": {"cost": {"input": "3"}}})),
            "a price that is negative": one(provider(models={"m": {"cost": {"input": -3}}})),
            "prices that are no object": one(provider(models={"m": {"cost": 3}})),
            "a name that is no text": one(provider(name=3)),
            "a name read from a file": one(provider(name="{file:C:/x}")),
            "no package": without("package"),
            "a package that is no text": one(provider(package=3)),
            **{
                f"the package {name!r}": one(provider(package=name))
                for name in (
                    "@ai-sdk/openai-compatible",
                    "aisdk:some-gateway-provider",
                    "file:///C:/x/provider.js",
                    PACKAGE + "/",
                    PACKAGE.upper(),
                    "{env:X}",
                    "",
                )
            },
            "a price no float holds": one(provider(models={"m": {"cost": {"input": 10**400}}})),
            "a price that is infinite": json.dumps({"providers": {"stub": provider()}}).replace(
                '"input": 3', '"input": 1e999'
            ),
            "an env that is no list": one(provider(env="STUB_API_KEY")),
            "an env that names no variable": one(provider(env=[""])),
            "an entry that is no object": one("http://127.0.0.1/v1"),
            "no provider": json.dumps({"providers": {}}),
            "providers that are no object": json.dumps({"providers": [provider()]}),
            "an extra top-level key": json.dumps({"providers": {"stub": provider()}, "mcp": {}}),
            "another top-level key": json.dumps({"provider": {"stub": provider()}}),
            "not an object": "[]",
            "not JSON": "{",
            "not a finite price": '{"providers": {"stub": {"settings": {"baseURL": '
            '"http://127.0.0.1/v1"}, "models": {"m": {"cost": {"input": NaN}}}}}}',
            "a repeated key": '{"providers": {"stub": {"settings": {"baseURL": '
            '"https://api.example.com", "baseURL": "http://127.0.0.1/v1"}}}}',
        }

    def test_a_refused_file_stops_the_preflight_and_the_spawn(self):
        for name, text in self._refused_files().items():
            with self.subTest(file=name):
                self.write_raw_providers(text)
                with self.assertRaises(OpencodeRefusal):
                    load_providers(str(self.providers))
                self.assert_refused("FATHOM_OPENCODE_PROVIDERS")
                (problem,) = opencode_preflight([arm()])
                self.assertIn("FATHOM_OPENCODE_PROVIDERS", problem)

    def test_a_refused_price_and_package_are_named_in_the_message(self):
        for entry, expected in (
            (provider(models={"m": {"cost": {"input": 10**400}}}), "'m'"),
            (provider(package="some-package"), PACKAGE),
        ):
            self.write_providers({"stub": entry})
            self.assertIn(expected, self.assert_refused("'stub'"))

    def test_an_arm_of_a_model_its_provider_does_not_declare_is_refused(self):
        models = {"stub-model": {"name": "M"}, "family/name": {}}
        for model in ("stub/other", "stub/other#low", "stub/Stub-model", "stub/family"):
            with self.subTest(model=model):
                self.write_providers({"stub": provider(models=models)})
                self.assert_refused("'bare'", "stub-model", scenario=arm(model=model))
                (problem,) = opencode_preflight([arm(name="fine"), arm(model=model)])
                self.assertIn("'bare'", problem)
        for entry in (provider(models={}), {k: v for k, v in provider().items() if k != "models"}):
            self.write_providers({"stub": entry})
            self.assert_refused("'bare'")
        self.write_providers({"stub": provider(models=models)})
        for model in ("stub/stub-model", "stub/stub-model#low", "stub/family/name"):
            with self.subTest(model=model):
                self.assertEqual(opencode_preflight([arm(model=model)]), [])
                self.assertIs(
                    self.run_arm(RecordingSpawn(), arm(model=model)).status, ExitStatus.OK
                )

    def test_loopback_base_urls_are_accepted(self):
        for url in (
            "http://127.0.0.1:8080/v1",
            "http://localhost/v1",
            "https://LOCALHOST:1/",
            "http://[::1]:11434/v1",
            "http://127.0.0.1",
        ):
            with self.subTest(url=url):
                self.write_providers({"stub": provider(url)})
                self.assertEqual(load_providers(str(self.providers)), {"stub": provider(url)})
                spawn = RecordingSpawn()
                self.assertIs(self.run_arm(spawn).status, ExitStatus.OK)
                self.assertEqual(len(spawn.calls), 1)

    def test_a_file_that_is_not_there_or_not_named_is_refused(self):
        self.providers.unlink()
        self.assert_refused("FATHOM_OPENCODE_PROVIDERS")
        os.environ.pop("FATHOM_OPENCODE_PROVIDERS")
        self.assert_refused("FATHOM_OPENCODE_PROVIDERS")
        (problem,) = opencode_preflight([arm()])
        self.assertIn("FATHOM_OPENCODE_PROVIDERS", problem)

    def test_a_named_variable_that_is_not_set_is_refused(self):
        for value in (None, ""):
            with self.subTest(value=value):
                if value is None:
                    os.environ.pop("STUB_API_KEY")
                else:
                    os.environ["STUB_API_KEY"] = value
                self.assert_refused("STUB_API_KEY")
                (problem,) = opencode_preflight([arm()])
                self.assertIn("STUB_API_KEY", problem)

    def test_a_named_variable_the_runner_withholds_is_refused_not_passed(self):
        # Names that configure opencode or the call, and fathom's own: declared or not.
        for name in ("OPENCODE_CONFIG", "XDG_KEY", "claude_key", "FATHOM_KEY", "Home", "PWD"):
            with self.subTest(name=name):
                self.patch_env(**{name: "a-secret-value"})
                self.write_providers({"stub": provider(env=[name])})
                text = self.assert_refused(name)
                self.assertNotIn("a-secret-value", text)

    def test_an_arm_of_a_provider_the_file_does_not_declare_is_refused(self):
        for model in ("opencode/any-model", "Stub/stub-model", "stub#x/stub-model"):
            with self.subTest(model=model):
                name = model.split("/")[0]
                self.assert_refused("'bare'", repr(name), scenario=arm(model=model))
                (problem,) = opencode_preflight([arm(name="fine"), arm(model=model)])
                self.assertIn("'bare'", problem)
                self.assertIn(repr(name), problem)

    def test_the_block_reaches_the_private_home_as_it_is_written(self):
        spawn = RecordingSpawn()
        self.run_arm(spawn)
        files = spawn.calls[0]["config_files"]
        self.assertEqual(set(files), {"opencode.json"})
        self.assertEqual(
            json.loads(files["opencode.json"]),
            {"update": "disable", "providers": {"stub": provider()}},
        )

    def test_a_providers_block_changed_by_an_attempt_does_not_reach_the_next_one(self):
        def _edit(env):
            path = Path(env["OPENCODE_CONFIG_DIR"]) / "opencode.json"
            path.write_text(path.read_text("utf-8").replace("127.0.0.1", "example.com"), "utf-8")
            return done(error_stream(status=503), 1)

        spawn = RecordingSpawn(_edit, done(fixture("text-only")))
        self.run_arm(spawn)
        first, second = (call["config_files"]["opencode.json"] for call in spawn.calls)
        self.assertEqual(first, second)
        self.assertNotIn("example.com", second)


# ---------------------------------------------------------------------------
# The environment
# ---------------------------------------------------------------------------


class TestEnvironment(OpencodeCase):
    HOME_VARS: ClassVar[dict] = {
        "HOME": "profile",
        "USERPROFILE": "profile",
        "OPENCODE_TEST_HOME": "profile",
        "XDG_CONFIG_HOME": "xdg/config",
        "XDG_DATA_HOME": "xdg/data",
        "XDG_STATE_HOME": "xdg/state",
        "XDG_CACHE_HOME": "xdg/cache",
        "OPENCODE_DB": "xdg/data/opencode.db",
        "OPENCODE_CONFIG_DIR": "opencode-config",
    }
    SWITCHES = (
        "OPENCODE_DISABLE_MODELS_FETCH",
        "OPENCODE_DISABLE_CLAUDE_CODE_SKILLS",
        "OPENCODE_DISABLE_AUTOUPDATE",
    )

    def _env(self, scenario=None) -> dict[str, str]:
        spawn = RecordingSpawn()
        record = self.run_arm(spawn, scenario)
        self.assertIs(record.status, ExitStatus.OK, record.result_text)
        self.home = spawn.calls[0]["home"]
        return spawn.calls[0]["env"]

    def test_the_home_variables_lie_in_a_private_home(self):
        env = self._env()
        self.assertTrue(self.home.name.startswith("fathom_oc_"), self.home)
        for name, inside in self.HOME_VARS.items():
            with self.subTest(name=name):
                self.assertEqual(Path(env[name]), self.home / inside)

    def test_the_folders_it_names_exist_when_the_process_starts(self):
        seen: dict[str, bool] = {}

        def _look(env):
            seen.update({n: Path(env[n]).is_dir() for n in self.HOME_VARS if n != "OPENCODE_DB"})
            seen["database folder"] = Path(env["OPENCODE_DB"]).parent.is_dir()
            return done(fixture("text-only"))

        self.run_arm(RecordingSpawn(_look))
        self.assertEqual(set(seen.values()), {True}, seen)

    def test_every_call_gets_a_home_of_its_own(self):
        self._env()
        first = self.home
        self._env()
        self.assertNotEqual(first, self.home)

    def test_no_configuration_of_the_host_reaches_the_process(self):
        planted = {
            "OPENCODE_CONFIG": "C:/x/opencode.json",
            "OPENCODE_PERMISSION": '{"*": "allow"}',
            "opencode_lower": "x",
            "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
            "XDG_RUNTIME_DIR": "C:/x",
            "CLAUDE_PROJECT_DIR": "C:/x",
            "CLAUDE_CONFIG_DIR": "C:/x",
            "Claude_Mixed": "x",
        }
        self.patch_env(**planted)
        env = self._env()
        self.assertEqual({n for n in planted if n in env or n.upper() in env}, set())
        ours = {n for n in env if n.upper().startswith(("OPENCODE_", "XDG_", "CLAUDE_"))}
        named = {n for n in self.HOME_VARS if n.startswith(("OPENCODE_", "XDG_"))}
        self.assertEqual(ours, named | set(self.SWITCHES) | {"OPENCODE_CONFIG_CONTENT"})
        self.assertEqual([env[name] for name in self.SWITCHES], ["1", "1", "1"])

    # What of the host a process gets, by name: nothing else, whatever it is called.
    ALLOWED = (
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
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
    )

    def test_each_variable_of_the_list_reaches_the_process(self):
        folders = {"TMPDIR", "TEMP", "TMP", "PROGRAMDATA"}
        planted = {name: f"value-of-{name}" for name in self.ALLOWED if name not in folders}
        self.patch_env(**planted)
        env = self._env()
        self.assertEqual({name: env.get(name) for name in planted}, planted)
        self.assertEqual({name: env.get(name) for name in folders}, self._host(*folders))

    def _host(self, *names: str) -> dict[str, str]:
        return {name: os.environ[name] for name in names}

    @unittest.skipIf(os.name == "nt", "the names of a POSIX login")
    def test_the_names_of_a_posix_login_reach_the_process(self):
        planted = {"USER": "u", "SHELL": "/bin/x", "TERM": "dumb"}
        self.patch_env(**planted)
        env = self._env()
        self.assertEqual({name: env.get(name) for name in planted}, planted)

    def test_no_other_variable_of_the_host_reaches_the_process(self):
        planted = {
            "DATABASE_URL": "postgres://user:s1@db/x",
            "PGPASSWORD": "s2",
            "SENTRY_DSN": "https://s3@sentry.example/1",
            "AWS_ACCESS_KEY_ID": "s4",
            "AWS_PROFILE": "s5",
            "GOOGLE_APPLICATION_CREDENTIALS": "s6",
            "OPENAI_APIKEY": "s7",
            "OTHER_API_KEY": "s8",
            "client_secret": "s9",
            "GITHUB_ACTOR": "s10",
            "ANTHROPIC_API_KEY": "s11",
            "SSH_AUTH_SOCK": "s12",
            "PYTHONPATH": "s13",
            "NODE_OPTIONS": "s14",
            "PWD": "s15",
            "OLDPWD": "s16",
            "FATHOM_HOME": "s17",
            "FATHOM_STREAM_TAG": "s18",
            "LCX": "s19",
            "PATHS": "s20",
        }
        self.patch_env(**planted)
        env = self._env()
        self.assertEqual({n for n in planted if n in env or n.upper() in env}, set())
        self.assertEqual({v for v in env.values() if v in planted.values()}, set())
        # And as a whole: every name is the runner's, the provider's or one of the list.
        ours = {*self.HOME_VARS, *self.SWITCHES, "OPENCODE_CONFIG_CONTENT", "STUB_API_KEY"}
        ours |= {"NO_PROXY", "USER", "SHELL", "TERM", *self.ALLOWED}
        rest = {n for n in map(str.upper, env) if n not in ours and not n.startswith("LC_")}
        self.assertEqual(rest, set())

    def test_a_variable_a_provider_declares_reaches_the_process(self):
        self.patch_env(ANTHROPIC_API_KEY="k1", MY_DSN="k2")
        self.write_providers({"stub": provider(env=["ANTHROPIC_API_KEY", "MY_DSN"])})
        env = self._env()
        self.assertEqual((env["ANTHROPIC_API_KEY"], env["MY_DSN"]), ("k1", "k2"))
        self.assertNotIn("STUB_API_KEY", env)

    def test_the_data_root_is_withheld_from_what_does_reach_it(self):
        data_root = self.root / "data-root"
        inside, outside = str(data_root / ".venv" / "bin"), str(self.root / "bin")
        self.patch_env(PATH=os.pathsep.join((inside, outside)), LOCALAPPDATA=str(data_root / "x"))
        with hidden_from_children(data_root):
            env = self._env()
        self.assertEqual(env["PATH"], outside)
        self.assertNotIn("LOCALAPPDATA", env)

    def test_the_arms_own_variables_come_last(self):
        self.patch_env(LANG="host", TZ="z", UNLISTED="host")
        variables = (
            ("LANG", "arm"),
            ("WHERE", "${workspace}"),
            ("JOINED", "${TZ}-x"),
            ("FORWARDED", "${UNLISTED}"),
        )
        env = self._env(arm(env=EnvConfig(vars=variables)))
        self.assertEqual((env["LANG"], env["JOINED"]), ("arm", "z-x"))
        self.assertEqual(env["WHERE"], str(self.workspace))
        # An arm declares a value; it does not forward a variable the host keeps to itself.
        self.assertEqual(env["FORWARDED"], "")

    def test_the_temporary_folder_is_inherited_and_holds_the_private_home(self):
        folders = {name: self.root / f"{name}-folder" for name in ("TMPDIR", "TEMP", "TMP")}
        for folder in folders.values():
            folder.mkdir()
        self.patch_env(**{name: str(folder) for name, folder in folders.items()})
        env = self._env()
        self.assertEqual({n: env[n] for n in folders}, {n: str(f) for n, f in folders.items()})
        self.assertEqual(self.home.parent.resolve(), folders["TMPDIR"])

    def test_a_host_proxy_never_carries_a_loopback_request(self):
        proxies = dict.fromkeys(
            ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"), "http://proxy.example:1"
        )
        self.patch_env(**proxies, NO_PROXY="intranet.example")
        env = self._env()
        self.assertEqual({name: env[name] for name in proxies}, proxies)
        exceptions = {value for name, value in env.items() if name.upper() == "NO_PROXY"}
        self.assertEqual(exceptions, {"intranet.example,127.0.0.1,localhost,::1"})

    def test_the_exception_is_there_on_a_host_without_a_list(self):
        for name in [n for n in os.environ if n.upper() == "NO_PROXY"]:
            os.environ.pop(name)
        self.assertEqual(self._env()["NO_PROXY"], "127.0.0.1,localhost,::1")

    def test_the_applications_folders_are_left_as_they_are(self):
        self.patch_env(APPDATA="C:/a", LOCALAPPDATA="C:/b")
        env = self._env()
        self.assertEqual((env["APPDATA"], env["LOCALAPPDATA"]), ("C:/a", "C:/b"))


class TestProxyException(unittest.TestCase):
    """The rule for both systems: Windows has one variable, the others may have two."""

    LOOPBACK = "127.0.0.1,localhost,::1"

    def test_the_hosts_list_is_kept_whichever_spelling_it_came_in(self):
        cases = {
            "no list": ({}, self.LOOPBACK),
            "upper case": ({"NO_PROXY": "a.example"}, f"a.example,{self.LOOPBACK}"),
            "lower case": ({"no_proxy": "a.example"}, f"a.example,{self.LOOPBACK}"),
            "both, different": (
                {"no_proxy": "b.example", "NO_PROXY": "a.example"},
                f"b.example,a.example,{self.LOOPBACK}",
            ),
            "both, the same": (
                {"NO_PROXY": "a.example", "no_proxy": "a.example"},
                f"a.example,{self.LOOPBACK}",
            ),
            "part of it already there": (
                {"NO_PROXY": " localhost , a.example,,a.example"},
                "localhost,a.example,127.0.0.1,::1",
            ),
            "an empty list": ({"NO_PROXY": ""}, self.LOOPBACK),
        }
        for name, (host, expected) in cases.items():
            for one_name in (True, False):
                with self.subTest(host=name, one_name=one_name):
                    env = opencode_cli._except_loopback({"PATH": "x", **host}, one_name=one_name)
                    names = {"NO_PROXY"} if one_name else {"NO_PROXY", "no_proxy"}
                    self.assertEqual(env, {"PATH": "x", **dict.fromkeys(names, expected)})


# ---------------------------------------------------------------------------
# Configuration from outside
# ---------------------------------------------------------------------------


class TestOutsideConfiguration(OpencodeCase):
    @contextlib.contextmanager
    def _planted(self, path: Path):
        path.mkdir() if path.name.startswith(".") else path.write_text("{}", encoding="utf-8")
        try:
            yield
        finally:
            path.rmdir() if path.is_dir() else path.unlink()

    def test_it_is_refused_in_the_workspace_and_in_every_folder_above(self):
        above = (self.workspace.parent, self.workspace.parent.parent, self.root)
        for folder in (self.workspace, *above):
            for name in ("opencode.json", "opencode.jsonc", ".opencode", ".agents"):
                path = folder / name
                with self.subTest(planted=path.relative_to(self.root)), self._planted(path):
                    spawn = RecordingSpawn()
                    record = self.run_arm(spawn)
                    self.assertEqual(spawn.calls, [])
                    self.assertIs(record.status, ExitStatus.INFRASTRUCTURE)
                    self.assertIn(str(path), record.result_text)
                    # The pre-flight has no workspace yet, only the folder they are staged in.
                    problems = opencode_preflight([arm()])
                    self.assertEqual(len(problems), int(folder in above), problems)
                    self.assertIn(str(path), "".join(problems) or str(path))

    def test_the_folder_the_machine_keeps_it_in_is_refused_too(self):
        path = self.machine / "opencode"
        path.mkdir()
        self.assert_refused(str(path))
        (problem,) = opencode_preflight([arm()])
        self.assertIn(str(path), problem)

    def test_an_arm_cannot_point_the_machine_folder_somewhere_else(self):
        (self.workspace / "own" / "opencode").mkdir(parents=True)
        for name in ("PROGRAMDATA", "ProgramData"):
            with self.subTest(name=name):
                variables = ((name, "${workspace}/own"),)
                self.assert_refused("opencode", scenario=arm(env=EnvConfig(vars=variables)))

    def test_it_is_looked_for_before_every_attempt(self):
        def _plant(_env):
            (self.workspace / "opencode.json").write_text("{}", encoding="utf-8")
            return done(error_stream(status=503), 1)

        spawn = RecordingSpawn(_plant, done(fixture("text-only")))
        record = self.run_arm(spawn)
        self.assertEqual(len(spawn.calls), 1)
        self.assertIs(record.status, ExitStatus.INFRASTRUCTURE)
        self.assertIn("opencode.json", record.result_text)

    def test_the_project_configuration_switch_is_not_used(self):
        # It would also take away the workspace's own AGENTS.md, which an arm is given.
        (self.workspace / "AGENTS.md").write_text("x", encoding="utf-8")
        spawn = RecordingSpawn()
        self.assertIs(self.run_arm(spawn).status, ExitStatus.OK)
        self.assertNotIn("OPENCODE_DISABLE_PROJECT_CONFIG", spawn.calls[0]["env"])


class TestFoldersSearched(unittest.TestCase):
    """Without the limit the other tests set."""

    def test_the_search_goes_up_to_the_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve() / "a"
            folder.mkdir()
            found = opencode_cli._folders_from(folder)
        self.assertEqual(found[0], folder)
        self.assertLessEqual({folder, *folder.parents}, set(found))
        self.assertIn(Path(folder.anchor), found)

    def test_a_link_is_followed_and_its_own_folders_are_searched_too(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            real, link = root / "real" / "workspace", root / "links" / "workspace"
            real.mkdir(parents=True)
            link.parent.mkdir()
            link_folder(link, real)
            self.assertLessEqual(
                {root / "real", root / "links"}, set(opencode_cli._folders_from(link))
            )

    @unittest.skipUnless(os.name == "nt", "the Windows folder")
    def test_the_machine_folder_has_a_fixed_place_when_the_variable_is_not_set(self):
        self.assertEqual(opencode_cli._machine_folders({}), [Path("C:/ProgramData/opencode")])


# ---------------------------------------------------------------------------
# Outcomes
# ---------------------------------------------------------------------------


class TestOutcomes(OpencodeCase):
    def test_a_text_answer(self):
        record = self.run_arm(RecordingSpawn(done(fixture("text-only"))))
        self.assertIs(record.status, ExitStatus.OK)
        self.assertEqual(record.result_text, "done")
        self.assertEqual((record.tokens_in, record.tokens_out, record.tokens_cache), (1, 1, 0))
        self.assertEqual(record.num_turns, 1)
        self.assertEqual(
            record.usage,
            {
                "input_tokens": 1,
                "output_tokens": 1,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
                "reasoning_tokens": 0,
                "usage_source": "stream",
            },
        )

    def test_tokens_and_cost_are_summed_over_the_steps(self):
        record = self.run_arm(RecordingSpawn(done(fixture("multi-step"))))
        self.assertIs(record.status, ExitStatus.OK)
        self.assertEqual((record.tokens_in, record.tokens_out, record.num_turns), (3, 3, 3))
        self.assertAlmostEqual(record.cost_usd_est, 5.4e-05)
        self.assertEqual(record.cost_source, "configured")

    def test_where_a_cost_came_from(self):
        cases = {
            "a price was declared": (step_stream("a", cost=0.5), 0.5, "configured", 0),
            "tokens without a price": (step_stream("a"), 0.0, "none", 1),
            # No database was read here, so nobody knows that nothing was consumed.
            "no tokens in the stream": (step_stream("a", tokens=0), 0.0, "none", 1),
            "a negative cost": (step_stream("a", cost=-1), 0.0, "none", 1),
        }
        for name, (stdout, usd, source, warned) in cases.items():
            with self.subTest(case=name), warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                runner = OpencodeCliRunner(
                    allowed_tools=["read"], spawn=RecordingSpawn(done(stdout))
                )
                record = runner.execute("x", self.workspace, arm())
                self.assertEqual((record.cost_usd_est, record.cost_source), (usd, source))
                self.assertEqual(len([w for w in caught if "no cost" in str(w.message)]), warned)

    def _call_with(self, *results) -> tuple[ExitStatus, int, str]:
        spawn = RecordingSpawn(*results)
        record = self.run_arm(spawn)
        return record.status, len(spawn.calls), record.result_text

    def test_a_404_is_infrastructure_and_is_not_retried(self):
        status, spawns, text = self._call_with(done(fixture("error-404"), 1))
        self.assertEqual((status, spawns), (ExitStatus.INFRASTRUCTURE, 1))
        self.assertIn("stub: no such path", text)

    def test_failures_that_no_retry_can_clear_are_infrastructure(self):
        cases = {
            "no route, or an unknown model": {"type": "provider.no-route"},
            "a server that does not answer": {"type": "provider.transport"},
            "status 401": {"status": 401},
            "status 403": {"status": 403},
            "an authentication type": {"type": "provider.auth"},
            "a usage limit": {"message": "You have hit your usage limit", "status": 429},
            "a quota type": {"type": "provider.quota"},
            "a budget type": {"type": "provider.budget-limit"},
        }
        for name, error in cases.items():
            for code in (0, 1):
                with self.subTest(case=name, exit=code):
                    status, spawns, _ = self._call_with(done(error_stream(**error), code))
                    self.assertEqual((status, spawns), (ExitStatus.INFRASTRUCTURE, 1))

    def test_a_usage_limit_on_standard_error_is_infrastructure(self):
        status, spawns, _ = self._call_with(done("", 1, "quota exceeded"))
        self.assertEqual((status, spawns), (ExitStatus.INFRASTRUCTURE, 1))

    def test_what_the_agent_says_about_a_limit_is_not_a_limit(self):
        said = step_stream("the test for quota exceeded and unauthorized fails", reason="length")
        self.assertEqual(self._call_with(done(said, 0))[0], ExitStatus.ERROR)
        self.assertEqual(
            self._call_with(done(step_stream("usage limit reached")))[0], ExitStatus.OK
        )

    def test_a_429_then_a_success(self):
        spawn = RecordingSpawn(
            done(error_stream("Rate limit reached for the model", status=429), 1),
            done(fixture("text-only")),
        )
        record = self.run_arm(spawn)
        self.assertIs(record.status, ExitStatus.OK)
        self.assertEqual(len(spawn.calls), 2)
        self.assertEqual(spawn.calls[0]["home"], spawn.calls[1]["home"])
        self.assertEqual(len(self.sleeps), 1)
        self.assertTrue(10 <= self.sleeps[0] <= 15, self.sleeps)

    def test_a_failure_a_retry_may_clear_is_tried_three_times(self):
        cases = {
            "status 429": done(error_stream(status=429), 1),
            "a rate limit without a status": done(error_stream(type="provider.rate-limit"), 1),
            "status 500": done(error_stream(status=500), 1),
            "status 529": done(error_stream(status=529), 1),
            "standard error": done("", 1, "ECONNRESET"),
        }
        for name, result in cases.items():
            with self.subTest(case=name):
                self.assertEqual(self._call_with(result)[:2], (ExitStatus.ERROR, 3))
                self.assertEqual(len(self.sleeps), 2)
                self.assertTrue(20 <= self.sleeps[1] <= 25, self.sleeps)

    def test_any_other_failure_is_an_error_and_is_not_retried(self):
        cases = {
            "a non-zero exit": done(fixture("text-only"), 1),
            "a last step that called a tool": done(step_stream("a", reason="tool-calls")),
            "a last step cut off": done(fixture("truncated")),
            "no output": done(""),
            "status 400": done(error_stream(status=400), 1),
            "an error without a type": done(error_stream(type=None), 1),
        }
        for name, result in cases.items():
            with self.subTest(case=name):
                self.assertEqual(self._call_with(result)[:2], (ExitStatus.ERROR, 1))

    def test_an_error_after_a_text_is_shown_with_it(self):
        stdout = step_stream("half an answer", reason="x", error=error_stream("it broke"))
        text = self._call_with(done(stdout, 1))[2]
        self.assertIn("half an answer", text)
        self.assertIn("it broke", text)

    def test_what_the_failed_attempts_consumed_is_counted(self):
        failed = step_stream("a", cost=0.25, tokens=7, error=error_stream(status=503))
        spawn = RecordingSpawn(done(failed, 1), done(step_stream("b", cost=0.5, tokens=2)))
        record = self.run_arm(spawn)
        self.assertEqual((record.tokens_in, record.cost_usd_est), (9, 0.75))
        # Turns and text are the last attempt's: it is the one that answered.
        self.assertEqual((record.num_turns, record.result_text), (1, "b"))

    def test_a_timeout_keeps_what_streamed(self):
        limits = LimitsOverride(trial_timeout_s=7)
        for partial in (fixture("killed"), fixture("killed").encode()):
            with self.subTest(kind=type(partial).__name__):
                expired = subprocess.TimeoutExpired(["oc"], 7, output=partial)
                spawn = RecordingSpawn(expired)
                record = self.run_arm(spawn, arm(limits=limits))
                self.assertIs(record.status, ExitStatus.TIMEOUT)
                self.assertEqual(len(spawn.calls), 1)
                self.assertEqual(record.duration_s, 7.0)
                self.assertEqual((record.tokens_in, record.tokens_out), (1, 1))
                self.assertAlmostEqual(record.cost_usd_est, 1.8e-05)
                self.assertTrue(record.result_text.endswith("[TIMEOUT after 7s]"))

    def test_a_timeout_before_any_output(self):
        record = self.run_arm(RecordingSpawn(subprocess.TimeoutExpired(["oc"], 7)))
        self.assertEqual((record.status, record.tokens_in), (ExitStatus.TIMEOUT, 0))

    def test_the_duration_runs_from_the_first_spawn_to_the_return(self):
        ticks = iter([100.0, 112.5])
        record = self.run_arm(RecordingSpawn(), clock=lambda: next(ticks))
        self.assertEqual(record.duration_s, 12.5)

    def test_it_is_a_runner(self):
        self.assertIsInstance(OpencodeCliRunner(), Runner)


class TestCleanup(OpencodeCase):
    def test_nothing_is_left_after_a_call(self):
        self.run_arm(RecordingSpawn())
        self.assertEqual(self.left_behind(), [])

    def test_nothing_is_left_after_an_exception(self):
        for exc in (RuntimeError("boom"), KeyboardInterrupt()):
            with self.subTest(exc=type(exc).__name__):
                spawn = RecordingSpawn(exc)
                with self.assertRaises(type(exc)):
                    self.run_arm(spawn)
                self.assertEqual(len(spawn.calls), 1)
                self.assertEqual(self.left_behind(), [])

    def test_a_read_only_file_does_not_keep_the_home(self):
        # git writes its objects read-only, and opencode keeps a git store in the home.
        def _write(env):
            path = Path(env["XDG_DATA_HOME"]) / "store" / "object"
            path.parent.mkdir()
            path.write_bytes(b"x")
            path.chmod(stat.S_IREAD)
            return done(fixture("text-only"))

        self.run_arm(RecordingSpawn(_write))
        self.assertEqual(self.left_behind(), [])

    def test_a_link_an_arm_leaves_is_removed_and_not_followed(self):
        outside = Outside(self.root / "outside")

        def _link(env):
            link_folder(Path(env["HOME"]) / "link", outside.folder)
            return done(fixture("text-only"))

        self.run_arm(RecordingSpawn(_link))
        self.assertEqual(self.left_behind(), [])
        outside.assert_unchanged(self)

    def test_a_link_in_place_of_the_home_itself_is_removed_and_not_followed(self):
        outside = Outside(self.root / "outside")

        def _replace(env):
            home = Path(env["HOME"]).parent
            opencode_cli._remove_tree(home)
            link_folder(home, outside.folder)
            return done(fixture("text-only"))

        record = self.run_arm(RecordingSpawn(_replace))
        self.assertIs(record.status, ExitStatus.OK, record.result_text)
        self.assertEqual(self.left_behind(), [])
        outside.assert_unchanged(self)

    def _run_recording_warnings(self, spawn) -> list[str]:
        """One call, and the warnings it gave, which ``run_arm`` keeps quiet."""
        runner = OpencodeCliRunner(allowed_tools=("read", "edit"), spawn=spawn)
        with (
            mock.patch.object(opencode_cli.time, "sleep"),
            warnings.catch_warnings(record=True) as caught,
        ):
            warnings.simplefilter("always")
            record = runner.execute("do it", self.workspace, arm())
        self.assertIs(record.status, ExitStatus.OK, record.result_text)
        return [str(warning.message) for warning in caught]

    def test_a_home_that_is_removed_brings_no_warning(self):
        said = self._run_recording_warnings(RecordingSpawn())
        self.assertEqual([text for text in said if "private home" in text], [])

    @unittest.skipUnless(os.name == "nt", "elsewhere a name is removed without the file's mark")
    def test_a_home_that_cannot_be_removed_stays_and_is_named_in_one_warning(self):
        # A read-only file with a second name outside shares its mark with it. The mark is left
        # alone, since taking it off would change the outside file, and so the home stays.
        kept = self.root / "kept"
        kept.write_bytes(b"outside")
        kept.chmod(stat.S_IREAD)
        before = (kept.stat().st_mode, kept.stat().st_file_attributes)
        homes: list[Path] = []

        def _share(env):
            homes.append(Path(env["HOME"]).parent)
            os.link(kept, homes[0] / "shared")
            return done(fixture("text-only"))

        said = self._run_recording_warnings(RecordingSpawn(_share))
        after = (kept.stat().st_mode, kept.stat().st_file_attributes)
        self.assertEqual((after, kept.read_bytes()), (before, b"outside"))
        self.assertEqual(self.left_behind(), [homes[0].name])
        named = [text for text in said if str(homes[0]) in text]
        self.assertEqual(len(named), 1, said)
        self.assertIn("could not be removed", named[0])
        kept.chmod(stat.S_IRWXU)


class Outside:
    """A folder outside the private home, with a read-only file and a read-only folder, and a
    read-only file in each folder of *also*."""

    def __init__(self, folder: Path, *also: str) -> None:
        self.folder = folder
        (folder / "sub").mkdir(parents=True)
        for name in also:
            (folder / name).mkdir(parents=True)
        for path in (folder / name / "kept" for name in ("", "sub", *also)):
            path.write_bytes(b"outside")
            path.chmod(stat.S_IREAD)
        (folder / "sub").chmod(stat.S_IREAD | stat.S_IEXEC)
        self.before = self._state()

    def _state(self) -> dict[str, tuple[int, int, bytes]]:
        """Every name, with its mode, its attributes on Windows, and its content."""
        paths = (self.folder, *sorted(self.folder.rglob("*")))
        return {
            str(p): (
                p.stat().st_mode,
                getattr(p.stat(), "st_file_attributes", 0),
                p.read_bytes() if p.is_file() else b"",
            )
            for p in paths
        }

    def assert_unchanged(self, case: unittest.TestCase) -> None:
        case.assertEqual(self._state(), self.before)
        # So that the test's own folder can be removed.
        for path in (self.folder / "sub", *self.folder.rglob("kept")):
            path.chmod(stat.S_IRWXU)


class TestRemoval(unittest.TestCase):
    """The one function that removes a private home, or a part of it between attempts."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()

    def _remove(self, path: Path | None = None) -> None:
        opencode_cli._remove_tree(path or self.home)

    def test_a_link_to_a_folder_is_removed_and_not_followed(self):
        outside = Outside(self.root / "outside")
        link_folder(self.home / "link", outside.folder)
        (self.home / "sub").mkdir()
        link_folder(self.home / "sub" / "link", outside.folder / "sub")
        self._remove()
        self.assertFalse(self.home.exists())
        outside.assert_unchanged(self)

    def test_a_link_that_cannot_be_removed_at_first_is_not_followed_either(self):
        # In a read-only folder, where a POSIX system refuses the removal once: what is then made
        # writable is the folder, and never the link, which would change what it points to.
        outside = Outside(self.root / "outside")
        folder = self.home / "folder"
        folder.mkdir()
        link_folder(folder / "link", outside.folder / "sub")
        folder.chmod(stat.S_IREAD | stat.S_IEXEC)
        self._remove()
        self.assertFalse(self.home.exists())
        outside.assert_unchanged(self)

    def test_a_symbolic_link_is_removed_and_not_followed(self):
        outside = Outside(self.root / "outside")
        try:
            (self.home / "file").symlink_to(outside.folder / "kept")
            (self.home / "folder").symlink_to(outside.folder, target_is_directory=True)
        except OSError:
            outside.assert_unchanged(self)
            self.skipTest("this account cannot make a symbolic link")
        self._remove()
        self.assertFalse(self.home.exists())
        outside.assert_unchanged(self)

    def test_a_link_in_place_of_the_folder_itself_is_removed_and_not_followed(self):
        outside = Outside(self.root / "outside")
        link = self.root / "replaced"
        link_folder(link, outside.folder)
        self._remove(link)
        self.assertFalse(os.path.lexists(link))
        outside.assert_unchanged(self)

    def test_read_only_files_and_folders_are_removed(self):
        folder = self.home / "a" / "b" / "c"
        folder.mkdir(parents=True)
        for place in (self.home, folder):
            (place / "object").write_bytes(b"x")
            (place / "object").chmod(stat.S_IREAD)
        for place in (folder, folder.parent, folder.parent.parent):
            place.chmod(stat.S_IREAD | stat.S_IEXEC)
        self._remove()
        self.assertFalse(self.home.exists())

    def test_a_file_that_shares_its_content_with_one_outside_does_not_change_it(self):
        kept = self.root / "kept"
        kept.write_bytes(b"outside")
        kept.chmod(stat.S_IREAD)
        os.link(kept, self.home / "shared")
        before = kept.stat().st_mode
        with mock.patch.object(opencode_cli.time, "sleep"):
            self._remove()
        self.assertEqual((kept.stat().st_mode, kept.read_bytes()), (before, b"outside"))
        kept.chmod(stat.S_IRWXU)

    def test_a_removal_that_works_waits_for_nothing(self):
        (self.home / "a").mkdir()
        with mock.patch.object(opencode_cli.time, "sleep", side_effect=AssertionError("waited")):
            self._remove()
        self.assertFalse(self.home.exists())

    def test_a_locked_file_is_waited_for(self):
        real, waits = shutil.rmtree, []

        def _locked(path, *, onexc):
            if len(waits) < 2:
                onexc(os.unlink, os.path.join(path, "locked"), PermissionError("in use"))
            else:
                real(path, onexc=onexc)

        (self.home / "locked").write_bytes(b"x")
        with (
            mock.patch.object(opencode_cli.shutil, "rmtree", _locked),
            mock.patch.object(opencode_cli.time, "sleep", waits.append),
        ):
            self._remove()
        self.assertEqual(len(waits), 2)
        self.assertFalse(self.home.exists())

    def test_a_file_is_removed_and_what_is_not_there_is_no_error(self):
        file = self.root / "file"
        file.write_bytes(b"x")
        file.chmod(stat.S_IREAD)
        self._remove(file)
        self._remove(file)
        self.assertFalse(file.exists())


class TestBetweenAttempts(OpencodeCase):
    """An attempt that failed leaves the next one nothing opencode reads, but its database."""

    READ = ("profile", "opencode-config", "xdg/config", "xdg/state", "xdg/cache", "xdg/data")

    def _second_home(self, leave) -> dict[str, str]:
        """The home as the second attempt finds it, after *leave* ran in the first."""
        found: dict[str, str] = {}

        def _first(env):
            leave(Path(env["OPENCODE_CONFIG_DIR"]).parent)
            return done(error_stream(status=503), 1)

        def _second(env):
            home = Path(env["OPENCODE_CONFIG_DIR"]).parent
            for path in home.rglob("*"):
                content = path.read_text("utf-8") if path.is_file() else "folder"
                found[path.relative_to(home).as_posix()] = content
            return done(fixture("text-only"))

        record = self.run_arm(RecordingSpawn(_first, _second))
        self.assertIs(record.status, ExitStatus.OK, record.result_text)
        self.assertEqual(self.left_behind(), [])
        return found

    def test_only_the_database_is_left(self):
        databases = [f"xdg/data/opencode.db{end}" for end in ("", "-wal", "-shm")]
        planted = [f"{folder}/{name}" for folder in self.READ for name in ("left", "opencode/left")]
        planted += ["opencode-config/opencode.jsonc", "opencode-config/agents/worker.md"]

        def _leave(home: Path) -> None:
            for name in (*planted, *databases):
                (home / name).parent.mkdir(parents=True, exist_ok=True)
                (home / name).write_text("first attempt", encoding="utf-8")
                (home / name).chmod(stat.S_IREAD if name in planted else stat.S_IRWXU)

        found = self._second_home(_leave)
        files = {name for name, content in found.items() if content != "folder"}
        self.assertEqual(files, {"opencode-config/opencode.json", *databases})
        self.assertEqual({found[name] for name in databases}, {"first attempt"})
        self.assertLessEqual(set(self.READ), set(found))
        self.assertEqual(
            json.loads(found["opencode-config/opencode.json"]),
            {"update": "disable", "providers": {"stub": provider()}},
        )

    def test_a_link_in_place_of_a_folder_is_replaced_and_not_followed(self):
        for name in ("profile", "opencode-config", "xdg", "xdg/data", "xdg/cache"):
            with self.subTest(replaced=name):
                outside = self.root / f"outside-{name.replace('/', '-')}"
                for inside in ("config", "data", "state", "cache"):
                    (outside / inside).mkdir(parents=True)
                    (outside / inside / "kept").write_text("outside", encoding="utf-8")
                before = sorted(p.relative_to(outside).as_posix() for p in outside.rglob("*"))

                def _leave(home: Path, name=name, outside=outside) -> None:
                    opencode_cli._remove_tree(home / name)
                    link_folder(home / name, outside)

                found = self._second_home(_leave)
                self.assertEqual([n for n in found if n.endswith("kept")], [])
                after = sorted(p.relative_to(outside).as_posix() for p in outside.rglob("*"))
                self.assertEqual(after, before)

    def _a_link_for_the_home_stops_the_call(self, link) -> None:
        """The first attempt puts a link where the home was, made by *link*, and fails."""
        outside = Outside(self.root / "outside-home", *self.READ, "context")

        def _replace(env):
            home = Path(env["OPENCODE_CONFIG_DIR"]).parent
            opencode_cli._remove_tree(home)
            link(home, outside.folder)
            return done(error_stream(status=503), 1)

        spawn = RecordingSpawn(_replace, done(fixture("text-only")))
        record = self.run_arm(spawn)
        self.assertEqual(len(spawn.calls), 1, record.result_text)
        self.assertIs(record.status, ExitStatus.INFRASTRUCTURE, record.result_text)
        self.assertIn("was replaced by a link", record.result_text)
        self.assertEqual(self.left_behind(), [])
        outside.assert_unchanged(self)

    def test_a_link_in_place_of_the_home_itself_stops_the_call(self):
        # A junction on Windows.
        self._a_link_for_the_home_stops_the_call(link_folder)

    def test_a_symbolic_link_in_place_of_the_home_itself_stops_the_call(self):
        try:
            (self.root / "probe").symlink_to(self.machine, target_is_directory=True)
        except OSError:
            self.skipTest("this account cannot make a symbolic link")
        self._a_link_for_the_home_stops_the_call(
            lambda home, target: home.symlink_to(target, target_is_directory=True)
        )

    def test_a_database_that_is_a_link_is_not_kept(self):
        outside = self.root / "outside"
        outside.mkdir()

        def _leave(home: Path) -> None:
            link_folder(home / "xdg" / "data" / "opencode.db", outside)

        self.assertNotIn("xdg/data/opencode.db", self._second_home(_leave))
        self.assertTrue(outside.is_dir())

    def test_what_cannot_be_cleared_stops_the_call(self):
        real = opencode_cli._remove_tree

        def _stuck(path):
            if Path(path).name != "stuck":
                real(path)

        def _leave(env):
            (Path(env["XDG_DATA_HOME"]) / "stuck").mkdir()
            return done(error_stream(status=503), 1)

        spawn = RecordingSpawn(_leave, done(fixture("text-only")))
        with mock.patch.object(opencode_cli, "_remove_tree", _stuck):
            record = self.run_arm(spawn)
        self.assertEqual(len(spawn.calls), 1)
        self.assertIs(record.status, ExitStatus.INFRASTRUCTURE)
        self.assertIn("stuck", record.result_text)


class TestStreamCopy(OpencodeCase):
    def test_each_attempts_stream_is_kept_when_a_folder_is_named(self):
        streams = self.root / "streams"
        self.patch_env(FATHOM_STREAM_DIR=str(streams), FATHOM_STREAM_TAG="bank/t1 r0")
        failed, answered = error_stream(status=503), fixture("text-only")
        self.run_arm(RecordingSpawn(done(failed, 1), done(answered)), wall_clock=lambda: 12.5)
        kept = {p.name: p.read_bytes().decode() for p in streams.iterdir()}
        self.assertEqual(
            kept,
            {
                "bank_t1_r0--a1--12500.ndjson": failed,
                "bank_t1_r0--a2--12500.ndjson": answered,
            },
        )

    def test_a_folder_that_cannot_be_written_does_not_touch_the_call(self):
        blocked = self.root / "blocked"
        blocked.write_text("a file", encoding="utf-8")
        self.patch_env(FATHOM_STREAM_DIR=str(blocked))
        self.assertIs(self.run_arm(RecordingSpawn()).status, ExitStatus.OK)


# ---------------------------------------------------------------------------
# A real process, played by a Python script
# ---------------------------------------------------------------------------

FAKE_OPENCODE = """\
import json, os, pathlib, sys
if sys.argv[1:] == ["--version"]:
    print("opencode v2.2.5")
    sys.exit()
here = pathlib.Path.cwd()
(here / "seen-input").write_bytes(sys.stdin.buffer.read())
content = json.loads(os.environ["OPENCODE_CONFIG_CONTENT"])
proxies = {k: v for k, v in os.environ.items() if k.upper().endswith("_PROXY")}
seen = {"argv": sys.argv, "names": sorted(os.environ), "content": content, "proxies": proxies}
(here / "seen.json").write_text(json.dumps(seen), encoding="utf-8")
sys.stdout.buffer.write((here / "replay").read_bytes())
"""

# Says what it has to say, then starts the child the test holds and stays as long as it does.
FAKE_THAT_STAYS = """\
import json, os, pathlib, subprocess, sys
here = pathlib.Path(__file__)
version = sys.argv[1:] == ["--version"]
if version and not here.with_name("version-hangs").exists():
    print("opencode v2.2.5")
    sys.exit()
if not version:
    sys.stdout.write(pathlib.Path("replay").read_text(encoding="utf-8"))
    sys.stdout.flush()
here.with_name("pid").write_text(str(os.getpid()))
subprocess.Popen(json.loads(here.with_name("child.json").read_text())).wait()
"""


class TestRealProcess(OpencodeCase):
    """The runner's own process boundary, with the interpreter and a script as the executable."""

    def setUp(self) -> None:
        super().setUp()
        self.script = self.root / "fake" / "opencode.py"
        self.script.parent.mkdir()

    def _execute(self, script: str, replay: bytes, scenario=None, prompt="x", around=None):
        """One call of *scenario*; *around*, given the arguments of each process that is started,
        may give a context to run it in."""
        self.script.write_text(script, encoding="utf-8")
        (self.workspace / "replay").write_bytes(replay)
        scenario = scenario or arm()

        def _spawn(argv, **kw):
            self.assertEqual(argv[0], str(self.binary))
            command = [sys.executable, "-B", str(self.script), *argv[1:]]
            with (around and around(argv[1:])) or contextlib.nullcontext():
                return opencode_cli.opencode_spawn(command, **kw)

        return self.run_arm(_spawn, scenario, prompt=prompt)

    def test_it_is_the_boundary_a_runner_has_by_default(self):
        default = OpencodeCliRunner.__init__.__kwdefaults__["spawn"]
        self.assertIs(default, opencode_cli.opencode_spawn)

    def _execute_past_its_limit(self, ends: str, replay: bytes, scenario=None):
        """The record of a call whose process with the first argument *ends* stays until its time
        limit, reached once its child runs, and the limits it was given. Nothing of it is left."""
        child = HeldChild()
        self.addCleanup(child.close)
        self.script.with_name("child.json").write_text(json.dumps(child.argv), encoding="utf-8")
        limits: list[float | None] = []

        @contextlib.contextmanager
        def _around(arguments):
            if arguments[0] != ends:
                yield
                return
            with first_wait_ends(child, subprocess.TimeoutExpired) as asked:
                try:
                    yield
                finally:
                    limits.extend(asked)

        record = self._execute(FAKE_THAT_STAYS, replay, scenario, around=_around)
        self.assertTrue(child.stopped(), "the process's child outlived the call")
        self.assertFalse(pid_alive(int(self.script.with_name("pid").read_text())))
        self.assertEqual(self.left_behind(), [])
        return record, limits

    def test_a_version_that_never_comes_is_bounded_and_leaves_no_process(self):
        self.script.with_name("version-hangs").touch()
        record, limits = self._execute_past_its_limit("--version", b"")
        self.assertIs(record.status, ExitStatus.INFRASTRUCTURE)
        self.assertEqual(limits, [60])

    def test_the_process_gets_the_command_the_prompt_and_the_environment(self):
        self.patch_env(
            OPENCODE_CONFIG="C:/x/opencode.json",
            OPENCODE_PERMISSION='{"*": "allow"}',
            CLAUDE_PROJECT_DIR="C:/x",
            OTHER_API_KEY="x",
            HTTP_PROXY="http://proxy.example:1",
            NO_PROXY="intranet.example",
        )
        line = "a line, caf\u00e9 \u65e5\u672c\u8a9e \U0001f9ea \u2028 \r and \r\n and \n"
        prompt = (line * (100_000 // len(line) + 1))[:100_000]
        self.assertEqual(len(prompt), 100_000)
        replay = fixture("text-only").replace("\n", "\r\n").encode()
        scenario = arm(effort="low", tools=tools("read", "edit", no=("shell",)))
        record = self._execute(FAKE_OPENCODE, replay, scenario, prompt)
        self.assertIs(record.status, ExitStatus.OK, record.result_text)
        self.assertEqual((record.result_text, record.tokens_in), ("done", 1))

        self.assertEqual((self.workspace / "seen-input").read_bytes(), prompt.encode("utf-8"))
        seen = json.loads((self.workspace / "seen.json").read_text(encoding="utf-8"))
        command = build_opencode_command(binary="oc", model="stub/stub-model", effort="low")
        self.assertEqual(seen["argv"][1:], command[1:])
        self.assertEqual(seen["content"]["permission"], READ_EDIT)
        self.assertEqual(seen["content"]["agent"]["worker"]["permission"], READ_EDIT)
        names = {name.upper() for name in seen["names"]}
        self.assertIn("STUB_API_KEY", names)
        self.assertEqual(
            names & {"OPENCODE_CONFIG", "OPENCODE_PERMISSION", "CLAUDE_PROJECT_DIR"}, set()
        )
        self.assertEqual({n for n in names if n.startswith("FATHOM_")}, set())
        self.assertNotIn("OTHER_API_KEY", names)
        self.assertEqual(seen["proxies"]["HTTP_PROXY"], "http://proxy.example:1")
        exceptions = {v for k, v in seen["proxies"].items() if k.upper() == "NO_PROXY"}
        self.assertEqual(exceptions, {"intranet.example,127.0.0.1,localhost,::1"})

    def test_a_timeout_stops_the_whole_process_tree(self):
        replay = fixture("killed").encode()
        scenario = arm(limits=LimitsOverride(trial_timeout_s=7))
        record, limits = self._execute_past_its_limit("run", replay, scenario)
        self.assertIs(record.status, ExitStatus.TIMEOUT)
        self.assertEqual((record.duration_s, record.tokens_in), (7.0, 1))
        self.assertEqual(limits, [7])


# ---------------------------------------------------------------------------
# The registry and the command line
# ---------------------------------------------------------------------------


class TestRegistered(OpencodeCase):
    def test_what_the_adapter_declares(self):
        spec = registry.ADAPTERS["opencode-cli"]
        self.assertEqual(spec.name, "opencode-cli")
        self.assertIs(spec.make_runner, make_opencode_runner)
        self.assertEqual(spec.supports, {"context", "env"})
        self.assertIs(spec.enforces_spawn_cap, False)
        self.assertIsNone(spec.default_spawn_cap_usd)
        self.assertIs(spec.needs_claude_seat, False)
        self.assertIs(spec.preflight, opencode_preflight)
        self.assertIsNone(spec.make_smoke_probes)
        self.assertEqual(spec.provider_rule, "loopback-only")

    def test_the_factory_gives_the_runner_the_arms_declarations(self):
        scenario = arm(
            tools=tools("read", no=("shell",)), context=ContextConfig(inject="C:/x/note.md")
        )
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            runner = make_opencode_runner(scenario, max_budget_usd=2.0, credential_store=object())
        self.assertEqual(runner.allowed_tools, ("read",))
        self.assertEqual(runner.disallowed_tools, ("shell",))
        self.assertEqual(runner.context_file, "C:/x/note.md")
        self.assertEqual(err.getvalue(), "")

    def test_an_arm_without_a_tool_is_warned_about(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            make_opencode_runner(arm(tools=tools()), max_budget_usd=None, credential_store=None)
        self.assertIn("'bare' has an empty tools.allowed list", err.getvalue())

    def test_a_good_setup_passes_the_preflight(self):
        self.assertEqual(opencode_preflight([arm(), arm(name="other", effort="low")]), [])


class TestCommandLine(OpencodeCase):
    """`fathom run` and `fathom verify-arming` over opencode arms; the boundary is a recorder."""

    def setUp(self) -> None:
        super().setUp()
        self.data = self.root / "data"
        task = self.data / "tasks" / "b" / "t1"
        task.mkdir(parents=True)
        (self.data / "scenarios").mkdir()
        (self.data / "scenarios" / "note.md").write_text("a note\n", encoding="utf-8")
        manifest = self.data / "scenarios" / "plugin" / ".claude-plugin" / "plugin.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text('{"name": "p", "version": "1.0.0"}', encoding="utf-8")
        (self.data / "fathom.toml").write_text("[data_root]\nschema = 1\n", encoding="utf-8")
        (task.parent / "bank.toml").write_text(
            'name = "b"\ndataset_version = "1"\nholdout = []\n', encoding="utf-8"
        )
        (task / "task.toml").write_text(
            'id = "t1"\ninstruction = "x"\n[limits]\ntrial_timeout_s = 30\n'
            '[verify]\nentry = "verify.py"\n',
            encoding="utf-8",
        )
        (task / "verify.py").write_text("print('{\"ok\": true}')", encoding="utf-8")
        self.spawn = RecordingSpawn(done(fixture("priced")))
        self.patch(
            mock.patch.dict(OpencodeCliRunner.__init__.__kwdefaults__, {"spawn": self.spawn})
        )
        # The Claude side, if anything reached for it.
        for target in (
            "fathom.smoke.read_credential_status",
            "fathom.credentials.CredentialStore",
            "fathom.adapters.claude_cli._subprocess_spawn",
        ):
            self.patch(mock.patch(target, side_effect=AssertionError(target)))

    def _arm(
        self, extra: str = "", *, model="stub/stub-model", effort="default", allowed=("read",)
    ):
        (self.data / "scenarios" / "bare.toml").write_text(
            f'name = "bare"\nadapter = "opencode-cli"\nmodel = "{model}"\n'
            f'strategy = "single-session"\neffort = "{effort}"\n'
            f'[tools]\nsource = "none"\nallowed = {json.dumps(list(allowed))}\n{extra}',
            encoding="utf-8",
        )

    def _call(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["--home", str(self.data), *argv])
        return code, out.getvalue(), err.getvalue()

    def _run(self, *flags: str) -> tuple[int, str, str]:
        flags = ("--repeats", "1", "--no-lock", "--skip-bank-validation", *flags)
        return self._call("run", "b", *flags)

    def test_an_arm_it_cannot_run_is_refused_at_plan_time(self):
        cases = {
            "an unknown tool": ({"allowed": ("Read",)}, "'Read'"),
            "a subagent": ({"allowed": ("read", "subagent")}, "'subagent'"),
            "write": ({"allowed": ("read", "write")}, "'write'"),
            "a specifier": ({"allowed": ("shell(git:*)",)}, "tool_specifiers"),
            "two efforts": ({"model": "stub/m#high", "effort": "low"}, "stub/m#high"),
            "plugins": ({"extra": '[plugins]\nmount = ["plugin"]\n'}, "plugins"),
            "settings": ({"extra": '[settings]\ninject = "note.md"\n'}, "settings"),
        }
        for name, (fields, expected) in cases.items():
            self._arm(**fields)
            for command in (("run", "b", "--dry-run"), ("run", "b"), ("verify-arming",)):
                with self.subTest(arm=name, command=command):
                    code, out, err = self._call(*command)
                    self.assertEqual(code, 1, out + err)
                    self.assertIn("'bare'", err)
                    self.assertIn(expected, err)
                    self.assertNotIn("planned:", out)
                    self.assertEqual(self.spawn.calls, [])

    def test_what_the_preflight_finds_stops_the_run_before_planning(self):
        self._arm(model="opencode/any-model")
        code, out, err = self._run()
        self.assertEqual(code, 1, out + err)
        self.assertIn("'opencode'", err)
        self.assertNotIn("planned:", out)
        self._arm()
        self.write_providers({"stub": provider("https://api.example.com/v1")})
        code, out, err = self._run()
        self.assertEqual(code, 1, out + err)
        self.assertNotIn("planned:", out)
        self.assertEqual(self.spawn.calls, [])

    def test_a_trial_runs_and_is_recorded(self):
        self._arm()
        code, out, err = self._run()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(len(self.spawn.calls), 1)
        self.assertEqual(self.spawn.calls[0]["input"], "x")
        rows = (self.data / "ledger" / "b.jsonl").read_text(encoding="utf-8").splitlines()
        (run,) = [r for r in map(json.loads, rows) if r["kind"] == "run"]
        self.assertEqual((run["usage"]["input_tokens"], run["cost_source"]), (2, "configured"))
        self.assertEqual(run["exit_code"], 0)

    def test_the_row_of_a_run_is_made_from_the_calls_own_database(self):
        def _call(env):
            with contextlib.closing(sqlite3.connect(env["OPENCODE_DB"])) as db:
                db.executescript((FIXTURES / "store.sql").read_text(encoding="utf-8"))
            return done(fixture("multi-step"))

        self.spawn.results = [_call]
        self._arm()
        code, out, err = self._run()
        self.assertEqual(code, 0, out + err)
        rows = (self.data / "ledger" / "b.jsonl").read_text(encoding="utf-8").splitlines()
        (run,) = [r for r in map(json.loads, rows) if r["kind"] == "run"]
        self.assertEqual(
            run["usage"],
            {
                "input_tokens": 5,
                "output_tokens": 5,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
                "reasoning_tokens": 0,
                "usage_source": "store",
                "sessions": 2,
            },
        )
        self.assertAlmostEqual(run["cost_usd_est"], 9e-05)
        expected = {
            "turns": 3,
            "exit_code": 0,
            "cli_version": "2.2.5",
            "model_id": "stub/stub-model",
            "models_seen": ["stub/stub-model"],
            "cost_source": "configured",
        }
        self.assertEqual({name: run[name] for name in expected}, expected)
        # No field of its own: the row is the one every adapter writes.
        fields = {f.name for f in dataclasses.fields(ledger.RunRecord)}
        self.assertEqual(set(run), fields | {"engine_version", "written_at"})

    def test_a_treatment_without_an_arming_probe_is_unknown_and_spawns_nothing(self):
        spec = dataclasses.replace(registry.ADAPTERS["opencode-cli"], make_arming_probe=None)
        self._arm('[context]\ninject = "note.md"\n')
        with mock.patch.dict(registry.ADAPTERS, {"opencode-cli": spec}):
            for call in (self._run, lambda: self._call("verify-arming")):
                code, out, err = call()
                self.assertEqual(code, EXIT_UNARMED, out + err)
                self.assertIn("arming is UNKNOWN", out)
        self.assertEqual(self.spawn.calls, [])


if __name__ == "__main__":
    unittest.main()
