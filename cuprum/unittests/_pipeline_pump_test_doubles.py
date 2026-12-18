"""Doubles for substituting the native pipeline pump entry point.

The pipeline dispatcher resolves the pipeline pump through ``cuprum._streams_rs``
and its entry module, so tests that exercise dispatch failure and settlement
paths need one place that installs a compatible double on both seams.
"""

from __future__ import annotations

import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    import pytest


def install_pipeline_pump(
    monkeypatch: pytest.MonkeyPatch,
    pump: cabc.Callable[[int, int], int | None],
) -> None:
    """Replace the pipeline entry point with an int-returning ``pump``.

    These doubles predate the pipeline entry point and report only a byte
    count, so the close verdict is supplied here as ``False``: a scenario that
    needs a close states it with :func:`install_fake_pump` instead. Patching
    only ``rust_pump_stream`` would leave the real pipeline callable in place,
    which is the wheel the test suite may not have built.

    Parameters
    ----------
    monkeypatch : pytest.MonkeyPatch
        Fixture used to substitute the entry point.
    pump : collections.abc.Callable[[int, int], int | None]
        Double reporting the bytes written.
    """
    import cuprum._streams_rs as streams_rs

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

    monkeypatch.setattr(streams_rs, "rust_pump_stream", pump)
    monkeypatch.setattr(streams_rs, "rust_pump_pipeline_stream", pipeline_pump)
    monkeypatch.setattr(streams_rs, "has_pipeline_pump", lambda: True)
