"""Controlled-parent-stdin scenarios for the standalone-command default.

The question these scenarios answer cannot be asked from inside the test
runner: the fixture's own stdin is whatever the runner was given, and the
regression only appears when the parent's stdin is an *open pipe whose writer
stays alive*. A child that inherited that pipe reads nothing and never sees
end-of-file, so it waits until its deadline — which is exactly what a real
adopter saw.

So each scenario runs in its own interpreter, replaces its own descriptor 0
with a pipe it deliberately holds open, and only then runs a Cuprum command.
The command's child therefore inherits *that* pipe if the old default is in
force, and reads from ``/dev/null`` if the new one is.

The child reports what it read into a file rather than onto its own stdout, so
the observation does not depend on capture or echo: those settings are part of
what must *not* change the default, and a scenario that could only read the
result through them would be blind to exactly those rows.

The ``run_sync`` route covers the default, ``stdin=None``, explicit
inheritance, and the capture/echo matrix. The other standalone entry points
share the same resolved plan and are exercised in
:mod:`tests.helpers.stdin_entrypoint_scenarios`.

Each scenario is bounded: the command carries an inner deadline and the
supervisor carries an independent outer one, so a regression fails rather than
hangs. The scenario reports through its exit status and standard output.
"""

from __future__ import annotations

import contextlib
import os
import sys
import tempfile
import typing as typ
from pathlib import Path
from unittest import mock

from cuprum import RunOutputOptions, StdioTarget, TimeoutExpired
from tests.helpers.live_byte_support import PYTHON, require
from tests.helpers.parent_stdin_pipe import (
    INHERITED_PAYLOAD,
    ParentStdinPipe,
    ReleaseSoon,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum.sh import SafeCmd

__all__ = ["main", "run_once"]

#: The inner deadline every scenario hands the command. A child that inherits
#: the held-open pipe cannot finish inside it, so expiry is the regression's
#: own signal rather than the supervisor's.
INNER_DEADLINE_S = 5.0

#: The scenario interpreter is invoked as ``<module> <scenario-name>``, so a
#: dispatch with any other argument count is a caller error.
_EXPECTED_ARGV = 2

#: ``repr`` of the empty payload, which is what a child that reads zero bytes
#: records.
EMPTY_REPR = repr("")


def _reader_source() -> str:
    """Build a child that records what it reads from stdin, as ``repr``.

    The payload goes to the file named by the child's first argument, so the
    observation is readable whatever the run's capture and echo settings are.
    ``read()`` is to end-of-file, which is the call that waits for ever when the
    child has inherited an open pipe.

    Returns
    -------
    str
        Source for the recording child, ready to pass after ``-c``.
    """
    return (
        "import pathlib, sys; "
        "pathlib.Path(sys.argv[1]).write_text(repr(sys.stdin.buffer.read().decode()),"
        " encoding='utf-8')"
    )


def command(record: Path) -> SafeCmd:
    """Build the recording child command for one record file."""
    return PYTHON("-c", _reader_source(), str(record))


_OMITTED = object()


def run_once(
    record: Path,
    *,
    output: RunOutputOptions | None = None,
    label: str = "default",
    stdin: object = _OMITTED,
) -> None:
    """Run the recording child once, naming the run if it blocks.

    *stdin* defaults to a sentinel so a caller can pass ``stdin=None``
    explicitly and have it reach the run, which is a different call form from
    omitting the argument even though both resolve to the same plan.

    Raises
    ------
    RuntimeError
        If the run exceeds its own deadline, which means the child read a
        stream that was never closed.
    """
    deadline_note = (
        f"the {label} run did not finish inside {INNER_DEADLINE_S}s; the child "
        "never reached end-of-file, so it read a stream that was never closed"
    )
    kwargs: dict[str, typ.Any] = {"timeout": INNER_DEADLINE_S}
    if output is not None:
        kwargs["output"] = output
    if stdin is not _OMITTED:
        kwargs["stdin"] = stdin
    try:
        command(record).run_sync(**kwargs)
    except TimeoutExpired as exc:
        raise RuntimeError(deadline_note) from exc


class TempDir:
    """A temporary directory scoped to one scenario, removed on exit."""

    def __enter__(self) -> Path:
        """Create the directory."""
        self._held = tempfile.TemporaryDirectory(prefix="cuprum-stdin-")
        return Path(self._held.name)

    def __exit__(self, *_exc: object) -> None:
        """Remove the directory and everything in it."""
        self._held.cleanup()


def record_path(directory: Path, name: str) -> Path:
    """Return the file a scenario's child records its read into."""
    return directory / f"{name}.stdin"


def read_record(path: Path) -> str:
    """Return the child's recorded ``repr``, refusing an unreported read."""
    require(path.is_file(), f"the child wrote no report to {path}")
    return path.read_text(encoding="utf-8")


def _default_reads_eof_from_a_held_open_pipe() -> None:
    """Assert the default run reads zero bytes while the pipe stays open."""
    with ParentStdinPipe(), TempDir() as directory:
        record = record_path(directory, "default")
        run_once(record)
        observed = read_record(record)
    require(
        observed == EMPTY_REPR,
        f"a default run must read zero bytes, but the child read {observed}",
    )


def _explicit_none_reads_eof() -> None:
    """Assert ``stdin=None`` behaves exactly as omission does."""
    with ParentStdinPipe(), TempDir() as directory:
        record = record_path(directory, "none")
        run_once(record, label="stdin=None", stdin=None)
        observed = read_record(record)
    require(
        observed == EMPTY_REPR,
        f"stdin=None must read zero bytes, but the child read {observed}",
    )


def _explicit_inheritance_delivers_parent_bytes() -> None:
    """``StdioTarget.inherit()`` hands the child the parent's own bytes."""
    with ParentStdinPipe(preload=INHERITED_PAYLOAD) as pipe, TempDir() as directory:
        record = record_path(directory, "inherit")
        output = RunOutputOptions(stdin=StdioTarget.inherit())
        with ReleaseSoon(pipe):
            run_once(record, output=output, label="inherit")
        observed = read_record(record)
    expected = repr(INHERITED_PAYLOAD.decode())
    require(
        observed == expected,
        f"an inherited stdin must deliver {expected}, but the child read {observed}",
    )


def _default_does_not_consume_the_inherited_payload() -> None:
    """Assert a default run leaves the parent's bytes for an inherited run.

    The order is load-bearing: the default run goes first, the writer is then
    released, and the inherited run must still see the whole payload. If the
    default had consumed it, the second run would see less than the full
    payload.
    """
    with (
        ParentStdinPipe(preload=INHERITED_PAYLOAD) as pipe,
        TempDir() as directory,
    ):
        default_record = record_path(directory, "default")
        inherit_record = record_path(directory, "inherit")
        run_once(default_record)
        pipe.release()
        output = RunOutputOptions(stdin=StdioTarget.inherit())
        run_once(inherit_record, output=output, label="inherit")
        default_observed = read_record(default_record)
        inherit_observed = read_record(inherit_record)
    require(
        default_observed == EMPTY_REPR,
        f"the default run must consume nothing, but the child read {default_observed}",
    )
    expected = repr(INHERITED_PAYLOAD.decode())
    require(
        inherit_observed == expected,
        f"the inherited run must still see {expected}, but the child read "
        f"{inherit_observed}",
    )


def _output_settings_cannot_change_the_default() -> None:
    """Capture and echo combinations all read zero bytes."""
    outputs = (
        RunOutputOptions(capture=True, echo=True),
        RunOutputOptions(capture=False, echo=False),
        RunOutputOptions(capture=False, echo=True),
        RunOutputOptions(capture=True, echo=False),
    )
    with ParentStdinPipe(), TempDir() as directory:
        for index, output in enumerate(outputs):
            record = record_path(directory, f"settings-{index}")
            run_once(record, output=output)
            observed = read_record(record)
            require(
                observed == EMPTY_REPR,
                f"capture={output.capture} echo={output.echo} must read zero "
                f"bytes, but the child read {observed}",
            )


SCENARIOS: dict[str, cabc.Callable[[], None]] = {
    "default_reads_eof": _default_reads_eof_from_a_held_open_pipe,
    "explicit_none_reads_eof": _explicit_none_reads_eof,
    "explicit_inheritance": _explicit_inheritance_delivers_parent_bytes,
    "default_consumes_nothing": _default_does_not_consume_the_inherited_payload,
    "output_settings": _output_settings_cannot_change_the_default,
}

#: The environment variable that selects the asyncio spawn route. It matches
#: the name the live-byte scenarios already use, so one supervisor convention
#: covers both suites. When it equals ``fallback`` the scenario forces
#: ``create_subprocess_exec``; otherwise the ``wait4`` route runs when the host
#: provides it.
_WAIT_ROUTE_ENV = "CUPRUM_LIVE_SCENARIO_WAIT_ROUTE"
_FALLBACK_ROUTE = "fallback"


def main(argv: list[str], scenarios: dict[str, cabc.Callable[[], None]]) -> int:
    """Dispatch one scenario by name, on the route the environment selects."""
    if len(argv) != _EXPECTED_ARGV or argv[1] not in scenarios:
        print(f"usage: {argv[0]} <{'|'.join(sorted(scenarios))}>", file=sys.stderr)
        return 2
    name = argv[1]
    from cuprum import _wait4_spawn

    with contextlib.ExitStack() as stack:
        if os.environ.get(_WAIT_ROUTE_ENV) == _FALLBACK_ROUTE:
            # The dispatch reads this at call time, so patching it selects the
            # asyncio fallback for this scenario alone, without replacing the
            # branch under test.
            stack.enter_context(
                mock.patch.object(
                    _wait4_spawn,
                    "wait4_resource_measurement_available",
                    return_value=False,
                )
            )
        scenarios[name]()
        # Report the route in force, so the caller can assert the arm it asked
        # for rather than reading a label the scenario never took.
        route = (
            "wait4"
            if _wait4_spawn.wait4_resource_measurement_available()
            else "asyncio"
        )
    print(f"SCENARIO-OK:{name} route={route}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv, SCENARIOS))
