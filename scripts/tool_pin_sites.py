"""The pin model: canonical tool names, derived literal sites, and errors.

``scripts/tool_pins.py`` reads and validates pins, and ``scripts/sync_tool_pins``
rewrites the derived literals. This module holds the data model both need so
each stays within the module size limit.
"""

from __future__ import annotations

import dataclasses
import re
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

#: Repository-relative files the pin model reads.
PYPROJECT = "pyproject.toml"
LOCKFILE = "uv.lock"

#: The leading distribution name of a PEP 508 requirement string.
_REQUIREMENT_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def normalized_name(requirement: str) -> str | None:
    """Return the leading distribution name of a requirement, PEP 503 normalized.

    The full requirement is not validated: only the leading distribution name
    is read, and any specifier or marker after it is ignored.

    Parameters
    ----------
    requirement:
        A PEP 508 requirement string, such as ``ruff==0.16.4``.

    Returns
    -------
    str or None
        The normalized distribution name, or ``None`` when the text does not
        begin with a valid name.
    """
    match = _REQUIREMENT_NAME_RE.match(requirement)
    if match is None:
        return None
    return re.sub(r"[-_.]+", "-", match.group(1)).lower()


class PinError(RuntimeError):
    """A pin declaration is missing, malformed or ambiguous."""


@dataclasses.dataclass(frozen=True, slots=True)
class Drift:
    """One site whose value differs from the canonical pin."""

    location: str
    expected: str
    found: str


@dataclasses.dataclass(frozen=True, slots=True)
class Site:
    """One derived literal that must mirror a canonical pin.

    Attributes
    ----------
    relative_path:
        Repository-relative file holding the literal.
    label:
        Human-readable name used in diagnostics.
    pattern:
        Multiline pattern whose ``value`` group is the literal to compare.
    validator:
        Optional extra structural check run on the one matched declaration.
    """

    relative_path: str
    label: str
    pattern: re.Pattern[str]
    validator: cabc.Callable[[re.Match[str]], None] | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class ToolPin:
    """A canonical tool pin and the derived sites that must follow it."""

    name: str
    sites: tuple[Site, ...]


def _makefile_site(name: str) -> Site:
    """Return the Makefile ``NAME ?= value`` site for one variable."""

    def _refuse_multi_token(match: re.Match[str]) -> None:
        """Refuse a multi-token default; Make keeps the first assignment."""
        value = match.group("value")
        if any(character.isspace() for character in value):
            msg = f"Makefile {name}: a default must be one token, found {value!r}"
            raise PinError(msg)

    return Site(
        relative_path="Makefile",
        label=f"Makefile {name}",
        pattern=re.compile(
            rf"^(?P<prefix>[ ]*{re.escape(name)}[ \t]*\?=[ \t]*)"
            rf"(?P<value>[^#\r\n]*?)(?P<suffix>[ \t]*(?:#.*)?\r?)$",
            re.MULTILINE,
        ),
        validator=_refuse_multi_token,
    )


def _workflow_site(name: str) -> Site:
    """Return the single-quoted workflow ``env`` site for one variable."""
    return Site(
        relative_path=".github/workflows/ci.yml",
        label=f"ci.yml {name}",
        pattern=re.compile(
            rf"^(?P<prefix>[ \t]*{re.escape(name)}:\s*')(?P<value>[^']+)"
            rf"(?P<suffix>'[ \t]*\r?)$",
            re.MULTILINE,
        ),
    )


#: The maturin version is a workflow-level ``env`` literal in the wheel
#: workflow and the default of the composite action's ``maturin-version``
#: input. Both are bound to the same canonical pin.
_MATURIN_WORKFLOW_SITE = Site(
    relative_path=".github/workflows/build-wheels.yml",
    label="build-wheels.yml MATURIN_VERSION",
    pattern=re.compile(
        r'^(?P<prefix>[ \t]*MATURIN_VERSION:\s*")(?P<value>[^"]+)'
        r'(?P<suffix>"[ \t]*\r?)$',
        re.MULTILINE,
    ),
)

_ACTION_INPUT_BLOCK_RE = re.compile(
    r"^  maturin-version:\r?\n(?:    [^\n]*\n)*",
    re.MULTILINE,
)


def _require_one_action_default(match: re.Match[str]) -> None:
    """Refuse a ``maturin-version`` block carrying more than one default."""
    block = _ACTION_INPUT_BLOCK_RE.search(match.string)
    if block is None:
        return
    defaults = re.findall(r'^    default: "', block.group(0), re.MULTILINE)
    if len(defaults) != 1:
        msg = (
            ".github/actions/build-wheels/action.yml: the maturin-version "
            f"default must appear exactly once, found {len(defaults)}"
        )
        raise PinError(msg)


_MATURIN_ACTION_SITE = Site(
    relative_path=".github/actions/build-wheels/action.yml",
    label="build-wheels action maturin-version default",
    pattern=re.compile(
        r"^(?P<prefix>  maturin-version:\r?\n(?:    [^\n]*\n)*?    default: \")"
        r'(?P<value>[^"]+)'
        r'(?P<suffix>"[ \t]*\r?)$',
        re.MULTILINE,
    ),
    validator=_require_one_action_default,
)

#: The canonical tool pins with derived literals. Ruff is deliberately absent:
#: its Make default is resolved from ``pyproject.toml`` at run time, so it has
#: no derived literal and only its canonical and lock entries are validated.
TOOLS: tuple[ToolPin, ...] = (
    ToolPin(
        name="ty",
        sites=(_makefile_site("TY_VERSION"), _workflow_site("TY_VERSION")),
    ),
    ToolPin(
        name="maturin",
        sites=(_MATURIN_WORKFLOW_SITE, _MATURIN_ACTION_SITE),
    ),
)
