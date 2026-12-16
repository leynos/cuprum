"""Documentation contracts for capture decoding, environment, and group policy.

Three behaviours a downstream launcher must get right are stated in the users'
guide but easy to lose in a later edit: the default capture decoding, the
provenance of "empty" under ``EnvMode.REPLACE``, and the coupling between
``ProcessGroupPolicy.OWN_GROUP`` and session leadership. Each contract is
asserted against the published section, so a rewrite that drops the clause
fails here rather than in a downstream postmortem.

The clauses name the code the guide describes — ``UTF-8``, ``errors="replace"``,
``locale.getencoding()``, ``start_new_session=True`` — because a vague sentence
cannot be checked mechanically. Where the guide states the behaviour by
contrast, the contrast is asserted too.
"""

from __future__ import annotations

import re

import pytest

from tests.helpers import (
    extract_markdown_subsection,
    fenced_line_indexes,
    read_users_guide,
)
from tests.helpers.docs import assert_documents

# Prose clauses are checked against normalized text: rewrapping a paragraph or
# changing `_emphasis_` to `*emphasis*` must not fail a contract that is about
# what the guide says. Inline code keeps its exact form, because a renamed API
# is exactly the drift these tests exist to catch — `start_new_session` must not
# normalize to `startnewsession`.
# The shared helper parses CommonMark fences: opener indentation, closer length,
# and list-item containers. Reusing it keeps one parser in the repository rather
# than a second, weaker one here. It does not strip block-quote markers, which
# are transparent to fence rules, so that prefix goes first — measuring
# indentation relative to the quote is what those rules call for anyway.
_QUOTE_PREFIX = re.compile(r"^ {0,3}> ?", re.MULTILINE)


def _strip_fences(text: str) -> str:
    """Return *text* with every fenced block replaced by a newline.

    Block-quote markers are removed first, because fence rules are relative to
    the quote. That loses one thing the scanner needs: a fence inside a quote
    ends where the quote does, even with no closer. So the scan runs per quote
    run — each contiguous stretch of quoted or unquoted lines — and an unclosed
    fence cannot reach past the end of its own run.

    Returns
    -------
    str
        The text with fenced lines replaced by blank lines.
    """
    line_quote = [line.lstrip().startswith(">") for line in text.split("\n")]
    unquoted = _QUOTE_PREFIX.sub("", text).split("\n")
    kept: list[str] = []
    start = 0
    while start < len(line_quote):
        run_quote = line_quote[start]
        end = start
        while end < len(line_quote) and line_quote[end] == run_quote:
            end += 1
        chunk = "\n".join(unquoted[start:end])
        fenced = fenced_line_indexes(chunk)
        kept.extend(
            "\n" if index in fenced else line
            for index, line in enumerate(unquoted[start:end])
        )
        start = end
    return "\n".join(kept)


_CODE = re.compile(r"(`[^`\n]+`)")
_EMPHASIS = re.compile(r"(?<!\*)\*([^*\n]+)\*(?!\*)|(?<!_)_([^_\n]+)_(?!_)")
_WHITESPACE = re.compile(r"\s+")


def _strip_emphasis(segment: str) -> str:
    """Remove Markdown emphasis markers from a prose segment."""
    return _EMPHASIS.sub(lambda m: m.group(1) or m.group(2) or "", segment)


def _normalized_prose(section: str) -> str:
    """Return *section* with fences, emphasis markers, and wrapping removed.

    Inline code spans are set aside before emphasis is stripped, so an
    identifier containing underscores survives unchanged. Fenced blocks are
    dropped entirely: a clause satisfied only inside an example is not a
    statement the surrounding prose makes.

    Returns
    -------
    str
        The section's prose, normalized for a substring comparison.
    """
    # Whitespace is collapsed first: an emphasis span can wrap across a source
    # line, and the pattern deliberately does not match a newline.
    prose = _WHITESPACE.sub(" ", _strip_fences(section))
    parts = _CODE.split(prose)
    # Every odd part is an inline code span and is left alone.
    prose = "".join(
        part if index % 2 else _strip_emphasis(part) for index, part in enumerate(parts)
    )
    return _WHITESPACE.sub(" ", prose).strip()


def assert_prose(section: str, term: str) -> None:
    """Assert *section* states *term*, ignoring wrapping and emphasis markers."""
    normalized = _normalized_prose(section)
    wanted = _WHITESPACE.sub(" ", term).strip()
    if wanted not in normalized:
        msg = f"Missing documentation clause: {term!r}"
        raise AssertionError(msg)


_DECODING_HEADING = "Decoding captured output"
_ENVIRONMENT_HEADING = "Choose how a child environment is composed"
_SESSION_HEADING = "Choose between descendant reclamation and the terminal"


@pytest.fixture(scope="module")
def users_guide() -> str:
    """Load the users' guide once per module."""
    return read_users_guide()


@pytest.fixture(scope="module")
def decoding_section(users_guide: str) -> str:
    """Load the capture-decoding section."""
    return extract_markdown_subsection(users_guide, heading=_DECODING_HEADING, level=3)


@pytest.fixture(scope="module")
def environment_section(users_guide: str) -> str:
    """Load the environment-composition section."""
    return extract_markdown_subsection(
        users_guide, heading=_ENVIRONMENT_HEADING, level=3
    )


@pytest.fixture(scope="module")
def session_section(users_guide: str) -> str:
    """Load the descendant-reclamation-versus-terminal section."""
    return extract_markdown_subsection(users_guide, heading=_SESSION_HEADING, level=4)


def test_normalized_prose_preserves_inline_identifiers() -> None:
    """Underscores inside inline code are identifier text, not emphasis."""
    normalized = _normalized_prose("Set `start_new_session=True` and _then_ wrap.")
    assert "`start_new_session=True`" in normalized, (
        "an inline identifier must survive normalization unchanged"
    )
    assert "then wrap" in normalized, "prose emphasis must still be stripped"


@pytest.mark.parametrize(
    "section",
    [
        "```text\nUTF-8\n```",
        "~~~text\nUTF-8\n~~~",
        "   ```text\nUTF-8\n   ```",
        "  ~~~text\nUTF-8\n  ~~~",
        # A closer longer than its opener still closes the block.
        "~~~text\nUTF-8\n~~~~",
        "```text\nUTF-8\n````",
        # A closer that is too short, or the wrong character, does not, so the
        # clause stays inside code either way.
        "````text\nUTF-8\n```",
        "~~~text\nUTF-8\n```",
        # A closing fence may be indented at most three spaces; four is content,
        # so the block stays open and the clause stays inside it.
        "~~~\n    ~~~\nUTF-8\n~~~\n",
        # Containers: a block quote carries its own fence marker on each line,
        # and a list item indents its fence to the item's content.
        "> ~~~text\n> UTF-8\n> ~~~",
        "> ```text\n> UTF-8\n> ```",
        "- item:\n\n  ```text\n  UTF-8\n  ```",
        # A fence may open on the list-marker line itself.
        "- ```text\n  UTF-8\n  ```",
        "- ~~~text\n  UTF-8\n  ~~~",
    ],
)
def test_fenced_only_clauses_do_not_satisfy_a_prose_assertion(
    section: str,
) -> None:
    """A clause stated only inside an example is not a prose statement."""
    with pytest.raises(AssertionError, match="UTF-8"):
        assert_prose(section, "UTF-8")


def test_a_closed_fence_leaves_the_following_prose_visible() -> None:
    """Excluding a fence must not swallow what comes after it."""
    assert_prose("~~~\nUTF-8\n~~~\n\nCapture decodes as UTF-8.", "UTF-8")


def test_an_unclosed_quote_fence_ends_with_its_quote() -> None:
    """A fence inside a quote cannot outlive the quote that contains it."""
    assert_prose("> ~~~\n> example\n\nCapture decodes as UTF-8.", "UTF-8")


def test_a_closed_quote_fence_leaves_the_following_prose_visible() -> None:
    """A quote's fence must not swallow the prose after the quote."""
    assert_prose("> ~~~\n> UTF-8\n> ~~~\n\nCapture decodes as UTF-8.", "UTF-8")


def test_a_three_space_indented_closer_closes_the_fence() -> None:
    """Three spaces is the deepest a closing fence may be indented."""
    assert_prose("~~~\n   ~~~\nCapture decodes as UTF-8.", "UTF-8")


def test_plain_prose_still_satisfies_a_prose_assertion() -> None:
    """The control for the fenced cases above."""
    assert_prose("Capture decodes as UTF-8.", "UTF-8")


def test_normalized_prose_tolerates_emphasis_across_a_line_break() -> None:
    """Rewrapping must not defeat emphasis stripping."""
    assert_prose("what the *child\ninherits*", "what the child inherits")
    assert_prose("what the _child\ninherits_", "what the child inherits")


def test_assert_prose_accepts_emphasis_and_rejects_a_renamed_identifier() -> None:
    """The contract tolerates markup changes and catches identifier drift."""
    section = "Set `start_new_session=True` and _then_ wrap."
    assert_prose(section, "`start_new_session=True`")
    assert_prose(section.replace("_then_", "*then*"), "then wrap")
    with pytest.raises(AssertionError, match="startnewsession"):
        assert_prose(section, "`startnewsession=True`")


@pytest.mark.parametrize(
    "term",
    [
        "UTF-8",
        'errors="replace"',
        "U+FFFD",
        "`ExecutionContext(encoding=…, errors=…)`",
        "`subprocess.run(..., text=True)`",
        "`io.TextIOWrapper`",
        "`locale.getencoding()`",
        "UTF-8 Mode",
        '`errors="strict"`',
        "`UnicodeDecodeError`",
    ],
)
def test_decoding_section_states_both_defaults_and_the_subprocess_contrast(
    decoding_section: str,
    term: str,
) -> None:
    """The capture defaults are stated, and stated against ``subprocess``."""
    assert_prose(decoding_section, term)


def test_decoding_section_names_both_failure_modes(decoding_section: str) -> None:
    """An unknown handler and an unknown codec are told apart from a child's exit."""
    assert_documents(decoding_section, "`LookupError`")
    assert_prose(decoding_section, "configuration mistakes")


def test_decoding_section_keeps_byte_mode_separate_from_echo_views(
    decoding_section: str,
) -> None:
    """Byte mode spares the capture, not an echo view that still decodes."""
    assert_prose(decoding_section, "Byte mode decodes no capture")
    assert_documents(decoding_section, "`max_echo_line_bytes=None`")
    assert_documents(decoding_section, "`buffer`")


def test_decoding_section_does_not_promise_an_exhaustive_codec_check(
    decoding_section: str,
) -> None:
    """The settings are validated lazily, so the guide must not imply otherwise."""
    assert_prose(decoding_section, "validated lazily")
    assert_prose(decoding_section, "neither is a spawn-time check")


@pytest.mark.parametrize(
    "term",
    [
        "what the child inherits",
        "PEP 538",
        "`LC_CTYPE`",
        "`C.UTF-8`",
        "cannot remove",
        "`PYTHONCOERCECLOCALE=0`",
    ],
)
def test_environment_section_scopes_the_word_empty(
    environment_section: str,
    term: str,
) -> None:
    """``REPLACE`` means nothing inherited, not an empty child environment."""
    assert_prose(environment_section, term)


@pytest.mark.parametrize(
    "term",
    [
        "`start_new_session=True`",
        "same switch",
        "POSIX session",
        "`os.getsid(0) == os.getpid()`",
        "`/dev/tty`",
        "controlling terminal",
        "`SIGINT`",
        "`SIGHUP`",
        "session leader",
        "foreground process group",
        "`TIOCSCTTY`",
        "initial state",
        "`setpgid(0, 0)`",
    ],
)
def test_session_section_states_the_coupling(
    session_section: str,
    term: str,
) -> None:
    """Session leadership and reclamation are documented as one decision."""
    assert_prose(session_section, term)


def test_decoding_section_keeps_the_callers_codec(decoding_section: str) -> None:
    """Restoring strict handling must not silently switch the codec."""
    assert_prose(decoding_section, "keeping the codec")
    assert_documents(decoding_section, '`ExecutionContext(encoding="utf-8"')


def test_session_section_offers_both_honest_options(session_section: str) -> None:
    """A launcher is told what each policy costs, not merely that one exists."""
    assert_prose(session_section, "keep `INHERIT`")
    assert_prose(session_section, "take `OWN_GROUP`")


def test_session_section_separates_prompting_from_the_controlling_terminal(
    session_section: str,
) -> None:
    """An inherited descriptor still prompts, so the guide must not claim otherwise."""
    assert_documents(session_section, "`StdioTarget.inherit()`")
    assert_prose(session_section, "need none of this")
    assert_documents(session_section, "`tcsetpgrp`")
