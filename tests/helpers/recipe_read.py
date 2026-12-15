"""Read what a target's recipe *is*, and tokenize it into shell words.

`tests/helpers/makefile.py` resolves what the Makefile's *variables* say. A
target's recipe is a different question with a different failure mode, so it
lives here: the recipe text is read back as shell words rather than as a
string, because a substring test cannot tell a live command from the same words
commented out.

The split keeps both modules inside the line budget `AGENTS.md` sets and the
lint gate enforces, and it follows the same boundary the rest of the family
uses — reaching for a thing the caller named, versus deriving from a thing it
already holds.
"""

from __future__ import annotations

import re
import shlex
import typing as typ

from tests.helpers.ci_documents import mapping, require
from tests.helpers.makeutil import (
    DEFAULT_RUNNER,
    MAKEFILE,
    Runner,
    makeutil_document,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

#: Tokens that end one shell command. `shlex` hands `;`, `&&`, and `||` back
#: both bare and glued, so a token separates when it is one of these exactly or
#: ends with `;`. The shell keywords are here for the same reason.
_COMMAND_SEPARATORS = frozenset({";", "&&", "||", "|", "do", "done", "then", "fi"})

#: A leading `NAME=value` word: an environment assignment prefixed to a
#: command. Stripped before reading the program, so `RUSTFLAGS=… $(PYTEST)`
#: reads as a pytest invocation.
_ENVIRONMENT_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")


def _record_command(
    found: list[tuple[int, tuple[str, ...]]], current: list[str], start: int
) -> None:
    """Append the command under construction; a separator leaves it empty."""
    if current:
        found.append((start, tuple(current)))


def _join_continuations(value: str) -> str:
    r"""Collapse ``\\``-newline continuations into the words they stand for.

    Two callers share this, and they are governed by different rules.

    For an *assignment* value it is what `make` itself does: `make` replaces the
    backslash-newline and the whitespace after it with one space, so
    ``V = one \\`` / ``  two`` expands to ``one two``. Resolving it later, at
    expansion time, would make each backslash a word of its own — and a
    backslash is not a `.py` path, so the selector would look right while the
    tuple carried junk.

    For a *recipe entry* `make` does not collapse anything: it hands the
    backslash-newline to the shell, and the shell does the collapsing. Doing it
    here as well is a deliberate normalization, and it is load-bearing rather
    than cosmetic — `shlex` implements no line continuation, so a raw ``\``
    newline arrives as a word containing the newline itself. The shell would
    never see such a word, so a token check reading the uncollapsed text would
    be reasoning about words that do not exist.

    Parameters
    ----------
    value : str
        An assignment's or a recipe entry's raw text, possibly spanning several
        source lines.

    Returns
    -------
    str
        The logical single line. The replacement is one space, so a
        space-before-backslash survives beside it and a continued entry can
        read back with two spaces; that is invisible to the tokenizer, which is
        the only thing above this that reads the result.
    """
    return re.sub(r"\\\n[ \t]*", " ", value)


def recipe_of(
    name: str,
    *,
    makefile: str = MAKEFILE,
    root: pth.Path | None = None,
    runner: Runner = DEFAULT_RUNNER,
) -> str:
    """Return one target's recipe text.

    Each recipe entry is returned on its own line, so the result preserves the
    entry boundaries `make` hands the shell: one command per line unless the
    entry itself was backslash-continued. Backslash continuations *within* an
    entry are collapsed to a space. That collapse is this reader's own, not
    `make`'s: `make` hands a continued recipe entry to the shell verbatim and
    lets the shell join it, so ``make -n`` still prints the backslash-newline.
    See :func:`_join_continuations` for why the normalization is load-bearing
    anyway — `shlex` implements no line continuation — and why a *variable*
    value is the one case where the collapse is `make`'s own rule.

    That distinction is load-bearing for every reader above. A comment ends at
    its entry's newline — an uncontinued ``#`` disables its own command, not
    every command after it — so a caller must tokenize the text rather than
    test it for substrings. `recipe_tokens` is that reader.

    Parameters
    ----------
    name : str
        Target name, as written before the colon.
    makefile : str
        Path to the Makefile, relative to the working directory.
    root : pathlib.Path, optional
        The directory to parse in, as :func:`makeutil_document` takes it.
    runner : Runner, optional
        The process boundary, as :func:`makeutil_document` takes it, so a test
        can drive this question without installing `makeutil`.

    Returns
    -------
    str
        The target's recipe entries joined with newlines, with `make`'s leading
        `@` silencing marker removed and backslash continuations collapsed.
        Entry structure is otherwise preserved, so a caller can still tell one
        command from the next.

    Raises
    ------
    AssertionError
        If the Makefile declares no rule for ``name``; if the parse itself
        fails, as :func:`makeutil_document` reports; or if the document is
        shaped differently than `makeutil` documents are, naming the field that
        is wrong rather than failing on it.
    """
    document = makeutil_document(makefile=makefile, root=root, runner=runner)
    declared = document.get("rules")
    require(
        condition=isinstance(declared, list),
        message="the makeutil document must carry a `rules` list",
    )
    for rule in typ.cast("list[object]", declared):
        entry = mapping(rule, message=f"every rule must be a mapping; got {rule!r}")
        targets = _entries(entry, "targets", name)
        if name not in targets:
            continue
        # A substring test on the target list would accept a rule declaring
        # `test-python-extra`, so membership is checked as an element.
        if not all(isinstance(target, str) for target in targets):
            require(
                condition=False,
                message=f"the {name} target's rule must name its targets as strings",
            )
        recipes = _entries(entry, "recipes", name)
        return "\n".join(_recipe_text(step, name) for step in recipes)
    require(condition=False, message=f"the Makefile must declare a {name} target")
    raise AssertionError


def _entries(entry: dict[str, object], key: str, name: str) -> list[object]:
    """Return one `makeutil` rule field as a list, refusing a malformed one."""
    found = entry.get(key) or []
    require(
        condition=isinstance(found, list),
        message=(
            f"the Makefile's {name} target rule must carry its {key} as a list; "
            f"got {type(found).__name__}"
        ),
    )
    return typ.cast("list[object]", found)


def _recipe_text(step: object, name: str) -> str:
    """Return one recipe entry's text, refusing a malformed entry."""
    message = f"each of the {name} target's recipe entries must carry its text"
    carried = mapping(step, message=message).get("text", "")
    require(
        condition=isinstance(carried, str),
        message=f"{message} as a string; got {type(carried).__name__}",
    )
    return _join_continuations(typ.cast("str", carried)).removeprefix("@")


def command_segments(
    tokens: cabc.Sequence[str],
) -> tuple[tuple[int, tuple[str, ...]], ...]:
    """Split shell tokens into commands, each paired with its first index.

    A recipe is a sequence of commands, and a caller asking whether one *runs*
    has to know where each begins. The index is carried alongside the words
    because a later decision is positional — whether a binding lies before the
    command that consumes it — and recovering the offsets afterwards would be a
    second, less trustworthy reading of the same token stream.

    Parameters
    ----------
    tokens : sequence of str
        Shell words, as :func:`recipe_tokens` returns them.

    Returns
    -------
    tuple of (int, tuple of str)
        One pair per command: the index of its first token in ``tokens``, and
        its words. A separator contributes no command of its own, and a glued
        separator still ends the word it trails.

    Examples
    --------
    >>> command_segments(("set", "--", "a.py;", "$(PYTEST)", "$$@"))
    ((0, ('set', '--', 'a.py')), (3, ('$(PYTEST)', '$$@')))
    """
    found: list[tuple[int, tuple[str, ...]]] = []
    current: list[str] = []
    start = 0
    for index, token in enumerate(tokens):
        if token in _COMMAND_SEPARATORS:
            _record_command(found, current, start)
        elif token.endswith(";"):
            current.append(token[:-1])  # a glued separator still ends its word
            _record_command(found, current, start)
        else:
            current.append(token)
            continue
        current = []
        start = index + 1
    _record_command(found, current, start)
    return tuple(found)


def command_arguments(words: cabc.Sequence[str]) -> tuple[str, ...]:
    """Return a command's words after its leading environment assignments.

    Parameters
    ----------
    words : sequence of str
        One command's shell words, as :func:`command_segments` returns them.

    Returns
    -------
    tuple of str
        The program and its arguments, without leading assignments.
    """
    index = 0
    while index < len(words) and _ENVIRONMENT_ASSIGNMENT.match(words[index]):
        index += 1
    return tuple(words[index:])


def command_program(words: cabc.Sequence[str]) -> str:
    """Return a command's program, ignoring leading environment assignments.

    Parameters
    ----------
    words : sequence of str
        One command's shell words, as :func:`command_segments` returns them.

    Returns
    -------
    str
        The program the command runs, or ``""`` when the command is empty or is
        nothing but assignments.
    """
    arguments = command_arguments(words)
    return arguments[0] if arguments else ""


def recipe_tokens(recipe: str) -> tuple[str, ...]:
    """Tokenize a recipe into the shell words `make` would hand the shell.

    A caller asking whether a recipe *uses* a construct has to read it as a
    shell rather than as text. A substring test cannot tell a live command from
    the same words commented out, and `recipe_of` preserves each recipe entry's
    newline, so a comment disables its own command and nothing after it —
    every token check would keep passing over a command the shell never runs.

    Comment markers are honoured, which is the whole point: ``# ...``
    contributes no tokens, so dead text cannot satisfy a caller. Quoting is
    honoured too, so a literal inside a quoted argument counts as a word rather
    than as a comment opening.

    Parameters
    ----------
    recipe : str
        Recipe text, as :func:`recipe_of` returns it.

    Returns
    -------
    tuple of str
        The shell words, in order, with comments dropped.

    Examples
    --------
    >>> recipe_tokens("echo hi # $(PYTEST)")
    ('echo', 'hi')
    >>> recipe_tokens("echo '# $(PYTEST)'")
    ('echo', '# $(PYTEST)')
    """
    lexer = shlex.shlex(recipe, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = "#"
    return tuple(lexer)
