"""Translate produced session evidence into the records the analysis reads.

The pytest plugin and the offline analysis were written against different
shapes: the plugin writes ``collected``, ``outcomes`` and reason mappings, while
a run record needs ``node_ids`` and the workflow facts a session cannot know.
This module is the single place that translation happens, so the two shapes
cannot drift apart unnoticed.

A schema version 2 session lists each node once in ``collected`` and carries a
``collected_counts`` mapping holding each node's genuine count. The adapter
rebuilds ``node_ids`` from those counts, so a node the suite really collected
twice stays twice and the fidelity comparison still detects a duplicate
collection, while the worker count no longer multiplies anything. A version 1
document, whose ``collected`` list already carried its multiplicity, is read as
it was written.
"""

from __future__ import annotations

import typing as typ

from scripts.pytest_layout_loader import (
    EvidenceError,
    _is_string_map,
    _session_field_message,
)
from scripts.pytest_layout_records import RunRecord

if typ.TYPE_CHECKING:
    import collections.abc as cabc

__all__ = ("SessionIdentity", "run_record_from_session")

#: The session schema version that states collection multiplicity separately
#: from the node-ID list. Earlier documents carry it by repeating list entries.
_COUNTS_SCHEMA_VERSION = 2


class SessionIdentity(typ.NamedTuple):
    """The workflow facts a session-evidence document does not record.

    Attributes
    ----------
    run_id : str
        The workflow run the session belongs to.
    layout : str
        ``baseline`` or ``consolidated``.
    python_version : str
        The interpreter leg.
    cache_state : str
        ``warm``, ``cold`` or ``scratch-cold``.
    step_seconds : float or None
        The `Run tests` step's wall time.
    job_seconds : float or None
        The whole job's wall time.
    runner_label : str or None
        The runner the job executed on.
    toolchain : str or None
        A fingerprint of the toolchain and lockfile.
    """

    run_id: str
    layout: str
    python_version: str
    cache_state: str
    step_seconds: float | None = None
    job_seconds: float | None = None
    runner_label: str | None = None
    toolchain: str | None = None


def run_record_from_session(
    session: cabc.Mapping[str, object],
    identity: SessionIdentity,
) -> RunRecord:
    """Build a run record from one session-evidence document.

    The plugin that produces these documents and the loader that reads them
    were written against different shapes: the plugin writes ``collected``,
    ``outcomes``, ``skip_reasons`` and ``xfail_reasons``, while a run record
    needs ``node_ids`` and the pairing keys. This adapter is the single place
    that translation happens, so the two cannot drift apart unnoticed.

    ``node_ids`` keeps the suite's genuine multiplicity, because that is what
    the fidelity comparison uses to detect a duplicate collection. A version 2
    document states it in ``collected_counts``; a version 1 document states it
    by repeating an entry in ``collected``.

    Parameters
    ----------
    session : collections.abc.Mapping of str to object
        One decoded session-evidence document.
    identity : SessionIdentity
        The workflow facts a session document does not carry: which run it
        belongs to, which layout and interpreter leg produced it, the cache
        state, the job timings and the runner and toolchain fingerprints.

    Returns
    -------
    RunRecord
        The translated record.

    Raises
    ------
    EvidenceError
        If the session's collected, count or reason fields are not the shapes
        the plugin writes, or a version 2 document omits its counts. Reporting
        the field is more useful than a later comparison that silently treats
        a mapping as empty.
    """  # ruff: ignore[docstring-extraneous-exception] - EvidenceError propagates from the field helpers.
    node_ids = _node_ids(session)
    return RunRecord(
        run_id=identity.run_id,
        layout=identity.layout,
        python_version=identity.python_version,
        cache_state=identity.cache_state,
        step_seconds=identity.step_seconds,
        job_seconds=identity.job_seconds,
        node_ids=node_ids,
        exit_status=int(typ.cast("int", session.get("exit_status", 0))),
        failed=int(typ.cast("int", session.get("exit_status", 0))) != 0,
        outcomes=_session_pairs(session, "outcomes"),
        skip_reasons=_session_pairs(session, "skip_reasons"),
        xfail_reasons=_session_pairs(session, "xfail_reasons"),
        runner_label=identity.runner_label,
        toolchain=identity.toolchain,
    )


def _session_pairs(
    session: cabc.Mapping[str, object], key: str
) -> tuple[tuple[str, str], ...]:
    """Return one session mapping field as sorted pairs."""
    raw = session.get(key, {})
    if not _is_string_map(raw):
        raise EvidenceError(_session_field_message(key))
    return tuple(sorted(typ.cast("dict[str, str]", raw).items()))


def _node_ids(session: cabc.Mapping[str, object]) -> tuple[str, ...]:
    """Return the collected nodes with the multiplicity the producer recorded.

    A version 1 document repeats a truly duplicated node in ``collected``. A
    version 2 document lists each node once there and states the real count in
    ``collected_counts``, so its ``node_ids`` are expanded from those counts.
    Reading a version 2 document's flat list as if it carried multiplicity
    would erase a genuine duplicate; reading a missing counts field as empty
    would erase the whole suite, which is why a version 2 document that omits
    the field is refused rather than defaulted.

    Counts are honoured whenever the field is present, not only when the
    document declares version 2. A producer that wrote counts has stated the
    multiplicity explicitly, and ignoring that statement in favour of a flat
    list would understate it.

    Parameters
    ----------
    session : collections.abc.Mapping of str to object
        One decoded session-evidence document.

    Returns
    -------
    tuple of str
        Node IDs repeated according to their genuine collection count.

    Raises
    ------
    EvidenceError
        If ``collected`` is not a list of strings, or ``collected_counts`` is
        malformed or absent where a version 2 document requires it.
    """
    collected = session.get("collected", [])
    if not isinstance(collected, list) or not all(
        isinstance(node, str) for node in collected
    ):
        raise EvidenceError(_session_field_message("collected"))
    decoded = typ.cast("list[str]", collected)
    counts = session.get("collected_counts")
    if counts is None:
        _require_counts_when_declared(session)
        return tuple(decoded)
    return _expanded_from_counts(counts, decoded)


def _require_counts_when_declared(session: cabc.Mapping[str, object]) -> None:
    """Refuse a version 2 document that carries no counts field.

    Parameters
    ----------
    session : collections.abc.Mapping of str to object
        One decoded session-evidence document whose ``collected_counts`` is
        absent.

    Raises
    ------
    EvidenceError
        If the document declares version 2 or later, where the missing field
        means the genuine multiplicity cannot be known.
    """
    version = session.get("schema_version")
    declared = isinstance(version, int) and not isinstance(version, bool)
    if declared and typ.cast("int", version) >= _COUNTS_SCHEMA_VERSION:
        raise EvidenceError(_session_field_message("collected_counts"))


def _expanded_from_counts(
    counts: object, collected: cabc.Sequence[str]
) -> tuple[str, ...]:
    """Expand a document's node IDs by their recorded counts.

    Parameters
    ----------
    counts : object
        The document's ``collected_counts`` field, still undecoded.
    collected : Sequence of str
        Its ``collected`` list, already checked to be strings.

    Returns
    -------
    tuple of str
        Node IDs repeated according to their genuine collection count.

    Raises
    ------
    EvidenceError
        If the counts do not describe exactly the collected nodes with positive
        integer counts, or ``collected`` itself repeats a node. A counts-bearing
        document states multiplicity in the counts, so a repeated entry in its
        flat list is malformed evidence rather than a genuine duplicate: reading
        both would multiply the node by the count and inflate the multiset.
    """
    if not _is_count_map(counts):
        raise EvidenceError(_session_field_message("collected_counts"))
    decoded = typ.cast("dict[str, int]", counts)
    if set(decoded) != set(collected) or len(decoded) != len(collected):
        raise EvidenceError(_counts_mismatch_message())
    return tuple(node for node in collected for _ in range(decoded[node]))


def _is_count_map(value: object) -> bool:
    """Return whether ``value`` maps node IDs to positive integers."""
    if not isinstance(value, dict):
        return False
    return all(_is_positive_count(count) for count in value.values()) and all(
        isinstance(node, str) for node in value
    )


def _is_positive_count(value: object) -> bool:
    """Return whether ``value`` is a positive integer, excluding booleans."""
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _counts_mismatch_message() -> str:
    """Return the refusal text for counts that do not describe the collection."""
    return (
        "collected_counts does not describe exactly the collected node IDs, so "
        "the genuine multiplicity is unknown"
    )
