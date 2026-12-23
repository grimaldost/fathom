"""A child process a test can hold, so that no clock decides what the test proves.

A test about stopping a process needs three facts: the child was running before the stop,
the stop reached it, and a child that should live still does. Sleeps and deadlines answer
all three by how fast the machine is. :class:`HeldChild` answers them by what happened: the
child connects to a socket of the test when it starts, says so there once it has printed,
stays until the test lets go, and its end closes the connection, whatever ended it and
whoever its parent was by then.

:func:`first_wait_ends` does the same for a timeout: it ends the product's wait on its
command once the child is known to run, instead of letting a short timeout expire.

:data:`HANG_GUARD_S` is only there against a test that would hang. Standard library only,
as every test module is, and importable from a bare ``python tests/test_<name>.py`` run.
"""

from __future__ import annotations

import contextlib
import socket
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator, Sequence
from unittest import mock

HANG_GUARD_S = 60.0

# Single quotes only: the source goes inside a double-quoted argument of a shell line.
_SOURCE = (
    "import socket, sys; "
    "s = socket.create_connection(('127.0.0.1', int(sys.argv[1]))); "
    "print('running', flush=True); "
    "s.sendall(b'+'); "  # sent only by a child that outlived its own print
    "[s.sendall(b'.') for _ in iter(lambda: s.recv(1), b'')]"
)


class HeldChild:
    """A Python process that runs until :meth:`close`, seen through a socket."""

    def __init__(self) -> None:
        self._listener = socket.create_server(("127.0.0.1", 0))
        self._listener.settimeout(HANG_GUARD_S)
        self._connection: socket.socket | None = None
        self._running = False
        self._let_go = False

    @property
    def argv(self) -> list[str]:
        """The command that starts the child; it is started once, by the test or the product."""
        return [sys.executable, "-c", _SOURCE, str(self._listener.getsockname()[1])]

    @property
    def shell_command(self) -> str:
        """:attr:`argv` as one shell line, quoted for ``cmd.exe`` and for a POSIX shell."""
        program, flag, source, port = self.argv
        return f'"{program}" {flag} "{source}" {port}'

    def wait_running(self) -> None:
        """Return once the child has printed; raise if it never gets that far.

        A child that connects and then ends by itself, on a ``print`` into a pipe nobody
        reads for one, was never running, so it cannot count as stopped.
        """
        if self._connection is None:
            self._connection, _ = self._listener.accept()
            self._connection.settimeout(HANG_GUARD_S)
        if not self._running:
            if self._connection.recv(1) != b"+":
                raise RuntimeError("the child ended before it was running")
            self._running = True

    def answers(self) -> bool:
        """True when the child is alive: it sends back what it is asked."""
        assert self._running, "the child was never seen running"
        try:
            self._connection.sendall(b"?")
            return self._connection.recv(1) == b"."
        except OSError:
            return False

    def stopped(self) -> bool:
        """True when the child has ended though the test still held it.

        Waits for the end, because a kill is delivered asynchronously. A child nobody
        stopped never ends by itself, so for that one only the hang guard ends the wait.
        """
        assert self._running, "the child was never seen running"
        if self._let_go:
            return False
        try:
            return self._connection.recv(1) == b""
        except TimeoutError:
            return False
        except OSError:  # Windows reports a killed peer as a reset connection
            return True

    def let_go(self) -> None:
        """Let the child end by itself. It no longer counts as stopped."""
        self._let_go = True
        if self._connection is not None:
            with contextlib.suppress(OSError):
                self._connection.shutdown(socket.SHUT_WR)

    def close(self) -> None:
        """End the child, if anything left it running, and drop the sockets."""
        self.let_go()
        if self._connection is not None:
            self._connection.close()
        self._listener.close()


@contextlib.contextmanager
def first_wait_ends(
    child: HeldChild, how: Callable[[Sequence[str] | str, float | None], BaseException]
) -> Iterator[list[float | None]]:
    """End the first ``Popen.communicate`` with *how* ``(args, timeout)``, once *child* runs.

    Yields the list of timeouts that wait was given, which a test compares with the bound
    the product promises. Every later call is the real one: stopping the tree runs
    ``taskkill`` through ``subprocess`` too, and draining the output waits for real.

    A caller that then waits for the child to finish by itself would hang here, so the
    guard lets the child go, and :meth:`HeldChild.stopped` says that nothing stopped it.
    """
    real = subprocess.Popen.communicate
    asked: list[float | None] = []

    def communicate(process, input=None, timeout=None):
        if asked:
            return real(process, input, timeout)
        asked.append(timeout)
        child.wait_running()
        raise how(process.args, timeout)

    guard = threading.Timer(HANG_GUARD_S, child.let_go)
    guard.daemon = True
    guard.start()
    try:
        with mock.patch.object(subprocess.Popen, "communicate", communicate):
            yield asked
    finally:
        guard.cancel()
