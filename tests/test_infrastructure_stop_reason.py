"""A matrix that an infrastructure error stops says why, whatever the arm's strategy.

An expired login, a spent usage limit or an executable of another release halts the matrix on
purpose, and the reason is what tells the operator what to repair. The adapter puts it in the
spawn's record. Each strategy that makes more than one spawn can meet the error at any of
them, so each of those places is covered here.

Runs the real strategies through ``run_matrix`` with a scripted runner: no process is started.
The gates are the shell's own ``exit``.

Stdlib-runnable: ``python tests/test_infrastructure_stop_reason.py``.
"""

from __future__ import annotations

import io
import os
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

os.environ.pop("FATHOM_HOME", None)

from fathom.adapters.base import ExitStatus, RunRecord
from fathom.adapters.opencode_cli import OpencodeCliRunner
from fathom.cli import EXIT_INFRASTRUCTURE, EXIT_OK, run_matrix
from fathom.grading.verifier import VerifierResult
from fathom.scenario import LimitsOverride, ResolvedScenario, ToolsConfig
from fathom.strategies import KNOWN_STRATEGIES
from fathom.taskbank import Bank, Task

REASON = "the tool gives the version 9.9.9; these arms run only on 1.2.3"
GREEN, RED = "exit 0", "exit 1"

WROTE = (ExitStatus.OK, "wrote the module")
CHANGES = (ExitStatus.OK, "VERDICT: REQUEST_CHANGES")
STOPPED = (ExitStatus.INFRASTRUCTURE, REASON)

# Where each strategy can meet the error: (strategy, the task's gate, what each spawn returns).
SINGLE = {"the only spawn": ("single-session", GREEN, [STOPPED])}
GATED = {
    "gated, the implementation": ("gated-session", GREEN, [STOPPED]),
    "gated, the first fix": ("gated-session", RED, [WROTE, STOPPED]),
    "gated, the second fix": ("gated-session", RED, [WROTE, WROTE, STOPPED]),
    "reviewed, the implementation": ("gated-review", GREEN, [STOPPED]),
    "reviewed, the fix of a red gate": ("gated-review", RED, [WROTE, STOPPED]),
    "reviewed, the review": ("gated-review", GREEN, [WROTE, STOPPED]),
    "reviewed, the changes it asked for": ("gated-review", GREEN, [WROTE, CHANGES, STOPPED]),
}
REPROMPT = {
    "reprompt, the implementation": ("reprompt-session", GREEN, [STOPPED]),
    "reprompt, the second attempt": ("reprompt-session", GREEN, [WROTE, STOPPED]),
}
EVERY_PLACE = {**SINGLE, **GATED, **REPROMPT}


class ScriptedRunner:
    """Returns the scripted outcome of each spawn, in order, and counts them."""

    def __init__(self, script) -> None:
        self.script = list(script)
        self.calls = 0

    def execute(self, prompt, workspace, scenario, max_turns=None):
        status, text = self.script[self.calls]
        self.calls += 1
        return RunRecord(status=status, result_text=text, num_turns=1, duration_s=1.0)


@contextmanager
def _stage(task, base_branch):
    with tempfile.TemporaryDirectory() as d:
        yield Path(d)


def _verifier(entry, workspace, timeout_s=60) -> VerifierResult:
    return VerifierResult(
        outcome="pass", criteria={"ok": True}, stdout='{"ok": true}', stderr="", exit_code=0
    )


class StopCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ledger_dir = self.root / "ledger"

    def run_arm(self, strategy: str, gate: str, runner, *, adapter: str = "claude-cli"):
        """``(exit code, what was printed)`` of a two-task matrix of one arm."""
        tasks = []
        for task_id in ("t1", "t2"):
            task_dir = self.root / task_id
            task_dir.mkdir(exist_ok=True)
            tasks.append(
                Task(
                    id=task_id,
                    instruction="implement it",
                    limits={},
                    verify={"entry": "verify.py"},
                    task_dir=task_dir,
                    gate={"run": gate},
                )
            )
        arm = ResolvedScenario(
            name="arm",
            adapter=adapter,
            model="stub/stub-model",
            strategy=strategy,
            effort="default",
            tools=ToolsConfig(source="none", allowed=("read",)),
            limits=LimitsOverride(),
            model_id=None,
            tool_repo_sha=None,
            tool_invocation_cmd=None,
            config_hash="a" * 64,
        )
        out = io.StringIO()
        code = run_matrix(
            Bank(name="b", dataset_version="1", tasks=tasks, holdout=[]),
            [arm],
            1,
            runner_factory=lambda sc: runner,
            stage_task_fn=_stage,
            verifier_fn=_verifier,
            skip_bank_validation=True,
            skip_arming_check=True,
            ledger_dir=self.ledger_dir,
            out=out,
        )
        return code, out.getvalue()

    def assert_reason_shown(self, places: dict) -> None:
        for place, (strategy, gate, script) in places.items():
            with self.subTest(place):
                _, output = self.run_arm(strategy, gate, ScriptedRunner(script))
                self.assertIn("infrastructure error", output)
                self.assertIn(REASON, output, "the run stopped without saying why")


class TestTheReasonIsShown(StopCase):
    def test_a_gated_or_reviewed_arm_says_why(self) -> None:
        self.assert_reason_shown(GATED)

    def test_a_reprompt_arm_says_why(self) -> None:
        self.assert_reason_shown(REPROMPT)

    def test_a_refusal_of_the_opencode_adapter_reaches_the_operator(self) -> None:
        """The real adapter, refusing before any process: no providers file is named."""
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for name in [n for n in os.environ if n.startswith("FATHOM_")]:
            del os.environ[name]

        def _never(*args, **kw):
            raise AssertionError("a process was about to start")

        for strategy in sorted(KNOWN_STRATEGIES):
            with self.subTest(strategy):
                runner = OpencodeCliRunner(
                    allowed_tools=("read",), binary=str(self.root / "opencode.exe"), spawn=_never
                )
                said = []
                execute = runner.execute

                def _listen(*args, _execute=execute, _said=said, **kw):
                    record = _execute(*args, **kw)
                    _said.append(record.result_text)
                    return record

                runner.execute = _listen
                code, output = self.run_arm(strategy, GREEN, runner, adapter="opencode-cli")
                self.assertEqual(code, EXIT_INFRASTRUCTURE)
                self.assertEqual(len(said), 1)
                self.assertTrue(said[0])
                self.assertIn(said[0], output)


class TestWhatAlreadyHolds(StopCase):
    """The neighbours: the stop itself is right, and the single-session arm says why."""

    def test_every_strategy_has_a_case(self) -> None:
        self.assertEqual({strategy for strategy, _, _ in EVERY_PLACE.values()}, KNOWN_STRATEGIES)

    def test_a_single_session_arm_says_why(self) -> None:
        self.assert_reason_shown(SINGLE)

    def test_the_matrix_stops_there_and_records_nothing(self) -> None:
        for place, (strategy, gate, script) in EVERY_PLACE.items():
            with self.subTest(place):
                runner = ScriptedRunner(script)
                code, _ = self.run_arm(strategy, gate, runner)
                self.assertEqual(code, EXIT_INFRASTRUCTURE)
                self.assertEqual(runner.calls, len(script), "no spawn follows the error")
                ledger = self.ledger_dir / "b.jsonl"
                self.assertFalse(ledger.exists() and ledger.read_text(encoding="utf-8").strip())

    def test_a_stop_with_no_reason_given_still_prints_one_line(self) -> None:
        for place, (strategy, gate, script) in EVERY_PLACE.items():
            with self.subTest(place):
                silent = [*script[:-1], (ExitStatus.INFRASTRUCTURE, "")]
                code, output = self.run_arm(strategy, gate, ScriptedRunner(silent))
                self.assertEqual(code, EXIT_INFRASTRUCTURE)
                self.assertRegex(output, r"infrastructure error: \w.* stopping matrix")

    def test_a_very_long_reason_is_not_printed_whole(self) -> None:
        for place, (strategy, gate, script) in EVERY_PLACE.items():
            with self.subTest(place):
                long = [*script[:-1], (ExitStatus.INFRASTRUCTURE, "x" * 20000)]
                _, output = self.run_arm(strategy, gate, ScriptedRunner(long))
                self.assertLess(len(output), 5000)

    def test_a_spawn_that_fails_by_itself_does_not_stop_the_matrix(self) -> None:
        failed = (ExitStatus.ERROR, REASON)
        scripts = {
            "single-session": [failed] * 2,
            "gated-session": [failed] * 2,
            "gated-review": [failed, WROTE] * 2,
            "reprompt-session": [failed, WROTE] * 2,
        }
        for strategy, script in scripts.items():
            with self.subTest(strategy):
                self.ledger_dir = self.root / f"ledger-{strategy}"
                runner = ScriptedRunner(script)
                code, output = self.run_arm(strategy, GREEN, runner)
                self.assertEqual(code, EXIT_OK)
                self.assertEqual(runner.calls, len(script), "both tasks were run")
                self.assertNotIn("infrastructure error", output)


if __name__ == "__main__":
    unittest.main()
