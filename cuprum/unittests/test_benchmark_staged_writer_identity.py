"""Regression tests for staged payload writer identity verification."""

from __future__ import annotations

import os
import typing as typ

import pytest

import benchmarks._artefact_archive as artefact_module
from benchmarks._artefact_archive import extract_artefact_archive
from cuprum.unittests._artefact_archive_support import (
    archive_limits,
    zip_bytes,
)
from cuprum.unittests._benchmark_publication_test_support import ANCHORED_ONLY

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

    from benchmarks._archive_publication import StagedOutput
    from benchmarks._archive_state import _PublishRecord


@ANCHORED_ONLY
def test_staged_replacement_after_write_is_rejected(
    tmp_path: pth.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A path replaced after staging cannot be recorded as the writer's file."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    destination = output_dir / "a.json"
    destination.write_bytes(b"old")
    real_record = artefact_module.record_staged_signatures
    retained_descriptor: list[int] = []

    def replace_before_record(
        outputs: cabc.Sequence[StagedOutput],
        *,
        payload_fd: int,
        record: _PublishRecord,
    ) -> None:
        """Replace the payload name while keeping its original inode alive."""
        output = outputs[0]
        payload_name = output.payload_parts[-1]
        original_fd = os.open(payload_name, os.O_RDONLY, dir_fd=payload_fd)
        retained_descriptor.append(original_fd)
        os.unlink(payload_name, dir_fd=payload_fd)
        replacement_fd = os.open(
            payload_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
            dir_fd=payload_fd,
        )
        try:
            os.write(replacement_fd, b"foreign staged payload")
        finally:
            os.close(replacement_fd)
        real_record(outputs, payload_fd=payload_fd, record=record)

    monkeypatch.setattr(
        artefact_module,
        "record_staged_signatures",
        replace_before_record,
    )
    try:
        with pytest.raises(ValueError, match="staged payload changed after writing"):
            extract_artefact_archive(
                archive_bytes=zip_bytes({"a.json": b"new"}),
                output_dir=output_dir,
                limits=archive_limits(),
            )
    finally:
        for descriptor in retained_descriptor:
            os.close(descriptor)

    assert destination.read_bytes() == b"old", (
        "a staged-path substitution must fail before publication"
    )
