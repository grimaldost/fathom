"""A dollar option takes an amount, and refuses what is not one before anything starts.

``float`` reads ``nan`` and ``inf``. A comparison with ``nan`` is never true and nothing
reaches an infinity, so ``fathom run --max-run-usd nan`` ran a paid matrix with no ceiling
(FATH-B98). The options are found by walking the parsers, so an option added later is held to
the same rule.

Stdlib-only; runs without uv as ``python tests/test_dollar_limits.py``.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import sys
import unittest
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "tools"))

import agent_acceptance  # noqa: E402

from fathom import cli, smoke  # noqa: E402

NOT_AMOUNTS = ("nan", "-nan", "inf", "-inf", "infinity", "1e999", "-1", "-0.01", "ten")
REQUIRED = {"run": ["run", "bank"], "smoke": ["smoke"]}


def _dollar_options(parser: argparse.ArgumentParser) -> list[str]:
    return [
        option
        for action in parser._actions
        for option in action.option_strings
        if option.endswith("-usd")
    ]


def _subcommands(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    found: dict[str, argparse.ArgumentParser] = {}
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            found.update(action.choices)
    return found


def _fathom_options() -> Iterator[tuple[list[str], str]]:
    """Every dollar option of ``fathom``, with a command line it can follow."""
    for name, parser in _subcommands(cli._build_parser()).items():
        for option in _dollar_options(parser):
            yield REQUIRED[name], option


class _Started(AssertionError):
    pass


def _refuse_to_start(*_args: object, **_kwargs: object) -> None:
    raise _Started("a refused amount must stop the command before it starts anything")


class DollarLimitTests(unittest.TestCase):
    def _assert_refused(self, main: Callable[[list[str]], int], argv: list[str], code: int) -> None:
        stderr = io.StringIO()
        with (
            mock.patch.object(cli, "run_matrix", _refuse_to_start),
            mock.patch.object(smoke, "run_smoke", _refuse_to_start),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(stderr),
        ):
            try:
                got = main(argv)
            except SystemExit as exc:
                got = exc.code
        self.assertEqual(got, code, stderr.getvalue())
        self.assertIn("not a dollar amount", stderr.getvalue())

    def test_the_walk_finds_the_options_that_limit_spend(self) -> None:
        found = {(argv[0], option) for argv, option in _fathom_options()}
        self.assertLessEqual(
            {
                ("run", "--max-run-usd"),
                ("run", "--max-spawn-usd"),
                ("run", "--max-budget-usd"),
                ("smoke", "--max-run-usd"),
            },
            found,
        )

    def test_every_fathom_option_refuses_what_is_not_an_amount(self) -> None:
        for argv, option in _fathom_options():
            for value in NOT_AMOUNTS:
                with self.subTest(command=argv[0], option=option, value=value):
                    self._assert_refused(cli.main, [*argv, f"{option}={value}"], 2)

    def test_the_standalone_smoke_entry_refuses_it_too(self) -> None:
        for value in NOT_AMOUNTS:
            with self.subTest(value=value):
                self._assert_refused(smoke.main, [f"--max-run-usd={value}"], 2)

    def test_the_acceptance_harness_refuses_it_with_its_usage_exit(self) -> None:
        options = _dollar_options(agent_acceptance._parser())
        self.assertEqual(set(options), {"--budget-usd", "--max-run-usd"})
        for option in options:
            for value in NOT_AMOUNTS:
                with self.subTest(option=option, value=value):
                    self._assert_refused(
                        agent_acceptance.main,
                        ["--dry-run", "--preflight-only", f"{option}={value}"],
                        agent_acceptance.EXIT_USAGE,
                    )

    def test_an_amount_still_parses_zero_included(self) -> None:
        parser = cli._build_parser()
        for text, amount in (("0", 0.0), ("0.10", 0.1), ("30", 30.0)):
            args = parser.parse_args(["run", "bank", "--max-run-usd", text])
            self.assertEqual(args.max_run_usd, amount)


if __name__ == "__main__":
    unittest.main()
