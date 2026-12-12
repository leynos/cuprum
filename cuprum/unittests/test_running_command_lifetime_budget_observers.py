"""Observer and published-recipe orderings for the lifetime-budget composition.

The composition must classify a cancellation the start observer requests, a
teardown cancellation without a caller request, and a teardown failure that
follows an interaction cancellation. The users' guide publishes the same
recipe, so its fence is compiled here and exercised directly.
"""

from __future__ import annotations

import ast
import asyncio
import time
import typing as typ

import pytest

from cuprum.sh import ExecutionContext, TimeoutExpired
from cuprum.unittests._lifetime_budget_launch_support import (
    _Launch,
    _run_bounded,
    _start_launch,
)
from cuprum.unittests._lifetime_budget_support import _bounded, _Budget
from cuprum.unittests._running_command_support import (
    _TERMINATED,
    _blocked,
    _handle,
    _StubProcess,
    _StubRunConfig,
)
from cuprum.unittests.test_running_command_lifetime_budget_cancellation import (
    _StubCommand,
)
from tests.behaviour._documentation_examples_support import _parse_examples
from tests.helpers import read_users_guide
from tests.helpers.task_cleanup import (
    assert_owned_cleanup,
    loop_task_exception_recorder,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import types

    from cuprum._process_handle.state import RunningCommand
    from cuprum.sh import SafeCmd


def test_a_teardown_failure_outranks_an_interaction_that_ended_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A teardown failure wins whether the interaction cancelled before or after.

    The kept-ordering case covers an interaction still pending at settlement;
    this is the mirror: the interaction ends as cancelled first, then the
    context exit fails. The same precedence must apply.
    """
    process = _StubProcess()

    async def run_case() -> None:
        """Cancel the interaction, then fail the context exit."""
        with loop_task_exception_recorder() as loop_messages:
            handle = _handle(process, _StubRunConfig(grace=0.1))

            async def interact() -> None:
                """Settle the child, then end as cancelled."""
                await handle.terminate()
                raise asyncio.CancelledError

            async def failing_exit(
                _self: object,
                _exc_type: object,
                _exc: object,
                _traceback: object,
            ) -> None:
                """Fail the context exit without touching the child."""
                await asyncio.sleep(0)
                message = "teardown failed"
                raise RuntimeError(message)

            monkeypatch.setattr(type(handle), "__aexit__", failing_exit)
            with pytest.raises(RuntimeError, match="teardown failed"):
                await _bounded(handle, time.monotonic() + 30.0, interact)
            assert handle.result is not None
            assert_owned_cleanup(loop_messages)

    asyncio.run(run_case())


def _published_bounded() -> cabc.Callable[..., cabc.Awaitable[object]]:
    """Compile the published ``_bounded`` and its join helpers from the guide."""
    examples = dict(_parse_examples("docs/users-guide.md", read_users_guide()))
    module = ast.parse(examples["owned-handle-lifetime-budget"])
    wanted = {
        "_join",
        "_reap",
        "_cancel_pending",
        "_cancellation_count",
        "_bounded",
    }
    selected: list[ast.stmt] = [
        node
        for node in module.body
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef))
        and node.name in wanted
    ]
    namespace: dict[str, typ.Any] = {
        "asyncio": asyncio,
        "time": time,
        "TimeoutExpired": TimeoutExpired,
    }
    exec(  # ruff: ignore[exec-builtin] - compiles the project's own published example
        compile(ast.Module(body=selected, type_ignores=[]), "<users-guide>", "exec"),
        namespace,
    )
    return namespace["_bounded"]


def test_the_published_recipe_keeps_a_teardown_cancellation_as_the_block_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The users' guide recipe does not turn an exit cancellation into a caller one."""
    published_bounded = _published_bounded()
    process = _StubProcess()

    async def run_case() -> None:
        """Fail the interaction, then raise CancelledError from the exit."""
        handle = _handle(process, _StubRunConfig(grace=0.1))

        async def interact() -> None:
            """Settle the child, then fail the interaction."""
            await handle.terminate()
            message = "interaction failed"
            raise ValueError(message)

        async def cancelling_exit(
            _self: object,
            _exc_type: object,
            _exc: object,
            _traceback: object,
        ) -> None:
            """Raise a cancellation without any caller request."""
            await asyncio.sleep(0)
            raise asyncio.CancelledError

        monkeypatch.setattr(type(handle), "__aexit__", cancelling_exit)
        with pytest.raises(ValueError, match="interaction failed"):
            await published_bounded(handle, time.monotonic() + 30.0, interact)

    asyncio.run(run_case())


def _cancel_observer(_handle: RunningCommand) -> None:
    """Cancel this task and leave the cancellation pending."""
    current = asyncio.current_task()
    assert current is not None
    current.cancel("observer cancel")


def _cancel_and_raise_observer(_handle: RunningCommand) -> None:
    """Cancel this task, then raise the observer failure."""
    current = asyncio.current_task()
    assert current is not None
    current.cancel("observer cancel")
    message = "observer failed"
    raise RuntimeError(message)


@pytest.mark.parametrize(
    "observer",
    [
        pytest.param(_cancel_observer, id="cancel-only"),
        pytest.param(_cancel_and_raise_observer, id="cancel-and-raise"),
    ],
)
def test_an_observer_cancellation_survives_the_start(
    observer: cabc.Callable[[RunningCommand], None],
) -> None:
    """A requested cancellation outranks expiry and the observer's own failure."""
    process = _StubProcess()

    async def run_case() -> None:
        """Cancel the caller from the observer, then let the budget expire."""
        with loop_task_exception_recorder() as loop_messages:
            handle = _handle(process)
            launched = asyncio.create_task(
                _run_bounded(
                    _Launch(
                        typ.cast("SafeCmd", _StubCommand(handle)),
                        ExecutionContext(cancel_grace=0.1),
                        observer,
                    ),
                    lambda _handle: _blocked(),
                    budget=_Budget(0.0),
                )
            )
            with pytest.raises(asyncio.CancelledError) as raised:
                await asyncio.wait_for(launched, timeout=2.0)
            assert raised.value.args == ("observer cancel",)
            assert handle.result is not None
            assert_owned_cleanup(loop_messages)

    asyncio.run(run_case())


def test_a_cancellation_during_observer_failure_teardown_is_preserved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller cancellation outranks the observer's earlier failure.

    The observer fails after ``start()``. Its teardown is held open while the
    caller cancels, so the cancellation arrives during the cleanup. The
    teardown must finish, and the caller's cancellation must be the outcome
    rather than the observer error.
    """
    process = _StubProcess()

    async def run_case() -> None:
        """Cancel the composition while the observer-failure teardown waits."""
        with loop_task_exception_recorder() as loop_messages:
            handle = _handle(process, _StubRunConfig(grace=0.1))
            teardown_started = asyncio.Event()
            release = asyncio.Event()
            original_exit = type(handle).__aexit__

            async def blocking_exit(
                self: RunningCommand,
                exc_type: type[BaseException] | None,
                exc: BaseException | None,
                traceback: types.TracebackType | None,
            ) -> None:
                """Hold the teardown open until the test releases it."""
                teardown_started.set()
                await release.wait()
                await original_exit(self, exc_type, exc, traceback)

            monkeypatch.setattr(type(handle), "__aexit__", blocking_exit)

            def observer(_handle: RunningCommand) -> None:
                """Remember nothing, then raise the observer failure."""
                message = "observer failed"
                raise RuntimeError(message)

            launched = asyncio.create_task(
                _start_launch(
                    _Launch(
                        typ.cast("SafeCmd", _StubCommand(handle)),
                        ExecutionContext(cancel_grace=0.1),
                        observer,
                    )
                )
            )
            await teardown_started.wait()
            launched.cancel("caller cancel")
            await asyncio.sleep(0)
            release.set()
            with pytest.raises(asyncio.CancelledError) as raised:
                await asyncio.wait_for(launched, timeout=2.0)
            assert raised.value.args == ("caller cancel",)
            assert handle.result is not None
            assert handle.result.exit_code == _TERMINATED
            assert_owned_cleanup(loop_messages)

    asyncio.run(run_case())


def test_an_awaited_cleanup_failure_survives_the_join() -> None:
    """The join must not cancel a cleanup that is still unwinding.

    The interaction is cancelled once, before the context exit. Its cleanup
    awaits the child's settlement and only then raises. A second cancellation
    at the join would interrupt that await and discard the failure, so the
    cleanup's completion is the witness.
    """
    process = _StubProcess()

    async def run_case() -> None:
        """Cancel an owner whose interaction awaits settlement before failing."""
        with loop_task_exception_recorder() as loop_messages:
            handle = _handle(process, _StubRunConfig(grace=0.1))
            interacting = asyncio.Event()
            cleanup_finished = asyncio.Event()

            async def interact() -> None:
                """Block, then await settlement and fail from the cleanup."""
                interacting.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    await handle.wait()
                    cleanup_finished.set()
                    message = "awaited cleanup failed"
                    raise RuntimeError(message)

            task = asyncio.create_task(
                _bounded(handle, time.monotonic() + 30.0, interact)
            )
            await interacting.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=2.0)
            assert cleanup_finished.is_set(), (
                "the join must not cancel the interaction a second time"
            )
            assert handle.result is not None
            assert handle.result.exit_code == _TERMINATED
            assert_owned_cleanup(loop_messages)

    asyncio.run(run_case())
