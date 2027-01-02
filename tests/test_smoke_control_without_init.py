"""Smoke's plugin control proves something only when its spawn started (FATH-B106).

"Canary skill absent" is read from the init event of a spawn with no plugin mounted. A spawn
that printed no init event lists no skills because it lists nothing, and an empty list used to
pass for the canary's absence: the gate said go on a control that never ran.

Each test runs the whole gate with a stand-in for the process boundary that answers every
check, so the control is the only thing that differs. Nothing is started and no credential is
read.

Stdlib-runnable: ``python tests/test_smoke_control_without_init.py``.
"""

from __future__ import annotations

import io
import json
import os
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

SPAWNS = 6
TREATMENT, CONTROL = "canary skill listed", "canary skill absent"


def init(*skills: str) -> dict:
    return {"type": "system", "subtype": "init", "model": "test-model", "skills": list(skills)}


RESULT = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "num_turns": 1,
    "result": f"hello {smoke.MEMORY_INSIDE_CANARY}\n{smoke.INJECTION_CANARY}",
    "total_cost_usd": 0.01,
    "usage": {"input_tokens": 1, "output_tokens": 1},
}


def ndjson(*events: dict) -> str:
    return "".join(json.dumps(e) + "\n" for e in events)


def ended(*events: dict, code: int = 0, stderr: str = ""):
    return lambda argv, timeout: subprocess.CompletedProcess(argv, code, ndjson(*events), stderr)


def timed_out(*events: dict):
    """A process the time limit stopped after it had printed *events*."""

    def _stop(argv, timeout):
        raise subprocess.TimeoutExpired(argv, timeout, output=ndjson(*events))

    return _stop


def not_found(argv, timeout):
    raise FileNotFoundError("claude")


class ControlCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # An empty folder in place of the seat's own: there is no credential in it to read.
        self.config_dir = tmp.name
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("FATHOM_STREAM_DIR", None)

    def run_gate(self, control) -> tuple[int, list[tuple[str, str]]]:
        """``(exit code, [(label, "name detail")])`` of the gate when the last spawn, the
        control, does *control* and every other spawn answers as it should."""
        calls = []

        def _spawn(argv, *, input, timeout, env, cwd):
            calls.append(list(argv))
            if len(calls) == SPAWNS:
                return control(argv, timeout)
            mounted = [smoke.CANARY_SKILL] if "--plugin-dir" in argv else []
            return ended(init("other:skill", *mounted), RESULT)(argv, timeout)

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
            # The stand-in folder has no credential file; what is in it is another check's.
            mock.patch.object(
                probes, "isolated_config_contents", return_value=[".credentials.json"]
            ),
        ):
            warnings.simplefilter("ignore")  # a spawn without a cost is also warned about
            code = smoke.run_smoke(probes, out=out)
        self.assertEqual(len(calls), SPAWNS)
        self.assertNotIn("--plugin-dir", calls[-1], "the last spawn is the control")
        lines = out.getvalue().splitlines()
        checks = [
            (ln[1:5], f"{ln[7:]} {lines[i + 1].strip()}")
            for i, ln in enumerate(lines)
            if ln.startswith(("[PASS] ", "[FAIL] ", "[SKIP] "))
        ]
        return code, checks

    def labels(self, checks, name: str) -> list[str]:
        return [label for label, text in checks if name in text]


class TestAControlThatNeverStarted(ControlCase):
    def test_the_check_fails_and_says_that_there_was_no_init_event(self) -> None:
        silent = {
            "stopped with nothing printed": timed_out(),
            "ended with nothing printed": ended(),
            "died with a message": ended(code=1, stderr="could not start"),
            "ended without an init event": ended(RESULT),
            "no CLI to start": not_found,
        }
        for name, control in silent.items():
            with self.subTest(name):
                code, checks = self.run_gate(control)
                self.assertEqual(code, 1)
                self.assertNotIn("PASS", self.labels(checks, CONTROL))
                failed = [text for label, text in checks if label == "FAIL"]
                self.assertEqual(len(failed), 1, checks)
                self.assertRegex(failed[0].lower(), r"\binit\b")
                self.assertEqual(self.labels(checks, TREATMENT), ["PASS"])

    def test_a_control_stopped_after_it_listed_the_canary_is_contaminated(self) -> None:
        """It started, and what it printed before the stop answers the question."""
        code, checks = self.run_gate(timed_out(init(smoke.CANARY_SKILL)))
        self.assertEqual(code, 1)
        self.assertEqual(self.labels(checks, CONTROL), ["FAIL"])


class TestWhatAlreadyHolds(ControlCase):
    def test_a_control_that_started_without_the_canary_passes(self) -> None:
        started = {
            "other skills": ended(init("other:skill"), RESULT),
            "no skills at all": ended(init(), RESULT),
            "stopped after it listed none": timed_out(init()),
            "failed after it listed none": ended(init(), code=1, stderr="could not go on"),
        }
        for name, control in started.items():
            with self.subTest(name):
                code, checks = self.run_gate(control)
                self.assertEqual(self.labels(checks, CONTROL), ["PASS"])
                self.assertEqual(code, 0, checks)

    def test_a_control_that_lists_the_canary_fails(self) -> None:
        code, checks = self.run_gate(ended(init(smoke.CANARY_SKILL), RESULT))
        self.assertEqual(code, 1)
        self.assertEqual(self.labels(checks, CONTROL), ["FAIL"])


if __name__ == "__main__":
    unittest.main()
