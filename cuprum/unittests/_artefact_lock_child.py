"""Child-process roles used by the benchmark artefact lock tests.

The lock guarantees are properties of real operating-system locks: POSIX
``flock`` and Windows byte-range locks coordinate separate processes, and both
platforms release a lock when its owning process exits. A child process is
therefore the only honest witness for contention, release, and termination.

Each role is a small protocol program. Milestone lines go to a shared progress
file so the parent can prove cross-process ordering, and handshake lines go to
standard output so the parent can proceed without sleeping. Commands arrive on
standard input. The parent-side harness is
:mod:`cuprum.unittests._artefact_lock_support`.
"""

from __future__ import annotations

import argparse
import os
import pathlib as pth
import sys
import threading
import typing as typ

from benchmarks._artefact_archive import extract_artefact_archive
from benchmarks._artefact_lock import LOCK_FILENAME, output_directory_lock

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def _record(progress: pth.Path, line: str) -> None:
    """Append *line* to the shared progress log and flush it to disk."""
    with progress.open("a", encoding="utf-8") as stream:
        stream.write(f"{line}\n")
        stream.flush()
        os.fsync(stream.fileno())


def _announce(line: str) -> None:
    """Write one handshake line to standard output."""
    print(line, flush=True)


def _read_command() -> str:
    """Read one command line, failing when the parent closes the stream."""
    line = sys.stdin.readline()
    if not line:
        msg = "parent closed the command stream"
        raise SystemExit(msg)
    return line.strip()


def _payload_names(output_dir: pth.Path) -> list[str]:
    """Return the published entries, excluding the lock file and staging."""
    return sorted(
        path.name
        for path in output_dir.iterdir()
        if path.name != LOCK_FILENAME and not path.name.startswith(".artefact-")
    )


def _run_probe(args: argparse.Namespace) -> None:
    """Attempt one acquisition and report the milestones."""
    _record(args.progress, "probe-attempting")
    _announce("probe-attempting")
    with output_directory_lock(args.output_dir):
        _record(args.progress, "probe-acquired")
        _announce("probe-acquired")
    _record(args.progress, "probe-released")
    _announce("probe-released")


def _run_acquire_exit(args: argparse.Namespace) -> None:
    """Acquire and release once, then exit normally."""
    with output_directory_lock(args.output_dir):
        _record(args.progress, "child-acquired")
        _announce("child-acquired")
    _record(args.progress, "child-released")
    _announce("child-released")


def _run_raise_in_lock(args: argparse.Namespace) -> None:
    """Fail while holding the lock, exercising exception cleanup."""
    with output_directory_lock(args.output_dir):
        _record(args.progress, "child-locked")
        _announce("child-locked")
        msg = "deliberate child failure while holding the lock"
        raise RuntimeError(msg)


def _run_holder(args: argparse.Namespace) -> None:
    """Hold the lock until the parent forcibly terminates the child."""
    with output_directory_lock(args.output_dir):
        _record(args.progress, "holder-locked")
        _announce("holder-locked")
        threading.Event().wait()


def _run_extract(args: argparse.Namespace) -> None:
    """Run one real extraction after announcing the attempt."""
    _record(args.progress, "extract-attempting")
    _announce("extract-attempting")
    extract_artefact_archive(
        archive_bytes=args.archive.read_bytes(),
        output_dir=args.output_dir,
    )
    _record(args.progress, "extract-done")
    _announce("extract-done")


def _run_publish_owner(args: argparse.Namespace) -> None:
    """Publish two files around a parent-controlled check and resume."""
    with output_directory_lock(args.output_dir):
        _record(args.progress, "owner-locked")
        (args.output_dir / args.first).write_text(
            f"owner:{args.first}",
            encoding="utf-8",
        )
        _record(args.progress, "owner-moved-first")
        _announce("owner-moved-first")
        if _read_command() != "check":
            msg = "expected the check command"
            raise SystemExit(msg)
        expected = [args.first]
        ok = _payload_names(args.output_dir) == expected
        _record(args.progress, "owner-check-ok" if ok else "owner-check-failed")
        _announce("check-ok" if ok else "check-failed")
        if not ok:
            raise SystemExit(3)
        if _read_command() != "resume":
            msg = "expected the resume command"
            raise SystemExit(msg)
        (args.output_dir / args.second).write_text(
            f"owner:{args.second}",
            encoding="utf-8",
        )
        _record(args.progress, "owner-moved-second")
        _announce("owner-moved-second")
    _record(args.progress, "owner-released")
    _announce("owner-released")


def _run_publish_contender(args: argparse.Namespace) -> None:
    """Publish a complete replacement set once the lock is acquired."""
    _record(args.progress, "contender-attempting")
    _announce("contender-attempting")
    with output_directory_lock(args.output_dir):
        _record(args.progress, "contender-acquired")
        _announce("contender-acquired")
        for name in (args.first, args.second):
            (args.output_dir / name).write_text(f"contender:{name}", encoding="utf-8")
        _record(args.progress, "contender-published")
        _announce("contender-published")
    _record(args.progress, "contender-released")
    _announce("contender-released")


_ROLES: dict[str, cabc.Callable[[argparse.Namespace], None]] = {
    "probe": _run_probe,
    "acquire-exit": _run_acquire_exit,
    "raise-in-lock": _run_raise_in_lock,
    "holder": _run_holder,
    "extract": _run_extract,
    "publish-owner": _run_publish_owner,
    "publish-contender": _run_publish_contender,
}


def _parse_args(argv: cabc.Sequence[str]) -> argparse.Namespace:
    """Parse one role invocation."""
    parser = argparse.ArgumentParser(prog="artefact-lock-child")
    parser.add_argument("role", choices=sorted(_ROLES))
    parser.add_argument("output_dir", type=pth.Path)
    parser.add_argument("progress", type=pth.Path)
    parser.add_argument("--archive", type=pth.Path)
    parser.add_argument("--first")
    parser.add_argument("--second")
    return parser.parse_args(argv)


def main(argv: cabc.Sequence[str] | None = None) -> int:
    """Run the selected child role."""
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    _ROLES[args.role](args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
