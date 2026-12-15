"""Core regression tests for benchmark artefact publication.

Extraction replaces an existing destination, refuses a lexical escape, and
fails closed on a platform without the anchored directory operations. The
destination- and race-specific cases live in
``test_fetch_main_benchmark_archive_destinations`` and
``test_fetch_main_benchmark_archive_path_swaps``.
"""

from __future__ import annotations

import os
import typing as typ

import pytest

import benchmarks._archive_fs as archive_fs
from benchmarks._artefact_archive import extract_artefact_archive
from cuprum.unittests._artefact_archive_support import (
    archive_limits as _limits,
)
from cuprum.unittests._artefact_archive_support import (
    published_names,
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
    reason="descriptor anchoring is POSIX-only",
)


def test_extract_replaces_an_existing_destination_on_success(
    tmp_path: pth.Path,
) -> None:
    """A successful extraction replaces an existing baseline file."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "main-plan.json"
    existing.write_text('{"old": true}', encoding="utf-8")

    extracted = extract_artefact_archive(
        archive_bytes=_zip_bytes({"main-plan.json": b'{"new": true}'}),
        output_dir=output_dir,
        limits=_limits(),
    )

    assert [path.name for path in extracted] == ["main-plan.json"], (
        "extraction should report the published destination"
    )
    assert existing.read_text(encoding="utf-8") == '{"new": true}', (
        "the staged file should replace the existing destination"
    )
    assert published_names(output_dir) == ["main-plan.json"], (
        "the staging directory must be removed after success"
    )


def test_extract_preserves_existing_files_when_a_later_member_fails(
    tmp_path: pth.Path,
) -> None:
    """A rejected archive publishes nothing and removes its staging."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "main-plan.json"
    existing.write_text('{"keep": true}', encoding="utf-8")
    archive_bytes = _zip_bytes({
        "main-plan.json": b'{"replace": true}',
        "../escape.json": b'{"unsafe": true}',
    })

    with pytest.raises(ValueError, match="archive member path"):
        extract_artefact_archive(
            archive_bytes=archive_bytes,
            output_dir=output_dir,
            limits=_limits(),
        )

    assert existing.read_text(encoding="utf-8") == '{"keep": true}', (
        "a failed later member must not replace the existing file"
    )
    assert published_names(output_dir) == ["main-plan.json"], (
        "the staging directory must be removed after failure"
    )


def test_extract_accepts_a_root_directory_record(tmp_path: pth.Path) -> None:
    """A root directory record does not reject an otherwise valid archive."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()

    extracted = extract_artefact_archive(
        archive_bytes=_zip_bytes({"./": b"", "baseline.json": b"{}"}),
        output_dir=output_dir,
        limits=_limits(),
    )

    assert [path.name for path in extracted] == ["baseline.json"], (
        "the file member should still be published"
    )
    assert published_names(output_dir) == ["baseline.json"], (
        "the directory record must not create a payload"
    )


def test_extract_rejects_escaping_directory_members(tmp_path: pth.Path) -> None:
    """A directory member that escapes the output directory is rejected."""
    with pytest.raises(ValueError, match="escapes output directory"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"../outside/": b""}),
            output_dir=tmp_path / "output",
            limits=_limits(),
        )


def test_extract_rejects_an_existing_directory_destination(
    tmp_path: pth.Path,
) -> None:
    """An existing directory at a destination is never replaced."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    destination = output_dir / "baseline.json"
    destination.mkdir()

    with pytest.raises(ValueError, match="not a regular file"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"baseline.json": b"{}"}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert destination.is_dir(), "the foreign directory must be preserved"
    assert published_names(output_dir) == ["baseline.json"], (
        "staging must be removed without publishing the file"
    )


def test_extract_rejects_parent_traversal_in_the_output_path(
    tmp_path: pth.Path,
) -> None:
    """A caller-supplied output path with parent traversal is rejected."""
    output_dir = tmp_path / "nested" / ".." / "output"

    with pytest.raises(ValueError, match="parent traversal"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"baseline.json": b"{}"}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert not (tmp_path / "output").exists(), (
        "the traversal path must be rejected before directory creation"
    )


@_POSIX_ONLY
def test_extract_follows_a_caller_supplied_symlinked_destination(
    tmp_path: pth.Path,
) -> None:
    """A symlink the caller chose is resolved once, then contained."""
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    output_dir = link / "output"

    extracted = extract_artefact_archive(
        archive_bytes=_zip_bytes({"baseline.json": b"{}"}),
        output_dir=output_dir,
        limits=_limits(),
    )

    assert [path.name for path in extracted] == ["baseline.json"], (
        "extraction should report the published destination"
    )
    assert (real / "output" / "baseline.json").is_file(), (
        "the resolved destination should receive the member"
    )


@_POSIX_ONLY
def test_extract_rejects_a_symlink_variable_output_loop(tmp_path: pth.Path) -> None:
    """A destination that resolves through a link loop is rejected."""
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    output_dir = loop / "output"

    with pytest.raises(ValueError, match=r"symlink loop|not symlink-free"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"baseline.json": b"{}"}),
            output_dir=output_dir,
            limits=_limits(),
        )


@_POSIX_ONLY
def test_extract_rejects_a_directory_record_through_an_escaping_symlink(
    tmp_path: pth.Path,
) -> None:
    """A directory record that resolves outside the root is rejected."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (output_dir / "alias").symlink_to(outside)

    with pytest.raises(ValueError, match="escapes output directory"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"alias/": b""}),
            output_dir=output_dir,
            limits=_limits(),
        )


@_POSIX_ONLY
def test_extract_accepts_an_in_root_directory_record(tmp_path: pth.Path) -> None:
    """An ordinary in-root directory record stays valid and creates nothing."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()

    extracted = extract_artefact_archive(
        archive_bytes=_zip_bytes({
            "reports/": b"",
            "reports/baseline.json": b"{}",
            "empty/": b"",
        }),
        output_dir=output_dir,
        limits=_limits(),
    )

    assert [path.name for path in extracted] == ["baseline.json"], (
        "only the file member is published"
    )
    assert not (output_dir / "empty").exists(), (
        "a directory record with no file beneath it must not be created"
    )


@_POSIX_ONLY
def test_extract_rejects_a_directory_record_that_is_a_symlink_loop(
    tmp_path: pth.Path,
) -> None:
    """A directory record naming a link loop is rejected on every interpreter."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    loop = output_dir / "spin"
    loop.symlink_to(loop)

    with pytest.raises(ValueError, match=r"symlink loop|not a regular file"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"spin/": b""}),
            output_dir=output_dir,
            limits=_limits(),
        )


_STAGING_NAMESPACE_CASES = pytest.mark.parametrize(
    ("member_name", "token_factory"),
    [
        pytest.param(
            ".artefact-demo/payload/result.json",
            None,
            id="lowercase-prefix",
        ),
        pytest.param(
            ".ARTEFACT-demo/payload/result.json",
            None,
            id="case-alias",
        ),
        pytest.param(
            ".artefact-demo/payload/result.json",
            lambda number: "demo" if number == 8 else "result.json",
            id="deterministic-token-collision",
        ),
    ],
)


def _extract_staging_case(
    output_dir: pth.Path,
    *,
    member_name: str,
    token_factory: cabc.Callable[[int], str] | None,
) -> None:
    """Extract one staging-namespace archive, optionally with a token source."""
    kwargs = {} if token_factory is None else {"token_factory": token_factory}
    extract_artefact_archive(
        archive_bytes=_zip_bytes({member_name: b"{}"}),
        output_dir=output_dir,
        limits=_limits(),
        **kwargs,
    )


@_POSIX_ONLY
@_STAGING_NAMESPACE_CASES
def test_extract_rejects_a_member_claiming_the_staging_namespace(
    tmp_path: pth.Path,
    member_name: str,
    token_factory: cabc.Callable[[int], str] | None,
) -> None:
    """A member may not plan a destination inside the staging namespace.

    The staging basename is generated, but an injected token source can make it
    collide with a planned destination, and a case-insensitive volume resolves
    the uppercase prefix to the same directory.
    """
    output_dir = tmp_path / "output"

    with pytest.raises(ValueError, match="reserved staging path prefix"):
        _extract_staging_case(
            output_dir,
            member_name=member_name,
            token_factory=token_factory,
        )

    assert not output_dir.exists(), (
        "the staging-namespace rejection must precede output creation"
    )


@_POSIX_ONLY
def test_extract_accepts_a_directory_record_under_a_symlinked_output(
    tmp_path: pth.Path,
) -> None:
    """A missing directory record beneath a valid output symlink is accepted."""
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    output_dir = link / "output"

    extracted = extract_artefact_archive(
        archive_bytes=_zip_bytes({
            "reports/": b"",
            "reports/baseline.json": b"{}",
        }),
        output_dir=output_dir,
        limits=_limits(),
    )

    assert [path.name for path in extracted] == ["baseline.json"], (
        "the record must not reject a destination beneath a resolved root"
    )
    assert (real / "output" / "reports" / "baseline.json").is_file(), (
        "the member must publish under the resolved output root"
    )
