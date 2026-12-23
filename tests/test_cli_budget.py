"""The per-spawn budget cap is threadable from the CLI to the runner.

The runner's ``default_max_budget_usd`` (5.0) was once unreachable from ``fathom run``,
so there was no way to set the cap from a pilot's observed cost. These stub-only tests
(no spawn) assert the value reaches ``ClaudeCliRunner`` and that omitting the flag
preserves the 5.0 default.
"""

import dataclasses
import json
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from fathom.cli import _default_runner_factory  # noqa: E402
from fathom.scenario import load_scenario, resolve_scenario  # noqa: E402


class _Resolver:
    def resolve_model_id(self, model):
        return None

    def resolve_tool_repo_sha(self, repo):
        return "x"

    def build_tool_invocation_cmd(self, repo):
        return "x"

    def resolve_plugin_meta(self, plugin_dir):
        return ("n", "v", "s")


def _scenario():
    sc_file = REPO / "tests" / "fixtures" / "scenarios" / "bare.toml"
    return resolve_scenario(load_scenario(sc_file), _Resolver())


class TestBudgetCapThreading(unittest.TestCase):
    def test_flag_value_reaches_the_runner(self):
        runner = _default_runner_factory(_scenario(), max_budget_usd=1.5)
        self.assertEqual(runner.default_max_budget_usd, 1.5)

    def test_omitting_preserves_the_5_dollar_default(self):
        runner = _default_runner_factory(_scenario())
        self.assertEqual(runner.default_max_budget_usd, 5.0)

    def test_the_planned_ceiling_is_computed_from_the_cap_that_will_bind(self):
        """The plan's ceiling must move when the cap moves, or it is not a ceiling.

        `--max-budget-usd` is per-spawn, so a value above the default LOOSENS the only
        runaway guard. While the ceiling was a hardcoded $2/trial it printed the same
        total either way, and a 20x loosening read in the plan as a rail.
        """
        from fathom.cli import _DEFAULT_SPAWN_BUDGET_USD

        self.assertEqual(
            _DEFAULT_SPAWN_BUDGET_USD,
            _default_runner_factory(_scenario()).default_max_budget_usd,
            "the mirrored default drifted from the adapter's real cap",
        )

    def test_the_mirrored_default_is_the_registered_one(self):
        from fathom.adapters.registry import ADAPTERS
        from fathom.cli import _DEFAULT_SPAWN_BUDGET_USD

        self.assertEqual(_DEFAULT_SPAWN_BUDGET_USD, ADAPTERS["claude-cli"].default_spawn_cap_usd)


class TestCeilingByAdapter(unittest.TestCase):
    """The plan counts only caps an adapter enforces, and names the adapters that have none."""

    def setUp(self):
        import tempfile

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def _register(self, **caps):
        from unittest import mock

        from fathom.adapters.registry import ADAPTERS

        patch = mock.patch.dict(
            ADAPTERS,
            {
                name: dataclasses.replace(
                    ADAPTERS["claude-cli"],
                    name=name,
                    enforces_spawn_cap=cap is not None,
                    default_spawn_cap_usd=cap,
                )
                for name, cap in caps.items()
            },
        )
        patch.start()
        self.addCleanup(patch.stop)

    def _plan(self, *adapters, **kw):
        import io

        from fathom.cli import run_matrix
        from fathom.taskbank import Bank, Task

        task = Task(
            id="t",
            instruction="x",
            limits={},
            verify={"entry": "verify.py"},
            task_dir=self.root,
        )
        arms = [
            dataclasses.replace(
                _scenario(), name=f"arm{i}", adapter=adapter, config_hash=f"{i}" * 64
            )
            for i, adapter in enumerate(adapters)
        ]
        out = io.StringIO()
        code = run_matrix(
            Bank(name="b", dataset_version="v1", tasks=[task], holdout=[]),
            arms,
            1,
            dry_run=True,
            ledger_dir=self.root / "ledger",
            out=out,
            **kw,
        )
        self.assertEqual(code, 0)
        return out.getvalue()

    def test_an_uncapped_adapter_adds_nothing_to_the_ceiling_and_is_named_once(self):
        self._register(uncapped=None)
        for cap, ceiling in ((None, "$5.00"), (2.0, "$2.00")):
            with self.subTest(max_budget_usd=cap):
                text = self._plan("claude-cli", "uncapped", "uncapped", max_budget_usd=cap)
                self.assertIn(
                    f"planned:  3 trials (0 already done)  ceiling: {ceiling} "
                    "(leaves out 2 trials without a cap)\n",
                    text,
                )
                (line,) = [ln for ln in text.splitlines() if "no per-spawn cap" in ln]
                self.assertEqual(
                    line,
                    "uncapped arms: no per-spawn cap is enforced; "
                    "the dollar ceiling leaves them out",
                )

    def test_an_adapter_held_to_loopback_providers_says_that_instead(self):
        text = self._plan("claude-cli", "opencode-cli")
        self.assertIn("ceiling: $5.00 (leaves out 1 trials without a cap)\n", text)
        (line,) = [ln for ln in text.splitlines() if "no per-spawn cap" in ln]
        self.assertEqual(
            line,
            "opencode-cli arms: no per-spawn cap is enforced; "
            "this release runs them only against loopback providers",
        )

    def test_the_ceiling_leaves_out_only_trials_that_are_planned(self):
        self.assertIn(
            "planned:  1 trials (0 already done)  ceiling: $5.00\n",
            self._plan("claude-cli", "opencode-cli", limit=1),
        )
        self.assertIn(
            "ceiling: $0.00 (leaves out 1 trials without a cap)\n", self._plan("opencode-cli")
        )

    def test_one_more_repeat_says_what_its_ceiling_leaves_out(self):
        for adapters, ceiling in (
            (("claude-cli",), "ceiling $5.00 for 1 trials"),
            (
                ("claude-cli", "opencode-cli"),
                "ceiling $5.00 (leaves out 1 trials without a cap) for 2 trials",
            ),
        ):
            self._complete(len(adapters))
            with self.subTest(adapters=adapters):
                self.assertIn(
                    f"\none more repeat: {ceiling} (one per arm and task); plan it with "
                    "--repeats 2\n",
                    self._plan(*adapters),
                )

    def _complete(self, arms):
        import fathom.ledger as ledger

        for i in range(arms):
            row = {"kind": "trial", "bank": "b", "dataset_version": "v1", "task_id": "t"}
            row |= {"config_hash": f"{i}" * 64, "repeat": 0, "status": "completed"}
            row |= {"tool_git_sha": "", "cli_version": "", "pin_level": "strong"}
            ledger.append_record("b", row, ledger_dir=self.root / "ledger")

    def test_a_capped_adapter_is_priced_at_its_own_default(self):
        self._register(cheap=0.5)
        self.assertIn("ceiling: $5.50", self._plan("claude-cli", "cheap"))
        self.assertIn("ceiling: $4.00", self._plan("claude-cli", "cheap", max_budget_usd=2.0))

    def test_a_claude_plan_says_nothing_about_caps(self):
        self.assertNotIn("per-spawn cap", self._plan("claude-cli"))


class TestZeroCapIsHonoured(unittest.TestCase):
    """A cap of 0 is the most restrictive request there is, and it was the one dropped.

    ``if max_budget_usd:`` is false for 0, so "spend nothing on this spawn" fell through
    to the adapter's $5 default — the one value where a silent fallback costs money.
    """

    def _argv(self, cap):
        from fathom.adapters.claude_cli import build_command

        return build_command(
            model="m", effort="high", max_turns=1, max_budget_usd=cap, allowed_tools=()
        )

    def test_a_zero_cap_reaches_the_spawn(self):
        argv = self._argv(0)
        self.assertIn("--max-budget-usd", argv, "a 0 cap was silently dropped")
        self.assertEqual(argv[argv.index("--max-budget-usd") + 1], "0")

    def test_an_ordinary_cap_still_reaches_the_spawn(self):
        argv = self._argv(2.5)
        self.assertEqual(argv[argv.index("--max-budget-usd") + 1], "2.5")


class TestSpendRailFlags(unittest.TestCase):
    """Two spellings for the per-spawn cap, and a separate per-invocation rail."""

    def _parse(self, *argv):
        from fathom.cli import _build_parser

        return _build_parser().parse_args(["run", "b", *argv])

    def test_the_rail_is_a_separate_flag_from_the_per_spawn_cap(self):
        args = self._parse("--max-spawn-usd", "2", "--max-run-usd", "30")
        self.assertEqual(args.max_spawn_usd, 2.0)
        self.assertEqual(args.max_run_usd, 30.0)
        self.assertIsNone(args.legacy_max_budget_usd)

    def test_the_legacy_spelling_parses_into_its_own_dest(self):
        """It must keep working: it appears in published reports and in hashed plugin trees,
        where an edit would fork a committed ledger's resume key."""
        args = self._parse("--max-budget-usd", "3")
        self.assertEqual(args.legacy_max_budget_usd, 3.0)
        self.assertIsNone(args.max_spawn_usd)

    def test_both_spellings_land_in_distinct_dests_so_neither_silently_wins(self):
        args = self._parse("--max-spawn-usd", "2", "--max-budget-usd", "9")
        self.assertEqual((args.max_spawn_usd, args.legacy_max_budget_usd), (2.0, 9.0))


# ---------------------------------------------------------------------------
# Expected spend beside the ceiling (FATH-B80)
# ---------------------------------------------------------------------------


def _expected_lines(text: str) -> list[str]:
    return [ln for ln in text.splitlines() if ln.startswith("expected:")]


class TestExpectedSpend(unittest.TestCase):
    """The plan prints what a trial has cost in this ledger, beside the worst-case ceiling.

    Information only: the money rail stays on observed spend, so nothing here changes an
    exit code, and the ``planned:`` line (which the acceptance harness matches) is untouched.
    """

    BANK = "hist-bank"

    def setUp(self):
        import shutil
        import tempfile

        self._tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self._tmp, True)
        self.ledger_dir = self._tmp / "ledger"
        self.tasks = [self._task("task-1"), self._task("task-2")]

    def _task(self, task_id):
        from fathom.taskbank import Task

        return Task(
            id=task_id,
            instruction="do it",
            limits={},
            verify={"entry": "verify.py"},
            task_dir=self._tmp,
        )

    def _scenario(
        self,
        strategy="single-session",
        model="example-model",
        config_hash="a" * 64,
        adapter="claude-cli",
    ):
        from fathom.scenario import LimitsOverride, ResolvedScenario, ToolsConfig

        return ResolvedScenario(
            name="bare",
            config_hash=config_hash,
            adapter=adapter,
            model=model,
            strategy=strategy,
            effort="high",
            tools=ToolsConfig(source="none"),
            limits=LimitsOverride(),
            model_id=None,
            tool_repo_sha=None,
            tool_invocation_cmd=None,
        )

    def _append(self, row):
        import fathom.ledger as ledger

        ledger.append_record(self.BANK, row, ledger_dir=self.ledger_dir)

    def _trial(
        self,
        task_id,
        costs,
        *,
        status="completed",
        strategy="single-session",
        model="example-model",
        repeat=0,
        config_hash="b" * 64,
        preimage=True,
        sources=None,
        adapter=None,
    ):
        """One recorded trial: a run row per entry of `costs`, then the trial row."""
        key = {
            "bank": self.BANK,
            "task_id": task_id,
            "repeat": repeat,
            "dataset_version": "v1",
            "config_hash": config_hash,
            "tool_git_sha": "x",
            "cli_version": "1.0",
            "pin_level": "strong",
        }
        fields = {"strategy": strategy, "model": model}
        if adapter is not None:
            fields["adapter"] = adapter
        pre = json.dumps(fields) if preimage else ""
        for i, cost in enumerate(costs):
            self._append(
                {
                    **key,
                    "kind": "run",
                    "usage": {},
                    "turns": 1,
                    "duration": 1.0,
                    "exit_code": 0,
                    "cost_usd_est": cost,
                    "cost_source": (sources or {}).get(i, "reported"),
                    "config_preimage": pre,
                }
            )
        self._append({**key, "kind": "trial", "status": status, "config_preimage": pre})

    def _history(self):
        self._trial("old-1", [0.10])
        self._trial("old-2", [0.05, 0.15])
        self._trial("old-3", [0.40])

    def _plan(self, scenarios=None, **kw):
        import io

        from fathom.cli import run_matrix
        from fathom.taskbank import Bank

        bank = Bank(name=self.BANK, dataset_version="v1", tasks=self.tasks, holdout=[])
        out = io.StringIO()
        code = run_matrix(
            bank,
            scenarios or [self._scenario()],
            2,
            dry_run=True,
            ledger_dir=self.ledger_dir,
            out=out,
            **kw,
        )
        return code, out.getvalue()

    def test_median_n_and_expected_spend_from_the_ledgers_own_trials(self):
        self._history()
        code, text = self._plan()
        self.assertEqual(code, 0)
        (line,) = _expected_lines(text)
        self.assertEqual(
            line,
            "expected: ~$0.80 for 4 planned trials (median per trial from 3 completed "
            "trials in this ledger: single-session $0.20 n=3); an estimate, not a cap",
        )

    def test_it_sits_after_the_planned_line_and_never_inside_it(self):
        self._history()
        _, text = self._plan()
        lines = text.splitlines()
        planned = next(i for i, ln in enumerate(lines) if ln.startswith("planned:"))
        self.assertNotIn("expected", lines[planned])
        self.assertTrue(lines[planned + 1].startswith("expected:"))

    def test_the_replication_line_follows_the_expected_line(self):
        self._history()
        _, text = self._plan()
        lines = text.splitlines()
        expected = next(i for i, ln in enumerate(lines) if ln.startswith("expected:"))
        self.assertTrue(lines[expected + 1].startswith("replication: "), lines)

    def test_a_trial_with_a_run_that_reported_no_cost_is_excluded(self):
        """FATH-B79: a missing cost is not free, so the trial leaves the median out."""
        self._history()
        self._trial("old-4", [0.01, 0.0], sources={1: "none"})
        _, text = self._plan()
        (line,) = _expected_lines(text)
        self.assertIn("single-session $0.20 n=3", line)

    def test_errored_and_voided_trials_are_excluded(self):
        self._history()
        self._trial("old-4", [9.0], status="errored")
        self._trial("old-5", [9.0])
        self._append(
            {
                "kind": "void",
                "bank": self.BANK,
                "task_id": "old-5",
                "repeat": 0,
                "dataset_version": "v1",
                "config_hash": "b" * 64,
                "scenario": "bare",
                "reason": "instrument defect",
            }
        )
        _, text = self._plan()
        (line,) = _expected_lines(text)
        self.assertIn("single-session $0.20 n=3", line)

    def test_a_retried_trial_counts_only_the_completed_attempt(self):
        """An errored attempt's spawns are not part of what the retry cost."""
        self._history()
        self._trial("old-4", [9.0], status="errored")
        self._trial("old-4", [0.20])
        _, text = self._plan()
        (line,) = _expected_lines(text)
        self.assertIn("single-session $0.20 n=4", line)

    def test_a_trial_with_no_run_rows_is_skipped(self):
        self._history()
        self._trial("old-4", [])
        _, text = self._plan()
        (line,) = _expected_lines(text)
        self.assertIn("single-session $0.20 n=3", line)

    def test_an_empty_ledger_prints_no_expected_line(self):
        code, text = self._plan()
        self.assertEqual(code, 0)
        self.assertEqual(_expected_lines(text), [])

    def test_nothing_planned_prints_no_expected_line(self):
        self._history()
        _, text = self._plan(limit=0)
        self.assertEqual(_expected_lines(text), [])

    def test_history_changes_neither_the_exit_code_nor_the_planned_line(self):
        code_without, without = self._plan()
        self._history()
        code_with, with_history = self._plan()
        self.assertEqual(code_without, code_with)

        def planned(text):
            return next(ln for ln in text.splitlines() if ln.startswith("planned:"))

        self.assertEqual(planned(without).encode(), planned(with_history).encode())
        self.assertEqual(
            [ln for ln in with_history.splitlines() if not ln.startswith("expected:")],
            without.splitlines(),
        )

    def test_a_row_without_a_preimage_joins_a_resolved_scenario_by_config_hash(self):
        for i, cost in enumerate((0.10, 0.20, 0.40)):
            self._trial(f"old-{i}", [cost], preimage=False, config_hash="a" * 64)
        _, text = self._plan()
        (line,) = _expected_lines(text)
        self.assertIn("single-session $0.20 n=3", line)

    def test_a_row_with_neither_preimage_nor_scenario_is_skipped(self):
        self._trial("old-1", [0.50], preimage=False, config_hash="c" * 64)
        _, text = self._plan()
        self.assertEqual(_expected_lines(text), [])

    def test_a_model_with_five_trials_gets_its_own_median(self):
        for i in range(5):
            self._trial(f"m-{i}", [0.40], model="example-model")
        for i in range(6):
            self._trial(f"o-{i}", [0.10], model="other-model")
        _, text = self._plan()
        (line,) = _expected_lines(text)
        self.assertIn("single-session $0.10 n=11", line)
        self.assertIn("single-session/example-model $0.40 n=5", line)
        self.assertIn("expected: ~$1.60 for 4 planned trials", line)

    def test_a_model_with_four_trials_falls_back_to_the_strategy_median(self):
        for i in range(4):
            self._trial(f"m-{i}", [0.40], model="example-model")
        for i in range(6):
            self._trial(f"o-{i}", [0.10], model="other-model")
        _, text = self._plan()
        (line,) = _expected_lines(text)
        self.assertNotIn("single-session/example-model", line)
        self.assertIn("single-session $0.10 n=10", line)
        self.assertIn("expected: ~$0.40 for 4 planned trials", line)

    def test_a_planned_strategy_with_no_history_is_named_not_priced(self):
        self._history()
        scenarios = [
            self._scenario(),
            self._scenario(strategy="nudge", config_hash="d" * 64),
        ]
        _, text = self._plan(scenarios)
        (line,) = _expected_lines(text)
        self.assertIn("expected: ~$0.80 for 4 planned trials", line)
        self.assertIn("no history for strategy nudge (4 planned trials)", line)
        self.assertTrue(line.endswith("an estimate, not a cap"))

    def test_history_for_no_planned_strategy_prices_nothing(self):
        self._history()
        _, text = self._plan([self._scenario(strategy="nudge", config_hash="d" * 64)])
        (line,) = _expected_lines(text)
        self.assertNotIn("~$", line)
        self.assertIn("no history for strategy nudge (4 planned trials)", line)

    def _opencode_history(self):
        for i in range(6):
            self._trial(f"free-{i}", [0.0], adapter="opencode-cli", config_hash="e" * 64)

    def _opencode_scenario(self):
        return self._scenario(adapter="opencode-cli", config_hash="e" * 64)

    def test_the_history_of_another_adapter_does_not_price_a_claude_arm(self):
        self._history()
        _, alone = self._plan()
        self._opencode_history()
        _, beside = self._plan()
        self.assertEqual(_expected_lines(beside), _expected_lines(alone))
        self.assertIn("~$0.80 for 4", beside)

    def test_nor_does_a_claude_history_price_another_adapters_arm(self):
        self._history()
        _, text = self._plan([self._opencode_scenario()])
        self.assertEqual(_expected_lines(text), [])

    def test_each_adapter_is_priced_from_its_own_trials_and_named(self):
        self._history()
        self._opencode_history()
        _, text = self._plan([self._scenario(), self._opencode_scenario()])
        (line,) = _expected_lines(text)
        self.assertEqual(
            line,
            "expected: ~$0.80 for 8 planned trials (median per trial from 9 completed trials "
            "in this ledger: single-session $0.20 n=3; single-session on opencode-cli $0.00 n=6; "
            "single-session/example-model on opencode-cli $0.00 n=6); an estimate, not a cap",
        )

    def test_an_adapter_without_history_is_named_not_priced(self):
        self._history()
        _, text = self._plan([self._scenario(), self._opencode_scenario()])
        (line,) = _expected_lines(text)
        self.assertIn("expected: ~$0.80 for 4 planned trials", line)
        self.assertIn(
            "no history for strategy single-session on opencode-cli (4 planned trials)", line
        )

    def test_a_row_without_a_preimage_takes_the_adapter_of_its_scenario(self):
        self._history()
        for i in range(3):
            self._trial(f"free-{i}", [0.0], preimage=False, config_hash="e" * 64)
        _, text = self._plan([self._scenario(), self._opencode_scenario()])
        (line,) = _expected_lines(text)
        self.assertIn("single-session $0.20 n=3;", line)
        self.assertIn("single-session on opencode-cli $0.00 n=3)", line)

    def test_a_row_whose_adapter_is_not_a_known_one_ran_on_claude(self):
        """Nothing checked the value when such a row was written, and `claude` ran the arm."""
        self._history()
        for value in ("claude", "", ["claude-cli"]):
            self._trial(f"odd-{value}", [0.20], adapter=value)
        _, text = self._plan()
        (line,) = _expected_lines(text)
        self.assertIn("single-session $0.20 n=6;", line)


if __name__ == "__main__":
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromModule(sys.modules[__name__])
    sys.exit(0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1)
