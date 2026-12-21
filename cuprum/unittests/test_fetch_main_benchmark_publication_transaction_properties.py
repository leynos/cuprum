"""Property tests for the benchmark artefact publication transaction.

Each generated case chooses an archive member set, which of those destinations
already exist, and a failure or interruption kind. The transaction is first run
without injection to record its operation sequence, then once per recorded
operation index with the injected failure. The commit phase must roll back
completely; a failure injected during rollback must retain staging, account for
every destination, and leave a backup manifest that names exactly the backups
still on disk.
"""

from __future__ import annotations

import dataclasses as dc
import json
import pathlib as pth
import stat
import tempfile
import typing as typ

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

import benchmarks._archive_cleanup as cleanup_module
import benchmarks._archive_commit as commit_module
import benchmarks._archive_directory_cleanup as directory_cleanup_module
import benchmarks._archive_fs as archive_fs
import benchmarks._archive_rollback as rollback_module
import benchmarks._archive_rollback_sync as rollback_sync_module
import benchmarks._archive_sync as archive_sync_module
from benchmarks._archive_rollback import RollbackIncompleteError
from benchmarks._artefact_archive import extract_artefact_archive
from cuprum.unittests._artefact_archive_support import (
    archive_limits as _limits,
)
from cuprum.unittests._artefact_archive_support import (
    zip_bytes as _zip_bytes,
)
from cuprum.unittests._benchmark_publication_hooks import patch_install, real_install

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from benchmarks._archive_directory_cleanup import CreatedDirectoryRemoval
    from benchmarks._archive_manifests import ManifestTarget
    from benchmarks._archive_ownership import _OwnershipRecheck
    from benchmarks._archive_preparation import _BackupRequest
    from benchmarks._archive_publication import StagedOutput, _InstallRequest
    from benchmarks._archive_restore import _BackupRead
    from benchmarks._archive_state import _BackupOwner, _FileSignature

_ANCHORED_ONLY = pytest.mark.skipif(
    not archive_fs.operations_available(),
    reason="anchored directory operations are unavailable",
)

_MEMBER_POOL = ("a.json", "nested/b.json", "c.json")
_OLD_MODE = 0o640
_KINDS = ("oserror", "interrupt")
_FAILURE_MESSAGE = "injected publication failure"


@dc.dataclass(frozen=True, slots=True)
class _Scenario:
    """One generated transaction scenario."""

    members: tuple[str, ...]
    existing: frozenset[str]
    kind: str


@st.composite
def _scenarios(draw: st.DrawFn) -> _Scenario:
    """Generate archive order, destination states, and failure kind."""
    members = tuple(
        draw(
            st.lists(
                st.sampled_from(_MEMBER_POOL),
                unique=True,
                min_size=1,
                max_size=len(_MEMBER_POOL),
            )
        )
    )
    existing = frozenset(name for name in members if draw(st.booleans()))
    kind = draw(st.sampled_from(_KINDS))
    return _Scenario(members=members, existing=existing, kind=kind)


def _new_content(member: str) -> str:
    """Return the staged payload text for *member*."""
    return f'{{"new": "{member}"}}'


def _old_content(member: str) -> str:
    """Return the original destination text for *member*."""
    return f"old-{member}"


def _failure(kind: str) -> BaseException:
    """Build the failure or interruption for *kind*."""
    if kind == "oserror":
        return OSError(_FAILURE_MESSAGE)
    return KeyboardInterrupt()


def _failure_type(kind: str) -> type[BaseException]:
    """Return the exception type injected for *kind*."""
    return OSError if kind == "oserror" else KeyboardInterrupt


class _Harness:
    """Record transaction operations and inject at one chosen index."""

    def __init__(
        self,
        *,
        destinations: frozenset[pth.Path],
        mode: str,
        kind: str,
        inject_at: int | None,
    ) -> None:
        """Select destinations and an optional failure point."""
        self.destinations = destinations
        self.mode = mode
        self.kind = kind
        self.inject_at = inject_at
        self.operations: list[str] = []
        self.sync_calls = 0

    def _step(self, name: str) -> None:
        """Record *name*, raising when it is the injection point."""
        index = len(self.operations)
        self.operations.append(name)
        if self.inject_at == index:
            self.inject_at = None
            raise _failure(self.kind)

    def commit_step(self, name: str) -> None:
        """Record one commit operation when tracing the commit phase."""
        if self.mode == "commit":
            self._step(name)

    def rollback_step(self, name: str) -> None:
        """Record one rollback operation when tracing the rollback phase."""
        if self.mode == "rollback":
            self._step(name)


@dc.dataclass(frozen=True, slots=True)
class _Observation:
    """Filesystem and exception state observed after one attempted run."""

    operations: tuple[str, ...]
    error: BaseException | None
    contents: dict[str, str | None]
    modes: dict[str, int | None]
    destinations: dict[str, pth.Path]
    staging_dirs: tuple[pth.Path, ...]
    manifest_backups: dict[pth.Path, str] | None
    backup_files: frozenset[pth.Path]
    backup_contents: dict[pth.Path, str]
    restore_files: tuple[pth.Path, ...]
    nested_exists: bool


def _patch_commit_preparation(
    monkeypatch: pytest.MonkeyPatch,
    harness: _Harness,
) -> None:
    """Install commit preparation and manifest tracing wrappers."""
    real_prepare = commit_module._prepare_backup
    real_create_manifest = commit_module.create_manifest_directory
    real_write_manifest = commit_module.write_backup_manifest

    def prepare_backup(request: _BackupRequest) -> None:
        """Trace backup preparation before delegating."""
        harness.commit_step("prepare-backup")
        real_prepare(request)

    def create_manifest_directory(
        staging_fd: int,
        *,
        on_created: cabc.Callable[[tuple[int, int]], None] | None = None,
    ) -> int:
        """Trace manifest-directory creation before delegating."""
        harness.commit_step("create-manifest-directory")
        return real_create_manifest(staging_fd, on_created=on_created)

    def write_backup_manifest(
        backups: cabc.Mapping[pth.Path, pth.Path],
        *,
        manifest_fd: int,
        staging_fd: int,
        target: ManifestTarget,
    ) -> None:
        """Trace the backup manifest write before delegating."""
        harness.commit_step("write-backup-manifest")
        real_write_manifest(
            backups,
            manifest_fd=manifest_fd,
            staging_fd=staging_fd,
            target=target,
        )

    monkeypatch.setattr(commit_module, "_prepare_backup", prepare_backup)
    monkeypatch.setattr(
        commit_module,
        "create_manifest_directory",
        create_manifest_directory,
    )
    monkeypatch.setattr(
        commit_module,
        "write_backup_manifest",
        write_backup_manifest,
    )


def _patch_commit_publish(
    monkeypatch: pytest.MonkeyPatch,
    harness: _Harness,
) -> None:
    """Install commit publish, mode, and sync tracing wrappers."""
    real_apply_mode = commit_module._apply_staged_mode
    real_sync = commit_module._sync_verified_directories

    def apply_staged_mode(
        output: StagedOutput,
        *,
        payload_fd: int,
        previous: _FileSignature | None,
        expected_identity: tuple[int, int],
    ) -> _FileSignature:
        """Trace mode application before delegating."""
        harness.commit_step("apply-staged-mode")
        return real_apply_mode(
            output,
            payload_fd=payload_fd,
            previous=previous,
            expected_identity=expected_identity,
        )

    def install(
        request: _InstallRequest,
        source_fd: int,
        destination_fd: int,
    ) -> None:
        """Trace the publication rename before delegating."""
        harness.commit_step("install")
        real_install(
            request,
            source_fd=source_fd,
            destination_fd=destination_fd,
        )

    def sync_directories(
        root_fd: int,
        root: pth.Path,
        directories: cabc.Mapping[pth.Path, tuple[int, int]],
    ) -> None:
        """Trace commit syncs, or fail after publication in rollback mode."""
        if harness.mode == "commit":
            harness.commit_step("commit-sync-directories")
            real_sync(root_fd, root, directories)
            return
        harness.sync_calls += 1
        if harness.sync_calls == 2:
            msg = "publication failed"
            raise OSError(msg)
        real_sync(root_fd, root, directories)

    monkeypatch.setattr(commit_module, "_apply_staged_mode", apply_staged_mode)
    monkeypatch.setattr(
        commit_module,
        "_sync_verified_directories",
        sync_directories,
    )
    patch_install(monkeypatch, install)


def _patch_rollback_outputs(
    monkeypatch: pytest.MonkeyPatch,
    harness: _Harness,
) -> None:
    """Install rollback output tracing wrappers."""
    real_still_owned = rollback_module._still_owned
    real_copy = rollback_module._copy_with_metadata
    real_replace = rollback_module._replace_entry
    real_unlink = rollback_module._unlink_entry

    def still_owned(
        parent_fd: int,
        name: str,
        *,
        destination: pth.Path,
        signature: _FileSignature | None,
    ) -> _OwnershipRecheck:
        """Trace an ownership recheck before delegating."""
        harness.rollback_step("still-owned")
        return real_still_owned(
            parent_fd,
            name,
            destination=destination,
            signature=signature,
        )

    def copy_with_metadata(
        source: _BackupRead,
        sink: typ.IO[bytes],
        *,
        temporary: pth.Path,
    ) -> None:
        """Trace a restore copy before delegating."""
        harness.rollback_step("copy-with-metadata")
        real_copy(source, sink, temporary=temporary)

    def replace_entry(
        parent_fd: int,
        source_name: str,
        destination: pth.Path,
    ) -> None:
        """Trace a restore rename before delegating."""
        harness.rollback_step("replace-path")
        real_replace(parent_fd, source_name, destination)

    def unlink_entry(parent_fd: int, destination: pth.Path) -> None:
        """Trace unlink of a member destination before delegating."""
        if destination in harness.destinations:
            harness.rollback_step("unlink-destination")
        real_unlink(parent_fd, destination)

    monkeypatch.setattr(rollback_module, "_still_owned", still_owned)
    monkeypatch.setattr(rollback_module, "_copy_with_metadata", copy_with_metadata)
    monkeypatch.setattr(rollback_module, "_replace_entry", replace_entry)
    monkeypatch.setattr(rollback_module, "_unlink_entry", unlink_entry)


def _patch_rollback_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    harness: _Harness,
) -> None:
    """Install rollback durability and cleanup tracing wrappers."""
    real_sync_directory = rollback_sync_module._sync_directory_descriptor
    real_discard = cleanup_module.discard_backup
    real_remove_created = directory_cleanup_module.remove_created_directories
    real_sync_created_parents = archive_sync_module._sync_verified_directories

    def sync_directory(descriptor: int, *, directory: pth.Path) -> None:
        """Trace a rollback directory sync before delegating."""
        harness.rollback_step("sync-rollback-directory")
        real_sync_directory(descriptor, directory=directory)

    def discard_backup(
        backup: pth.Path,
        *,
        owner: _BackupOwner,
        output_fd: int,
        output_root: pth.Path,
    ) -> bool:
        """Trace a backup discard before delegating."""
        harness.rollback_step("discard-backup")
        return real_discard(
            backup,
            owner=owner,
            output_fd=output_fd,
            output_root=output_root,
        )

    def remove_created_directories(
        directories: cabc.Mapping[pth.Path, tuple[int, int] | None],
        *,
        root_fd: int,
        output_root: pth.Path,
    ) -> CreatedDirectoryRemoval:
        """Trace created-directory removal before delegating."""
        harness.rollback_step("remove-created-directories")
        return real_remove_created(
            directories,
            root_fd=root_fd,
            output_root=output_root,
        )

    def sync_created_parents(
        root_fd: int,
        root: pth.Path,
        parents: cabc.Mapping[pth.Path, tuple[int, int]],
    ) -> None:
        """Trace the parent sync after directory removal before delegating."""
        harness.rollback_step("sync-created-parents")
        real_sync_created_parents(root_fd, root, parents)

    monkeypatch.setattr(
        rollback_sync_module,
        "_sync_directory_descriptor",
        sync_directory,
    )
    monkeypatch.setattr(cleanup_module, "discard_backup", discard_backup)
    monkeypatch.setattr(
        directory_cleanup_module,
        "remove_created_directories",
        remove_created_directories,
    )
    monkeypatch.setattr(
        archive_sync_module,
        "_sync_verified_directories",
        sync_created_parents,
    )


def _seed_existing(output_root: pth.Path, scenario: _Scenario) -> None:
    """Create each pre-existing destination with its original content."""
    for name in scenario.existing:
        original = output_root / name
        original.parent.mkdir(parents=True, exist_ok=True)
        original.write_text(_old_content(name), encoding="utf-8")
        original.chmod(_OLD_MODE)


def _manifest_backups(
    staging_dirs: tuple[pth.Path, ...],
) -> dict[pth.Path, str] | None:
    """Read the backup-to-destination map, or ``None`` when it is missing."""
    if len(staging_dirs) != 1:
        return None
    manifest_path = staging_dirs[0] / "backup" / "manifest.json"
    try:
        content = manifest_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    manifest = json.loads(content)
    return {pth.Path(key): value for key, value in manifest.items()}


def _observe(
    scenario: _Scenario,
    output_root: pth.Path,
    harness: _Harness,
    *,
    error: BaseException | None,
) -> _Observation:
    """Collect destination contents, staging, and manifest state."""
    destinations = {name: output_root / name for name in scenario.members}
    contents: dict[str, str | None] = {}
    modes: dict[str, int | None] = {}
    for name in scenario.members:
        path = destinations[name]
        if path.is_file():
            contents[name] = path.read_text(encoding="utf-8")
            modes[name] = stat.S_IMODE(path.stat().st_mode)
        else:
            contents[name] = None
            modes[name] = None
    staging_dirs = tuple(
        sorted(
            path
            for path in output_root.iterdir()
            if path.name.startswith(".artefact-") and path.is_dir()
        )
    )
    backup_files = frozenset(output_root.rglob(".cuprum-*.backup"))
    return _Observation(
        operations=tuple(harness.operations),
        error=error,
        contents=contents,
        modes=modes,
        destinations=destinations,
        staging_dirs=staging_dirs,
        manifest_backups=_manifest_backups(staging_dirs),
        backup_files=backup_files,
        backup_contents={
            backup: backup.read_text(encoding="utf-8") for backup in backup_files
        },
        restore_files=tuple(output_root.rglob(".cuprum-*.restore")),
        nested_exists=(output_root / "nested").exists(),
    )


def _run_extraction(
    scenario: _Scenario,
    *,
    mode: str,
    inject_at: int | None,
) -> _Observation:
    """Run one scenario with injection at *inject_at* and observe the result."""
    with tempfile.TemporaryDirectory() as scratch:
        output_dir = pth.Path(scratch) / "output"
        output_dir.mkdir()
        output_root = output_dir.resolve()
        _seed_existing(output_root, scenario)
        destinations = {name: output_root / name for name in scenario.members}
        archive = _zip_bytes({
            name: _new_content(name).encode("utf-8") for name in scenario.members
        })
        harness = _Harness(
            destinations=frozenset(destinations.values()),
            mode=mode,
            kind=scenario.kind,
            inject_at=inject_at,
        )
        error: BaseException | None = None
        with pytest.MonkeyPatch.context() as monkeypatch:
            _patch_commit_preparation(monkeypatch, harness)
            _patch_commit_publish(monkeypatch, harness)
            if mode == "rollback":
                _patch_rollback_outputs(monkeypatch, harness)
                _patch_rollback_cleanup(monkeypatch, harness)
            try:
                extract_artefact_archive(
                    archive_bytes=archive,
                    output_dir=output_root,
                    limits=_limits(),
                )
            except BaseException as exc:  # ruff: ignore[blind-except] - observes interruptions.
                error = exc
        return _observe(
            scenario,
            output_root,
            harness,
            error=error,
        )


def _assert_initial_state(observation: _Observation, scenario: _Scenario) -> None:
    """Assert every destination is back to its original state."""
    for name in scenario.members:
        if name in scenario.existing:
            assert observation.contents[name] == _old_content(name), (
                f"{name} must be restored to its original content"
            )
            assert observation.modes[name] == _OLD_MODE, (
                f"{name} must keep its original permissions"
            )
        else:
            assert observation.contents[name] is None, (
                f"{name} must not exist after rollback"
            )
    assert not observation.staging_dirs, "a completed rollback must not retain staging"
    assert not observation.backup_files, "a completed rollback must remove every backup"
    assert not observation.restore_files, (
        "a completed rollback must remove every restore temporary"
    )
    if "nested/b.json" in scenario.members:
        expected_nested = "nested/b.json" in scenario.existing
        assert observation.nested_exists == expected_nested, (
            "rollback must remove a directory this run created and keep one "
            "that already existed"
        )


def _assert_successful_publication(
    observation: _Observation,
    scenario: _Scenario,
) -> None:
    """Assert that success publishes every member and preserves old modes."""
    for name in scenario.members:
        assert observation.contents[name] == _new_content(name), (
            f"successful publication must install new content for {name}"
        )
        if name in scenario.existing:
            assert observation.modes[name] == _OLD_MODE, (
                f"successful replacement must preserve the prior mode for {name}"
            )


def _assert_incomplete_rollback(
    observation: _Observation,
    scenario: _Scenario,
) -> None:
    """Assert unresolved outputs are accounted for and staging is retained."""
    error = observation.error
    assert isinstance(error, RollbackIncompleteError), (
        f"incomplete rollback must raise RollbackIncompleteError, got {error!r}"
    )
    assert len(observation.staging_dirs) == 1, (
        "incomplete rollback must retain exactly one staging directory"
    )
    assert error.staging_dir == observation.staging_dirs[0], (
        "the reported staging directory must be the retained one"
    )
    unresolved = set(error.unresolved)
    for name in scenario.members:
        destination = observation.destinations[name]
        content = observation.contents[name]
        if name in scenario.existing:
            assert content is not None, (
                f"a replaced existing destination {name} must never be absent"
            )
            if content == _old_content(name):
                assert observation.modes[name] == _OLD_MODE, (
                    f"restored {name} must keep its original permissions"
                )
            else:
                assert content == _new_content(name), (
                    f"{name} must hold either old or new content, got {content!r}"
                )
                assert destination in unresolved, (
                    f"unsettled destination {name} must be reported unresolved"
                )
        elif content is not None:
            assert content == _new_content(name), (
                f"unsettled new destination {name} must hold its new content"
            )
            assert destination in unresolved, (
                f"unsettled new destination {name} must be reported unresolved"
            )
    assert not observation.restore_files, (
        "rollback failures must still remove restore temporaries"
    )
    # A consumed backup was deleted and removed from the record before the
    # refreshed manifest was written, so the manifest names exactly the backups
    # still on disk and never lists a consumed one.
    manifest_backups = observation.manifest_backups
    assert manifest_backups is not None, (
        "incomplete recovery must retain a backup manifest"
    )
    assert set(manifest_backups) == observation.backup_files, (
        "the backup manifest must name exactly the backups still on disk; "
        f"manifest={manifest_backups!r}, disk={observation.backup_files!r}"
    )
    for backup, destination_name in manifest_backups.items():
        assert observation.backup_contents[backup] == _old_content(destination_name), (
            f"backup {backup} must hold the original bytes of {destination_name}"
        )


@_ANCHORED_ONLY
@settings(
    max_examples=10,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
@example(
    scenario=_Scenario(
        ("a.json", "nested/b.json", "c.json"),
        frozenset({"a.json", "nested/b.json", "c.json"}),
        "oserror",
    )
)
@example(
    scenario=_Scenario(
        ("a.json", "nested/b.json", "c.json"),
        frozenset({"a.json"}),
        "interrupt",
    )
)
@example(scenario=_Scenario(("a.json",), frozenset(), "oserror"))
@given(scenario=_scenarios())
def test_failure_at_each_commit_operation_rolls_back(
    scenario: _Scenario,
) -> None:
    """A failure or interruption at each commit operation rolls back fully."""
    baseline = _run_extraction(scenario, mode="commit", inject_at=None)
    assert baseline.error is None, (
        f"the uninjected commit must succeed, got {baseline.error!r}"
    )
    _assert_successful_publication(baseline, scenario)
    assert baseline.operations, "the commit must record its operations"
    for index, operation in enumerate(baseline.operations):
        observation = _run_extraction(
            scenario,
            mode="commit",
            inject_at=index,
        )
        assert observation.error is not None, f"injection at {operation!r} must surface"
        assert isinstance(
            observation.error,
            _failure_type(scenario.kind),
        ), f"expected the injected failure, got {observation.error!r}"
        assert not isinstance(observation.error, RollbackIncompleteError), (
            "a failure in commit must roll back completely"
        )
        _assert_initial_state(observation, scenario)


@_ANCHORED_ONLY
@settings(
    max_examples=10,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
@example(
    scenario=_Scenario(
        ("a.json", "nested/b.json", "c.json"),
        frozenset({"a.json", "nested/b.json", "c.json"}),
        "oserror",
    )
)
@example(
    scenario=_Scenario(
        ("a.json", "nested/b.json", "c.json"),
        frozenset({"a.json"}),
        "interrupt",
    )
)
@example(scenario=_Scenario(("a.json",), frozenset(), "oserror"))
@given(scenario=_scenarios())
def test_failure_at_each_rollback_operation_retains_staging(
    scenario: _Scenario,
) -> None:
    """A failure or interruption at each rollback operation is reported."""
    baseline = _run_extraction(scenario, mode="rollback", inject_at=None)
    assert baseline.error is not None, "the base failure must surface"
    assert not isinstance(baseline.error, RollbackIncompleteError), (
        "an uninjected rollback must complete"
    )
    _assert_initial_state(baseline, scenario)
    assert baseline.operations, "the rollback must record its operations"
    for index, _operation in enumerate(baseline.operations):
        observation = _run_extraction(
            scenario,
            mode="rollback",
            inject_at=index,
        )
        _assert_incomplete_rollback(observation, scenario)
