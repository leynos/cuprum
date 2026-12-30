"""Read Cuprum's canonical tool pins and the derived sites that mirror them.

``pyproject.toml``'s ``dev`` dependency group is the one authoritative
declaration of the Ruff, ty and maturin versions Cuprum develops and builds
with. Several executable build inputs cannot read that file: the Makefile
defaults, the workflow-level ``env`` pins, and the composite action's
``maturin-version`` default are plain Make or YAML text. This module holds the
canonical reader and the site table shared by the ``check`` and ``sync``
commands, including the structural rules each site must satisfy.

Ruff has no derived site: the Makefile resolves its version from the manifest
at run time. ``canonical_pin`` serves that lookup and the other single-tool
readers, while this module still validates Ruff's manifest declaration and its
``uv.lock`` entry.

``uv.lock`` is deliberately not rewritten here. uv owns the lockfile and
resolving it can also move unrelated transitive packages, so the reader only
reports an outstanding lock entry as drift that ``uv lock`` must resolve.
"""

from __future__ import annotations

import re
import tomllib
import typing as typ

from scripts.tool_pin_sites import (
    LOCKFILE,
    PYPROJECT,
    TOOLS,
    Drift,
    PinError,
    Site,
    normalized_name,
)

if typ.TYPE_CHECKING:
    from pathlib import Path

#: Every tool whose declaration and lock entry this module validates.
CANONICAL_TOOLS: tuple[str, ...] = ("ruff", "ty", "maturin")


def _read_utf8(path: Path) -> str:
    """Read a file as UTF-8, naming it in any decoding failure."""
    try:
        return path.read_bytes().decode("utf-8")
    except OSError as error:
        msg = f"cannot read {path}: {error}"
        raise PinError(msg) from error
    except UnicodeDecodeError as error:
        msg = f"{path} is not valid UTF-8: {error}"
        raise PinError(msg) from error


def _load_toml(path: Path) -> dict[str, object]:
    """Parse one repository file as TOML, naming it in any failure."""
    try:
        document = tomllib.loads(_read_utf8(path))
    except tomllib.TOMLDecodeError as error:
        msg = f"{path.name} is not valid TOML: {error}"
        raise PinError(msg) from error
    return document


def _dev_group(root: Path) -> list[str]:
    """Return the pyproject dev dependency strings."""
    groups = _load_toml(root / PYPROJECT).get("dependency-groups")
    if not isinstance(groups, dict):
        msg = f"{PYPROJECT} must declare a dependency-groups table"
        raise PinError(msg)
    dev = typ.cast("dict[str, object]", groups).get("dev")
    if not isinstance(dev, list) or not all(isinstance(item, str) for item in dev):
        msg = f"{PYPROJECT} dev group must list requirement strings, found {dev!r}"
        raise PinError(msg)
    return typ.cast("list[str]", dev)


def canonical_pin(root: Path, tool: str) -> str:
    """Read one tool's exact pin from the repository manifest.

    Parameters
    ----------
    root:
        Repository root holding ``pyproject.toml``.
    tool:
        Distribution name, one of :data:`CANONICAL_TOOLS`.

    Returns
    -------
    str
        The exact version declared for *tool* in the dev group.

    Raises
    ------
    PinError
        If *tool* is not a canonical tool, is declared zero times or more than
        once, or its declaration is not an exact ``name==X.Y.Z`` requirement.
    """
    if tool not in CANONICAL_TOOLS:
        msg = f"{PYPROJECT}: {tool!r} is not a canonical tool pin"
        raise PinError(msg)
    requirements = _dev_group(root)
    return _exact_pin(tool, requirements)


def canonical_pins(root: Path) -> dict[str, str]:
    """Read the exact Ruff, ty and maturin pins from the dev group.

    Parameters
    ----------
    root:
        Repository root holding ``pyproject.toml``.

    Returns
    -------
    dict[str, str]
        Canonical version per tool name.

    Raises
    ------
    PinError
        If a tool is declared zero times or more than once, or its declaration
        is not an exact ``name==X.Y.Z`` requirement.
    """  # ruff: ignore[docstring-extraneous-exception] - raised by the pin readers this delegates to
    requirements = _dev_group(root)
    return {tool: _exact_pin(tool, requirements) for tool in CANONICAL_TOOLS}


def _exact_pin(tool: str, requirements: list[str]) -> str:
    """Return one tool's version, refusing a duplicate or inexact declaration."""
    declarations = [
        requirement
        for requirement in requirements
        if normalized_name(requirement) == tool
    ]
    if len(declarations) != 1:
        msg = (
            f"{PYPROJECT}: expected exactly one {tool} requirement in "
            f"the dev group, found {declarations!r}"
        )
        raise PinError(msg)
    declaration = declarations[0]
    match = re.fullmatch(rf"{re.escape(tool)}==(\d+\.\d+\.\d+)", declaration.strip())
    if match is None:
        msg = (
            f"{PYPROJECT}: {tool} must be pinned as an exact "
            f"'{tool}==X.Y.Z' release, found {declaration!r}"
        )
        raise PinError(msg)
    return match.group(1)


def read_text(root: Path, relative: str) -> str:
    """Read one repository-relative file as UTF-8.

    Parameters
    ----------
    root:
        Repository root.
    relative:
        Repository-relative path of the file to read.

    Returns
    -------
    str
        The file's decoded text.

    Raises
    ------
    PinError
        If the file cannot be read or is not valid UTF-8.
    """  # ruff: ignore[docstring-extraneous-exception] - raised by the reader this delegates to
    return _read_utf8(root / relative)


def match_site(text: str, site: Site) -> re.Match[str]:
    """Return a site's one match, refusing absent or ambiguous declarations.

    Parameters
    ----------
    text:
        The full text of the file holding the site.
    site:
        The derived literal's declaration rule.

    Returns
    -------
    re.Match[str]
        The single match whose ``value`` group holds the literal.

    Raises
    ------
    PinError
        If the site's declaration is absent, ambiguous or structurally
        malformed.
    """
    matches = list(site.pattern.finditer(text))
    if len(matches) != 1:
        msg = (
            f"{site.relative_path}: expected exactly one {site.label} "
            f"declaration, found {len(matches)}"
        )
        raise PinError(msg)
    if site.validator is not None:
        site.validator(matches[0])
    return matches[0]


def sites_by_file() -> dict[str, list[tuple[Site, str]]]:
    """Group every derived site by the file that holds it."""
    grouped: dict[str, list[tuple[Site, str]]] = {}
    for tool in TOOLS:
        for site in tool.sites:
            grouped.setdefault(site.relative_path, []).append((site, tool.name))
    return grouped


def derived_drift(root: Path, pins: dict[str, str]) -> list[Drift]:
    """Return every derived literal that differs from its canonical pin."""
    drifts: list[Drift] = []
    for tool in TOOLS:
        for site in tool.sites:
            text = read_text(root, site.relative_path)
            value = match_site(text, site).group("value")
            if value != pins[tool.name]:
                drifts.append(Drift(site.label, pins[tool.name], value))
    return drifts


def _locked_version(packages: list[object], tool: str) -> str:
    """Return one package's locked version, refusing an absent or duplicate entry."""
    versions = [
        entry.get("version")
        for entry in packages
        if isinstance(entry, dict) and entry.get("name") == tool
    ]
    if len(versions) != 1:
        msg = (
            f"{LOCKFILE}: expected exactly one package entry for "
            f"{tool}, found {len(versions)}"
        )
        raise PinError(msg)
    locked = versions[0]
    if not isinstance(locked, str):
        msg = f"{LOCKFILE}: {tool} must carry a string version"
        raise PinError(msg)
    return locked


def lock_drift(root: Path, pins: dict[str, str]) -> list[Drift]:
    """Return lock entries that already disagree with the canonical pins."""
    packages = _load_toml(root / LOCKFILE).get("package")
    if not isinstance(packages, list):
        msg = f"{LOCKFILE} must declare a package list"
        raise PinError(msg)
    drifts: list[Drift] = []
    for tool in CANONICAL_TOOLS:
        locked = _locked_version(packages, tool)
        if locked != pins[tool]:
            drifts.append(Drift(f"{LOCKFILE} {tool}", pins[tool], locked))
    return drifts


def check_pins(root: Path) -> list[Drift]:
    """Return every drifted site without writing any file.

    Parameters
    ----------
    root:
        Repository root.

    Returns
    -------
    list[Drift]
        Empty when every derived input and lock entry agrees with the
        canonical pins.

    Raises
    ------
    PinError
        If a canonical pin or a site declaration is missing, malformed or
        ambiguous.
    """  # ruff: ignore[docstring-extraneous-exception] - raised by the pin readers this delegates to
    pins = canonical_pins(root)
    return [*derived_drift(root, pins), *lock_drift(root, pins)]
