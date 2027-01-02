"""The scorecard's turn-cap warning is for the arms whose adapter applies the cap.

``[limits] max_turns`` reaches Claude Code as ``--max-turns``, so a trial at the cap was cut
off and its arm's pass rate is a lower bound. opencode has no turn limit: a trial that used
that many turns finished by itself (``docs/adapters/opencode.md``). Calling it truncated makes
a reader discard a good result, or pay for the matrix again.

The ledger names the adapter in ``config_preimage``, which each row has carried since 0.4.0.
Older rows come from before there was a second adapter.

Stdlib-runnable: ``python tests/test_turn_cap_by_adapter.py``.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import fathom.report as report

CAP = 10
TASK = f'id = "t1"\ninstruction = "x"\n[limits]\nmax_turns = {CAP}\n[verify]\nentry = "verify.py"\n'
CLAUDE, OPENCODE = "claude-cli", "opencode-cli"


def preimage(arm: str, adapter: object) -> str:
    fields = {"adapter": adapter, "model": "m", "name": arm, "strategy": "single-session"}
    return json.dumps(fields, sort_keys=True, separators=(",", ":"))


def cell(arm: str, rep: int, turns: int, stored: str | None) -> list[dict]:
    """The run row and the trial row of one completed trial; *stored* is its preimage, and
    ``None`` leaves the key out, as in a row written before the key existed."""
    common = {
        "bank": "b",
        "task_id": "t1",
        "repeat": rep,
        "dataset_version": "1",
        "config_hash": hashlib.sha256(f"{arm}{stored}".encode()).hexdigest(),
        "tool_git_sha": "",
        "cli_version": "1",
        "pin_level": "strong",
        "scenario": arm,
    }
    if stored is not None:
        common["config_preimage"] = stored
    run = {
        **common,
        "kind": "run",
        "usage": {"input_tokens": 50, "output_tokens": 50},
        "turns": turns,
        "duration": 1.0,
        "exit_code": 0,
        "cost_usd_est": 0.1,
        "model_id": "m",
    }
    trial = {
        **common,
        "kind": "trial",
        "status": "completed",
        "verifier_results": {"ok": True},
        "detail": "",
        "holdout": False,
    }
    return [run, trial]


def arm_rows(arm: str, adapter: object, *turns: int) -> list[dict]:
    stored = preimage(arm, adapter)
    return [row for rep, n in enumerate(turns) for row in cell(arm, rep, n, stored)]


def scorecard(rows: list[dict]) -> str:
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        (root / "ledger").mkdir()
        (root / "ledger" / "b.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8"
        )
        task_dir = root / "tasks" / "b" / "t1"
        task_dir.mkdir(parents=True)
        (task_dir / "task.toml").write_text(TASK, encoding="utf-8")
        (task_dir.parent / "bank.toml").write_text(
            'name = "b"\ndataset_version = "1"\nholdout = []\n', encoding="utf-8"
        )
        path = report.render(
            "b",
            ledger_dir=root / "ledger",
            report_dir=root / "report",
            tasks_dir=root / "tasks",
        )
        return Path(path).read_text(encoding="utf-8")


def flagged(text: str) -> dict[str, int]:
    """``{arm: trials said to be at the cap}``, from the table of the Arm Health section."""
    found: dict[str, int] = {}
    inside = False
    for line in text.splitlines():
        if line.startswith("#"):
            inside = line.strip() == "### Arm Health"
        row = re.fullmatch(r"\| (\S+) \| \d+ \| (\d+)/\d+ \|", line) if inside else None
        if row and int(row[2]):
            found[row[1]] = int(row[2])
    return found


class TestAnArmWithoutATurnLimitIsNotCalledTruncated(unittest.TestCase):
    def test_an_opencode_arm_at_and_over_the_number(self) -> None:
        text = scorecard(arm_rows("open", OPENCODE, CAP, CAP * 4))
        self.assertEqual(flagged(text), {})
        self.assertNotIn("lower bound", text)

    def test_in_a_mixed_scorecard_only_the_claude_arm_is_flagged(self) -> None:
        text = scorecard(
            arm_rows("open", OPENCODE, CAP, CAP * 4)
            + arm_rows("closed", CLAUDE, CAP, 3)
            + arm_rows("short", CLAUDE, 2, 3)
        )
        self.assertEqual(flagged(text), {"closed": 1})
        self.assertIn("lower bound", text)

    def test_an_arm_moved_from_one_adapter_to_the_other_is_judged_trial_by_trial(self) -> None:
        """One arm name can hold trials of two configurations (the config_hash differs)."""
        rows = cell("moved", 0, CAP, preimage("moved", CLAUDE))
        rows += cell("moved", 1, CAP, preimage("moved", OPENCODE))
        self.assertEqual(flagged(scorecard(rows)), {"moved": 1})

    def test_an_opencode_arm_beside_rows_that_name_no_adapter(self) -> None:
        rows = arm_rows("open", OPENCODE, CAP) + cell("old", 0, CAP, None)
        self.assertEqual(flagged(scorecard(rows)), {"old": 1})


class TestWhatAlreadyHolds(unittest.TestCase):
    """The neighbours: where the cap is applied, the warning stays."""

    def test_a_claude_arm_at_the_cap_is_flagged(self) -> None:
        text = scorecard(arm_rows("closed", CLAUDE, CAP, CAP + 1, CAP - 1))
        self.assertEqual(flagged(text), {"closed": 2})
        self.assertIn("lower bound", text)

    def test_a_claude_arm_one_turn_under_the_cap_is_not(self) -> None:
        text = scorecard(arm_rows("closed", CLAUDE, CAP - 1))
        self.assertEqual(flagged(text), {})
        self.assertNotIn("lower bound", text)

    def test_a_row_older_than_the_preimage_is_still_flagged(self) -> None:
        """No key, or an empty one: both were written when Claude Code was the only adapter."""
        for name, stored in {"no key": None, "empty": ""}.items():
            with self.subTest(name):
                self.assertEqual(flagged(scorecard(cell("old", 0, CAP, stored))), {"old": 1})

    def test_a_preimage_that_names_no_known_adapter_does_not_break_the_scorecard(self) -> None:
        """Nobody can say whether that arm had a cap; the page still renders."""
        stored = {
            "retired adapter": preimage("odd", "retired-cli"),
            "not a name": preimage("odd", ["claude-cli"]),
            "no adapter": "{}",
            "not an object": "[]",
            "not JSON": "{",
        }
        for name, text in stored.items():
            with self.subTest(name):
                self.assertIn("| odd |", scorecard(cell("odd", 0, CAP, text)))

    def test_the_turns_of_an_opencode_arm_stay_in_the_economy_table(self) -> None:
        text = scorecard(arm_rows("open", OPENCODE, 12, 40, 77))
        self.assertIn("12/40/77", text)


if __name__ == "__main__":
    unittest.main()
