"""Write one session-evidence record into a requested directory.

Evidence is a diagnostic, so every failure here is reported once and swallowed:
a full disk must not fail a suite that would otherwise pass. The write is
atomic — a temporary file in the destination directory renamed into place — so
an interrupted run leaves either the previous artefact or a complete new one,
never a truncated record that a later analysis would read as a real measurement.

The destination is named by :data:`tests.helpers.pytest_session_evidence.
EVIDENCE_ENV`; this module only turns a finished record into a file.
"""

from __future__ import annotations

import typing as typ

from scripts.atomic_write import write_json

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

__all__ = ("record_path", "write_record")


def record_path(directory: pth.Path, invocation_id: str) -> pth.Path:
    """Return the file name a record is written to.

    Parameters
    ----------
    directory : pathlib.Path
        Destination directory.
    invocation_id : str
        The record's identifier.

    Returns
    -------
    pathlib.Path
        The path the record occupies once written.
    """
    return directory / f"pytest-evidence-{invocation_id}.json"


def write_record(
    directory: pth.Path, record: cabc.Mapping[str, object]
) -> pth.Path | None:
    """Write one record atomically into ``directory``.

    The write goes to a temporary file in the same directory and is then
    renamed, so an interrupted run leaves either the previous artefact or a
    complete new one. A failure to write is reported once and swallowed, since
    a diagnostic must not fail the suite it describes.

    Parameters
    ----------
    directory : pathlib.Path
        Destination directory, created if it does not exist.
    record : collections.abc.Mapping of str to object
        The record to serialize as JSON.

    Returns
    -------
    pathlib.Path or None
        The written path, or ``None`` when the write failed.
    """
    invocation_id = str(record.get("invocation_id", "unknown"))
    destination = record_path(directory, invocation_id)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        write_json(destination, record)
    except OSError as error:
        print(f"cuprum pytest evidence: could not write to {directory}: {error}")
        return None
    return destination
