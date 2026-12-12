"""Unit and native-platform tests for the benchmark artefact output lock.

The reservation rules are pure, so their platform aliases are tested on every
host. The Windows lock itself needs a Windows host: the native cases reject
symbolic links at the lock path and retain the persistent lock file, which the
POSIX flock never creates.
"""

from __future__ import annotations

import errno
import sys
import threading
import typing as typ

import pytest

from benchmarks._artefact_lock import (
    LOCK_FILENAME,
    LockReservation,
    output_directory_lock,
    require_lock_path_unclaimed,
)

if typ.TYPE_CHECKING:
    import pathlib as pth


@pytest.fixture
def posix_reservation() -> LockReservation:
    """Return the POSIX reservation for the lock filename."""
    return LockReservation(names=(LOCK_FILENAME,), windows=False)


@pytest.fixture
def windows_reservation() -> LockReservation:
    """Return the Windows reservation for the lock filename."""
    return LockReservation(names=(LOCK_FILENAME,), windows=True)


def test_posix_reservation_claims_only_the_exact_name(
    posix_reservation: LockReservation,
) -> None:
    """POSIX filename equivalence is exact, including case."""
    assert posix_reservation.claims_root(LOCK_FILENAME), (
        "the exact lock filename must be reserved"
    )
    assert not posix_reservation.claims_root(LOCK_FILENAME.upper()), (
        "POSIX must not fold case when reserving the lock name"
    )
    assert not posix_reservation.claims_root("nested"), (
        "an unrelated component must not be reserved"
    )


def test_windows_reservation_claims_case_and_trailing_aliases(
    windows_reservation: LockReservation,
) -> None:
    """Windows aliases that name the lock file are reserved."""
    assert windows_reservation.claims_root(LOCK_FILENAME.upper()), (
        "Windows filenames are case-insensitive"
    )
    assert windows_reservation.claims_root(f"{LOCK_FILENAME}."), (
        "Win32 strips a trailing dot from a filename"
    )
    assert windows_reservation.claims_root(f"{LOCK_FILENAME} "), (
        "Win32 strips a trailing space from a filename"
    )


def test_windows_reservation_claims_alternate_data_streams(
    windows_reservation: LockReservation,
) -> None:
    """An alternate data stream of the lock file is the same entry."""
    assert windows_reservation.claims_root(f"{LOCK_FILENAME}:payload"), (
        "an alternate stream targets the lock file itself"
    )


def test_windows_reservation_claims_the_actual_short_name() -> None:
    """The filesystem's reported 8.3 name is reserved alongside the long name."""
    short_name = "CUPRUM~1.LOC"
    reservation = LockReservation(names=(LOCK_FILENAME, short_name), windows=True)

    assert reservation.claims_root(short_name.lower()), (
        "a short-name alias must resolve to the reserved entry"
    )


def test_windows_reservation_does_not_claim_a_nested_basename(
    windows_reservation: LockReservation,
) -> None:
    """The same basename below a subdirectory is a different entry."""
    assert not windows_reservation.claims_root("nested"), (
        "only the root component is compared with the reserved name"
    )


def test_require_lock_path_unclaimed_rejects_normalized_root_member(
    tmp_path: pth.Path,
    posix_reservation: LockReservation,
) -> None:
    """A member that normalizes to the lock file is rejected."""
    output_root = tmp_path / "output"
    output_root.mkdir()

    with pytest.raises(ValueError, match="reserved artefact lock path"):
        require_lock_path_unclaimed(
            output_root=output_root,
            archive_name=f"sub/../{LOCK_FILENAME}",
            destination=(output_root / LOCK_FILENAME).resolve(),
            reservation=posix_reservation,
        )


def test_require_lock_path_unclaimed_rejects_a_resolved_alias(
    tmp_path: pth.Path,
    posix_reservation: LockReservation,
) -> None:
    """An existing symlink alias of the lock file is rejected."""
    output_root = tmp_path / "output"
    output_root.mkdir()
    alias = output_root / "alias"
    try:
        alias.symlink_to(output_root / LOCK_FILENAME)
    except OSError as exc:
        pytest.skip(f"this host cannot create a symlink: {exc}")

    with pytest.raises(ValueError, match="reserved artefact lock path"):
        require_lock_path_unclaimed(
            output_root=output_root,
            archive_name="alias",
            destination=alias.resolve(),
            reservation=posix_reservation,
        )


def test_require_lock_path_unclaimed_allows_a_nested_basename(
    tmp_path: pth.Path,
    posix_reservation: LockReservation,
) -> None:
    """A lock-shaped basename below a subdirectory remains publishable."""
    output_root = tmp_path / "output"
    nested = output_root / "nested"
    nested.mkdir(parents=True)

    require_lock_path_unclaimed(
        output_root=output_root,
        archive_name=f"nested/{LOCK_FILENAME}",
        destination=nested / LOCK_FILENAME,
        reservation=posix_reservation,
    )


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX filename semantics")
def test_require_lock_path_unclaimed_preserves_posix_backslashes(
    tmp_path: pth.Path,
    posix_reservation: LockReservation,
) -> None:
    """A backslash is an ordinary POSIX filename character."""
    output_root = tmp_path / "output"
    output_root.mkdir()
    member = f"{LOCK_FILENAME}\\report.json"

    require_lock_path_unclaimed(
        output_root=output_root,
        archive_name=member,
        destination=output_root / member,
        reservation=posix_reservation,
    )


def test_require_lock_path_unclaimed_ignores_the_root_record(
    tmp_path: pth.Path,
    posix_reservation: LockReservation,
) -> None:
    """A root directory record does not claim the lock entry."""
    output_root = tmp_path / "output"
    output_root.mkdir()

    require_lock_path_unclaimed(
        output_root=output_root,
        archive_name="./",
        destination=output_root,
        reservation=posix_reservation,
    )


def test_posix_lock_creates_no_output_entry(tmp_path: pth.Path) -> None:
    """The POSIX lock is the directory itself, not a new file."""
    if sys.platform == "win32":  # pragma: no cover - POSIX-only assertion
        pytest.skip("the POSIX lock shape is not used on Windows")
    output_root = tmp_path / "output"
    output_root.mkdir()

    with output_directory_lock(output_root):
        assert not list(output_root.iterdir()), (
            "the POSIX lock must not create an output entry"
        )

    assert not list(output_root.iterdir()), "the POSIX lock must leave no entry behind"


def _assert_lock_reacquired_after(
    tmp_path: pth.Path,
    *,
    fail_inside: bool,
) -> None:
    """Assert that a separate acquisition succeeds after the context exits."""
    output_root = tmp_path / "output"
    output_root.mkdir()
    acquired = threading.Event()

    def reacquire() -> None:
        """Acquire the lock and report success."""
        with output_directory_lock(output_root):
            acquired.set()

    if fail_inside:
        with (
            pytest.raises(RuntimeError, match="deliberate"),
            output_directory_lock(output_root),
        ):
            raise RuntimeError("deliberate")
    else:
        with output_directory_lock(output_root):
            pass
    worker = threading.Thread(target=reacquire, daemon=True)
    worker.start()

    assert acquired.wait(timeout=10), "the lock must be released by the context exit"
    worker.join(timeout=10)
    assert not worker.is_alive(), "the reacquiring worker must leave its lock context"


def test_lock_reacquires_after_normal_release(tmp_path: pth.Path) -> None:
    """A second acquisition succeeds after the first context exits."""
    _assert_lock_reacquired_after(tmp_path, fail_inside=False)


def test_lock_reacquires_after_an_exception(tmp_path: pth.Path) -> None:
    """An exception inside the context still releases the lock."""
    _assert_lock_reacquired_after(tmp_path, fail_inside=True)


def _assert_windows_reparse_rejected(
    tmp_path: pth.Path,
    *,
    dangling: bool,
) -> None:
    """Assert a reparse point at the lock path is rejected untouched."""
    output_root = tmp_path / "output"
    output_root.mkdir()
    target = tmp_path / ("missing.txt" if dangling else "target.txt")
    if not dangling:
        target.write_text("target", encoding="utf-8")
    link = output_root / LOCK_FILENAME
    try:
        link.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"this host cannot create a Windows symlink: {exc}")

    with (
        pytest.raises(
            OSError,
            match="refusing to lock a reparse point",
        ) as excinfo,
        output_directory_lock(output_root),
    ):
        pass

    assert excinfo.value.errno == errno.ELOOP, (
        "a reparse point must be reported as a link loop"
    )
    assert link.is_symlink(), "the rejected symlink must remain in place"
    if dangling:
        assert not target.exists(), "the dangling target must not be created"
    else:
        assert target.read_text(encoding="utf-8") == "target", (
            "the symlink target must not be opened or modified"
        )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows reparse semantics")
def test_windows_lock_rejects_a_live_symlink(tmp_path: pth.Path) -> None:
    """A symbolic link at the lock path is rejected, not followed."""
    _assert_windows_reparse_rejected(tmp_path, dangling=False)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows reparse semantics")
def test_windows_lock_rejects_a_dangling_symlink(tmp_path: pth.Path) -> None:
    """A dangling symbolic link at the lock path is rejected."""
    _assert_windows_reparse_rejected(tmp_path, dangling=True)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows lock file")
def test_windows_lock_file_persists_after_release(tmp_path: pth.Path) -> None:
    """The Windows lock file remains so waiters share one object."""
    output_root = tmp_path / "output"
    output_root.mkdir()
    lock_path = output_root / LOCK_FILENAME

    with output_directory_lock(output_root):
        assert lock_path.exists(), "the lock file must exist while held"

    assert lock_path.exists(), "the lock file must persist after release"
    assert not lock_path.is_symlink(), "the persistent entry must be a normal file"
