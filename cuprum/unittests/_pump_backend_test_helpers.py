"""Pipeline pump backend and adapter doubles for native pump tests."""

from __future__ import annotations

import os
import typing as typ

from cuprum._pipeline_pump_entry import (
    PipelinePumpAvailability,
    PipelinePumpBackend,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def fake_pump_backend(
    pump: cabc.Callable[[int, int], int | tuple[int, bool]],
) -> PipelinePumpBackend:
    """Wrap ``pump`` as an available pipeline backend."""
    return PipelinePumpBackend(
        PipelinePumpAvailability.AVAILABLE,
        pump=pipeline_pump_callable(pump),
    )


def pipeline_pump_callable(
    pump: cabc.Callable[[int, int], int | tuple[int, bool]],
) -> cabc.Callable[[int, int], tuple[int, bool]]:
    """Adapt ``pump`` to the pipeline entry point's summary result."""

    def pipeline(
        reader_fd: int,
        writer_fd: int,
        *,
        buffer_size: int | None = None,
    ) -> tuple[int, bool]:
        """Report the double's result in the pipeline entry point's shape."""
        del buffer_size
        result = pump(reader_fd, writer_fd)
        return result if isinstance(result, tuple) else (result, False)

    return pipeline


def close_writer_and_succeed(reader_fd: int, writer_fd: int) -> tuple[int, bool]:
    """Complete a pump, closing the writer it adopts as the real worker does.

    The native worker borrows its reader and owns its writer: the writer is
    closed before the call returns, while Python keeps the reader and closes it
    after the worker settles. A double that merely returns therefore leaks one
    descriptor per successful hop — invisible in a single call, but unbounded
    across the acts of a stateful test, and it holds a real pipe end open.

    Returns
    -------
    tuple[int, bool]
        The byte count a completing pump reports, which is zero here, and
        whether the transfer ended on a downstream close. A clean transfer
        reports ``False``: the post-close window only exists for a hop that
        stopped short, and claiming a close here would have every clean hop
        settle a reader that is already at end of input.
    """
    del reader_fd
    os.close(writer_fd)
    return 0, False
