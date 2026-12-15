"""Build the FIFO handshakes and disposable worktrees the guard tests drive.

The guard's contract is about process lifetimes, so the tests need processes
that stop at known points. A FIFO handshake is used rather than a sleep: the
fake ``uv`` announces that it started and then blocks until the test writes a
release byte. A contender's consumer event is therefore absent because it has
not run, not because it has not run *yet*.

The module also builds a disposable worktree containing the real ``Makefile``
and guard, plus a fake ``uv``. That keeps the Make-level contract independent
of the checkout's own lock and of the real project environment.
"""

from __future__ import annotations

import dataclasses as dc
import json
import os
import select
import shutil
import time
import typing as typ

from tests.helpers.docs import repo_root

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

__all__ = (
    "FakeUv",
    "Fifo",
    "base_environment",
    "make_guard_worktree",
    "make_worktree",
    "read_until",
)

GUARD_SCRIPT = "scripts/environment_lock.py"

#: Variables that must not leak from the caller's gate into a fixture.
_SCRUBBED_ENVIRONMENT = frozenset({
    "CUPRUM_ENVIRONMENT_LOCK_HELD",
    "MAKEFLAGS",
    "MAKELEVEL",
    "MFLAGS",
    "UV_PROJECT",
    "UV_PROJECT_ENVIRONMENT",
    "UV_WORKING_DIR",
    "VIRTUAL_ENV",
})


def base_environment(
    *,
    extra: cabc.Mapping[str, str] | None = None,
    marker: str | None = None,
) -> dict[str, str]:
    """Return an environment for a fixture with caller-gate state removed.

    Parameters
    ----------
    extra : collections.abc.Mapping of str to str, optional
        Values merged over the scrubbed environment.
    marker : str, optional
        Guard marker to set, used by the reentrancy tests.

    Returns
    -------
    dict of str to str
        A fresh environment mapping.
    """
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in _SCRUBBED_ENVIRONMENT and not key.startswith("FAKE_UV_")
    }
    if marker is not None:
        environment["CUPRUM_ENVIRONMENT_LOCK_HELD"] = marker
    environment.update(extra or {})
    return environment


class Fifo:
    """A FIFO the fixture opens read-write so neither side blocks on open."""

    def __init__(self, path: pth.Path) -> None:
        """Store the FIFO path; creation happens in :meth:`__enter__`."""
        self.path = path
        self._fd: int | None = None

    def __enter__(self) -> Fifo:
        """Create the FIFO and open it read-write."""
        os.mkfifo(self.path)
        self._fd = os.open(self.path, os.O_RDWR)
        return self

    def __exit__(self, *_exc: object) -> None:
        """Close and remove the FIFO."""
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None
        self.path.unlink(missing_ok=True)

    def read_until(self, needle: str, *, timeout: float = 10.0) -> str:
        """Read until *needle* appears, failing on the bound rather than hanging."""
        if self._fd is None:
            message = "the FIFO must be opened by a with statement"
            raise AssertionError(message)
        return read_until(self._fd, needle, timeout=timeout)

    def write(self, text: str) -> None:
        """Write one line to the FIFO, terminating it for shell ``read``."""
        if self._fd is None:
            message = "the FIFO must be opened by a with statement"
            raise AssertionError(message)
        payload = text if text.endswith("\n") else f"{text}\n"
        os.write(self._fd, payload.encode("utf-8"))


def read_until(fd: int, needle: str, *, timeout: float = 10.0) -> str:
    """Read from *fd* until *needle* appears or the deadline expires.

    Parameters
    ----------
    fd : int
        A readable descriptor, usually a pipe or FIFO.
    needle : str
        Text whose arrival proves the peer reached the expected point.
    timeout : float, optional
        Upper bound used only to turn a hang into a named failure.

    Returns
    -------
    str
        Everything read, including the needle.

    Raises
    ------
    AssertionError
        If the peer closes the descriptor or the bound expires first.
    """
    collected = b""
    deadline = time.monotonic() + timeout
    while needle.encode("utf-8") not in collected:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            message = (
                f"timed out after {timeout:g}s waiting for {needle!r}; "
                f"got {collected!r}"
            )
            raise AssertionError(message)
        ready, _, _ = select.select([fd], [], [], remaining)
        if not ready:
            continue
        chunk = os.read(fd, 4096)
        if not chunk:
            message = f"descriptor closed before {needle!r}; got {collected!r}"
            raise AssertionError(message)
        collected += chunk
    return collected.decode("utf-8")


_FAKE_UV_SCRIPT = '''#!/usr/bin/env python3
"""A controlled uv double that announces its start and waits for release."""
import json
import os
import pathlib as pth
import sys

argv = sys.argv[1:]
counter = pth.Path(os.environ["FAKE_UV_COUNTER"])
count = int(counter.read_text(encoding="utf-8")) if counter.exists() else 0
counter.write_text(str(count + 1), encoding="utf-8")
with pth.Path(os.environ["FAKE_UV_LOG"]).open("a", encoding="utf-8") as log:
    log.write(json.dumps(argv) + "\\n")
block_match = os.environ.get("FAKE_UV_BLOCK_MATCH", "")
blocked = (count == 0 and os.environ.get("FAKE_UV_BLOCK_FIRST") == "1") or (
    bool(block_match) and block_match in " ".join(argv)
)
if blocked:
    event = os.open(os.environ["FAKE_UV_EVENT"], os.O_WRONLY)
    os.write(event, b"started\\n")
    release = os.open(os.environ["FAKE_UV_RELEASE"], os.O_RDONLY)
    os.read(release, 1)
status = int(os.environ.get("FAKE_UV_STATUS", "0")) if count == 0 else 0
raise SystemExit(status)
'''


@dc.dataclass(slots=True)
class FakeUv:
    """A fake ``uv`` program and the files it uses to coordinate a fixture."""

    executable: pth.Path
    event: Fifo
    release: Fifo
    log: pth.Path
    counter: pth.Path

    @classmethod
    def create(cls, directory: pth.Path) -> FakeUv:
        """Create the fake program and its coordination files."""
        bin_directory = directory / "bin"
        bin_directory.mkdir(parents=True)
        executable = bin_directory / "uv"
        executable.write_text(_FAKE_UV_SCRIPT, encoding="utf-8")
        executable.chmod(0o755)
        return cls(
            executable=executable,
            event=Fifo(directory / "uv-event.fifo"),
            release=Fifo(directory / "uv-release.fifo"),
            log=directory / "uv.log",
            counter=directory / "uv-count",
        )

    def environment(
        self,
        *,
        block_first: bool = False,
        status: int = 0,
        block_match: str = "",
    ) -> dict[str, str]:
        """Return the environment entries the fake program reads."""
        return {
            "FAKE_UV_EVENT": str(self.event.path),
            "FAKE_UV_RELEASE": str(self.release.path),
            "FAKE_UV_LOG": str(self.log),
            "FAKE_UV_COUNTER": str(self.counter),
            "FAKE_UV_BLOCK_FIRST": "1" if block_first else "0",
            "FAKE_UV_BLOCK_MATCH": block_match,
            "FAKE_UV_STATUS": str(status),
        }

    def invocations(self) -> list[list[str]]:
        """Return the argv of every fake-uv invocation so far."""
        if not self.log.exists():
            return []
        return [
            typ.cast("list[str]", json.loads(line))
            for line in self.log.read_text(encoding="utf-8").splitlines()
        ]


def make_guard_worktree(directory: pth.Path) -> pth.Path:
    """Create a minimal worktree the launcher accepts.

    Parameters
    ----------
    directory : pathlib.Path
        Directory that will contain the worktree.

    Returns
    -------
    pathlib.Path
        A directory containing an empty ``pyproject.toml``.
    """
    root = directory / "worktree"
    root.mkdir(parents=True)
    (root / "pyproject.toml").write_text("", encoding="utf-8")
    return root


def make_worktree(directory: pth.Path) -> pth.Path:
    """Create a disposable worktree with the real Makefile and guard.

    Parameters
    ----------
    directory : pathlib.Path
        Temporary directory that will contain the worktree.

    Returns
    -------
    pathlib.Path
        The worktree root, containing ``pyproject.toml``, ``Makefile``, the
        guard, and an empty ``rust`` directory for ``make clean``.
    """
    root = directory / "worktree"
    root.mkdir()
    (root / "pyproject.toml").write_text("", encoding="utf-8")
    (root / "rust").mkdir()
    shutil.copy2(repo_root() / "Makefile", root / "Makefile")
    scripts = root / "scripts"
    scripts.mkdir()
    for relative in (
        "environment_lock.py",
        "environment_lock_backend.py",
        "environment_lock_execution.py",
        "environment_lock_holder.py",
        "environment_lock_marker.py",
        "environment_lock_policy.py",
        "environment_lock_request.py",
        "environment_lock_supervise.py",
        "environment_lock_win32.py",
        "environment_lock_windows.py",
    ):
        shutil.copy2(repo_root() / "scripts" / relative, scripts / relative)
    # The Makefile reads these two files while parsing. Copying them keeps the
    # disposable parse free of "No such file" noise that is unrelated to the
    # lock contract.
    for relative in ("tools/mold/VERSION", "tools/dev-fast/config.toml"):
        source = repo_root() / relative
        destination = root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
    return root
