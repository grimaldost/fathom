"""Tests for fathom.adapters.opencode_arming — the arming probe of opencode arms.

No test starts opencode: the probe runs over the recording spawn and the recorded streams that
the runner's own tests use, on the same machine of the test's own.

Stdlib-only (`python tests/test_opencode_arming.py` runs without uv).
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import io
import json
import os
import subprocess
import sys
import unittest
import warnings
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_adapter_opencode_cli import (
    OpencodeCase,
    RecordingSpawn,
    arm,
    done,
    error_stream,
    fixture,
    provider,
    step_stream,
    tools,
)

from fathom import arming
from fathom.adapters import opencode_cli, registry
from fathom.adapters.opencode_arming import OpencodeArmingProbe
from fathom.adapters.opencode_cli import OpencodeCliRunner
from fathom.armingprobe import _empty_observation
from fathom.cli import EXIT_UNARMED, main
from fathom.scenario import ContextConfig, EnvConfig, LimitsOverride, ResolvedScenario

NOTE = b"answer in one line\r\nand no more\n"


class ProbeCase(OpencodeCase):
    def setUp(self) -> None:
        super().setUp()
        self.note = self.root / "arms" / "note.md"
        self.note.parent.mkdir()
        self.note.write_bytes(NOTE)

    def context_arm(self, **fields) -> ResolvedScenario:
        fields = {"name": "nudge", "context": ContextConfig(inject=str(self.note)), **fields}
        return arm(**fields)

    def observe(self, spawn, scenario=None) -> arming.ArmingObservation:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return OpencodeArmingProbe(spawn=spawn).observe(scenario or self.context_arm())

    def assert_unknown(self, observation, scenario=None) -> str:
        """The arm is reported as not armed, by the one check on the probe itself."""
        self.assertIs(observation.spawn_ok, False)
        (check,) = arming.verify_arming(scenario or self.context_arm(), observation)
        self.assertEqual((check.axis, check.ok), ("probe", False))
        self.assertIn("arming is UNKNOWN", check.detail)
        self.assertEqual(self.left_behind(), [])
        return check.detail


class TestObservation(ProbeCase):
    def test_a_context_arm_is_armed_by_the_configuration_of_its_call(self):
        spawn = RecordingSpawn()
        observation = self.observe(spawn)
        (call,) = spawn.calls
        self.assertEqual(observation.source, "config")
        self.assertIs(observation.spawn_ok, True)
        self.assertIs(observation.init_present, False)
        self.assertEqual(observation.context_sha, hashlib.sha256(NOTE).hexdigest())
        self.assertEqual([observation.context_path], call["content"]["instructions"])
        self.assertTrue(Path(observation.context_path or "").is_relative_to(call["home"]))
        self.assertEqual(observation.config_dir_files, ("opencode.json",))
        self.assertEqual(observation.argv, tuple(call["argv"]))
        self.assertEqual(observation.spawn_env, call["env"])

        checks = arming.verify_arming(self.context_arm(), observation)
        self.assertEqual(
            [(c.axis, c.ok, c.level) for c in checks], [("context", True, "verified")], checks
        )
        self.assertEqual(self.left_behind(), [])

    def test_the_call_is_the_arms_own_model_once_and_bounded(self):
        spawn = RecordingSpawn(done(error_stream(status=503), 1))
        limits = LimitsOverride(trial_timeout_s=1200)
        self.observe(spawn, self.context_arm(effort="low", limits=limits))
        (call,) = spawn.calls
        self.assertIn("stub/stub-model#low", call["argv"])
        self.assertEqual(call["timeout"], 180)

    def test_the_probe_spawns_what_a_trial_spawns(self):
        scenario = self.context_arm(
            effort="low",
            tools=tools("read", "edit", no=("shell",)),
            env=EnvConfig(vars=(("MODE", "strict"),)),
        )
        probed, trial = RecordingSpawn(), RecordingSpawn()
        self.observe(probed, scenario)
        kw = {"max_budget_usd": None, "credential_store": None}
        with mock.patch.dict(OpencodeCliRunner.__init__.__kwdefaults__, {"spawn": trial}):
            opencode_cli.make_opencode_runner(scenario, **kw).execute("x", self.workspace, scenario)
        seen = []
        for spawn in (probed, trial):
            (call,) = spawn.calls
            home = call["home"]
            text = json.dumps([call["argv"], call["env"], call["config_files"]])
            for spelling in (json.dumps(str(home))[1:-1], home.as_posix()):
                # The configuration is JSON inside a variable, so it is escaped once more.
                text = text.replace(json.dumps(spelling)[1:-1], "<home>").replace(
                    spelling, "<home>"
                )
            self.assertIn("<home>", text)
            seen.append((json.loads(text), call["instructions"]))
            self.assertEqual(len(spawn.versions), 1)
        self.assertEqual(seen[0], seen[1])

    def test_a_context_the_call_does_not_carry_is_not_armed(self):
        # The probe reads what the process gets, not what the arm declares.
        for what, staged in (("no file", (None, None)), ("another file", None)):
            spawn = RecordingSpawn()
            if staged is None:
                # The declared file changes once the call has its copy.
                spawn = RecordingSpawn(lambda env: self._rewrite_note())
                patch = contextlib.nullcontext()
            else:
                patch = mock.patch.object(
                    OpencodeCliRunner, "_stage_context", lambda runner, home, s=staged: s
                )
            with self.subTest(what=what):
                with patch:
                    observation = self.observe(spawn)
                self.assertEqual(len(spawn.calls), 1)
                self.assertIs(observation.spawn_ok, True)
                (check,) = arming.verify_arming(self.context_arm(), observation)
                self.assertEqual((check.axis, check.ok), ("context", False))

    def _rewrite_note(self):
        self.note.write_bytes(b"another note\n")
        return done(fixture("text-only"))

    def test_an_env_arm_is_checked_in_the_environment_of_the_call(self):
        for value, armed in (("strict", True), ("${NOT_PASSED_ON}", False)):
            scenario = arm(name="env", env=EnvConfig(vars=(("MODE", value),)))
            with self.subTest(value=value):
                observation = self.observe(RecordingSpawn(), scenario)
                self.assertIsNone(observation.context_path)
                self.assertIsNone(observation.context_sha)
                (check,) = arming.verify_arming(scenario, observation)
                self.assertEqual((check.axis, check.ok), ("env", armed))

    def test_one_configuration_is_probed_once(self):
        spawn = RecordingSpawn()
        probe = OpencodeArmingProbe(spawn=spawn)
        first = probe.observe(self.context_arm())
        self.assertIs(probe.observe(self.context_arm()), first)
        self.assertEqual(len(spawn.calls), 1)
        probe.observe(self.context_arm(config_hash="b" * 64))
        self.assertEqual(len(spawn.calls), 2)


class TestTemplateNames(ProbeCase):
    """A `${NAME}` the call's environment does not hold substitutes nothing: not armed."""

    def env_check(self, *pairs: tuple[str, str]) -> arming.ArmingCheck:
        scenario = arm(name="env", env=EnvConfig(vars=pairs))
        (check,) = arming.verify_arming(scenario, self.observe(RecordingSpawn(), scenario))
        self.assertEqual(check.axis, "env")
        return check

    def assert_not_held(self, check: arming.ArmingCheck, *names: str) -> None:
        self.assertIs(check.ok, False, check.detail)
        self.assertIn(f"NOT_IN_CALL={list(names)}", check.detail)
        self.assertIn("an opencode arm sees only the listed host variables", check.detail)

    def test_a_host_variable_the_call_is_not_given_is_not_armed(self):
        # Under another name, and under its own: [env] then puts the name in the environment,
        # after the template has read nothing from it.
        for host in ("C:/tools", None):
            for key in ("TOOLS", "MY_TOOLS"):
                with self.subTest(host=host, key=key), mock.patch.dict(os.environ):
                    os.environ.pop("MY_TOOLS", None)
                    if host is not None:
                        os.environ["MY_TOOLS"] = host
                    self.assert_not_held(self.env_check((key, "${MY_TOOLS}/bin")), "MY_TOOLS")

    def test_a_name_that_only_another_entry_sets_is_not_held(self):
        self.assert_not_held(self.env_check(("A", "x"), ("B", "${A}/y")), "A")

    def test_a_name_on_the_allow_list_is_held_only_when_the_host_has_it(self):
        self.patch_env(TZ="UTC")
        self.assertIs(self.env_check(("ZONE", "${TZ}")).ok, True)
        self.assertIs(self.env_check(("TZ", "${TZ}")).ok, True)
        prepended = os.pathsep.join(("/tools", "${PATH}"))
        self.assertIs(self.env_check(("PATH", prepended)).ok, True)
        os.environ.pop("TZ")
        self.assert_not_held(self.env_check(("TZ", "x/${TZ}")), "TZ")

    def test_what_fathom_and_the_providers_file_give_the_call_is_held(self):
        for pair in (
            ("TOOLS", "${USERPROFILE}/bin"),
            ("TOOLS", "${workspace}/bin"),
            ("KEY_AGAIN", "${STUB_API_KEY}"),
            ("STUB_API_KEY", "${STUB_API_KEY}"),
        ):
            with self.subTest(pair=pair):
                check = self.env_check(pair)
                self.assertIs(check.ok, True, check.detail)

    def test_of_two_names_only_the_missing_one_is_named(self):
        os.environ.pop("MY_TOOLS", None)
        check = self.env_check(("TOOLS", "${USERPROFILE}/${MY_TOOLS}"))
        self.assert_not_held(check, "MY_TOOLS")


class TestNotArmed(ProbeCase):
    """Whatever goes wrong with the probe leaves the arm UNKNOWN."""

    def test_a_call_that_did_not_end_well_is_unknown(self):
        killed = subprocess.TimeoutExpired(["opencode"], 180, output=fixture("killed"))
        cases = {
            "nothing was printed": done(""),
            "exit 1": done(fixture("text-only"), 1, "boom"),
            "404": done(fixture("error-404"), 1),
            "an error after an answer": done(step_stream("ok", error=error_stream())),
            "cut off": done(fixture("truncated")),
            "a server that does not answer": done(error_stream(type="provider.transport"), 1),
            "a timeout": killed,
            "a file that is not there": FileNotFoundError("opencode"),
            "an unexpected exception": RuntimeError("the spawn broke"),
        }
        for name, result in cases.items():
            with self.subTest(case=name):
                spawn = RecordingSpawn(result)
                self.assert_unknown(self.observe(spawn))
                self.assertEqual(len(spawn.calls), 1, "one attempt")

    def test_the_reason_is_in_the_report(self):
        failed = self.observe(RecordingSpawn(done("", 1, "boom")))
        self.assertIn("boom", self.assert_unknown(failed))
        broken = self.observe(RecordingSpawn(RuntimeError("the spawn broke")))
        self.assertIn("RuntimeError: the spawn broke", self.assert_unknown(broken))

    def test_another_version_is_unknown_and_no_model_is_called(self):
        for version in (done("opencode v2.2.6\n"), done("", 1), FileNotFoundError("opencode")):
            with self.subTest(version=version):
                spawn = RecordingSpawn(version=version)
                self.assert_unknown(self.observe(spawn))
                self.assertEqual((len(spawn.versions), spawn.calls), (1, []))

    def _assert_no_process(self, expected: str, scenario=None) -> None:
        spawn = RecordingSpawn()
        self.assertIn(expected, self.assert_unknown(self.observe(spawn, scenario), scenario))
        self.assertEqual((spawn.versions, spawn.calls), ([], []))

    def test_what_the_runner_refuses_starts_no_process(self):
        undeclared = self.context_arm(model="opencode/any-model")
        self._assert_no_process("'opencode'", undeclared)
        self._assert_no_process("subagent", self.context_arm(tools=tools("read", "subagent")))
        planted = self.tmp.parent / "opencode.json"
        planted.write_text("{}", encoding="utf-8")
        self._assert_no_process("opencode.json")
        planted.unlink()
        for url in ("https://api.example.com/v1", "http://127.0.0.1.example.com/v1"):
            self.write_providers({"stub": provider(url)})
            with self.subTest(url=url):
                self._assert_no_process(url)

    def test_a_declared_file_that_is_missing_starts_no_process(self):
        self.note.unlink()
        self._assert_no_process("[context]")


class TestRegistered(ProbeCase):
    def test_the_adapter_builds_this_probe(self):
        make = registry.ADAPTERS["opencode-cli"].make_arming_probe
        self.assertIs(make, OpencodeArmingProbe)
        self.assertIsInstance(make(credential_store=None), OpencodeArmingProbe)

    def test_it_uses_the_runners_own_process_boundary_by_default(self):
        spawn = RecordingSpawn()
        with mock.patch.object(opencode_cli, "opencode_spawn", spawn):
            self.assertIs(self.observe(None).spawn_ok, True)
        self.assertEqual(len(spawn.calls), 1)


class TestCommandLine(ProbeCase):
    """`fathom run` and `fathom verify-arming` with the registered probe."""

    def setUp(self) -> None:
        super().setUp()
        self.data = self.root / "data"
        task = self.data / "tasks" / "b" / "t1"
        task.mkdir(parents=True)
        (self.data / "scenarios").mkdir()
        (self.data / "scenarios" / "note.md").write_bytes(NOTE)
        (self.data / "fathom.toml").write_text("[data_root]\nschema = 1\n", encoding="utf-8")
        (task.parent / "bank.toml").write_text(
            'name = "b"\ndataset_version = "1"\nholdout = []\n', encoding="utf-8"
        )
        (task / "task.toml").write_text(
            'id = "t1"\ninstruction = "x"\n[limits]\n[verify]\nentry = "verify.py"\n',
            encoding="utf-8",
        )
        (task / "verify.py").write_text("print('{\"ok\": true}')", encoding="utf-8")
        (self.data / "scenarios" / "nudge.toml").write_text(
            'name = "nudge"\nadapter = "opencode-cli"\nmodel = "stub/stub-model"\n'
            'strategy = "single-session"\neffort = "default"\n'
            '[tools]\nsource = "none"\nallowed = ["read"]\n'
            '[context]\ninject = "note.md"\n',
            encoding="utf-8",
        )
        for target in (
            "fathom.smoke.read_credential_status",
            "fathom.credentials.CredentialStore",
            "fathom.adapters.claude_cli._subprocess_spawn",
        ):
            self.patch(mock.patch(target, side_effect=AssertionError(target)))

    def _call(self, spawn, *argv: str) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(opencode_cli, "opencode_spawn", spawn),
            mock.patch.dict(OpencodeCliRunner.__init__.__kwdefaults__, {"spawn": spawn}),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = main(["--home", str(self.data), *argv])
        return code, out.getvalue() + err.getvalue()

    def _run(self, spawn, *flags: str) -> tuple[int, str]:
        flags = ("--repeats", "1", "--no-lock", "--skip-bank-validation", *flags)
        return self._call(spawn, "run", "b", *flags)

    def test_a_context_arm_runs_without_skipping_the_check(self):
        spawn = RecordingSpawn(done(fixture("priced")))
        code, text = self._run(spawn)
        self.assertEqual(code, 0, text)
        self.assertIn("[PASS/verified] (context)", text)
        self.assertIn("arming: all declared treatments verified", text)
        self.assertEqual(len(spawn.calls), 2, "the probe, then the trial")
        self.assertEqual([c["instructions"] for c in spawn.calls], [[NOTE], [NOTE]])

    def test_verify_arming_proves_it_too(self):
        spawn = RecordingSpawn()
        code, text = self._call(spawn, "verify-arming")
        self.assertEqual(code, 0, text)
        self.assertIn("ALL VERIFIED", text)
        self.assertEqual(len(spawn.calls), 1)

    def test_a_probe_that_fails_stops_the_run_before_any_trial(self):
        for command in ("run", "verify-arming"):
            spawn = RecordingSpawn(done(fixture("error-404"), 1))
            with self.subTest(command=command):
                call = self._run if command == "run" else lambda s: self._call(s, "verify-arming")
                code, text = call(spawn)
                self.assertEqual(code, EXIT_UNARMED, text)
                self.assertIn("arming is UNKNOWN", text)
                self.assertEqual(len(spawn.calls), 1)
        self.assertFalse((self.data / "ledger" / "b.jsonl").exists())

    def test_verify_arming_holds_the_loopback_rule(self):
        self.write_providers({"stub": provider("https://api.example.com/v1")})
        spawn = RecordingSpawn()
        code, text = self._call(spawn, "verify-arming")
        self.assertEqual(code, EXIT_UNARMED, text)
        self.assertIn("https://api.example.com/v1", text)
        self.assertEqual((spawn.versions, spawn.calls), ([], []))

    def _claude_arm(self, name: str) -> None:
        (self.data / "scenarios" / f"{name}.toml").write_text(
            f'name = "{name}"\nadapter = "claude-cli"\nmodel = "m"\n'
            'strategy = "single-session"\neffort = "low"\n'
            '[tools]\nsource = "none"\nallowed = ["Read"]\n'
            '[context]\ninject = "note.md"\n',
            encoding="utf-8",
        )

    def _fake_claude_probe(self) -> list[str]:
        """The arms the Claude probe was asked about; nothing is spawned for any of them."""
        seen: list[str] = []

        class _Probe:
            def observe(self, scenario):
                seen.append(scenario.name)
                return _empty_observation("a fake Claude probe")

        spec = dataclasses.replace(
            registry.ADAPTERS["claude-cli"], make_arming_probe=lambda **_: _Probe()
        )
        self.patch(mock.patch.dict(registry.ADAPTERS, {"claude-cli": spec}))
        return seen

    def test_verify_arming_probes_nothing_when_an_opencode_refusal_is_certain(self):
        seen = self._fake_claude_probe()
        nudge = self.data / "scenarios" / "nudge.toml"
        declared = nudge.read_text(encoding="utf-8")
        missing = str(self.root / "no-such-opencode")
        cases = {
            "no providers file": ({"FATHOM_OPENCODE_PROVIDERS": ""}, "stub", "is not set"),
            "a missing executable": ({"FATHOM_OPENCODE_BINARY": missing}, "stub", "is not a file"),
            "an arm no provider declares": ({}, "other", "names provider 'other'"),
        }
        # The arms are read in the order of their file names.
        for claude in ("a-claude", "z-claude"):
            self._claude_arm(claude)
            for case, (env, model, expected) in cases.items():
                nudge.write_text(declared.replace('"stub/', f'"{model}/'), encoding="utf-8")
                seen.clear()
                spawn = RecordingSpawn()
                with self.subTest(case=case, claude=claude), mock.patch.dict(os.environ, env):
                    code, text = self._call(spawn, "verify-arming")
                    self.assertEqual(code, EXIT_UNARMED, text)
                    self.assertIn("no probe was spawned; arming is UNKNOWN", text)
                    self.assertIn(expected, text)
                    self.assertEqual((seen, spawn.versions, spawn.calls), ([], [], []))
            (self.data / "scenarios" / f"{claude}.toml").unlink()

    def test_verify_arming_probes_both_adapters_when_nothing_is_refused(self):
        seen = self._fake_claude_probe()
        self._claude_arm("a-claude")
        spawn = RecordingSpawn()
        code, text = self._call(spawn, "verify-arming")
        self.assertEqual(code, EXIT_UNARMED, "the fake Claude probe arms nothing: " + text)
        self.assertEqual((seen, len(spawn.calls)), (["a-claude"], 1))
        self.assertNotIn("no probe was spawned", text)

    def test_verify_arming_of_claude_arms_alone_says_what_it_said(self):
        seen = self._fake_claude_probe()
        (self.data / "scenarios" / "nudge.toml").unlink()
        self._claude_arm("z-claude")
        self._claude_arm("a-claude")
        code, text = self._call(RecordingSpawn(), "verify-arming")
        self.assertEqual(code, EXIT_UNARMED, text)
        self.assertEqual(seen, ["a-claude", "z-claude"])
        first, rest = text.split("\n", 1)
        self.assertTrue(first.startswith("verify-arming: 2 arm(s) in "), first)
        failed = (
            "    [FAIL] (probe) arming probe spawn completed\n"
            "           probe spawn failed: a fake Claude probe \u2014 arming is UNKNOWN, "
            "which is not the same as armed\n"
        )
        self.assertEqual(
            rest,
            "  a-claude: context\n  z-claude: context\n"
            "\nspawning one cheap probe per declaring arm...\n\n"
            f"  a-claude:\n{failed}  z-claude:\n{failed}"
            "\nARMING RESULT: SOME ARMS ARE NOT ARMED\n",
        )


if __name__ == "__main__":
    unittest.main()
