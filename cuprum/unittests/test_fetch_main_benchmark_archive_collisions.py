"""Regression tests for ambiguous benchmark artefact member layouts.

Two records that name the same destination, differ only by case, or disagree
about whether a path is a file or a directory must be rejected before any
member is staged. The case-insensitive policy is lexical, so it applies on
every filesystem rather than only on a volume that folds case.
"""

from __future__ import annotations

import typing as typ

import pytest

import benchmarks._archive_fs as archive_fs
from benchmarks._artefact_archive import extract_artefact_archive
from cuprum.unittests._artefact_archive_support import (
    archive_limits as _limits,
)
from cuprum.unittests._artefact_archive_support import (
    assert_lexically_rejected,
    ordered_zip_bytes,
    zip_with_raw_name,
)
from cuprum.unittests._artefact_archive_support import zip_bytes as _zip_bytes

if typ.TYPE_CHECKING:
    import pathlib as pth

# These cases assert the lexical rejection, which the public extractor only
# reaches after it accepts the host's anchored directory operations. The
# fail-closed regression for an unsupported host lives in
# `test_fetch_main_benchmark_archive_root_creation`.
_ANCHORED = pytest.mark.skipif(
    not archive_fs.operations_available(),
    reason="artefact extraction requires anchored directory operations",
)
pytestmark = _ANCHORED


def _duplicate_name_archive() -> bytes:
    """Return an archive holding two records with the same name."""
    return ordered_zip_bytes([
        ("dup.json", b"one"),
        ("dup.json", b"two"),
    ])


def test_extract_rejects_duplicate_member_names(tmp_path: pth.Path) -> None:
    """Two records naming the same file are rejected during planning."""
    assert_lexically_rejected(
        tmp_path,
        _duplicate_name_archive(),
        match="collides with an earlier member.*duplicate member name",
    )


def test_extract_rejects_case_colliding_member_names(tmp_path: pth.Path) -> None:
    """Members differing only by case collide on a case-insensitive volume."""
    assert_lexically_rejected(
        tmp_path,
        _zip_bytes({"Baseline.json": b"one", "baseline.json": b"two"}),
        match="collides with an earlier member.*case-insensitive collision",
    )


@pytest.mark.parametrize(
    "members",
    [
        pytest.param(
            (("baseline.json", b"one"), ("baseline.json.", b"two")),
            id="trailing-dot",
        ),
        pytest.param(
            (("baseline.json", b"one"), ("baseline.json ", b"two")),
            id="trailing-space",
        ),
        pytest.param((("C:baseline.json", b"one"),), id="drive-relative"),
        pytest.param((("stream:name.json", b"one"),), id="alternate-data-stream"),
    ],
)
def test_extract_rejects_windows_equivalent_member_names(
    tmp_path: pth.Path,
    members: tuple[tuple[str, bytes], ...],
) -> None:
    """Windows-equivalent spellings are rejected before staging."""
    assert_lexically_rejected(
        tmp_path,
        ordered_zip_bytes(members),
        match="non-portable component",
    )


@pytest.mark.parametrize(
    ("members", "match"),
    [
        pytest.param(
            (("nested", b"not-a-directory"), ("nested/child.json", b"{}")),
            "collides with an earlier member",
            id="file-before-child",
        ),
        pytest.param(
            (("nested/child.json", b"{}"), ("nested", b"not-a-directory")),
            "collides with an earlier member",
            id="child-before-file",
        ),
        pytest.param(
            (("Dir/a.json", b"one"), ("dir/b.json", b"two")),
            "collides with an earlier member.*case-insensitive collision",
            id="implicit-directory-case",
        ),
        pytest.param(
            (("dir/b.json", b"two"), ("Dir/a.json", b"one")),
            "collides with an earlier member.*case-insensitive collision",
            id="implicit-directory-case-reversed",
        ),
        pytest.param(
            (("Dir/", b""), ("dir/b.json", b"one")),
            "collides with an earlier member.*case-insensitive collision",
            id="explicit-directory-case",
        ),
        pytest.param(
            (("dir/b.json", b"one"), ("Dir/", b"")),
            "collides with an earlier member.*case-insensitive collision",
            id="explicit-directory-case-reversed",
        ),
        pytest.param(
            (("dir/", b""), ("dir/", b"")),
            "collides with an earlier member.*duplicate member name",
            id="duplicate-directory",
        ),
        pytest.param(
            (("Dir/", b""), ("dir/", b"")),
            "collides with an earlier member.*case-insensitive collision",
            id="case-colliding-directory",
        ),
        pytest.param(
            (("./", b""), ("./", b"")),
            "collides with an earlier member.*duplicate member name",
            id="duplicate-root",
        ),
    ],
)
def test_extract_rejects_ambiguous_member_paths(
    tmp_path: pth.Path,
    members: tuple[tuple[str, bytes], ...],
    match: str,
) -> None:
    """Ambiguous file, directory, and prefix layouts are rejected."""
    assert_lexically_rejected(
        tmp_path,
        ordered_zip_bytes(members),
        match=match,
    )


def test_extract_rejects_lexically_equivalent_member_names(
    tmp_path: pth.Path,
) -> None:
    """Names that normalize to the same destination are rejected."""
    assert_lexically_rejected(
        tmp_path,
        ordered_zip_bytes([
            ("nested/child.json", b"one"),
            ("nested//child.json", b"two"),
        ]),
        match="collides with an earlier member.*duplicate member name",
    )


@pytest.mark.parametrize(
    "device_name",
    [
        "NUL",
        "nul.json",
        "CON",
        "con.txt",
        "COM1",
        "LPT9",
        "COM\u00b9",
        "LPT\u00b3.log",
        "NUL .json",
        "CONIN$",
        "conout$",
        "star*.json",
        "pipe|name.json",
        "question?.json",
        "run\t1.json",
        "run\x01.json",
        " leading-space.json",
    ],
)
def test_extract_rejects_windows_device_components(
    tmp_path: pth.Path,
    device_name: str,
) -> None:
    """A Windows device name is rejected in any component, extension or not."""
    assert_lexically_rejected(
        tmp_path,
        _zip_bytes({f"reports/{device_name}": b"{}"}),
        match="non-portable component",
    )


@pytest.mark.parametrize("ordinary_name", ["null-summary.json", "console.json"])
def test_extract_accepts_ordinary_names_that_begin_like_a_device(
    tmp_path: pth.Path,
    ordinary_name: str,
) -> None:
    """A name whose stem merely starts like a device stays valid."""
    output_dir = tmp_path / "output"

    # Archive order is deliberately the reverse of lexical order, so a fixture
    # that sorted its result instead of preserving archive order would fail.
    first_name = f"reports/{ordinary_name}"
    extracted = extract_artefact_archive(
        archive_bytes=_zip_bytes({
            first_name: b"first",
            "reports/aaa-companion.json": b"second",
        }),
        output_dir=output_dir,
        limits=_limits(),
    )

    assert [path.name for path in extracted] == [
        ordinary_name,
        "aaa-companion.json",
    ], "an ordinary name must not be rejected as a device, and order is kept"
    assert [path.read_bytes() for path in extracted] == [b"first", b"second"], (
        "both published files must carry their archived bytes"
    )


def test_extract_rejects_a_file_member_naming_the_output_root(
    tmp_path: pth.Path,
) -> None:
    """A file record with no components would open the output root for writing."""
    assert_lexically_rejected(
        tmp_path,
        ordered_zip_bytes([(".", b"{}")]),
        match="archive member path escapes output directory",
    )


def test_extract_accepts_matching_directory_spellings(tmp_path: pth.Path) -> None:
    """An explicit directory may match its implicit parent's exact spelling."""
    output_dir = tmp_path / "output"
    extracted = extract_artefact_archive(
        archive_bytes=ordered_zip_bytes([
            ("Dir/a.json", b'{"a": true}'),
            ("Dir/", b""),
            ("Dir/b.json", b'{"b": true}'),
        ]),
        output_dir=output_dir,
        limits=_limits(),
    )

    assert sorted(path.name for path in extracted) == ["a.json", "b.json"], (
        "both files under the matching directory should publish"
    )
    assert (output_dir / "Dir" / "a.json").is_file(), (
        "the exact directory spelling should be used"
    )


@pytest.mark.parametrize(
    ("archive_bytes", "match"),
    [
        pytest.param(
            zip_with_raw_name(raw_name=b"ab\x00\x00cd.json"),
            "NUL byte",
            id="nul",
        ),
        pytest.param(
            ordered_zip_bytes([("nested\\child.json", b"{}")]),
            "backslash",
            id="backslash",
        ),
        pytest.param(
            ordered_zip_bytes([("nested/../child.json", b"{}")]),
            "escapes output directory",
            id="parent-traversal",
        ),
        pytest.param(
            ordered_zip_bytes([("/absolute.json", b"{}")]),
            "escapes output directory",
            id="absolute",
        ),
    ],
)
def test_extract_rejects_raw_unsafe_member_names(
    tmp_path: pth.Path,
    archive_bytes: bytes,
    match: str,
) -> None:
    """Raw names with NULs, backslashes, or traversal are rejected."""
    assert_lexically_rejected(
        tmp_path,
        archive_bytes,
        match=match,
    )
