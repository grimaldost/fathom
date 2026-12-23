"""The adapter registry: what each adapter can do, and which arms it refuses.

Stdlib-runnable: ``python tests/test_registry.py``. No test spawns anything or reads a
credential: a runner is built and its attributes are read, never executed.
"""

from __future__ import annotations

import contextlib
import dataclasses
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# Allow `python tests/test_registry.py` from the project root.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from fathom.adapters import registry
from fathom.adapters.claude_cli import ClaudeCliRunner, make_claude_runner
from fathom.armingprobe import RealArmingProbe
from fathom.cli import _default_runner_factory, _DefaultResolver
from fathom.scenario import (
    ContextConfig,
    EnvConfig,
    LimitsOverride,
    PluginsConfig,
    ResolvedScenario,
    SettingsConfig,
    ToolsConfig,
    load_scenario,
    resolve_scenario,
)
from fathom.smoke import RealProbes

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "scenarios"


def _arm(**fields) -> ResolvedScenario:
    base: dict = {
        "name": "arm",
        "adapter": "claude-cli",
        "model": "m",
        "strategy": "single-session",
        "effort": "high",
        "tools": ToolsConfig(source="none", allowed=("Read",)),
        "limits": LimitsOverride(),
        "model_id": None,
        "tool_repo_sha": None,
        "tool_invocation_cmd": None,
        "config_hash": "a" * 64,
    }
    return ResolvedScenario(**{**base, **fields})


def _spec(name: str = "other-cli", **fields) -> registry.AdapterSpec:
    """A test adapter that supports nothing optional and is given no probe."""
    base: dict = {
        "name": name,
        "make_runner": lambda scenario, **kw: None,
        "supports": frozenset(),
        "enforces_spawn_cap": False,
        "default_spawn_cap_usd": None,
        "needs_claude_seat": False,
        "preflight": None,
        "make_arming_probe": None,
        "make_smoke_probes": None,
        "provider_rule": None,
    }
    return registry.AdapterSpec(**{**base, **fields})


def _registered(*specs: registry.AdapterSpec):
    return mock.patch.dict(registry.ADAPTERS, {spec.name: spec for spec in specs})


class TestRegistry(unittest.TestCase):
    def test_the_known_adapters(self):
        self.assertEqual(set(registry.KNOWN_ADAPTERS), {"claude-cli", "opencode-cli"})

    def test_what_the_claude_adapter_declares(self):
        spec = registry.ADAPTERS["claude-cli"]
        self.assertEqual(spec.name, "claude-cli")
        self.assertIs(spec.make_runner, make_claude_runner)
        self.assertEqual(
            set(spec.supports), {"context", "plugins", "settings", "env", "tool_specifiers"}
        )
        self.assertIs(spec.enforces_spawn_cap, True)
        self.assertEqual(spec.default_spawn_cap_usd, 5.0)
        self.assertIs(spec.needs_claude_seat, True)
        self.assertIsNone(spec.preflight)
        self.assertIs(spec.make_arming_probe, RealArmingProbe)
        self.assertIs(spec.make_smoke_probes, RealProbes)
        self.assertIsNone(spec.provider_rule)

    def test_every_entry_is_registered_under_its_own_name(self):
        for name, spec in registry.ADAPTERS.items():
            with self.subTest(adapter=name):
                self.assertEqual(spec.name, name)
                self.assertLessEqual(set(spec.supports), set(registry.SCENARIO_TABLES))

    def test_a_spec_cannot_be_changed_in_place(self):
        with self.assertRaises(dataclasses.FrozenInstanceError):
            registry.ADAPTERS["claude-cli"].needs_claude_seat = False

    def test_adapter_for_returns_the_arms_spec(self):
        self.assertIs(registry.adapter_for(_arm()), registry.ADAPTERS["claude-cli"])

    def test_adapter_for_refuses_an_unknown_value_naming_it_and_the_known_ones(self):
        # A TOML value of another type reaches the arm as it is written.
        for value in ("nope", "claude", "", "Claude-CLI", 3, ["claude-cli"]):
            with self.subTest(adapter=value), self.assertRaises(ValueError) as cm:
                registry.adapter_for(_arm(adapter=value))
            self.assertIn(repr(value), str(cm.exception))
            self.assertIn("claude-cli", str(cm.exception))

    def test_a_registered_adapter_is_known(self):
        with _registered(_spec()):
            self.assertIn("other-cli", registry.KNOWN_ADAPTERS)
            self.assertEqual(registry.adapter_for(_arm(adapter="other-cli")).name, "other-cli")


# One arm field per name in SCENARIO_TABLES that declares it.
DECLARING = {
    "context": {"context": ContextConfig(inject="note.md")},
    "plugins": {"plugins": PluginsConfig(mount=("plugin",))},
    "settings": {"settings": SettingsConfig(inject="settings.json")},
    "env": {"env": EnvConfig(vars=(("MODE", "strict"),))},
    "tool_specifiers": {"tools": ToolsConfig(source="none", allowed=("Read", "Bash(python:*)"))},
}


class TestRefusal(unittest.TestCase):
    """`refusal` is the sentence `run` and `verify-arming` print for an arm they refuse."""

    def test_a_claude_arm_may_declare_every_table(self):
        self.assertIsNone(registry.refusal(_arm()))
        for table, fields in DECLARING.items():
            with self.subTest(table=table):
                self.assertIsNone(registry.refusal(_arm(**fields)))

    def test_an_unknown_adapter_is_refused_by_arm_value_and_known_ones(self):
        text = registry.refusal(_arm(name="typo", adapter="nope"))
        self.assertEqual(
            text, "scenario 'typo' has unknown adapter 'nope'; known: claude-cli, opencode-cli"
        )

    def test_each_table_the_adapter_does_not_support_is_refused(self):
        self.assertEqual(set(DECLARING), set(registry.SCENARIO_TABLES))
        for table, fields in DECLARING.items():
            others = frozenset(registry.SCENARIO_TABLES) - {table}
            arm = _arm(adapter="other-cli", **fields)
            with self.subTest(table=table):
                with _registered(_spec(supports=others)):
                    text = registry.refusal(arm)
                assert text is not None
                self.assertIn("'arm'", text)
                self.assertIn("'other-cli'", text)
                self.assertIn(f"declares {table}, which", text)
                self.assertIn(f"supported: {', '.join(sorted(others))}", text)
                with _registered(_spec(supports=frozenset({table}))):
                    self.assertIsNone(registry.refusal(arm))

    def test_an_adapters_own_reason_is_given_once_its_tables_are_fine(self):
        spec = _spec(supports=frozenset({"env"}), arm_refusal=lambda sc: f"{sc.name}: no such tool")
        with _registered(spec):
            self.assertEqual(registry.refusal(_arm(adapter="other-cli")), "arm: no such tool")
            text = registry.refusal(_arm(adapter="other-cli", **DECLARING["context"]))
            self.assertIn("declares context", text or "")
        with _registered(_spec(arm_refusal=lambda sc: None)):
            self.assertIsNone(registry.refusal(_arm(adapter="other-cli")))

    def test_a_disallowed_specifier_counts_and_a_plain_tool_name_does_not(self):
        disallowed = ToolsConfig(source="none", allowed=("Read",), disallowed=("Bash(rm:*)",))
        plain = ToolsConfig(source="none", allowed=("Read", "mcp__srv__call"), disallowed=("Bash",))
        with _registered(_spec()):
            text = registry.refusal(_arm(adapter="other-cli", tools=disallowed))
            self.assertIn("declares tool_specifiers", text or "")
            self.assertIn("supported: none", text or "")
            self.assertIsNone(registry.refusal(_arm(adapter="other-cli", tools=plain)))

    def test_a_tool_rule_that_is_not_a_string_is_refused_in_either_list(self):
        for rule in (1, True, ["Read"], {"tool": "Read"}):
            for field in ("allowed", "disallowed"):
                tools = ToolsConfig(source="none", **{field: ("Read", rule)})
                with self.subTest(rule=rule, field=field):
                    self.assertEqual(
                        registry.refusal(_arm(tools=tools)),
                        f"scenario 'arm' has a tool rule that is not a string in [tools]: {rule!r}",
                    )


class TestClaudeRunner(unittest.TestCase):
    """The registered factory builds the runner `fathom run` has always built."""

    def _build(self, scenario, **kw):
        kw = {"max_budget_usd": None, "credential_store": None, **kw}
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            runner = registry.ADAPTERS["claude-cli"].make_runner(scenario, **kw)
        return runner, err.getvalue()

    def test_the_runner_carries_the_arms_declarations(self):
        store = object()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "note.md").write_text("a note\n", encoding="utf-8")
            (root / "settings.json").write_text("{}\n", encoding="utf-8")
            (root / "plugin").mkdir()
            (root / "plugin" / "file").write_text("x", encoding="utf-8")
            arm = _arm(
                tools=ToolsConfig(source="none", allowed=("Read", "Edit"), disallowed=("Bash",)),
                context=ContextConfig(inject=str(root / "note.md")),
                settings=SettingsConfig(inject=str(root / "settings.json")),
                plugins=PluginsConfig(mount=(str(root / "plugin"),)),
            )
            runner, err = self._build(arm, credential_store=store)
            self.assertIsInstance(runner, ClaudeCliRunner)
            expected = ClaudeCliRunner(
                allowed_tools=("Read", "Edit"),
                disallowed_tools=("Bash",),
                append_system_prompt_file=str(root / "note.md"),
                plugin_dirs=(str(root / "plugin"),),
                stage_files=True,
                settings_file=str(root / "settings.json"),
                credential_store=store,
            )
        self.assertEqual(vars(runner), vars(expected))
        self.assertIs(runner.stage_files, True)
        self.assertEqual(runner.default_max_budget_usd, 5.0)
        self.assertEqual(err, "")

    def test_a_given_cap_reaches_the_runner_zero_included(self):
        for cap in (0, 1.5, 50.0):
            with self.subTest(cap=cap):
                runner, _ = self._build(_arm(), max_budget_usd=cap)
                self.assertEqual(runner.default_max_budget_usd, cap)

    def test_the_warnings_for_an_arm_that_would_spawn_untreated(self):
        arm = _arm(
            tools=ToolsConfig(source="none"),
            context=ContextConfig(inject="missing.md"),
            settings=SettingsConfig(inject="missing.json"),
            plugins=PluginsConfig(mount=("missing-plugin",)),
        )
        _, err = self._build(arm)
        self.assertEqual(
            err,
            "WARNING: scenario 'arm' has an empty tools.allowed list; under default-deny "
            "the agent cannot read or write the workspace\n"
            "WARNING: scenario 'arm' declares context.inject but the file is "
            "missing/unreadable (missing.md); the treatment arm would spawn UN-SKILLED\n"
            "WARNING: scenario 'arm' declares settings.inject but the file is "
            "missing/unreadable (missing.json); the treatment arm would spawn UN-HOOKED\n"
            "WARNING: scenario 'arm' declares plugins.mount dir 'missing-plugin' but it is "
            "missing or empty; the treatment arm would spawn UNARMED (plugin unavailable)\n",
        )


class TestDefaultRunnerFactory(unittest.TestCase):
    """`fathom run` builds its runners through the registry."""

    def test_it_dispatches_on_the_arms_adapter(self):
        seen: list = []
        runner = object()

        def _make(scenario, *, max_budget_usd, credential_store):
            seen.append((scenario.name, max_budget_usd, credential_store))
            return runner

        store = object()
        arm = _arm(adapter="other-cli")
        for needs_seat, handed in ((True, store), (False, None)):
            seen.clear()
            spec = _spec(make_runner=_make, needs_claude_seat=needs_seat)
            with self.subTest(needs_claude_seat=needs_seat), _registered(spec):
                built = _default_runner_factory(arm, max_budget_usd=1.5, credential_store=store)
                self.assertIs(built, runner)
                self.assertEqual(seen, [("arm", 1.5, handed)])

    def test_it_builds_nothing_for_an_unknown_adapter(self):
        with self.assertRaises(ValueError) as cm:
            _default_runner_factory(_arm(adapter="nope"))
        self.assertIn("'nope'", str(cm.exception))


class TestHashesDoNotMove(unittest.TestCase):
    def test_the_fixture_arms_hash_as_the_command_line_resolves_them(self):
        """Literal values: a change to how adapters are chosen must not move a resume key."""
        known = {
            "bare.toml": "e668759295a809b33e6a08d52639eb05b5c22845dbcf5f688ca8d0f707ef9ff7",
            "treatment.toml": "d29351b93a11af3e90f448ca6e4c568e4fcbeb8973bde1a824cb925b24596002",
        }
        for filename, expected in known.items():
            with self.subTest(arm=filename):
                resolved = resolve_scenario(load_scenario(FIXTURES / filename), _DefaultResolver())
                self.assertEqual(resolved.config_hash, expected)


if __name__ == "__main__":
    unittest.main()
