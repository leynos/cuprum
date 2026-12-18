"""Regression coverage for the pipeline entry point's live shim lookup."""

from __future__ import annotations

import sys
import types
import typing as typ

from cuprum import _pipeline_pump_entry

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    import pytest


class _FakeShim(types.ModuleType):
    """Stand-in for ``cuprum._streams_rs`` exposing both lookup seams."""

    rust_pump_pipeline_stream: cabc.Callable[[int, int], tuple[int, bool]]

    def _load_native(self) -> object:
        """Return this shim, mirroring the real loader's result for a double."""
        return self


def test_lookup_reads_the_current_shim_after_module_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Substituting ``sys.modules`` after import still reaches the double.

    The entry module resolves ``cuprum._streams_rs`` through the import
    system on each call. Binding it at module import would make a test that
    installs its backend after another module imported the entry point reach
    the real extension instead and fail for the missing pipeline symbol.
    """

    def pipeline(reader_fd: int, writer_fd: int) -> tuple[int, bool]:
        """Return a recognisable verdict so identity can be asserted."""
        del reader_fd, writer_fd
        return 7, True

    fake = _FakeShim("cuprum._streams_rs")
    fake.rust_pump_pipeline_stream = pipeline
    monkeypatch.setitem(sys.modules, "cuprum._streams_rs", fake)

    assert _pipeline_pump_entry.load_pipeline_pump() is pipeline, (
        "the entry point must read the shim installed in sys.modules"
    )
    assert _pipeline_pump_entry.has_pipeline_pump() is True, (
        "the capability probe must see the substituted pipeline entry point"
    )
