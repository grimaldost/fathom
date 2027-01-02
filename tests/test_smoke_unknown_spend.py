"""``fathom smoke`` must not state a total when it does not know what a spawn cost.

The ``SMOKE SPEND`` line is what an operator quotes. A spawn stopped while the provider was
still answering has an unknown cost, and so has one that ended without ever saying what it
spent. Counting either as $0.00 prints a total that reads as complete.

Every spawn here is a stand-in for the process boundary: nothing is started, and no
credential is read. The line may say that the spend is not reported, or give what is known as
a floor ("at least"); which of the two is not this file's business.

Stdlib-runnable: ``python tests/test_smoke_unknown_spend.py``.
"""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
import warnings
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from fathom import smoke
from fathom.credentials import CredentialStatus

COST_USD = 0.01
SPAWNS = 6
FIRST, LAST = 0, SPAWNS - 1

INIT = {"type": "system", "subtype": "init", "model": "test-model", "skills": []}
NO_TOKENS = {"input_tokens": 0, "output_tokens": 0}


def ndjson(*events: dict) -> str:
    return "".join(json.dumps(e) + "\n" for e in events)


def result(**fields) -> dict:
    """A closing ``result`` event; a field given as ``None`` is left out of it."""
    event = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "num_turns": 1,
        "result": "ok",
        "total_cost_usd": COST_USD,
        "usage": {"input_tokens": 3, "output_tokens": 2},
        **fields,
    }
    return {k: v for k, v in event.items() if v is not None}


def assistant(**usage) -> dict:
    return {"type": "assistant", "message": {"model": "test-model", "usage": usage}}


def ended(*events: dict, code: int = 0, stderr: str = ""):
    """A process that ended by itself after printing *events*."""
    return lambda argv, timeout: subprocess.CompletedProcess(argv, code, ndjson(*events), stderr)


def timed_out(*events: dict):
    """A process the time limit stopped, after it had printed *events*."""

    def _stop(argv, timeout):
        raise subprocess.TimeoutExpired(argv, timeout, output=ndjson(*events))

    return _stop


def not_found(argv, timeout):
    raise FileNotFoundError("claude")


ORDINARY = ended(INIT, result())


class SmokeSpendCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # An empty folder in place of the seat's own: there is no credential in it to read.
        self.config_dir = tmp.name
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("FATHOM_STREAM_DIR", None)

    def spend_line(self, behaviour: dict) -> str:
        """The spend line of a whole run whose spawn number *n* does ``behaviour[n]``."""
        calls = []

        def _spawn(argv, *, input, timeout, env, cwd):
            calls.append(list(argv))
            return behaviour.get(len(calls) - 1, ORDINARY)(argv, timeout)

        now = time.time()
        live = CredentialStatus(
            found=True,
            readable=True,
            expires_at_ms=int((now + 3600) * 1000),
            refresh_expires_at_ms=int((now + 30 * 86400) * 1000),
        )
        probes = smoke.RealProbes(real_config_dir=self.config_dir, spawn=_spawn)
        self.addCleanup(probes.close)
        out = io.StringIO()
        with (
            warnings.catch_warnings(),
            mock.patch.object(probes, "credential_status", return_value=live),
        ):
            warnings.simplefilter("ignore")  # a gap in the cost is also warned about
            smoke.run_smoke(probes, out=out)
        self.assertEqual(len(calls), SPAWNS, "each spawn was tried once")
        (line,) = [ln for ln in out.getvalue().splitlines() if ln.startswith("SMOKE SPEND")]
        return line

    def assert_incomplete(self, line: str) -> None:
        self.assertTrue(
            "not reported" in line or "at least" in line,
            f"a spawn's cost is unknown, and the line reads as a complete total: {line!r}",
        )


class TestAnUnknownCostIsNotZero(SmokeSpendCase):
    def test_a_spawn_stopped_before_the_first_answer(self) -> None:
        """The request was sent and the time limit came first: only the init event arrived."""
        for where, index in {"first spawn": FIRST, "last spawn": LAST}.items():
            with self.subTest(where):
                self.assert_incomplete(self.spend_line({index: timed_out(INIT)}))

    def test_every_spawn_stopped_before_the_first_answer(self) -> None:
        self.assert_incomplete(self.spend_line(dict.fromkeys(range(SPAWNS), timed_out(INIT))))

    def test_a_spawn_stopped_before_it_printed_anything(self) -> None:
        self.assert_incomplete(self.spend_line({FIRST: timed_out()}))

    def test_a_spawn_that_died_without_a_word(self) -> None:
        """Something outside fathom ended the process: no closing event and no message."""
        self.assert_incomplete(self.spend_line({FIRST: ended(INIT, code=1)}))

    def test_a_spawn_that_ended_well_without_its_closing_event(self) -> None:
        self.assert_incomplete(self.spend_line({FIRST: ended(INIT)}))

    def test_a_closing_event_with_neither_a_cost_nor_a_usage(self) -> None:
        silent = result(total_cost_usd=None, usage=None)
        self.assert_incomplete(self.spend_line({FIRST: ended(INIT, silent)}))

    def test_a_spawn_whose_only_tokens_were_cached_and_that_has_no_cost(self) -> None:
        """Reading or writing the cache is billed, so these tokens are consumption too."""
        for bucket in ("cache_read_input_tokens", "cache_creation_input_tokens"):
            with self.subTest(bucket):
                cached = {**NO_TOKENS, bucket: 20000}
                self.assert_incomplete(
                    self.spend_line({FIRST: ended(INIT, result(total_cost_usd=0.0, usage=cached))})
                )


class TestWhatAlreadyHolds(SmokeSpendCase):
    """The neighbours: a cost that is known, a zero included, is still stated plainly."""

    def assert_total(self, line: str, usd: str) -> None:
        self.assertRegex(line, rf"^SMOKE SPEND: {re.escape(usd)} over {SPAWNS} spawns")

    def test_six_known_costs_are_a_plain_total(self) -> None:
        self.assert_total(self.spend_line({}), "$0.06")

    def test_a_zero_the_cli_reported_is_a_known_cost(self) -> None:
        """A refused login closes with a cost of 0 and no tokens: nothing was consumed."""
        refused = ended(
            INIT,
            result(
                is_error=True,
                result="Invalid API key",
                total_cost_usd=0.0,
                usage=NO_TOKENS,
            ),
            code=1,
        )
        self.assert_total(self.spend_line({FIRST: refused}), "$0.05")

    def test_a_cost_reported_before_the_stop_counts(self) -> None:
        """The closing event arrived and the process then hung: its cost is known."""
        self.assert_total(self.spend_line({FIRST: timed_out(INIT, result())}), "$0.06")

    def test_a_failed_spawn_that_reported_its_cost_counts(self) -> None:
        capped = result(subtype="error_max_turns", is_error=True, result=None)
        self.assert_total(self.spend_line({FIRST: ended(INIT, capped, code=1)}), "$0.06")

    def test_a_cli_that_is_not_there_spent_nothing(self) -> None:
        line = self.spend_line(dict.fromkeys(range(SPAWNS), not_found))
        self.assertIn("$0.00", line)
        self.assertNotIn("not reported", line)

    def test_a_spawn_stopped_after_an_answer_began_is_already_unknown(self) -> None:
        answering = timed_out(INIT, assistant(input_tokens=10, output_tokens=1))
        self.assert_incomplete(self.spend_line({FIRST: answering}))


if __name__ == "__main__":
    unittest.main()
