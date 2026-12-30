"""Regression checks for the subprocess migration table guidance."""

from __future__ import annotations

import ast

from tests.helpers import read_users_guide

_INHERITED_STDOUT_ROW_PREFIX = "| `stdout=None` (inherit the terminal)"


def _migration_row_cells(guide: str) -> list[str]:
    """Return the cells of the inherited-stdout migration row."""
    rows = [
        line
        for line in guide.splitlines()
        if line.startswith(_INHERITED_STDOUT_ROW_PREFIX)
    ]
    assert len(rows) == 1, (
        "the users' guide must publish exactly one stdout=None migration row"
    )
    return [cell.strip() for cell in rows[0].strip("|").split("|")]


def _options_call(expression: str) -> ast.Call:
    """Parse the published ``output=`` expression into its call node."""
    assert expression.startswith("`"), (
        f"the migration mapping must be an inline code span, got {expression!r}"
    )
    assert expression.endswith("`"), (
        f"the migration mapping must be an inline code span, got {expression!r}"
    )
    code = expression[1:-1]
    assert code.startswith("output="), (
        f"the migration row must bind an output option, got {expression!r}"
    )
    value = ast.parse(code.removeprefix("output="), mode="eval").body
    assert isinstance(value, ast.Call), (
        f"the output option must be a call, got {expression!r}"
    )
    return value


def test_inherited_stdout_row_uses_stdio_target_inherit_without_echo() -> None:
    """Inherited stdout maps to capture-free ``StdioTarget.inherit()``."""
    cells = _migration_row_cells(read_users_guide())
    assert len(cells) == 2, (
        f"the migration row must have two cells, got {len(cells)}: {cells!r}"
    )

    options = _options_call(cells[1])
    assert isinstance(options.func, ast.Name), (
        "the output option must name RunOutputOptions"
    )
    assert options.func.id == "RunOutputOptions", (
        f"the output option must construct RunOutputOptions, got {options.func.id!r}"
    )
    assert not options.args, "the output options must be named keywords"
    assert all(keyword.arg is not None for keyword in options.keywords), (
        "the output options must not use ** unpacking"
    )
    keywords = {
        keyword.arg: keyword.value
        for keyword in options.keywords
        if keyword.arg is not None
    }
    assert set(keywords) == {"capture", "stdout"}, (
        "the inherited-stdout mapping must set only capture and stdout, "
        f"got {sorted(keywords)!r}"
    )
    assert isinstance(keywords["capture"], ast.Constant), (
        "capture must be a literal boolean"
    )
    assert keywords["capture"].value is False, "capture must be disabled"

    stdout = keywords["stdout"]
    assert isinstance(stdout, ast.Call), "stdout must select a StdioTarget"
    assert isinstance(stdout.func, ast.Attribute), (
        "stdout must call a StdioTarget method"
    )
    assert stdout.func.attr == "inherit", "stdout must use StdioTarget.inherit()"
    assert isinstance(stdout.func.value, ast.Name), (
        "the inherited target must be StdioTarget"
    )
    assert stdout.func.value.id == "StdioTarget", (
        "the inherited target must be StdioTarget"
    )
    assert not stdout.args, "StdioTarget.inherit() takes no positional arguments"
    assert not stdout.keywords, "StdioTarget.inherit() takes no keyword arguments"
