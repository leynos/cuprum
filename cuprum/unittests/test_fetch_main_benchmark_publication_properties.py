"""Property tests for the publication ownership decision.

`_classify_ownership` is the one pure decision that stands between a failed
publication and overwriting a file another writer now owns. These properties
generalize the named example table in
`test_fetch_main_benchmark_publication_rollback.py`: whatever the signature
values, rollback may restore only a destination it still owns.
"""

from __future__ import annotations

import pathlib as pth
import tempfile

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from benchmarks._archive_cleanup import missing_directories
from benchmarks._archive_manifests import existing_backups
from benchmarks._archive_naming import random_sibling_name
from benchmarks._archive_ownership import _classify_ownership
from benchmarks._archive_state import _FileSignature, _signature_of
from benchmarks._artefact_member_staging import _require_single_component

# Signatures from a small integer pool so generated cases collide often
# enough to exercise the equality branches rather than always differing.
_signature = st.builds(
    _FileSignature,
    inode=st.integers(min_value=0, max_value=3),
    size=st.integers(min_value=0, max_value=3),
    mtime_ns=st.integers(min_value=0, max_value=3),
    mode=st.sampled_from([0o600, 0o640, 0o644]),
)
_optional_signature = st.none() | _signature


@settings(max_examples=200)
@given(
    current=_optional_signature,
    published=_optional_signature,
    previous=_optional_signature,
    has_backup=st.booleans(),
)
def test_owned_is_equivalent_to_matching_the_published_signature(
    current: _FileSignature | None,
    published: _FileSignature | None,
    previous: _FileSignature | None,
    *,
    has_backup: bool,
) -> None:
    """`owned` means, and only means, that the published file is still there."""
    outcome = _classify_ownership(
        current,
        published,
        previous,
        has_backup=has_backup,
    )

    assert (outcome == "owned") == (current == published), (
        "ownership must track the published signature exactly; "
        f"current={current!r}, published={published!r}, "
        f"previous={previous!r}, has_backup={has_backup} gave {outcome!r}"
    )


@settings(max_examples=200)
@given(
    current=_optional_signature,
    published=_optional_signature,
    previous=_optional_signature,
    has_backup=st.booleans(),
)
def test_a_changed_signature_never_classifies_as_owned(
    current: _FileSignature | None,
    published: _FileSignature | None,
    previous: _FileSignature | None,
    *,
    has_backup: bool,
) -> None:
    """A destination whose signature moved is never restored as this run's."""
    outcome = _classify_ownership(
        current,
        published,
        previous,
        has_backup=has_backup,
    )

    if current == published:
        return
    assert outcome != "owned", (
        "a destination that no longer matches the published signature must "
        f"not be restored; got {outcome!r} for current={current!r}, "
        f"published={published!r}, previous={previous!r}"
    )


@settings(max_examples=200)
@given(
    current=_optional_signature,
    published=_optional_signature,
    previous=_optional_signature,
)
def test_foreign_requires_a_backup_and_absences_without_one(
    current: _FileSignature | None,
    published: _FileSignature | None,
    previous: _FileSignature | None,
) -> None:
    """Without an owned signature, a backup distinguishes foreign from absent."""
    with_backup = _classify_ownership(
        current,
        published,
        previous,
        has_backup=True,
    )
    without_backup = _classify_ownership(
        current,
        published,
        previous,
        has_backup=False,
    )

    if current in {published, previous}:
        assert with_backup == without_backup, (
            "the backup must not change an owned or unchanged classification; "
            f"current={current!r}, published={published!r}, previous={previous!r}"
        )
    else:
        assert (with_backup, without_backup) == ("foreign", "absent"), (
            "an unexplained destination is foreign when a backup is retained "
            f"and absent otherwise; got {with_backup!r}/{without_backup!r}"
        )


_BACKUP_STATUSES = (
    "regular-matching",
    "regular-other",
    "symlink",
    "directory",
    "missing",
)


def _symlinks_supported() -> bool:
    """Probe once whether this host can create a symbolic link."""
    with tempfile.TemporaryDirectory() as tmp:
        target = pth.Path(tmp) / "target"
        target.write_bytes(b"")
        link = pth.Path(tmp) / "link"
        try:
            link.symlink_to(target)
        except OSError:
            return False
    return True


_SUPPORTED_BACKUP_STATUSES = tuple(
    status
    for status in _BACKUP_STATUSES
    if status != "symlink" or _symlinks_supported()
)


@st.composite
def _backup_cases(draw: st.DrawFn) -> tuple[list[str], bool]:
    """Generate backup entry states and whether recorded identities are used."""
    count = draw(st.integers(min_value=0, max_value=4))
    statuses = [draw(st.sampled_from(_SUPPORTED_BACKUP_STATUSES)) for _ in range(count)]
    return statuses, draw(st.booleans())


def _create_backup(
    backup: pth.Path,
    status: str,
    *,
    signatures: dict[pth.Path, _FileSignature],
    destination: pth.Path,
) -> None:
    """Create one backup with *status* below the temporary directory."""
    if status == "missing":
        return
    if status == "directory":
        backup.mkdir()
        return
    if status == "symlink":
        target = backup.with_name(f"{backup.name}.target")
        target.write_bytes(b"target")
        backup.symlink_to(target)
        return
    backup.write_bytes(b"backup")
    signature = _signature_of(backup.lstat())
    if status == "regular-other":
        signature = _FileSignature(
            signature.inode + 1,
            signature.size,
            signature.mtime_ns,
            signature.mode,
        )
    signatures[destination] = signature


def _build_backup_case(
    root: pth.Path,
    statuses: list[str],
) -> tuple[dict[pth.Path, pth.Path], dict[pth.Path, _FileSignature]]:
    """Create the generated backup entries and return their mapping."""
    mapping: dict[pth.Path, pth.Path] = {}
    signatures: dict[pth.Path, _FileSignature] = {}
    for index, status in enumerate(statuses):
        destination = root / f"d{index}.json"
        backup = root / f"b{index}.backup"
        mapping[destination] = backup
        _create_backup(
            backup,
            status,
            signatures=signatures,
            destination=destination,
        )
    return mapping, signatures


def _expected_backup_partition(
    mapping: dict[pth.Path, pth.Path],
    statuses: list[str],
    *,
    use_signatures: bool,
) -> tuple[set[pth.Path], set[pth.Path]]:
    """Return the destinations expected present and uninspectable."""
    present: set[pth.Path] = set()
    uninspectable: set[pth.Path] = set()
    for destination, status in zip(mapping, statuses, strict=True):
        match status:
            case "regular-matching":
                present.add(destination)
            case "regular-other" if use_signatures:
                uninspectable.add(destination)
            case "regular-other":
                present.add(destination)
            case "symlink" | "directory":
                uninspectable.add(destination)
            case "missing":
                pass
    return present, uninspectable


def _assert_backup_partition(statuses: list[str], *, use_signatures: bool) -> None:
    """Assert inspected and uninspectable backups partition the input."""
    with tempfile.TemporaryDirectory() as tmp:
        mapping, signatures = _build_backup_case(pth.Path(tmp), statuses)
        present, uninspectable = existing_backups(
            mapping,
            signatures=signatures if use_signatures else None,
        )
        present_set = set(present)
        uninspectable_set = set(uninspectable)
        assert present_set.isdisjoint(uninspectable_set), (
            "a backup cannot be both confirmed present and uninspectable"
        )
        assert present_set | uninspectable_set <= set(mapping), (
            "only inspected inputs may be reported"
        )
        missing = {
            destination
            for destination, status in zip(mapping, statuses, strict=True)
            if status == "missing"
        }
        assert present_set | uninspectable_set | missing == set(mapping), (
            "present, uninspectable, and confirmed-missing must partition input"
        )
        expected_present, expected_uninspectable = _expected_backup_partition(
            mapping,
            statuses,
            use_signatures=use_signatures,
        )
        assert present_set == expected_present, (
            f"unexpected present backups for statuses {statuses!r}"
        )
        assert present == {
            destination: mapping[destination] for destination in expected_present
        }, f"each present destination must map to its own backup: {present!r}"
        assert uninspectable_set == expected_uninspectable, (
            f"unexpected uninspectable backups for statuses {statuses!r}"
        )


@settings(max_examples=40, deadline=None)
@given(case=_backup_cases())
def test_existing_backups_partitions_each_destination(
    case: tuple[list[str], bool],
) -> None:
    """Inspected and uninspectable backups partition all present entries."""
    statuses, use_signatures = case
    _assert_backup_partition(statuses, use_signatures=use_signatures)


@settings(max_examples=40, deadline=None)
@given(
    depth=st.integers(min_value=1, max_value=4),
    created=st.integers(min_value=0, max_value=4),
)
def test_missing_directories_reports_absent_paths_under_root(
    depth: int,
    created: int,
) -> None:
    """Reported directories lie under the root and do not exist."""
    created = min(created, depth)
    names = ("alpha", "beta", "gamma", "delta")
    with tempfile.TemporaryDirectory() as tmp:
        output_root = (pth.Path(tmp) / "output").resolve()
        output_root.mkdir()
        parts = names[:depth]
        for index in range(created):
            output_root.joinpath(*parts[: index + 1]).mkdir()
        target = output_root.joinpath(*parts)

        missing = missing_directories(target, output_root=output_root)

        for path in missing:
            assert path.is_relative_to(output_root), (
                f"{path} must lie under {output_root}"
            )
            assert not path.exists(), f"{path} must not exist"
        expected = {
            output_root.joinpath(*parts[:index])
            for index in range(created + 1, depth + 1)
        }
        assert missing == expected, (
            f"depth={depth}, created={created} should report {expected!r}, "
            f"got {missing!r}"
        )


@settings(max_examples=100, deadline=None)
@given(value=st.text(max_size=8))
def test_require_single_component_accepts_only_single_components(
    value: str,
) -> None:
    """Only non-empty, non-dot names without a slash are accepted."""
    is_component = value not in {"", ".", ".."} and "/" not in value
    if is_component:
        _require_single_component(value, source="token_factory")
    else:
        with pytest.raises(ValueError, match="non-component basename"):
            _require_single_component(value, source="token_factory")


@pytest.mark.parametrize("token", ["", ".", "..", "folder/name"])
def test_sibling_name_rejects_non_component_tokens(token: str) -> None:
    """Generated sibling names cannot inject a path component."""
    with pytest.raises(ValueError, match="non-component suffix"):
        random_sibling_name(".backup", token_factory=lambda _size: token)
