"""Preserving EOF expiry retains a settled consumer's own failure."""

from __future__ import annotations

import asyncio
import types
import typing as typ
from unittest import mock

import pytest

from cuprum import _subprocess_stream_reconcile as reconciliation
from cuprum._stream_drain import _decode_consumer_drains
from cuprum._subprocess_wait import _drain_context
from cuprum._subprocess_wait_types import (
    _CollectionContext,
    _CollectionExpiredError,
    _CollectionExpiry,
)
from cuprum.capture_policy import FullCapture
from cuprum.unittests._stream_contract_support import _owned_tasks

if typ.TYPE_CHECKING:
    from cuprum._stream_drain_finish import _CapturedDrain
    from cuprum._subprocess_stream_reconcile import _Reconcile
    from cuprum._subprocess_wait_types import _DrainPair


def _consumer_error(kind: str) -> BaseException:
    """Build a distinct failure whose identity can be checked after settlement."""
    match kind:
        case "decode":
            return UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid byte")
        case "timeout":
            return TimeoutError("consumer deadline")
        case "runtime":
            return RuntimeError("consumer failed")
        case _:
            return asyncio.CancelledError()


@pytest.mark.parametrize("kind", ["decode", "timeout", "runtime", "cancelled"])
@pytest.mark.parametrize("preserve", [False, True])
def test_expiry_preserves_consumer_error_and_run_timeout_precedence(
    kind: str, preserve: bool
) -> None:
    """Only a preserving expiry yields to a consumer's non-cancellation error."""

    async def drive() -> None:
        """Reconcile a consumer that settles after the wait round."""
        failure = _consumer_error(kind)
        gate = asyncio.Event()

        async def consume() -> _CapturedDrain:
            """Fail once the reconciliation join begins."""
            await gate.wait()
            raise failure

        consumer = asyncio.create_task(consume())
        sink = types.SimpleNamespace(cleanup=mock.AsyncMock())
        ctx = _CollectionContext(
            process=mock.Mock(),
            execution=types.SimpleNamespace(
                capture_stdout=FullCapture(),
                capture_stderr=None,
                capture_bytes=False,
                observation=types.SimpleNamespace(
                    monotonic_clock=asyncio.get_running_loop().time
                ),
            ),
            tasks=_owned_tasks((consumer, None), captures=(sink, None)),
            pid=None,
        )

        async def settle(
            context: _CollectionContext, _reconcile: _Reconcile
        ) -> _DrainPair:
            """Decode through the production drain after the late failure."""
            # The consumer fails after the wait round captured its completion
            # set. The production decode step maps its exception to empty text.
            assert not consumer.done(), "precondition requires a late consumer outcome"
            gate.set()
            results = await asyncio.gather(
                consumer, asyncio.sleep(0), return_exceptions=True
            )
            return _decode_consumer_drains(
                results,
                context=_drain_context(
                    context.execution, context.tasks, None, preserve=True
                ),
            )

        request = reconciliation._CollectionTimeout(
            _CollectionExpiredError(preserve=preserve),
            _CollectionExpiry(preserve=preserve),
            reconciliation._ReconcilePolicy(settle),
        )
        timeout = RuntimeError("run deadline must win")
        with mock.patch.object(
            reconciliation, "_raise_stream_timeout", side_effect=timeout
        ):
            if preserve and kind == "cancelled":
                drains = await reconciliation._reconcile_collection_timeout(
                    ctx, mock.AsyncMock(), request
                )
                payload = drains[0].payload
                assert isinstance(payload, str), "expected captured text"
                assert not payload, "cancelled capture retains its empty fallback"
            else:
                expected = failure if preserve else timeout
                with pytest.raises(type(expected)) as caught:
                    await reconciliation._reconcile_collection_timeout(
                        ctx, mock.AsyncMock(), request
                    )
                assert caught.value is expected, (
                    "expiry must preserve exception identity and precedence"
                )
                sink.cleanup.assert_awaited_once()

    asyncio.run(drive())
