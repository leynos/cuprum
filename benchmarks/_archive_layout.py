"""Lexical destination policy for artefact archive members.

Member names arrive from an untrusted archive. A name may escape the output
directory, repeat another member, differ only by case, use a Windows-equivalent
spelling (a trailing dot or space, a drive qualifier, or an alternate data
stream), or use a file where another member expects a directory. The policy is
lexical and runs on every host, so an archive accepted on a case-sensitive
filesystem cannot become ambiguous when its output is consumed on another
platform.

Names are validated from ``ZipInfo.orig_filename`` before the output directory
or staging directory exists. Reservation checking resolves each destination
after the output lock is held, so a symlink alias of the publication lock entry
is rejected before staging.
"""

from __future__ import annotations

import dataclasses as dc
import pathlib as pth
import typing as typ
import unicodedata

from benchmarks._artefact_lock import LockReservation, require_lock_path_unclaimed

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_MEMBER_ESCAPES = "archive member path escapes output directory: {name!r}"
_MEMBER_COLLIDES = (
    "archive member {name!r} collides with an earlier member {earlier!r} ({reason})"
)
_MEMBER_NON_PORTABLE = "archive member {name!r} has a non-portable component {part!r}"
_MEMBER_BACKSLASH = "archive member name contains a backslash: {name!r}"
_MEMBER_NUL = "archive member name contains a NUL byte: {name!r}"
_MEMBER_RESERVED = "archive member claims the reserved artefact lock path: {name!r}"
_DUPLICATE_NAME = "duplicate member name"
_CASE_COLLISION = "case-insensitive collision"
_FILE_REPLACES_DIRECTORY = "file member replaces a directory"
_DIRECTORY_REPLACES_FILE = "directory record replaces a file"


@dc.dataclass(frozen=True, slots=True)
class OutputTarget:
    """The resolved output root and the names reserved at it.

    Attributes
    ----------
    root : pathlib.Path
        Resolved directory that receives the extraction.
    reservation : benchmarks._artefact_lock.LockReservation
        Root filenames reserved for the publication lock.
    """

    root: pth.Path
    reservation: LockReservation


@dc.dataclass(frozen=True, slots=True)
class MemberPath:
    """A validated archive member and its normalized relative path.

    Attributes
    ----------
    archive_name : str
        Member name exactly as recorded in the archive.
    parts : tuple[str, ...]
        Normalized path components below the output root.
    is_directory : bool
        Whether the record names a directory rather than a file.
    """

    archive_name: str
    parts: tuple[str, ...]
    is_directory: bool


def _reject(name: str, message: str, **fields: str) -> typ.NoReturn:
    """Raise *message* formatted with the offending member and fields."""
    raise ValueError(message.format(name=name, **fields))


def _reject_collision(name: str, earlier: str, reason: str) -> typ.NoReturn:
    """Reject a member name that conflicts with an earlier member."""
    msg = _MEMBER_COLLIDES.format(name=name, earlier=earlier, reason=reason)
    raise ValueError(msg)


def _reject_non_portable(name: str, part: str) -> typ.NoReturn:
    """Reject a member component that another platform would alias."""
    _reject(name, _MEMBER_NON_PORTABLE, part=part)


#: Characters Win32 rejects in a filename, plus the C0 control range.
_WINDOWS_FORBIDDEN = frozenset('<>:"|?*') | {chr(code) for code in range(0x20)}

#: Device names Win32 reserves, mirroring CPython's ``_WIN_RESERVED_NAMES``.
#: ``PureWindowsPath.is_reserved`` holds this table but was removed in 3.13,
#: so the policy is restated here to behave the same on every supported
#: interpreter.
_WINDOWS_RESERVED_NAMES = frozenset(
    {"AUX", "CON", "CONIN$", "CONOUT$", "NUL", "PRN"}
    | {f"COM{digit}" for digit in "123456789¹²³"}
    | {f"LPT{digit}" for digit in "123456789¹²³"},
)


def _is_windows_ambiguous_component(part: str) -> bool:
    """Return whether Windows would name *part* differently, or cannot name it."""
    # Win32 strips trailing dots and spaces, reserves device names (including
    # names with an extension, a trailing space, console aliases, and
    # superscript digits), and rejects the characters in `_WINDOWS_FORBIDDEN`,
    # so a spelling it would merge or refuse must not reach a destination.
    return (
        part != part.rstrip(" .")
        or bool(_WINDOWS_FORBIDDEN.intersection(part))
        or _is_windows_reserved_name(part)
    )


def _is_windows_reserved_name(part: str) -> bool:
    """Return whether Win32 reserves *part*, mirroring CPython's rule."""
    # A trailing space or an extension does not lift the reservation, and Win32
    # compares the stem case-insensitively.
    stem = part.partition(".")[0].rstrip(" ")
    return stem.upper() in _WINDOWS_RESERVED_NAMES


def _member_parts(name: str) -> tuple[str, ...]:
    """Split a raw member name into normalized components, rejecting escapes."""
    # The raw checks run before any path object normalizes the name, so a NUL,
    # a backslash, or an absolute prefix is reported as written.
    if "\x00" in name:
        _reject(name, _MEMBER_NUL)
    if "\\" in name:
        _reject(name, _MEMBER_BACKSLASH)
    if name.startswith("/"):
        _reject(name, _MEMBER_ESCAPES)
    parts: list[str] = []
    for part in pth.PurePosixPath(name).parts:
        if part in {"", "."}:
            continue
        if part == "..":
            _reject(name, _MEMBER_ESCAPES)
        if _is_windows_ambiguous_component(part):
            _reject_non_portable(name, part)
        parts.append(part)
    return tuple(parts)


def _folded_component(part: str) -> str:
    """Return the case-insensitive identity of one path component."""
    return unicodedata.normalize("NFC", part).casefold()


def _collision_reason(earlier: str, name: str) -> str:
    """Return the reason two member names share a folded key."""
    if _member_parts(earlier) == _member_parts(name):
        return _DUPLICATE_NAME
    return _CASE_COLLISION


#: Root node id in the layout trie.
_ROOT_ID = 0


@dc.dataclass(slots=True)
class _DirectoryNode:
    """One directory component in the layout trie."""

    spelling: str
    name: str
    explicit: str | None = None


@dc.dataclass(slots=True)
class _LayoutIndex:
    """Track file and directory identities in a component trie.

    Children are keyed by their parent's node id and their folded component,
    so the index never retains a joined prefix string per ancestor. A single
    long member name therefore cannot force quadratic key storage.
    """

    nodes: list[_DirectoryNode] = dc.field(
        default_factory=lambda: [_DirectoryNode("", "")]
    )
    # (parent node id, folded component) -> child node id.
    children: dict[tuple[int, str], int] = dc.field(default_factory=dict)
    # (parent node id, folded leaf) -> archive member name that owns the file.
    files: dict[tuple[int, str], str] = dc.field(default_factory=dict)

    def register_file(self, *, parts: tuple[str, ...], name: str) -> None:
        """Register a file member and the directories its path implies."""
        parent = _ROOT_ID
        for part in parts[:-1]:
            parent = self._enter_directory(parent, part, name=name)
        leaf = (parent, _folded_component(parts[-1]))
        self._require_file_slot(leaf, name)
        self.files[leaf] = name

    def register_directory(self, *, parts: tuple[str, ...], name: str) -> None:
        """Register a directory record and every ancestor it implies."""
        parent = _ROOT_ID
        for part in parts:
            parent = self._enter_directory(parent, part, name=name)
        self._mark_explicit(parent, name=name)

    def _enter_directory(self, parent: int, part: str, *, name: str) -> int:
        """Return the child directory node, creating it or rejecting a clash."""
        key = (parent, _folded_component(part))
        earlier = self.files.get(key)
        if earlier is not None:
            _reject_collision(name, earlier, _DIRECTORY_REPLACES_FILE)
        node_id = self.children.get(key)
        if node_id is None:
            node = _DirectoryNode(spelling=part, name=name)
            self.nodes.append(node)
            node_id = len(self.nodes) - 1
            self.children[key] = node_id
        elif self.nodes[node_id].spelling != part:
            _reject_collision(name, self.nodes[node_id].name, _CASE_COLLISION)
        return node_id

    def _require_file_slot(self, key: tuple[int, str], name: str) -> None:
        """Reject a file member whose path already names a file or directory."""
        earlier = self.files.get(key)
        if earlier is not None:
            _reject_collision(name, earlier, _collision_reason(earlier, name))
        node_id = self.children.get(key)
        if node_id is not None:
            _reject_collision(
                name,
                self.nodes[node_id].name,
                _FILE_REPLACES_DIRECTORY,
            )

    def _mark_explicit(self, node_id: int, *, name: str) -> None:
        """Reject a duplicate directory record, allowing an implied directory."""
        node = self.nodes[node_id]
        if node.explicit is not None:
            # A differing spelling is rejected by _enter_directory first, so a
            # record that reaches here duplicates the earlier one exactly. The
            # earlier member named here is the first *explicit* claimant, not
            # whichever member first implied the directory.
            _reject_collision(name, node.explicit, _DUPLICATE_NAME)
        node.explicit = name


def _register_member(
    index: _LayoutIndex,
    *,
    name: str,
    parts: tuple[str, ...],
    is_directory: bool,
) -> None:
    """Register one member, rejecting an empty file path."""
    if is_directory:
        index.register_directory(parts=parts, name=name)
        return
    if not parts:
        # A file record with no components would name the root itself.
        _reject(name, _MEMBER_ESCAPES)
    index.register_file(parts=parts, name=name)


def plan_member_paths(
    member_names: cabc.Iterable[str],
) -> tuple[MemberPath, ...]:
    """Validate raw member names and reject ambiguous archive layouts.

    Parameters
    ----------
    member_names : collections.abc.Iterable[str]
        Raw member names in archive order, including directory records.

    Returns
    -------
    tuple[MemberPath, ...]
        Validated members in archive order.

    Raises
    ------
    ValueError
        If a member escapes the root, is non-portable, duplicates or folds onto
        an earlier name, or disagrees about whether a path is a directory.
    """  # ruff: ignore[docstring-extraneous-exception] - the public extractor surfaces this contract.
    index = _LayoutIndex()
    planned: list[MemberPath] = []
    for name in member_names:
        parts = _member_parts(name)
        is_directory = name.endswith("/")
        _register_member(index, name=name, parts=parts, is_directory=is_directory)
        planned.append(
            MemberPath(
                archive_name=name,
                parts=parts,
                is_directory=is_directory,
            )
        )
    return tuple(planned)


def _resolve_destination(destination: pth.Path, name: str) -> pth.Path:
    """Resolve a member destination, reporting a symlink loop as invalid."""
    try:
        return destination.resolve()
    except RuntimeError as exc:
        # Python 3.12 raises RuntimeError for a symlink loop rather than
        # OSError, so report the member as an invalid destination instead of
        # leaking the interpreter-specific failure.
        msg = f"archive member destination is a symlink loop: {name!r}"
        raise ValueError(msg) from exc


def require_lexical_reservation_clear(
    *,
    reservation: LockReservation,
    members: cabc.Iterable[MemberPath],
) -> None:
    """Reject members whose root component names the reserved lock entry.

    This check is purely lexical and needs no output root, so callers can run
    it before creating the output directory.

    Parameters
    ----------
    reservation : benchmarks._artefact_lock.LockReservation
        Root filenames reserved for the publication lock.
    members : collections.abc.Iterable[MemberPath]
        Validated archive members.

    Raises
    ------
    ValueError
        If a member's root component names the reserved lock entry.
    """  # ruff: ignore[docstring-extraneous-exception] - the public extractor surfaces this contract.
    for member in members:
        if not member.parts:
            continue
        if reservation.claims_root(member.parts[0]):
            _reject(member.archive_name, _MEMBER_RESERVED)


def require_reserved_paths_clear(
    *,
    target: OutputTarget,
    members: cabc.Iterable[MemberPath],
) -> None:
    """Reject members that claim the reserved publication-lock entry.

    The lexical root component is checked independently of resolution, so a
    reserved name is rejected even when an existing symlink initially points
    outside the output root. A destination that resolves inside the root is
    also checked after following links, which catches symlink aliases.

    Parameters
    ----------
    target : OutputTarget
        Resolved output root and its reserved names.
    members : collections.abc.Iterable[MemberPath]
        Validated archive members.

    Raises
    ------
    ValueError
        If a member names or resolves to the reserved lock entry.
    """  # ruff: ignore[docstring-extraneous-exception] - the public extractor surfaces this contract.
    for member in members:
        if member.parts:
            _require_member_reservation_clear(target, member)


def _require_member_reservation_clear(
    target: OutputTarget,
    member: MemberPath,
) -> None:
    """Reject one member that names or resolves to a reserved path."""
    if target.reservation.claims_root(member.parts[0]):
        _reject(member.archive_name, _MEMBER_RESERVED)
    destination = target.root.joinpath(*member.parts)
    resolved = _resolve_destination(destination, member.archive_name)
    if not _is_within(target.root, resolved):
        # A file member's escape is reported by the publication preflight,
        # which owns the "not a regular file" diagnostic. A directory record
        # emits no staged output, so publication never examines it; reject
        # that escape here.
        if member.is_directory:
            _reject(member.archive_name, _MEMBER_ESCAPES)
        return
    require_lock_path_unclaimed(
        output_root=target.root,
        archive_name=member.archive_name,
        destination=resolved,
        reservation=target.reservation,
    )


def _is_within(root: pth.Path, candidate: pth.Path) -> bool:
    """Return whether *candidate* is *root* or one of its descendants."""
    return candidate == root or root in candidate.parents
