"""Doubles for substituting the native pipeline pump entry point.

The pipeline dispatcher receives its resolved pipeline backend explicitly, so
tests that exercise dispatch failure and settlement paths can build a fake
backend here and pass it in their dispatch plan.
"""

from __future__ import annotations

import typing as typ

from cuprum._pipeline_pump_entry import (
    PipelinePumpAvailability,
    PipelinePumpBackend,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def pipeline_pump_backend(
    pump: cabc.Callable[[int, int], int | None],
) -> PipelinePumpBackend:
    """Return an available backend backed by an int-returning ``pump``.

    These doubles predate the pipeline entry point and report only a byte
    count, so the close verdict is supplied here as ``False``: a scenario that
    needs a close builds its own closing pump instead.

    Parameters
    ----------
    pump : collections.abc.Callable[[int, int], int | None]
        Double reporting the bytes written.

    Returns
    -------
    PipelinePumpBackend
        An ``AVAILABLE`` backend whose pump reports the double's byte count
        with a clean-transfer verdict.
    """

    def pipeline_pump(
        reader_fd: int,
        writer_fd: int,
        *,
        buffer_size: int | None = None,
    ) -> tuple[int, bool]:
        """Report the double's byte count with a clean-transfer verdict."""
        del buffer_size
        written = pump(reader_fd, writer_fd)
        return (0 if written is None else written), False

    return PipelinePumpBackend(
        PipelinePumpAvailability.AVAILABLE,
        pump=pipeline_pump,
    )
