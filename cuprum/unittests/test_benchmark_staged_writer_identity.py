"""Regression tests for staged payload writer identity verification."""

from __future__ import annotations

import errno
import os
import typing as typ

import pytest

import benchmarks._artefact_archive as artefact_module
import benchmarks._artefact_staging as staging_lifecycle
import benchmarks._artefact_staging_create as staging_create
from benchmarks._archive_leaf import open_payload_file
from benchmarks._archive_recovery import RollbackIncompleteError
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


def _assert_single_pin_closed(pins: list[int]) -> None:
    """Check that the transaction acquired one pin and released it on exit."""
    assert len(pins) == 1, "the first staged file must have been pinned"
    with pytest.raises(OSError, match="Bad file descriptor") as caught:
        os.fstat(pins[0])
    assert caught.value.errno == errno.EBADF, "the writer pin must close on exit"


@ANCHORED_ONLY
def test_staged_replacement_after_unlink_is_rejected_and_pin_closes(
    tmp_path: pth.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The writer pin prevents inode reuse after a staged name is unlinked."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    destination = output_dir / "a.json"
    destination.write_bytes(b"old")
    real_record = artefact_module.record_staged_signatures
    real_pin_writer = staging_create.StagingArea.pin_writer
    retained_pins: list[int] = []
    pinned_areas: list[staging_create.StagingArea] = []

    def track_pin(area: staging_create.StagingArea, descriptor: int) -> None:
        """Remember the transaction-owned pin for cleanup verification."""
        real_pin_writer(area, descriptor)
        pinned_areas.append(area)
        retained_pins.append(area.writer_pins[-1])

    def replace_before_record(
        outputs: cabc.Sequence[StagedOutput],
        *,
        payload_fd: int,
        record: _PublishRecord,
    ) -> None:
        """Unlink the original name and install a replacement with no extra fd."""
        output = outputs[0]
        payload_name = output.payload_parts[-1]
        area = pinned_areas[0]
        original = os.fstat(area.writer_pins[0])
        os.unlink(payload_name, dir_fd=payload_fd)
        still_pinned = os.fstat(area.writer_pins[0])
        assert still_pinned.st_nlink == 0, (
            "the original inode must stay alive only through the transaction pin"
        )
        assert (still_pinned.st_dev, still_pinned.st_ino) == (output.staged_identity), (
            "the pin must retain the writer's recorded inode"
        )
        replacement_fd = os.open(
            payload_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
            dir_fd=payload_fd,
        )
        try:
            os.write(replacement_fd, b"foreign staged payload")
            replacement = os.fstat(replacement_fd)
        finally:
            os.close(replacement_fd)
        assert (replacement.st_dev, replacement.st_ino) != (
            original.st_dev,
            original.st_ino,
        ), "the live pin must prevent the filesystem reusing the original inode"
        real_record(outputs, payload_fd=payload_fd, record=record)

    monkeypatch.setattr(staging_create.StagingArea, "pin_writer", track_pin)
    monkeypatch.setattr(
        artefact_module,
        "record_staged_signatures",
        replace_before_record,
    )
    with pytest.raises(ValueError, match="staged payload changed after writing"):
        extract_artefact_archive(
            archive_bytes=zip_bytes({"a.json": b"new"}),
            output_dir=output_dir,
            limits=archive_limits(),
        )

    assert destination.read_bytes() == b"old", (
        "a staged-path substitution must fail before publication"
    )
    _assert_single_pin_closed(retained_pins)


@ANCHORED_ONLY
def test_staged_writer_pin_closes_after_success(
    tmp_path: pth.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Successful publication closes its writer pin with the staging area."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    real_pin_writer = staging_create.StagingArea.pin_writer
    retained_pins: list[int] = []

    def track_pin(area: staging_create.StagingArea, descriptor: int) -> None:
        """Capture the pin created for the staged member."""
        real_pin_writer(area, descriptor)
        retained_pins.append(area.writer_pins[-1])

    monkeypatch.setattr(staging_create.StagingArea, "pin_writer", track_pin)
    extract_artefact_archive(
        archive_bytes=zip_bytes({"a.json": b"published"}),
        output_dir=output_dir,
        limits=archive_limits(),
    )

    assert (output_dir / "a.json").read_bytes() == b"published", (
        "publication must complete while the staged inode is pinned"
    )
    _assert_single_pin_closed(retained_pins)


@ANCHORED_ONLY
def test_writer_pin_resource_failure_closes_earlier_pins(
    tmp_path: pth.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed later pin aborts staging and closes every earlier pin."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    destination = output_dir / "a.json"
    destination.write_bytes(b"old")
    real_pin_writer = staging_create.StagingArea.pin_writer
    retained_pins: list[int] = []

    def fail_second_pin(area: staging_create.StagingArea, descriptor: int) -> None:
        """Simulate descriptor exhaustion after the first member was staged."""
        if retained_pins:
            raise OSError(errno.EMFILE, "writer pin resource limit")
        real_pin_writer(area, descriptor)
        retained_pins.append(area.writer_pins[-1])

    monkeypatch.setattr(staging_create.StagingArea, "pin_writer", fail_second_pin)
    with pytest.raises(OSError, match="writer pin resource limit") as caught:
        extract_artefact_archive(
            archive_bytes=zip_bytes({"a.json": b"new", "b.json": b"second"}),
            output_dir=output_dir,
            limits=archive_limits(),
        )

    assert caught.value.errno == errno.EMFILE, "resource exhaustion must propagate"
    assert destination.read_bytes() == b"old", (
        "staging failure must precede publication"
    )
    _assert_single_pin_closed(retained_pins)


def _raise_incomplete_with_pinned_payload(
    output_dir: pth.Path,
    root_fd: int,
    pinned_descriptors: list[int],
    staging_paths: list[pth.Path],
) -> None:
    """Raise incomplete rollback after staging and pinning one payload."""
    with staging_lifecycle.staging_area(
        root_fd,
        token_factory=lambda _length: "retained",
    ) as area:
        staging_path = output_dir / area.name
        staging_paths.append(staging_path)
        writer_fd = open_payload_file(area.payload_fd, "member", mode=0o600)
        area.owned.append("member")
        os.write(writer_fd, b"unresolved staged bytes")
        area.pin_writer(writer_fd)
        pinned_descriptors.append(area.writer_pins[-1])
        os.close(writer_fd)
        raise RollbackIncompleteError(
            staging_path,
            unresolved=(output_dir / "member.json",),
            failures=(OSError("restore failed"),),
        )


@ANCHORED_ONLY
def test_retained_staging_closes_writer_pin_after_incomplete_rollback(
    tmp_path: pth.Path,
) -> None:
    """Retained recovery files do not keep transaction writer pins open."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    root_fd = os.open(output_dir, os.O_RDONLY | os.O_DIRECTORY)
    pinned_descriptors: list[int] = []
    staging_paths: list[pth.Path] = []
    try:
        with pytest.raises(RollbackIncompleteError):
            _raise_incomplete_with_pinned_payload(
                output_dir,
                root_fd,
                pinned_descriptors,
                staging_paths,
            )
    finally:
        os.close(root_fd)

    assert len(staging_paths) == 1, "the incomplete rollback must create staging"
    staging_path = staging_paths[0]
    assert staging_path.is_dir(), "incomplete rollback must retain its staging tree"
    assert (staging_path / "payload" / "member").read_bytes() == (
        b"unresolved staged bytes"
    ), "retained recovery staging must preserve the unresolved payload"
    _assert_single_pin_closed(pinned_descriptors)
