"""Path-intent classification for executable paths.

An executable string is selected in one of two namespaces: an *explicit path*
the operating system executes directly, or a *bare name* it may look up on
``PATH``. The distinction is decided by the spelling, not by whether the file
exists, and it must survive every normalization and reconstruction boundary —
``PurePath("./tool").as_posix()`` is ``"tool"``, which would otherwise read as a
bare name and send the child to a different executable.

This module owns that classification and the intent-preserving normalization
built on it. It is kept separate from :mod:`cuprum.executable_paths` so both
that module's validation vocabulary and :mod:`cuprum.executable_binding`'s
resolution can share one definition, and so neither public module grows past the
repository's per-module size ceiling by carrying the helpers itself.

Like the modules that use it, this one is pure: it reads no
:class:`~cuprum.context.CuprumContext` and consults the filesystem not at all.
"""

from __future__ import annotations

import os
import re
from pathlib import Path, PurePath

_WINDOWS_ABS_PATTERN = re.compile(r"^[A-Za-z]:[\\/]")


def is_windows_absolute(raw_value: str) -> bool:
    r"""Report whether *raw_value* uses a drive-letter absolute spelling.

    Returns
    -------
    bool
        ``True`` for a ``C:\\`` or ``C:/`` style prefix.
    """
    return bool(_WINDOWS_ABS_PATTERN.match(raw_value))


def host_separators() -> set[str]:
    """Return the separator characters this host treats as path syntax.

    Returns
    -------
    set[str]
        ``os.sep`` plus ``os.altsep`` when the platform defines one.
    """
    separators = {os.sep}
    if os.altsep:
        separators.add(os.altsep)
    return separators


def ends_with_separator(raw_value: str) -> bool:
    r"""Report whether *raw_value* ends with a path separator.

    A trailing separator names a directory, not a file. Backslash counts only
    for a drive-letter spelling or on Windows itself: on POSIX it is an
    ordinary filename character, so ``"tool\\"`` may legitimately name a file
    whose last character is a backslash.

    Returns
    -------
    bool
        ``True`` when the spelling ends with a directory separator.
    """
    separators = host_separators()
    if is_windows_absolute(raw_value):
        separators |= {"\\", "/"}
    return raw_value.endswith(tuple(sorted(separators)))


def carries_host_separator(raw_value: str) -> bool:
    """Report whether *raw_value* contains this host's path separator.

    Returns
    -------
    bool
        ``True`` when the spelling contains a host separator.
    """
    return any(separator in raw_value for separator in host_separators())


def names_explicit_path(raw_value: str) -> bool:
    r"""Report whether *raw_value* names an explicit filesystem location.

    An explicit location is one the operating system must *not* look up on
    ``PATH``: an absolute path, a relative path carrying a directory component,
    or a foreign drive-letter spelling. Everything else is an intentional bare
    name. The classification is made from the spelling before any lossy
    :mod:`pathlib` normalization, because ``PurePath("./tool").as_posix()`` is
    ``"tool"`` and would otherwise read as a bare name.

    A backslash is literal syntax only where the host or the drive-letter shape
    makes it so; on POSIX it can be an ordinary character in a filename.

    Returns
    -------
    bool
        ``True`` when the spelling names an explicit location, not a bare name.
    """
    if is_windows_absolute(raw_value):
        return True
    if carries_host_separator(raw_value):
        return True
    return Path(raw_value).is_absolute()


def normalize_preserving_intent(raw_value: str) -> str:
    """Normalize spelling without changing the path-or-bare-name namespace.

    The body is normalized with :class:`~pathlib.PurePath`, then an explicit
    relative path whose normalized form lost its directory component is given
    a ``"./"`` prefix back. A bare name is left bare, because that is an
    intentional ``PATH`` lookup rather than something to repair.

    Returns
    -------
    str
        The normalized spelling, keeping its path-or-bare-name namespace.
    """
    if is_windows_absolute(raw_value):
        # A drive-letter spelling stays verbatim: whether or not this host can
        # run it, it is an explicit location and must never read as a bare
        # name. Re-spelling it with this host's separator could change its
        # meaning, so the original text is preserved.
        return raw_value
    path = PurePath(raw_value)
    text = path.as_posix()
    if path.is_absolute() or not names_explicit_path(raw_value):
        return text
    if "/" in text:
        return text
    return f"./{text}"


__all__ = [
    "carries_host_separator",
    "ends_with_separator",
    "host_separators",
    "is_windows_absolute",
    "names_explicit_path",
    "normalize_preserving_intent",
]
