"""`fathom run` with arms on the real opencode, end to end, against a scripted model server.

Everything is real but the model: fathom's command line, the arming check, the runner, the
executable, its database, the verifier and the ledger. The model is a server of this machine that
answers each call from a script and logs every request it gets. It is also the proxy that the
host's variables name, so a request to anywhere else that honours them is refused there and logged.

Skipped unless two variables are set, so that no run starts an opencode it found by itself:

* ``FATHOM_TEST_OPENCODE_BINARY``, the opencode 2.2.5 executable;
* ``FATHOM_TEST_STUB_ROOT``, a folder whose module ``probes.stub_model`` is the server. What that
  module reads from the environment is its own affair.

fathom itself runs with a made-up home, whose files must reach no request and stay as they were: a
runner that passed its own home on to opencode would pass that one.

``TMPDIR``, ``TEMP`` and ``TMP`` must name one folder kept for the test: fathom makes its
workspaces and private homes there, and one of the tests checks that it did.

Beside each check that something does not reach the model, or does not leave the machine, a control
shows that it would have been seen. No clock decides a result: a call's time limit is ended once
the process it must stop is known to run, and what a call did is read from the server's log.

Stdlib-only, like every test module.
"""

from __future__ import annotations

import contextlib
import dataclasses
import importlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import warnings
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from held_child import HeldChild

from fathom.adapters import opencode_cli
from fathom.adapters.base import ExitStatus, RunRecord
from fathom.adapters.opencode_cli import OpencodeCliRunner
from fathom.adapters.process import cleanup_dir, pid_alive
from fathom.cli import EXIT_INFRASTRUCTURE, EXIT_OK, main
from fathom.grading import verifier

BINARY = os.environ.get("FATHOM_TEST_OPENCODE_BINARY")
STUB_ROOT = os.environ.get("FATHOM_TEST_STUB_ROOT")
SKIP_REASON = (
    "starts a real opencode: set FATHOM_TEST_OPENCODE_BINARY and FATHOM_TEST_STUB_ROOT to run it"
)
live = unittest.skipUnless(BINARY and STUB_ROOT, SKIP_REASON)

KEY_NAME = "EXAMPLE_PROVIDER_KEY"
FAKE_KEY = "stub-not-a-key"
PRICE_IN, PRICE_OUT = 3, 15  # dollars per million tokens; the server says 1 in and 1 out per step

NOTE = "CANARY-NOTE-OF-THE-ARM"
WORKSPACE_AGENTS = "CANARY-AGENTS-MD-OF-THE-WORKSPACE"
WORKSPACE_CLAUDE = "CANARY-CLAUDE-MD-OF-THE-WORKSPACE"
HOST = "CANARY-CONFIGURATION-OF-THE-HOST"
# In the made-up home of whoever runs fathom, by the file that holds each.
HOME = {
    ".config/opencode/note.md": "CANARY-CONFIGURATION-OF-THE-HOME",
    ".config/opencode/AGENTS.md": "CANARY-AGENTS-MD-OF-THE-HOME",
    ".config/opencode/skills/configured/SKILL.md": "CANARY-SKILL-OF-THE-CONFIGURATION",
    ".agents/skills/shared/SKILL.md": "CANARY-SKILL-OF-THE-HOME",
}
ABOVE = "CANARY-CONFIGURATION-ABOVE-THE-WORKSPACE"
CHILD = "CANARY-PROMPT-OF-A-CHILD"

FIXTURES = {
    "AGENTS.md": f"{WORKSPACE_AGENTS}\n",
    "CLAUDE.md": f"{WORKSPACE_CLAUDE}\n",
    "calc.py": "def add(a, b):\n    raise NotImplementedError\n",
}
SOLUTION = "def add(a, b):\n    return a + b\n"
WRONG = "def add(a, b):\n    return a - b\n"
VERIFIER = """\
import json, subprocess, sys
check = "import calc; print(calc.add(2, 3) == 5)"
proc = subprocess.run([sys.executable, "-B", "-c", check], cwd=sys.argv[1], capture_output=True)
ok = proc.returncode == 0 and proc.stdout.split() == [b"True"]
print(json.dumps({"correctness": ok}))
sys.exit(not ok)
"""

Step = dict[str, Any]
UNAVAILABLE: Step = {"text": "unavailable", "status": 503}


def text(said: str) -> Step:
    return {"text": said}


def tool(name: str, **args: Any) -> Step:
    return {"tool": name, "args": args}


def write_calc(content: str) -> Step:
    return tool("write", path="calc.py", content=content)


def tree(root: Path) -> set[str]:
    """Every file under *root* but git's own."""
    files = (p.relative_to(root) for p in root.rglob("*") if p.is_file())
    return {p.as_posix() for p in files if p.parts[0] != ".git"}


def contents(root: Path) -> dict[str, bytes | None]:
    """Everything under *root* by name, a folder as ``None``."""
    return {
        p.relative_to(root).as_posix(): p.read_bytes() if p.is_file() else None
        for p in root.rglob("*")
    }


def load_stub_module() -> Any:
    """The server's module, loaded without writing bytecode beside it."""
    before = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(STUB_ROOT))
    try:
        return importlib.import_module("probes.stub_model")
    finally:
        sys.path.remove(str(STUB_ROOT))
        sys.dont_write_bytecode = before


@dataclasses.dataclass
class Call:
    """One `opencode run` process: who asked for it, and what the model server then saw."""

    arm: str
    argv: list[str]
    prompt: str
    cwd: Path
    home: Path
    steps: list[Step]
    home_before: set[str]
    home_after: set[str] = dataclasses.field(default_factory=set)
    ended: bool = False
    requests: list[dict] = dataclasses.field(default_factory=list)

    @property
    def answered(self) -> list[dict]:
        return [r for r in self.requests if "status" not in r["reply"]]

    def system(self) -> list[str]:
        """The system text of each request."""
        return [
            json.dumps([m for m in r["body"]["messages"] if m["role"] in ("system", "developer")])
            for r in self.requests
        ]

    def offered(self) -> list[set[str]]:
        return [{t["function"]["name"] for t in r["body"]["tools"]} for r in self.requests]

    def results(self) -> list[str]:
        """What the model was told of each tool call, in order."""
        messages = self.requests[-1]["body"]["messages"]
        contents = [m["content"] for m in messages if m["role"] == "tool"]
        return [c if isinstance(c, str) else json.dumps(c) for c in contents]


class World:
    """A data root, a model server and a host environment of the test's own.

    *scripts* holds, for an arm, the steps of each of its calls in turn. A call without a script,
    the arming probe's among them, gets one text.
    """

    def __init__(self, scripts: dict[str, list[list[Step]]]) -> None:
        self._undo = contextlib.ExitStack()
        self.stub = load_stub_module()
        # The folder that `tempfile` gave before anything here changes it, or a second world.
        self.temp = Path(tempfile.gettempdir())
        self.root = Path(tempfile.mkdtemp(prefix="fathom-e2e-")).resolve()
        self._undo.callback(cleanup_dir, str(self.root))
        self.scripts = scripts
        self.calls: list[Call] = []
        self.versions = 0
        self.homes: list[Path] = []
        self.records: list[RunRecord] = []
        self.views: list[tuple[set[str], set[str]]] = []
        self.log = self.root / "stub.jsonl"
        try:
            self._start_server()
            self._write_data_root()
            self._patch()
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        """Undo everything. A second world is made only after it: each wraps what it finds."""
        self._undo.close()

    # -- the model server ---------------------------------------------------

    def _start_server(self) -> None:
        server = self.stub.StubServer(self.log, {})
        self.url = server.url
        answering = threading.local()

        def step_for(body: dict) -> tuple[str, int, Step]:
            call = self.calls[-1]
            index = self.stub.assistant_turns(body)
            step = call.steps[index] if index < len(call.steps) else text("nothing more")
            if step is UNAVAILABLE:
                answering.status = step["status"]
            return f"{call.arm}-{len(self.calls)}", index, step

        class Handler(server._server.RequestHandlerClass):
            def reply(self, code, data, ctype="application/json"):
                status = vars(answering).pop("status", None)
                if status is not None:
                    code, data = status, json.dumps({"error": {"message": "try again later"}})
                    ctype = "application/json"
                super().reply(code, data, ctype)

        server._server.step_for = step_for
        server._server.RequestHandlerClass = Handler
        server.start()
        self._undo.callback(server.stop)

    def requests(self) -> list[dict]:
        return self.stub.read_log(self.log)

    # -- the data root ------------------------------------------------------

    def _write(self, path: str, content: str) -> Path:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
        return target

    def _write_data_root(self) -> None:
        self._write("data/fathom.toml", "[data_root]\nschema = 1\n")
        self._write(
            "data/tasks/example/bank.toml",
            'name = "example"\ndataset_version = "1"\nholdout = []\n',
        )
        self._write(
            "data/tasks/example/add/task.toml",
            'id = "add"\ninstruction = "Implement add() in calc.py."\n[limits]\n'
            '[verify]\nentry = "verify.py"\n',
        )
        self._write("data/tasks/example/add/verify.py", VERIFIER)
        self._write("data/tasks/example/add/solution/calc.py", SOLUTION)
        for name, content in FIXTURES.items():
            self._write(f"data/tasks/example/add/fixtures/{name}", content)
        self._write("data/scenarios/assets/note.md", f"{NOTE}\n")
        self.providers = self._write("providers.json", "")
        self.write_providers(f"{self.url}/v1")

    def write_providers(self, base_url: str) -> None:
        model = {"name": "Stub Model", "cost": {"input": PRICE_IN, "output": PRICE_OUT}}
        entry = {
            "name": "Stub",
            "env": [KEY_NAME],
            "package": opencode_cli.PROVIDER_PACKAGE,
            "settings": {"baseURL": base_url},
            "models": {"stub-model": model},
        }
        self.providers.write_text(json.dumps({"providers": {"stub": entry}}), encoding="utf-8")

    def arm(
        self,
        name: str,
        *,
        allowed: tuple[str, ...] = ("read", "edit"),
        model: str = "stub/stub-model",
        strategy: str = "single-session",
        effort: str = "default",
        tables: str = "",
    ) -> None:
        self._write(
            f"data/scenarios/{name}.toml",
            f'name = "{name}"\nadapter = "opencode-cli"\nmodel = "{model}"\n'
            f'strategy = "{strategy}"\neffort = "{effort}"\n{tables}'
            f'[tools]\nsource = "none"\nallowed = {json.dumps(allowed)}\n'
            # Only against a call that would hang: no result depends on it.
            "[limits]\ntrial_timeout_s = 900\n",
        )

    # -- the host -----------------------------------------------------------

    def _write_home(self) -> dict[str, str]:
        """A home for whoever runs fathom, and the variables that name it. An opencode that got to
        it would show one of its canaries, or change it."""
        self.home = self.root / "home"
        for name, canary in HOME.items():
            skill = f"---\nname: {Path(name).parent.name}\ndescription: {canary}\n---\n{canary}\n"
            self._write(f"home/{name}", skill if "/skills/" in name else f"{canary}\n")
        note = (self.home / ".config/opencode/note.md").as_posix()
        self._write("home/.config/opencode/opencode.json", json.dumps({"instructions": [note]}))
        self._write("home/.local/share/opencode/opencode.db", "not a database\n")
        folders = {
            "HOME": "",
            "USERPROFILE": "",
            "APPDATA": "AppData/Roaming",
            "LOCALAPPDATA": "AppData/Local",
            "XDG_CONFIG_HOME": ".config",
            "XDG_DATA_HOME": ".local/share",
            "XDG_STATE_HOME": ".local/state",
            "XDG_CACHE_HOME": ".cache",
        }
        for folder in folders.values():
            (self.home / folder).mkdir(parents=True, exist_ok=True)
        self.home_before = contents(self.home)
        return {name: str(self.home / folder) for name, folder in folders.items()}

    def _patch(self) -> None:
        self._write("host/instructions.md", f"{HOST}\n")
        self.host_config = self._write(
            "host/opencode.json",
            json.dumps({"instructions": [(self.root / "host/instructions.md").as_posix()]}),
        )
        ours = ("FATHOM_", "OPENCODE_", "XDG_", "CLAUDE_")
        proxies = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
        environment = {
            name: value
            for name, value in os.environ.items()
            if not name.upper().startswith(ours) and name.upper() not in (*proxies, "NO_PROXY")
        }
        environment |= self._write_home()
        environment |= dict.fromkeys(proxies, self.url)
        environment |= {
            opencode_cli.BINARY_VAR: str(BINARY),
            opencode_cli.PROVIDERS_VAR: str(self.providers),
            KEY_NAME: FAKE_KEY,
            "OPENCODE_CONFIG": str(self.host_config),
        }
        self._undo.enter_context(mock.patch.dict(os.environ, environment, clear=True))

        # Nothing here may reach the Claude CLI or its login.
        for target in (
            "fathom.smoke.read_credential_status",
            "fathom.credentials.CredentialStore",
            "fathom.adapters.claude_cli._subprocess_spawn",
        ):
            self._undo.enter_context(mock.patch(target, side_effect=AssertionError(target)))

        # What is wrapped below still does what it did; the wrappers only watch.
        self._spawn = opencode_cli.opencode_spawn
        defaults = {"spawn": self.spawn, "sleep": lambda seconds: None}
        execute, extract = OpencodeCliRunner.execute, verifier.extract_result_view
        make = tempfile.mkdtemp

        def watched_execute(runner, prompt, workspace, scenario, max_turns=None):
            self.before_execute(Path(workspace))
            record = execute(runner, prompt, workspace, scenario, max_turns)
            self.records.append(record)
            return record

        def watched_extract(workspace, dest):
            extract(workspace, dest)
            # The check of the bank before the run scores the task's own files through it too.
            if any(call.cwd == Path(workspace) for call in self.calls):
                self.views.append((tree(Path(workspace)), tree(Path(dest))))

        def watched_mkdtemp(*args, **kwargs):
            made = make(*args, **kwargs)
            if Path(made).name.startswith("fathom_oc_"):
                self.homes.append(Path(made))
            return made

        for patcher in (
            mock.patch.object(opencode_cli, "opencode_spawn", self.spawn),
            mock.patch.dict(OpencodeCliRunner.__init__.__kwdefaults__, defaults),
            mock.patch.object(OpencodeCliRunner, "execute", watched_execute),
            mock.patch.object(verifier, "extract_result_view", watched_extract),
            mock.patch.object(tempfile, "mkdtemp", watched_mkdtemp),
        ):
            self._undo.enter_context(patcher)

    # What a test may do around a call. The environment is passed on as the runner made it.
    def before_execute(self, workspace: Path) -> None:
        pass

    def change_env(self, env: dict[str, str]) -> dict[str, str]:
        return env

    def around(self, call: Call) -> contextlib.AbstractContextManager:
        return contextlib.nullcontext()

    def after(self, call: Call) -> None:
        pass

    def spawn(self, argv, *, input, timeout, env, cwd):
        """The runner's own process boundary, with a record of each model call beside it."""
        kwargs = {"input": input, "timeout": timeout, "cwd": cwd}
        if list(argv[1:]) == ["--version"]:
            self.versions += 1
            return self._spawn(argv, env=env, **kwargs)
        if Path(cwd).name.startswith("fathom-arming-"):
            arm = "(probe)"
        else:
            arm = os.environ["FATHOM_STREAM_TAG"].split("--")[1]
        home = Path(env["OPENCODE_CONFIG_DIR"]).parent
        nth = sum(c.arm == arm for c in self.calls)
        steps = [text("ready")] if arm == "(probe)" else self.scripts[arm][nth]
        call = Call(arm, list(argv), input, Path(cwd), home, steps, tree(home))
        seen = len(self.requests())
        self.calls.append(call)
        try:
            with self.around(call):
                return self._spawn(argv, env=self.change_env(dict(env)), **kwargs)
        finally:
            call.ended = True
            call.home_after = tree(home)
            call.requests = self.stub.model_requests(self.requests()[seen:])
            self.after(call)

    # -- a run and what it left ---------------------------------------------

    def run(self, *flags: str) -> tuple[int, str]:
        out = io.StringIO()
        with (
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(out),
            warnings.catch_warnings(record=True) as warned,
        ):
            warnings.simplefilter("always")
            command = ["run", "example", "--repeats", "1", "--no-lock", *flags]
            code = main(["--home", str(self.root / "data"), *command])
        self.warned = [str(w.message) for w in warned]
        return code, "\n".join((out.getvalue(), *self.warned))

    def rows(self, kind: str) -> list[dict]:
        ledger = self.root / "data" / "ledger" / "example.jsonl"
        if not ledger.exists():
            return []
        rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
        return [row for row in rows if row["kind"] == kind]

    def calls_of(self, arm: str) -> list[Call]:
        return [c for c in self.calls if c.arm == arm]


class WorldCase(unittest.TestCase):
    maxDiff = None

    def world(self, scripts: dict[str, list[list[Step]]] | None = None) -> World:
        world = World(scripts or {})
        self.addCleanup(world.close)
        return world

    def assert_refused_before_a_request(self, world: World, expected: str, code: int = 1) -> str:
        """The run ends with *code*, says *expected*, and the model server heard nothing."""
        got, said = world.run()
        self.assertEqual(got, code, said)
        self.assertIn(expected, said)
        self.assertEqual(world.requests(), [])
        self.assertEqual(world.calls, [])
        self.assertEqual(world.rows("run") + world.rows("trial"), [])
        return said

    def assert_the_home_was_left_alone(self, world: World) -> None:
        """Nothing of the home of whoever runs fathom was used, and nothing in it is changed."""
        said = json.dumps(world.requests())
        self.assertEqual([canary for canary in HOME.values() if canary in said], [])
        now, before = contents(world.home), world.home_before
        names = sorted(n for n in now.keys() | before.keys() if now.get(n, n) != before.get(n, n))
        self.assertEqual(names, [])

    def assert_nothing_left_the_machine(self, world: World) -> None:
        """Every request came to the server under its own name, as a model request."""
        self.assertEqual(
            {(r["kind"], r["path"]) for r in world.requests()}, {("POST", "/v1/chat/completions")}
        )
        self.assertEqual(world.stub.foreign_requests(world.requests()), [])


@live
class TestMatrix(WorldCase):
    """One run of three arms: a control, one with a context file, one that reviews its work."""

    @classmethod
    def setUpClass(cls) -> None:
        done = [write_calc(SOLUTION), text("added")]
        cls.shared = world = World(
            {
                "bare": [done],
                "nudge": [done],
                "review": [
                    [write_calc(WRONG), text("added")],
                    [text("It subtracts.\nVERDICT: REQUEST_CHANGES\nadd the arguments")],
                    done,
                ],
            }
        )
        cls.addClassCleanup(world.close)
        world.arm("bare")
        world.arm("nudge", tables='[context]\ninject = "assets/note.md"\n')
        world.arm("review", strategy="gated-review", effort="low")
        cls.code, cls.said = world.run()

    def test_the_run_ends_well_and_the_context_arm_was_armed_first(self):
        self.assertEqual(self.code, EXIT_OK, self.said)
        self.assertIn("arming: all declared treatments verified", self.said)
        self.assertEqual(
            [c.arm for c in self.shared.calls],
            ["(probe)", "bare", "nudge", "review", "review", "review"],
        )
        self.assertEqual(self.shared.versions, len(self.shared.calls))
        self.assertIn("opencode-cli arms: no per-spawn cap is enforced", self.said)

    def test_each_run_row_has_what_the_model_server_answered(self):
        calls = [c for c in self.shared.calls if c.arm != "(probe)"]
        rows = self.shared.rows("run")
        self.assertEqual([r["scenario"] for r in rows], [c.arm for c in calls], self.said)
        for call, row in zip(calls, rows, strict=True):
            steps = len(call.answered)
            with self.subTest(arm=call.arm, steps=steps):
                self.assertEqual(steps, len(call.steps))
                self.assertEqual(
                    row["usage"],
                    {
                        "input_tokens": steps,
                        "output_tokens": steps,
                        "cache_read_input_tokens": 0,
                        "cache_creation_input_tokens": 0,
                        "reasoning_tokens": 0,
                        "usage_source": "store",
                        "sessions": 1,
                    },
                )
                self.assertEqual(row["turns"], steps)
                self.assertEqual(row["exit_code"], 0)
                self.assertGreater(row["duration"], 0)
                self.assertEqual(row["cli_version"], "2.2.5")
                self.assertEqual(row["model_id"], "stub/stub-model")
                self.assertEqual(row["models_seen"], ["stub/stub-model"])
                self.assertEqual(row["cost_source"], "configured")
                price = steps * (PRICE_IN + PRICE_OUT) / 1e6
                self.assertAlmostEqual(row["cost_usd_est"], price, places=12)

    def test_the_context_file_reaches_its_arm_and_no_other(self):
        for call in self.shared.calls:
            with self.subTest(arm=call.arm):
                self.assertTrue(call.requests)
                for system in call.system():
                    self.assertEqual(NOTE in system, call.arm in ("(probe)", "nudge"))

    def test_the_workspaces_agents_file_reaches_the_model_and_its_claude_file_does_not(self):
        for call in self.shared.calls:
            if call.arm == "(probe)":
                continue
            with self.subTest(arm=call.arm):
                for system in call.system():
                    self.assertIn(WORKSPACE_AGENTS, system)
                self.assertNotIn(WORKSPACE_CLAUDE, json.dumps(call.requests))

    def test_a_configuration_the_host_names_reaches_no_request(self):
        # TestControls shows that it would, were the variable passed on.
        self.assertNotIn(HOST, json.dumps(self.shared.requests()))

    def test_the_home_of_whoever_runs_it_is_left_alone(self):
        self.assertEqual(self.code, EXIT_OK, self.said)
        self.assert_the_home_was_left_alone(self.shared)
        for call in self.shared.calls:
            self.assertIn("xdg/data/opencode/log/opencode.log", call.home_after, call.arm)

    def test_the_offered_tools_are_the_allowed_ones_and_skill(self):
        for call in self.shared.calls:
            with self.subTest(arm=call.arm):
                for offered in call.offered():
                    self.assertEqual(offered, OFFERED_FOR_READ_AND_EDIT)

    def test_no_request_left_the_model_server(self):
        self.assertEqual(self.code, EXIT_OK, self.said)
        self.assert_nothing_left_the_machine(self.shared)
        self.assertEqual({tuple(r["auth"]) for r in self.shared.requests()}, KEY_SEEN)

    def test_the_verifier_sees_no_file_of_opencodes(self):
        self.assertEqual(self.shared.views, [(set(FIXTURES), set(FIXTURES))] * 3)

    def test_the_review_reads_the_verdict_and_its_fix_is_scored(self):
        implemented, review, fix = self.shared.calls_of("review")
        self.assertIn("VERDICT: APPROVE", review.prompt)
        self.assertIn("Apply the changes from the review", fix.prompt)
        self.assertEqual(implemented.cwd, fix.cwd)
        trials = {r["scenario"]: r for r in self.shared.rows("trial")}
        self.assertEqual(set(trials), {"bare", "nudge", "review"})
        for arm, trial in trials.items():
            with self.subTest(arm=arm):
                self.assertEqual(trial["status"], "completed")
                self.assertEqual(trial["verifier_results"], {"correctness": True})
        self.assertIn("review=REQUEST_CHANGES", trials["review"]["detail"])

    def test_an_effort_is_on_the_wire_as_a_variant(self):
        for call in self.shared.calls:
            asked = "low" if call.arm == "review" else None
            with self.subTest(arm=call.arm):
                for request in call.requests:
                    self.assertEqual(request["body"].get("reasoning_effort"), asked)

    def test_every_private_home_was_in_the_folder_kept_for_it_and_is_gone(self):
        temp = self.shared.temp.resolve()
        for name in ("TMPDIR", "TEMP", "TMP"):
            # Python goes on to another folder in silence when it cannot write in these.
            self.assertEqual(temp, Path(os.environ[name]).resolve(), name)
        self.assertEqual({c.home for c in self.shared.calls}, set(self.shared.homes))
        self.assertEqual(len(self.shared.homes), len(self.shared.calls))
        for home in self.shared.homes:
            self.assertEqual(home.resolve().parent, temp)
            self.assertFalse(home.exists())
        self.assertEqual([c.cwd for c in self.shared.calls if c.cwd.exists()], [])


# `edit` brings `write` and the removal of a worktree with it; `skill` is there whatever is denied.
OFFERED_FOR_READ_AND_EDIT = {"read", "edit", "write", "opencode_worktree_remove", "skill"}
KEY_SEEN = {("Authorization:fake",)}


@live
class TestControls(WorldCase):
    """What the checks above say is absent is seen when it is there."""

    def test_a_configuration_the_host_names_would_reach_the_model(self):
        world = self.world({"bare": [[text("done")]]})
        world.arm("bare")
        world.change_env = lambda env: env | {"OPENCODE_CONFIG": str(world.host_config)}
        world.run()
        (call,) = world.calls
        self.assertIn(HOST, call.system()[0])

    def test_the_home_of_whoever_runs_it_would_reach_the_model_and_be_changed(self):
        world = self.world({"bare": [[text("done")]]})
        world.arm("bare")
        # The call is given that home, with the model server declared in it, for its private one.
        config = world.home / ".config/opencode/opencode.json"
        declared = json.loads(world.providers.read_text(encoding="utf-8"))
        config.write_text(json.dumps(json.loads(config.read_text()) | declared), encoding="utf-8")
        world.home_before = contents(world.home)
        named = ("HOME", "USERPROFILE", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME")
        hosts = {name: os.environ[name] for name in (*named, "XDG_CACHE_HOME")}
        own = ("OPENCODE_CONFIG_DIR", "OPENCODE_TEST_HOME")

        def at_home(env: dict[str, str]) -> dict[str, str]:
            # The runner denies skills, and opencode lists none that is denied.
            content = json.loads(env["OPENCODE_CONFIG_CONTENT"])
            for allowed in (content, content["agent"]["worker"]):
                allowed["permission"]["skill"] = "allow"
            kept = {name: value for name, value in env.items() if name not in own}
            return kept | hosts | {"OPENCODE_CONFIG_CONTENT": json.dumps(content)}

        world.change_env = at_home
        world.run()
        (call,) = world.calls
        said = json.dumps(call.requests)
        self.assertEqual([canary for canary in HOME.values() if canary not in said], [])
        self.assertNotEqual(contents(world.home), world.home_before)

    def test_a_request_to_another_address_goes_to_the_proxy_and_is_logged(self):
        # The address is this machine's too, so nothing leaves it even without a proxy.
        elsewhere = "http://127.0.0.2:9/page"
        world = self.world({"web": [[tool("webfetch", url=elsewhere), text("done")]]})
        world.arm("web", allowed=("webfetch",))
        code, said = world.run()
        self.assertEqual(code, EXIT_OK, said)
        foreign = world.stub.foreign_requests(world.requests())
        self.assertEqual({r["path"] for r in foreign}, {elsewhere}, world.calls[0].results())
        with self.assertRaises(AssertionError):
            self.assert_nothing_left_the_machine(world)


@live
class TestDenied(WorldCase):
    def test_a_denied_write_and_a_subagent_do_nothing_and_the_trial_is_scored(self):
        child = {"agent": "general", "description": "a child", "prompt": f"{CHILD} write calc.py"}
        steps = [write_calc(SOLUTION), tool("subagent", **child), text("done")]
        world = self.world({"reader": [steps]})
        world.arm("reader", allowed=("read",))
        code, said = world.run()
        self.assertEqual(code, EXIT_OK, said)
        (call,) = world.calls
        for offered in call.offered():
            self.assertEqual(offered, {"read", "skill"})
        written, delegated = call.results()
        for name, result in (("write", written), ("subagent", delegated)):
            refusal = f'No tool named "{name}" is currently available'
            self.assertIn(refusal, result.replace("\\", ""))
        # The fixture's file is still the one that raises, and no other is there.
        self.assertEqual(world.views, [(set(FIXTURES), set(FIXTURES))])
        # A child would have asked the model with its own prompt first, and be a second session.
        self.assertEqual(len(world.requests()), len(steps))
        for request in call.requests:
            self.assertNotIn(CHILD, json.dumps(request["body"]["messages"][:2]))
        (row,), (trial,) = world.rows("run"), world.rows("trial")
        self.assertEqual(row["usage"]["sessions"], 1)
        self.assertEqual(row["usage"]["usage_source"], "store")
        self.assertEqual(trial["status"], "completed")
        self.assertEqual(trial["verifier_results"], {"correctness": False})
        self.assert_the_home_was_left_alone(world)
        self.assert_nothing_left_the_machine(world)

    def test_an_arm_that_names_subagent_is_refused_at_plan_time(self):
        world = self.world()
        world.arm("delegate", allowed=("read", "subagent"))
        said = self.assert_refused_before_a_request(world, "'subagent'")
        self.assertNotIn("Planned trials", said)
        self.assertEqual(world.versions, 0)


@live
class TestProviders(WorldCase):
    def test_a_provider_off_this_machine_is_refused(self):
        world = self.world()
        world.arm("bare")
        world.write_providers("https://models.example/v1")
        self.assert_refused_before_a_request(world, "https://models.example/v1")
        self.assertEqual(world.versions, 0)

    def test_a_provider_the_file_does_not_declare_is_refused(self):
        world = self.world()
        world.arm("elsewhere", model="opencode/any-model")
        self.assert_refused_before_a_request(world, "names provider 'opencode'")
        self.assertEqual(world.versions, 0)


@live
class TestConfigurationAbove(WorldCase):
    """opencode reads its configuration in every folder above the one it starts in."""

    def _plant(self, folder: Path, kind: str) -> Path:
        note = folder / "above.md"
        note.write_text(f"{ABOVE}\n", encoding="utf-8")
        if kind == "opencode.json":
            planted = folder / "opencode.json"
            planted.write_text(json.dumps({"instructions": [note.as_posix()]}), encoding="utf-8")
            return planted
        agents = folder / ".opencode" / "agents"
        agents.mkdir(parents=True)
        (agents / "worker.md").write_text(f"---\nmode: primary\n---\n{ABOVE}\n", encoding="utf-8")
        return folder / ".opencode"

    @contextlib.contextmanager
    def _staging_under(self, world: World) -> Iterator[Path]:
        """Have fathom stage its workspaces two folders down; the upper one is given."""
        upper = world.root / "upper"
        lower = upper / "lower"
        lower.mkdir(parents=True)
        named = dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(lower))
        with mock.patch.dict(os.environ, named), mock.patch.object(tempfile, "tempdir", None):
            self.assertEqual(Path(tempfile.gettempdir()), lower)
            yield upper

    def test_one_above_the_workspaces_stops_the_run_before_it_plans(self):
        for kind in ("opencode.json", ".opencode"):
            with self.subTest(kind=kind), contextlib.closing(self.world()) as world:
                world.arm("bare")
                with self._staging_under(world) as upper:
                    planted = self._plant(upper, kind)
                    self.assert_refused_before_a_request(world, str(planted))
                    self.assertEqual(world.versions, 0)

    def test_one_that_appears_after_the_plan_stops_the_call(self):
        for kind in ("opencode.json", ".opencode"):
            with self.subTest(kind=kind), contextlib.closing(self.world()) as world:
                world.arm("bare")
                with self._staging_under(world) as upper:
                    planted: list[Path] = []
                    world.before_execute = lambda _, u=upper, k=kind, p=planted: p.append(
                        self._plant(u, k)
                    )
                    self.assert_refused_before_a_request(
                        world, "infrastructure error", EXIT_INFRASTRUCTURE
                    )
                (record,) = world.records
                self.assertIs(record.status, ExitStatus.INFRASTRUCTURE)
                self.assertIn(str(planted[0]), record.result_text)

    def test_unrefused_it_would_reach_the_model(self):
        # Without this the two tests above could pass over files that opencode ignores.
        for kind in ("opencode.json", ".opencode"):
            world = self.world({"bare": [[text("done")]]})
            unseen = mock.patch.object(opencode_cli, "outside_configuration", lambda *_: None)
            with self.subTest(kind=kind), contextlib.closing(world):
                world.arm("bare")
                with self._staging_under(world) as upper, unseen:
                    self._plant(upper, kind)
                    world.run()
                (call,) = world.calls
                self.assertIn(ABOVE, call.system()[0])


@contextlib.contextmanager
def _limit_reached_once_running(child: HeldChild, stopped: list) -> Iterator[None]:
    """End the call's time limit when *child* runs, and note the process and the limit asked for.

    The prompt is delivered first: the child starts because the model answers it.
    """
    real = subprocess.Popen.communicate

    def communicate(process, input=None, timeout=None):
        if stopped:
            return real(process, input, timeout)
        stopped.append((process.pid, timeout))
        process.stdin.write(input)
        process.stdin.close()
        process.stdin = None
        child.wait_running()
        raise subprocess.TimeoutExpired(process.args, timeout)

    with mock.patch.object(subprocess.Popen, "communicate", communicate):
        yield


@live
class TestTimeLimit(WorldCase):
    def test_a_call_past_its_limit_is_a_timeout_and_leaves_no_process(self):
        child = HeldChild()
        self.addCleanup(child.close)
        program, _, source, port = child.argv
        world = self.world()
        # A file, so that the line needs no quoting in whichever shell opencode uses.
        script = world.root / "held.py"
        script.write_text(source, encoding="utf-8")
        command = " ".join((Path(program).as_posix(), script.as_posix(), port))
        steps = [tool("shell", command="echo first"), tool("shell", command=command)]
        world.scripts["slow"] = [steps]
        world.arm("slow", allowed=("shell",))
        stopped: list = []
        world.around = lambda call: _limit_reached_once_running(child, stopped)
        code, said = world.run()

        self.assertTrue(child.stopped(), "the shell's process outlived the call")
        ((pid, limit),) = stopped
        self.assertEqual(limit, 900)
        self.assertFalse(pid_alive(pid))
        self.assertEqual(code, EXIT_OK, said)
        (record,) = world.records
        self.assertIs(record.status, ExitStatus.TIMEOUT)
        self.assertEqual(record.duration_s, 900)
        (row,), (trial,) = world.rows("run"), world.rows("trial")
        self.assertEqual((row["exit_code"], trial["status"]), (1, "errored"))
        # The model answered twice and opencode had counted one: a part, and the row says so.
        (call,) = world.calls
        self.assertEqual(len(call.answered), 2)
        # The stopped process can hold the database's files a moment longer; they are waited for.
        self.assertEqual(row["usage"].get("usage_source"), "store", said)
        self.assertEqual(row["cli_version"], "2.2.5")
        self.assertEqual(row["usage"]["input_tokens"], 1)
        self.assertEqual(row["cost_source"], "none")
        self.assertEqual([h for h in world.homes if h.exists()], [])
        self.assert_the_home_was_left_alone(world)
        self.assert_nothing_left_the_machine(world)


@live
class TestTwoAttempts(WorldCase):
    """opencode repeats a request that the server refuses with 503 by itself, for about a minute,
    so only a server that stays down brings fathom's own second attempt."""

    LEFT = (
        "profile/left.txt",
        "opencode-config/opencode.jsonc",
        "xdg/config/opencode/opencode.json",
        "xdg/state/left.txt",
        "xdg/cache/left.txt",
        "xdg/data/left.txt",
    )

    def test_the_second_attempt_gets_a_new_home_but_for_the_database(self):
        first = [write_calc(WRONG), UNAVAILABLE]
        second = [write_calc(SOLUTION), text("looked again"), text("never asked")]
        world = self.world({"bare": [first, second]})
        world.arm("bare")
        databases: list[bytes] = []

        def leave_something(call: Call) -> None:
            databases.append((call.home / "xdg/data/opencode.db").read_bytes())
            if len(databases) == 1:
                left = json.dumps({"instructions": [world.host_config.as_posix()]})
                for name in self.LEFT:
                    (call.home / name).parent.mkdir(parents=True, exist_ok=True)
                    (call.home / name).write_text(left, encoding="utf-8")

        at_the_second: list[bytes] = []

        @contextlib.contextmanager
        def look_at_the_database(call: Call) -> Iterator[None]:
            if databases:
                at_the_second.append((call.home / "xdg/data/opencode.db").read_bytes())
            yield

        world.after, world.around = leave_something, look_at_the_database
        code, said = world.run()
        self.assertEqual(code, EXIT_OK, said)
        one, two = world.calls
        self.assertEqual((one.home, one.prompt, one.argv), (two.home, two.prompt, two.argv))
        # The one good answer, then refusals only: this server never served the first process again.
        self.assertEqual(len(one.answered), 1)
        self.assertGreater(len(one.requests), 2, "opencode did not repeat the refused request")
        self.assertEqual((len(two.answered), len(two.requests)), (2, 2))

        self.assertEqual(one.home_before, {"opencode-config/opencode.json"})
        kept = {f"xdg/data/opencode.db{end}" for end in ("", "-wal", "-shm")}
        self.assertEqual(two.home_before - kept, one.home_before)
        self.assertIn("xdg/data/opencode.db", two.home_before)
        self.assertEqual(at_the_second, databases[:1])

        (row,), (trial,) = world.rows("run"), world.rows("trial")
        steps = len(one.answered) + len(two.answered)
        self.assertEqual(row["exit_code"], 0)
        self.assertEqual(row["usage"]["usage_source"], "store")
        self.assertEqual(row["usage"]["sessions"], 2)
        self.assertEqual(row["usage"]["input_tokens"], steps)
        self.assertEqual(row["usage"]["output_tokens"], steps)
        self.assertAlmostEqual(row["cost_usd_est"], steps * (PRICE_IN + PRICE_OUT) / 1e6, places=12)
        self.assertEqual(row["cost_source"], "configured")
        self.assertEqual(row["turns"], len(two.answered))
        self.assertEqual(trial["status"], "completed")
        self.assertEqual(trial["verifier_results"], {"correctness": True})
        self.assert_the_home_was_left_alone(world)
        self.assert_nothing_left_the_machine(world)


if __name__ == "__main__":
    unittest.main()
