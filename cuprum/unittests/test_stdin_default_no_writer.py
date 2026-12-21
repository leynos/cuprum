"""An omitted stdin starts no writer, so no ``stdin`` phase is ever emitted.

The spawn value and pipe-ownership agreement is pinned in
:mod:`cuprum.unittests.test_stdin_plan_contract`. This module asks the one
question that agreement cannot answer on its own: whether a writer task was
actually started. The ``stdin`` event is produced by the payload writer when it
finishes writing, so its presence is a direct witness that a writer ran — while
its absence is a witness that none did, provided a control run with a real
payload does emit one.

That control is the non-vacuity guard. Without it, a build in which the event
was never emitted for any run would satisfy the omission case trivially. The two
cases share one hook and one builder, so the only difference between them is the
stdin source.
"""

from __future__ import annotations

import logging
import os
import typing as typ

import pytest

from cuprum import ScopeConfig, scoped, sh
from cuprum.sh import ExecutionContext, ProcessGroupPolicy, StdinInput
from tests.helpers.catalogue import build_python_catalogue_env

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum.events import ExecEvent
    from cuprum.sh import SafeCmd


def _record(
    command: SafeCmd,
    *,
    stdin: StdinInput | None,
) -> list[ExecEvent]:
    """Run one command under a recording hook and return every event."""
    events: list[ExecEvent] = []

    def hook(event: ExecEvent) -> None:
        """Record one lifecycle event."""
        events.append(event)

    with sh.observe(hook):
        command.run_sync(stdin=stdin)
    return events


def _phases(events: cabc.Iterable[ExecEvent]) -> list[str]:
    """Return every recorded event's phase, in emission order."""
    return [event.phase for event in events]


@pytest.fixture
def echo_command() -> tuple[SafeCmd, frozenset[typ.Any]]:
    """Provide a child that reads stdin and the allowlist it needs."""
    runtime = build_python_catalogue_env()
    return (
        runtime.builder("-c", "import sys; sys.stdin.read()"),
        frozenset([runtime.program]),
    )


def test_omitted_input_emits_no_stdin_phase(
    echo_command: tuple[SafeCmd, frozenset[typ.Any]],
) -> None:
    """A default run never starts the payload writer."""
    command, allowlist = echo_command
    with scoped(ScopeConfig(allowlist=allowlist)):
        events = _record(command, stdin=None)
    assert "stdin" not in _phases(events), (
        "a run with no stdin source must start no writer, so no 'stdin' event "
        f"may be emitted; the run emitted {_phases(events)!r}"
    )


def test_a_payload_still_emits_the_stdin_phase(
    echo_command: tuple[SafeCmd, frozenset[typ.Any]],
) -> None:
    """The control: a real payload does emit ``stdin``, so the check can fail."""
    command, allowlist = echo_command
    with scoped(ScopeConfig(allowlist=allowlist)):
        events = _record(command, stdin=StdinInput(text="payload"))
    assert "stdin" in _phases(events), (
        "the control run must emit a 'stdin' event, or the omission case would "
        f"pass for a build that never emits one; got {_phases(events)!r}"
    )


@pytest.mark.parametrize(
    "policy",
    [
        ProcessGroupPolicy.INHERIT,
        pytest.param(
            ProcessGroupPolicy.OWN_GROUP,
            marks=pytest.mark.skipif(
                os.name != "posix", reason="requires POSIX groups"
            ),
        ),
    ],
)
def test_payload_writer_preserves_structured_debug_fields(
    echo_command: tuple[SafeCmd, frozenset[typ.Any]],
    caplog: pytest.LogCaptureFixture,
    policy: ProcessGroupPolicy,
) -> None:
    """Both writer start records carry the child's PID and actual byte count."""
    command, allowlist = echo_command
    payload = "café".encode()
    with (
        scoped(ScopeConfig(allowlist=allowlist)),
        caplog.at_level(logging.DEBUG, logger="cuprum.stdin"),
    ):
        result = command.run_sync(
            context=ExecutionContext(process_group=policy),
            stdin=StdinInput(data=payload),
        )
    starts = [
        (
            record.getMessage().split()[0],
            vars(record).get("cuprum_pid"),
            vars(record).get("cuprum_stdin_bytes"),
        )
        for record in caplog.records
        if record.name == "cuprum.stdin" and "_start " in record.getMessage()
    ]
    assert starts == [
        ("stdin_writer_task_start", result.pid, len(payload)),
        ("stdin_writer_write_start", result.pid, len(payload)),
    ], f"{policy} lost structured writer diagnostics: {starts!r}"
