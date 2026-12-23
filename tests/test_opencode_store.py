"""Tests for fathom.adapters.opencode_store, and for what the opencode runner makes of a reading.

The stores are built from ``tests/fixtures/opencode/store.sql``, recorded from opencode 2.2.5, and
from rows of the same shape. No test starts opencode, and none opens a database it did not make.

Stdlib-only (`python tests/test_opencode_store.py` runs without uv).
"""

from __future__ import annotations

import ast
import contextlib
import dataclasses
import json
import mmap
import os
import platform
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
import warnings
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_adapter_opencode_cli import (
    OpencodeCase,
    RecordingSpawn,
    arm,
    done,
    error_stream,
    fixture,
    link_folder,
    provider,
    step_stream,
)

from fathom import ledger, report
from fathom.adapters import opencode_cli, opencode_store
from fathom.adapters.base import ExitStatus
from fathom.adapters.opencode_cli import OpencodeCliRunner
from fathom.adapters.opencode_store import StoreShapeError, read_store

STORE_SQL = Path(__file__).resolve().parent / "fixtures" / "opencode" / "store.sql"
# The recorded session, its child, and what the two consumed.
PARENT = "ses_d6071d1ceffeYaBqcXKEbPGSdz"
CHILD = "ses_d6071c4f0ffemMwN5jXTXQbQYN"
STUB = ("stub", "stub-model")
# Another model the runner's providers file declares, for what tells two apart.
OTHER = ("stub", "other")
TOTALS = (
    "tokens_input",
    "tokens_output",
    "tokens_reasoning",
    "tokens_cache_read",
    "tokens_cache_write",
)
# A text no message, ledger row or warning may hold: it stands for whatever a store carries.
PLANTED = "planted-text-of-the-store"


def session(id: str, *totals, cost=0.0, parent=None, fork=None, version="2.2.5") -> tuple:
    """A row of `session_v2`, its totals in the order of TOTALS and 0 where none is given."""
    padded = (*totals, *(0,) * (len(TOTALS) - len(totals)))
    row = (id, parent, fork, version, cost, *padded)
    return "INSERT INTO session_v2 VALUES (" + ", ".join("?" * len(row)) + ")", row  # noqa: S608


def message(id: str, seq, *, model=STUB, kind="assistant", **data) -> tuple:
    """A row of `session_message`; *model* is a (provider, model) pair or a value as it is."""
    if isinstance(model, tuple):
        model = {"id": model[1], "providerID": model[0], "variant": "default"}
    text = json.dumps({"model": model, "content": [], **data})
    return "INSERT INTO session_message VALUES (?, ?, ?, ?)", (id, kind, seq, text)


def _fork_layout() -> list[tuple]:
    """A session, forks of it and forks of a fork, with the totals and the steps measured.

    A fork's totals cover the steps it made itself, not its copies of its source's, which come
    first in its rows. Its own model is given another name here, to tell its steps apart.
    """
    measured = (
        ("S", None, (20979, 1890, 210, 21, 0), 25189.5, (), (5, 14, 24, 33, 43, 52)),
        ("F1", "S", (33966, 3060, 340, 34, 0), 40783.0, (5, 14), (23, 32, 42, 51)),
        ("F2", "S", (22977, 2070, 230, 23, 0), 27588.5, (5, 14, 24, 33, 43, 52), (61, 70)),
        ("F3", "F1", (26973, 2430, 270, 27, 0), 32386.5, (5, 14, 23, 32), (41, 50)),
        ("F4", "F1", (30969, 2790, 310, 31, 0), 37184.5, (), (4, 13)),
        ("F5", "S", (34965, 3150, 350, 35, 0), 41982.5, (), (4, 13)),
    )
    rows = []
    for id, source, totals, cost, copied, own in measured:
        rows.append(session(id, *totals, cost=cost, fork=source))
        rows += [message(id, seq) for seq in copied]
        rows += [message(id, seq, model=STUB if source is None else OTHER) for seq in own]
    return rows


FORKS = _fork_layout()
FORKS_SUMMED = [170829, 15390, 1710, 171, 0]


@contextlib.contextmanager
def writer(path: Path, *rows, recorded: bool = False):
    """A store at *path* as opencode leaves one, in WAL mode, with its writer still connected.

    ``recorded`` keeps the recorded sessions; otherwise the tables hold *rows* alone, each a
    statement and its values.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA wal_autocheckpoint = 0")
        connection.executescript(STORE_SQL.read_text(encoding="utf-8"))
        if not recorded:
            connection.execute("DELETE FROM session_message")
            connection.execute("DELETE FROM session_v2")
        for row in rows:
            connection.execute(*(row if isinstance(row, tuple) else (row,)))
        yield connection
    finally:
        connection.close()


def leave(path: Path, *rows, **kw) -> None:
    """A store at *path* whose process is gone, its rows still in the ``-wal`` file."""
    with tempfile.TemporaryDirectory() as folder:
        made = Path(folder) / "made.db"
        path.parent.mkdir(parents=True, exist_ok=True)
        with writer(made, *rows, **kw):
            for end in ("", "-wal"):
                Path(f"{path}{end}").write_bytes(Path(f"{made}{end}").read_bytes())


class StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.db = self.folder / "opencode.db"

    def store(self, *rows, **kw) -> Path:
        for end in ("", "-wal", "-shm"):
            Path(f"{self.db}{end}").unlink(missing_ok=True)
        leave(self.db, *rows, **kw)
        return self.db

    def assert_shape_error(self, *rows, says: str = "", **kw) -> StoreShapeError:
        self.store(*rows, **kw)
        with self.assertRaises(StoreShapeError) as caught:
            read_store(self.db)
        self.assertIn(says, str(caught.exception))
        self.assertNotIn(PLANTED, repr(caught.exception))
        # Nothing of SQLite's or of the JSON reader's is chained to it: those quote what they read.
        self.assertIsNone(caught.exception.__cause__)
        self.assertIsNone(caught.exception.__context__)
        return caught.exception


class TestReading(StoreCase):
    def test_the_recorded_store(self):
        reading = read_store(self.store(recorded=True), PARENT)
        rows = [dataclasses.astuple(s) for s in reading.sessions]
        self.assertCountEqual(
            rows,
            [
                (PARENT, None, None, "2.2.5", 5.4e-05, 3, 3, 0, 0, 0),
                (CHILD, PARENT, None, "2.2.5", 3.6e-05, 2, 2, 0, 0, 0),
            ],
        )
        self.assertEqual(reading.top_session_id, PARENT)
        self.assertEqual(reading.top_model, STUB)
        self.assertEqual(reading.assistant_rows_top, 3)
        self.assertEqual(reading.assistant_models, (STUB,) * 5)
        self.assertEqual(reading.anomalies, ())

    def test_each_total_is_read_from_its_own_column(self):
        reading = read_store(self.store(session("a", 1, 2, 3, 4, 5, cost=0.5)))
        (only,) = reading.sessions
        self.assertEqual([getattr(only, name) for name in TOTALS], [1, 2, 3, 4, 5])
        self.assertEqual(only.cost, 0.5)

    def test_the_whole_totals_of_a_session_with_stopped_steps_are_kept(self):
        # As measured: a step stopped after the model answered has real tokens, and the session's
        # totals hold them. Its five steps, two of them stopped.
        stopped = {"finish": "error", "error": {"type": "aborted", "message": "Step interrupted"}}
        steps = [(5, {}), (14, {}), (23, stopped), (36, {}), (45, stopped)]
        reading = read_store(
            self.store(
                session("a", 14985, 1350, 150, 15, 0, cost=17992.5),
                *(message("a", seq, **data) for seq, data in steps),
            )
        )
        (only,) = reading.sessions
        self.assertEqual([getattr(only, n) for n in TOTALS], [14985, 1350, 150, 15, 0])
        self.assertEqual((only.cost, reading.assistant_rows_top), (17992.5, 5))

    def test_a_fork_is_summed_and_is_never_the_top_session(self):
        reading = read_store(self.store(*FORKS))
        sums = [sum(getattr(s, name) for s in reading.sessions) for name in TOTALS]
        self.assertEqual(sums, FORKS_SUMMED)
        self.assertEqual(sum(s.cost for s in reading.sessions), 205114.5)
        self.assertEqual(
            {s.id: s.fork_session_id for s in reading.sessions},
            {"S": None, "F1": "S", "F2": "S", "F3": "F1", "F4": "F1", "F5": "S"},
        )
        # The source is the only session that is no fork, so it is the top one without a name too.
        for named in (None, "S"):
            reading = read_store(self.db, named)
            self.assertEqual((reading.top_session_id, reading.assistant_rows_top), ("S", 6))
            self.assertEqual(reading.top_model, STUB)
        for fork in ("F1", "F3"):
            reading = read_store(self.db, fork)
            found = (reading.top_session_id, reading.top_model, reading.assistant_rows_top)
            self.assertEqual(found, (None, None, 0))

    def test_a_store_that_holds_forks_alone_is_summed(self):
        reading = read_store(self.store(session("f", 3, fork="gone"), message("f", 5)))
        self.assertEqual([s.tokens_input for s in reading.sessions], [3])
        self.assertIsNone(reading.top)

    def test_last_and_first_seen_are_by_seq_and_not_by_place(self):
        reading = read_store(
            self.store(
                session("a", 1),
                message("a", 30, model=("p", "last")),
                message("a", 10, model=("p", "first")),
                message("a", 20, model=("p", "second")),
                message("a", 40, kind="user", model=("p", "of-no-step")),
            )
        )
        self.assertEqual(reading.assistant_models, (("p", "first"), ("p", "second"), ("p", "last")))
        self.assertEqual((reading.top_model, reading.assistant_rows_top), (("p", "last"), 3))

    def test_which_session_is_the_top_one(self):
        two = (
            session("a", 1),
            message("a", 5, model=("p", "a")),
            session("b", 2, version="2.2.6"),
            message("b", 5, model=("p", "b")),
            message("b", 6, model=("p", "b")),
            session("c", 4, parent="b"),
        )
        self.store(*two)
        cases = {
            "a": ("a", ("p", "a"), 1),
            "b": ("b", ("p", "b"), 2),
            # A child, one that is not there, and none named while there are two to choose from.
            "c": (None, None, 0),
            "x": (None, None, 0),
            None: (None, None, 0),
        }
        for named, expected in cases.items():
            with self.subTest(named=named):
                reading = read_store(self.db, named)
                found = (reading.top_session_id, reading.top_model, reading.assistant_rows_top)
                self.assertEqual(found, expected)
                self.assertEqual(sum(s.tokens_input for s in reading.sessions), 7)
        self.assertEqual(read_store(self.db, "b").top.version, "2.2.6")
        self.assertIsNone(read_store(self.db).top)

    def test_a_top_session_without_an_answer(self):
        reading = read_store(self.store(session("a")))
        self.assertEqual((reading.top_session_id, reading.top_model), ("a", None))
        self.assertEqual((reading.assistant_models, reading.assistant_rows_top), ((), 0))

    def test_a_negative_total_counts_0_and_is_said_by_its_place(self):
        reading = read_store(
            self.store(
                session("a", 5, -1, cost=0.5),
                session("b", 7, 7, 0, -(2**63), 0, cost=-0.25),
                session("f", -3, fork="a"),
            )
        )
        self.assertEqual(
            [(s.cost, s.tokens_input, s.tokens_output) for s in reading.sessions],
            [(0.5, 5, 0), (0.0, 7, 7), (0.0, 0, 0)],
        )
        self.assertEqual(reading.sessions[1].tokens_cache_read, 0)
        self.assertEqual(
            reading.anomalies,
            (
                "session 1 of 3: negative tokens_output",
                "session 2 of 3: negative cost",
                "session 2 of 3: negative tokens_cache_read",
                "session 3 of 3: negative tokens_input",
            ),
        )


class TestOpening(StoreCase):
    def test_rows_that_are_only_in_the_wal_are_read_while_a_writer_is_open(self):
        with writer(self.db, recorded=True):
            self.assertEqual(self._sessions(), 2)
            alone = self.folder / "alone.db"
            alone.write_bytes(self.db.read_bytes())
            with self.assertRaises(StoreShapeError):  # the .db file alone holds none of it
                read_store(alone)

    def _sessions(self) -> int:
        return len(read_store(self.db).sessions)

    def test_a_folder_whose_name_a_uri_would_cut_or_decode(self):
        names = ["a#b", "a%23b", "a b é"] + ([] if os.name == "nt" else ["a?b"])
        for name in names:
            with self.subTest(folder=name):
                self.db = self.folder / name / "opencode.db"
                self.store(recorded=True)
                self.assertEqual(self._sessions(), 2)

    def _files(self) -> dict[str, bytes]:
        found = {p.name: p.read_bytes() for p in self.folder.iterdir() if p.is_file()}
        return {name: data for name, data in found.items() if not name.endswith("-shm")}

    def test_no_file_but_the_shm_changes(self):
        def _checkpointed() -> None:
            with writer(self.db, recorded=True):
                pass

        makers = {
            "rows in the wal": lambda: self.store(recorded=True),
            "no wal, as after a clean close": _checkpointed,
            "a store it refuses": lambda: self.store("DROP TABLE session_message"),
        }
        for name, make in makers.items():
            with self.subTest(store=name):
                for end in ("", "-wal", "-shm"):
                    Path(f"{self.db}{end}").unlink(missing_ok=True)
                make()
                before = self._files()
                for _ in range(2):
                    with contextlib.suppress(StoreShapeError):
                        read_store(self.db)
                self.assertEqual(self._files(), before)
                self.assertEqual("opencode.db-wal" in before, "no wal" not in name)

    def test_a_database_that_is_not_there_is_not_made(self):
        for path in (self.db, self.folder / "none" / "opencode.db"):
            with self.subTest(path=path.name), self.assertRaises(StoreShapeError) as caught:
                read_store(path)
            self.assertIsNone(caught.exception.__context__)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_a_file_that_is_no_database(self):
        self.db.write_text(PLANTED * 100, encoding="utf-8")
        with self.assertRaises(StoreShapeError) as caught:
            read_store(self.db)
        self.assertNotIn(PLANTED, str(caught.exception))

    def test_the_store_can_be_removed_at_once(self):
        # Windows refuses while a connection is open.
        for rows in ((session("a"),), ("DROP TABLE session_v2",)):
            self.store(*rows)
            with contextlib.suppress(StoreShapeError):
                read_store(self.db)
            for path in list(self.folder.iterdir()):
                path.unlink()


class TestShape(StoreCase):
    def test_a_missing_table_is_named(self):
        for table in ("session_v2", "session_message"):
            with self.subTest(table=table):
                error = self.assert_shape_error(f"DROP TABLE {table}", recorded=True)
                self.assertIn(f"no table {table}", str(error))

    def test_a_missing_column_is_named(self):
        columns = {
            "session_v2": ("parent_id", "fork_session_id", "version", "cost", *TOTALS),
            "session_message": ("session_id", "type", "seq", "data"),
        }
        for table, names in columns.items():
            for name in names:
                with self.subTest(column=f"{table}.{name}"):
                    self.assert_shape_error(
                        f"ALTER TABLE {table} RENAME COLUMN {name} TO other",
                        recorded=True,
                        says=f"no column {table}.{name}",
                    )

    def test_a_model_that_is_not_an_object_with_two_names(self):
        models = {
            "a string": PLANTED,
            "none": None,
            "a list": [PLANTED],
            "no provider": {"id": PLANTED},
            "no id": {"providerID": PLANTED},
            "an id that is a number": {"id": 7, "providerID": PLANTED},
        }
        for name, model in models.items():
            with self.subTest(model=name):
                self.assert_shape_error(
                    session("a", 1), message("a", 5), message("a", 6, model=model), says="model"
                )

    def test_data_that_is_not_an_object(self):
        texts = (PLANTED, "[1]", '"x"', "", '{"model":', "[" * 100_000, b"\xff{}", None, 7)
        for data in texts:
            with self.subTest(data=str(data)[:20]):
                self.assert_shape_error(
                    "ALTER TABLE session_message RENAME TO old",
                    "CREATE TABLE session_message (session_id, type, seq, data)",
                    session("a", 1),
                    ("INSERT INTO session_message VALUES ('a', 'assistant', 5, ?)", (data,)),
                    says="model",
                )

    def test_a_value_no_sum_could_be_right_with(self):
        cases = {
            "tokens in words": session("a", PLANTED),
            "a fraction of a token": session("a", 1.5),
            "tokens as bytes": session("a", b"12"),
            "a cost in words": session("a", cost=PLANTED),
            "a cost without end": session("a", cost=float("inf")),
            "a cost without a bottom": session("a", cost=float("-inf")),
            "a version as bytes": session("a", version=b"\xff"),
            "a parent as bytes": session("a", parent=b"\xff"),
            "a fork's source as bytes": session("a", fork=b"\xff"),
            "tokens in words, in a fork": session("a", PLANTED, fork="ok"),
            "an id as bytes": session(b"\xff"),
        }
        for name, row in cases.items():
            with self.subTest(case=name):
                self.assert_shape_error(session("ok", 1), row, says="session_v2")

    def test_a_text_that_is_not_utf_8(self):
        # SQLite's own error for one quotes it.
        self.assert_shape_error(
            session("a", 1),
            ("UPDATE session_v2 SET version = ? || CAST(x'ff' AS TEXT)", (PLANTED,)),
        )

    def test_a_name_in_the_schema_that_is_not_utf_8(self):
        # SQLite quotes it in its message, and Python cannot decode the message.
        name = b"\xff" + PLANTED.encode()
        self.assert_shape_error(
            session("a", 1),
            "CREATE TABLE credential (x)",
            "PRAGMA writable_schema = ON",
            "UPDATE sqlite_master SET sql = 'CREATE TABLE x(' WHERE name = 'credential'",
            ("UPDATE sqlite_master SET name = CAST(? AS TEXT) WHERE name = 'credential'", (name,)),
            says="UnicodeDecodeError",
        )

    def test_whatever_is_raised_inside_the_read_is_the_readers_own_refusal(self):
        class _OfOurOwn(Exception):
            pass

        errors = (
            UnicodeDecodeError("utf-8", PLANTED.encode(), 0, 1, PLANTED),
            OverflowError(PLANTED),
            MemoryError(PLANTED),
            RecursionError(PLANTED),
            sqlite3.OperationalError(PLANTED),
            _OfOurOwn(PLANTED),
        )
        # In the function that has the connection, and in what is made of its rows.
        for place in ("_strays", "_is_session", "_model"):
            for error in errors:
                name = type(error).__name__
                raising = unittest.mock.patch.object(opencode_store, place, side_effect=error)
                with self.subTest(place=place, error=name), raising:
                    self.assert_shape_error(recorded=True, says=name)

    def test_a_request_to_stop_passes(self):
        self.store(recorded=True)
        for stop in (KeyboardInterrupt, SystemExit):
            for place in ("_strays", "_model"):
                raising = unittest.mock.patch.object(opencode_store, place, side_effect=stop)
                with self.subTest(stop=stop, place=place), raising, self.assertRaises(stop):
                    read_store(self.db)

    def test_a_number_past_what_any_reader_holds_exactly(self):
        for row in (session("a", 2**53 + 1), session("a", cost=2.0**54), session("a", cost=1e308)):
            with self.subTest(row=row[1][4:6]):
                self.assert_shape_error(row, says="session_v2")
        self.assertEqual(
            read_store(self.store(session("a", 2**53))).sessions[0].tokens_input, 2**53
        )

    def test_a_message_without_a_place(self):
        self.assert_shape_error(session("a", 1), message("a", PLANTED), says="session_message")

    def test_a_message_of_no_session(self):
        # The session's totals went with it: a sum over the others would be too low.
        self.assert_shape_error(session("a", 1), message(PLANTED, 5), says="session_message")

    def test_a_store_without_a_session(self):
        self.assert_shape_error(says="no session")

    def test_a_table_replaced_by_something_that_reads_elsewhere(self):
        columns = "id, parent_id, fork_session_id, version, cost, " + ", ".join(TOTALS)
        values = f"'{PLANTED}', NULL, NULL, '2.2.5', 0.0, 1, 1, 1, 1, 1"
        moved = "ALTER TABLE session_v2 RENAME TO old"
        secret = (f"CREATE TABLE credential ({columns})", f"INSERT INTO credential SELECT {values}")
        shared = (
            "PRAGMA writable_schema = ON",
            (
                "UPDATE sqlite_master SET rootpage = (SELECT rootpage FROM sqlite_master WHERE"
                " name = 'credential') WHERE name = 'session_v2'"
            ),
        )
        cases = {
            "a view of another table": (
                moved,
                *secret,
                "CREATE VIEW session_v2 AS SELECT * FROM credential",
            ),
            "a view of values": (moved, f"CREATE VIEW session_v2 ({columns}) AS SELECT {values}"),
            "a page of another table": (*secret, *shared),
        }
        with contextlib.suppress(sqlite3.Error), sqlite3.connect(":memory:") as probe:
            probe.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
            cases["a virtual table"] = (
                moved,
                f"CREATE VIRTUAL TABLE session_v2 USING fts5({columns})",
                f"INSERT INTO session_v2 SELECT {values}",
            )
        for name, rows in cases.items():
            with self.subTest(case=name):
                self.assert_shape_error(*rows)
            # What else is checked holds without the authorizer too.
            allow = unittest.mock.patch.object(
                opencode_store, "_authorize", lambda *_: sqlite3.SQLITE_OK
            )
            with self.subTest(case=name, authorizer=None), allow:
                self.assert_shape_error(*rows)


def sqlite_error(name: str) -> sqlite3.OperationalError:
    """An error of SQLite as Python raises it, with a text of the store in its message."""
    error = sqlite3.OperationalError(PLANTED)
    error.sqlite_errorname, error.sqlite_errorcode = name, getattr(sqlite3, name)
    return error


class TestAnotherTry(StoreCase):
    """A process that was just stopped can hold the store's files a moment longer. Time is the
    test's own here: it passes only while the reader waits."""

    def setUp(self) -> None:
        super().setUp()
        self.now = 100.0
        self.waits: list[float] = []
        self.connections: list[sqlite3.Connection] = []
        self.between = lambda: None
        real = sqlite3.connect

        def _connect(*args, **kwargs):
            self.connections.append(real(*args, **kwargs))
            return self.connections[-1]

        patch = unittest.mock.patch.object(sqlite3, "connect", _connect)
        patch.start()
        self.addCleanup(patch.stop)

    def _sleep(self, seconds: float) -> None:
        # Nothing of the failed try is alive while the reader waits.
        self.assertIsNone(sys.exc_info()[1])
        waiting = sys._getframe(1)
        self.assertEqual(waiting.f_code.co_name, "read_store")
        for value in waiting.f_locals.values():
            self.assertNotIsInstance(value, (BaseException, sqlite3.Connection, sqlite3.Cursor))
        self.waits.append(seconds)
        self.now += seconds
        self.between()

    def read(self, session_id: str | None = None):
        return read_store(self.db, session_id, sleep=self._sleep, clock=lambda: self.now)

    @contextlib.contextmanager
    def failing(self, error: Exception, times: int | None = None, takes: float = 0.0):
        """The first *times* readings, or all, fail with *error* after *takes* seconds."""
        real, failed = opencode_store._strays, []

        def _strays(*args):
            if times is not None and len(failed) == times:
                return real(*args)
            failed.append(error)
            self.now += takes
            raise error

        self.connections.clear()
        self.waits.clear()
        with unittest.mock.patch.object(opencode_store, "_strays", _strays):
            yield

    def assert_refused(self, name: str) -> None:
        with self.assertRaises(StoreShapeError) as caught:
            self.read()
        said = f"it could not be read (OperationalError {name})"
        self.assertEqual(str(caught.exception), said)
        self.assertIsNone(caught.exception.__cause__)
        self.assertIsNone(caught.exception.__context__)

    PASSING = (
        "SQLITE_IOERR",
        "SQLITE_IOERR_TRUNCATE",
        "SQLITE_IOERR_READ",
        "SQLITE_BUSY",
        "SQLITE_BUSY_RECOVERY",
        "SQLITE_LOCKED",
        "SQLITE_LOCKED_SHAREDCACHE",
    )

    def test_a_reading_that_fails_for_a_moment_is_made_again(self):
        self.store(recorded=True)
        whole = read_store(self.db, PARENT)
        for name in self.PASSING:
            for times in (1, 3):
                with self.subTest(error=name, times=times):
                    with self.failing(sqlite_error(name), times):
                        self.assertEqual(self.read(PARENT), whole)
                    self.assertEqual(len(self.waits), times)
                    # Each try has a connection of its own, closed when it ends.
                    self.assertEqual(len(self.connections), times + 1)
                    for connection in self.connections:
                        with self.assertRaises(sqlite3.ProgrammingError):
                            connection.execute("SELECT 1")

    def test_the_reading_made_again_is_whole(self):
        with writer(self.db, session("a", 1), message("a", 5)) as held:
            real, rows = opencode_store._reading, []

            def _reading(sessions, steps, session_id):
                rows.append((len(sessions), len(steps)))
                return real(sessions, steps, session_id)

            def _more() -> None:
                held.execute(*session("b", 2, parent="a"))
                held.execute(*message("b", 6))

            self.between = _more
            with unittest.mock.patch.object(opencode_store, "_reading", _reading):
                # The try that fails has read everything but the steps.
                real_connect = sqlite3.connect
                failed: list[str] = []

                class _FailsOnTheSteps(sqlite3.Connection):
                    def execute(self, text, *args):
                        if text == opencode_store.STATEMENTS["steps"].text and not failed:
                            failed.append(text)
                            raise sqlite_error("SQLITE_IOERR_SHORT_READ")
                        return super().execute(text, *args)

                def _connect(*args, **kwargs):
                    return real_connect(*args, factory=_FailsOnTheSteps, **kwargs)

                with unittest.mock.patch.object(sqlite3, "connect", _connect):
                    reading = self.read("a")
        self.assertEqual(len(failed), 1)
        self.assertEqual(rows, [(2, 2)])
        self.assertEqual([s.tokens_input for s in reading.sessions], [1, 2])

    def test_it_gives_up_after_three_seconds_with_the_refusal_of_one_try(self):
        self.store(recorded=True)
        for name in self.PASSING:
            with self.subTest(error=name), self.failing(sqlite_error(name)):
                started = self.now
                self.assert_refused(name)
                self.assertGreater(len(self.waits), 1)
                self.assertLessEqual(self.now - started, 3)
                self.assertGreater(self.now - started + self.waits[-1], 3)

    def test_the_time_of_the_tries_counts(self):
        self.store(recorded=True)
        with self.failing(sqlite_error("SQLITE_IOERR"), takes=1.0):
            self.assert_refused("SQLITE_IOERR")
            self.assertEqual(len(self.connections), 3)
        # SQLite waits for a lock by itself, for longer than the reader tries again.
        with self.failing(sqlite_error("SQLITE_BUSY"), takes=5.0):
            self.assert_refused("SQLITE_BUSY")
            self.assertEqual((len(self.connections), self.waits), (1, []))

    def test_every_other_failure_is_read_once(self):
        self.store(recorded=True)
        for name in (
            "SQLITE_AUTH",
            "SQLITE_CANTOPEN",
            "SQLITE_CORRUPT",
            "SQLITE_ERROR",
            "SQLITE_FULL",
            "SQLITE_NOTADB",
            "SQLITE_READONLY",
        ):
            with self.subTest(error=name), self.failing(sqlite_error(name)):
                self.assert_refused(name)
                self.assertEqual((len(self.connections), self.waits), (1, []))
        # Without SQLite's own code an error is of no class, whatever its message or type says.
        for error in (
            sqlite3.OperationalError("database is locked"),
            OSError(5, PLANTED),
            TimeoutError(PLANTED),
            StoreShapeError("another shape"),
        ):
            with self.subTest(error=type(error).__name__), self.failing(error):
                with self.assertRaises(StoreShapeError):
                    self.read()
                self.assertEqual((len(self.connections), self.waits), (1, []))

    def test_a_damaged_or_refused_store_is_read_once(self):
        def _damaged() -> None:
            self.store(recorded=True)
            Path(f"{self.db}-wal").unlink()
            self.db.write_bytes(PLANTED.encode() * 500)

        cases = {
            "no database": _damaged,
            "no session": lambda: self.store(),
            "no table": lambda: self.store("DROP TABLE session_message"),
            "a view": lambda: self.store(
                "ALTER TABLE session_v2 RENAME TO old", "CREATE VIEW session_v2 AS SELECT 1"
            ),
            "a value": lambda: self.store(session("a", PLANTED)),
        }
        for case, make in cases.items():
            make()
            self.connections.clear()
            with self.subTest(case=case):
                with self.assertRaises(StoreShapeError):
                    self.read()
                self.assertEqual((len(self.connections), self.waits), (1, []))

    def test_a_request_to_stop_passes_while_it_waits(self):
        self.store(recorded=True)
        for stop in (KeyboardInterrupt, SystemExit):

            def _stop(stop=stop) -> None:
                raise stop

            self.between = _stop
            with self.subTest(stop=stop), self.failing(sqlite_error("SQLITE_BUSY")):
                with self.assertRaises(stop) as caught:
                    self.read()
                self.assertIsNone(caught.exception.__context__)

    def _mapped_store(self) -> mmap.mmap:
        """A store whose process is gone and whose ``-shm`` file is mapped still, by the test."""
        self.store(recorded=True)
        shm = Path(f"{self.db}-shm")
        shm.write_bytes(bytes(32768))
        with open(shm, "r+b") as file:
            held = mmap.mmap(file.fileno(), 0)
        self.addCleanup(held.close)
        return held

    def _sqlite_reads_past_a_mapping(self) -> bool:
        """Whether SQLite by itself reads such a store, asked without the reader. Any error but the
        measured one is raised."""
        held = self._mapped_store()
        try:
            uri = f"{self.db.resolve().as_uri()}?mode=ro"
            with contextlib.closing(sqlite3.connect(uri, uri=True)) as connection:
                connection.execute("SELECT count(*) FROM session_v2").fetchone()
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode != sqlite3.SQLITE_IOERR_TRUNCATE:
                raise
            return False
        finally:
            held.close()
        return True

    @unittest.skipUnless(os.name == "nt", "only Windows refuses to cut a file that is mapped")
    def test_a_shm_file_that_is_still_mapped_is_waited_for(self):
        # What a process stopped a moment ago leaves on a busy machine, held here by the test.
        if self._sqlite_reads_past_a_mapping():
            self.skipTest(
                f"SQLite {sqlite3.sqlite_version} reads past a mapped -shm file here "
                f"(Python {platform.python_version()}, Windows {platform.version()})"
            )
        held = self._mapped_store()
        self.assert_refused("SQLITE_IOERR_TRUNCATE")
        self.waits.clear()
        self.between = held.close
        self.assertEqual(len(self.read().sessions), 2)
        self.assertEqual(len(self.waits), 1)


class TestWhatItRuns(StoreCase):
    """One function of the module holds a connection, and it runs a fixed list."""

    TREE = ast.parse(Path(opencode_store.__file__).read_text(encoding="utf-8"))

    def test_one_function_connects_and_the_uri_is_read_only(self):
        holders = [
            node.name
            for node in ast.walk(self.TREE)
            if isinstance(node, ast.FunctionDef)
            and any(isinstance(n, ast.Attribute) and n.attr == "connect" for n in ast.walk(node))
        ]
        self.assertEqual(len(holders), 1)
        source = Path(opencode_store.__file__).read_text(encoding="utf-8")
        self.assertIn('"?mode=ro"', source)
        for word in ("immutable", "subprocess", "backup", "iterdump", "VACUUM"):
            self.assertNotIn(word, source)

    def _executed(self) -> list:
        """What a reading asks of its connection, in order."""
        seen: list = []
        real = sqlite3.connect

        class _Recorder(sqlite3.Connection):
            def set_authorizer(self, callback):
                seen.append(callback)
                super().set_authorizer(callback)

            def execute(self, text, *args):
                seen.append(text)
                return super().execute(text, *args)

        def _connect(*args, **kwargs):
            return real(*args, factory=_Recorder, **kwargs)

        self.store(recorded=True)
        with unittest.mock.patch.object(sqlite3, "connect", _connect):
            read_store(self.db)
        return seen

    def test_only_the_listed_statements_run_each_after_its_explain(self):
        first, *seen = self._executed()
        self.assertIs(first, opencode_store._authorize)
        ran = [text for text in seen if not text.startswith("EXPLAIN ")]
        listed = {s.text for s in opencode_store.STATEMENTS.values()}
        self.assertEqual(set(ran), listed)
        for text in ran:
            self.assertEqual(seen[seen.index(text) - 1], f"EXPLAIN {text}")
        self.assertEqual((ran.count("BEGIN DEFERRED"), ran.count("COMMIT")), (1, 1))
        first, last = ran.index("BEGIN DEFERRED"), ran.index("COMMIT")
        self.assertTrue(all(first < i < last for i, t in enumerate(ran) if t.startswith("SELECT")))

    def test_the_authorizer_alone_refuses_every_other_access(self):
        columns = "id TEXT, value TEXT, title TEXT"
        self.store(
            "ALTER TABLE session_v2 ADD COLUMN title TEXT",
            f"CREATE TABLE credential ({columns})",
            recorded=True,
        )
        with contextlib.closing(sqlite3.connect(self.db)) as connection:
            connection.set_authorizer(opencode_store._authorize)
            for statement in opencode_store.STATEMENTS.values():
                connection.execute(statement.text).fetchall()
            for text in (
                "SELECT * FROM credential",
                "SELECT value FROM credential",
                "SELECT count(*) FROM credential",
                "SELECT title FROM session_v2",
                "SELECT id FROM session_v2 WHERE title IS NULL",
                "SELECT sql FROM sqlite_master",
                "PRAGMA table_info(credential)",
                "PRAGMA journal_mode = DELETE",
                "ATTACH ':memory:' AS other",
                "DELETE FROM session_v2",
                "CREATE TABLE t (x)",
                "SELECT load_extension('x')",
            ):
                with self.subTest(statement=text), self.assertRaises(sqlite3.DatabaseError):
                    connection.execute(text).fetchall()

    def test_the_authorizer_asks_where_an_access_comes_from(self):
        read = (sqlite3.SQLITE_READ, "session_v2", "id")
        self.assertEqual(opencode_store._authorize(*read, "main", None), sqlite3.SQLITE_OK)
        for database, source in (("temp", None), ("other", None), ("main", "a_view")):
            with self.subTest(database=database, source=source):
                found = opencode_store._authorize(*read, database, source)
                self.assertEqual(found, sqlite3.SQLITE_DENY)

    def test_the_check_of_the_pages_sees_what_a_statement_opens(self):
        with contextlib.closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE session_v2 (id, cost)")
            db.execute("CREATE INDEX of_it ON session_v2 (cost)")
            db.execute("CREATE TABLE other (id)")
            # The same root page as session_v2, in another database.
            db.execute("CREATE TEMP TABLE elsewhere (id)")
            schema = db.execute("SELECT type, name, tbl_name, rootpage FROM sqlite_master")
            schema = schema.fetchall()
            cases = {
                "SELECT id FROM main.session_v2": False,
                "SELECT cost FROM main.session_v2 WHERE cost > 1": False,
                "SELECT id FROM other": True,
                "SELECT id FROM session_v2 JOIN other USING (id)": True,
                "SELECT id FROM temp.elsewhere": True,
                "SELECT 1": True,
                "DELETE FROM session_v2 WHERE id = 1": True,
                "SELECT DISTINCT id FROM session_v2": True,
            }
            for text, strays in cases.items():
                with self.subTest(statement=text):
                    program = db.execute(f"EXPLAIN {text}").fetchall()
                    statement = opencode_store._Statement(text, "session_v2")
                    self.assertEqual(opencode_store._strays(statement, program, schema), strays)

    def test_what_it_returns_is_plain(self):
        def _walk(value):
            yield value
            if dataclasses.is_dataclass(value):
                value = [getattr(value, f.name) for f in dataclasses.fields(value)]
            if isinstance(value, (list, tuple)):
                for item in value:
                    yield from _walk(item)

        reading = read_store(self.store(recorded=True), PARENT)
        kinds = {type(v) for v in _walk(reading)}
        plain = {str, int, float, tuple, type(None)}
        ours = {opencode_store.StoreReading, opencode_store.StoreSession}
        self.assertLessEqual(kinds, plain | ours)


# ---------------------------------------------------------------------------
# The runner
# ---------------------------------------------------------------------------

KEYS = [
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "reasoning_tokens",
]


# A step that started, and nothing after it.
STARTED = json.dumps({"type": "step_start", "sessionID": "s", "part": {}}) + "\n"
# An answer whose last step gives neither tokens nor a cost.
ANSWER_WITHOUT_A_NUMBER = "".join(
    json.dumps({"type": kind, "sessionID": "s", "timestamp": 1, "part": part}) + "\n"
    for kind, part in (
        ("step_start", {}),
        ("text", {"text": "a"}),
        ("step_finish", {"reason": "stop"}),
    )
)


def stream_of(id: str, stdout: str) -> str:
    """*stdout* with every event of the session *id*."""
    events = [json.loads(line) for line in stdout.splitlines()]
    return "".join(json.dumps({**event, "sessionID": id}) + "\n" for event in events)


class TestRunner(OpencodeCase):
    def setUp(self) -> None:
        super().setUp()
        named = {
            name: {"name": name, "cost": {"input": 3, "output": 15}}
            for name in (STUB[1], OTHER[1], "deep/model")
        }
        without_models = provider()
        del without_models["models"]
        self.write_providers({"stub": provider(models=named), "none": without_models})

    def attempt(self, result, *rows, **kw):
        """A process that leaves a store with *rows* and then ends as *result*."""

        def _run(env):
            db = Path(env["OPENCODE_DB"])
            for end in ("", "-wal", "-shm"):
                Path(f"{db}{end}").unlink(missing_ok=True)
            leave(db, *rows, **kw)
            return result

        return _run

    def run_all(self, *results):
        """The record of a call whose attempts end as *results*, and the warnings it gave."""
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            record = OpencodeCliRunner(
                allowed_tools=["read"], spawn=RecordingSpawn(*results), sleep=lambda _s: None
            ).execute("x", self.workspace, arm())
        self.assertEqual(self.left_behind(), [])
        said = [str(w.message) for w in caught]
        self.assertNotIn(PLANTED, repr((record.usage, record.result_text, said)))
        return record, said

    def assert_fell_back(self, record, said) -> None:
        self.assertEqual(record.usage["usage_source"], "stream")
        self.assertNotIn("sessions", record.usage)
        self.assertEqual((record.model_id, record.models_seen, record.cli_version), ("", [], ""))
        self.assertEqual(len([w for w in said if "usage_source=stream" in w]), 1, said)

    def assert_nobody_read(self, record, said) -> None:
        """That neither the store nor the stream gave a number, and the row says it."""
        self.assertEqual((record.usage, record.cost_source), ({}, "none"))
        self.assertEqual((record.tokens_in, record.tokens_out, record.cost_usd_est), (0, 0, 0.0))
        self.assertEqual((record.model_id, record.models_seen, record.cli_version), ("", [], ""))
        self.assertEqual(len([w for w in said if "could not be used" in w]), 1, said)
        self.assertEqual(len([w for w in said if "cost_source=none" in w]), 1, said)
        self.assertNotIn("usage_source", repr(said))

    def test_the_recorded_call(self):
        record, said = self.run_all(self.attempt(done(fixture("multi-step")), recorded=True))
        self.assertIs(record.status, ExitStatus.OK)
        # The child's two steps are in the store and not in the stream.
        self.assertEqual(
            record.usage,
            {
                **dict.fromkeys(KEYS, 0),
                "input_tokens": 5,
                "output_tokens": 5,
                "usage_source": "store",
                "sessions": 2,
            },
        )
        self.assertEqual((record.tokens_in, record.tokens_out, record.num_turns), (5, 5, 3))
        self.assertAlmostEqual(record.cost_usd_est, 9e-05)
        self.assertEqual(record.cost_source, "configured")
        self.assertEqual((record.model_id, record.cli_version), ("stub/stub-model", "2.2.5"))
        self.assertEqual(record.models_seen, ["stub/stub-model"])
        self.assertEqual(said, [])

    def test_each_key_takes_its_own_total(self):
        rows = (session("s", 11, 12, 13, 14, 15, cost=0.5), session("t", 100, 0, 0, 0, 0))
        record, _ = self.run_all(self.attempt(done(step_stream("a")), *rows))
        self.assertEqual([record.usage[k] for k in KEYS], [111, 12, 14, 15, 13])
        self.assertEqual(record.usage["sessions"], 2)
        self.assertEqual((record.tokens_in, record.tokens_out, record.tokens_cache), (111, 12, 29))
        self.assertEqual(record.cost_usd_est, 0.5)

    def test_every_attempt_is_summed_and_the_last_gives_the_rest(self):
        failed = done(stream_of("one", error_stream(status=503)), 1)
        first = (session("one", 7, cost=0.25, version="2.2.5"), message("one", 5, model=OTHER))
        second = (
            session("two", 2, 1, cost=0.5),
            message("two", 5),
            message("two", 14, model=OTHER),
            message("two", 23),
        )
        record, said = self.run_all(
            self.attempt(failed, *first),
            self.attempt(done(stream_of("two", step_stream("b"))), *second, *first),
        )
        self.assertIs(record.status, ExitStatus.OK)
        self.assertEqual((record.tokens_in, record.cost_usd_est), (9, 0.75))
        self.assertEqual(record.usage["sessions"], 2)
        self.assertEqual((record.num_turns, record.model_id), (3, "stub/stub-model"))
        self.assertEqual(record.cli_version, "2.2.5")
        self.assertEqual(sorted(record.models_seen), ["stub/other", "stub/stub-model"])
        self.assertEqual(len(record.models_seen), 2)
        self.assertEqual(said, [])

    def test_a_call_that_was_stopped_is_read_too(self):
        expired = subprocess.TimeoutExpired(["oc"], 7, output=stream_of("a", step_stream("x")))
        rows = (session("a", 40, 4, cost=0.5), message("a", 5), message("a", 14))
        record, said = self.run_all(self.attempt(expired, *rows))
        self.assertIs(record.status, ExitStatus.TIMEOUT)
        self.assertEqual((record.tokens_in, record.num_turns, record.cost_usd_est), (40, 2, 0.5))
        self.assertEqual((record.usage["usage_source"], said), ("store", []))

    def test_a_store_that_could_not_be_read_at_first_is_the_runs(self):
        expired = subprocess.TimeoutExpired(["oc"], 7, output=stream_of("a", step_stream("x")))
        rows = (session("a", 40, 4, cost=0.5), session("b", 2, cost=0.5, parent="a"))
        real, failed = opencode_store._strays, []

        def _strays(*args):
            if failed:
                return real(*args)
            failed.append(args)
            raise sqlite_error("SQLITE_IOERR_TRUNCATE")

        with (
            unittest.mock.patch.object(opencode_store, "_strays", _strays),
            unittest.mock.patch.dict(read_store.__kwdefaults__, {"sleep": lambda _s: None}),
        ):
            record, said = self.run_all(self.attempt(expired, *rows))
        self.assertEqual(len(failed), 1)
        self.assertEqual((record.usage["usage_source"], record.usage["sessions"]), ("store", 2))
        self.assertEqual(said, [])

    def test_a_call_that_streamed_nothing_takes_the_one_session_there_is(self):
        expired = subprocess.TimeoutExpired(["oc"], 7)
        record, _ = self.run_all(self.attempt(expired, session("a", 40, cost=0.5), message("a", 5)))
        self.assertEqual((record.tokens_in, record.num_turns), (40, 1))
        # The store has what its steps consumed, and nothing says that it was all.
        self.assertEqual((record.cost_usd_est, record.cost_source), (0.5, "none"))
        self.assertEqual(record.model_id, "stub/stub-model")

    def test_a_last_attempt_that_left_no_trace_does_not_take_an_earlier_ones_turns(self):
        failed = done(stream_of("one", step_stream("a", error=error_stream(status=503))), 1)
        rows = (session("one", 9, cost=0.5), message("one", 5), message("one", 6))
        record, _ = self.run_all(
            self.attempt(failed, *rows),
            self.attempt(subprocess.TimeoutExpired(["oc"], 7), *rows),
        )
        self.assertEqual((record.tokens_in, record.usage["usage_source"]), (9, "store"))
        self.assertEqual((record.num_turns, record.model_id, record.cli_version), (0, "", ""))
        self.assertEqual(record.models_seen, ["stub/stub-model"])

    def test_a_store_that_cannot_be_read_gives_way_to_the_stream_and_the_row_says_so(self):
        stream = stream_of("a", step_stream("x", cost=0.5, tokens=3))
        good = (session("a", 40), message("a", 5))
        stores = {
            "no table": ("DROP TABLE session_message",),
            "no column": ("ALTER TABLE session_v2 RENAME COLUMN cost TO other",),
            "a model in words": (*good, message("a", 6, model=PLANTED)),
            "tokens in words": (session("a", PLANTED),),
            "no session": (),
        }
        for name, rows in stores.items():
            with self.subTest(store=name):
                record, said = self.run_all(self.attempt(done(stream), *rows))
                self.assert_fell_back(record, said)
                self.assertEqual((record.tokens_in, record.num_turns), (3, 1))
                self.assertEqual((record.cost_usd_est, record.cost_source), (0.5, "configured"))
                self.assertEqual(set(record.usage), {*KEYS, "usage_source"})

    def test_without_a_store_a_call_that_gave_a_number_is_marked(self):
        ends = {
            "an answer": done(step_stream("a")),
            "an answer that says 0": done(step_stream("a", tokens=0)),
            "a failure after a step": done(step_stream("a", error=error_stream(status=400)), 1),
            "a call stopped after a step": subprocess.TimeoutExpired(
                ["oc"], 7, output=step_stream("a", reason="tool-calls")
            ),
            **{
                name: done(STARTED + json.dumps({"type": "step_finish", "part": part}))
                for name, part in {
                    "a negative count alone": {"reason": "stop", "tokens": {"input": -1}},
                    "tokens and no cost": {"reason": "stop", "tokens": {"input": 4}},
                }.items()
            },
        }
        for name, end in ends.items():
            with self.subTest(end=name):
                self.assert_fell_back(*self.run_all(end))

    def test_a_store_that_lacks_a_session_the_streams_name_is_not_summed(self):
        # What the missing one consumed is only in the stream, whether it is the last or not.
        failed = done(stream_of("one", step_stream(tokens=50, error=error_stream(status=503))), 1)
        last = done(stream_of("two", step_stream("b", tokens=2)))
        one, two = session("one", 60), session("two", 3)
        stores = {
            "the first is gone": (two,),
            "the last is gone": (one,),
        }
        for name, rows in stores.items():
            with self.subTest(store=name):
                record, said = self.run_all(self.attempt(failed, one), self.attempt(last, *rows))
                self.assert_fell_back(record, said)
                self.assertEqual(record.tokens_in, 52)

    def test_a_fork_made_inside_an_attempt_is_summed_and_gives_nothing_else(self):
        # An agent with a shell can fork its session, in the attempt that failed or in the last.
        failed = done(stream_of("one", error_stream(status=503)), 1)
        first = (
            session("one", 7, 1, cost=0.25),
            message("one", 5),
            session("f", 100, 10, cost=2.0, fork="one"),
            message("f", 5),
            message("f", 9, model=OTHER),
            session("g", 1000, 100, cost=4.0, fork="f"),
            message("g", 99, model=OTHER),
        )
        second = (session("two", 2, 1, cost=0.5), message("two", 5), message("two", 14))
        record, said = self.run_all(
            self.attempt(failed, *first),
            self.attempt(done(stream_of("two", step_stream("b"))), *first, *second),
        )
        self.assertEqual((record.tokens_in, record.tokens_out), (1109, 112))
        self.assertEqual((record.cost_usd_est, record.cost_source), (6.75, "configured"))
        self.assertEqual((record.usage["sessions"], record.usage["usage_source"]), (4, "store"))
        self.assertEqual((record.num_turns, record.model_id), (2, "stub/stub-model"))
        self.assertEqual(record.cli_version, "2.2.5")
        # What a fork consumed is in the sums, so its model was seen.
        self.assertEqual(record.models_seen, ["stub/stub-model", "stub/other"])
        self.assertEqual(said, [])

    def test_the_measured_forks_are_all_in_the_row(self):
        stream = stream_of("S", step_stream("a"))
        record, said = self.run_all(self.attempt(done(stream), *FORKS))
        fresh, out, reasoning, read, write = FORKS_SUMMED
        self.assertEqual([record.usage[k] for k in KEYS], [fresh, out, read, write, reasoning])
        self.assertEqual((record.usage["sessions"], record.cost_usd_est), (6, 205114.5))
        self.assertEqual((record.num_turns, record.model_id), (6, "stub/stub-model"))
        self.assertEqual(said, [])

    def test_a_session_the_stream_names_that_is_a_fork_or_a_child_is_summed_too(self):
        # Neither is a top session, but the sums lack nothing.
        for kind in ("fork", "parent"):
            with self.subTest(link=kind):
                rows = (session("one", 60, 6), session("s", 3, 3, **{kind: "one"}), message("s", 5))
                stream = stream_of("s", step_stream("a", cost=0.5))
                record, _ = self.run_all(self.attempt(done(stream), *rows))
                self.assertEqual((record.tokens_in, record.usage["usage_source"]), (63, "store"))
                self.assertEqual((record.num_turns, record.model_id), (1, ""))
                self.assertEqual(record.cli_version, "")

    def reported(self, *kinds) -> tuple[list, list[str], str]:
        """The records of calls that end as *kinds*, each a tuple of attempts, their warnings, and
        the scorecard of a bank in which each is one completed trial."""
        keys = {"bank": "b", "task_id": "t", "dataset_version": "1", "config_hash": "c" * 64}
        shared = {**keys, "tool_git_sha": "", "pin_level": "strong", "cli_version": ""}
        records, warned = [], []
        # Outside the call's temporary folder, which is checked to be empty after a call.
        with tempfile.TemporaryDirectory(dir=self.root) as folder:
            books = Path(folder)
            for repeat, attempts in enumerate(kinds):
                record, said = self.run_all(*attempts)
                records.append(record)
                warned += said
                run = ledger.RunRecord(
                    **shared,
                    repeat=repeat,
                    usage=record.usage,
                    turns=record.num_turns,
                    duration=1.0,
                    exit_code=0,
                    cost_usd_est=record.cost_usd_est,
                    cost_source=record.cost_source,
                )
                trial = ledger.TrialRecord(
                    **shared, repeat=repeat, status="completed", verifier_results={"ok": True}
                )
                ledger.append_record("b", run, ledger_dir=books)
                ledger.append_record("b", trial, ledger_dir=books)
            self.per_trial = report.render_per_trial("b", report.per_trial_rows("b", books))
            card = report.render("b", ledger_dir=books, report_dir=books / "report")
            return records, warned, card.read_text(encoding="utf-8")

    def assert_part_of_the_cost(
        self, *attempts, usd: float, tokens: int, source: str | None
    ) -> str:
        """That the call's cost is recorded as unknown and shown as a floor, its numbers kept.
        *source* is None when there is no number to keep. Gives the warning."""
        whole = (self.attempt(done(step_stream("a", cost=1.0)), session("s", 1, 1, cost=1.0)),)
        (record, other), said, card = self.reported(attempts, whole)
        self.assertEqual((record.cost_usd_est, record.tokens_in), (usd, tokens))
        self.assertEqual(record.usage.get("usage_source"), source)
        self.assertEqual(record.usage == {}, source is None)
        self.assertEqual((record.cost_source, other.cost_source), ("none", "configured"))
        self.assertIn("≥1.0000 |", card)
        self.assertIn("cost recorded on 1 of 2 runs", card)
        self.assertEqual(self.per_trial.count("* |"), 1)
        (about,) = [w for w in said if "cost_source=none" in w]
        return about

    def test_a_store_below_the_stream_is_part_of_the_cost(self):
        stream = done(stream_of("s", step_stream("a", tokens=4, cost=0.5)))
        cases = {
            "nothing at all": ((session("s"),), 0.0, 0),
            "fewer of one kind of token": ((session("s", 5, 3, cost=0.5),), 0.5, 5),
            "a lower cost alone": ((session("s", 5, 5, cost=0.1),), 0.1, 5),
            # The sum is not below the stream's, but the stream has nothing of the child.
            "the child hides it": (
                (session("s", 1, 1, cost=0.1), session("c", 9, 9, cost=0.9, parent="s")),
                1.0,
                10,
            ),
        }
        for name, (rows, usd, tokens) in cases.items():
            with self.subTest(store=name):
                about = self.assert_part_of_the_cost(
                    self.attempt(stream, *rows), usd=usd, tokens=tokens, source="store"
                )
                self.assertIn("less than", about)

    def test_a_stream_that_names_no_session_is_compared_with_all_of_them(self):
        stream = step_stream("a", tokens=4, cost=0.5).replace('"sessionID": "s", ', "")
        self.assertNotIn("sessionID", stream)
        rows = (session("s", 1, 1, cost=0.1), session("c", 1, 1, cost=0.1, parent="s"))
        about = self.assert_part_of_the_cost(
            self.attempt(done(stream), *rows), usd=0.2, tokens=2, source="store"
        )
        self.assertIn("less than", about)
        rows = (session("s", 3, 3, cost=0.4), session("c", 1, 1, cost=0.1, parent="s"))
        record, said = self.run_all(self.attempt(done(stream), *rows))
        self.assertEqual((record.cost_source, said), ("configured", []))

    def test_a_store_at_the_streams_numbers_is_whole(self):
        # Three times 0.1 is not 0.3 to a float.
        stream = "".join(step_stream(r, reason=r, tokens=1, cost=0.1) for r in ("a", "b", "stop"))
        rows = (session("s", 3, 3, cost=0.3), message("s", 5))
        record, said = self.run_all(self.attempt(done(stream), *rows))
        self.assertEqual((record.cost_source, said), ("configured", []))

    def test_a_stream_that_lacks_a_cost_is_part_of_the_cost(self):
        priced = done(stream_of("two", step_stream("a", tokens=2, cost=0.5)))
        finished = step_stream("a", reason="tool-calls", tokens=2, cost=0.5)
        no_cost = STARTED + json.dumps({"type": "step_finish", "part": {"reason": "stop"}}) + "\n"
        cases = {
            "an attempt that gave no number": (done(error_stream(status=503), 1), priced),
            "a step that was cut off": (done(finished + STARTED),),
            "a step that gave no cost": (done(finished + no_cost),),
            "a step cut off before another": (
                done(STARTED + step_stream("a", tokens=2, cost=0.5)),
            ),
        }
        for name, attempts in cases.items():
            with self.subTest(stream=name):
                about = self.assert_part_of_the_cost(*attempts, usd=0.5, tokens=2, source="stream")
                self.assertIn("without a cost", about)
        record, _ = self.run_all(priced)
        self.assertEqual(
            (record.cost_source, record.usage["usage_source"]), ("configured", "stream")
        )

    def test_an_attempt_with_tokens_and_no_cost_beside_a_priced_one_in_the_stream(self):
        failed = done(step_stream("a", tokens=3, error=error_stream(status=503)), 1)
        about = self.assert_part_of_the_cost(
            failed, done(step_stream("b", cost=0.5, tokens=2)), usd=0.5, tokens=5, source="stream"
        )
        self.assertIn("without a cost", about)

    def test_a_session_without_a_cost_beside_a_priced_one_is_part_of_the_cost(self):
        rows = (session("s", 5, 5, cost=0.5), session("c", 0, 0, 0, 7, parent="s"))
        about = self.assert_part_of_the_cost(
            self.attempt(done(step_stream("a")), *rows), usd=0.5, tokens=5, source="store"
        )
        self.assertIn("tokens and no cost", about)
        # One that consumed nothing lacks no cost.
        rows = (session("s", 5, 5, cost=0.5), session("c", parent="s"))
        record, said = self.run_all(self.attempt(done(step_stream("a")), *rows))
        self.assertEqual((record.cost_source, said), ("configured", []))

    def test_a_process_stopped_before_its_run_ended_is_part_of_the_cost(self):
        # opencode writes a step_start only when the provider begins to answer, so a request may be
        # waiting after a step that asked for a tool, and nothing in the stream shows it.
        first = step_stream("a", reason="tool-calls", tokens=9, cost=0.5)
        ends = {
            "timed out in a later step": subprocess.TimeoutExpired(
                ["oc"], 7, output=first + STARTED
            ),
            "killed in a later step": done(first + STARTED, 1),
            "timed out between two steps": subprocess.TimeoutExpired(["oc"], 7, output=first),
            "killed between two steps": done(first, 1),
        }
        for name, end in ends.items():
            for source, call in {
                "store": self.attempt(end, session("s", 9, 9, cost=0.5), message("s", 5)),
                "stream": end,
            }.items():
                with self.subTest(end=name, numbers=source):
                    about = self.assert_part_of_the_cost(call, usd=0.5, tokens=9, source=source)
                    self.assertIn("stopped before", about)

    def test_a_process_stopped_in_its_first_step_is_an_unknown_cost(self):
        ends = {
            "timed out in the step": subprocess.TimeoutExpired(["oc"], 7, output=STARTED),
            "timed out before any output": subprocess.TimeoutExpired(["oc"], 7),
            "killed in the step": done(STARTED, 1),
            "killed before any output": done("", 1),
        }
        for name, end in ends.items():
            for source, call in {
                "store": self.attempt(end, session("s"), message("s", 5)),
                None: end,
            }.items():
                with self.subTest(end=name, numbers=source):
                    about = self.assert_part_of_the_cost(call, usd=0.0, tokens=0, source=source)
                    self.assertIn("stopped before", about)

    def test_an_attempt_that_was_stopped_beside_one_that_ended(self):
        one, two = session("one", 5, 5, cost=0.5), session("two", 5, 5, cost=0.5)
        priced = stream_of("one", step_stream(cost=0.5, tokens=5, error=error_stream(status=503)))
        ended = done(stream_of("two", step_stream("b", cost=0.5, tokens=5)))
        half = stream_of("one", step_stream("a", reason="tool-calls", cost=0.5, tokens=5))
        cases = {
            "the last": (done(priced, 1), subprocess.TimeoutExpired(["oc"], 7, output="")),
            "the first": (done(half, 1, "ECONNRESET"), ended),
        }
        for name, (first, last) in cases.items():
            with self.subTest(stopped=name):
                rows = (one, two) if last is ended else (one,)
                about = self.assert_part_of_the_cost(
                    self.attempt(first, one),
                    self.attempt(last, *rows),
                    usd=0.5 * len(rows),
                    tokens=5 * len(rows),
                    source="store",
                )
                self.assertIn("stopped before", about)

    def test_a_process_that_reached_its_end_is_whole(self):
        ends = {
            "timed out after its last step": subprocess.TimeoutExpired(
                ["oc"], 7, output=step_stream("a", tokens=9, cost=0.5)
            ),
            "a non-zero exit after it": done(step_stream("a", tokens=9, cost=0.5), 1),
        }
        for name, end in ends.items():
            for source, call in {
                "store": self.attempt(end, session("s", 9, 9, cost=0.5)),
                "stream": end,
            }.items():
                with self.subTest(end=name, numbers=source):
                    record, said = self.run_all(call)
                    self.assertEqual(record.cost_source, "configured")
                    self.assertEqual([w for w in said if "cost_source" in w], [])

    def test_totals_that_are_all_negative_are_no_known_zero(self):
        end = done(step_stream("a", tokens=0))
        for row in (
            session("s", -1, -1, -1, -1, -1, cost=-1.0),
            session("s", -4),
            session("s", cost=-1.0),
        ):
            with self.subTest(row=row[1][4:]):
                about = self.assert_part_of_the_cost(
                    self.attempt(end, row), usd=0.0, tokens=0, source="store"
                )
                self.assertIn("negative", about)

    def test_a_consumption_nobody_read_is_an_empty_usage_and_an_unknown_cost(self):
        ends = {
            "an answer without a number": done(ANSWER_WITHOUT_A_NUMBER),
            "a failure without a number": done(error_stream(status=400), 1),
            "a failure in its first step": done(fixture("error-404"), 1),
            "no output": done("", 1),
            "a call stopped before any output": subprocess.TimeoutExpired(["oc"], 7),
        }
        for name, end in ends.items():
            with self.subTest(end=name):
                self.assert_nobody_read(*self.run_all(end))
                self.assert_nobody_read(*self.run_all(self.attempt(end, "DROP TABLE session_v2")))

    def test_a_stream_that_says_0_beside_no_store_is_an_unknown_cost(self):
        record, said = self.run_all(done(step_stream("a", tokens=0)))
        self.assert_fell_back(record, said)
        self.assertEqual((record.cost_source, record.cost_usd_est), ("none", 0.0))
        self.assertEqual(len([w for w in said if "cost_source=none" in w]), 1, said)

    def test_a_call_that_ended_by_itself_over_an_empty_store_is_a_known_zero(self):
        ends = {
            "an answer without a number": done(ANSWER_WITHOUT_A_NUMBER),
            "a failure it names": done(error_stream(status=400), 1),
            "a failure in its first step": done(fixture("error-404"), 1),
        }
        for name, end in ends.items():
            with self.subTest(end=name):
                rows = [session(id) for id in ("s", "ses_d606f0632ffeZzDoI7XsvWm5er")]
                record, said = self.run_all(self.attempt(end, *rows))
                self.assertEqual((record.cost_source, said), ("reported", []))

    def test_the_reports_read_it_as_unknown_and_a_read_zero_as_zero(self):
        end = done(ANSWER_WITHOUT_A_NUMBER)
        _, _, card = self.reported((end,), (self.attempt(end, session("s")),))
        self.assertEqual(self.per_trial.count("| 0.0000* |"), 1)
        self.assertEqual(self.per_trial.count("| 0.0000 |"), 1)
        self.assertIn("cost recorded on 1 of 2 runs", card)

    def test_a_call_that_never_started_has_no_usage(self):
        record, said = self.run_all(FileNotFoundError("oc"))
        self.assertIs(record.status, ExitStatus.INFRASTRUCTURE)
        self.assertEqual((record.usage, record.cost_source, said), ({}, "reported", []))

    def test_where_a_cost_came_from(self):
        cases = {
            "a price was declared": (session("s", 5, cost=0.5), 0.5, "configured", 0),
            "tokens without a price": (session("s", 5), 0.0, "none", 1),
            "nothing consumed": (session("s"), 0.0, "reported", 0),
        }
        for name, (row, usd, source, warned) in cases.items():
            with self.subTest(case=name):
                record, said = self.run_all(self.attempt(done(step_stream("a", tokens=0)), row))
                self.assertEqual((record.cost_usd_est, record.cost_source), (usd, source))
                self.assertEqual(len([w for w in said if "no cost" in w]), warned)

    def test_a_negative_number_marks_the_run_wherever_it_was(self):
        bad = stream_of("s", step_stream("a") + step_stream("b", cost=-1))
        rows = (session("s", -5, 7, cost=-2),)
        in_stream = "stream, attempt 1, step 2: negative cost"
        in_store = [
            "store, session 1 of 1: negative cost",
            "store, session 1 of 1: negative tokens_input",
        ]
        record, _ = self.run_all(self.attempt(done(bad), *rows))
        self.assertEqual(record.usage["anomalies"], [*in_store, in_stream])
        self.assertEqual((record.tokens_in, record.tokens_out, record.cost_usd_est), (0, 7, 0.0))
        record, said = self.run_all(done(bad))
        self.assert_fell_back(record, said)
        self.assertEqual(record.usage["anomalies"], [in_stream])
        self.assertEqual(json.loads(json.dumps(record.usage)), record.usage)

    # Every field of the store that reaches the row, a warning or a report, or decides one, with
    # what is written in its place.
    def test_no_field_carries_a_text_of_the_store(self):
        good = session("s", 5, 5, cost=0.5)
        planted = {
            "version": (session("s", 5, 5, version=PLANTED),),
            "a version of the right form": (session("s", 5, 5, version="2.2.6"),),
            "version of a child": (good, session("c", parent="s", version=PLANTED)),
            "version of a fork": (good, session("f", fork="s", version=PLANTED)),
            "model id": (good, message("s", 5, model=("stub", PLANTED))),
            "model provider": (good, message("s", 5, model=(PLANTED, "stub-model"))),
            "both, joined another way": (good, message("s", 5, model=("stub/deep", "model"))),
            "model of a child": (
                good,
                session("c", parent="s"),
                message("c", 5, model=("stub", PLANTED)),
            ),
            "model of a fork": (
                good,
                session("f", fork="s"),
                message("f", 5, model=(PLANTED, "m")),
            ),
            "a model that is not the last": (
                good,
                message("s", 5, model=("stub", PLANTED)),
                message("s", 6),
            ),
            "seq": (good, message("s", PLANTED)),
            "session of a step": (good, message(PLANTED, 5)),
            **{
                f"{name}": (session("s", *(PLANTED if n == at else 5 for n in range(5))),)
                for at, name in enumerate(TOTALS)
            },
            "cost": (session("s", 5, 5, cost=PLANTED),),
        }
        for name, rows in planted.items():
            with self.subTest(field=name):
                end = done(step_stream("a", tokens=2, cost=0.25))
                (record,), said, card = self.reported((self.attempt(end, *rows),))
                self.assert_fell_back(record, said)
                self.assertEqual((record.tokens_in, record.cost_usd_est), (2, 0.25))
                everything = repr((record, said, card, self.per_trial))
                self.assertNotIn(PLANTED, everything)
                self.assertNotIn("2.2.6", everything)

    def test_the_ids_of_a_store_decide_and_are_not_written(self):
        rows = (
            session("s", 5, 5, cost=0.5),
            session(PLANTED, -5, 5, cost=0.5, parent="s"),
            session(f"{PLANTED}-fork", 5, 5, cost=0.5, fork=PLANTED),
            session("c", 5, 5, cost=0.5, parent=PLANTED),
            message(PLANTED, 5),
            message("s", 5, kind=PLANTED, model=PLANTED),
        )
        (record,), said, card = self.reported((self.attempt(done(step_stream("a")), *rows),))
        self.assertEqual((record.usage["usage_source"], record.usage["sessions"]), ("store", 4))
        self.assertEqual(
            record.usage["anomalies"], ["store, session 2 of 4: negative tokens_input"]
        )
        self.assertNotIn(PLANTED, repr((record, said, card, self.per_trial)))

    def test_the_version_is_the_one_the_executable_gave(self):
        # Two releases accepted, and a store of the other one.
        accepted = unittest.mock.patch.object(opencode_cli, "MEASURED_VERSIONS", ("2.2.5", "2.2.6"))
        for given, source in (("2.2.5", "stream"), ("2.2.6", "store")):
            with self.subTest(given=given), accepted, warnings.catch_warnings():
                warnings.simplefilter("ignore")
                end = self.attempt(done(step_stream("a")), session("s", 5, 5, version="2.2.6"))
                spawn = RecordingSpawn(end, version=done(f"opencode v{given}\n"))
                record = OpencodeCliRunner(allowed_tools=["read"], spawn=spawn).execute(
                    "x", self.workspace, arm()
                )
                self.assertEqual(record.usage["usage_source"], source)
                self.assertEqual(record.cli_version, "2.2.6" if source == "store" else "")

    def _outside(self) -> Path:
        """A store that is not the call's, and lacks nothing: only its place gives it away."""
        outside = self.root / "outside"
        leave(outside / "opencode.db", session("s", 777, 777, cost=7.0))
        return outside

    def test_a_database_the_home_does_not_hold_itself_is_not_opened(self):
        outside = self._outside()
        before = {p.name: p.read_bytes() for p in outside.iterdir()}

        def _folder(env):
            data = Path(env["OPENCODE_DB"]).parent
            data.rmdir()
            link_folder(data, outside)
            return done(step_stream("a", tokens=3))

        def _second_name(env):
            for path in outside.iterdir():
                os.link(path, Path(env["OPENCODE_DB"]).parent / path.name)
            return done(step_stream("a", tokens=3))

        def _wal_only(env):
            leave(Path(env["OPENCODE_DB"]), session("s", 5))
            Path(env["OPENCODE_DB"] + "-wal").unlink()
            os.link(outside / "opencode.db-wal", env["OPENCODE_DB"] + "-wal")
            return done(step_stream("a", tokens=3))

        for plant in (_folder, _second_name, _wal_only):
            with self.subTest(plant=plant.__name__):
                record, said = self.run_all(plant)
                self.assert_fell_back(record, said)
                self.assertEqual(record.tokens_in, 3)
                self.assertEqual({p.name: p.read_bytes() for p in outside.iterdir()}, before)


if __name__ == "__main__":
    unittest.main()
