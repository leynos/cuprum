"""Read the estate toggle through the placement reader.

`vars.UBICLOUD_RUNNERS == 'off'` is an operator switch; the lane's own guard
still decides who is hosted, so the reader must describe the same placement
with or without it.
"""

from __future__ import annotations

import pytest

from tests.helpers import ci_placement as reader

OWNED = "ubicloud-standard-2"
HOSTED = "ubuntu-latest"
HOSTED_EXPRESSION = (
    f"${{{{ ({reader.FORK_FIELD} || {reader.AUTHOR_FIELD} == 'dependabot[bot]') "
    f"&& '{HOSTED}' || '{OWNED}' }}}}"
)


def _declare(monkeypatch: pytest.MonkeyPatch, declared: dict[str, object]) -> None:
    """Make the reader see one synthetic job declaration."""
    monkeypatch.setattr(reader, "job", lambda *_: declared)


def test_the_toggle_is_read_through_in_both_positions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read `vars.UBICLOUD_RUNNERS == 'off'` as absent, alone or inside a guard.

    The toggle is an operator switch; the lane's own guard still decides who is
    hosted, so the reading must match the same lane without it.
    """
    toggle = "vars.UBICLOUD_RUNNERS == 'off'"
    guarded = (
        f"${{{{ ({toggle} || {reader.FORK_FIELD} || {reader.AUTHOR_FIELD} == "
        f"'dependabot[bot]') && '{HOSTED}' || '{OWNED}' }}}}"
    )
    _declare(monkeypatch, {"runs-on": guarded, "steps": []})
    inside = reader.placement("w.yml", "j")
    expected = _read(monkeypatch, HOSTED_EXPRESSION)
    assert inside == expected, f"toggle inside a guard read as {inside!r}"
    alone = f"${{{{ {toggle} && '{HOSTED}' || '{OWNED}' }}}}"
    _declare(monkeypatch, {"runs-on": alone, "steps": []})
    placed = reader.placement("w.yml", "j")
    assert placed.kind == "literal", f"a lone toggle read as {placed.kind}"
    assert placed.owned == OWNED, f"owned arm was {placed.owned!r}"


def _read(monkeypatch: pytest.MonkeyPatch, declared: str) -> reader.Placement:
    """Return the reading of one synthetic declaration."""
    _declare(monkeypatch, {"runs-on": declared, "steps": []})
    return reader.placement("w.yml", "j")


@pytest.mark.parametrize(
    "declared",
    [
        pytest.param(
            f"${{{{ (vars.UBICLOUD_RUNNERS == 'off'\n|| {reader.FORK_FIELD}) "
            f"&& '{HOSTED}' || '{OWNED}' }}}}",
            id="break-after-the-toggle-comparison",
        ),
        pytest.param(
            f"${{{{ (vars.UBICLOUD_RUNNERS == 'off' ||\n{reader.FORK_FIELD}) "
            f"&& '{HOSTED}' || '{OWNED}' }}}}",
            id="break-after-the-toggle-operator",
        ),
        pytest.param(
            f"${{{{ vars.UBICLOUD_RUNNERS == 'off'\n&& '{HOSTED}' || '{OWNED}' }}}}",
            id="break-inside-the-lone-toggle",
        ),
    ],
)
def test_a_line_break_around_the_toggle_is_still_refused(
    monkeypatch: pytest.MonkeyPatch, declared: str
) -> None:
    """Refuse a break that the toggle rewrite could otherwise have removed."""
    _declare(monkeypatch, {"runs-on": declared, "steps": []})
    with pytest.raises(AssertionError, match="line break"):
        reader.placement("w.yml", "j")
