"""Sample and measurement records for the import-time harness.

The records are separated from the machinery that produces them so the
reporting and command-line modules can depend on the shapes without importing
the child-process runner.
"""

from __future__ import annotations

import dataclasses as dc
import statistics

__all__ = ["ImportMeasurement", "ImportSample"]


@dc.dataclass(frozen=True, slots=True)
class ImportSample:
    """One fresh-interpreter measurement of one import statement.

    Attributes
    ----------
    statement : str
        The import statement executed in the child.
    import_ms : float
        Wall time of the statement, measured in the child.
    total_ms : float
        Wall time of the whole child process, measured by the parent.
    modules : int
        Number of ``cuprum.*`` modules left in :data:`sys.modules` afterwards.
    """

    statement: str
    import_ms: float
    total_ms: float
    modules: int


@dc.dataclass(frozen=True, slots=True)
class ImportMeasurement:
    """The samples for one statement in one tree, with summary statistics.

    Attributes
    ----------
    label : str
        A human-readable name for the tree under test.
    root : str
        The import root on :data:`sys.path` the samples were taken from.
    statement : str
        The import statement the samples measured.
    samples : tuple[ImportSample, ...]
        Every accepted sample, in collection order.
    """

    label: str
    root: str
    statement: str
    samples: tuple[ImportSample, ...]

    @property
    def min_import_ms(self) -> float:
        """Fastest statement time observed.

        Returns
        -------
        float
            The smallest ``import_ms`` across the samples, in milliseconds.
        """
        return min(sample.import_ms for sample in self.samples)

    @property
    def median_import_ms(self) -> float:
        """Median statement time observed.

        Returns
        -------
        float
            The median ``import_ms`` across the samples, in milliseconds.
        """
        return statistics.median(sample.import_ms for sample in self.samples)

    @property
    def min_total_ms(self) -> float:
        """Fastest whole-process time observed.

        Returns
        -------
        float
            The smallest ``total_ms`` across the samples, in milliseconds.
        """
        return min(sample.total_ms for sample in self.samples)

    @property
    def median_total_ms(self) -> float:
        """Median whole-process time observed.

        Returns
        -------
        float
            The median ``total_ms`` across the samples, in milliseconds.
        """
        return statistics.median(sample.total_ms for sample in self.samples)

    @property
    def modules(self) -> int:
        """Module count observed, which is identical across samples.

        Returns
        -------
        int
            The ``cuprum.*`` module count every sample reported.

        Raises
        ------
        ValueError
            If the samples disagree, which means the tree under test is not
            deterministic and no comparison against it is meaningful.
        """
        counts = {sample.modules for sample in self.samples}
        if len(counts) != 1:
            msg = (
                f"{self.statement!r} imported an unstable module count "
                f"{sorted(counts)}; the tree is not deterministic and cannot "
                "be compared"
            )
            raise ValueError(msg)
        return counts.pop()
