"""Tests for src/fathom/runlock.py — the native run lock guarding a bank against a
second concurrent `fathom run` on the same authenticated seat.

Stdlib-runnable:
    python tests/test_runlock.py
Via pytest:
    uv run pytest tests/test_runlock.py

This lock's own need was set aside for a while partly because "its failure mode is
multi-process on one authenticated seat, which this repo's gate cannot exercise at
all".  That is true of the seat and false of the lock: nothing here needs a
credential, a spawn or a dollar.

Three layers, cheapest first:
  1. the pure decision (who holds, who is stale) against handwritten tickets;
  2. the ticket directory, driven in-process;
  3. real contention — several OS processes racing for the same lock directory,
     each marking when it entered and left, and looking for another inside.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import uuid
from pathlib import Path
from typing import ClassVar
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from held_child import HeldChild

from fathom import runlock
from fathom.runlock import (
    HEARTBEAT_INTERVAL_S,
    STALE_AFTER_S,
    LockTimeout,
    RunLock,
    Ticket,
    ancestors_of,
    choosing_now,
    clear_stop_request,
    decide,
    descendants_of,
    holders,
    is_stale,
    next_ticket_number,
    parse_ps_output,
    read_stop_request,
    read_tickets,
    request_stop,
    taskkill_outcome,
    terminate_process_tree,
    ticket_number,
)

_NOW = 1_700_000_000.0
# Every handwritten ticket shares one clock reading unless a test says otherwise, so each
# ordering assertion below also shows that the clock is not what orders the queue.
_ONE_TICK_NS = 1_700_000_000_000_000_000


def _ticket(
    number: int,
    *,
    pid: int = 100,
    created_ns: int = _ONE_TICK_NS,
    beat: float = _NOW,
    name: str | None = None,
):
    return Ticket(
        name=name or f"{number:020d}-{pid:07d}-abcdef01.ticket.json",
        number=number,
        pid=pid,
        created_ns=created_ns,
        heartbeat_s=beat,
        host="h",
        label="fathom run",
    )


# ---------------------------------------------------------------------------
# 1. The pure decision
# ---------------------------------------------------------------------------


class TestStaleness(unittest.TestCase):
    def test_fresh_beat_is_live(self):
        self.assertFalse(is_stale(_ticket(1, beat=_NOW - 5), now_s=_NOW))

    def test_beat_older_than_the_horizon_is_stale(self):
        self.assertTrue(is_stale(_ticket(1, beat=_NOW - STALE_AFTER_S - 1), now_s=_NOW))

    def test_exactly_at_the_horizon_is_still_live(self):
        self.assertFalse(is_stale(_ticket(1, beat=_NOW - STALE_AFTER_S), now_s=_NOW))

    def test_a_future_beat_is_not_stale(self):
        """Clock skew must never let a second run start beside a live one."""
        self.assertFalse(is_stale(_ticket(1, beat=_NOW + 3600), now_s=_NOW))

    def test_the_horizon_is_several_missed_beats(self):
        """A stalled writer must not be mistaken for a dead one."""
        self.assertGreaterEqual(STALE_AFTER_S / HEARTBEAT_INTERVAL_S, 4)


class TestDecide(unittest.TestCase):
    def test_empty_directory_has_no_holder(self):
        d = decide([], "mine", now_s=_NOW)
        self.assertIsNone(d.holder)
        self.assertFalse(d.holds)

    def test_earliest_ticket_holds(self):
        first, second = _ticket(10), _ticket(20)
        self.assertEqual(decide([second, first], None, now_s=_NOW).holder, first)

    def test_a_later_arrival_does_not_hold(self):
        first, second = _ticket(10), _ticket(20)
        self.assertFalse(decide([first, second], second.name, now_s=_NOW).holds)

    def test_fifo_means_the_queue_order_is_arrival_order(self):
        tickets = [_ticket(n) for n in (30, 10, 20)]
        d = decide(tickets, None, now_s=_NOW)
        self.assertEqual(d.holder.number, 10)

    def test_the_number_decides_not_the_clock_or_the_pid(self):
        """Ticket order across processes: a lower number holds even when its clock
        reading is later and its pid is higher, which is what an ordering by
        created_ns got wrong."""
        earlier = _ticket(1, pid=900, created_ns=_ONE_TICK_NS + 5)
        later = _ticket(2, pid=100, created_ns=_ONE_TICK_NS)
        self.assertEqual(decide([later, earlier], None, now_s=_NOW).holder, earlier)
        self.assertFalse(decide([earlier, later], later.name, now_s=_NOW).holds)

    def test_a_dead_holder_is_stale_and_the_next_in_line_holds(self):
        """A holder that finished spending or died without releasing must expire from
        its own timestamps, so the next in line holds instead of waiting forever."""
        dead = _ticket(10, pid=1, beat=_NOW - STALE_AFTER_S - 1)
        waiting = _ticket(20, pid=2)
        d = decide([dead, waiting], waiting.name, now_s=_NOW)
        self.assertEqual(d.stale, (dead,))
        self.assertEqual(d.holder, waiting)
        self.assertTrue(d.holds)

    def test_every_ticket_stale_means_no_holder(self):
        old = [_ticket(n, beat=_NOW - STALE_AFTER_S - 1) for n in (10, 20)]
        d = decide(old, None, now_s=_NOW)
        self.assertIsNone(d.holder)
        self.assertEqual(len(d.stale), 2)

    def test_order_is_total_when_two_tickets_share_a_number(self):
        """Two acquirers choosing at once draw the same number; everyone breaks the tie
        the same way."""
        a = _ticket(10, pid=1)
        b = _ticket(10, pid=2)
        self.assertEqual(decide([b, a], None, now_s=_NOW).holder, a)
        self.assertEqual(decide([a, b], None, now_s=_NOW).holder, a)


# ---------------------------------------------------------------------------
# 2. The ticket directory
# ---------------------------------------------------------------------------


# Only there against a test that would hang; no verdict rests on it.
_GUARD_S = 120.0


class _ScriptedClock:
    """The wall clock, the monotonic clock and the pauses the lock sees, scripted.

    Time moves only when the lock pauses. A pause fires, in order, every event that
    falls due inside it: a beat, a clock step, a release. So the interleaving of beats
    and waiting passes is fixed, and nothing depends on how fast the machine is.

    No beat thread runs under it. With *beats*, a lock that starts its heartbeat gets a
    scripted one, on the same interval; without, a test fires each beat itself.
    """

    def __init__(self, *, beats: bool = False) -> None:
        self._beats = beats
        self.wall = time.time()
        self.mono = 0.0
        self._events: list[list] = []  # [due (monotonic), period or None, action]
        self._firing = False

    def at(self, due: float, action, period: float | None = None) -> None:
        self._events.append([due, period, action])

    def step(self, seconds: float) -> None:
        """Move the wall clock alone, as an NTP step or a resume from sleep does."""
        self.wall += seconds

    def _advance_to(self, mono: float) -> None:
        if mono > self.mono:
            self.wall += mono - self.mono
            self.mono = mono

    def sleep(self, seconds: float) -> None:
        end = self.mono + seconds
        if self._firing:  # a pause inside an event (a retried unlink) just passes time
            self._advance_to(end)
            return
        while due := [e for e in self._events if e[0] <= end]:
            event = min(due, key=lambda e: e[0])
            self._advance_to(event[0])
            if event[1] is None:
                self._events.remove(event)
            else:
                event[0] += event[1]
            self._firing = True
            try:
                event[2]()
            finally:
                self._firing = False
        self._advance_to(end)

    def _start_heartbeat(self, lock: RunLock) -> None:
        if self._beats:
            lock._beat_stop.clear()
            every = lock.heartbeat_interval_s
            self.at(self.mono + every, lock.beat, period=every)

    def patches(self):
        return (
            mock.patch("fathom.runlock.time.time", side_effect=lambda: self.wall),
            mock.patch("fathom.runlock.time.monotonic", side_effect=lambda: self.mono),
            mock.patch("fathom.runlock.time.sleep", side_effect=self.sleep),
            mock.patch.object(
                RunLock, "_start_heartbeat", lambda lock: self._start_heartbeat(lock)
            ),
        )

    def install(self, case: unittest.TestCase) -> _ScriptedClock:
        """Put the clock in place until *case* ends."""
        for patch in self.patches():
            patch.start()
            case.addCleanup(patch.stop)
        return self


class TestTicketDirectory(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="fathom-lock-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _lock(self, **kw):
        return RunLock("b", lock_root=self.root, label="test", **kw)

    def test_acquire_writes_one_ticket_and_release_removes_it(self):
        lock = self._lock()
        lock.acquire()
        try:
            tickets = read_tickets(lock.dir)
            self.assertEqual(len(tickets), 1)
            self.assertEqual(tickets[0].name, lock.ticket_name)
        finally:
            lock.release()
        self.assertEqual(read_tickets(lock.dir), [])

    def test_the_lock_never_lands_under_ledger(self):
        """The reason the lock must never land under ledger/: it is tracked, so a lock
        file there would get committed."""
        from fathom.runlock import LOCK_ROOT

        self.assertNotIn("ledger", LOCK_ROOT.parts)

    def test_held_releases_on_an_exception(self):
        lock = self._lock()
        with self.assertRaises(ValueError), lock.held():
            raise ValueError("boom")
        self.assertEqual(read_tickets(lock.dir), [])

    def test_a_second_acquirer_waits_and_then_holds(self):
        _ScriptedClock(beats=True).install(self)
        first = self._lock()
        first.acquire()
        second = self._lock()
        with self.assertRaises(LockTimeout):
            second.acquire(timeout_s=0.3, poll_s=0.05)
        # A refused waiter drops its own ticket, so it cannot block the next in line.
        self.assertEqual([t.name for t in read_tickets(first.dir)], [first.ticket_name])
        first.release()
        second.acquire(timeout_s=2.0, poll_s=0.05)
        self.addCleanup(second.release)
        self.assertEqual([t.name for t in read_tickets(second.dir)], [second.ticket_name])

    def test_a_stale_ticket_is_pruned_rather_than_honoured(self):
        lock = self._lock()
        lock.dir.mkdir(parents=True, exist_ok=True)
        dead = lock.dir / "00000000000000000001-0000001-deadbeef.ticket.json"
        dead.write_text(
            json.dumps(
                {
                    "pid": 1,
                    "created_ns": 1,
                    "heartbeat_s": time.time() - STALE_AFTER_S - 10,
                    "host": "h",
                    "label": "a run that died holding the claim",
                }
            ),
            encoding="utf-8",
        )
        lock.acquire(timeout_s=_GUARD_S, poll_s=0.05)
        self.addCleanup(lock.release)
        self.assertFalse(dead.exists(), "a dead holder's claim must be released, not waited on")

    def test_an_acquirer_still_choosing_blocks_a_decision(self):
        """The window a four-process race actually found: a number picked, no ticket yet.

        A waiter that reads the directory inside it sees no earlier ticket and starts
        beside the run that was already choosing. The marker closes the window.
        """
        _ScriptedClock(beats=True).install(self)
        lock = self._lock()
        lock.dir.mkdir(parents=True, exist_ok=True)
        marker = lock.dir / "0000001-cafebabe.choosing"
        marker.touch()
        with self.assertRaises(LockTimeout):
            lock.acquire(timeout_s=0.3, poll_s=0.02)
        self.assertEqual(choosing_now(lock.dir), [marker.name])

    def test_an_abandoned_choosing_marker_does_not_deadlock(self):
        """A process that died between picking and publishing must not block forever."""
        import os

        from fathom.runlock import CHOOSING_STALE_AFTER_S

        lock = self._lock()
        lock.dir.mkdir(parents=True, exist_ok=True)
        marker = lock.dir / "0000001-abandoned.choosing"
        marker.touch()
        old = time.time() - CHOOSING_STALE_AFTER_S - 10
        os.utime(marker, (old, old))
        lock.acquire(timeout_s=_GUARD_S, poll_s=0.02)
        self.addCleanup(lock.release)
        self.assertFalse(marker.exists())

    def test_a_malformed_ticket_is_not_evidence_of_a_holder(self):
        lock = self._lock()
        lock.dir.mkdir(parents=True, exist_ok=True)
        (lock.dir / "00000000000000000001-0000001-garbage.ticket.json").write_text(
            "{half written", encoding="utf-8"
        )
        lock.acquire(timeout_s=_GUARD_S, poll_s=0.05)
        self.addCleanup(lock.release)
        self.assertTrue(lock.ticket_name)

    def test_heartbeat_moves_the_ticket_forward(self):
        lock = self._lock(heartbeat_interval_s=0.05)
        lock.acquire()
        self.addCleanup(lock.release)
        before = read_tickets(lock.dir)[0].heartbeat_s
        deadline = time.monotonic() + _GUARD_S
        while time.monotonic() < deadline:
            if read_tickets(lock.dir)[0].heartbeat_s > before:
                return
            time.sleep(0.05)
        self.fail("the heartbeat never advanced — staleness would not be decidable")

    def test_holders_reports_who_has_it(self):
        lock = self._lock()
        lock.acquire()
        self.addCleanup(lock.release)
        decision = holders("b", lock_root=self.root)
        self.assertIsNotNone(decision.holder)
        self.assertIn("pid", decision.holder.describe(time.time()))


# Windows under Python 3.12 reads `time.time_ns()` from GetSystemTimeAsFileTime, which
# advances in 15.625 ms steps (`time.get_clock_info("time").resolution`), and CI pins 3.12.
_COARSE_TICK_NS = 15_625_000


class TestTicketOrderIsNotAClockReading(unittest.TestCase):
    """Two acquirers inside one clock tick still queue in arrival order.

    The CI failure this pins (windows-latest, CPython 3.12): `a second acquirer waits
    and then holds` raised `LockTimeout not raised`, because the second acquirer held
    while the first still did. Ordered by `(created_ns, pid, name)`, two tickets taken
    inside one 15.625 ms tick tie on the clock. In one process the pid ties too, and the
    order falls to the random uid in the name, so a later arrival can sort ahead of a
    holder that has already decided it holds.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="fathom-lock-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_a_later_arrival_in_the_same_tick_waits(self):
        """Deterministic: the clock is read inside one tick, and the uids are chosen so
        the later arrival's name sorts first (the losing half of the coin flip)."""
        _ScriptedClock(beats=True).install(self)
        tick = time.time_ns() // _COARSE_TICK_NS * _COARSE_TICK_NS
        uids = iter([uuid.UUID(int=(1 << 128) - 1), uuid.UUID(int=0)])
        with (
            mock.patch("fathom.runlock.time.time_ns", return_value=tick),
            mock.patch("fathom.runlock.uuid.uuid4", side_effect=lambda: next(uids)),
        ):
            first = RunLock("b", lock_root=self.root, label="first")
            first.acquire(timeout_s=2.0, poll_s=0.02)
            self.addCleanup(first.release)
            second = RunLock("b", lock_root=self.root, label="second")
            with self.assertRaises(LockTimeout):
                second.acquire(timeout_s=0.3, poll_s=0.02)

    def test_a_quantised_clock_never_admits_two_holders(self):
        """A scratch repro, kept: with the clock quantised to 15.625 ms and
        real random uids, the second acquirer held beside the first in a substantial
        minority of runs, those where both fell inside one tick.

        Here every ticket falls inside one tick, so the clock-ordered code admits a second
        holder whenever the later uid sorts first: a coin flip per round. The test above is
        the deterministic regression pin. Against the bakery number this passes every run,
        because no round depends on the clock."""
        _ScriptedClock(beats=True).install(self)
        tick = time.time_ns() // _COARSE_TICK_NS * _COARSE_TICK_NS
        admitted = 0
        with mock.patch("fathom.runlock.time.time_ns", return_value=tick):
            for _ in range(50):
                with tempfile.TemporaryDirectory(prefix="fathom-lock-") as tmp:
                    first = RunLock("b", lock_root=Path(tmp))
                    first.acquire(timeout_s=2.0, poll_s=0.005)
                    second = RunLock("b", lock_root=Path(tmp))
                    try:
                        second.acquire(timeout_s=0.02, poll_s=0.005)
                    except LockTimeout:
                        pass
                    else:
                        admitted += 1
                        second.release()
                    first.release()
        self.assertEqual(admitted, 0, "a second acquirer held while the first still did")

    def test_the_next_number_is_one_more_than_the_highest_visible(self):
        d = self.root / "b"
        d.mkdir()
        self.assertEqual(next_ticket_number(d), 1)
        for name in (
            "00000000000000000003-0000001-aaaaaaaa.ticket.json",
            "00000000000000000007-0000002-bbbbbbbb.ticket.json",
            "00000000000000000009-0000003-cccccccc.choosing",  # a marker is not a ticket
            ".tmp-99999999999999999999.json",
            "stop.json",
        ):
            (d / name).write_text("{}", encoding="utf-8")
        self.assertEqual(next_ticket_number(d), 8)

    def test_acquirers_take_consecutive_numbers(self):
        first = RunLock("b", lock_root=self.root)
        first.acquire(timeout_s=_GUARD_S, poll_s=0.02)
        self.addCleanup(first.release)
        self.assertEqual(ticket_number(first.ticket_name), 1)
        self.assertEqual(next_ticket_number(first.dir), 2)

    def test_a_ticket_written_by_0_6_2_keeps_its_place(self):
        """A 0.6.2 ticket has no number of its own; its name leads with its created_ns,
        which is read as its number. A 0.7.0 acquirer behind it takes a larger one and
        waits, rather than sorting ahead of a holder that is still beating."""
        _ScriptedClock(beats=True).install(self)
        d = self.root / "b"
        d.mkdir()
        legacy_ns = time.time_ns()
        legacy = d / f"{legacy_ns:020d}-{4242:07d}-0a0b0c0d.ticket.json"
        legacy.write_text(
            json.dumps(
                {
                    "pid": 4242,
                    "created_ns": legacy_ns,
                    "heartbeat_s": time.time(),
                    "host": "h",
                    "label": "a 0.6.2 run",
                }
            ),
            encoding="utf-8",
        )
        (parsed,) = read_tickets(d)
        self.assertEqual(parsed.number, legacy_ns)
        self.assertEqual(next_ticket_number(d), legacy_ns + 1)
        waiter = RunLock("b", lock_root=self.root)
        with self.assertRaises(LockTimeout):
            waiter.acquire(timeout_s=0.3, poll_s=0.02)
        self.assertTrue(legacy.exists())


def _unreadable(target_matches):
    """A `Path.read_text` that fails the way Windows does while the file is being
    replaced (a heartbeat's `os.replace`), for every path *target_matches* accepts."""
    real_read_text = Path.read_text

    def read_text(self, *args, **kwargs):
        if target_matches(self):
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return real_read_text(self, *args, **kwargs)

    return mock.patch.object(Path, "read_text", read_text)


class TestATicketThatCannotBeReadIsStillThere(unittest.TestCase):
    """A ticket file that exists but cannot be read right now still holds its place.

    On Windows, a read that lands while the owner's heartbeat replaces the ticket
    fails with PermissionError (measured: a substantial fraction of reads failed under
    a writer replacing the file in a loop). `_parse_ticket` returned None for it, so the
    holder's ticket was treated as absent, and a waiter that read the directory at
    that moment found no one ahead of it and held.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="fathom-lock-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_a_holder_whose_ticket_cannot_be_read_still_holds(self):
        _ScriptedClock(beats=True).install(self)
        holder = RunLock("b", lock_root=self.root, label="holder")
        holder.acquire(timeout_s=2.0, poll_s=0.02)
        self.addCleanup(holder.release)
        held = holder.dir / holder.ticket_name
        waiter = RunLock("b", lock_root=self.root, label="waiter")
        with _unreadable(lambda p: p == held), self.assertRaises(LockTimeout):
            waiter.acquire(timeout_s=0.3, poll_s=0.02)

    def test_an_unreadable_ticket_untouched_past_the_horizon_is_pruned(self):
        """Counting an unreadable ticket as present must not become a new way to wait
        forever: its file's modification time stands in for the heartbeat it hides."""
        d = self.root / "b"
        d.mkdir()
        dead = d / "00000000000000000001-0000001-deadbeef.ticket.json"
        dead.write_text("{}", encoding="utf-8")
        old = time.time() - STALE_AFTER_S - 10
        os.utime(dead, (old, old))
        waiter = RunLock("b", lock_root=self.root, label="waiter")
        with _unreadable(lambda p: p == dead):
            waiter.acquire(timeout_s=_GUARD_S, poll_s=0.02)
        self.addCleanup(waiter.release)
        self.assertFalse(dead.exists(), "a dead, unreadable ticket must be released")

    def test_a_read_refused_once_is_retried_before_falling_back(self):
        """The fallback reads the file's modification time, which lags the heartbeat by
        up to one interval, and after a clock step by the whole step. A read that is
        refused for a moment (the owner's beat replacing the file) is retried first."""
        holder = RunLock("b", lock_root=self.root, label="holder")
        holder.acquire(timeout_s=_GUARD_S, poll_s=0.02)
        self.addCleanup(holder.release)
        held = holder.dir / holder.ticket_name
        refused: list[Path] = []
        real_read_text = Path.read_text

        def read_text(path_self, *args, **kwargs):
            if path_self == held and not refused:
                refused.append(path_self)
                raise PermissionError(errno.EACCES, "Permission denied", str(path_self))
            return real_read_text(path_self, *args, **kwargs)

        with mock.patch.object(Path, "read_text", read_text):
            (ticket,) = read_tickets(holder.dir)
        self.assertEqual(len(refused), 1)
        self.assertEqual(ticket.label, "holder", "the ticket was read from its mtime, not its body")

    def test_a_beat_refused_once_is_retried(self):
        """On Windows the beat's replace fails while a reader has the ticket open. A beat
        that gave up waited a whole interval, and right after a wake that is the beat
        that has to land before the grace ends."""
        lock = RunLock("b", lock_root=self.root, label="holder", heartbeat_interval_s=3600)
        lock.acquire(timeout_s=_GUARD_S, poll_s=0.02)
        self.addCleanup(lock.release)
        before = read_tickets(lock.dir)[0].heartbeat_s
        refused: list[Path] = []
        real_write = runlock._atomic_write_json

        def write(target, payload):
            if not refused:
                refused.append(target)
                raise PermissionError(errno.EACCES, "Access is denied", str(target))
            real_write(target, payload)

        with (
            mock.patch("fathom.runlock._atomic_write_json", side_effect=write),
            mock.patch("fathom.runlock.time.time", return_value=before + 5.0),
        ):
            lock.beat()
        self.assertEqual(len(refused), 1)
        self.assertEqual(read_tickets(lock.dir)[0].heartbeat_s, before + 5.0)


def _refusing_unlink(target_matches, refusals: int | None):
    """An `os.unlink` that fails the way Windows does while another process has the
    file open (a sharing violation surfaces as PermissionError), *refusals* times for
    the matching path — or every time when *refusals* is None."""
    real_unlink = os.unlink
    refused: list[str] = []

    def unlink(target, *args, **kwargs):
        if target_matches(Path(target)) and (refusals is None or len(refused) < refusals):
            refused.append(str(target))
            raise PermissionError(
                errno.EACCES, "the file is being used by another process", str(target)
            )
        return real_unlink(target, *args, **kwargs)

    return unlink, refused


class TestReleaseRemovesItsTicket(unittest.TestCase):
    """A released ticket does not outlive its release.

    The CI failure this pins (windows-latest): `no two holders overlap` raised
    `LockTimeout: waited 60s … last heartbeat 60s ago`, because a contender that held
    for 0.15 s left a ticket nobody was beating. On Windows an unlink fails with a
    sharing violation while another process has the file open, and a waiter inside
    `_parse_ticket` has it open for one read. `release()` swallowed that failure, so
    the ticket read as a live holder until the 120 s staleness horizon.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="fathom-lock-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _held(self) -> tuple[RunLock, Path]:
        lock = RunLock("b", lock_root=self.root, label="test")
        lock.acquire(timeout_s=_GUARD_S, poll_s=0.02)
        self.addCleanup(lock.release)
        return lock, lock.dir / lock.ticket_name

    def test_a_reader_holding_the_ticket_open_does_not_keep_it(self):
        """Real handles. On Windows the first unlink fails while the reader is open; on
        POSIX it succeeds and this passes trivially. The reader closes inside release()'s
        first backoff step, so the retry itself drives the close and no timing is involved."""
        lock, path = self._held()
        reader = open(path, encoding="utf-8")  # noqa: SIM115 - held open across release()
        self.addCleanup(reader.close)
        with mock.patch("fathom.runlock.time.sleep", side_effect=lambda _s: reader.close()):
            lock.release()
        self.assertFalse(path.exists(), "the released ticket survived its release")
        self.assertEqual(read_tickets(lock.dir), [])

    def test_a_refused_unlink_is_retried(self):
        """The same sharing violation, simulated, so the Linux leg holds the retry too."""
        lock, path = self._held()
        unlink, refused = _refusing_unlink(lambda p: p == path, refusals=2)
        with (
            mock.patch("os.unlink", side_effect=unlink),
            mock.patch("fathom.runlock.time.sleep"),
        ):
            lock.release()
        self.assertEqual(len(refused), 2)
        self.assertFalse(path.exists(), "the released ticket survived its release")

    def test_an_unlink_that_never_succeeds_is_reported_not_swallowed(self):
        lock, path = self._held()
        unlink, refused = _refusing_unlink(lambda p: p == path, refusals=None)
        with (
            mock.patch("os.unlink", side_effect=unlink),
            mock.patch("fathom.runlock.time.sleep"),
            self.assertWarns(UserWarning) as caught,
        ):
            lock.release()
        self.assertGreater(
            len(refused), 1, "a refused unlink must be retried before it is reported"
        )
        self.assertIn(path.name, str(caught.warning))
        self.assertIsNone(
            lock.ticket_name, "release() still completes; it reports, it does not raise"
        )

    def test_the_choosing_marker_is_retried_too(self):
        """A marker left behind blocks every acquirer, this one included, for
        CHOOSING_STALE_AFTER_S — the same stall one step earlier."""
        lock = RunLock("b", lock_root=self.root, label="test")
        unlink, refused = _refusing_unlink(lambda p: p.name.endswith(".choosing"), refusals=1)
        with mock.patch("os.unlink", side_effect=unlink):
            lock.acquire(timeout_s=_GUARD_S, poll_s=0.02)
        self.addCleanup(lock.release)
        self.assertEqual(len(refused), 1)
        self.assertEqual(choosing_now(lock.dir), [])

    def test_a_beat_in_flight_during_release_does_not_bring_the_ticket_back(self):
        """release() joins the beat thread for one interval only. A beat write slower
        than that (a slow disk, a scan) used to land after release had removed the
        ticket, and recreate it with nobody left to beat it."""
        lock = RunLock("b", lock_root=self.root, label="test", heartbeat_interval_s=0.05)
        lock.acquire(timeout_s=_GUARD_S, poll_s=0.02)
        self.addCleanup(lock.release)
        path = lock.dir / lock.ticket_name
        in_write, gate = threading.Event(), threading.Event()
        self.addCleanup(gate.set)
        real_write = runlock._atomic_write_json

        def slow_write(target, payload):
            if threading.current_thread().name.startswith("fathom-runlock"):
                in_write.set()
                gate.wait(_GUARD_S)
            real_write(target, payload)

        with mock.patch("fathom.runlock._atomic_write_json", side_effect=slow_write):
            self.assertTrue(in_write.wait(_GUARD_S), "no beat started")
            thread = lock._beat_thread
            lock.release()
            self.assertFalse(path.exists())
            gate.set()
            thread.join(_GUARD_S)
        self.assertFalse(thread.is_alive())
        self.assertFalse(path.exists(), "a beat in flight during release() recreated the ticket")


class _Interrupted(Exception):
    """Stands in for a Ctrl-C arriving while an acquirer waits."""


class TestAWaiterStaysInTheQueue(unittest.TestCase):
    """A waiter keeps its ticket alive, and its wait loop pauses on every pass.

    Only the holder used to beat, so a waiter's ticket kept the heartbeat it was
    written with. Once the wait outlasted STALE_AFTER_S (120 s), the waiter judged its
    own ticket stale: it could never hold, and the `continue` after pruning (which
    skips the waiter's own ticket) re-read the directory without sleeping. A second
    `fathom run` that waited more than two minutes therefore never started, and it
    spun a CPU core while it waited.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="fathom-lock-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _reads_only_after_a_pause(self):
        """Fail a wait loop that reads the queue again without pausing.

        Every pass of the loop either decides or pauses, so it reads the directory at most
        once more than it sleeps. The check sits on the read itself: the scripted clock
        moves only in a pause, so a loop that never pauses would otherwise never end.
        """
        counts = {"reads": 0, "sleeps": 0}
        real_read, scripted_sleep = read_tickets, self.clock.sleep

        def read(lock_dir):
            counts["reads"] += 1
            self.assertLessEqual(
                counts["reads"], counts["sleeps"] + 1, "the wait loop re-read without pausing"
            )
            return real_read(lock_dir)

        def sleep(seconds):
            counts["sleeps"] += 1
            scripted_sleep(seconds)

        for patch in (
            mock.patch("fathom.runlock.read_tickets", side_effect=read),
            mock.patch("fathom.runlock.time.sleep", side_effect=sleep),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def test_a_wait_longer_than_the_horizon_still_acquires(self):
        """Horizon 0.5 s, holder releases at 1.0 s: the waiter must then hold, in the
        place it took when it arrived."""
        self.clock = _ScriptedClock(beats=True).install(self)
        kw = {"lock_root": self.root, "stale_after_s": 0.5, "heartbeat_interval_s": 0.1}
        first = RunLock("b", label="holder", **kw)
        first.acquire(timeout_s=2.0, poll_s=0.02)
        self.addCleanup(first.release)
        self.clock.at(1.0, first.release)
        second = RunLock("b", label="waiter", **kw)
        self._reads_only_after_a_pause()
        second.acquire(timeout_s=5.0, poll_s=0.02)
        self.addCleanup(second.release)
        self.assertAlmostEqual(self.clock.mono, 1.0, delta=0.05)
        self.assertEqual(ticket_number(second.ticket_name), 2, "the waiter lost its place")

    def test_a_stale_ticket_that_cannot_be_pruned_does_not_make_the_loop_spin(self):
        """Deterministic spin check: a dead ticket whose unlink is refused stays stale on
        every pass. Before the fix each pass pruned it, failed, and went round again
        without sleeping."""
        self.clock = _ScriptedClock(beats=True).install(self)
        holder = RunLock("b", lock_root=self.root, label="holder")
        holder.acquire(timeout_s=2.0, poll_s=0.02)
        self.addCleanup(holder.release)
        dead = holder.dir / "00000000000000000000-0000001-deadbeef.ticket.json"
        dead.write_text(
            json.dumps(
                {
                    "pid": 1,
                    "created_ns": 1,
                    "heartbeat_s": time.time() - STALE_AFTER_S - 10,
                    "host": "h",
                    "label": "a dead holder whose ticket cannot be removed",
                }
            ),
            encoding="utf-8",
        )
        self.addCleanup(dead.unlink, missing_ok=True)
        unlink, refused = _refusing_unlink(lambda p: p == dead, refusals=None)
        waiter = RunLock("b", lock_root=self.root, label="waiter")
        self._reads_only_after_a_pause()
        with mock.patch("os.unlink", side_effect=unlink), self.assertRaises(LockTimeout):
            waiter.acquire(timeout_s=0.3, poll_s=0.05)
        self.assertTrue(refused, "the dead ticket was never offered for pruning")

    def test_an_interrupted_wait_drops_its_ticket_and_stops_beating(self):
        """A waiter now beats from the moment it queues, so an exception mid-wait must
        release, or the ticket would be kept alive for as long as the process lives."""
        holder = RunLock("b", lock_root=self.root, label="holder")
        holder.acquire(timeout_s=_GUARD_S, poll_s=0.02)
        self.addCleanup(holder.release)
        waiter = RunLock("b", lock_root=self.root, label="waiter")

        def interrupt(_seconds):
            raise _Interrupted

        with (
            mock.patch("fathom.runlock.time.sleep", side_effect=interrupt),
            self.assertRaises(_Interrupted),
        ):
            waiter.acquire(poll_s=0.05)
        self.assertEqual([t.name for t in read_tickets(holder.dir)], [holder.ticket_name])
        self.assertIsNone(waiter._beat_thread)

    def test_a_loss_recorded_mid_pass_stops_the_waiter_from_holding(self):
        """The beat can record a loss while a pass reads the directory. That pass must
        not hold on the place it may have lost; the next pass takes a new one first."""
        lock = RunLock("b", lock_root=self.root, label="waiter")
        first: list[str] = []
        real_read = read_tickets

        def read(lock_dir):
            tickets = real_read(lock_dir)
            if not first:
                first.append(lock.ticket_name)
                lock._lose("recorded by the beat while this pass read the directory")
            return tickets

        with mock.patch("fathom.runlock.read_tickets", side_effect=read):
            lock.acquire(timeout_s=_GUARD_S, poll_s=0.02)
        self.addCleanup(lock.release)
        self.assertNotEqual(
            lock.ticket_name, first[0], "the waiter held on a place it may have lost"
        )

    def test_an_error_before_the_beat_starts_drops_the_ticket(self):
        """The ticket exists once `_take_ticket` returns. Anything raised from then on,
        including a Ctrl-C while the beat thread starts, must release it."""
        lock = RunLock("b", lock_root=self.root, label="interrupted")
        with (
            mock.patch.object(RunLock, "_start_heartbeat", side_effect=_Interrupted),
            self.assertRaises(_Interrupted),
        ):
            lock.acquire(timeout_s=_GUARD_S, poll_s=0.02)
        self.assertEqual(read_tickets(lock.dir), [])

    def test_an_error_after_the_beat_starts_drops_the_ticket_and_stops_the_beat(self):
        real_start = RunLock._start_heartbeat
        started: list[threading.Thread] = []

        def start_then_fail(lock_self):
            real_start(lock_self)
            started.append(lock_self._beat_thread)
            raise _Interrupted

        lock = RunLock("b", lock_root=self.root, label="interrupted")
        with (
            mock.patch.object(RunLock, "_start_heartbeat", start_then_fail),
            self.assertRaises(_Interrupted),
        ):
            lock.acquire(timeout_s=_GUARD_S, poll_s=0.02)
        self.assertEqual(read_tickets(lock.dir), [])
        started[0].join(timeout=_GUARD_S)
        self.assertFalse(started[0].is_alive(), "the beat thread outlived the failed acquire")


class TestAGapLongerThanTheHorizon(unittest.TestCase):
    """A system sleep, a suspended VM or a wall-clock step longer than STALE_AFTER_S.

    Every heartbeat is measured on the wall clock, so after such a gap every ticket
    looks stale at once, the live holder's included. Waiters that beat (0.7.0) made
    this reachable: the waiter pruned the holder's ticket, its own beat landed first,
    and it held while the holder, which never re-checks, still did. With the clock
    stepped forward past the horizon, a waiter could hold beside a live holder.
    """

    KW: ClassVar[dict[str, float]] = {"stale_after_s": 1.0, "heartbeat_interval_s": 0.2}

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="fathom-lock-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.clock = _ScriptedClock().install(self)

    def _lock(self, label: str) -> RunLock:
        return RunLock("b", lock_root=self.root, label=label, **self.KW)

    def test_a_waiter_does_not_hold_beside_a_live_holder_after_a_clock_step(self):
        holder = self._lock("holder")
        holder.acquire(timeout_s=2.0, poll_s=0.02)
        self.addCleanup(holder.release)
        held = holder.dir / holder.ticket_name
        waiter = self._lock("waiter")
        # Both beat every 0.2 s, the waiter first after the step: the order that lost.
        self.clock.at(0.2, waiter.beat, period=0.2)
        self.clock.at(0.3, holder.beat, period=0.2)
        self.clock.at(0.51, lambda: self.clock.step(600.0))
        with self.assertRaises(LockTimeout):
            waiter.acquire(timeout_s=3.0, poll_s=0.02)
        self.assertTrue(held.exists(), "the waiter pruned a live holder's ticket")

    def test_a_holder_learns_it_may_have_lost_the_lock(self):
        """An acquirer that arrives after the wake has no gap of its own to notice, and
        can take the lock before the holder beats again (0.6.2 allowed this too). The
        holder cannot prevent that, so it finds out and stops at the next boundary."""
        holder = self._lock("holder")
        holder.acquire(timeout_s=2.0, poll_s=0.02)
        self.addCleanup(holder.release)
        held = holder.dir / holder.ticket_name
        self.assertIsNone(holder.stop_requested())
        self.clock.step(600.0)
        newcomer = self._lock("newcomer")
        newcomer.acquire(timeout_s=1.0, poll_s=0.02)
        self.addCleanup(newcomer.release)
        holder.beat()
        self.assertFalse(
            held.exists(), "the holder's beat brought back a ticket another run pruned"
        )
        stop = holder.stop_requested()
        self.assertIsNotNone(stop, "the holder did not learn that it may have lost the lock")
        self.assertIn("lost", stop.reason)

    def test_a_waiter_whose_ticket_was_removed_takes_a_new_place(self):
        """A waiter that stalled past the horizon and had its ticket pruned must not
        bring the old, lower number back: an acquirer that pruned it may already hold."""
        holder = self._lock("holder")
        holder.acquire(timeout_s=2.0, poll_s=0.02)
        waiter = self._lock("waiter")
        taken: list[str] = []

        def waiter_beats():
            if not 0.5 <= self.clock.mono < 2.0:  # the waiter stalls from 0.5 s to 2.0 s
                waiter.beat()

        def pruned_by_another():
            taken.append(waiter.ticket_name)
            (waiter.dir / waiter.ticket_name).unlink()

        self.clock.at(0.2, waiter_beats, period=0.2)
        self.clock.at(0.3, holder.beat, period=0.2)
        self.clock.at(1.8, pruned_by_another)
        self.clock.at(2.5, holder.release)
        waiter.acquire(timeout_s=5.0, poll_s=0.02)
        self.addCleanup(waiter.release)
        self.assertNotEqual(waiter.ticket_name, taken[0], "the waiter reclaimed its old ticket")
        self.assertFalse((waiter.dir / taken[0]).exists())

    def test_a_dead_holder_is_pruned_once_the_grace_ends(self):
        """The grace after a gap is bounded. A holder that does not beat again within it
        is dead, and its ticket is removed rather than waited on for ever."""
        holder = self._lock("holder")
        holder.acquire(timeout_s=2.0, poll_s=0.02)
        held = holder.dir / holder.ticket_name
        waiter = self._lock("waiter")
        self.clock.at(0.2, waiter.beat, period=0.2)  # only the waiter beats: the holder died
        self.clock.at(0.51, lambda: self.clock.step(600.0))
        waiter.acquire(timeout_s=3.0, poll_s=0.02)
        self.addCleanup(waiter.release)
        self.assertFalse(held.exists(), "the dead holder's ticket was not removed")

    def test_a_holder_whose_ticket_is_still_there_records_a_loss_from_silence(self):
        """Silence alone is enough. Past the horizon, another run could have read the
        holder as dead and decided without it, even if nobody has removed its ticket yet."""
        holder = self._lock("holder")
        holder.acquire(timeout_s=2.0, poll_s=0.02)
        self.addCleanup(holder.release)
        held = holder.dir / holder.ticket_name
        self.clock.step(600.0)
        holder.beat()
        self.assertTrue(held.exists())
        self.assertIsNotNone(holder.lost, "silence past the horizon recorded no loss")
        self.assertIsNotNone(holder.stop_requested())


class TestTheTrialBoundarySeesALossAtOnce(unittest.TestCase):
    """The trial boundary checks for a loss itself; it does not wait for a beat.

    The holder used to learn of a possible loss only from its beat thread. A trial
    that ended after a wake but before the first beat after it (up to one interval)
    found `stop_requested()` returning None, so `fathom run` bought one more trial. In
    a reproduction of the failure, shortly after the wake the boundary saw no stop
    while the holder's silence already far exceeded the staleness horizon, and its own
    ticket had been removed. There is no beat in these tests: none has happened since
    the wake.
    """

    KW: ClassVar[dict[str, float]] = TestAGapLongerThanTheHorizon.KW

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="fathom-lock-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.clock = _ScriptedClock().install(self)

    def _holder(self) -> tuple[RunLock, Path]:
        holder = RunLock("b", lock_root=self.root, label="holder", **self.KW)
        holder.acquire(timeout_s=2.0, poll_s=0.02)
        self.addCleanup(holder.release)
        return holder, holder.dir / holder.ticket_name

    def test_after_a_wake_the_boundary_stops_before_the_first_beat(self):
        """A newcomer arrives just after the wake and takes the lock."""
        holder, _held = self._holder()
        self.clock.step(600.0)
        newcomer = RunLock("b", lock_root=self.root, label="newcomer", **self.KW)
        newcomer.acquire(timeout_s=2.0, poll_s=0.02)
        self.addCleanup(newcomer.release)
        self.clock.step(3.0)  # the in-flight trial ends; no beat since the wake
        stop = holder.stop_requested()
        self.assertIsNotNone(stop, "the trial boundary did not see the loss")
        self.assertIn("lost", stop.reason)

    def test_silence_alone_is_seen_at_the_boundary(self):
        holder, held = self._holder()
        self.clock.step(600.0)
        self.assertIsNotNone(holder.stop_requested(), "silence past the horizon went unseen")
        self.assertTrue(held.exists())

    def test_a_removed_ticket_is_seen_at_the_boundary(self):
        holder, held = self._holder()
        held.unlink()
        self.assertIsNotNone(holder.stop_requested(), "the removed ticket went unseen")

    def test_the_boundary_check_cannot_raise(self):
        """It runs between trials in `fathom run`, so an error there must become a stop,
        not an exception."""
        holder, held = self._holder()
        real_exists = Path.exists

        def exists(path_self, *args, **kwargs):
            if path_self == held:
                raise RuntimeError("an error nothing anticipated")
            return real_exists(path_self, *args, **kwargs)

        with mock.patch.object(Path, "exists", exists):
            stop = holder.stop_requested()
        self.assertIsNotNone(stop, "an error in the boundary check produced no stop")


class TestTheBeatSurvivesItsOwnErrors(unittest.TestCase):
    """A beat that raises must not end the beating.

    `_beat_once` called `path.exists()` outside any `try`, and the beat loop caught
    nothing. On Python 3.12 `Path.exists` re-raises any stat error other than not-found
    (a PermissionError on a file whose deletion is pending, an EIO). One such error
    killed the beat thread. A waiter could then hold beside the live holder, and
    nothing recorded a loss, so no stop reached the holder.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="fathom-lock-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_a_ticket_that_cannot_be_checked_records_a_loss(self):
        """Injected at `Path.exists`, so it holds on 3.13+ too, where `exists` swallows
        the stat error itself."""
        lock = RunLock("b", lock_root=self.root, label="holder")
        lock.acquire(timeout_s=_GUARD_S, poll_s=0.02)
        self.addCleanup(lock.release)
        held = lock.dir / lock.ticket_name
        real_exists = Path.exists

        def exists(path_self, *args, **kwargs):
            if path_self == held:
                raise PermissionError(errno.EACCES, "Access is denied", str(path_self))
            return real_exists(path_self, *args, **kwargs)

        with mock.patch.object(Path, "exists", exists):
            lock.beat()
        self.assertIsNotNone(lock.lost, "a ticket whose presence is unknown recorded no loss")
        self.assertIsNotNone(lock.stop_requested())

    def test_the_beat_thread_survives_an_error_and_keeps_beating(self):
        lock = RunLock("b", lock_root=self.root, label="holder", heartbeat_interval_s=0.05)
        lock.acquire(timeout_s=_GUARD_S, poll_s=0.02)
        self.addCleanup(lock.release)
        thread = lock._beat_thread
        real_beat_once = RunLock._beat_once
        calls: list[int] = []

        def first_beat_fails(lock_self):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("an error nothing anticipated")
            real_beat_once(lock_self)

        with mock.patch.object(RunLock, "_beat_once", first_beat_fails):
            deadline = time.monotonic() + _GUARD_S
            while len(calls) < 3 and time.monotonic() < deadline:
                time.sleep(0.05)
        self.assertTrue(thread.is_alive(), "the beat thread died")
        self.assertGreaterEqual(len(calls), 3, "the beat stopped after its first error")
        self.assertIsNotNone(lock.lost, "a failed beat recorded no loss")


# ---------------------------------------------------------------------------
# Stop requests
# ---------------------------------------------------------------------------


class TestStopRequests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="fathom-stop-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_no_request_by_default(self):
        self.assertIsNone(read_stop_request("b", lock_root=self.root))

    def test_a_request_reaches_the_holder(self):
        lock = RunLock("b", lock_root=self.root)
        lock.acquire()
        self.addCleanup(lock.release)
        self.assertIsNone(lock.stop_requested())
        request_stop("b", lock_root=self.root, reason="cap reached")
        req = lock.stop_requested()
        self.assertIsNotNone(req)
        self.assertTrue(req.at_boundary)
        self.assertEqual(req.reason, "cap reached")

    def test_a_request_older_than_this_holder_does_not_halt_it(self):
        """A stop left behind by yesterday's run must not kill today's before it buys."""
        yesterday = time.time() - 86_400
        with mock.patch("fathom.runlock.time.time", return_value=yesterday):
            request_stop("b", lock_root=self.root, reason="yesterday")
        lock = RunLock("b", lock_root=self.root)
        lock.acquire()
        self.addCleanup(lock.release)
        self.assertIsNone(lock.stop_requested())

    def test_clearing_removes_it(self):
        request_stop("b", lock_root=self.root)
        clear_stop_request("b", lock_root=self.root)
        self.assertIsNone(read_stop_request("b", lock_root=self.root))


# ---------------------------------------------------------------------------
# 3. Real contention — several OS processes, one lock directory, $0
# ---------------------------------------------------------------------------


_CONTENDER = textwrap.dedent(
    """
    import pathlib, sys, time
    sys.path.insert(0, sys.argv[1])
    from fathom import runlock

    root, marks, label = sys.argv[2], pathlib.Path(sys.argv[3]), sys.argv[4]
    others = [name for name in sys.argv[5:] if name != label]
    guard = time.monotonic() + 120  # only against a hang

    def marked(prefix):
        return {p.name for p in marks.glob(prefix + ".*")}

    def wait_until(reached):
        while not reached():
            if time.monotonic() > guard:
                sys.exit(label + ": the other contenders never got there")
            time.sleep(0.01)

    # Each read of the queue is marked, so a holder can see that the others looked.
    real_read, reads = runlock.read_tickets, 0

    def read(lock_dir):
        global reads
        tickets = real_read(lock_dir)
        reads += 1
        (marks / f"read.{label}.{reads}").touch()
        return tickets

    runlock.read_tickets = read

    def looked_and_waited(other, before):
        # A second read since this contender entered means that a whole decision fell in
        # between, taken while this one was inside, and that it was to wait.
        return len(marked("read." + other) - before[other]) >= 2

    (marks / f"ready.{label}").touch()
    wait_until(lambda: all((marks / f"ready.{name}").exists() for name in others))
    lock = runlock.RunLock("b", lock_root=root, label=label, heartbeat_interval_s=0.2)
    with lock.held(timeout_s=120.0, poll_s=0.02):
        earlier = marked("enter")
        (marks / f"enter.{label}").touch()
        beside = {
            name
            for name in others
            if (marks / f"enter.{name}").exists() and not (marks / f"leave.{name}").exists()
        }
        before = {name: marked("read." + name) for name in others}
        wait_until(
            lambda: all(
                (marks / f"enter.{name}").exists() or looked_and_waited(name, before)
                for name in others
            )
        )
        # Whoever came in since: one that marked after the look above may find this
        # contender already gone by the time it looks itself.
        since = marked("enter") - earlier
        beside |= {name for name in others if f"enter.{name}" in since}
        (marks / f"leave.{label}").touch()
    if beside:
        sys.exit(f"{label} was inside the lock beside {sorted(beside)}")
    """
)


class TestRealContention(unittest.TestCase):
    """Six OS processes race for one lock; no two may be inside it at once.

    No clock decides it. The six start together, and each marks when it enters and when it
    leaves. A contender inside stays until every other one has either been inside or read
    the queue and decided to wait, so a lock that lets a second one in does so while the
    first is still there. Before it marks its leave, it reports whoever it found inside
    on coming in and whoever has marked an entry since.
    """

    def test_no_two_holders_overlap(self):
        src = str(Path(__file__).parent.parent / "src")
        labels = [f"run-{i}" for i in range(6)]
        with tempfile.TemporaryDirectory(prefix="fathom-race-") as tmp:
            tmp_p = Path(tmp)
            script = tmp_p / "contender.py"
            script.write_text(_CONTENDER, encoding="utf-8")
            marks = tmp_p / "marks"
            marks.mkdir()
            procs = [
                subprocess.Popen(
                    [
                        *(sys.executable, str(script), src),
                        *(str(tmp_p / "locks"), str(marks), label, *labels),
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                for label in labels
            ]
            try:
                failures = []
                for p in procs:
                    _out, err = p.communicate(timeout=300)
                    if p.returncode != 0:
                        failures.append(err.decode("utf-8", "replace"))
            finally:
                for p in procs:
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=_GUARD_S)
            left = sorted(p.name for p in marks.glob("leave.*"))

        self.assertEqual(failures, [], "a contender was inside beside another, or never got in")
        self.assertEqual(
            left,
            [f"leave.{label}" for label in labels],
            "every contender must eventually get the lock",
        )


# A two-level tree for the `--now` escalation: this script starts a grandchild and waits
# for it. Killing only the parent leaves the grandchild running, which is exactly the
# `uv -> fathom -> claude` survival that was costly to clear by hand.
_TREE_PARENT = "import subprocess, sys; subprocess.Popen(sys.argv[1:]).wait()"


class TestDescendantWalk(unittest.TestCase):
    """Pure over a {pid: ppid} map — the walk that replaced killing a process group."""

    def test_children_and_grandchildren_deepest_first(self):
        parents = {1: 0, 10: 1, 11: 10, 12: 11, 20: 1}
        self.assertEqual(descendants_of(10, parents), [12, 11])

    def test_a_leaf_has_no_descendants(self):
        self.assertEqual(descendants_of(12, {10: 1, 11: 10, 12: 11}), [])

    def test_the_target_is_never_its_own_descendant(self):
        self.assertNotIn(10, descendants_of(10, {10: 1, 11: 10}))

    def test_a_cycle_terminates(self):
        """A malformed map must not hang the stop verb."""
        self.assertEqual(descendants_of(10, {10: 11, 11: 10}), [11])

    def test_siblings_are_not_swept_in(self):
        parents = {10: 1, 11: 10, 20: 1, 21: 20}
        self.assertEqual(descendants_of(10, parents), [11])

    def test_ancestors_are_listed_nearest_first(self):
        self.assertEqual(ancestors_of(12, {10: 1, 11: 10, 12: 11, 1: 0}), [11, 10, 1])

    def test_ancestors_of_a_root_is_empty(self):
        self.assertEqual(ancestors_of(1, {1: 0}), [])

    def test_ancestor_cycle_terminates(self):
        self.assertEqual(ancestors_of(10, {10: 11, 11: 10}), [11])

    def test_ps_output_parses_padded_columns(self):
        text = "    1     0\n  842     1\n  900   842\n"
        self.assertEqual(parse_ps_output(text), {1: 0, 842: 1, 900: 842})

    def test_ps_header_and_junk_lines_are_dropped_not_guessed(self):
        text = "  PID  PPID\n  842     1\n\ngarbage\n  900   842  extra\n"
        self.assertEqual(parse_ps_output(text), {842: 1, 900: 842})

    def test_empty_ps_output_is_an_empty_tree(self):
        self.assertEqual(parse_ps_output(""), {})


class TestTerminateProcessTree(unittest.TestCase):
    """`fathom stop --now` must take the tree, not just the process it names.

    And it must take NOTHING above it. The first implementation signalled
    `os.getpgid(pid)`, which a Popen child shares with its parent — on CI that killed
    the test runner mid-suite, the same "a stop took out more than it meant to" shape
    the verb exists to end.
    """

    def test_refuses_pid_zero_one_and_negative(self):
        """On POSIX, `os.kill(0, …)` signals the caller's own process group and -1 every
        process it may signal; 1 is init. An unreadable ticket whose name carries no pid
        reads as pid 0, and `fathom stop --now` passes the holder's pid straight here.
        Nothing is signalled on either platform: the calls are mocked."""
        done = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        with (
            mock.patch("fathom.runlock.subprocess.run", return_value=done) as run,
            mock.patch("fathom.runlock._posix_parents", return_value={}),
            mock.patch("os.kill") as kill,
            mock.patch("os.killpg", create=True) as killpg,
        ):
            for pid in (0, 1, -1):
                killed, detail = terminate_process_tree(pid)
                self.assertFalse(killed, f"pid {pid}: {detail}")
                self.assertIn("refusing", detail)
        run.assert_not_called()
        kill.assert_not_called()
        killpg.assert_not_called()

    def test_refuses_to_terminate_the_calling_process(self):
        import os

        if os.name == "nt":
            self.skipTest("the upward guards live on the POSIX path")
        killed, detail = terminate_process_tree(os.getpid())
        self.assertFalse(killed)
        self.assertIn("refusing", detail)

    def test_refuses_to_terminate_an_ancestor(self):
        """`fathom stop --now` from the shell that launched the matrix takes the
        stopper with it. Refuse rather than honour it."""
        import os

        if os.name == "nt":
            self.skipTest("the upward guards live on the POSIX path")
        killed, detail = terminate_process_tree(os.getppid())
        self.assertFalse(killed, detail)
        self.assertIn("refusing", detail)

    def _child(self, *wrapper: str) -> tuple[HeldChild, subprocess.Popen]:
        """A running child that never ends by itself, and the process started for it: the
        child's own, or the one *wrapper* runs it under."""
        child = HeldChild()
        proc = subprocess.Popen(
            [*wrapper, *child.argv], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )

        def end():
            child.close()  # the child ends, and with it a parent that waits for it
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=_GUARD_S)

        self.addCleanup(end)
        child.wait_running()
        return child, proc

    def test_a_sibling_in_the_same_group_survives(self):
        """The regression CI paid for: a bystander sharing our process group lives."""
        bystander, _ = self._child()
        target, proc = self._child()
        terminate_process_tree(proc.pid)
        self.assertTrue(target.stopped(), "the target was not terminated")
        self.assertTrue(bystander.answers(), "terminating one holder must not reach its siblings")

    def test_a_grandchild_dies_with_the_tree(self):
        """`uv -> fathom -> claude`: the unit that has to go is the tree."""
        grandchild, parent = self._child(sys.executable, "-c", _TREE_PARENT)
        terminate_process_tree(parent.pid)
        self.assertTrue(grandchild.stopped(), "the grandchild outlived the tree it belonged to")

    def test_kills_a_live_child(self):
        child, proc = self._child()
        killed, detail = terminate_process_tree(proc.pid)
        self.assertTrue(killed, detail)
        self.assertTrue(child.stopped())
        proc.wait(timeout=_GUARD_S)

    def test_a_pid_that_is_gone_is_reported_not_raised(self):
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait(timeout=_GUARD_S)
        killed, detail = terminate_process_tree(proc.pid)
        self.assertIsInstance(killed, bool)
        self.assertIsInstance(detail, str)


# What taskkill prints when the root exited on its own after its child was killed: the
# race that made a stopped tree read as a failure.
_ROOT_ALREADY_GONE = (
    "SUCCESS: The process with PID 10472 (child process of PID 10776) has been terminated.\n"
    "ERROR: The process with PID 10776 (child process of PID 24436) could not be terminated.\n"
    "Reason: There is no running instance of the task."
)


class TestTaskkillOutcome(unittest.TestCase):
    """A nonzero taskkill exit is a failure only while the root is still running."""

    def _never_asked(self):
        self.fail("the root was checked after a clean exit")

    def test_a_clean_exit_is_a_kill_and_the_root_is_not_checked(self):
        killed, detail = taskkill_outcome(10776, 0, "SUCCESS: ...", root_gone=self._never_asked)
        self.assertTrue(killed)
        self.assertEqual(detail, "SUCCESS: ...")

    def test_a_nonzero_exit_with_the_root_gone_is_a_kill(self):
        killed, detail = taskkill_outcome(10776, 255, _ROOT_ALREADY_GONE, root_gone=lambda: True)
        self.assertTrue(killed, detail)
        self.assertIn("no running instance", detail, "taskkill's own output is kept")
        self.assertIn("pid 10776 is no longer running", detail)

    def test_a_nonzero_exit_with_the_root_running_is_a_failure(self):
        output = (
            "ERROR: The process with PID 10776 could not be terminated.\nReason: Access is denied."
        )
        killed, detail = taskkill_outcome(10776, 1, output, root_gone=lambda: False)
        self.assertFalse(killed)
        self.assertEqual(detail, output)

    def test_an_exit_without_output_says_the_code(self):
        self.assertEqual(
            taskkill_outcome(10776, 128, "", root_gone=lambda: False),
            (False, "taskkill exited 128"),
        )
        self.assertEqual(
            taskkill_outcome(10776, 128, "", root_gone=lambda: True),
            (True, "taskkill exited 128, and pid 10776 is no longer running"),
        )


@unittest.skipUnless(os.name == "nt", "the taskkill path is the Windows one")
class TestTaskkillRecheckOnWindows(unittest.TestCase):
    def test_terminate_reads_a_nonzero_exit_by_the_root(self):
        ran = subprocess.CompletedProcess(args=[], returncode=255, stdout=_ROOT_ALREADY_GONE)
        with (
            mock.patch("fathom.runlock.subprocess.run", return_value=ran),
            mock.patch("fathom.runlock._windows_process_gone", return_value=True) as gone,
        ):
            killed, detail = terminate_process_tree(10776)
        self.assertTrue(killed, detail)
        gone.assert_called_once_with(10776)
        with (
            mock.patch("fathom.runlock.subprocess.run", return_value=ran),
            mock.patch("fathom.runlock._windows_process_gone", return_value=False),
        ):
            self.assertFalse(terminate_process_tree(10776)[0])

    def test_a_running_process_is_not_gone_and_an_exited_one_is(self):
        with contextlib.closing(HeldChild()) as child:
            proc = subprocess.Popen(
                child.argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            try:
                child.wait_running()
                self.assertFalse(runlock._windows_process_gone(proc.pid, wait_s=0))
                proc.kill()
                proc.wait(timeout=_GUARD_S)
                # This test's Popen still holds a handle, so the process can still be
                # opened: it must count as gone all the same.
                self.assertTrue(runlock._windows_process_gone(proc.pid, wait_s=0))
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=_GUARD_S)


class LockDirectoryTests(unittest.TestCase):
    """The default lock directory is the data root's, fixed when the lock is built.

    The command line runs with the data root as its working directory, so the relative
    default lands there; anchoring it at construction keeps the heartbeat thread writing
    to that directory whatever the working directory does afterwards.
    """

    def test_the_default_is_absolute_and_under_the_working_directory(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            here = Path.cwd()
            d = runlock.lock_dir_for("bank")
            self.assertTrue(d.is_absolute())
            self.assertEqual(d, here / runlock.LOCK_ROOT / "bank")

    def test_a_lock_keeps_its_directory_when_the_working_directory_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            other = Path(tmp) / "other"
            root.mkdir()
            other.mkdir()
            with contextlib.chdir(root):
                lock = runlock.RunLock("bank", label="test")
            with contextlib.chdir(other):
                lock.acquire(timeout_s=_GUARD_S, poll_s=0.01)
                try:
                    self.assertTrue((root / ".fathom" / "locks" / "bank").is_dir())
                    self.assertFalse((other / ".fathom").exists())
                finally:
                    lock.release()


if __name__ == "__main__":
    unittest.main(verbosity=2)
