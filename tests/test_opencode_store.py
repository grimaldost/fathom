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
import os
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
    step_stream,
)

from fathom import ledger, report
from fathom.adapters import opencode_store
from fathom.adapters.base import ExitStatus
from fathom.adapters.opencode_cli import OpencodeCliRunner
from fathom.adapters.opencode_store import StoreShapeError, read_store

STORE_SQL = Path(__file__).resolve().parent / "fixtures" / "opencode" / "store.sql"
# The recorded session, its child, and what the two consumed.
PARENT = "ses_d6071d1ceffeYaBqcXKEbPGSdz"
CHILD = "ses_d6071c4f0ffemMwN5jXTXQbQYN"
STUB = ("stub", "stub-model")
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
        rows += [message(id, seq, model=STUB if source is None else ("stub", id)) for seq in own]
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

    def test_costs_whose_sum_has_no_end(self):
        self.assert_shape_error(session("a", cost=1e308), session("b", cost=1e308), says="cost")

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
        first = (session("one", 7, cost=0.25, version="2.2.4"), message("one", 5, model=("p", "a")))
        second = (
            session("two", 2, 1, cost=0.5),
            message("two", 5, model=("p", "b")),
            message("two", 14, model=("p", "a")),
            message("two", 23, model=("p", "b")),
        )
        record, said = self.run_all(
            self.attempt(failed, *first),
            self.attempt(done(stream_of("two", step_stream("b"))), *second, *first),
        )
        self.assertIs(record.status, ExitStatus.OK)
        self.assertEqual((record.tokens_in, record.cost_usd_est), (9, 0.75))
        self.assertEqual(record.usage["sessions"], 2)
        self.assertEqual((record.num_turns, record.model_id), (3, "p/b"))
        self.assertEqual(record.cli_version, "2.2.5")
        self.assertEqual(sorted(record.models_seen), ["p/a", "p/b"])
        self.assertEqual(len(record.models_seen), 2)
        self.assertEqual(said, [])

    def test_a_call_that_was_stopped_is_read_too(self):
        expired = subprocess.TimeoutExpired(["oc"], 7, output=stream_of("a", step_stream("x")))
        rows = (session("a", 40, 4, cost=0.5), message("a", 5), message("a", 14))
        record, said = self.run_all(self.attempt(expired, *rows))
        self.assertIs(record.status, ExitStatus.TIMEOUT)
        self.assertEqual((record.tokens_in, record.num_turns, record.cost_usd_est), (40, 2, 0.5))
        self.assertEqual((record.usage["usage_source"], said), ("store", []))

    def test_a_call_that_streamed_nothing_takes_the_one_session_there_is(self):
        expired = subprocess.TimeoutExpired(["oc"], 7)
        record, _ = self.run_all(self.attempt(expired, session("a", 40, cost=0.5), message("a", 5)))
        self.assertEqual((record.tokens_in, record.num_turns), (40, 1))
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

    def test_without_a_store_a_call_is_marked_whatever_became_of_it(self):
        ends = {
            "an answer": done(step_stream("a")),
            "a failure without a number": done(error_stream(status=400), 1),
            "no output": done("", 1),
            "a call stopped before any output": subprocess.TimeoutExpired(["oc"], 7),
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
        fork = {"fork": "one", "version": "2.2.4"}
        first = (
            session("one", 7, 1, cost=0.25),
            message("one", 5),
            session("f", 100, 10, cost=2.0, **fork),
            message("f", 5),
            message("f", 9, model=("p", "of-a-fork")),
            session("g", 1000, 100, cost=4.0, fork="f", version="2.2.4"),
            message("g", 99, model=("p", "of-a-fork")),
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
        self.assertEqual(record.models_seen, ["stub/stub-model", "p/of-a-fork"])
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

    def test_a_consumption_nobody_read_is_an_unknown_cost(self):
        ends = {
            "an answer without a number": done(ANSWER_WITHOUT_A_NUMBER),
            "a failure without a number": done(error_stream(status=400), 1),
            "no output": done("", 1),
            "a call stopped before any output": subprocess.TimeoutExpired(["oc"], 7),
        }
        for name, end in ends.items():
            with self.subTest(end=name):
                record, said = self.run_all(end)
                self.assert_fell_back(record, said)
                self.assertEqual((record.tokens_in, record.cost_usd_est), (0, 0.0))
                self.assertEqual(record.cost_source, "none")
                self.assertEqual(len([w for w in said if "cost_source=none" in w]), 1, said)
                # The same end over a store that was read, and holds nothing, is a known 0.
                record, said = self.run_all(self.attempt(end, session("s")))
                self.assertEqual((record.cost_source, said), ("reported", []))

    def test_the_reports_read_it_as_unknown_and_a_read_zero_as_zero(self):
        end = done(ANSWER_WITHOUT_A_NUMBER)
        kinds = [end, self.attempt(end, session("s"))]
        keys = {"bank": "b", "task_id": "t", "dataset_version": "1", "config_hash": "c" * 64}
        shared = {**keys, "tool_git_sha": "", "pin_level": "strong", "cli_version": ""}
        folder = self.root / "ledger"
        for repeat, kind in enumerate(kinds):
            record, _ = self.run_all(kind)
            self.assertIs(record.status, ExitStatus.OK)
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
            ledger.append_record("b", run, ledger_dir=folder)
            ledger.append_record("b", trial, ledger_dir=folder)
        unread, read = report.per_trial_rows("b", folder)
        self.assertEqual((unread.usd_missing, read.usd_missing), (True, False))
        table = report.render_per_trial("b", [unread, read])
        self.assertEqual(table.count("| 0.0000* |"), 1)
        self.assertEqual(table.count("| 0.0000 |"), 1)
        card = report.render("b", ledger_dir=folder, report_dir=self.root / "report")
        self.assertIn("cost recorded on 1 of 2 runs", card.read_text(encoding="utf-8"))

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

    def test_a_store_that_has_less_than_the_stream_is_said(self):
        cases = {
            "fewer tokens than the stream": ((session("s", 5, 1),), ["fewer tokens"]),
            "neither": ((session("s", 5, 5),), []),
        }
        for name, (rows, expected) in cases.items():
            with self.subTest(case=name):
                priced = step_stream("a", tokens=4, cost=0.5)
                record, said = self.run_all(self.attempt(done(priced), *rows))
                self.assertEqual(record.usage["usage_source"], "store")
                self.assertEqual(record.tokens_in, 5)
                about = [w for w in said if "no cost" not in w]
                self.assertEqual(len(about), len(expected), said)
                for text, warning in zip(expected, about, strict=True):
                    self.assertIn(text, warning)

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

    def _outside(self) -> Path:
        """A store that is not the call's, as the owner of the machine would have one."""
        outside = self.root / "outside"
        leave(outside / "opencode.db", session("s", 777, version=PLANTED))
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
