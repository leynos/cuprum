"""Drive the worktree environment guard and its concurrent contenders.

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
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed argv.
import sys
import time
import typing as typ

from tests.helpers.docs import repo_root

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

__all__ = (
    "FakeUv",
    "Fifo",
    "GuardOptions",
    "MakeOptions",
    "base_environment",
    "make_worktree",
    "run_guard",
    "spawn_guard",
    "start_make",
    "wait_process",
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
if count == 0 and os.environ.get("FAKE_UV_BLOCK_FIRST") == "1":
    event = os.open(os.environ["FAKE_UV_EVENT"], os.O_WRONLY)
    os.write(event, b"started\\n")
    release = os.open(os.environ["FAKE_UV_RELEASE"], os.O_RDONLY)
    os.read(release, 1)
status = int(os.environ.get("FAKE_UV_STATUS", "0")) if count == 0 else 0
raise SystemExit(status)
'''


@dc.dataclass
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
        self, *, block_first: bool = False, status: int = 0
    ) -> dict[str, str]:
        """Return the environment entries the fake program reads."""
        return {
            "FAKE_UV_EVENT": str(self.event.path),
            "FAKE_UV_RELEASE": str(self.release.path),
            "FAKE_UV_LOG": str(self.log),
            "FAKE_UV_COUNTER": str(self.counter),
            "FAKE_UV_BLOCK_FIRST": "1" if block_first else "0",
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
    shutil.copy2(repo_root() / GUARD_SCRIPT, scripts / "environment_lock.py")
    # The Makefile reads these two files while parsing. Copying them keeps the
    # disposable parse free of "No such file" noise that is unrelated to the
    # lock contract.
    for relative in ("tools/mold/VERSION", "tools/dev-fast/config.toml"):
        source = repo_root() / relative
        destination = root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
    return root


@dc.dataclass(frozen=True)
class GuardOptions:
    """Environment and launcher options for one guarded fixture invocation.

    Attributes
    ----------
    env : collections.abc.Mapping of str to str, optional
        Environment for the command; defaults to the scrubbed ambient one.
    lock_file : pathlib.Path, optional
        Explicit lock file for the isolation and reentrancy tests.
    timeout : float, optional
        Lock-wait bound passed to the launcher.
    nonblocking : bool, optional
        Pass ``--try`` so contention is reported rather than waited out.
    start_new_session : bool, optional
        Give the process its own group, as the interruption test needs.
    """

    env: cabc.Mapping[str, str] | None = None
    lock_file: pth.Path | None = None
    timeout: float | None = None
    nonblocking: bool = False
    start_new_session: bool = False


@dc.dataclass(frozen=True)
class MakeOptions:
    """The fake uv and environment one direct Make invocation uses.

    Attributes
    ----------
    fake_uv : FakeUv
        The controlled uv double the Makefile must resolve.
    env : collections.abc.Mapping of str to str
        Environment for the Make process and its recipes.
    start_new_session : bool, optional
        Give Make its own process group for the interruption test.
    """

    fake_uv: FakeUv
    env: cabc.Mapping[str, str]
    start_new_session: bool = True


_DEFAULT_GUARD_OPTIONS = GuardOptions()


def _guard_argv(
    root: pth.Path,
    command: cabc.Sequence[str],
    options: GuardOptions,
) -> list[str]:
    """Build the launcher argv for one fixture invocation."""
    argv = [sys.executable, str(repo_root() / GUARD_SCRIPT), "--worktree", str(root)]
    if options.lock_file is not None:
        argv.extend(["--lock-file", str(options.lock_file)])
    if options.timeout is not None:
        argv.extend(["--timeout", str(options.timeout)])
    if options.nonblocking:
        argv.append("--try")
    argv.append("--")
    argv.extend(command)
    return argv


def run_guard(
    root: pth.Path,
    command: cabc.Sequence[str],
    *,
    options: GuardOptions = _DEFAULT_GUARD_OPTIONS,
) -> subprocess.CompletedProcess[str]:
    """Run one guarded command to completion and capture both streams."""
    return subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.
        _guard_argv(root, command, options),
        capture_output=True,
        check=False,
        env=dict(base_environment() if options.env is None else options.env),
        text=True,
        timeout=60,
    )


def spawn_guard(
    root: pth.Path,
    command: cabc.Sequence[str],
    *,
    options: GuardOptions = _DEFAULT_GUARD_OPTIONS,
) -> subprocess.Popen[bytes]:
    """Start one guarded command with pipes for both streams."""
    return subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.
        _guard_argv(root, command, options),
        env=dict(base_environment() if options.env is None else options.env),
        stderr=subprocess.PIPE,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=options.start_new_session,
    )


def _make_argv(
    root: pth.Path,
    targets: cabc.Sequence[str],
    options: MakeOptions,
) -> list[str]:
    """Build the direct Make argv for the disposable worktree."""
    make = shutil.which("make")
    if make is None:
        message = "the Make-level contract requires GNU Make"
        raise AssertionError(message)
    executable = options.fake_uv.executable
    path = f"{executable.parent}{os.pathsep}{os.environ.get('PATH', '')}"
    return [
        make,
        "-C",
        str(root),
        *targets,
        f"UV_GUARD_PYTHON={sys.executable}",
        f"UV={executable}",
        f"LOCAL_TOOL_PATH={path}",
        "CARGO=true",
    ]


def start_make(
    root: pth.Path,
    targets: cabc.Sequence[str],
    *,
    options: MakeOptions,
) -> subprocess.Popen[bytes]:
    """Start one direct Make invocation in the disposable worktree."""
    return subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.
        _make_argv(root, targets, options),
        env=dict(options.env),
        stderr=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=options.start_new_session,
    )


def wait_process(
    process: subprocess.Popen[bytes],
    *,
    timeout: float = 30.0,
) -> tuple[int, str, str]:
    """Wait for a fixture process, returning its status and both streams.

    Parameters
    ----------
    process : subprocess.Popen
        A process started by this module.
    timeout : float, optional
        Upper bound used only to turn a hang into a named failure.

    Returns
    -------
    tuple of (int, str, str)
        The exit status, standard output, and standard error.

    Raises
    ------
    AssertionError
        If the process does not finish within the bound; its output is
        included in the diagnostic.
    """
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        stdout, stderr = process.communicate()
        message = (
            f"fixture process did not finish within {timeout:g}s; "
            f"stdout={stdout.decode(errors='replace')!r} "
            f"stderr={stderr.decode(errors='replace')!r}"
        )
        raise AssertionError(message) from None
    return (
        process.returncode,
        stdout.decode(errors="replace"),
        stderr.decode(errors="replace"),
    )
