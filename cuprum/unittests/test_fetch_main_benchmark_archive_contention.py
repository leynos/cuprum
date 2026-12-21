"""Cross-process contention, release, and integration tests for the lock.

Every case drives real child processes. The positive path uses handshake
signals only: a child announces the attempt, the owner releases, the child
announces acquisition. The negative control watches a bounded window for a
milestone that a working lock forbids, so a no-op lock fails the case instead
of passing on an idle directory.
"""

from __future__ import annotations

import dataclasses as dc
import sys
import typing as typ

import pytest

import benchmarks._archive_fs as archive_fs
from benchmarks._artefact_lock import output_directory_lock
from cuprum.unittests._artefact_archive_support import zip_bytes
from cuprum.unittests._artefact_lock_support import (
    ChildRunner,
    assert_no_progress,
    assert_progress_order,
    payload_names,
    record_progress,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth


@dc.dataclass(frozen=True, slots=True)
class _LockCase:
    """One output root and its shared progress log."""

    output_root: pth.Path
    progress: pth.Path


@dc.dataclass(frozen=True, slots=True)
class _Contender:
    """The roots a contender exercises and the log it reports to."""

    held_root: pth.Path
    contender_root: pth.Path
    progress: pth.Path


@pytest.fixture
def lock_case(tmp_path: pth.Path) -> _LockCase:
    """Create an output root and progress log for one case."""
    output_root = tmp_path / "output"
    output_root.mkdir()
    return _LockCase(output_root=output_root, progress=tmp_path / "progress.log")


def _assert_probe_succeeds(
    children: ChildRunner,
    *,
    output_root: pth.Path,
    progress: pth.Path,
) -> None:
    """Assert a fresh probe acquires and releases the lock."""
    contender = children.start("probe", output_root, progress)
    contender.expect("probe-attempting")
    contender.expect("probe-acquired")
    contender.expect("probe-released")
    contender.wait()


def _assert_blocked_until_release(
    children: ChildRunner,
    *,
    contender: _Contender,
    env: cabc.Mapping[str, str] | None = None,
) -> None:
    """Assert a contender waits for the owner's release, then acquires."""
    with output_directory_lock(contender.held_root):
        child = children.start(
            "probe",
            contender.contender_root,
            contender.progress,
            env=env,
        )
        child.expect("probe-attempting")
        assert_no_progress(child, "probe-acquired")
        record_progress(contender.progress, "owner-before-release")
    child.expect("probe-acquired")
    child.expect("probe-released")
    child.wait()
    assert_progress_order(
        contender.progress,
        ["probe-attempting", "owner-before-release", "probe-acquired"],
    )


@pytest.mark.parametrize(
    "path_kind",
    ["canonical", "equivalent"],
    ids=["canonical", "equivalent"],
)
@pytest.mark.timeout(60)
def test_contender_blocks_until_the_owner_releases(
    lock_case: _LockCase,
    path_kind: str,
) -> None:
    """A contender cannot acquire while another process holds the lock."""
    contender_root = lock_case.output_root
    if path_kind == "equivalent":
        contender_root = lock_case.output_root / ".." / lock_case.output_root.name

    with ChildRunner() as children:
        _assert_blocked_until_release(
            children,
            contender=_Contender(
                held_root=lock_case.output_root,
                contender_root=contender_root,
                progress=lock_case.progress,
            ),
        )


@pytest.mark.parametrize(
    "trigger",
    ["normal-exit", "exception", "termination"],
    ids=["normal-exit", "exception", "termination"],
)
@pytest.mark.timeout(60)
def test_owner_end_releases_the_lock(lock_case: _LockCase, trigger: str) -> None:
    """Every way an owner stops holding the lock leaves it acquirable."""
    with ChildRunner() as children:
        if trigger == "normal-exit":
            owner = children.start(
                "acquire-exit",
                lock_case.output_root,
                lock_case.progress,
            )
            owner.expect("child-acquired")
            owner.expect("child-released")
            owner.wait()
        elif trigger == "exception":
            owner = children.start(
                "raise-in-lock",
                lock_case.output_root,
                lock_case.progress,
            )
            owner.expect("child-locked")
            status = owner.wait()
            assert status != 0, "the failing child must exit non-zero"
        else:
            owner = children.start(
                "holder",
                lock_case.output_root,
                lock_case.progress,
            )
            owner.expect("holder-locked")
            owner.process.kill()
            owner.wait()
        _assert_probe_succeeds(
            children,
            output_root=lock_case.output_root,
            progress=lock_case.progress,
        )


@pytest.mark.timeout(60)
def test_independent_directories_do_not_contend(tmp_path: pth.Path) -> None:
    """Holding one output root does not block an unrelated root."""
    held_root = tmp_path / "held"
    other_root = tmp_path / "other"
    held_root.mkdir()
    other_root.mkdir()
    progress = tmp_path / "progress.log"

    with ChildRunner() as children, output_directory_lock(held_root):
        _assert_probe_succeeds(
            children,
            output_root=other_root,
            progress=progress,
        )


@pytest.mark.timeout(60)
@pytest.mark.skipif(
    not archive_fs.operations_available(),
    reason="the real extraction needs anchored directory operations",
)
def test_extraction_publishes_only_after_release(tmp_path: pth.Path) -> None:
    """A real extraction writes nothing until the held output lock is free."""
    output_root = tmp_path / "output"
    output_root.mkdir()
    archive = tmp_path / "artefact.zip"
    archive.write_bytes(zip_bytes({"main-plan.json": b'{"dry_run": true}'}))
    progress = tmp_path / "progress.log"

    with ChildRunner() as children:
        with output_directory_lock(output_root):
            extractor = children.start(
                "extract",
                output_root,
                progress,
                "--archive",
                archive,
            )
            extractor.expect("extract-attempting")
            assert_no_progress(extractor, "extract-done")
            assert payload_names(output_root) == [], (
                "extraction must not publish while the lock is held"
            )
        extractor.expect("extract-done")
        extractor.wait()

    assert payload_names(output_root) == ["main-plan.json"], (
        "the released extraction must publish its complete output"
    )


@pytest.mark.timeout(60)
def test_publication_moves_are_serialized(lock_case: _LockCase) -> None:
    """An owner paused between moves blocks a contender's publication."""
    output_root = lock_case.output_root
    progress = lock_case.progress

    with ChildRunner() as children:
        owner = children.start(
            "publish-owner",
            output_root,
            progress,
            "--first",
            "first.json",
            "--second",
            "second.json",
        )
        owner.expect("owner-moved-first")
        contender = children.start(
            "publish-contender",
            output_root,
            progress,
            "--first",
            "first.json",
            "--second",
            "second.json",
        )
        contender.expect("contender-attempting")
        assert_no_progress(contender, "contender-acquired")
        owner.send("check")
        owner.expect("check-ok")
        owner.send("resume")
        owner.expect("owner-moved-second")
        owner.expect("owner-released")
        owner.wait()
        contender.expect("contender-acquired")
        contender.expect("contender-published")
        contender.expect("contender-released")
        contender.wait()

    assert (output_root / "first.json").read_text(encoding="utf-8") == (
        "contender:first.json"
    ), "the waiting contender must publish its complete replacement set"
    assert (output_root / "second.json").read_text(encoding="utf-8") == (
        "contender:second.json"
    ), "the contender must publish every file, not an interleaved subset"
    assert_progress_order(
        progress,
        [
            "owner-locked",
            "owner-moved-first",
            "contender-attempting",
            "owner-check-ok",
            "owner-moved-second",
            "contender-acquired",
            "contender-published",
        ],
    )


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="Windows temp-directory independence",
)
@pytest.mark.timeout(60)
def test_windows_contention_ignores_child_temp_directories(
    tmp_path: pth.Path,
    lock_case: _LockCase,
) -> None:
    """Different TEMP and TMP values do not move the Windows lock path."""
    temp_dir = tmp_path / "child-temp"
    other_temp = tmp_path / "other-temp"
    temp_dir.mkdir()
    other_temp.mkdir()

    with ChildRunner() as children:
        _assert_blocked_until_release(
            children,
            contender=_Contender(
                held_root=lock_case.output_root,
                contender_root=lock_case.output_root,
                progress=lock_case.progress,
            ),
            env={"TEMP": str(temp_dir), "TMP": str(other_temp)},
        )
