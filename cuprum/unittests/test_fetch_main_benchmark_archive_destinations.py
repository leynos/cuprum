"""Regression tests that refuse non-regular publication destinations.

Publication may only replace a regular file. A directory, FIFO, socket,
symlink, device, or self-referential link planted at a destination is
rejected before any earlier member is replaced.
"""

from __future__ import annotations

import os
import socket
import stat
import typing as typ

import pytest

import benchmarks._archive_commit as commit_module
import benchmarks._archive_fs as archive_fs
import benchmarks._archive_leaf as archive_leaf
import benchmarks._archive_publication as publication
import benchmarks._artefact_archive as artefact_archive
from benchmarks._artefact_archive import extract_artefact_archive
from cuprum.unittests._artefact_archive_support import (
    archive_limits as _limits,
)
from cuprum.unittests._artefact_archive_support import (
    zip_bytes as _zip_bytes,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

pytestmark = pytest.mark.skipif(
    not archive_fs.operations_available(),
    reason="artefact publication requires anchored directory operations",
)
_POSIX_ONLY = pytest.mark.skipif(
    os.name != "posix",
    reason="descriptor anchoring and symlink swaps are POSIX-only",
)
_ANCHORED_ONLY = pytest.mark.skipif(
    not archive_fs.operations_available(),
    reason="anchored directory operations are unavailable",
)

_SPECIAL_FILE_CASES = pytest.mark.parametrize(
    "kind",
    [
        pytest.param(
            "fifo",
            marks=pytest.mark.skipif(
                not hasattr(os, "mkfifo"),
                reason="FIFOs are POSIX-only",
            ),
            id="fifo",
        ),
        pytest.param(
            "socket",
            marks=pytest.mark.skipif(
                not hasattr(socket, "AF_UNIX"),
                reason="UNIX-domain sockets are unavailable",
            ),
            id="socket",
        ),
    ],
)


def _plant_special_file(
    kind: str,
    path: pth.Path,
    *,
    monkeypatch: pytest.MonkeyPatch,
) -> cabc.Callable[[], None]:
    """Create a non-regular destination and return its cleanup.

    A UNIX-domain socket is bound by its bare basename from inside the
    destination directory: the kernel caps an ``AF_UNIX`` path at roughly 104
    bytes, and a temporary directory on some hosts is longer than that.

    Returns
    -------
    collections.abc.Callable[[], None]
        Cleanup that releases the socket, or a no-op for a FIFO.
    """
    if kind == "fifo":
        os.mkfifo(path)
        return lambda: None
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        monkeypatch.chdir(path.parent)
        server.bind(path.name)
    except BaseException:
        # `bind` failed, so this helper never returns the cleanup that would
        # release the socket; release it here instead.
        server.close()
        raise
    return server.close


def _record_opens(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every name opened through ``os.open`` for the rest of the test.

    A destination that is merely left unchanged may still have been opened,
    which is the effect containment exists to prevent, so the assertion needs
    the opened names rather than the surviving contents.

    Returns
    -------
    list[str]
        Names opened after this call, appended in call order.
    """
    opened: list[str] = []
    real_open = os.open

    def recording_open(
        path: str | bytes,
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        """Record the opened name, then delegate to the real ``os.open``."""
        opened.append(os.fsdecode(path))
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", recording_open)
    return opened


def _special_file_predicate(kind: str) -> cabc.Callable[[int], bool]:
    """Return the stat predicate that recognizes *kind*."""
    if kind == "fifo":
        return stat.S_ISFIFO
    return stat.S_ISSOCK


@_SPECIAL_FILE_CASES
def test_extract_rejects_a_non_regular_destination(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
    kind: str,
) -> None:
    """A FIFO or socket planted at a destination is rejected, not replaced."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    destination = output_dir / "baseline.json"
    cleanup = _plant_special_file(kind, destination, monkeypatch=monkeypatch)
    try:
        with pytest.raises(ValueError, match="not a regular file"):
            extract_artefact_archive(
                archive_bytes=_zip_bytes({"baseline.json": b"{}"}),
                output_dir=output_dir,
                limits=_limits(),
            )
    finally:
        cleanup()

    assert _special_file_predicate(kind)(os.lstat(destination).st_mode), (
        f"the {kind} must be preserved rather than replaced or opened"
    )


@_POSIX_ONLY
def test_extract_rejects_a_later_special_file_before_replacing_earlier_files(
    tmp_path: pth.Path,
) -> None:
    """A later non-regular target aborts before any earlier replacement."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    first = output_dir / "first.json"
    first.write_text("keep", encoding="utf-8")
    second = output_dir / "second.json"
    os.mkfifo(second)
    archive_bytes = _zip_bytes({
        "first.json": b'{"new": true}',
        "second.json": b"{}",
    })

    with pytest.raises(ValueError, match="not a regular file"):
        extract_artefact_archive(
            archive_bytes=archive_bytes,
            output_dir=output_dir,
            limits=_limits(),
        )

    assert first.read_text(encoding="utf-8") == "keep", (
        "the preflight must reject the later FIFO before replacing the first file"
    )
    assert stat.S_ISFIFO(os.lstat(second).st_mode), "the FIFO must be preserved"


@_POSIX_ONLY
def test_extract_rejects_a_symlink_loop_destination(tmp_path: pth.Path) -> None:
    """A self-referential symlink is reported as an invalid destination."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    loop = output_dir / "baseline.json"
    loop.symlink_to(loop)

    with pytest.raises(
        ValueError,
        match=r"symlink loop|not a regular file|escapes output directory",
    ):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"baseline.json": b"{}"}),
            output_dir=output_dir,
            limits=_limits(),
        )


def test_extract_rejects_a_symlink_destination(tmp_path: pth.Path) -> None:
    """A symlink planted at a destination is rejected, not followed."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    target = tmp_path / "outside.json"
    target.write_text("keep", encoding="utf-8")
    link = output_dir / "baseline.json"
    link.symlink_to(target)

    with pytest.raises(ValueError, match="not a regular file"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"baseline.json": b"{}"}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert target.read_text(encoding="utf-8") == "keep", (
        "the symlink target must not be replaced through the link"
    )
    assert link.is_symlink(), "the foreign symlink must be preserved"


def test_require_regular_leaf_rejects_device_metadata(
    tmp_path: pth.Path,
) -> None:
    """Character- and block-device metadata is rejected as non-regular."""
    destination = tmp_path / "device-destination"
    for device_mode in (stat.S_IFCHR, stat.S_IFBLK):
        with pytest.raises(ValueError, match="not a regular file"):
            archive_leaf.require_regular_leaf(
                device_mode | 0o600,
                destination=destination,
            )


@_POSIX_ONLY
@_ANCHORED_ONLY
@pytest.mark.parametrize(
    "device_mode", [stat.S_IFCHR, stat.S_IFBLK], ids=["char", "block"]
)
def test_extract_rejects_device_destination_before_replacing_earlier_files(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
    device_mode: int,
) -> None:
    """A device-typed later destination aborts before the earlier file changes."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    first = output_dir / "first.json"
    first.write_text("keep", encoding="utf-8")
    second = output_dir / "second.json"
    second.write_text("existing", encoding="utf-8")
    real_leaf_mode = publication.leaf_mode

    def device_leaf_mode(parent_fd: int, name: str) -> int | None:
        """Report the second destination as a device to the no-follow check."""
        mode = real_leaf_mode(parent_fd, name)
        if mode is None or name != "second.json":
            return mode
        return device_mode | 0o600

    opened = _record_opens(monkeypatch)
    reached: list[str] = []
    real_commit = artefact_archive.commit_outputs

    def recording_commit(
        outputs: cabc.Sequence[publication.StagedOutput],
        *,
        publication: commit_module.Publication,
    ) -> None:
        """Record that publication was reached, then delegate to the real one."""
        reached.append("publish")
        real_commit(outputs, publication=publication)

    monkeypatch.setattr(publication, "leaf_mode", device_leaf_mode)
    monkeypatch.setattr(
        artefact_archive,
        "commit_outputs",
        recording_commit,
    )

    with pytest.raises(ValueError, match="not a regular file"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({
                "first.json": b'{"new": true}',
                "second.json": b"{}",
            }),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert first.read_text(encoding="utf-8") == "keep", (
        "the preflight must reject the device destination before replacing "
        "the first file"
    )
    assert second.read_text(encoding="utf-8") == "existing", (
        "the device-typed destination itself must not be replaced"
    )
    assert reached, (
        "the device must be rejected by the publication preflight, which the "
        "test must actually reach"
    )
    assert "second.json" not in opened, (
        "the device destination must be rejected without ever being opened: "
        "opening it is what would block on, or write through, the device"
    )
