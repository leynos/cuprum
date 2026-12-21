"""Exercise a single publication rename without transaction bookkeeping."""

from __future__ import annotations

import typing as typ

from benchmarks._archive_fs import identity
from benchmarks._archive_publication import PublicationTarget, Publisher, StagedOutput
from benchmarks._archive_state import _PublishRecord, _signature_of
from cuprum.unittests._benchmark_publication_hooks import patch_install, real_install
from cuprum.unittests._benchmark_publication_test_support import (
    ANCHORED_ONLY,
    parent_descriptor,
)

if typ.TYPE_CHECKING:
    import pathlib as pth

    import pytest


@ANCHORED_ONLY
def test_replace_without_install_callback_only_moves_the_staged_file(
    tmp_path: pth.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A standalone replacement reads expectations and retires one payload."""
    root = tmp_path.resolve()
    source = root / "payload" / "member"
    source.parent.mkdir()
    source.write_bytes(b"new")
    staged = source.stat()
    destination = root / "result.json"
    destination.write_bytes(b"old")
    expected = _signature_of(destination.stat())
    record = _PublishRecord(expected={destination: expected})
    output = StagedOutput(destination, (source.name,), (staged.st_dev, staged.st_ino))
    retired: list[str] = []
    installed = patch_install(monkeypatch, real_install)

    with (
        parent_descriptor(root) as output_fd,
        parent_descriptor(source.parent) as payload_fd,
    ):
        publisher = Publisher(
            target=PublicationTarget(root, output_fd, payload_fd),
            expected_root=identity(output_fd),
            on_retired=retired.append,
            expected=record.expected,
        )
        publisher.preflight([output])
        publisher.replace(output)

    assert installed == [destination.name], "exactly one rename must succeed"
    assert retired == [source.name], "the renamed staging entry must be retired once"
    assert not source.exists(), "the original staging name must be gone"
    assert destination.read_bytes() == b"new", "the payload must replace the old bytes"
    assert _signature_of(destination.stat()) == _signature_of(staged), (
        "the destination must be the staged inode with its original metadata"
    )
    assert record == _PublishRecord(expected={destination: expected}), (
        "replacement without a commit callback must leave transaction state untouched"
    )
