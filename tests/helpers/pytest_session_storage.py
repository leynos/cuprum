"""Locate and write the session-evidence records the plugin produces.

The pytest plugin in `tests.helpers.pytest_session_evidence` decides *what* a
record says; this module decides *where* it goes and how it reaches disk. The
split keeps each module under the repository's size limit without dividing one
claim across two files: the plugin owns the hooks and the record's contents, and
this module owns the destination and the durability rule.

A blank destination is treated as no destination. A workflow that interpolates
an unset variable would otherwise name the working directory and scatter
records through the checkout.

A failed write is reported once and swallowed. Evidence is a diagnostic, so it
must never turn a green suite red; a full disk failing the build would make the
instrumentation more dangerous than the problem it studies.
"""

from __future__ import annotations

import os
import pathlib as pth
import typing as typ

from scripts.atomic_write import write_json

if typ.TYPE_CHECKING:
    import collections.abc as cabc

__all__ = ("EVIDENCE_ENV", "evidence_directory", "record_path", "write_record")

#: The variable that turns the plugin on. An empty or absent value leaves the
#: suite untouched, so a caller opts in per step rather than globally.
EVIDENCE_ENV = "CUPRUM_PYTEST_EVIDENCE_DIR"


def evidence_directory() -> pth.Path | None:
    """Return the configured evidence directory, or ``None`` when disabled.

    Returns
    -------
    pathlib.Path or None
        The directory named by :data:`EVIDENCE_ENV`, or ``None`` when the
        variable is unset or blank. A blank value is treated as absent so a
        workflow that interpolates an unset variable does not create a record
        in the working directory.
    """
    configured = os.environ.get(EVIDENCE_ENV, "").strip()
    return pth.Path(configured) if configured else None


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
