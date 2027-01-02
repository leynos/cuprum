"""Typed, validated settings and the activation gate for the Actions sink.

The module normalizes the keyword options ``GitHubActionsSink`` accepts,
rejects non-boolean framing toggles, and decides whether a sink may frame
output at all: ``_sink_is_active`` activates on ``force`` or on
``GITHUB_ACTIONS == "true"``, and reads the live environment on every call so
a reused sink observes a changed one. It also carries the internal
``_Annotation`` bundle and the optional ``leases`` registry, which
``GitHubActionsSession`` passes to ``cuprum/sinks/_github_actions_lease.py``
so sessions on one destination share a lease.
"""

from __future__ import annotations

import dataclasses as dc
import os
import typing as typ

if typ.TYPE_CHECKING:
    from cuprum.redaction import RedactionPolicy
    from cuprum.sinks._github_actions_lease import _StopCommandLeases


@dc.dataclass(frozen=True, slots=True)
class _Annotation:
    """Carry the failure annotation title and the independent framing toggles."""

    label: str
    bounded: bool = False
    emit_group: bool = True
    emit_annotation: bool = True


class _GitHubActionsSinkOptionsKwargs(typ.TypedDict, total=False):
    """Keyword-compatible settings accepted by ``GitHubActionsSink``."""

    title: str | None
    force: bool
    emit_group: bool
    emit_annotation: bool
    argv_title: bool
    redaction: RedactionPolicy | None
    leases: _StopCommandLeases | None


@dc.dataclass(frozen=True, slots=True)
class _GitHubActionsSinkOptions:
    """Normalized immutable settings for one GitHub Actions sink."""

    title: str | None = None
    force: bool = False
    emit_group: bool = True
    emit_annotation: bool = True
    argv_title: bool = False
    redaction: RedactionPolicy | None = None
    leases: _StopCommandLeases | None = None


def _normalize_github_actions_sink_options(
    options: _GitHubActionsSinkOptionsKwargs,
) -> _GitHubActionsSinkOptions:
    """Build immutable options and validate the workflow command toggles."""
    settings = _GitHubActionsSinkOptions(**options)
    _reject_non_bool("emit_group", settings.emit_group)
    _reject_non_bool("emit_annotation", settings.emit_annotation)
    _reject_non_bool("argv_title", settings.argv_title)
    return settings


def _reject_non_bool(name: str, value: object) -> None:
    """Reject a value that is not the documented ``bool`` for a toggle."""
    if not isinstance(value, bool):
        msg = f"{name} must be a bool, got {value!r}"
        raise TypeError(msg)


_GITHUB_ACTIONS_ENV = "GITHUB_ACTIONS"
_GITHUB_ACTIONS_TRUE = "true"


def _sink_is_active(*, force: bool) -> bool:
    """Report whether a sink may frame output in the current environment."""
    # A reused sink must observe environment changes between runs.
    return force or os.environ.get(_GITHUB_ACTIONS_ENV) == _GITHUB_ACTIONS_TRUE
