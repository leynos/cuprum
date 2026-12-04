"""Expanded-size and member-count ceilings for artefact extraction.

The HTTP layer bounds compressed bytes only; these limits bound the expanded
output that the streaming reader may produce, both per member and across the
whole archive. ``ExpansionBudget`` enforces the ceilings while streaming.
"""

from __future__ import annotations

import dataclasses as dc

# GitHub caps the compressed artefact download at 64 MiB. A benchmark baseline
# is a handful of small JSON files, so the expanded budget stays deliberately
# modest: one member may reach the compressed cap, the whole archive may reach
# four times that, and an archive may declare at most 1024 entries.
_MAX_EXPANDED_MEMBER_BYTES = 64 * 1024 * 1024
_MAX_EXPANDED_ARCHIVE_BYTES = 4 * _MAX_EXPANDED_MEMBER_BYTES
_MAX_ARCHIVE_MEMBERS = 1024


@dc.dataclass(frozen=True, slots=True)
class ArchiveLimits:
    """Expanded-size and member-count ceilings for artefact extraction.

    Attributes
    ----------
    max_member_bytes : int
        Largest expanded size permitted for a single archive member, in bytes.
    max_total_bytes : int
        Largest total expanded size permitted across the archive, in bytes.
    max_members : int
        Largest number of archive entries permitted.

    Examples
    --------
    >>> import io
    >>> import pathlib
    >>> import tempfile
    >>> import zipfile
    >>> from benchmarks._artefact_archive import extract_artefact_archive
    >>> buffer = io.BytesIO()
    >>> with zipfile.ZipFile(buffer, "w") as archive:
    ...     _ = archive.writestr("baseline.json", "{}")
    >>> with tempfile.TemporaryDirectory() as tmp:
    ...     extracted = extract_artefact_archive(
    ...         archive_bytes=buffer.getvalue(),
    ...         output_dir=pathlib.Path(tmp),
    ...         limits=ArchiveLimits(max_member_bytes=1024, max_members=4),
    ...     )
    >>> [path.name for path in extracted]
    ['baseline.json']
    """

    max_member_bytes: int = _MAX_EXPANDED_MEMBER_BYTES
    max_total_bytes: int = _MAX_EXPANDED_ARCHIVE_BYTES
    max_members: int = _MAX_ARCHIVE_MEMBERS


@dc.dataclass(slots=True)
class ExpansionBudget:
    """Track observed expansion against the configured ceilings.

    Create one counter per extraction and share it across the archive's
    members; each member's running total is passed to :meth:`consume`.

    Attributes
    ----------
    limits : ArchiveLimits
        Ceilings enforced for the extraction.
    total_bytes : int
        Expanded bytes accepted so far across the extraction.
    """

    limits: ArchiveLimits
    total_bytes: int = 0

    def consume(
        self,
        *,
        member_name: str,
        member_bytes: int,
        chunk_bytes: int,
    ) -> None:
        """Charge one chunk, raising on a per-member or aggregate overrun.

        Parameters
        ----------
        member_name : str
            Member name used in the rejection message.
        member_bytes : int
            Expanded bytes written so far for the member, including this chunk.
        chunk_bytes : int
            Bytes in the chunk being charged.

        Raises
        ------
        ValueError
            If the member or archive exceeds its expanded-byte ceiling. The
            counters are not advanced when this raises.
        """
        if member_bytes > self.limits.max_member_bytes:
            msg = (
                f"archive member {member_name!r} exceeds "
                f"{self.limits.max_member_bytes} expanded bytes"
            )
            raise ValueError(msg)
        if self.total_bytes + chunk_bytes > self.limits.max_total_bytes:
            msg = f"archive expanded size exceeds {self.limits.max_total_bytes} bytes"
            raise ValueError(msg)
        self.total_bytes += chunk_bytes
