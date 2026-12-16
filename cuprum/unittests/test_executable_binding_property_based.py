"""Property-based tests for executable-binding classification and resolution.

The classification and resolution helpers in ``cuprum.executable_binding`` are
pure total functions over large input domains: any string may be offered as an
executable path, and any binding may be resolved against any working
directory. Hypothesis explores those domains far more thoroughly than a
handwritten table can.

The invariants checked here are:

- Totality: classification returns a member or ``None`` but never raises, for
  any string and either value of ``allow_relative``.
- Consistency: ``executable_path`` and ``executable_binding`` raise
  ``InvalidExecutableBindingError`` exactly when the classifier reports a
  rejection, and the error carries that rejection verbatim.
- Round trip: a valid value classifies as ``None`` again after normalization,
  and normalizing twice is idempotent.
- Resolution shape: resolving an absolute binding is the identity; resolving a
  relative binding composes it with the working directory and returns the join
  verbatim, so an absolute directory yields an absolute path and a relative one
  yields a relative path; resolving without a working directory preserves the
  binding's own spelling.
- Resolver invocation: a resolver is called exactly once per resolution, and
  its result is passed through unchanged.

Text witnesses for the four categories a generator can reach from string input
alone are covered here. ``NOT_FOUND`` and ``NOT_EXECUTABLE`` need filesystem
state, so their witnesses live in ``test_executable_binding.py``; its witness
table asserts coverage of the full enum, which is the check that fails when a
new category is added without a test.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from cuprum.executable_binding import (
    ExecutableBinding,
    InvalidExecutableBindingError,
    PathBindingRejection,
    classify_executable_path,
    executable_binding,
    executable_path,
    resolve_binding,
)
from cuprum.program import Program

PROGRAM = Program("tool")
"""Logical identity used by every generated binding."""

# A small alphabet carrying the boundary characters that matter: NUL, both
# separators, the parent-segment dot, and characters that are safe anywhere.
_FUZZ_ALPHABET = "ab./\\-\x00_ "
_FUZZ_TEXT = st.text(alphabet=_FUZZ_ALPHABET, max_size=12)
# A segment that can never be formed from rejection-triggering characters, so
# it composes cleanly into witness inputs.
_SAFE_SEGMENT = st.text(alphabet="abcXYZ0123_", min_size=1, max_size=5)
# A platform-native absolute anchor. On Windows a leading "/" without a drive
# is root-relative rather than absolute, so anchor with a drive there.
_ABSOLUTE_ANCHOR = "C:/" if os.name == "nt" else "/"
_SEGMENTS = st.lists(_SAFE_SEGMENT, min_size=1, max_size=4)


@st.composite
def _absolute_path(draw: st.DrawFn) -> str:
    """Compose a traversal-free path anchored at the platform's root."""
    return _ABSOLUTE_ANCHOR + "/".join(draw(_SEGMENTS))


@st.composite
def _relative_path(draw: st.DrawFn) -> str:
    """Compose a traversal-free relative path with at least one segment."""
    return "/".join(draw(_SEGMENTS))


@st.composite
def _dot_prefixed_path(draw: st.DrawFn) -> str:
    """Compose an explicit ``./``-prefixed relative path.

    The defect this feature fixes is specific to a single-component path
    prefixed by ``./``: :class:`~pathlib.PurePath` collapses ``"./tool"`` to
    ``"tool"``, erasing the marker that distinguishes a path from a bare name.
    The plain relative generator above always draws at least one ``/``, so it
    can never reach that boundary; this one does.

    Returns
    -------
    str
        A ``./``-prefixed path with exactly one trailing segment.
    """
    return f"./{draw(_SAFE_SEGMENT)}"


_ABSOLUTE_PATH = _absolute_path()
_RELATIVE_PATH = _relative_path()
_DOT_PREFIXED_PATH = _dot_prefixed_path()
# ``ExecutionContext`` accepts a relative working directory, and that spelling
# is where the double-anchoring defect lived: the resolution base and the spawn
# directory were the same relative string, so the child resolved a relative
# ``argv[0]`` against the directory it had already been placed in.
#
# This strategy draws a relative directory, but it does **not** reach that
# defect and must not be read as doing so. It feeds only the absolute-binding
# properties below, whose claim is that no working directory displaces an
# absolute binding; a static relative binding composed with a relative
# directory is covered by
# ``test_relative_binding_joins_a_relative_directory_verbatim``, which draws
# its own relative directory, and the execution-path defect is reached by the
# named execution regression rather than by any property here. The distinction
# matters because the augmentation above once looked like coverage of the
# defect it could not observe.
_CWD = st.one_of(st.none(), _ABSOLUTE_PATH, _RELATIVE_PATH)

# Inputs that provoke each category reachable from string input alone, paired
# with the category they must provoke. The filesystem-dependent categories are
# covered by the witness table in the named-example module.
_TEXT_WITNESSES = (
    (PathBindingRejection.EMPTY, "", True),
    (PathBindingRejection.EMPTY, "", False),
    (PathBindingRejection.NUL, "/opt/to\x00ol", True),
    (PathBindingRejection.NUL, "/opt/to\x00ol", False),
    (PathBindingRejection.PARENT_SEGMENT, "/opt/../bin", True),
    (PathBindingRejection.PARENT_SEGMENT, "/opt/../bin", False),
    (PathBindingRejection.DIRECTORY_ONLY, ".", True),
    (PathBindingRejection.DIRECTORY_ONLY, ".", False),
    (PathBindingRejection.TRAILING_SEPARATOR, "tool/", True),
    (PathBindingRejection.TRAILING_SEPARATOR, "tool/", False),
    (PathBindingRejection.NOT_ABSOLUTE, "bin/tool", False),
)


def test_text_witnesses_cover_every_text_reachable_category() -> None:
    """A category reachable from string input must have a witness here.

    ``NOT_FOUND`` and ``NOT_EXECUTABLE`` are excluded because they cannot be
    provoked by a string alone; the named-example module's witness table
    asserts coverage of the whole enum, so a newly added category still fails
    a test rather than slipping through both modules.
    """
    filesystem_only = {
        PathBindingRejection.NOT_FOUND,
        PathBindingRejection.NOT_EXECUTABLE,
    }
    covered = {rejection for rejection, _, _ in _TEXT_WITNESSES}
    assert covered == set(PathBindingRejection) - filesystem_only


@pytest.mark.parametrize(
    ("rejection", "raw", "allow_relative"),
    _TEXT_WITNESSES,
    ids=[
        f"{rejection.name}-{'relative' if allow_relative else 'absolute'}"
        for rejection, _, allow_relative in _TEXT_WITNESSES
    ],
)
def test_text_witnesses_provoke_their_category(
    rejection: PathBindingRejection,
    raw: str,
    *,
    allow_relative: bool,
) -> None:
    """Each witness provokes exactly the category it is paired with."""
    observed = classify_executable_path(raw, allow_relative=allow_relative)
    assert observed is rejection, (
        f"{raw!r} (allow_relative={allow_relative}) was expected to report "
        f"{rejection} but reported {observed}"
    )


@settings(max_examples=300)
@given(raw=_FUZZ_TEXT, allow_relative=st.booleans())
def test_classification_is_total(raw: str, *, allow_relative: bool) -> None:
    """Classification returns a member or ``None`` but never raises."""
    result = classify_executable_path(raw, allow_relative=allow_relative)
    assert result is None or isinstance(result, PathBindingRejection)


@settings(max_examples=300)
@given(raw=_FUZZ_TEXT, allow_relative=st.booleans())
def test_executable_path_matches_classification(
    raw: str,
    *,
    allow_relative: bool,
) -> None:
    """``executable_path`` raises exactly when classification reports a rejection."""
    rejection = classify_executable_path(raw, allow_relative=allow_relative)
    if rejection is None:
        assert isinstance(executable_path(raw, allow_relative=allow_relative), str)
        return
    with pytest.raises(InvalidExecutableBindingError) as exc_info:
        executable_path(raw, allow_relative=allow_relative)
    assert exc_info.value.reason is rejection
    assert str(rejection.value) in str(exc_info.value)


@settings(max_examples=300)
@given(raw=_FUZZ_TEXT, allow_relative=st.booleans())
def test_executable_binding_matches_classification(
    raw: str,
    *,
    allow_relative: bool,
) -> None:
    """``executable_binding`` raises the classified rejection, naming the program."""
    rejection = classify_executable_path(raw, allow_relative=allow_relative)
    if rejection is None:
        binding = executable_binding(PROGRAM, raw, allow_relative=allow_relative)
        assert binding.path is not None, "A static binding must carry its path"
        assert binding.resolver is None, "A static binding must not carry a resolver"
        return
    with pytest.raises(InvalidExecutableBindingError) as exc_info:
        executable_binding(PROGRAM, raw, allow_relative=allow_relative)
    error = exc_info.value
    assert error.program == PROGRAM, "The error must name the logical program"
    assert error.path == raw, "The error must quote the rejected path verbatim"
    assert error.reason is rejection, "The error must carry the classified reason"


@given(raw=_ABSOLUTE_PATH)
def test_absolute_paths_validate_and_normalize_idempotently(raw: str) -> None:
    """A traversal-free absolute path validates and normalizes stably."""
    assert classify_executable_path(raw, allow_relative=False) is None
    normalized = executable_path(raw)
    assert classify_executable_path(normalized, allow_relative=False) is None
    assert executable_path(normalized) == normalized, "Normalization must be idempotent"


@given(segments=st.lists(_SAFE_SEGMENT, min_size=1, max_size=3))
def test_relative_paths_pin_the_not_absolute_category(segments: list[str]) -> None:
    """A relative, NUL-free, traversal-free path is rejected as ``NOT_ABSOLUTE``."""
    raw = "/".join(segments)
    assert (
        classify_executable_path(raw, allow_relative=False)
        is PathBindingRejection.NOT_ABSOLUTE
    )


@given(prefix=_SAFE_SEGMENT, suffix=_SAFE_SEGMENT)
def test_parent_segments_pin_the_traversal_category(prefix: str, suffix: str) -> None:
    """A ``..`` segment is reported as a traversal, not as a relative path."""
    raw = f"/{prefix}/../{suffix}"
    assert (
        classify_executable_path(raw, allow_relative=True)
        is PathBindingRejection.PARENT_SEGMENT
    )


@given(prefix=_SAFE_SEGMENT, suffix=_SAFE_SEGMENT)
def test_nul_pins_the_nul_category(prefix: str, suffix: str) -> None:
    """A NUL byte outranks every other consideration."""
    raw = f"/{prefix}\x00{suffix}"
    assert (
        classify_executable_path(raw, allow_relative=False) is PathBindingRejection.NUL
    )


@given(raw=_FUZZ_TEXT.filter(lambda s: "\x00" in s))
def test_nul_character_is_always_rejected(raw: str) -> None:
    """Any NUL-bearing string is rejected under either policy."""
    assert (
        classify_executable_path(raw, allow_relative=True) is PathBindingRejection.NUL
    )


# --------------------------------------------------------------------------
# Resolution
# --------------------------------------------------------------------------


@given(path=_ABSOLUTE_PATH, cwd=_CWD)
def test_absolute_binding_resolves_to_itself(path: str, cwd: str | None) -> None:
    """A working directory never displaces an absolute binding."""
    binding = executable_binding(PROGRAM, path)
    assert resolve_binding(binding, cwd=cwd) == str(binding.path)


@given(path=_RELATIVE_PATH, cwd=_ABSOLUTE_PATH)
def test_relative_binding_resolves_inside_the_working_directory(
    path: str,
    cwd: str,
) -> None:
    """A relative binding under an absolute working directory becomes absolute.

    The assertion is exact equality with the composed path, not a prefix test:
    a resolution that returned some *other* executable under the same directory
    would satisfy "lives under ``cwd``" while sending the child somewhere the
    binding never named. Both sides are composed with ``Path`` so the comparison
    speaks the platform's own separator rather than this module's.
    """
    binding = executable_binding(PROGRAM, path, allow_relative=True)
    resolved = resolve_binding(binding, cwd=cwd)
    expected = str(Path(cwd) / str(binding.path))
    assert Path(resolved).is_absolute(), "A cwd-anchored resolution must be absolute"
    assert resolved == expected, (
        f"{resolved!r} must be exactly the anchored binding {expected!r}"
    )


@given(path=_RELATIVE_PATH, cwd=_RELATIVE_PATH)
def test_relative_binding_joins_a_relative_directory_verbatim(
    path: str,
    cwd: str,
) -> None:
    """A relative directory composes without being made absolute.

    This is the pure-helper side of the rule the execution path depends on, and
    it is deliberately the *opposite* claim to the property above: given a
    relative ``cwd``, ``resolve_binding`` joins and returns a relative result,
    because it is a pure join with no knowledge of where the process is running.
    Making the directory absolute is the execution path's job, performed once by
    ``_execution_cwd`` before resolution is called.

    Splitting the two keeps each contract falsifiable on its own. A single
    property over ``_CWD`` could still express both contracts by checking
    absoluteness conditionally on the spelling ``cwd`` drew, so the split is a
    choice rather than a necessity. It is the better one because each domain
    then gets its own run: inside one combined property the conditional
    assertion is only exercised when the generator happens to draw the spelling
    its branch needs, and a run that never draws it passes without testing that
    domain at all. With two properties the join is pinned relative and the
    anchoring is pinned separately, so neither can silently absorb the other's
    failure.

    What this cannot show is that any caller anchors *before* composing; that is
    an ordering property about callers, and it is witnessed end-to-end by
    ``test_a_relative_execution_cwd_anchors_a_relative_binding_once`` in the
    named-example module.
    """
    binding = executable_binding(PROGRAM, path, allow_relative=True)
    resolved = resolve_binding(binding, cwd=cwd)
    expected = str(Path(cwd) / str(binding.path))
    assert not Path(resolved).is_absolute(), (
        "A relative directory is joined, not anchored: the pure helper does not "
        "know where the process is running"
    )
    assert resolved == expected, (
        f"{resolved!r} must be exactly the joined binding {expected!r}"
    )


@given(path=_RELATIVE_PATH)
def test_relative_binding_without_a_cwd_stays_relative(path: str) -> None:
    """Without a working directory the binding's own spelling is preserved."""
    binding = executable_binding(PROGRAM, path, allow_relative=True)
    assert resolve_binding(binding, cwd=None) == str(binding.path)


@given(path=_ABSOLUTE_PATH, cwd=_CWD)
def test_resolution_is_idempotent(path: str, cwd: str | None) -> None:
    """Resolving the same binding twice yields the same executable."""
    binding = executable_binding(PROGRAM, path)
    assert resolve_binding(binding, cwd=cwd) == resolve_binding(binding, cwd=cwd)


@given(path=_ABSOLUTE_PATH, cwd=_CWD)
def test_resolver_is_invoked_once_per_resolution(
    path: str,
    cwd: str | None,
) -> None:
    """A lazy binding evaluates its resolver once per resolve, no more."""
    calls: list[int] = []

    def resolver() -> str:
        """Record each call so the count is observable."""
        calls.append(len(calls) + 1)
        return path

    binding = executable_binding(PROGRAM, resolver)
    assert resolve_binding(binding, cwd=cwd) == path, "A resolver owns its own result"
    assert calls == [1], "One resolution must invoke the resolver exactly once"


@given(path=_RELATIVE_PATH, cwd=_ABSOLUTE_PATH)
def test_resolver_result_is_not_anchored_by_cwd(path: str, cwd: str) -> None:
    """``cwd`` applies to a path binding, never to a resolver's own result."""
    binding = executable_binding(PROGRAM, lambda: path)
    assert resolve_binding(binding, cwd=cwd) == path


def test_binding_requires_exactly_one_source() -> None:
    """Constructing a binding with neither source is rejected."""
    with pytest.raises(ValueError, match="exactly one"):
        ExecutableBinding()


def test_binding_rejects_two_sources() -> None:
    """Constructing a binding with both sources is rejected."""
    with pytest.raises(ValueError, match="exactly one"):
        ExecutableBinding(path=executable_path("/bin/sh"), resolver=lambda: "/bin/sh")


@given(path=_ABSOLUTE_PATH)
def test_static_binding_exposes_only_its_path(path: str) -> None:
    """A path-backed binding never carries a resolver."""
    binding = executable_binding(PROGRAM, path)
    assert binding.path is not None
    assert binding.resolver is None


@given(raw=_ABSOLUTE_PATH)
def test_resolution_never_depends_on_the_host_working_directory(raw: str) -> None:
    """An absolute resolution is independent of the process's own directory."""
    binding = executable_binding(PROGRAM, raw)
    assert resolve_binding(binding, cwd=None) == resolve_binding(
        binding,
        cwd=str(Path.cwd()),
    )


# --------------------------------------------------------------------------
# Explicit-path intent survives normalization and reconstruction
# --------------------------------------------------------------------------


@given(path=_DOT_PREFIXED_PATH)
def test_a_dot_prefixed_path_keeps_a_separator_through_normalization(
    path: str,
) -> None:
    """``"./tool"`` normalizes to a spelling that still carries a separator.

    This is the namespace invariant at the heart of issue #831: a caller who
    spelled an explicit current-directory path must be able to tell, from the
    stored value alone, that the executable is a file rather than a name to
    look up on ``PATH``. ``PurePath("./tool").as_posix()`` is ``"tool"``, so a
    normalization that only re-spells the value violates this and turns the
    lookup into a different executable.
    """
    normalized = executable_path(path, allow_relative=True)
    assert "/" in normalized or normalized.startswith("."), (
        f"{path!r} normalized to {normalized!r}, losing its directory component"
    )
    assert not Path(normalized).is_absolute(), (
        "a relative input must not become absolute during normalization"
    )


@given(path=_DOT_PREFIXED_PATH, cwd=_CWD)
def test_a_dot_prefixed_binding_resolves_to_an_explicit_target(
    path: str,
    cwd: str | None,
) -> None:
    """Resolution keeps the explicit namespace under every directory policy.

    With a directory the target is anchored inside it; without one it keeps a
    separator so the child resolves it locally. Either way the resolved string
    is never a bare name, which is what stops ``PATH`` from deciding which
    executable runs.
    """
    binding = executable_binding(PROGRAM, path, allow_relative=True)
    resolved = resolve_binding(binding, cwd=cwd)

    def carries_a_separator(text: str) -> bool:
        """Report whether *text* has a separator under either spelling."""
        return "/" in text or "\\" in text

    if cwd is None:
        assert carries_a_separator(resolved) or resolved.startswith("."), (
            f"{path!r} with no cwd resolved to the bare name {resolved!r}"
        )
    else:
        assert carries_a_separator(resolved), (
            f"{path!r} under cwd {cwd!r} must anchor with a separator, got {resolved!r}"
        )


@given(path=_DOT_PREFIXED_PATH)
def test_normalizing_twice_preserves_the_explicit_namespace(path: str) -> None:
    """A second normalization neither restores nor loses the marker.

    The guide states plainly that a path-like which already discarded its
    spelling cannot have it recovered; the honest claim here is that the
    explicit spelling survives when it was present in the string handed in.
    """
    once = executable_path(path, allow_relative=True)
    twice = executable_path(once, allow_relative=True)
    assert twice == once, "Normalization must be idempotent on an explicit path"
    assert "/" in twice or twice.startswith("."), (
        f"re-normalizing {path!r} lost its directory component: {twice!r}"
    )


@given(segments=st.lists(_SAFE_SEGMENT, min_size=2, max_size=4))
def test_a_multi_component_relative_path_keeps_its_separator(
    segments: list[str],
) -> None:
    """A relative path with a directory component never becomes a bare name.

    The minimum of two segments is deliberate: a one-segment relative path is a
    bare name, which legitimately stays bare. This property is about the
    multi-component shape, which always carries a separator to preserve.
    """
    path = "/".join(segments)
    normalized = executable_path(path, allow_relative=True)
    assert "/" in normalized, (
        f"{path!r} normalized to {normalized!r}, losing its directory component"
    )


@given(path=_ABSOLUTE_PATH, cwd=_CWD)
def test_an_absolute_binding_is_never_relativised(path: str, cwd: str | None) -> None:
    """Normalizing and resolving an absolute path keeps it absolute."""
    normalized = executable_path(path)
    assert Path(normalized).is_absolute(), (
        f"an absolute path must stay absolute, got {normalized!r}"
    )
    binding = executable_binding(PROGRAM, normalized)
    assert Path(resolve_binding(binding, cwd=cwd)).is_absolute(), (
        "resolution must not relativise an absolute binding"
    )
