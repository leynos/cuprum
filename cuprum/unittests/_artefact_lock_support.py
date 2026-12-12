"""Parent-side harness for the benchmark artefact lock child processes.

Real locks are only witnessed by real processes, so the contention tests start
:mod:`cuprum.unittests._artefact_lock_child` and drive it through a line
protocol. :class:`ChildRunner` owns those children and guarantees they are
terminated and reaped when a case fails, and the progress helpers let a case
assert the order in which separate processes reached their milestones.
"""

from __future__ import annotations

import contextlib
import dataclasses as dc
import os
import pathlib as pth
import queue
import subprocess  # ruff: ignore[suspicious-subprocess-import] - real children are the only lock witnesses.
import sys
import threading
import time
import typing as typ

from benchmarks._artefact_lock import LOCK_FILENAME

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import types

#: How long a case waits for one handshake line before failing.
_CHILD_TIMEOUT = 20.0

#: How long teardown waits for a killed child to exit.
_STOP_TIMEOUT = 10.0

#: How long a case waits for evidence that a blocked child stayed blocked.
ABSENCE_WINDOW = 2.0

_REPO_ROOT = pth.Path(__file__).resolve().parents[2]
_CHILD_MODULE = "cuprum.unittests._artefact_lock_child"


def repo_root() -> pth.Path:
    """Return the repository root used as the children's working directory."""
    return _REPO_ROOT


def record_progress(progress: pth.Path, line: str) -> None:
    """Append one milestone to the shared progress log, flushed to disk."""
    with progress.open("a", encoding="utf-8") as stream:
        stream.write(f"{line}\n")
        stream.flush()
        os.fsync(stream.fileno())


def progress_lines(progress: pth.Path) -> list[str]:
    """Return the progress milestones recorded so far."""
    if not progress.exists():
        return []
    return [line for line in progress.read_text(encoding="utf-8").splitlines() if line]


def payload_names(output_dir: pth.Path) -> list[str]:
    """Return the published entries, excluding the persistent lock file."""
    return sorted(
        path.name for path in output_dir.iterdir() if path.name != LOCK_FILENAME
    )


def assert_progress_order(
    progress: pth.Path,
    expected: cabc.Sequence[str],
) -> None:
    """Assert that *expected* appears in the progress log in that order.

    Parameters
    ----------
    progress : pathlib.Path
        Shared progress log written by the child processes.
    expected : collections.abc.Sequence[str]
        Milestone lines that must appear in the given relative order.

    Raises
    ------
    AssertionError
        If a milestone is missing or the recorded order differs.

    """
    lines = progress_lines(progress)
    positions: list[int] = []
    for milestone in expected:
        if milestone not in lines:
            msg = f"progress log {lines!r} is missing {milestone!r}"
            raise AssertionError(msg)
        positions.append(lines.index(milestone))
    if positions != sorted(positions):
        msg = f"expected milestones {list(expected)!r} in order; the log is {lines!r}"
        raise AssertionError(msg)


def _pump_lines(stream: typ.IO[str] | None, lines: queue.Queue[str]) -> None:
    """Copy a child's standard output into a queue until it closes."""
    if stream is None:
        return
    for raw_line in stream:
        lines.put(raw_line.rstrip("\n"))


@dc.dataclass(slots=True)
class LockChild:
    """One running child and the handshake lines it has emitted."""

    process: subprocess.Popen[str]
    _lines: queue.Queue[str]
    _reader: threading.Thread

    def expect(self, line: str, *, timeout: float = _CHILD_TIMEOUT) -> None:
        """Wait for the child to emit exactly *line*.

        Parameters
        ----------
        line : str
            Exact handshake line expected next.
        timeout : float
            Seconds allowed before the case fails.

        Raises
        ------
        AssertionError
            If another line arrives first, the child exits, or the timeout
            expires.

        """
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(self._diagnose(line))
            try:
                actual = self._lines.get(timeout=remaining)
            except queue.Empty:
                raise AssertionError(self._diagnose(line)) from None
            if actual != line:
                msg = f"expected child line {line!r}, got {actual!r}"
                raise AssertionError(msg)
            return

    def send(self, line: str) -> None:
        """Send one command line to the child.

        Raises
        ------
        AssertionError
            If the child has no command stream or the write fails.

        """
        stdin = self.process.stdin
        if stdin is None:
            msg = "child has no command stream"
            raise AssertionError(msg)
        try:
            stdin.write(f"{line}\n")
            stdin.flush()
        except OSError as exc:
            msg = f"could not send {line!r} to the child: {exc}"
            raise AssertionError(msg) from exc

    def wait(self, *, timeout: float = _CHILD_TIMEOUT) -> int:
        """Wait for the child to exit and return its status."""
        try:
            status = self.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.stop()
            msg = f"child did not exit within {timeout} seconds"
            raise AssertionError(msg) from None
        self._reader.join(timeout=_STOP_TIMEOUT)
        return status

    def stop(self) -> None:
        """Terminate, reap, and close the child, whatever state it is in."""
        if self.process.poll() is None:
            self.process.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.process.wait(timeout=_STOP_TIMEOUT)
        self._reader.join(timeout=_STOP_TIMEOUT)
        for stream in (
            self.process.stdin,
            self.process.stdout,
            self.process.stderr,
        ):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()

    def _diagnose(self, expected: str) -> str:
        """Describe why the expected line did not arrive."""
        status = self.process.poll()
        if status is None:
            return f"child did not emit {expected!r} within the timeout"
        stderr = ""
        if self.process.stderr is not None:
            stderr = self.process.stderr.read()
        return (
            f"child exited with status {status} before emitting {expected!r}; "
            f"stderr was {stderr!r}"
        )


def assert_no_progress(
    child: LockChild,
    line: str,
    *,
    timeout: float = ABSENCE_WINDOW,
) -> None:
    """Assert that *child* does not emit *line* while it should be blocked.

    Parameters
    ----------
    child : LockChild
        Child expected to be waiting for the lock.
    line : str
        Milestone that would prove the child made progress.
    timeout : float
        How long to watch for the forbidden milestone.

    Raises
    ------
    AssertionError
        If the child emitted the forbidden milestone.

    """
    try:
        child.expect(line, timeout=timeout)
    except AssertionError:
        return
    msg = f"child made progress while it should have been blocked: {line!r}"
    raise AssertionError(msg)


class ChildRunner:
    """Start lock-protocol children and reap every one of them."""

    def __init__(self) -> None:
        """Create an empty runner."""
        self._children: list[LockChild] = []
        self._stack = contextlib.ExitStack()

    def __enter__(self) -> ChildRunner:
        """Return this runner for use in a ``with`` statement."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: types.TracebackType | None,
    ) -> None:
        """Reap every child, including after a failed assertion."""
        del exc_type, exc_value, traceback
        self.stop_all()
        self._stack.close()

    def start(
        self,
        role: str,
        *args: object,
        env: cabc.Mapping[str, str] | None = None,
    ) -> LockChild:
        """Start *role* with positional arguments and return its handle.

        Parameters
        ----------
        role : str
            Child role defined by the child module.
        *args : object
            Positional values appended to the child command line.
        env : collections.abc.Mapping[str, str] | None
            Extra environment entries for this child only.

        Returns
        -------
        LockChild
            The started child, already registered for teardown.
        """
        child_env = os.environ.copy()
        child_env["PYTHONPATH"] = os.pathsep.join(
            entry for entry in (str(_REPO_ROOT), child_env.get("PYTHONPATH")) if entry
        )
        if env is not None:
            child_env.update(env)
        command = [
            sys.executable,
            "-m",
            _CHILD_MODULE,
            role,
            *(str(arg) for arg in args),
        ]
        process = self._stack.enter_context(
            subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv, no shell.
                command,
                cwd=_REPO_ROOT,
                env=child_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
        )
        lines: queue.Queue[str] = queue.Queue()
        reader = threading.Thread(
            target=_pump_lines,
            args=(process.stdout, lines),
            daemon=True,
        )
        reader.start()
        child = LockChild(process=process, _lines=lines, _reader=reader)
        self._children.append(child)
        return child

    def stop_all(self) -> None:
        """Stop every child started through this runner."""
        for child in self._children:
            child.stop()
        self._children.clear()
