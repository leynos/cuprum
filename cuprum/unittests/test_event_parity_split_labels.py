r"""The split classifier must label a boundary split as a boundary, not a line.

``classify`` labels a drawn chunk split as ``split-inside-line`` when neither
byte beside the split is the newline. Indexing ``bytes`` yields an ``int``, so a
comparison against ``b"\\n"`` is never equal: the first conjunct would always
hold and a split immediately after a newline would be mislabelled. ``find``
cannot catch that because it reaches the label through the same classifier.

These examples pin both sides of each boundary with the integer newline the
comparison must use, and they also assert the classifier that ``find`` relies
on, so a regression fails here rather than leaving a mislabelled class.
"""

from __future__ import annotations

import pytest

from tests.helpers.event_parity.property_inputs import _Case, classify


def _case(lines: tuple[str, ...], split: int | None) -> _Case:
    """Build a case that differs only in its lines and split point.

    Returns
    -------
    _Case
        A populated case, so ``classify`` reads the same inputs every time.
    """
    return _Case(
        lines=lines,
        split=split,
        hooks=("sync",),
        callback="absent",
        capture=True,
        echo=False,
        cwd="/prop/workdir",
        env=(("PARITY", "prop"),),
        env_mode="replace",
        resolved_path=None,
        capture_mode="text",
        pid=1,
        program="prop-program",
        argv=(),
        project="prop-project",
    )


@pytest.mark.parametrize(
    ("split", "expected"),
    [
        # "alpha\nbeta\n": index 5 is the newline, index 6 starts "beta".
        pytest.param(5, False, id="immediately-before-newline"),
        pytest.param(6, False, id="immediately-after-newline"),
        pytest.param(3, True, id="inside-the-first-line"),
        pytest.param(8, True, id="inside-the-second-line"),
    ],
)
def test_a_split_is_inside_a_line_only_between_two_non_newline_bytes(
    split: int,
    expected: bool,
) -> None:
    """A split at either side of a newline is a boundary, not inside a line."""
    labels = classify(_case(("alpha\n", "beta\n"), split))

    assert ("split-inside-line" in labels) is expected, (
        f"a split at offset {split} of 'alpha\\nbeta\\n' must be "
        f"{'inside a line' if expected else 'on a line boundary'}; got {labels}"
    )


def test_a_split_after_a_newline_is_not_labelled_inside_a_line() -> None:
    r"""The exact regression: ``bytes`` indexing yields an int, not ``b"\n"``.

    Before the fix the first conjunct was always true, so this split after the
    newline was labelled inside a line. Pinning it here means the same error
    cannot return unnoticed by the ``find`` reachability test.
    """
    payload = b"alpha\nbeta\n"
    split = payload.index(b"\n") + 1

    labels = classify(_case(("alpha\n", "beta\n"), split))

    assert "split-inside-line" not in labels, (
        f"a split at {split}, just after the newline, must not be labelled "
        f"inside a line; got {labels}"
    )
