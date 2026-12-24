"""Tests for the workflow loader's failure boundary.

Every placement, event and cache query reaches the filesystem through
`read_source` and `read_workflow`. These drive both with real files under a
temporary directory, because this repository's own workflows are readable and
valid, so a contract parametrized over them cannot show what a read or parse
failure looks like.
"""

from __future__ import annotations

import typing as typ
from unittest import mock

import pytest

from tests.helpers import ci_workflows
from tests.helpers.ci_workflows import read_source, read_workflow, workflow_sources

if typ.TYPE_CHECKING:
    from pathlib import Path


def test_a_missing_workflow_fails_naming_the_file(tmp_path: Path) -> None:
    """A workflow that does not exist is a contract failure citing its name."""
    with pytest.raises(AssertionError, match=r"absent\.yml could not be read"):
        read_workflow(tmp_path / "absent.yml")


def test_an_unreadable_source_fails_naming_the_file(tmp_path: Path) -> None:
    """A path that cannot be read as text fails as a contract, not an OSError.

    A directory stands in for an unreadable file: reading it raises an
    ``OSError`` on every platform, without depending on permission bits the
    test process may be privileged enough to ignore.
    """
    unreadable = tmp_path / "unreadable.yml"
    unreadable.mkdir()
    with pytest.raises(AssertionError, match=r"unreadable\.yml could not be read"):
        read_source(unreadable)


def test_invalid_yaml_fails_naming_the_file(tmp_path: Path) -> None:
    """A parser error is translated and attributed to the file that caused it.

    The case is genuinely unparsable. A document that parses but has the
    wrong shape exercises only the mapping check, which is covered separately.
    """
    broken = tmp_path / "broken.yml"
    broken.write_text("jobs: [unclosed\n", encoding="utf-8")
    with pytest.raises(AssertionError, match=r"broken\.yml is not valid YAML"):
        read_workflow(broken)


def test_a_document_that_is_not_a_mapping_fails_naming_the_file(
    tmp_path: Path,
) -> None:
    """Valid YAML of the wrong shape is refused with the file's name."""
    listed = tmp_path / "listed.yml"
    listed.write_text("- not a mapping\n", encoding="utf-8")
    with pytest.raises(AssertionError, match=r"listed\.yml must parse to a mapping"):
        read_workflow(listed)


def test_a_valid_workflow_keeps_its_boolean_trigger_key(tmp_path: Path) -> None:
    """A readable workflow parses unnarrowed, with YAML 1.1's `on` as `True`."""
    valid = tmp_path / "valid.yml"
    valid.write_text("on: push\njobs: {}\n", encoding="utf-8")
    parsed = read_workflow(valid)
    assert parsed == {True: "push", "jobs": {}}, (
        f"valid.yml should parse unnarrowed, got {parsed!r}"
    )


def test_the_source_sweep_reads_through_the_named_boundary(tmp_path: Path) -> None:
    """The sweep over every workflow fails by name, not with a bare OSError.

    `workflow_sources` feeds the text-level contracts, so it must use the same
    boundary as the parsed readers. A directory matching the glob stands in
    for a workflow that cannot be read.
    """
    (tmp_path / "ci.yml").write_text("on: push\n", encoding="utf-8")
    (tmp_path / "stuck.yml").mkdir()
    with pytest.raises(AssertionError, match=r"stuck\.yml could not be read"):
        workflow_sources(tmp_path)


@pytest.mark.parametrize("shape", ["missing", "file", "empty"])
def test_the_source_sweep_refuses_a_directory_it_cannot_sweep(
    tmp_path: Path, shape: str
) -> None:
    """A sweep that finds nothing fails instead of reporting a clean estate.

    ``Path.glob`` on a missing directory returns an empty list, and every
    "no workflow does X" contract would then pass having read nothing. A path
    that is a file, and a directory holding no workflow, are the same hazard.
    """
    target = tmp_path / "workflows"
    match shape:
        case "file":
            target.write_text("", encoding="utf-8")
        case "empty":
            target.mkdir()
        case _:
            pass
    with pytest.raises(AssertionError, match=r"workflow directory|holds no workflow"):
        workflow_sources(target)


def test_a_caller_editing_a_parsed_workflow_does_not_change_the_next_read(
    tmp_path: Path,
) -> None:
    """The parse is cached, so each read must hand out its own copy."""
    workflow = tmp_path / "ci.yml"
    workflow.write_text("jobs:\n  build: {}\n", encoding="utf-8")
    first = read_workflow(workflow)
    typ.cast("dict[str, object]", first["jobs"])["extra"] = {}
    assert read_workflow(workflow) == {"jobs": {"build": {}}}, (
        "an edit to one read must not leak into the next"
    )


def test_a_rewritten_workflow_is_read_again(tmp_path: Path) -> None:
    """The cache is keyed on the text, so an edited file is never served stale."""
    workflow = tmp_path / "ci.yml"
    workflow.write_text("jobs:\n  build: {}\n", encoding="utf-8")
    assert read_workflow(workflow) == {"jobs": {"build": {}}}, (
        "the first read must see the first content"
    )
    workflow.write_text("jobs:\n  test: {}\n", encoding="utf-8")
    assert read_workflow(workflow) == {"jobs": {"test": {}}}, (
        "the rewritten content must replace the cached parse"
    )


def test_a_failed_parse_is_not_served_from_the_cache(tmp_path: Path) -> None:
    """A file that turns invalid fails again on every read, naming the file."""
    workflow = tmp_path / "ci.yml"
    workflow.write_text("jobs: {}\n", encoding="utf-8")
    read_workflow(workflow)
    workflow.write_text("jobs: [unclosed\n", encoding="utf-8")
    for _ in range(2):
        with pytest.raises(AssertionError, match=r"ci\.yml is not valid YAML"):
            read_workflow(workflow)


def test_a_parser_failure_is_not_cached_for_a_later_read(tmp_path: Path) -> None:
    """A single transient parse failure leaves the cache key retryable."""
    workflow = tmp_path / "retry.yml"
    workflow.write_text("jobs:\n  retry: {}\n", encoding="utf-8")
    source = workflow.read_text(encoding="utf-8")
    calls = 0
    parse = ci_workflows.parse_document
    # mutmut runs the suite more than once in one process, so an earlier run
    # may already have cached this text.
    ci_workflows._parsed_workflow.cache_clear()

    def fail_once(text: str, name: str) -> dict[object, object]:
        """Raise on the first call, then delegate to the real parser."""
        nonlocal calls
        calls += 1
        if calls == 1:
            message = "retry.yml had a transient parse failure"
            raise AssertionError(message)
        return parse(text, name)

    with mock.patch.object(ci_workflows, "parse_document", fail_once):
        with pytest.raises(AssertionError, match="transient parse failure"):
            read_workflow(workflow)
        assert read_workflow(workflow) == {"jobs": {"retry": {}}}, (
            f"the second read of {source!r} must reparse and succeed"
        )
    assert calls == 2, f"the failed parse was cached: parser calls={calls}"
