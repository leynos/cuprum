"""The apply-time identity guard protects substituted payload permissions."""

from __future__ import annotations

import os
import stat
import typing as typ
from contextlib import ExitStack

import pytest

import benchmarks._archive_commit as commit
from benchmarks._artefact_archive import extract_artefact_archive
from cuprum.unittests._artefact_archive_support import archive_limits, zip_bytes
from cuprum.unittests._benchmark_publication_test_support import ANCHORED_ONLY

if typ.TYPE_CHECKING:
    import pathlib as pth

    from benchmarks._archive_publication import StagedOutput
    from benchmarks._archive_state import _FileSignature

_FOREIGN_MODE = 0o604


def _substitute_before_mode(
    monkeypatch: pytest.MonkeyPatch,
    resources: ExitStack,
) -> list[int]:
    """Install the replacement before mode application and retain its descriptor."""
    real_apply = commit._apply_staged_mode
    replacements: list[int] = []

    def substitute(
        output: StagedOutput,
        *,
        payload_fd: int,
        previous: _FileSignature | None,
        expected_identity: tuple[int, int],
    ) -> _FileSignature:
        """Substitute the second payload immediately before the apply-time check."""
        if output.destination.name == "b.json":
            name = output.payload_parts[-1]
            os.unlink(name, dir_fd=payload_fd)
            descriptor = os.open(
                name,
                os.O_CREAT | os.O_EXCL | os.O_RDWR,
                _FOREIGN_MODE,
                dir_fd=payload_fd,
            )
            resources.callback(os.close, descriptor)
            os.write(descriptor, b"foreign")
            os.fchmod(descriptor, _FOREIGN_MODE)
            replacements.append(descriptor)
        return real_apply(
            output,
            payload_fd=payload_fd,
            previous=previous,
            expected_identity=expected_identity,
        )

    monkeypatch.setattr(commit, "_apply_staged_mode", substitute)
    return replacements


@ANCHORED_ONLY
def test_apply_guard_rejects_replaced_payload_without_changing_its_mode(
    tmp_path: pth.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An install-time rejection alone cannot prevent chmod on a foreign inode."""
    output = tmp_path / "output"
    output.mkdir()
    for name in ("a.json", "b.json"):
        destination = output / name
        destination.write_bytes(b"old")
        destination.chmod(0o600)
    with ExitStack() as resources:
        replacements = _substitute_before_mode(monkeypatch, resources)
        with pytest.raises(
            ValueError, match="staged payload changed before publication"
        ):
            extract_artefact_archive(
                archive_bytes=zip_bytes({"a.json": b"new-a", "b.json": b"new-b"}),
                output_dir=output,
                limits=archive_limits(),
            )
        assert len(replacements) == 1, "the second staged inode must be substituted"
        assert stat.S_IMODE(os.fstat(replacements[0]).st_mode) == _FOREIGN_MODE, (
            "the apply guard must reject before chmod touches the foreign inode"
        )
        assert os.pread(replacements[0], 7, 0) == b"foreign", (
            "the foreign staged contents must remain unchanged"
        )
    for name in ("a.json", "b.json"):
        assert (output / name).read_bytes() == b"old", (
            f"{name} must retain or recover its original content"
        )
