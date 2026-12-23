"""Tests for fathom.adapters.opencode_stream — the parser of opencode's JSON event stream.

Stdlib-only (`python tests/test_opencode_stream.py` runs without uv).
"""

from __future__ import annotations

import dataclasses
import json
import random
import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from fathom.adapters.opencode_stream import OpencodeStream, Tokens, parse_opencode_stream


def line(kind: str, part: dict | None = None, *, session: str = "ses_a", ts: int = 1, **extra):
    event = {"type": kind, "timestamp": ts, "sessionID": session, **extra}
    if part is not None:
        event["part"] = part
    return json.dumps(event, ensure_ascii=False)


def start(**kw) -> str:
    return line("step_start", {"type": "step-start"}, **kw)


def text(value: str, **kw) -> str:
    return line("text", {"type": "text", "text": value}, **kw)


def finish(reason: str = "stop", *, cost=None, tokens: dict | None = None, **kw) -> str:
    part: dict = {"type": "step-finish", "reason": reason}
    if cost is not None:
        part["cost"] = cost
    if tokens is not None:
        part["tokens"] = tokens
    return line("step_finish", part, **kw)


def tool(name: str, status: str = "completed", **kw) -> str:
    return line("tool_use", {"type": "tool", "tool": name, "state": {"status": status}}, **kw)


def error(value, **kw) -> str:
    return line("error", error=value, **kw)


def stream(*lines: str) -> str:
    return "".join(f"{item}\n" for item in lines)


def usage(input_=0, output=0, reasoning=0, read=0, write=0) -> dict:
    return {
        "input": input_,
        "output": output,
        "reasoning": reasoning,
        "cache": {"read": read, "write": write},
    }


class SummaryTests(unittest.TestCase):
    def test_empty_input_is_an_error_with_nothing_in_it(self):
        self.assertEqual(parse_opencode_stream(""), OpencodeStream(prose="", is_error=True))

    def test_the_result_is_the_text_of_the_last_step(self):
        parsed = parse_opencode_stream(
            stream(
                start(),
                text("first step"),
                finish("tool-calls"),
                start(),
                text("REQUEST_CHANGES"),
                text("because"),
                finish("stop"),
            )
        )
        self.assertEqual(parsed.result_text, "REQUEST_CHANGES\nbecause")
        self.assertEqual(parsed.prose, "first step\nREQUEST_CHANGES\nbecause")
        self.assertEqual(parsed.step_count, 2)
        self.assertFalse(parsed.is_error)

    def test_a_last_step_without_text_has_no_result(self):
        parsed = parse_opencode_stream(
            stream(start(), text("earlier"), finish("tool-calls"), start(), finish("stop"))
        )
        self.assertIsNone(parsed.result_text)

    def test_a_stream_is_an_error_unless_its_last_step_stopped(self):
        for lines in (
            (start(), text("x")),
            (start(), finish("tool-calls")),
            (start(), finish("stop"), start()),
            (start(), finish("length")),
            (text("x"),),
        ):
            with self.subTest(lines=lines):
                self.assertTrue(parse_opencode_stream(stream(*lines)).is_error)

    def test_an_error_event_after_a_stopped_step_is_an_error(self):
        parsed = parse_opencode_stream(
            stream(
                start(),
                text("said"),
                finish("stop"),
                error(
                    {"type": "provider.invalid-request", "message": "no such path", "status": 404}
                ),
                error({"type": "other", "message": "second", "status": 500}),
            )
        )
        self.assertTrue(parsed.is_error)
        self.assertEqual(parsed.error_message, "no such path")
        self.assertEqual(parsed.error_type, "provider.invalid-request")
        self.assertEqual(parsed.error_status, 404)
        self.assertEqual(parsed.prose, "said\nno such path\nsecond")

    def test_an_error_without_a_type_or_a_status(self):
        for value, message in (
            ("a bare string", "a bare string"),
            ({"data": {"message": "nested"}}, "nested"),
            ({"type": 7, "status": "404"}, '{"type": 7, "status": "404"}'),
        ):
            with self.subTest(value=value):
                parsed = parse_opencode_stream(stream(error(value)))
                self.assertEqual(parsed.error_message, message)
                self.assertIsNone(parsed.error_type)
                self.assertIsNone(parsed.error_status)

    def test_the_type_and_status_are_the_first_errors_even_when_it_has_none(self):
        parsed = parse_opencode_stream(
            stream(error({"message": "first"}), error({"type": "late", "status": 500}))
        )
        self.assertIsNone(parsed.error_type)
        self.assertIsNone(parsed.error_status)

    def test_a_negative_cost_or_count_is_0_in_the_sum_and_is_said_by_its_step(self):
        parsed = parse_opencode_stream(
            stream(
                start(),
                finish("tool-calls", cost=1, tokens={"input": 5, "cache": {"read": 2}}),
                start(),
                finish("tool-calls", cost=-0.5, tokens={"input": -3, "cache": {"read": -2}}),
                start(),
                finish("stop", cost=0.25, tokens={"input": 4, "output": -1.5}),
            )
        )
        self.assertEqual(parsed.cost_usd, 1.25)
        self.assertEqual((parsed.tokens.input, parsed.tokens.output), (9, 0))
        self.assertEqual(parsed.tokens.cache_read, 2)
        self.assertEqual(
            parsed.anomalies,
            (
                "step 2: negative cost",
                "step 2: negative input tokens",
                "step 2: negative cache_read tokens",
                "step 3: negative output tokens",
            ),
        )

    def test_a_stream_without_a_negative_number_has_no_anomaly(self):
        text = stream(start(), finish("stop", cost=0, tokens={"input": 0, "output": "-1"}))
        self.assertEqual(parse_opencode_stream(text).anomalies, ())

    def test_the_steps_that_gave_no_cost_are_counted(self):
        cases = {
            "every step gave one": (
                stream(start(), finish("a", cost=1), start(), finish(cost=0)),
                0,
            ),
            "one without the key": (stream(start(), finish("a", cost=1), start(), finish()), 1),
            "a cost that is no number": (stream(start(), finish(cost="1")), 1),
            "a negative cost": (stream(start(), finish(cost=-1)), 1),
            "cut off at the end": (stream(start(), finish("a", cost=1), start()), 1),
            "cut off in the middle": (stream(start(), start(), finish(cost=1)), 1),
            "both cut off": (stream(start(), start()), 2),
            "no step": ("", 0),
        }
        for name, (given, expected) in cases.items():
            with self.subTest(steps=name):
                self.assertEqual(parse_opencode_stream(given).unpriced_steps, expected)

    def test_cost_sums_the_finite_numbers_of_the_step_finishes(self):
        parsed = parse_opencode_stream(
            stream(
                finish("tool-calls", cost=1),
                finish("tool-calls", cost=0.25),
                finish("tool-calls", cost=True),
                finish("tool-calls", cost="3"),
                finish("stop"),
            )
        )
        self.assertEqual(parsed.cost_usd, 1.25)
        self.assertIsNone(parse_opencode_stream(stream(start(), finish("stop"))).cost_usd)
        self.assertEqual(parse_opencode_stream(stream(finish("stop", cost=0))).cost_usd, 0.0)

    def test_tokens_are_summed_over_the_steps_and_absent_ones_count_zero(self):
        parsed = parse_opencode_stream(
            stream(
                finish("tool-calls", tokens=usage(10, 20, 3, 40, 50)),
                finish("tool-calls"),
                finish("tool-calls", tokens={"input": 1}),
                finish("stop", tokens=usage(100, 200, 30, 400, 500)),
            )
        )
        self.assertEqual(parsed.tokens, Tokens(111, 220, 33, 440, 550))

    def test_the_session_id_is_the_first_one_and_a_second_one_is_a_conflict(self):
        parsed = parse_opencode_stream(
            stream(start(session=""), start(session="ses_a"), finish("stop", session="ses_b"))
        )
        self.assertEqual(parsed.native_session_id, "ses_a")
        self.assertTrue(parsed.session_id_conflict)
        self.assertFalse(parse_opencode_stream(stream(start(), finish())).session_id_conflict)

    def test_tool_names_are_the_completed_calls_in_order(self):
        parsed = parse_opencode_stream(
            stream(tool("read"), tool("write", "error"), tool("shell"), tool("read"))
        )
        self.assertEqual(parsed.tool_names, ("read", "shell", "read"))

    def test_the_first_and_last_timestamps(self):
        parsed = parse_opencode_stream(stream(start(ts=5), text("x", ts=7), finish(ts=9)))
        self.assertEqual((parsed.first_ts_ms, parsed.last_ts_ms), (5, 9))

    def test_crlf_and_lf_give_the_same_summary(self):
        lf = stream(start(), text("x"), "printed by a process", finish("stop", cost=1))
        self.assertEqual(parse_opencode_stream(lf.replace("\n", "\r\n")), parse_opencode_stream(lf))

    def test_a_line_separator_inside_a_string_does_not_split_an_event(self):
        value = "one\u2028two\u2029three\x85four"
        parsed = parse_opencode_stream(stream(start(), text(value), finish()))
        self.assertEqual(parsed.result_text, value)
        self.assertEqual(parsed.prose, value)

    def test_a_line_that_is_not_an_object_is_prose(self):
        parsed = parse_opencode_stream(
            stream(start(), "42", "[1]", "not json {", text("x"), finish())
        )
        self.assertEqual(parsed.prose, "42\n[1]\nnot json {\nx")
        self.assertEqual(parsed.result_text, "x")
        self.assertFalse(parsed.is_error)

    def test_the_summary_is_frozen(self):
        parsed = parse_opencode_stream("")
        with self.assertRaises(dataclasses.FrozenInstanceError):
            parsed.prose = "other"  # type: ignore[misc]


FIXTURES = Path(__file__).parent / "fixtures" / "opencode"


def fixture(name: str) -> str:
    return (FIXTURES / f"{name}.jsonl").read_bytes().decode("utf-8")


def session(suffix: str, first: int, last: int) -> dict:
    return {"native_session_id": f"ses_{suffix}", "first_ts_ms": first, "last_ts_ms": last}


TEXT_ONLY = OpencodeStream(
    prose="done",
    result_text="done",
    cost_usd=0.0,
    step_count=1,
    tokens=Tokens(input=1, output=1),
    **session("d60725442ffeitT5Y0MRMHyjI3", 1797973194502, 1797973194768),
)

MULTI_STEP = OpencodeStream(
    prose="the parent answer",
    result_text="the parent answer",
    cost_usd=0.000054,
    step_count=3,
    tokens=Tokens(input=3, output=3),
    tool_names=("read", "subagent"),
    **session("d6071d1ceffeYaBqcXKEbPGSdz", 1797973227683, 1797973230512),
)

EXPECTED = {
    "text-only": TEXT_ONLY,
    "write-then-answer": OpencodeStream(
        prose="the answer",
        result_text="the answer",
        cost_usd=0.0,
        step_count=2,
        tokens=Tokens(input=2, output=2),
        tool_names=("write",),
        **session("d60621072ffen2GCyhXKMoJayW", 1797974258877, 1797974259705),
    ),
    "error-404": OpencodeStream(
        prose="stub: no such path",
        is_error=True,
        step_count=1,
        unpriced_steps=1,
        error_message="stub: no such path",
        error_type="provider.invalid-request",
        error_status=404,
        **session("d606f0632ffeZzDoI7XsvWm5er", 1797973411084, 1797973411376),
    ),
    "killed": OpencodeStream(
        prose="",
        is_error=True,
        cost_usd=0.000018,
        step_count=2,
        unpriced_steps=1,
        tokens=Tokens(input=1, output=1),
        tool_names=("shell",),
        **session("d60705b70ffeX9lQ0vBuwSY3Lb", 1797973323282, 1797973324105),
    ),
    "multi-step": MULTI_STEP,
    "priced": OpencodeStream(
        prose="done",
        result_text="done",
        cost_usd=0.000036,
        step_count=2,
        tokens=Tokens(input=2, output=2),
        tool_names=("read",),
        **session("d606ff2d9ffejOMNqI3nL8uX5d", 1797973350069, 1797973350845),
    ),
    "non-json-line": dataclasses.replace(
        TEXT_ONLY, prose="done\na line a process printed, which is not JSON"
    ),
}


class FixtureTests(unittest.TestCase):
    def assert_summary(self, parsed: OpencodeStream, expected: OpencodeStream) -> None:
        # Costs are sums of floats; everything else is exact.
        if expected.cost_usd is None:
            self.assertIsNone(parsed.cost_usd)
        else:
            self.assertAlmostEqual(parsed.cost_usd, expected.cost_usd, places=12)
        self.assertEqual(dataclasses.replace(parsed, cost_usd=expected.cost_usd), expected)

    def test_each_recorded_stream_gives_its_summary(self):
        for name, expected in EXPECTED.items():
            with self.subTest(fixture=name):
                self.assert_summary(parse_opencode_stream(fixture(name)), expected)

    def test_a_stream_cut_off_in_its_last_object_keeps_what_was_whole(self):
        whole = fixture("truncated")
        cut_line = whole.rstrip("\n").split("\n")[-1]
        self.assertFalse(cut_line.endswith("}}"))
        self.assert_summary(
            parse_opencode_stream(whole),
            dataclasses.replace(
                MULTI_STEP,
                prose=f"the parent answer\n{cut_line}",
                is_error=True,
                cost_usd=0.000036,
                unpriced_steps=1,
                tokens=Tokens(input=2, output=2),
                last_ts_ms=1797973230250,
            ),
        )

    def test_crlf_as_opencode_writes_on_windows_gives_the_same_summaries(self):
        for name in [*EXPECTED, "truncated"]:
            with self.subTest(fixture=name):
                lf = fixture(name).replace("\r\n", "\n")
                self.assertEqual(
                    parse_opencode_stream(lf.replace("\n", "\r\n")), parse_opencode_stream(lf)
                )

    def test_every_stream_fixture_is_covered_here(self):
        self.assertEqual(
            sorted(p.stem for p in FIXTURES.glob("*.jsonl")), sorted([*EXPECTED, "truncated"])
        )


class StoreDumpTests(unittest.TestCase):
    """``store.sql``, the columns of a recorded private store."""

    def test_the_messages_of_each_session_are_ordered_by_seq(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript((FIXTURES / "store.sql").read_text(encoding="utf-8"))
        rows = db.execute(
            "SELECT s.parent_id IS NULL, m.type, m.seq FROM session_message AS m"
            " JOIN session_v2 AS s ON s.id = m.session_id ORDER BY s.parent_id IS NULL, m.seq"
        ).fetchall()
        order = {is_top: [kind for top, kind, _ in rows if top == is_top] for is_top in (0, 1)}
        self.assertEqual(order[1], ["agent-switched", "user", *["assistant"] * 3, "idle"])
        self.assertEqual(order[0], ["user", "assistant", "assistant", "idle"])
        for is_top in (0, 1):
            seqs = [seq for top, _, seq in rows if top == is_top]
            self.assertEqual(seqs, sorted(set(seqs)))


class NeverRaisesTests(unittest.TestCase):
    def test_values_of_the_wrong_kind(self):
        huge = 10**400
        deep = "[" * 100_000 + "]" * 100_000
        for value in (
            stream('{"type": "text", "part": "not an object"}'),
            stream(line("step_finish", {"reason": ["stop"], "cost": huge, "tokens": "many"})),
            stream(finish(cost=1e308), finish(cost=1e308)),
            stream(finish(tokens={"input": 1.5, "output": -1, "reasoning": True, "cache": 3})),
            stream(finish(tokens={"input": float("inf"), "output": float("nan")})),
            stream('{"type": "step_start", "timestamp": "soon", "sessionID": 12}'),
            stream(line("tool_use", {"tool": 7, "state": "completed"})),
            stream(line("error", error={"message": {"not": "text"}, "status": True})),
            stream(line("error")),
            stream('{"type": "error", "error": {"status": ' + "9" * 10_000 + "}}"),
            deep,
            "{",
            "\x00\ud800",
        ):
            with self.subTest(value=value[:80]):
                self.assertIsInstance(parse_opencode_stream(value), OpencodeStream)

    def test_arbitrary_text(self):
        rng = random.Random(20261222)
        pieces = [
            '{"type":', '"step_start"', '"step_finish"', '"text"', '"error"', '"tool_use"',
            '"part":', '"reason":', '"stop"', '"cost":', '"tokens":', '"cache":', '"timestamp":',
            '"sessionID":', '"error":', "{", "}", "[", "]", ",", ":", '"', "\\", "\n", "\r",
            "\u2028", "null", "true", "1e999", "-7", "NaN", " ", "é",
        ]  # fmt: skip
        for _ in range(3000):
            value = "".join(rng.choice(pieces) for _ in range(rng.randrange(60)))
            with self.subTest(value=value):
                self.assertIsInstance(parse_opencode_stream(value), OpencodeStream)


if __name__ == "__main__":
    unittest.main()
