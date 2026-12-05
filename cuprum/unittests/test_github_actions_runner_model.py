"""Tests for the GitHub Actions runner-command model used by sink tests.

The model is an oracle for shielding assertions, so its own parsing rules need
pinning: a model that recognized too much would report a leak that the runner
would not act on, and one that recognized too little would hide a real one.
These cases follow ``ActionCommand.TryParseV2`` and ``ActionCommandManager``.
"""

from __future__ import annotations

import pytest

from tests.helpers.github_actions_runner_model import GitHubActionsRunner


def _runner(text: str) -> GitHubActionsRunner:
    """Interpret *text* as a complete stream."""
    runner = GitHubActionsRunner()
    runner.feed(text)
    runner.finish()
    return runner


def test_leading_whitespace_is_trimmed_before_the_prefix() -> None:
    """The runner trims leading whitespace before requiring ``::``."""
    runner = _runner("  ::group::title\n")

    assert runner.kinds == ["group"], (
        f"a leading-whitespace command must be recognized; got {runner.kinds!r}"
    )


def test_non_whitespace_prefix_is_not_a_command() -> None:
    """A command-shaped suffix after other text is inert."""
    runner = _runner("echo ::error title=forged::spoofed\n")

    assert runner.kinds == [], (
        f"a command after a non-whitespace prefix must be inert; got {runner.kinds!r}"
    )


def test_long_and_legacy_forms_are_out_of_scope() -> None:
    """An unknown modern name and the legacy ``##[`` form are both inert."""
    runner = _runner("::other::value\n##[group]legacy\n")

    assert runner.kinds == [], (
        f"unrecognized command forms must be inert; got {runner.kinds!r}"
    )


def test_missing_second_separator_is_inert() -> None:
    """A line with the prefix but no second ``::`` is not a command."""
    runner = _runner("::error title=forged\n")

    assert runner.kinds == [], (
        f"a command without a data separator must be inert; got {runner.kinds!r}"
    )


def test_properties_and_data_are_unescaped() -> None:
    """Property and data positions follow their distinct escape mappings."""
    runner = _runner("::error title=a%3Ab%2Cc::line%0Anext\n")

    assert runner.kinds == ["error"], "the annotation must be recognized"
    assert runner.annotations[0].properties["title"] == "a:b,c", (
        f"the property must unescape ':' and ','; "
        f"got {runner.annotations[0].properties!r}"
    )
    assert runner.annotations[0].data == "line\nnext", (
        f"the data must unescape an encoded newline; got {runner.annotations[0].data!r}"
    )


def test_empty_property_values_are_omitted() -> None:
    """An empty value is dropped, as the runner's RemoveEmptyEntries does."""
    runner = _runner("::error title=,file=a.py::failure\n")

    properties = runner.annotations[0].properties
    assert "title" not in properties, (
        f"an empty property value must be omitted; got {properties!r}"
    )
    assert properties.get("file") == "a.py", (
        f"a non-empty property must survive; got {properties!r}"
    )


def test_stop_token_match_is_case_insensitive_and_ignores_other_lines() -> None:
    """Only the active token resumes parsing, compared case-insensitively."""
    runner = _runner(
        "::stop-commands::AbCd\n"
        "::error title=forged::inside\n"
        "::group::inside\n"
        "::ABCD::\n"
        "::error title=real::after\n",
    )

    assert runner.kinds == ["stop", "resume", "error"], (
        f"only the token may resume parsing; got {runner.kinds!r}"
    )
    assert runner.annotations[0].data == "after", (
        f"the annotation before the resume must stay inert; "
        f"got {runner.annotations[0].data!r}"
    )


@pytest.mark.parametrize("boundary", ["\n", "\r", "\r\n"])
def test_each_runner_line_boundary_terminates_a_command(boundary: str) -> None:
    """CR, LF, and CRLF all terminate the lines the runner reads."""
    runner = _runner(f"::group::title{boundary}::error::detail{boundary}")

    assert runner.kinds == ["group", "error"], (
        f"the {boundary!r} boundaries must terminate both commands; "
        f"got {runner.kinds!r}"
    )
    assert runner.annotations[0].data == "detail", (
        f"the terminator must not enter the data; got {runner.annotations[0].data!r}"
    )


def test_crlf_split_across_feeds_waits_for_the_lf() -> None:
    """A CR at the end of one feed is held until the next feed reveals its LF."""
    runner = GitHubActionsRunner()
    runner.feed("::group::title\r")

    assert runner.kinds == [], "a trailing CR may still gain an LF"

    runner.feed("\n::error::detail\r\n")
    runner.finish()

    assert runner.kinds == ["group", "error"], (
        f"the split CRLF must still terminate the group line; got {runner.kinds!r}"
    )


def test_stop_token_excludes_the_line_terminator() -> None:
    """A CRLF stop line leaves a token a later clean resume can match."""
    runner = _runner("::stop-commands::tok\r\n::TOK::\r")

    assert runner.kinds == ["stop", "resume"], (
        f"the token must not retain CR or LF; got {runner.kinds!r}"
        f" with token {runner.stop_token!r}"
    )


def test_final_unterminated_line_is_processed_at_eof() -> None:
    """The runner handles a last line that never received a newline."""
    runner = GitHubActionsRunner()
    runner.feed("::endgroup::")

    assert runner.kinds == [], "no complete line has arrived yet"

    runner.finish()

    assert runner.kinds == ["endgroup"], (
        f"the unterminated tail must be processed at EOF; got {runner.kinds!r}"
    )
