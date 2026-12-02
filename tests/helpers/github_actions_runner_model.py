"""A stateful model of the GitHub Actions runner's workflow-command parser.

The runner does not scan output for ``::`` as a substring. It parses each
complete line, recognizes a fixed command vocabulary, and while a
stop-commands lease is active it ignores every line except the lease's own
token. Assertions that hostile child output stays inert therefore need that
state machine, not a substring search: a line can contain a workflow command
and still be ignored, and a later line can be the resume marker.

The model follows ``ActionCommand.TryParseV2`` and ``ActionCommandManager`` in
``actions/runner``: leading whitespace is trimmed before the ``::`` prefix is
required, properties are parsed before the second ``::``, and the active stop
token is matched case-insensitively as the command name. Legacy ``##[...]``
commands are out of scope: Cuprum emits only the modern form, the lease
suppresses legacy commands too while it is active, and a legacy resume would
still require the unguessable token.

Lines follow ``StreamReader.ReadLine``, so CR, LF, and CRLF all terminate a
line, and a CR split from its LF across feeds is held until the next feed.
The runner may also receive a final unterminated line at EOF, so
:meth:`GitHubActionsRunner.feed` buffers a partial tail and
:meth:`GitHubActionsRunner.finish` consumes it.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

__all__ = ["GitHubActionsRunner", "RunnerEvent"]

# The subset of registered runner commands Cuprum emits or fences against.
_COMMANDS = frozenset(
    {"endgroup", "error", "group", "notice", "stop-commands", "warning"},
)
_DATA_UNESCAPES = (("%0D", "\r"), ("%0A", "\n"), ("%25", "%"))
_PROPERTY_UNESCAPES = (
    ("%0D", "\r"),
    ("%0A", "\n"),
    ("%3A", ":"),
    ("%2C", ","),
    ("%25", "%"),
)

INERT = "inert"
RESUME = "resume"
STOP = "stop"


@dc.dataclass(frozen=True, slots=True)
class RunnerEvent:
    """One line the runner handled, and what it did with it.

    Attributes
    ----------
    kind:
        ``group``, ``endgroup``, ``error``, ``warning``, ``notice``,
        ``stop``, ``resume``, or ``inert``.
    line:
        The complete line, as the runner received it.
    properties:
        Parsed and unescaped command properties.
    data:
        Parsed and unescaped command data.
    """

    kind: str
    line: str
    properties: cabc.Mapping[str, str] = dc.field(default_factory=dict)
    data: str = ""


@dc.dataclass(frozen=True, slots=True)
class _Command:
    """A parsed modern workflow command."""

    name: str
    properties: cabc.Mapping[str, str]
    data: str


class GitHubActionsRunner:
    r"""Model the runner's interpretation of one log stream.

    Feed text as it is written and call :meth:`finish` at end of stream. Every
    complete line becomes one :class:`RunnerEvent`; the final unterminated
    line, if any, is processed at :meth:`finish`.

    Examples
    --------
    A command inside an active lease is inert until the token resumes it::

        runner = GitHubActionsRunner()
        runner.feed("::stop-commands::tok\n::error::forged\n::tok::\n")
        runner.finish()
        assert runner.kinds == ["stop", "resume"]
    """

    def __init__(self) -> None:
        """Start with no lines and workflow-command parsing enabled."""
        self.events: list[RunnerEvent] = []
        self.stopped = False
        self.stop_token: str | None = None
        self._pending = ""

    def feed(self, text: str) -> None:
        """Process every complete line in *text*, retaining a partial tail."""
        self._pending += text
        self._drain_lines(final=False)

    def finish(self) -> None:
        """Process the final line, terminated or not, as the runner does at EOF."""
        self._drain_lines(final=True)
        if not self._pending:
            return
        line, self._pending = self._pending, ""
        self._process(line)

    def _drain_lines(self, *, final: bool) -> None:
        """Process complete lines, treating CR, LF, and CRLF as boundaries."""
        while True:
            boundary = _line_boundary(self._pending, final=final)
            if boundary is None:
                return
            index, width = boundary
            line = self._pending[:index]
            self._pending = self._pending[index + width :]
            self._process(line)

    @property
    def kinds(self) -> list[str]:
        """The interpreted event kinds in order, excluding inert lines."""
        return [event.kind for event in self.events if event.kind != INERT]

    @property
    def inert_lines(self) -> list[str]:
        """The lines the runner ignored."""
        return [event.line for event in self.events if event.kind == INERT]

    @property
    def annotations(self) -> list[RunnerEvent]:
        """The error, warning, and notice annotations the runner interpreted."""
        return [
            event
            for event in self.events
            if event.kind in {"error", "notice", "warning"}
        ]

    def _process(self, line: str) -> None:
        """Interpret one complete line, applying the stop-command state."""
        if self.stopped:
            if self._is_resume(line):
                self.stopped = False
                self.stop_token = None
                self.events.append(RunnerEvent(RESUME, line))
            else:
                self.events.append(RunnerEvent(INERT, line))
            return
        command = _parse(line)
        if command is None:
            self.events.append(RunnerEvent(INERT, line))
            return
        if command.name.casefold() == "stop-commands":
            self.stopped = True
            self.stop_token = command.data
            self.events.append(
                RunnerEvent(STOP, line, command.properties, command.data),
            )
            return
        self.events.append(
            RunnerEvent(
                command.name.casefold(),
                line,
                command.properties,
                command.data,
            ),
        )

    def _is_resume(self, line: str) -> bool:
        """Report whether *line* names the active stop token as its command."""
        token = self.stop_token
        if token is None:
            return False
        name = _command_name(line)
        return name is not None and name.casefold() == token.casefold()


def _line_boundary(text: str, *, final: bool) -> tuple[int, int] | None:
    """Return a line terminator's index and width, if one is complete.

    ``StreamReader.ReadLine`` separates on CR, LF, or CRLF. A trailing CR is
    held until the next feed can reveal whether an LF follows, unless the
    stream has ended, where the CR terminates the final line by itself.

    Returns
    -------
    tuple[int, int] | None
        The terminator's start index and width, or ``None`` when the text has
        no complete terminator yet.
    """
    for index, char in enumerate(text):
        if char == "\n":
            return index, 1
        if char != "\r":
            continue
        if index + 1 < len(text):
            return index, 2 if text[index + 1] == "\n" else 1
        if final:
            return index, 1
        return None
    return None


def _parse(line: str) -> _Command | None:
    """Parse a modern workflow command the runner would recognize."""
    message = line.lstrip()
    if not message.startswith("::"):
        return None
    end = message.find("::", 2)
    if end < 0:
        return None
    name = _command_name(message)
    if name is None or name.casefold() not in _COMMANDS:
        return None
    info = message[2:end]
    _, _, property_text = info.partition(" ")
    return _Command(
        name=name,
        properties=_properties(property_text),
        data=_unescape(message[end + 2 :], _DATA_UNESCAPES),
    )


def _command_name(message: str) -> str | None:
    """Return the command name before the first space, if any."""
    stripped = message.lstrip()
    if not stripped.startswith("::"):
        return None
    end = stripped.find("::", 2)
    if end < 0:
        return None
    info = stripped[2:end]
    name = info.partition(" ")[0]
    return name or None


def _properties(text: str) -> dict[str, str]:
    """Parse comma-separated ``key=value`` command properties."""
    properties: dict[str, str] = {}
    for item in text.strip().split(","):
        key, separator, value = item.partition("=")
        if not separator:
            continue
        if key and value:
            properties[key.casefold()] = _unescape(value, _PROPERTY_UNESCAPES)
    return properties


def _unescape(
    value: str,
    mappings: tuple[tuple[str, str], ...],
) -> str:
    """Apply the runner's ordered escape replacements."""
    for escaped, literal in mappings:
        value = value.replace(escaped, literal)
    return value
