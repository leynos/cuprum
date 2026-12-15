"""Render the pytest layout the Makefile declares, for its contract tests.

`tests/test_ci_pytest_layout_contract.py` holds the assertions about the opt-in
layout, and every one of them starts from the same two reads: a Make variable's
expanded value, and the baseline layout parsed from it. Both are plumbing that
says how a value is obtained rather than what it must be, so they live here and
the test module holds only the claims.

The Makefile owns the selector, so the layout is rendered by `make` itself
rather than re-read and re-interpreted here. A caller may override the rendered
baseline through `CUPRUM_PYTEST_LAYOUT_BASELINE`, which is how the recipe hands
its own rendering to the opt-in runner; an ordinary test run leaves it unset and
this module asks `make` directly.
"""

from __future__ import annotations

import os
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed argv, no shell.

from scripts.pytest_layout import Layout, Selection, expand_group, parse_groups

__all__ = (
    "BASELINE",
    "MakeRenderError",
    "baseline_layout",
    "consolidated_selections",
    "make_value",
)

#: The layout the experiment compares against. A mismatch here would let a typo
#: in the workflow run the baseline while reporting it as the candidate.
BASELINE = "baseline"


class MakeRenderError(RuntimeError):
    """`make` could not render a variable this module needs.

    Parameters
    ----------
    name : str
        The Make variable that could not be rendered.
    detail : str
        `make`'s own standard error, which names the syntax or target it
        refused.
    """

    def __init__(self, name: str, detail: str) -> None:
        """Record the variable and `make`'s explanation."""
        super().__init__(f"make could not render {name}: {detail}")
        self.name = name
        self.detail = detail


def make_value(name: str) -> str:
    """Return one Make variable's expanded value, rendered by `make` itself.

    The name is required to be defined, not merely expandable. `make` renders an
    undefined variable as the empty string and still exits zero, so a mistyped
    name would otherwise reach a caller as an empty value that every "selects
    nothing" assertion quietly accepts.

    Returns
    -------
    str
        The variable's expanded value, as `make` would see it.

    Raises
    ------
    MakeRenderError
        If `make` cannot render the variable, or renders an undefined one. The
        message carries `make`'s own stderr where it has any, because a selector
        this module cannot read is the failure a caller needs to see rather than
        an empty value to assert against.
    """
    completed = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.
        [  # ruff: ignore[start-process-with-partial-path] - make is on PATH.
            "make",
            "--no-print-directory",
            "-s",
            "--eval",
            f"show: ; @printf '%s' '$({name})'",
            "show",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise MakeRenderError(name, completed.stderr.strip())
    rendered = completed.stdout
    if not rendered.strip() and not _is_defined(name):
        raise MakeRenderError(name, "the Makefile does not define this variable")
    return rendered


def _is_defined(name: str) -> bool:
    """Return whether the Makefile defines ``name``, even to an empty value."""
    completed = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.
        [  # ruff: ignore[start-process-with-partial-path] - make is on PATH.
            "make",
            "--no-print-directory",
            "-s",
            "--eval",
            f"show: ; @printf '%s' '$(origin {name})'",
            "show",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return completed.returncode == 0 and completed.stdout.strip() != "undefined"


def baseline_layout() -> Layout:
    """Return the baseline layout the Makefile renders.

    Returns
    -------
    Layout
        The parsed baseline, ready to expand against the working directory,
        which is where the recipe itself resolves its entries.
    """
    rendered = os.environ.get("CUPRUM_PYTEST_LAYOUT_BASELINE") or make_value(
        "PYTEST_LAYOUT_BASELINE"
    )
    return Layout(BASELINE, parse_groups(rendered))


def consolidated_selections() -> tuple[Selection, ...]:
    """Return the declared candidate groups, expanded to the files they select.

    The check must run on expanded files, not on the literal entries. A merged
    entry such as `cuprum/unittests/test_*.py` would never equal a classified
    path, so comparing entries would miss a compiler module hidden inside a
    glob.

    Returns
    -------
    tuple of Selection
        One per declared candidate group, or empty when no candidate exists.
    """
    rendered = os.environ.get("CUPRUM_PYTEST_LAYOUT_GROUPS") or make_value(
        "PYTEST_LAYOUT_GROUPS"
    )
    if not rendered.strip():
        return ()
    return tuple(expand_group(group) for group in parse_groups(rendered))
