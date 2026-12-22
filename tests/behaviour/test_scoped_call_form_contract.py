"""Reject the retired keyword-scope call form in tracked files."""

from __future__ import annotations

import stat
import typing as typ
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from cuprum import GIT, ExecutionContext, sh
from tests.behaviour._retired_call_scan import (
    KEYWORD,
    _detect_retired_keyword,
    _passes_retired_keyword,
    _prefilter_clears_text,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

ROOT = Path(__file__).resolve().parents[2]

# The whole-repository scan below shells out to `git ls-files` and then reads
# the text of every tracked file, so its cost tracks both the repository size
# and how loaded the host is: about 7 s on a quiet host, but over the 30 s
# global timeout on the instrumented, two-thread coverage runner or on a loaded
# developer machine. It is the scan itself that needs the time, not a slow
# operation under test, so it gets its own budget rather than the suite's.
SCAN_TIMEOUT_SECONDS = 120

_FULLWIDTH_OFFSET = 0xFEE0
_MATHEMATICAL_BOLD_LOWER_OFFSET = 0x1D41A - ord("a")


def _fullwidth(text: str) -> str:
    """Return ``text`` with ASCII letters and punctuation in fullwidth forms."""
    return "".join(
        chr(ord(char) + _FULLWIDTH_OFFSET) if "!" <= char <= "~" else char
        for char in text
    )


def _compat_spellings(token: str) -> st.SearchStrategy[str]:
    """Return a strategy drawing NFKC-equivalent spellings of an ASCII token."""
    choices = [
        st.sampled_from((
            char,
            chr(ord(char) + _FULLWIDTH_OFFSET),
            chr(ord(char) + _MATHEMATICAL_BOLD_LOWER_OFFSET)
            if "a" <= char <= "z"
            else char,
        ))
        for char in token
    ]
    return st.builds("".join, st.tuples(*choices))


def _tracked_files() -> list[Path]:
    """Return every tracked regular file below the repository root."""
    result = sh.make(GIT)("ls-files", "-z").run_sync(context=ExecutionContext(cwd=ROOT))
    assert result.ok, f"git ls-files failed: {result.stderr}"
    paths: list[Path] = []
    uninspectable: list[str] = []
    for name in result.stdout.split("\0"):
        if not name:
            continue
        path = ROOT / name
        try:
            mode = path.stat().st_mode
        except OSError:
            uninspectable.append(name)
            continue
        if stat.S_ISREG(mode):
            paths.append(path)
    assert not uninspectable, f"cannot inspect tracked paths: {uninspectable}"
    return paths


def _read_tracked_text(path: Path) -> str:
    """Return ``path``'s text without letting an I/O failure pass unnoticed.

    A tracked file that is not valid UTF-8 is still scanned rather than
    skipped: the retired keyword is ASCII, so replacement characters cannot
    hide it. Read errors propagate with the offending path intact.

    Returns
    -------
    str
        The file's text, with undecodable bytes replaced.
    """
    return path.read_bytes().decode("utf-8", errors="replace")


def _retired_call_offenders(paths: cabc.Iterable[Path]) -> list[str]:
    """Return the repository-relative paths whose text uses the retired form."""
    return [
        str(path.relative_to(ROOT))
        for path in paths
        if _passes_retired_keyword(_read_tracked_text(path))
    ]


@pytest.mark.parametrize(
    ("source", "is_retired"),
    [
        pytest.param(
            "scoped(" + KEYWORD + "=mate.allowlist)", True, id="leading-keyword"
        ),
        pytest.param(
            "scoped(catalogue=CATALOGUE, " + KEYWORD + "=mate.allowlist)",
            True,
            id="keyword-after-catalogue",
        ),
        pytest.param(
            "scoped(\n    catalogue=CATALOGUE,\n    " + KEYWORD + "=m,\n)",
            True,
            id="keyword-on-its-own-line",
        ),
        pytest.param(
            'scoped(catalogue=build(")"), ' + KEYWORD + "=mate.allowlist)",
            True,
            id="parenthesis-inside-a-string",
        ),
        pytest.param(
            "usage: scoped(" + KEYWORD + "=mate.allowlist) in prose",
            True,
            id="text-that-is-not-a-python-module",
        ),
        pytest.param(
            "the runner's scoped(" + KEYWORD + "=m) isn't ok",
            True,
            id="apostrophe-after-a-word-ending-in-a-prefix-letter",
        ),
        pytest.param(
            "call f(x, r" + "'scoped(" + KEYWORD + "=m)')",
            False,
            id="real-prefixed-literal-at-a-token-start",
        ),
        pytest.param(
            'usage: scoped(catalogue=build(")"), ' + KEYWORD + "=mate.allowlist)",
            True,
            id="text-with-parenthesis-inside-a-string",
        ),
        pytest.param(
            "from cuprum import scoped as scope\nscope(" + KEYWORD + "=mate.allowlist)",
            True,
            id="imported-alias",
        ),
        pytest.param(
            "import cuprum\ncuprum.scoped(" + KEYWORD + "=mate.allowlist)",
            True,
            id="qualified-module",
        ),
        pytest.param(
            "import cuprum as c\nc.scoped(" + KEYWORD + "=mate.allowlist)",
            True,
            id="qualified-aliased-module",
        ),
        pytest.param(
            'usage: f"{scoped(' + KEYWORD + '=mate.allowlist)}"',
            True,
            id="f-string-replacement-field",
        ),
        pytest.param(
            'usage: f"{scoped(ScopeConfig(' + KEYWORD + '=m))}"',
            False,
            id="f-string-with-nested-scope-config",
        ),
        pytest.param(
            "import other\nother.scoped(" + KEYWORD + "=mate.allowlist)",
            False,
            id="unrelated-module",
        ),
        pytest.param(
            "scoped(ScopeConfig(" + KEYWORD + "=mate.allowlist))",
            False,
            id="nested-scope-config",
        ),
        pytest.param(
            "scoped(catalogue=build(" + KEYWORD + "))", False, id="nested-call"
        ),
        pytest.param(
            "scoped(" + KEYWORD + "  # why\n    =mate.allowlist)",
            True,
            id="comment-before-the-equals-sign",
        ),
        pytest.param(
            "scoped(" + _fullwidth(KEYWORD) + "=m)",
            True,
            id="nfkc-normalized-keyword",
        ),
        pytest.param(
            _fullwidth("scoped") + "(catalogue=CATALOGUE, " + KEYWORD + "=m)",
            True,
            id="nfkc-normalized-callee",
        ),
        pytest.param(
            "scoped(" + KEYWORD + " \\\n    =mate.allowlist)",
            True,
            id="line-continuation-before-the-equals-sign",
        ),
        pytest.param("scoped(catalogue=CATALOGUE)", False, id="current-form"),
    ],
)
def test_retired_keyword_detection(source: str, is_retired: bool) -> None:
    """Detect the retired keyword only among ``scoped()``'s direct arguments."""
    detected = _passes_retired_keyword(source)
    assert detected is is_retired, f"{source!r}: detected {detected}"


@given(
    callee=_compat_spellings("scoped"),
    keyword=_compat_spellings(KEYWORD),
    retired=st.booleans(),
)
def test_the_prefilter_never_clears_text_the_detector_reports(
    callee: str, keyword: str, retired: bool
) -> None:
    """The fast prefilter must retain any text the full detector flags."""
    argument = f"{keyword}=m" if retired else "catalogue=CATALOGUE"
    text = f"value = {callee}({argument})"
    detected = _detect_retired_keyword(text)
    assert detected is retired, f"{text!r}: full detector found {detected}"
    if detected:
        assert not _prefilter_clears_text(text), (
            f"the prefilter cleared detected text {text!r}"
        )
        assert _passes_retired_keyword(text), (
            f"the prefilter hid a detected call in {text!r}"
        )


@pytest.mark.timeout(SCAN_TIMEOUT_SECONDS)
def test_no_tracked_file_passes_allowlist_directly_to_scoped() -> None:
    """No tracked file calls ``scoped()`` with a bare ``allowlist=`` keyword."""
    offenders = _retired_call_offenders(_tracked_files())
    assert not offenders, (
        "the retired keyword-scope call form remains in: " + ", ".join(offenders)
    )
