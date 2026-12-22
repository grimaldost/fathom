"""Processes: the injectable subprocess boundary, process trees and temporary directories.

Stdlib only. Nothing here knows which command line is being run.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import time
from collections.abc import Mapping, Sequence
from typing import Any, Protocol

# ---------------------------------------------------------------------------
# Injectable subprocess boundary
# ---------------------------------------------------------------------------


class Spawn(Protocol):
    """The subprocess boundary, injectable so tests run with a stub.

    Mirrors the slice of ``subprocess.run`` the adapter needs; an implementation
    returns a ``CompletedProcess`` or raises ``subprocess.TimeoutExpired`` /
    ``FileNotFoundError`` exactly as the stdlib does.
    """

    def __call__(
        self,
        argv: Sequence[str],
        *,
        input: str,
        timeout: float | None,
        env: Mapping[str, str],
        cwd: str | None,
    ) -> subprocess.CompletedProcess: ...


def terminate_process_tree(pid: int) -> None:
    """Terminate ``pid`` and all of its descendants.

    The claude CLI spawns tool subprocesses as its own children; killing only the
    direct child (as ``subprocess.run``'s timeout does) orphans those grandchildren
    to keep mutating the workspace the verifier is about to score. Windows:
    ``taskkill /T`` walks the child tree. POSIX: the child is started in its own
    session, so ``killpg`` reaches the group. Shared by the adapter spawn and
    the acceptance harness (one home, no drift).
    """
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True,
            check=False,
        )
    else:
        import signal

        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(os.getpgid(pid), signal.SIGKILL)


def pid_alive(pid: int) -> bool:
    """True if ``pid`` is a live process (used by the timeout no-orphan checks)."""
    if os.name == "nt":
        proc = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True,
            text=True,
            check=False,
        )
        return str(pid) in (proc.stdout or "")
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def subprocess_spawn(
    argv: Sequence[str],
    *,
    input: str,
    timeout: float | None,
    env: Mapping[str, str],
    cwd: str | None,
) -> subprocess.CompletedProcess:
    """Default boundary: Popen the CLI, killing the whole process tree on timeout.

    ``subprocess.run``'s timeout kills only the direct child, so the CLI's tool
    grandchildren are orphaned — they keep mutating the scored workspace, and an
    inherited stdout pipe can block the harness past the timeout. Popen plus a
    process-tree kill terminates them.
    Still re-raises ``TimeoutExpired`` (carrying whatever streamed before the kill)
    so the adapter's timeout path can recover the economy the run burned.
    """
    popen_kwargs: dict[str, Any] = {}
    if os.name != "nt":
        # Own session/group so a timeout can killpg the CLI and its tool children.
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(
        list(argv),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=dict(env),
        cwd=cwd,
        **popen_kwargs,
    )
    try:
        out, err = proc.communicate(input=input, timeout=timeout)
        return subprocess.CompletedProcess(list(argv), proc.returncode, out, err)
    except subprocess.TimeoutExpired:
        terminate_process_tree(proc.pid)
        try:
            out, err = proc.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
        raise subprocess.TimeoutExpired(list(argv), timeout, output=out, stderr=err) from None


# How long a stopped command's output is drained. Only a process that left the tree
# (one that detached itself) can hold the pipes past the stop.
_SHELL_DRAIN_S = 10.0


def _stop_shell_tree(proc: subprocess.Popen) -> None:
    """Stop the shell *proc* and every process under it."""
    if os.name == "nt":
        terminate_process_tree(proc.pid)
        return
    import signal

    # The shell leads a session of its own (``start_new_session``), so its group id is
    # its pid, still valid when the shell itself has already exited.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)


def _drain_stopped(proc: subprocess.Popen) -> tuple[str, str]:
    """What a stopped command printed, waiting at most :data:`_SHELL_DRAIN_S`."""
    try:
        out, err = proc.communicate(timeout=_SHELL_DRAIN_S)
    except subprocess.TimeoutExpired:
        # Something outside the tree holds the pipes; stop waiting for it.
        with contextlib.suppress(OSError):
            proc.kill()
        if os.name != "nt":
            for stream in (proc.stdout, proc.stderr):
                with contextlib.suppress(OSError):
                    if stream is not None:
                        stream.close()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=_SHELL_DRAIN_S)
        return "", ""
    return out or "", err or ""


def run_shell_bounded(
    cmd: str,
    *,
    cwd: str | os.PathLike[str],
    env: Mapping[str, str],
    timeout: float,
    encoding: str | None = "utf-8",
) -> subprocess.CompletedProcess:
    """Run *cmd* through the shell; stop its whole process tree if it outlives *timeout*.

    The runner for gate commands. ``subprocess.run``'s timeout kills the shell alone: on
    Windows it then waits for every process still holding the output pipes, so a hung
    test under the gate holds the matrix until it finishes; on POSIX it returns at once
    and the shell's children run on, orphaned, writing into a workspace the caller has
    already cleaned and the verifier is about to score. Here, on a timeout, the tree
    (:func:`terminate_process_tree`; on POSIX, the session the shell leads) is stopped
    before the output is drained, and ``TimeoutExpired`` is raised, carrying what was
    read, only once it is gone. Any other exception that interrupts the wait
    (``KeyboardInterrupt``) stops the tree too, as ``subprocess.run`` stops its child.

    Returns a ``CompletedProcess`` as ``subprocess.run`` would, with text decoded as
    *encoding* (``None``: the locale's) and undecodable bytes replaced. A stream a reader
    thread failed to decode is ``None``, as there. The shell inherits stdin.
    """
    popen_kwargs: dict[str, Any] = {}
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True
    # cmd is a bank- or scenario-authored gate command; shell syntax is the point.
    proc = subprocess.Popen(  # noqa: S602
        cmd,
        shell=True,
        cwd=str(cwd),
        env=dict(env),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding=encoding,
        errors="replace",
        **popen_kwargs,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _stop_shell_tree(proc)
        out, err = _drain_stopped(proc)
        raise subprocess.TimeoutExpired(cmd, timeout, output=out, stderr=err) from None
    except BaseException:
        _stop_shell_tree(proc)
        with contextlib.suppress(OSError):
            proc.kill()
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def cleanup_dir(path: str, attempts: int = 4) -> None:
    """Best-effort recursive delete; tolerates Windows file locks from claude."""
    for _ in range(attempts):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            time.sleep(0.5)
