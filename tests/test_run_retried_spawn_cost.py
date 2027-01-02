"""A spawn the adapter tried more than once costs what all its attempts cost (FATH-B103).

The Claude adapter repeats a spawn that met a passing error, up to three times, and each
attempt has its own per-spawn cap. The record of the spawn carries the cost and the tokens of
every attempt, and the turns, the model and the text of the last, as the opencode adapter's
does. An attempt that did not say what it spent makes the cost unknown, and what the others
said stays in the number. Against ``--max-run-usd`` such a spawn weighs its cap once for each
attempt made.

The adapter is the real one with the process boundary replaced, run by ``fathom run`` itself:
what is checked is the ledger row and the printed total.

Stdlib-runnable: ``python tests/test_run_retried_spawn_cost.py``.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
import warnings
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).parent))

from test_adapter_opencode_cli import (
    OpencodeCase,
    RecordingSpawn,
    done,
    error_stream,
    step_stream,
)
from test_run_ceiling_unknown_cost import CAPPED, UNCAPPED, RunCase, known

from fathom.adapters.claude_cli import ClaudeCliRunner
from fathom.cli import EXIT_INFRASTRUCTURE

OVERLOADED = "API Error: 529 overloaded"
USAGE = {
    "input_tokens": 10,
    "output_tokens": 5,
    "cache_read_input_tokens": 100,
    "cache_creation_input_tokens": 20,
}
TOKENS = tuple(USAGE)


def init(model: str = "first-model") -> dict:
    return {"type": "system", "subtype": "init", "model": model, "claude_code_version": "9.9.9"}


def closing(usd: float, *, turns: int = 7, error: bool = False, text: str = "ok", usage=USAGE):
    return {
        "type": "result",
        "subtype": "success",
        "is_error": error,
        "num_turns": turns,
        "duration_ms": 1500,
        "result": text,
        "total_cost_usd": usd,
        "usage": usage,
    }


def exits(*events: dict, code: int = 0, stderr: str = ""):
    """An attempt whose process ended by itself after printing *events*."""
    out = "".join(json.dumps(e) + "\n" for e in events)
    return lambda argv, timeout: subprocess.CompletedProcess(argv, code, out, stderr)


def timed_out(*events: dict):
    out = "".join(json.dumps(e) + "\n" for e in events)

    def _stop(argv, timeout):
        raise subprocess.TimeoutExpired(argv, timeout, output=out)

    return _stop


def not_found(argv, timeout):
    raise FileNotFoundError("claude")


def failed(usd: float):
    """An attempt a passing error ended after it had spent *usd*, and that said so."""
    return exits(init(), closing(usd, error=True, text="overloaded"), code=1, stderr=OVERLOADED)


# An attempt a passing error ended after it had used tokens; nobody said what they cost.
SILENT = exits(
    init(), {"type": "assistant", "message": {"usage": USAGE}}, code=1, stderr=OVERLOADED
)
# The server turned the request away: the CLI said so and nothing was consumed.
REFUSED = exits(code=1, stderr=OVERLOADED)


def answered(usd: float):
    return exits(init("last-model"), closing(usd, turns=3))


class RetryCase(RunCase):
    def spawn(self, *attempts):
        """One spawn of the real Claude adapter whose attempts end as *attempts*."""

        def _execute(prompt, workspace, scenario):
            left = list(attempts)

            def _process(argv, *, input, timeout, env, cwd):
                return left.pop(0)(argv, timeout)

            with tempfile.TemporaryDirectory() as empty, warnings.catch_warnings():
                warnings.simplefilter("ignore")  # a missing cost is also warned about
                # An empty folder in place of the seat's own: no credential is read.
                runner = ClaudeCliRunner(
                    real_config_dir=empty, spawn=_process, sleep=lambda seconds: None
                )
                record = runner.execute(prompt, workspace, scenario)
            self.assertEqual(left, [], "every attempt was made")
            return record

        return _execute

    def run_one(self, *attempts, flags=()):
        """A matrix of two trials whose first spawn goes through *attempts*."""
        (self.root / "ledger" / "b.jsonl").unlink(missing_ok=True)
        self.arm("arm", CAPPED, self.spawn(*attempts), known(0.0))
        return self.run_bank(*flags, repeats=1)

    def assert_row(self, *, usd: float, source: str, attempts_with_tokens: int) -> dict:
        row = self.rows("run")[0]
        self.assertAlmostEqual(row["cost_usd_est"], usd)
        self.assertEqual(row["cost_source"], source)
        self.assertEqual(
            {k: row["usage"].get(k) for k in TOKENS},
            {k: n * attempts_with_tokens for k, n in USAGE.items()},
        )
        return row

    def assert_total(self, result, total: str) -> None:
        self.assertIn(f"[{total}]", result.done[0])
        self.assertIn(f"spent {total} this invocation", result.summary)

    def weigh(self, ceiling: str, *attempts):
        self.arm("arm", CAPPED, self.spawn(*attempts), *[known(0.0)] * 3)
        return self.run_bank("--max-spawn-usd", "1", "--max-run-usd", ceiling)


class TestEveryAttemptIsInTheRecord(RetryCase):
    def test_both_attempts_said_what_they_spent(self) -> None:
        result = self.run_one(failed(0.40), answered(0.01))
        row = self.assert_row(usd=0.41, source="reported", attempts_with_tokens=2)
        self.assertEqual((row["turns"], row["model_id"], row["exit_code"]), (3, "last-model", 0))
        self.assert_total(result, "$0.41")

    def test_the_first_attempt_did_not_say_what_it_spent(self) -> None:
        result = self.run_one(SILENT, answered(0.01))
        row = self.assert_row(usd=0.01, source="none", attempts_with_tokens=2)
        self.assertEqual((row["turns"], row["model_id"], row["exit_code"]), (3, "last-model", 0))
        self.assert_total(result, "at least $0.01")

    def test_three_attempts_that_all_failed(self) -> None:
        result = self.run_one(failed(0.40), failed(0.40), failed(0.40))
        row = self.assert_row(usd=1.20, source="reported", attempts_with_tokens=3)
        self.assertEqual((row["turns"], row["exit_code"]), (7, 1))
        self.assert_total(result, "$1.20")

    def test_an_unknown_attempt_in_the_middle(self) -> None:
        result = self.run_one(failed(0.40), SILENT, answered(0.01))
        self.assert_row(usd=0.41, source="none", attempts_with_tokens=3)
        self.assert_total(result, "at least $0.41")


class TestHoweverTheLastAttemptEnds(RetryCase):
    """What an earlier attempt spent is not lost with the last one."""

    def test_stopped_by_its_time_limit_before_it_answered(self) -> None:
        result = self.run_one(failed(0.40), timed_out(init("last-model")))
        row = self.assert_row(usd=0.40, source="none", attempts_with_tokens=1)
        self.assertEqual(row["exit_code"], 1)
        self.assert_total(result, "at least $0.40")

    def test_stopped_by_its_time_limit_after_it_said_its_cost(self) -> None:
        result = self.run_one(failed(0.40), timed_out(init(), closing(0.01)))
        self.assert_row(usd=0.41, source="reported", attempts_with_tokens=2)
        self.assert_total(result, "$0.41")

    def test_stopped_by_an_infrastructure_error(self) -> None:
        """The trial writes no row, so the printed total is the only place to see it."""
        limit = closing(0.0, error=True, text="Claude usage limit reached", usage={})
        ends = {
            "a spent usage limit": (exits(init(), limit, code=1), "usage limit reached"),
            "the CLI gone": (not_found, "not found"),
        }
        for name, (last, reason) in ends.items():
            for first, total in ((failed(0.40), "$0.40"), (SILENT, "at least $0.00")):
                with self.subTest(name, total=total):
                    result = self.run_one(first, last)
                    self.assertEqual(result.code, EXIT_INFRASTRUCTURE)
                    self.assertIn(reason, result.text)
                    self.assert_total(result, total)
                    self.assertFalse((self.root / "ledger" / "b.jsonl").exists())


class TestTheCeilingWeighsTheAttemptsMade(RetryCase):
    """Each attempt ran under a cap of its own."""

    def test_two_attempts_weigh_two_caps(self) -> None:
        """Only the first is unknown; the last one's cost is inside the two caps."""
        self.assert_stopped(self.weigh("2", SILENT, answered(0.01)), after=1)

    def test_one_unknown_attempt_weighs_one_cap(self) -> None:
        for ceiling, trials in (("1", 1), ("1.01", 2)):
            with self.subTest(ceiling=ceiling):
                result = self.run_one(
                    timed_out(init()), flags=("--max-spawn-usd", "1", "--max-run-usd", ceiling)
                )
                self.assertEqual(len(result.done), trials, result.text)

    def test_three_attempts_weigh_three_caps(self) -> None:
        self.assert_stopped(self.weigh("3", SILENT, SILENT, SILENT), after=1)

    def test_an_unknown_last_attempt_weighs_the_earlier_ones_too(self) -> None:
        self.assert_stopped(self.weigh("2", failed(0.40), timed_out(init())), after=1)

    def test_a_seen_part_above_all_the_caps_weighs_itself(self) -> None:
        self.assert_stopped(self.weigh("3", failed(3.0), timed_out(init())), after=1)

    def test_each_spawn_of_a_trial_weighs_its_own_attempts(self) -> None:
        trial = (self.spawn(SILENT, answered(0.0)), known(0.25))
        self.arm("twice", CAPPED, *trial, *[known(0.0)] * 6, strategy="reprompt-session")
        result = self.run_bank("--max-spawn-usd", "1", "--max-run-usd", "2.25")
        self.assert_stopped(result, after=1)

    def test_the_message_shows_what_the_attempts_weighed(self) -> None:
        self.arm("arm", CAPPED, known(0.25), self.spawn(SILENT, SILENT, SILENT), known(), known())
        result = self.run_bank("--max-spawn-usd", "1", "--max-run-usd", "3.25")
        self.assert_stopped(result, after=2)
        self.assertIn("at least $0.25", result.halt)
        self.assertIn("$3.00", result.halt)

    def test_attempts_whose_costs_are_known_weigh_those_costs(self) -> None:
        self.arm("arm", CAPPED, *[self.spawn(failed(0.40), answered(0.01))] * 4)
        result = self.run_bank("--max-spawn-usd", "1", "--max-run-usd", "0.82")
        self.assert_stopped(result, after=2)


class TestWhatAlreadyHolds(RetryCase):
    def test_a_request_turned_away_before_the_answer_costs_nothing(self) -> None:
        """The ordinary retry: its zero is known, so neither the row nor the ceiling moves."""
        result = self.run_one(
            REFUSED, answered(0.01), flags=("--max-spawn-usd", "1", "--max-run-usd", "1")
        )
        self.assert_finished(result, trials=2)
        self.assert_row(usd=0.01, source="reported", attempts_with_tokens=1)
        self.assert_total(result, "$0.01")

    def test_two_attempts_weigh_no_more_than_two_caps(self) -> None:
        self.assert_finished(self.weigh("2.01", SILENT, answered(0.01)))

    def test_the_opencode_adapter_already_adds_them_up(self) -> None:
        case = OpencodeCase()
        case.setUp()
        try:
            first = step_stream(cost=0.40, tokens=9, error=error_stream(status=503))
            attempts = RecordingSpawn(done(first, 1), done(step_stream("b", cost=0.01, tokens=9)))
            record = case.run_arm(attempts)
        finally:
            case.doCleanups()
        self.assertEqual(len(attempts.calls), 2)
        self.arm("arm", UNCAPPED, record, known(0.0))
        result = self.run_bank(repeats=1)
        row = self.rows("run")[0]
        self.assertAlmostEqual(row["cost_usd_est"], 0.41)
        self.assertEqual(
            (row["cost_source"], row["usage"]["input_tokens"], row["turns"]), ("configured", 18, 1)
        )
        self.assert_total(result, "$0.41")

    def test_the_row_of_a_single_attempt_is_what_it_was(self) -> None:
        """Key for key, the CLI's own usage object included."""
        usage = {**USAGE, "service_tier": "standard", "server_tool_use": {"requests": 2}}
        partial = {"input_tokens": 10, "output_tokens": 1}
        answering = {"type": "assistant", "message": {"model": "sub-model", "usage": partial}}
        row = {
            "kind": "run",
            "bank": "b",
            "task_id": "t1",
            "repeat": 0,
            "usage": usage,
            "turns": 7,
            "duration": 1.5,
            "exit_code": 0,
            "dataset_version": "1",
            "tool_git_sha": "",
            "cli_version": "9.9.9",
            "pin_level": "strong",
            "scenario": "arm",
            "cost_usd_est": 0.4,
            "cost_source": "reported",
            "model_id": "first-model",
            "models_seen": ["first-model"],
        }
        stopped = {
            **row,
            "usage": partial,
            "turns": 1,
            "duration": 1800.0,
            "exit_code": 1,
            "cost_usd_est": 0.0,
            "cost_source": "none",
            "models_seen": ["first-model", "sub-model"],
        }
        bad = closing(0.4, error=True, text="it broke", usage=usage)
        ends = {
            "it answered": (exits(init(), closing(0.4, usage=usage)), row),
            "it failed for good": (exits(init(), bad, code=1), {**row, "exit_code": 1}),
            "it was stopped": (timed_out(init(), answering), stopped),
        }
        elsewhere = {"config_hash", "config_preimage", "engine_version", "written_at"}
        for name, (attempt, expected) in ends.items():
            with self.subTest(name):
                self.run_one(attempt)
                written = self.rows("run")[0]
                self.assertLessEqual(elsewhere, set(written))
                self.assertEqual({k: v for k, v in written.items() if k not in elsewhere}, expected)


if __name__ == "__main__":
    unittest.main()
