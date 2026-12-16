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

from tests.helpers import extract_markdown_subsection, read_users_guide
from tests.helpers.docs import assert_documents

# Prose clauses are checked against normalized text: rewrapping a paragraph or
# changing `_emphasis_` to `*emphasis*` must not fail a contract that is about
# what the guide says. Identifiers keep their exact form, because a renamed API
# is exactly the drift these tests exist to catch.
_FENCE = re.compile(r"^```.*?^```", re.MULTILINE | re.DOTALL)
_EMPHASIS = re.compile(r"(?<!\*)\*([^*\n]+)\*(?!\*)|(?<!_)_([^_\n]+)_(?!_)")
_WHITESPACE = re.compile(r"\s+")


def _normalized_prose(section: str) -> str:
    """Return *section* with fences, emphasis markers, and wrapping removed."""
    prose = _FENCE.sub(" ", section)
    prose = _EMPHASIS.sub(lambda m: m.group(1) or m.group(2) or "", prose)
    return _WHITESPACE.sub(" ", prose).strip()


def assert_prose(section: str, term: str) -> None:
    """Assert *section* states *term*, ignoring wrapping and emphasis markers."""
    normalized = _normalized_prose(section)
    wanted = _WHITESPACE.sub(
        " ", _EMPHASIS.sub(lambda m: m.group(1) or m.group(2) or "", term)
    ).strip()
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
