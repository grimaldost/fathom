"""Reading what one opencode call consumed from the database in its private home.

opencode keeps its sessions in one SQLite database, and each session's row carries the totals of
all its steps: the ones the event stream leaves out, those of a child session, too. The newest rows
are in the ``-wal`` file beside the database, and only SQLite reads the two together.

One function, :func:`_read`, opens the database. The connection is read-only and never leaves it:
it copies the rows it wants into plain tuples, closes, and returns those. What it runs is held by
three layers, though the store is fathom's own, because an arm with a shell can write to it:

* it runs only :data:`STATEMENTS`, by name;
* before each one ``EXPLAIN`` says which pages it opens, and they must be those of the one table it
  names: a view or another table's page in its place is refused;
* an authorizer denies every access that is not to a column in :data:`_COLUMNS`.

All of it is read in one transaction, so it is of one instant. A reading that meets files another
process still holds is made again, whole and with a new connection, for a few seconds.

The columns are those of opencode 2.2.5. A store that does not have them, or that holds a value no
sum could be right with, raises :class:`StoreShapeError`, and so does whatever else goes wrong in
the reading; the caller then has the stream. Its text holds names of this module, counts and the
type of an error, never a value of the store, and no other exception is chained to it.

What a reading holds as text (the ids, the versions and the models) is the store's, and an arm may
have written it: a caller compares it with what it knows, and passes on nothing else.

Stdlib only.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import math
import sqlite3
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from types import MappingProxyType
from typing import Any, NamedTuple

# The model of a step: the provider's id and the model's.
Model = tuple[str, str]


class StoreShapeError(ValueError):
    """Why a store cannot be summed. The message says nothing the store holds."""


@dataclasses.dataclass(frozen=True)
class StoreSession:
    """One session and its totals. A total the store gives as negative is 0 here.

    ``fork_session_id`` is the session a fork was made from. A fork's rows begin with copies of its
    source's, but its totals cover only what it consumed itself.
    """

    id: str
    parent_id: str | None
    fork_session_id: str | None
    version: str
    cost: float
    tokens_input: int
    tokens_output: int
    tokens_reasoning: int
    tokens_cache_read: int
    tokens_cache_write: int


@dataclasses.dataclass(frozen=True)
class StoreReading:
    """What a store holds of one call, as plain data.

    ``sessions`` are all there are, so their sum is all the call consumed. ``top_session_id`` is
    the one the caller named, or the only one there is when it named none; a child or a fork never
    is. ``top_model`` is the model of its last step and ``assistant_rows_top`` the number of its
    steps. ``assistant_models`` has the model of every step's row, by ``seq``, which each session
    counts for itself. ``anomalies`` says where a negative total was.
    """

    sessions: tuple[StoreSession, ...]
    top_session_id: str | None
    top_model: Model | None
    assistant_models: tuple[Model, ...]
    assistant_rows_top: int
    anomalies: tuple[str, ...] = ()

    @property
    def top(self) -> StoreSession | None:
        return next((s for s in self.sessions if s.id == self.top_session_id), None)


# ---------------------------------------------------------------------------
# What is read
# ---------------------------------------------------------------------------

_TOTALS = (
    "cost",
    "tokens_input",
    "tokens_output",
    "tokens_reasoning",
    "tokens_cache_read",
    "tokens_cache_write",
)
_SCHEMA_COLUMNS = ("type", "name", "tbl_name", "rootpage")
_TABLES = ("session_v2", "session_message")

# Every column that may be read, by table. SQLite knows its schema under both names.
_COLUMNS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "session_v2": ("id", "parent_id", "fork_session_id", "version", *_TOTALS),
        "session_message": ("session_id", "type", "seq", "data"),
        "sqlite_master": _SCHEMA_COLUMNS,
        "sqlite_schema": _SCHEMA_COLUMNS,
    }
)


class _Statement(NamedTuple):
    text: str
    table: str | None = None  # the one table it reads


def _select(table: str, where: str = "") -> _Statement:
    columns = ", ".join(_COLUMNS[table])
    # Built at import from the constants above.
    return _Statement(f"SELECT {columns} FROM main.{table}{where}", table)  # noqa: S608


STATEMENTS: Mapping[str, _Statement] = MappingProxyType(
    {
        "read only": _Statement("PRAGMA query_only = 1"),
        "begin": _Statement("BEGIN DEFERRED"),
        "schema": _select("sqlite_master"),
        **{f"columns of {t}": _Statement(f"PRAGMA main.table_info({t})") for t in _TABLES},
        "sessions": _select("session_v2"),
        "steps": _select("session_message", " WHERE type = 'assistant'"),
        "commit": _Statement("COMMIT"),
    }
)


def _authorize(
    action: int, arg1: str | None, arg2: str | None, database: str | None, source: str | None
) -> int:
    """SQLite asks this about each access of a statement it compiles; *source* names the view or
    trigger the access comes from, and nothing read here has one."""
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_TRANSACTION):
        allowed = True
    elif action == sqlite3.SQLITE_READ:
        allowed = database == "main" and source is None and arg2 in _COLUMNS.get(arg1 or "", ())
    elif action == sqlite3.SQLITE_PRAGMA:
        allowed = arg1 == "query_only" or (arg1 == "table_info" and arg2 in _TABLES)
    else:
        allowed = False
    return sqlite3.SQLITE_OK if allowed else sqlite3.SQLITE_DENY


def _own_pages(table: str | None, schema: Iterable[Sequence[Any]]) -> set[Any]:
    """The root pages of *table* and its indexes, less any that another entry names too."""
    if table == "sqlite_master":
        return {1}
    own: set[Any] = set()
    others: set[Any] = {1}
    for kind, name, owner, page in schema:
        ours = owner == table and (kind == "index" or (kind == "table" and name == table))
        (own if ours else others).add(page)
    return own - others


def _strays(
    statement: _Statement, program: Iterable[Sequence[Any]], schema: Iterable[Sequence[Any]]
) -> bool:
    """Whether *program*, the statement's ``EXPLAIN``, opens anything but its own table."""
    own = _own_pages(statement.table, schema)
    opened = 0
    for _, opcode, _, p2, p3, *_ in program:
        if opcode == "OpenRead":
            if p3 != 0 or p2 not in own:  # another database, or another table's page
                return True
            opened += 1
        elif opcode.startswith(("Open", "Reopen", "V")) or (opcode == "Transaction" and p2):
            return True  # a write, a virtual table, or a table of the statement's own
    # One that reads a table and opens none reads something else, such as a view of constants.
    return statement.table is not None and not opened


def _read(path: Path) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    """The rows of the sessions and of their steps. The only function that has a connection."""
    wal = Path(f"{path}-wal")
    had_wal = wal.exists()
    schema: list[tuple[Any, ...]] = []
    try:
        uri = path.resolve().as_uri() + "?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as connection:
            connection.set_authorizer(_authorize)

            def _ask(name: str) -> list[tuple[Any, ...]]:
                statement = STATEMENTS[name]
                program = connection.execute(f"EXPLAIN {statement.text}").fetchall()
                if _strays(statement, program, schema):
                    raise StoreShapeError(f"the statement {name!r} opens more than its own table")
                return connection.execute(statement.text).fetchall()

            _ask("read only")
            _ask("begin")
            schema = _ask("schema")
            tables = {name for kind, name, *_ in schema if kind == "table"}
            missing = [f"no table {table}" for table in _TABLES if table not in tables]
            for table in _TABLES:
                if table in tables:
                    found = {row[1] for row in _ask(f"columns of {table}")}
                    absent = [c for c in _COLUMNS[table] if c not in found]
                    missing += [f"no column {table}.{column}" for column in absent]
            if missing:
                raise StoreShapeError(", ".join(missing))
            rows = _ask("sessions"), _ask("steps")
            _ask("commit")
            return rows
    finally:
        # Opening a store that had no -wal file makes an empty one, which a read-only connection
        # leaves behind.
        with contextlib.suppress(OSError):
            if not had_wal and wal.stat().st_size == 0:
                wal.unlink()


# ---------------------------------------------------------------------------
# What is made of it
# ---------------------------------------------------------------------------


# SQLite's classes of error that a file still held by another process gives. Right after a process
# was stopped, a busy Windows machine can keep its -shm file mapped a moment longer, and SQLite
# cannot cut the file, as it must to recover the log (SQLITE_IOERR_TRUNCATE).
_PASSING = frozenset({sqlite3.SQLITE_IOERR, sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED})
# No try begins later than this after the first one did, and how long the reader waits before each.
_TRY_FOR_S = 3.0
_TRY_WAIT_S = 0.1


def read_store(
    db_path: Path,
    session_id: str | None = None,
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> StoreReading:
    """The sessions of the store at *db_path*, or :class:`StoreShapeError`.

    *session_id* is the session the stream of the last attempt names. No file but the database's
    ``-shm`` changes. Call it once no process uses the store any more; the files of one that was
    just stopped are waited for.
    """
    last_try = clock() + _TRY_FOR_S
    while True:
        try:
            return _reading(*_read(Path(db_path)), session_id)
        except StoreShapeError:
            raise
        except Exception as exc:
            # Only the kind of error is kept: messages of SQLite and of Python quote names and
            # values of the store.
            failed = f"{type(exc).__name__} {getattr(exc, 'sqlite_errorname', '')}".strip()
            # The low byte of SQLite's code is its class.
            passing = getattr(exc, "sqlite_errorcode", 0) & 0xFF in _PASSING
        if not passing or clock() + _TRY_WAIT_S > last_try:
            break
        sleep(_TRY_WAIT_S)
    # Raised here and not above, so that the error is not chained to it.
    raise StoreShapeError(f"it could not be read ({failed})")


def _reading(
    session_rows: Sequence[Sequence[Any]],
    step_rows: Sequence[Sequence[Any]],
    session_id: str | None,
) -> StoreReading:
    if not session_rows:
        raise StoreShapeError("it holds no session")
    if odd := sum(not _is_session(row) for row in session_rows):
        raise StoreShapeError(f"{odd} row(s) of session_v2 with a value that cannot be summed")
    anomalies: list[str] = []
    sessions = tuple(
        _session(row, f"session {n} of {len(session_rows)}", anomalies)
        for n, row in enumerate(session_rows, 1)
    )

    ids = {s.id for s in sessions}
    # Without its session's row, a step's tokens are in no total.
    if odd := sum(row[0] not in ids or not _is_int(row[2]) for row in step_rows):
        raise StoreShapeError(f"{odd} row(s) of session_message of no session, or out of order")
    steps = [
        (session, _model(data)) for session, _, _, data in sorted(step_rows, key=lambda row: row[2])
    ]
    if odd := sum(model is None for _, model in steps):
        raise StoreShapeError(f"{odd} row(s) of session_message without a model that has both ids")

    tops = [s.id for s in sessions if s.parent_id is None and s.fork_session_id is None]
    if session_id is not None:
        top = session_id if session_id in tops else None
    else:
        top = tops[0] if len(tops) == 1 else None
    top_models = [model for session, model in steps if session == top]
    return StoreReading(
        sessions=sessions,
        top_session_id=top,
        top_model=top_models[-1] if top_models else None,
        assistant_models=tuple(model for _, model in steps if model is not None),
        assistant_rows_top=len(top_models),
        anomalies=tuple(anomalies),
    )


# The largest count a float, and so any reader of JSON, still holds exactly.
_MOST = 2**53


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_session(row: Sequence[Any]) -> bool:
    """Whether a row of `session_v2` has values that can be summed. SQLite keeps any type in any
    column."""
    id, parent, source, version, cost, *tokens = row
    return (
        isinstance(id, str)
        and isinstance(parent, str | None)
        and isinstance(source, str | None)
        and isinstance(version, str)
        and isinstance(cost, int | float)
        and -math.inf < cost <= _MOST
        and all(_is_int(count) and count <= _MOST for count in tokens)
    )


def _session(row: Sequence[Any], where: str, anomalies: list[str]) -> StoreSession:
    id, parent, source, version, *totals = row
    given = dict(zip(_TOTALS, totals, strict=True))
    anomalies += [f"{where}: negative {name}" for name, value in given.items() if value < 0]
    kept = {name: max(value, 0) for name, value in given.items()}
    kept["cost"] = float(kept["cost"])
    return StoreSession(id=id, parent_id=parent, fork_session_id=source, version=version, **kept)


def _model(data: object) -> Model | None:
    """The model a step's ``data`` names, or ``None`` when it does not name one as measured."""
    try:
        step = json.loads(data) if isinstance(data, str) else None
    except (ValueError, RecursionError):
        return None
    model = step.get("model") if isinstance(step, dict) else None
    if not isinstance(model, dict):
        return None
    provider, name = model.get("providerID"), model.get("id")
    return (provider, name) if isinstance(provider, str) and isinstance(name, str) else None
