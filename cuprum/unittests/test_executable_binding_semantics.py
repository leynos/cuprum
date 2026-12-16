"""The executable-selection semantics table, at the pure resolution boundary.

``resolve_binding`` turns a stored binding plus a working directory into the
string the child is started with. This module pins the full table from issue
#831 at that boundary, so each row's claim about *which namespace* an
executable is selected from is stated once and independently of any child.

The rows are:

- ``"./tool"`` with no ``cwd`` keeps its explicit relative spelling, so the
  child resolves it against its inherited directory and never consults PATH.
- ``"./tool"`` with an absolute or relative ``cwd`` anchors inside that
  directory, exactly once.
- ``"bin/./tool"`` keeps its directory component under either directory policy.
- ``"bin/tool"`` under an absolute or relative ``cwd`` anchors inside it.
- ``"tool"`` with no ``cwd`` stays a bare intentional lookup.
- ``"tool"`` with an explicit ``cwd`` anchors inside it (the existing contract).
- An absolute path is never displaced by ``cwd``.
- A relative path without the opt-in is refused by the constructor.

Windows-native spellings and foreign drive-letter spellings are asserted
lexically here; actual host execution of those forms is exercised by the
real-child routes module on the platform that can run them.
"""

from __future__ import annotations

import os
import typing as typ
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest

from cuprum.executable_binding import (
    InvalidExecutableBindingError,
    PathBindingRejection,
    executable_binding,
    executable_path,
    resolve_binding,
)
from cuprum.program import Program

PROGRAM = Program("tool")
"""Logical identity used by every case."""

# Windows-native separator and drive cases are only meaningful when the host
# parses them natively; on POSIX they are foreign spellings asserted lexically.
_native_windows = pytest.mark.skipif(
    os.name != "nt",
    reason="asserts native Windows path parsing and execution",
)


def _names_a_separator(text: str) -> bool:
    """Report whether *text* carries a path separator under either spelling."""
    return "/" in text or "\\" in text


@pytest.mark.parametrize(
    ("raw", "cwd", "expected"),
    [
        # Explicit relative path, no directory: keeps its spelling so the child
        # resolves it locally instead of searching PATH.
        ("./tool", None, "./tool"),
        ("././tool", None, "./tool"),
        ("bin/./tool", None, "bin/tool"),
        ("bin/tool", None, "bin/tool"),
        # Explicit relative path under an absolute directory: anchored once.
        ("./tool", "/srv/project", "/srv/project/tool"),
        ("bin/./tool", "/srv/work", "/srv/work/bin/tool"),
        ("bin/tool", "/srv/work", "/srv/work/bin/tool"),
        # Explicit relative path under a relative directory: anchored once, but
        # the pure helper does not know the process directory, so it joins.
        ("./tool", "work", "work/tool"),
        ("bin/tool", "work", "work/bin/tool"),
        # A relative ``cwd`` of ``"."`` would compose to the bare ``"tool"`` if
        # the join were taken blindly; an explicit path must keep a separator,
        # so it falls back to its own explicit spelling.
        ("./tool", ".", "./tool"),
        ("bin/tool", ".", "bin/tool"),
        # Intentional bare name: unchanged without a directory, anchored with
        # one, under either spelling of the directory.
        ("tool", None, "tool"),
        ("tool", "/srv/project", "/srv/project/tool"),
        ("tool", "work", "work/tool"),
        # Absolute paths are never displaced.
        ("/opt/tools/tool", None, "/opt/tools/tool"),
        ("/opt/tools/tool", "/srv/project", "/opt/tools/tool"),
        ("/opt//tools/./tool", "/srv", "/opt/tools/tool"),
    ],
)
def test_resolution_follows_the_semantics_table(
    raw: str,
    cwd: str | None,
    expected: str,
) -> None:
    """Each row resolves to the file the table requires.

    A row whose directory is ``None`` or ``"."`` tests the *spelling* contract,
    so it is compared exactly: ``Path("./tool") == Path("tool")`` would erase
    the very marker the row exists to protect. A row that anchors inside a real
    directory is compared as a native path, because Windows composes it with
    backslashes; that still pins the file, since an absent or wrong target
    parses to a different path.
    """
    binding = executable_binding(PROGRAM, raw, allow_relative=True)
    resolved = resolve_binding(binding, cwd=cwd)
    if cwd is None or cwd == ".":
        assert resolved == expected, (
            f"{raw!r} under cwd {cwd!r} must keep the spelling {expected!r}, "
            f"got {resolved!r}"
        )
    else:
        assert Path(resolved) == Path(expected), (
            f"{raw!r} under cwd {cwd!r} must resolve to {expected!r}, got {resolved!r}"
        )


def test_an_explicit_relative_path_never_reads_as_a_bare_name() -> None:
    """The resolved spelling carries a separator, so PATH cannot be consulted.

    This is the resolution-level statement of the defect: a child is handed a
    string containing no separator exactly when the caller asked for a bare
    name. An explicit path always carries one (or is absolute).
    """
    explicit = executable_binding(PROGRAM, "./tool", allow_relative=True)
    resolved = resolve_binding(explicit, cwd=None)
    assert _names_a_separator(resolved) or resolved.startswith("."), (
        f"an explicit path must keep a separator, got {resolved!r}"
    )
    bare = executable_binding(PROGRAM, "tool", allow_relative=True)
    assert resolve_binding(bare, cwd=None) == "tool", (
        "a bare name must stay bare so the platform can look it up"
    )


def test_a_dot_directory_never_composes_an_explicit_path_to_a_bare_name() -> None:
    """A ``"."`` directory must not strip an explicit path down to a bare name.

    ``Path(".") / "./tool"`` is ``"tool"``, which the platform would resolve on
    ``PATH`` — the same substitution the defect produced, reached through the
    pure helper rather than the execution path. The explicit spelling is kept
    instead, so the result still carries a separator.
    """
    binding = executable_binding(PROGRAM, "./tool", allow_relative=True)
    resolved = resolve_binding(binding, cwd=".")
    assert _names_a_separator(resolved), (
        f"a dot directory must not yield the bare name {resolved!r}"
    )
    assert resolved == "./tool", (
        f"an explicit path must keep its separator, got {resolved!r}"
    )


def test_executable_path_can_be_reused_to_build_another_binding() -> None:
    """A value from ``executable_path`` keeps its intent through a second bind."""
    validated = executable_path("./tool", allow_relative=True)
    assert validated == "./tool", "validation must retain the explicit marker"
    binding = executable_binding(PROGRAM, validated, allow_relative=True)
    assert binding.path == "./tool", "the binding must retain the marker too"
    assert resolve_binding(binding, cwd=None) == "./tool", (
        "the reused value must resolve as an explicit path, not a bare name"
    )


@pytest.mark.parametrize(
    "path_like",
    [
        PurePosixPath("./tool"),
        PurePosixPath("tool"),
    ],
)
def test_a_path_like_input_is_defined_by_its_own_spelling(
    path_like: PurePosixPath,
) -> None:
    """A path-like's ``os.fspath`` result is the representation received.

    ``PurePosixPath("./tool")`` exposes ``"tool"`` through ``os.fspath``, so it
    is indistinguishable from a bare name at this boundary. The contract is
    defined in terms of the representation that arrives, not a marker the object
    has already discarded; the guide documents how a caller requests local-path
    intent explicitly.
    """
    binding = executable_binding(PROGRAM, path_like, allow_relative=True)
    expected = os.fspath(path_like)
    assert binding.path == expected, (
        f"the binding must store the received spelling {expected!r}"
    )
    assert resolve_binding(binding, cwd=None) == expected, (
        "resolution must honour the received representation"
    )


def test_a_relative_path_without_the_opt_in_is_refused() -> None:
    """The constructor still refuses a relative path unless opted in."""
    with pytest.raises(InvalidExecutableBindingError) as exc_info:
        executable_binding(PROGRAM, "./tool")
    assert exc_info.value.reason is PathBindingRejection.NOT_ABSOLUTE, (
        f"a relative path without the opt-in must be rejected as NOT_ABSOLUTE, "
        f"got {exc_info.value.reason}"
    )


def test_repeated_binding_resolves_identically() -> None:
    """Resolving the same binding repeatedly is stable."""
    binding = executable_binding(PROGRAM, "./tool", allow_relative=True)
    first = resolve_binding(binding, cwd=None)
    second = resolve_binding(binding, cwd=None)
    assert first == second, (
        f"repeated resolution must be stable, got {first!r} then {second!r}"
    )


@_native_windows
def test_windows_native_relative_and_drive_spellings() -> None:
    """A native Windows host parses relative and drive spellings natively."""
    relative = executable_binding(PROGRAM, r".\tool.exe", allow_relative=True)
    assert relative.path == r".\tool.exe", "a relative native spelling keeps its form"
    assert resolve_binding(relative, cwd=None) == r".\tool.exe", (
        "a native relative spelling is explicit, not a bare name"
    )
    drive = executable_binding(PROGRAM, r"C:\tools\tool.exe")
    assert drive.path == r"C:\tools\tool.exe", "a drive path keeps its form"
    assert resolve_binding(drive, cwd=r"D:\work") == r"C:\tools\tool.exe", (
        "a working directory never displaces a drive-absolute path"
    )


def test_a_foreign_drive_spelling_is_never_a_searchable_bare_name() -> None:
    r"""A drive-letter path on a POSIX host stays explicit and fails closed.

    The classifier accepts the spelling as absolute for compatibility, but on
    POSIX it carries no POSIX separator, so leaving it verbatim would make the
    platform treat ``C:\\tools\\tool.exe`` as a *bare name* and search PATH for
    it. It is therefore anchored against the working directory: the OS then
    attempts that exact (nonexistent) file and fails, rather than finding an
    unrelated executable. This is a deliberate tightening of the earlier
    passthrough, asserted lexically.
    """
    if os.name == "nt":
        pytest.skip("POSIX-only lexical behaviour")
    binding = executable_binding(PROGRAM, r"C:\tools\tool.exe")
    resolved = resolve_binding(binding, cwd=None)
    assert os.sep in resolved, (
        f"a foreign drive spelling must be anchored, not left as a bare name: "
        f"{resolved!r}"
    )
    assert resolved != r"C:\tools\tool.exe", (
        "leaving the drive spelling verbatim would be a PATH lookup on POSIX"
    )
    stored = typ.cast("str", binding.path)
    assert PureWindowsPath(stored) == PureWindowsPath(r"C:\tools\tool.exe"), (
        "the stored spelling must still name the same Windows location"
    )


def test_a_foreign_drive_spelling_is_anchored_under_a_dot_directory() -> None:
    r"""A ``"."`` directory must not reduce a drive spelling to a bare name.

    ``Path(".") / "C:\tools\tool.exe"`` is the bare ``"C:\tools\tool.exe"`` on
    POSIX, which the platform would then search for on ``PATH``. The same
    fail-closed anchoring that applies with no directory applies here, so the
    resolved string is absolute and carries a host separator.
    """
    if os.name == "nt":
        pytest.skip("POSIX-only lexical behaviour")
    binding = executable_binding(PROGRAM, r"C:\tools\tool.exe")
    resolved = resolve_binding(binding, cwd=".")
    assert os.sep in resolved, (
        f"a dot directory must anchor the drive spelling, not yield a bare name: "
        f"{resolved!r}"
    )


@pytest.mark.parametrize(
    "raw",
    ["/", "//"],
)
def test_a_root_spelling_is_refused_as_a_directory(raw: str) -> None:
    """A filesystem root names a directory, not an executable."""
    with pytest.raises(InvalidExecutableBindingError) as exc_info:
        executable_path(raw, allow_relative=True)
    assert exc_info.value.reason is PathBindingRejection.DIRECTORY_ONLY, (
        f"{raw!r} must be refused as a directory, got {exc_info.value.reason}"
    )


def test_a_unc_spelling_stays_an_explicit_path() -> None:
    """A UNC path is explicit, so it is never a searchable bare name.

    ``//server/share/tool.exe`` leads with a separator, so the operating system
    treats it as a location rather than a name to look up; the stored value and
    its resolution keep that leading separator.
    """
    raw = "//server/share/tool.exe"
    binding = executable_binding(PROGRAM, raw, allow_relative=True)
    assert binding.path == raw, "a UNC spelling is stored verbatim"
    resolved = resolve_binding(binding, cwd=None)
    assert resolved.startswith(("//", "\\\\")), (
        f"a UNC path must keep its leading separator, got {resolved!r}"
    )


def test_absolute_paths_stay_anchored_under_any_directory() -> None:
    """No working directory spelling displaces an absolute binding."""
    binding = executable_binding(PROGRAM, "/opt/tools/tool")
    for cwd in (None, "/srv", "work", ".", str(Path.cwd())):
        assert resolve_binding(binding, cwd=cwd) == "/opt/tools/tool", (
            f"cwd {cwd!r} must not displace an absolute binding"
        )
