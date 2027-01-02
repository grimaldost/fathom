"""What ``fathom run`` does with a spawn whose cost nobody knows (FATH-B103).

``--max-run-usd`` is a promise to whoever pays. A spawn of unknown cost (``cost_source``
``none``) weighs against it by the most it could have spent, its per-spawn cap. Where the
adapter enforces no cap there is no such figure, so the matrix stops before the next trial
unless ``--allow-unknown-cost`` was given. Every printed total that lacks a cost says that it
is a floor.

Each test runs the command line against a small data root of its own. The adapters are the
registered ones with the runner replaced by a script of outcomes, so no process starts and no
credential is read; staging and the verifier are replaced too.

Stdlib-runnable: ``python tests/test_run_ceiling_unknown_cost.py``.
"""

from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

os.environ.pop("FATHOM_HOME", None)

import fathom.cli as cli
from fathom.adapters.base import ExitStatus, RunRecord
from fathom.adapters.registry import ADAPTERS
from fathom.cli import EXIT_INFRASTRUCTURE, EXIT_OK, EXIT_RUN_BUDGET
from fathom.grading.verifier import VerifierResult

CAPPED, UNCAPPED = "claude-cli", "opencode-cli"
OPTION = "--allow-unknown-cost"


def known(usd: float = 0.25, source: str = "reported") -> RunRecord:
    return RunRecord(status=ExitStatus.OK, num_turns=1, cost_usd_est=usd, cost_source=source)


def unknown(part: float = 0.0, status: ExitStatus = ExitStatus.OK) -> RunRecord:
    """A spawn whose cost is not known; *part* is what was seen of it."""
    return RunRecord(status=status, num_turns=1, cost_usd_est=part, cost_source="none")


class Result:
    """The exit code of one invocation and what it printed."""

    def __init__(self, code: int, text: str) -> None:
        self.code, self.text = code, text
        lines = text.splitlines()
        self.done = [ln for ln in lines if ln.startswith("trial done:")]
        summaries = [ln for ln in lines if ln.startswith("run summary:")]
        self.summary = summaries[0] if summaries else ""
        # What stands between the last trial's line and the summary: why the run stopped.
        ends = [i for i, ln in enumerate(lines) if ln.startswith(("trial done:", "run summary:"))]
        between = lines[ends[-2] + 1 : ends[-1]] if len(ends) > 1 else []
        self.halt = "\n".join(between)


class RunCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "fathom.toml").write_text("[data_root]\nschema = 1\n", encoding="utf-8")
        for task in ("t1", "t2"):
            folder = self.root / "tasks" / "b" / task
            folder.mkdir(parents=True)
            (folder / "task.toml").write_text(
                f'id = "{task}"\ninstruction = "do {task}"\n[limits]\nmax_turns = 9\n'
                '[verify]\nentry = "verify.py"\n',
                encoding="utf-8",
            )
        (self.root / "tasks" / "b" / "bank.toml").write_text(
            'name = "b"\ndataset_version = "1"\nholdout = []\n', encoding="utf-8"
        )
        (self.root / "scenarios").mkdir()
        (self.root / "ledger").mkdir()
        self.scripts: dict[str, list[RunRecord]] = {}

        @contextlib.contextmanager
        def _stage(task, base_branch):
            with tempfile.TemporaryDirectory() as d:
                yield Path(d)

        def _verify(entry, workspace, timeout_s=60):
            return VerifierResult(
                outcome="pass", criteria={"ok": True}, stdout="{}", stderr="", exit_code=0
            )

        for patch in (
            mock.patch.object(cli, "stage_task", _stage),
            mock.patch.object(cli, "run_verifier", _verify),
            mock.patch.dict(ADAPTERS, {n: self._scripted(n) for n in (CAPPED, UNCAPPED)}),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def _scripted(self, name: str, **fields):
        """The registered adapter with its runner replaced: nothing is read or started."""
        scripts = self.scripts

        def _make_runner(scenario, *, max_budget_usd, credential_store):
            class _Runner:
                def execute(self, prompt, workspace, scenario, max_turns=None):
                    outcome = scripts[scenario.name].pop(0)
                    if callable(outcome):
                        return outcome(prompt, workspace, scenario)
                    return outcome

            return _Runner()

        fields = {"make_runner": _make_runner, "needs_claude_seat": False, **fields}
        return dataclasses.replace(
            ADAPTERS[name], preflight=None, make_arming_probe=None, arm_refusal=None, **fields
        )

    def arm(self, name: str, adapter: str, *script, strategy="single-session") -> None:
        """Declare an arm and the outcomes of its spawns, in order: each a record, or a
        function of the spawn's prompt, workspace and scenario that returns one."""
        self.scripts[name] = list(script)
        allowed = "read" if adapter == UNCAPPED else "Read"
        (self.root / "scenarios" / f"{name}.toml").write_text(
            f'name = "{name}"\nadapter = "{adapter}"\nmodel = "m/m"\nstrategy = "{strategy}"\n'
            f'effort = "default"\n[tools]\nsource = "none"\nallowed = ["{allowed}"]\n',
            encoding="utf-8",
        )

    def run_bank(self, *flags: str, repeats: int = 2) -> Result:
        """``fathom run b``: every arm on t1 and t2, *repeats* times each."""
        argv = ["--home", str(self.root), "run", "b", "--repeats", str(repeats)]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = cli.main([*argv, "--no-lock", "--skip-bank-validation", *flags])
            except SystemExit as exc:
                code = exc.code
        self.assertNotIn("unrecognized arguments", err.getvalue())
        self.assertIn(code, (EXIT_OK, EXIT_INFRASTRUCTURE, EXIT_RUN_BUDGET), err.getvalue())
        return Result(code, out.getvalue())

    def assert_stopped(self, result: Result, *, after: int) -> None:
        self.assertEqual((result.code, len(result.done)), (EXIT_RUN_BUDGET, after), result.text)

    def assert_finished(self, result: Result, *, trials: int = 4) -> None:
        self.assertEqual((result.code, len(result.done)), (EXIT_OK, trials), result.text)

    def rows(self, kind: str) -> list[dict]:
        text = (self.root / "ledger" / "b.jsonl").read_text(encoding="utf-8")
        return [r for r in map(json.loads, text.splitlines()) if r["kind"] == kind]


class TestAnUnknownCostWeighsItsCap(RunCase):
    """Rule 1: where a per-spawn cap is enforced, that cap is what the spawn may have spent."""

    def test_the_adapters_default_cap_reaches_the_ceiling_exactly(self) -> None:
        self.arm("closed", CAPPED, unknown(), *[known()] * 3)
        self.assert_stopped(self.run_bank("--max-run-usd", "5"), after=1)

    def test_a_cent_more_lets_one_more_trial_start(self) -> None:
        self.arm("closed", CAPPED, unknown(), *[known()] * 3)
        self.assert_stopped(self.run_bank("--max-run-usd", "5.01"), after=2)

    def test_a_trial_that_timed_out_weighs_the_same(self) -> None:
        self.arm("closed", CAPPED, unknown(status=ExitStatus.TIMEOUT), *[known()] * 3)
        self.assert_stopped(self.run_bank("--max-run-usd", "5"), after=1)

    def test_the_cap_given_for_the_run_is_the_one_that_weighs(self) -> None:
        for spelling in ("--max-spawn-usd", "--max-budget-usd"):
            with self.subTest(spelling):
                (self.root / "ledger" / "b.jsonl").unlink(missing_ok=True)
                self.arm("closed", CAPPED, *[unknown()] * 4)
                self.assert_stopped(self.run_bank(spelling, "1", "--max-run-usd", "2"), after=2)

    def test_another_adapters_own_default_is_the_one_that_weighs(self) -> None:
        cheap = self._scripted(CAPPED, default_spawn_cap_usd=0.5)
        cheap = dataclasses.replace(cheap, name="cheap-cli")
        with mock.patch.dict(ADAPTERS, {"cheap-cli": cheap}):
            self.arm("cheap", "cheap-cli", *[unknown()] * 4)
            self.assert_stopped(self.run_bank("--max-run-usd", "1"), after=2)

    def test_a_seen_part_under_the_cap_does_not_lower_the_weight(self) -> None:
        self.arm("closed", CAPPED, *[unknown(0.25)] * 4)
        result = self.run_bank("--max-spawn-usd", "1", "--max-run-usd", "1")
        self.assert_stopped(result, after=1)

    def test_each_spawn_of_a_trial_weighs_for_itself(self) -> None:
        trials = {
            "two unknown": ((unknown(), unknown()), "2"),
            "an unknown and a known one": ((unknown(), known(0.25)), "1.25"),
            "a known one above the cap beside an unknown": ((known(3.0), unknown()), "4"),
        }
        for name, (spawns, ceiling) in trials.items():
            with self.subTest(name):
                (self.root / "ledger" / "b.jsonl").unlink(missing_ok=True)
                self.arm("twice", CAPPED, *spawns * 4, strategy="reprompt-session")
                result = self.run_bank("--max-spawn-usd", "1", "--max-run-usd", ceiling)
                self.assert_stopped(result, after=1)

    def test_the_option_does_not_change_the_weight(self) -> None:
        self.arm("closed", CAPPED, unknown(), *[known()] * 3)
        self.assert_stopped(self.run_bank("--max-run-usd", "5", OPTION), after=1)


class TestAnUnknownCostWithoutACapStops(RunCase):
    """Rule 2: with no cap there is no figure to weigh, so the matrix asks before going on."""

    def test_it_stops_before_the_next_trial_and_says_why(self) -> None:
        """However far the ceiling is. The first trial is known, the second is not."""
        self.arm("closed", CAPPED, *[known()] * 2)
        self.arm("open", UNCAPPED, known(source="configured"), unknown())
        self.arm("other", UNCAPPED, *[known(source="configured")] * 2)
        result = self.run_bank("--max-run-usd", "1000", repeats=1)
        self.assert_stopped(result, after=4)
        for word in ("open", "t2", OPTION):
            self.assertIn(word, result.halt)

    def test_a_cap_the_adapter_ignores_changes_nothing(self) -> None:
        self.arm("open", UNCAPPED, *[unknown()] * 4)
        result = self.run_bank("--max-spawn-usd", "1", "--max-run-usd", "1000")
        self.assert_stopped(result, after=1)

    def test_a_cost_known_in_part_is_unknown(self) -> None:
        self.arm("open", UNCAPPED, *[unknown(0.25)] * 4)
        self.assert_stopped(self.run_bank("--max-run-usd", "1000"), after=1)

    def test_one_unknown_spawn_of_several_is_enough(self) -> None:
        spawns = (unknown(), known(source="configured"))
        self.arm("open", UNCAPPED, *spawns * 4, strategy="reprompt-session")
        self.assert_stopped(self.run_bank("--max-run-usd", "1000"), after=1)

    def test_interleaved_it_stops_at_the_other_arms_next_trial(self) -> None:
        self.arm("closed", CAPPED, *[known()] * 4)
        self.arm("open", UNCAPPED, unknown(), *[known(source="configured")] * 3)
        result = self.run_bank("--interleave", "--max-run-usd", "1000")
        self.assert_stopped(result, after=3)
        self.assertIn("open", result.halt)
        self.assertIn("t1", result.halt)

    def test_in_a_mixed_matrix_only_the_arm_without_a_cap_stops_it(self) -> None:
        """The capped arm's unknown cost weighs, and the run goes on to the other arm."""
        self.arm("closed", CAPPED, *[unknown()] * 4)
        self.arm("open", UNCAPPED, unknown(), *[known(source="configured")] * 3)
        result = self.run_bank("--max-run-usd", "1000")
        self.assert_stopped(result, after=5)
        self.assertIn("open", result.halt)


class TestTheOptionThatLetsItGoOn(RunCase):
    """Rule 3: ``--allow-unknown-cost``."""

    def test_the_matrix_goes_on(self) -> None:
        self.arm("open", UNCAPPED, *[unknown()] * 4)
        self.assert_finished(self.run_bank("--max-run-usd", "1", OPTION))

    def test_the_seen_part_still_counts_against_the_ceiling(self) -> None:
        self.arm("open", UNCAPPED, *[unknown(0.5)] * 4)
        result = self.run_bank("--max-run-usd", "1", OPTION)
        self.assert_stopped(result, after=2)
        self.assertIn("at least $1.00", result.halt)

    def test_the_resume_command_repeats_it_when_it_was_given(self) -> None:
        flags = {"with a ceiling": ("--max-run-usd", "0.25", OPTION), "without one": (OPTION,)}
        for name, given in flags.items():
            with self.subTest(name):
                (self.root / "ledger" / "b.jsonl").unlink(missing_ok=True)
                self.arm("open", UNCAPPED, *[known()] * 4)
                resume = self.run_bank(*given).summary.partition("resume: ")[2]
                self.assertIn(OPTION, resume.split())


class TestATotalWithAHoleSaysSo(RunCase):
    """Rule 5: "at least" beside every total from the first unknown cost on."""

    def test_the_progress_lines_and_the_summary(self) -> None:
        for adapter in (CAPPED, UNCAPPED):
            with self.subTest(adapter):
                (self.root / "ledger" / "b.jsonl").unlink(missing_ok=True)
                self.arm("arm", adapter, known(), unknown(), known(), unknown(0.25))
                result = self.run_bank()
                self.assert_finished(result)
                self.assertEqual(
                    [re.search(r"(at least )?\$[\d.]+", ln)[0] for ln in result.done],
                    ["$0.25", "at least $0.25", "at least $0.50", "at least $0.75"],
                )
                self.assertIn("at least $0.75", result.summary)

    def test_the_ceilings_message_tells_the_seen_from_the_weighed(self) -> None:
        self.arm("closed", CAPPED, known(), unknown(), *[known()] * 2)
        result = self.run_bank("--max-run-usd", "5.25")
        self.assert_stopped(result, after=2)
        self.assertIn("at least $0.25", result.halt)
        self.assertIn("$5.00", result.halt, "what weighed without being seen")
        self.assertIn("at least $0.25", result.summary)

    def test_a_stop_for_want_of_a_cap_prints_no_bare_total(self) -> None:
        self.arm("open", UNCAPPED, known(0.37), unknown(), *[known()] * 2)
        result = self.run_bank("--max-run-usd", "1000")
        self.assert_stopped(result, after=2)
        self.assertNotRegex(result.halt, r"(?<!at least )\$0\.37")
        self.assertIn("at least $0.37", result.summary)

    def test_a_trial_an_infrastructure_error_stopped(self) -> None:
        """It writes no row, and it was paid for: its unknown cost makes the total a floor.
        The run ends by that error, whatever the ceiling."""
        for adapter in (CAPPED, UNCAPPED):
            with self.subTest(adapter):
                (self.root / "ledger" / "b.jsonl").unlink(missing_ok=True)
                self.arm("arm", adapter, known(), unknown(status=ExitStatus.INFRASTRUCTURE))
                result = self.run_bank("--max-run-usd", "5.25")
                self.assertEqual((result.code, len(result.done)), (EXIT_INFRASTRUCTURE, 2))
                self.assertIn("at least $0.25", result.done[1])
                self.assertIn("at least $0.25", result.summary)


class TestTheCeilingIsComparedInCents(RunCase):
    """0.70 + 0.10 is a hair under 0.80 in binary; the person who set 0.80 spent it."""

    def test_a_sum_that_falls_a_hair_short_reaches_the_ceiling(self) -> None:
        self.arm("arm", CAPPED, known(0.7), known(0.1), *[known()] * 2)
        result = self.run_bank("--max-run-usd", "0.80")
        self.assert_stopped(result, after=2)
        self.assertIn("$0.80 of $0.80", result.halt)

    def test_what_an_unknown_cost_weighs_is_in_that_sum(self) -> None:
        self.arm("arm", CAPPED, unknown(), known(0.1), *[known()] * 2)
        result = self.run_bank("--max-spawn-usd", "0.70", "--max-run-usd", "0.80")
        self.assert_stopped(result, after=2)


class TestWhatAlreadyHolds(RunCase):
    """The neighbours: known costs, no ceiling, and what an earlier invocation left."""

    def test_with_every_cost_known_the_three_lines_are_as_they_were(self) -> None:
        self.arm("arm", CAPPED, *[known()] * 4)
        result = self.run_bank("--max-run-usd", "0.5")
        self.assert_stopped(result, after=2)
        self.assertEqual(
            result.done,
            [
                "trial done: 1/4 arm/t1 r0 completed [$0.25]",
                "trial done: 2/4 arm/t1 r1 completed [$0.50]",
            ],
        )
        self.assertEqual(
            result.halt,
            "run budget reached: $0.50 of $0.50 spent this invocation — halting before the next "
            "trial. Nothing already bought is lost; re-invoke to continue from the ledger.",
        )
        self.assertEqual(
            result.summary.partition("resume: ")[0],
            f"run summary: ledger {self.root / 'ledger' / 'b.jsonl'}; completed 2, errored 0 this "
            "invocation; skipped 0 (already done); not started 2; spent $0.50 this invocation; ",
        )

    def test_a_ceiling_a_cent_above_the_known_spend_does_not_stop(self) -> None:
        self.arm("arm", CAPPED, *[known()] * 4)
        self.assert_finished(self.run_bank("--max-run-usd", "1.01"))

    def test_a_sum_a_cent_short_of_the_ceiling_does_not_stop(self) -> None:
        self.arm("arm", CAPPED, known(0.7), known(0.1), *[known(0.0)] * 2)
        self.assert_finished(self.run_bank("--max-run-usd", "0.81"))

    def test_costs_under_half_a_cent_still_add_up(self) -> None:
        """Each alone rounds to nothing. The ceiling is reached by their sum."""
        self.arm("arm", CAPPED, *[known(0.004)] * 4)
        result = self.run_bank("--max-run-usd", "0.01")
        self.assertEqual(result.code, EXIT_RUN_BUDGET, result.text)
        self.assertIn(len(result.done), (2, 3))

    def test_a_zero_somebody_reported_is_a_known_cost(self) -> None:
        for adapter in (CAPPED, UNCAPPED):
            for source in ("reported", "configured"):
                with self.subTest(adapter=adapter, source=source):
                    (self.root / "ledger" / "b.jsonl").unlink(missing_ok=True)
                    self.arm("arm", adapter, *[known(0.0, source)] * 4)
                    result = self.run_bank("--max-run-usd", "0.01")
                    self.assert_finished(result)
                    self.assertNotIn("at least $", result.text)

    def test_with_no_ceiling_an_unknown_cost_stops_nothing(self) -> None:
        self.arm("closed", CAPPED, *[unknown()] * 4)
        self.arm("open", UNCAPPED, *[unknown()] * 4)
        self.assert_finished(self.run_bank(), trials=8)

    def test_a_far_ceiling_does_not_stop_a_capped_arm(self) -> None:
        self.arm("closed", CAPPED, *[unknown()] * 4)
        self.assert_finished(self.run_bank("--max-run-usd", "1000"))

    def test_an_unknown_cost_on_the_last_trial_has_nothing_to_stop(self) -> None:
        for adapter in (CAPPED, UNCAPPED):
            with self.subTest(adapter):
                (self.root / "ledger" / "b.jsonl").unlink(missing_ok=True)
                self.arm("arm", adapter, *[known()] * 3, unknown())
                self.assert_finished(self.run_bank("--max-run-usd", "5"))

    def test_a_cap_of_zero_weighs_nothing(self) -> None:
        """Zero is a cap like another, not the absence of one: the default must not stand in."""
        self.arm("closed", CAPPED, *[unknown()] * 4)
        result = self.run_bank("--max-spawn-usd", "0", "--max-run-usd", "1")
        self.assert_finished(result)

    def test_a_seen_part_above_the_cap_weighs_itself(self) -> None:
        for cap in ("0", "1"):
            with self.subTest(cap=cap):
                (self.root / "ledger" / "b.jsonl").unlink(missing_ok=True)
                self.arm("closed", CAPPED, *[unknown(1.5)] * 4)
                result = self.run_bank("--max-spawn-usd", cap, "--max-run-usd", "3")
                self.assert_stopped(result, after=2)

    def test_the_cap_and_the_seen_part_are_not_added_up(self) -> None:
        self.arm("closed", CAPPED, *[unknown(0.75)] * 4)
        result = self.run_bank("--max-spawn-usd", "1", "--max-run-usd", "1.25")
        self.assert_stopped(result, after=2)

    def test_an_earlier_invocations_unknown_costs_stay_out(self) -> None:
        for adapter in (CAPPED, UNCAPPED):
            with self.subTest(adapter):
                (self.root / "ledger" / "b.jsonl").unlink(missing_ok=True)
                self.arm("arm", adapter, unknown(), unknown())
                self.assert_finished(self.run_bank(repeats=1), trials=2)
                self.arm("arm", adapter, known(), known())
                result = self.run_bank("--max-run-usd", "5", repeats=2)
                self.assert_finished(result, trials=2)
                self.assertNotIn("at least $", result.text)

    def test_the_resume_command_does_not_add_the_option_by_itself(self) -> None:
        self.arm("open", UNCAPPED, *[unknown()] * 4)
        result = self.run_bank("--max-run-usd", "1000")
        self.assertIn("resume: ", result.summary)
        self.assertNotIn(OPTION, result.summary)

    def test_the_ledger_keeps_what_was_seen_not_what_weighed(self) -> None:
        self.arm("closed", CAPPED, unknown(0.25), *[known()] * 3)
        self.run_bank("--max-run-usd", "5")
        row = self.rows("run")[0]
        self.assertEqual((row["cost_usd_est"], row["cost_source"]), (0.25, "none"))


if __name__ == "__main__":
    unittest.main()
