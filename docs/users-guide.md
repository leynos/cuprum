# Cuprum users' guide

Cuprum helps Python applications run a known set of external programs without
building shell command strings. This guide describes Cuprum 0.2.0. It starts
with a complete command, then continues through failures, output, input,
pipelines, policy, and production use. Each section builds on the ones before
it, so reading from the top is the gentlest route; each section also stands
alone for readers arriving from a search or a link.

The guide assumes working Python and some experience of running programs from a
terminal. It does not assume `subprocess` or `asyncio`: everything up to
[Going further](#going-further) uses the synchronous `run_sync()`.

Every Python example in this guide is executed by the project's test suite on
Linux, so it runs as printed there. Some examples have platform prerequisites;
for example, the
[file-redirection example](#send-a-stream-to-a-file-or-the-parent) uses
`StdioTarget.path()`, and running it raises `ValueError` on Windows instead of
producing the asserted result. Copy a Linux-compatible example into a file and
run it with `python` to experiment. Each example checks its own outcome with
`assert`, so most print nothing: silence means the example behaved as
described, and a failed check raises `AssertionError`. Add a `print()` wherever
a value is worth seeing. The examples that launch a child use the current
Python interpreter (`sys.executable`), which avoids assuming that an optional
executable such as git is installed. The [glossary](#glossary) at the end
defines recurring terms.

## Choose a path

The guide has three parts. Table 1 suggests where to start.

| Part                                                                       | Read it when                                                                          |
| -------------------------------------------------------------------------- | ------------------------------------------------------------------------------------- |
| [Install Cuprum](#install-cuprum) to [Migrate a caller](#migrate-a-caller) | Learning Cuprum: one task per section, in the order most people need them.            |
| [Going further](#going-further)                                            | An application relies on Cuprum: complete recipes for common tasks.                   |
| [Operational reference](#operational-reference)                            | Diagnosing or integrating: exact events, metrics, log records, and backend behaviour. |

_Table 1: The three parts of this guide._

Or jump straight to a task:

- **Run a first command:** [Run a command](#run-a-command).
- **Replace `subprocess` calls:** [Migrate a caller](#migrate-a-caller).
- **Migrate from Plumbum:** [Migrate from Plumbum](#migrate-from-plumbum).
- **Upgrade from Cuprum 0.1 or a 0.2.0 beta:** the
  [0.2.0 migration guide](v0-2-0-migration-guide.md).
- **Make a script dependable:** [handle failure](#handle-failure),
  [control output](#control-output), and
  [supply input and a deadline](#supply-input-environment-and-a-deadline).
- **Write output to a file, or feed in large input:**
  [send a stream to a file](#send-a-stream-to-a-file-or-the-parent) or
  [stream input from a producer](#stream-input-from-a-producer).
- **Keep a large output out of memory:**
  [capture policies](#capture-policies).
- **Run several commands:** [connect a pipeline](#connect-a-pipeline) or
  [run commands concurrently](#run-commands-concurrently).
- **Start a process that outlives the launcher:**
  [launch a detached command](#launch-a-detached-command).
- **Limit what may run:** [apply a policy](#apply-a-policy).
- **Supervise a long-running child:**
  [hold a running child](#hold-a-running-child-and-decide-when-to-stop-it) or
  [consume its output as bytes](#consume-output-from-a-running-child-as-bytes).
- **Watch runs in production:**
  [observe production runs](#observe-production-runs).
- **Something went wrong:** [troubleshoot a run](#troubleshoot-a-run).
- **An unfamiliar word:** the [glossary](#glossary).

## Install Cuprum

Cuprum requires Python 3.12 or newer. Cuprum 0.2.0 is currently published as a
beta, and installers skip prereleases unless asked, so a bare
`pip install cuprum` installs the older 0.1.0 release, which lacks most of what
this guide describes. Name the beta explicitly when installing with pip:

<!-- shell-example: install-pip -->

```shell
python -m pip install "cuprum>=0.2.0b3"
```

Or add it to a uv project:

<!-- shell-example: install-uv -->

```shell
uv add "cuprum>=0.2.0b3"
```

The same requirement keeps working once 0.2.0 itself is released. To confirm
which version is installed, check `importlib.metadata.version("cuprum")`.

This guide describes 0.2.0-beta3. An application still on an earlier beta lacks
some of what follows, so an `ImportError` or `AttributeError` for a name in
this guide usually means an older Cuprum is installed; the
[0.2.0 migration guide](v0-2-0-migration-guide.md) lists what each beta added.

That is everything needed to continue to [Run a command](#run-a-command). The
rest of this section is for readers who care which distribution was installed.

### Wheels, source distributions, and type information

The pure Python installation has no runtime dependencies. On glibc-based Linux
(x86_64 and aarch64, glibc 2.28 or newer), macOS (x86_64 and arm64), and
Windows (x86_64), pip selects a native wheel instead, which adds optional Rust
acceleration for pipelines; behaviour is the same either way. See
[Choosing a stream backend](#choosing-a-stream-backend) for details.

Each release also publishes a source distribution (`cuprum-<version>.tar.gz`)
on PyPI and on the GitHub Release, alongside the wheels. pip and uv install it
only when no wheel matches the current platform, or when asked for it
explicitly, for example `pip install --no-binary cuprum cuprum`. In practice the
`py3-none-any` wheel already covers every platform, so the sdist mainly
matters to packagers and to people building from source. Building or installing
from it always yields the pure Python package: its build backend (`uv_build`)
never compiles the Rust extension, even when a Rust toolchain is present, so
`is_rust_available()` then returns `False`. Install a platform wheel for native
acceleration; see [Choosing a stream backend](#choosing-a-stream-backend).

Cuprum ships a `py.typed` marker, so type checkers read its annotations under
[PEP 561](https://peps.python.org/pep-0561/) and infer the real types of the
symbols it exports. Every published distribution carries the marker — the pure
Python wheel, the native wheels, and the source distribution — so a source
build keeps the same typing support as a binary install. No configuration is
needed: a checker that resolves the installed package picks the marker up on
its own.

### What `import cuprum` loads

Public names resolve on first use rather than at import. A bare `import cuprum`
loads only the package itself — in the low single-digit milliseconds on CPython
3.13.13, against roughly 150 ms to import the whole surface, minimum of 20
fresh processes each — and touching a name such as `Program`,
`ProgramCatalogue` or `sh` imports just the module that defines it. The cost
therefore follows what a program actually reaches:

- `import cuprum` alone is the cheapest.
- `cuprum.Program` adds its own small module.
- `cuprum.ProgramCatalogue` pulls in `cuprum.catalogue`, which is larger.
- `cuprum.sh` still loads the whole run path, so a one-shot `run_sync` caller
  pays about what it did before. That cost is a separate, tracked question; the
  lazy facade does not change it.

Two consequences are worth knowing. Names are still the real objects from their
defining modules, so `cuprum.Program is cuprum.program.Program` and
`isinstance` and identity checks behave as before. The one behaviour an eager
facade had that this one does not is that importing the package no longer puts
the defining modules in `sys.modules`: after `import cuprum`, neither
`cuprum.sh` nor `cuprum.catalogue` is loaded, and reading a name loads only the
module that defines it. Code that inspects `sys.modules`, or that relies on
`import cuprum` having already imported a submodule for its side effects, must
import that module directly. And because an import now happens at the attribute
read rather than at `import cuprum`, a broken installation reports its
`ImportError` at the first use of the affected name. A program that wants to
fail early should touch the names it needs, or import their defining modules
directly, before doing work that assumes the package is sound.

## Run a command

Running a command takes four steps, and each one has a job:

1. **Declare the program.** `Program("git")` names an executable. It is a typed
   string, so a program name cannot be confused with an ordinary argument.
2. **Approve it in a catalogue.** A `ProgramCatalogue` is the list of programs
   the application may build commands for. Cuprum refuses to build anything
   that is not listed, which is how a typo or an unexpected tool is caught
   before it runs.
3. **Make a builder.** `sh.make()` checks the program against the catalogue
   and returns a builder. Calling the builder with arguments produces a
   `SafeCmd`: the program plus an argument vector, never a shell string.
4. **Run it.** `run_sync()` (or `await run()`) starts the child, waits for it,
   and returns a `CommandResult`.

The default catalogue already contains common tools such as `ECHO`, `GIT`, `LS`,
`RSYNC`, and `TAR`, so `sh.make(GIT)` works without one. For any other
executable, build a catalogue and pass it, either as an argument, as here, or
by activating it in a [scope](#apply-a-policy):

<!-- tested-example: first-command -->

```python
import sys

from cuprum import Program, ProgramCatalogue, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="my-script")
python = sh.make(Program(sys.executable), catalogue=catalogue)
command = python("-c", "print('hello, cuprum!')")
result = command.run_sync()
print(result.stdout, end="")
assert result.ok
assert result.stdout == "hello, cuprum!\n"
assert result.stderr == ""
```

Run it and `hello, cuprum!` appears. Note who printed it: the child's output
did not reach the terminal by itself. Cuprum captured it on the result, and the
script's own `print()` showed it. [Control output](#control-output) explains
that default and how to change it.

`run_sync()` suits a synchronous script. In an async application, use
`await command.run()` inside an async function. Both return `CommandResult`.

The synchronous entry points — `run_sync()`, `run_bytes_sync()`, and their
`Pipeline` counterparts — create and own a fresh event loop. They cannot be
called while another loop is running in the same thread, so calling one from a
coroutine raises `RunningEventLoopError` rather than running the command. The
error names the asynchronous method to await instead. Await `run()` or
`run_bytes()` from async code rather than wrapping the synchronous call.

Cuprum passes an argument vector directly to the child, without a shell: shell
quoting and pipes in a string are not interpreted.

## Handle failure

A command can go wrong at several points, and Cuprum reports each one
differently. Table 2 lists them in the order they can happen.

| What went wrong                      | When it is noticed                  | What the caller sees                           |
| ------------------------------------ | ----------------------------------- | ---------------------------------------------- |
| The program is not in the catalogue  | Building, in `sh.make()`            | `UnknownProgramError`                          |
| The active scope forbids the program | Running, before a process starts    | `ForbiddenProgramError`                        |
| The executable is not installed      | Running, at launch                  | `FileNotFoundError`                            |
| The child overran its deadline       | Running, when the `timeout` expires | `TimeoutExpired`                               |
| The child ran and exited non-zero    | After the run                       | A result with `ok == False` and an `exit_code` |

_Table 2: Where a command can fail, and how each failure is reported._

The first and last rows are the ones every script meets. `UnknownProgramError`
means `sh.make()` could not find a program in its catalogue — the explicit
argument, the innermost `scoped(catalogue=...)`, or `DEFAULT_CATALOGUE`. That
is a policy or configuration error, raised while building rather than running.
A child that exits non-zero is not an exception at all: the run returns a
result, and the caller decides what the exit code means.

<!-- tested-example: failures -->

```python
import sys

from cuprum import Program, ProgramCatalogue, UnknownProgramError, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="failures")
try:
    sh.make(Program("not-in-this-catalogue"), catalogue=catalogue)
except UnknownProgramError:
    pass
else:
    raise AssertionError("an unknown program should be rejected")

python = sh.make(Program(sys.executable), catalogue=catalogue)
result = python("-c", "import sys; sys.exit(7)").run_sync()
assert not result.ok
assert result.exit_code == 7
```

Treat a non-zero result according to the called tool's exit-code contract.
Inspect `stderr` for diagnostics, but do not parse it to decide whether
Cuprum's catalogue accepted the program. For a missing executable, check the
path or the child's inherited `PATH`.

Readers used to `subprocess.run(..., check=True)` should note the difference:
Cuprum never raises for a non-zero exit, so a script that must stop on failure
tests `result.ok` and raises its own error, as
[Migrate a caller](#migrate-a-caller) shows. The middle rows of Table 2 are
covered where they arise: scopes in [Apply a policy](#apply-a-policy), and
deadlines in
[Supply input, environment, and a deadline](#supply-input-environment-and-a-deadline).

## Build arguments deliberately

Each argument passed to a builder becomes exactly one entry in the child's
argument vector. An argument containing spaces remains one argument, and quotes,
`*`, `|`, and `$` are passed through literally because no shell is involved.

Positional and keyword arguments both accept `str`, `int`, `float`, `bool`,
`pathlib.Path`, and other path-like objects. Keyword arguments become
`--name=value`, with underscores in the name turned into hyphens, which suits
tools that accept that form:

<!-- tested-example: arguments -->

```python
import sys
from pathlib import Path

from cuprum import Program, ProgramCatalogue, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="arguments")
python = sh.make(Program(sys.executable), catalogue=catalogue)
command = python("-c", "print('two words')", Path("data.txt"), log_level=3)
assert command.argv == ("-c", "print('two words')", "data.txt", "--log-level=3")
assert command.argv_with_program == (sys.executable, *command.argv)
```

For a presence flag such as `--check`, pass it positionally: `check=True` would
produce `--check=True`. Booleans are values, not presence switches:
`porcelain=True` produces `--porcelain=True`, and `porcelain=False` produces
`--porcelain=False`. `None` raises `TypeError` in either position, so decide
whether to omit or substitute an optional flag before building.

### Execution options are not child flags

Names that configure _how_ a command runs are reserved: every field of
`ExecutionContext` (currently `env`, `env_mode`, `cwd`, `cancel_grace`,
`native_pump_cleanup_grace`, `timeout`, `stdout_sink`, `stderr_sink`,
`encoding`, `errors`, `tags`, `process_group`, and `teardown_timeout`) and the
parameters of `run_sync` (`output`, `timeout`, `context`, `stdin`). Passing one
to a builder as a keyword raises `TypeError` instead of rendering it as a child
flag, and the message names the right place for it:

<!-- tested-example: reserved-execution-options -->

```python
import sys

from cuprum import Program, ProgramCatalogue, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="reserved")
python = sh.make(Program(sys.executable), catalogue=catalogue)
try:
    python("-c", "print('unused')", cwd="/tmp")
except TypeError as exc:
    assert str(exc) == (
        "cwd is an execution option; pass ExecutionContext(cwd=...) to run_sync"
    )
else:
    raise AssertionError("cwd should not become a child flag")
try:
    python("-c", "print('unused')", timeout=5)
except TypeError as exc:
    assert str(exc) == "timeout is an execution option; pass timeout=... to run_sync"
else:
    raise AssertionError("timeout should not become a child flag")
```

Otherwise `cwd=repo_dir` would quietly become `--cwd=<path>` in the child's
argv, and a run that rejected the flag would fail loudly while one that ignored
it would run in the wrong directory. Pass the value where it belongs —
`run_sync(context=ExecutionContext(cwd=...), timeout=..., stdin=...)`, as
[Supply input, environment, and a deadline](#supply-input-environment-and-a-deadline)
shows. A tool whose command line genuinely takes such a flag still receives it
positionally, as `"--cwd=<dir>"`. Names merely resembling the reserved ones,
such as `working_dir` or `stdin_file`, are unaffected.

### Exactly which values are accepted

The accepted domain is published as the `ArgValue` alias,
`str | int | float | bool | Path | os.PathLike[str]`, importable from both
`cuprum` and `cuprum.sh`. The builder `sh.make()` returns is a
`SafeCmdBuilder`, whose signature states that domain, so a static type checker
rejects a bad argument at the call site as well as Cuprum rejecting it at run
time.

Any other type raises `TypeError` naming the real type, rather than being
rendered with `str()`: `bytes`, `list`, and a bare `object()` all fail. A
path-like value is converted with `os.fspath()`, so a `pathlib.Path` and any
other object implementing `__fspath__` both serialize to the same text; this
matches the convention the standard library follows for command arguments.
`ArgValue` names `os.PathLike[str]` rather than the unparameterized
`os.PathLike` because only a `__fspath__` returning text is accepted: one
returning `bytes` is rejected with the offending value quoted. Rejection tests
the value's real type, so a proxy that reports a supported `__class__` while
remaining a different type is still refused.

`bytes` arguments are rejected for the same reason, so decode caller-held
filesystem bytes before building the command. `os.fsdecode()` does that using
the configured filesystem encoding and error handler:

<!-- tested-example: filesystem-bytes-arguments -->

```python
import os
import sys

from cuprum import Program, ProgramCatalogue, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="fs-bytes")
python = sh.make(Program(sys.executable), catalogue=catalogue)
filesystem_argument = os.fsdecode(b"v\xc3\xbf")
command = python("-c", "pass", filesystem_argument)
assert command.argv == ("-c", "pass", filesystem_argument)
try:
    python("-c", "pass", b"v\xc3\xbf")
except TypeError:
    pass
else:
    raise AssertionError("bytes arguments should be rejected")
```

On POSIX, the default `surrogateescape` handler maps undecodable bytes to
surrogate code points, which round-trip unchanged when Python encodes the
argument for the child process. On Windows, the default `surrogatepass` handler
rejects undecodable bytes such as `b"v\xff"` with `UnicodeDecodeError`, so only
byte sequences the filesystem encoding accepts can pass through.

### Validated builders and project metadata

For domain-specific constraints, use the typed builders in `cuprum.builders`
for Git, rsync, and tar. They validate relevant paths, refs, and options at
construction time; see
[Wrap commands in project builders](#wrap-commands-in-project-builders).

Use `ProgramCatalogue.from_project(ProjectSettings(...))` when one project's
name, documentation locations, and noise rules should travel with its commands.
Cuprum stores noise rules for downstream log processing but does not apply them
itself. A catalogue that lists the same program twice raises
`DuplicateProgramError`; a multi-project `ProgramCatalogue(projects=...)` with
two projects of the same name raises `DuplicateProjectError`. Both are
`ValueError` subclasses importable from `cuprum.catalogue`.
[Define an application catalogue](#define-an-application-catalogue) shows a
complete example.

## Control output

### Capture and echo

By default Cuprum captures a child's output and keeps it quiet: `stdout` and
`stderr` on the result hold the decoded text, and nothing appears on the
terminal. _Echo_ mirrors output to the parent's streams as it arrives, which
suits progress a person is watching. The two are independent, so a run can
capture, echo, do both, or do neither. When capture is off, `stdout` and
`stderr` are `None`. All of this is chosen with one `RunOutputOptions` value,
passed as `output=`:

<!-- tested-example: capture-and-echo -->

```python
import io
import sys

from cuprum import ExecutionContext, Program, ProgramCatalogue, RunOutputOptions, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="capture-and-echo")
python = sh.make(Program(sys.executable), catalogue=catalogue)
command = python("-c", "import sys; print('out'); print('err', file=sys.stderr)")

captured = command.run_sync()
assert captured.stdout == "out\n" and captured.stderr == "err\n"

# Echo to a sink of our choosing, without keeping a copy.
terminal = io.StringIO()
echoed = command.run_sync(
    output=RunOutputOptions(capture=False, echo=True),
    context=ExecutionContext(stdout_sink=terminal, stderr_sink=terminal),
)
assert echoed.stdout is None and echoed.stderr is None
assert sorted(terminal.getvalue().splitlines()) == ["err", "out"]
```

`echo=True` mirrors both streams to `sys.stdout` and `sys.stderr` unless the
`ExecutionContext` names other sinks. `echo_stdout` and `echo_stderr` choose
each stream separately; either overrides `echo` for its own stream.

Echo normally limits each mirrored line to 64 KiB, including its truncation
marker and terminator; captured output remains complete. Set
`max_echo_line_bytes=None` only when unbounded mirroring is appropriate.

### Decoding captured output

Capture decodes each stream to text. The defaults are UTF-8 and
`errors="replace"`, so a byte the encoding cannot decode becomes `U+FFFD` in
`stdout` or `stderr` rather than ending the run: a child that writes a stray
`b"\xff"` still returns a result whose text is complete apart from that byte.
`ExecutionContext(encoding=…, errors=…)` replaces either default for both
streams, and the encoding also governs text supplied through
`StdinInput(text=...)`. Byte mode (`run_bytes()` and `run_bytes_sync()`)
applies no encoding to a captured stream at all. Its echo to a sink with a
`buffer` writes the child's bytes straight through, and its echo to a text sink
decodes as replacement text regardless. Two paths still consult the context's
settings, though. `StdinInput(text=...)` is encoded before the child starts, so
a misconfigured handler raises there even under byte mode; and a _bounded_ echo
that truncates a line decodes the retained prefix with the caller's handler, so
an unknown `errors` value raises `LookupError` from the truncation path. In
text mode, truncation with capture on and `errors="strict"` also raises
`UnicodeDecodeError` when the invalid byte falls inside the retained prefix.
With capture off, or with the byte outside that prefix, the truncation drops
the undecodable byte and mirrors a shorter prefix instead of raising.

This is not what `subprocess.run(..., text=True)` does. With no `encoding` and
no `errors`, `subprocess` opens the streams through `io.TextIOWrapper`, whose
encoding is the locale's (`locale.getencoding()`, or UTF-8 under UTF-8 Mode)
and whose error handler is `errors="strict"`. Three differences follow that a
launcher migrating a call can observe:

- **Encoding:** `subprocess` uses UTF-8 when UTF-8 Mode is on and
  `locale.getencoding()` otherwise, so it is locale-dependent only outside that
  mode; Cuprum reads UTF-8 either way. On a host whose locale is Latin-1, with
  UTF-8 Mode off, the same Latin-1 bytes decode under `subprocess` and become
  `U+FFFD` under Cuprum.
- **Error handler:** `"strict"` under `subprocess`, so an undecodable byte
  raises `UnicodeDecodeError`; `"replace"` under Cuprum, so the same byte
  becomes `U+FFFD` and the run returns a result.
- **Newlines:** `io.TextIOWrapper` translates line endings by default, so a
  child that writes `b"a\r\nb\r\n"` reaches the caller as `"a\nb\n"` under
  `subprocess`. Cuprum decodes the retained bytes without translating them, so
  the same child yields `"a\r\nb\r\n"`. Matching the codec and handler does not
  remove this difference; a caller that needs translated newlines must do it
  after the run.

The settings themselves live on `encoding=` and `errors=` for `subprocess` and
on `ExecutionContext(encoding=..., errors=...)` under Cuprum.

A caller replacing a `text=True` call that relied on the strict handler keeps
that contract by keeping the codec and naming the strict handler: for UTF-8
output, `ExecutionContext(encoding="utf-8", errors="strict")`, and another
codec where the child writes one. Naming UTF-8 unconditionally is not a drop-in
replacement, because a child whose output decodes under the old locale would
start raising. The following example runs the same child three ways, so the
difference is observed rather than asserted from the documentation alone:

<!-- tested-example: capture-decoding-defaults -->

```python
import subprocess
import sys

from cuprum import ExecutionContext, Program, ProgramCatalogue, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="decoding")
python = sh.make(Program(sys.executable), catalogue=catalogue)
# A valid UTF-8 "ok", then one byte no UTF-8 decoder accepts.
undecodable = "-c", "import sys; sys.stdout.buffer.write(b'ok \\xff\\n')"

# The default: UTF-8, and the offending byte becomes U+FFFD.
assert python(*undecodable).run_sync().stdout == "ok \ufffd\n", (
    "default decoding replaces the byte"
)

# subprocess.run(text=True) reaches the same codec with errors="strict", so the
# same bytes end that run instead of becoming U+FFFD. Naming the codec keeps the
# comparison to the error handler alone.
try:
    subprocess.run(
        [sys.executable, *undecodable],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
except UnicodeDecodeError:
    pass
else:
    raise AssertionError("subprocess should reject the byte")

# Newlines: TextIOWrapper translates them, Cuprum does not.
crlf = "-c", "import sys; sys.stdout.buffer.write(b'a\\r\\nb\\r\\n')"
translated = subprocess.run(
    [sys.executable, *crlf], capture_output=True, text=True, check=True
).stdout
assert translated == "a\nb\n", "TextIOWrapper translates line endings"
assert python(*crlf).run_sync().stdout == "a\r\nb\r\n", (
    "Cuprum keeps the decoded line endings"
)

# Keeping the codec and naming the strict handler recovers it under Cuprum.
strict = ExecutionContext(encoding="utf-8", errors="strict")
try:
    python(*undecodable).run_sync(context=strict)
except UnicodeDecodeError:
    pass
else:
    raise AssertionError("strict decoding should reject the byte")
```

Both settings are validated lazily, by the operation that first needs them, and
neither is a spawn-time check. An `encoding` naming no codec raises
`LookupError` when it is resolved: before the child starts if a
`StdinInput(text=...)` payload has to be encoded, and after the run if the only
use is decoding captured output. An `errors` handler the registry does not know
raises `LookupError` the first time it is _consulted_, which only happens when
an encoding or decoding error actually occurs. A `StdinInput(text=...)` payload
is encoded before the child starts, so a character the codec cannot represent
raises there — with the unknown handler named in the error — although nothing
is being decoded. Text the codec can represent encodes cleanly and the child
starts. A run that encodes nothing and whose output decodes cleanly therefore
never consults the handler at all, except in development mode (`-X dev`), which
checks it up front. Byte mode decodes no _capture_, so the bytes it returns
cannot raise from either setting.

Echo is a view rather than a capture, and still consults the encoding. Its
bounded form validates the codec before the first byte is read, so an unknown
`encoding` raises `LookupError` whether the sink is text or binary. A _known_
codec can still be refused: bounded echo requires an ASCII-compatible,
stateless encoding, so `encoding="utf-16"` raises `ValueError` and names
`max_echo_line_bytes=None` as the alternative. An unbounded echo needs a codec
only for a text sink, so `max_echo_line_bytes=None` with a sink that has a
`buffer` is the one combination that never looks it up.

Both are configuration mistakes, so fix the context rather than the command. A
setting that must be known-good before the child starts has to be checked by
the caller, because Cuprum will not have looked at it yet.

When the bytes matter more than their text, capture them undecoded instead; see
[Binary output](#binary-output). `result.streams.as_text(encoding=…, errors=…)`
then projects them to text at the point of use, with the codec and handler
written where a reader can see them.

### Captured results and type checkers

This subsection matters to code that is type-checked, or that tests the exact
class of a result; other readers can skip to
[Line-level output](#line-level-output).

A captured single-command text run returns `CapturedResult`, whose `stdout` and
`stderr` are always strings; an empty stream is `""`. Calling `run()` or
`run_sync()` without `output` or with `output=None` is typed as returning
`CapturedResult`. Passing explicit `RunOutputOptions` is typed as returning
`CommandResult`, because those options may disable capture, even when a
particular instance sets `capture=True`. That captured call still returns
`CapturedResult` at runtime. A variable typed `RunOutputOptions | None` also
has a `CommandResult` return type for the same reason.

Use `result.require_captured()` to narrow an explicit-options result. It
returns the same object if already narrowed, copies a result whose two streams
are strings, or raises `ValueError` with the missing stream names when capture
was off. The error points to `RunOutputOptions(capture=True)`.

`require_captured()` is the strict choice: use it, rather than coalescing an
optional stream with `or ""`, when the text itself is required. A blanket
`or ""` turns a forgotten capture request into an apparently empty diagnostic.
When an empty string is genuinely acceptable,
`result.streams.stdout.value_or("")` is the explicit lossy choice instead; both
are described together under
[Read any result through one typed output interface](#read-any-result-through-one-typed-output-interface).
`require_captured()` keeps an empty captured stream distinct from a stream that
was never captured, and neither choice proves the output was untruncated.

`CapturedResult` is a distinct dataclass, so it does not compare equal to a
`CommandResult` with the same fields. Exact checks such as
`type(result) is CommandResult` also fail for captured runs. Use
`isinstance(result, CommandResult)` for base-result checks and compare fields
individually when comparing results across these types.

> [!NOTE]
> A hand-built `CommandResult` test double does not compare equal to a real
> captured run, even when every field matches, because `==` also compares the
> class. Build the double as the type the real path returns, or compare the
> fields that matter instead of the results.

The narrowed type is promised only when both streams are decoded text. A run
that captures one stream and leaves the other uncaptured returns a
`CommandResult` with `None` for the stream it did not capture. A run whose
`FileBackedCapture` spilled a stream to a file also returns a `CommandResult`,
and that stream's `stdout` or `stderr` is `None`: the text is not in the
payload. The policy sets `keep_file=True` to retain the spill file, and the
record then names it under `captures`; see
[file-backed capture](#file-backed-capture). With the default
`keep_file=False`, the run removes the file before returning, so the spilled
text is discarded and only the record's byte count and path metadata remain,
unless removal fails: that failure is absorbed silently and leaves the file
behind. `require_captured()` raises `ValueError` naming such a stream rather
than reporting an empty string, because an absent payload and an empty stream
are different facts. See
[ADR-026](adrs/adr-0026-narrowed-results-only-for-complete-text-capture.md).

### Read any result through one typed output interface

An adapter that handles both a text result and a byte result does not need a
branch on the concrete class. `CommandResult`, `CapturedResult`, and
`BytesCommandResult` all expose a `streams` property, and every stream it holds
offers the same operations. A text result's views carry `str` payloads and a
byte result's carry `bytes`, so the type checker keeps each family specialized
while the code that reads them is shared.

| Operation                  | What it does                                                     |
| -------------------------- | ---------------------------------------------------------------- |
| `stream.value`             | The inline payload, or `None`. An empty `""`/`b""` is present.   |
| `stream.capture`           | The `CapturedStream` record for that stream, or `None`.          |
| `stream.require_value()`   | Return the payload, or raise `ValueError` if absent.             |
| `stream.value_or(default)` | Return the payload, or `_default_`; substitutes only for `None`. |
| `streams.require_values()` | Both payloads, or `ValueError` naming every absent stream.       |
| `stream.as_text(...)`      | A `StreamOutput[str]`, decoding bytes under the named codec.     |
| `streams.as_text(...)`     | Both streams projected to text, as one `OutputStreams[str]`.     |

_Table 3: The typed output operations shared by every command result._

Four facts are separate, and the interface is careful not to conflate them.
_Representation_ is whether a payload is text or bytes. _Inline availability_
is whether the payload reached this result at all: `None` means it did not.
_Retention_ is whether the payload is the whole stream or a bounded tail.
_Storage_ is the backing store the capture record reports, `"memory"` or
`"file"`. It is provenance, not a claim about current exclusive residency: a
byte-mode spill reports `storage == "file"` while also reading its bytes back
inline, and a recorded path does not guarantee the file is still readable. So
inline availability and the file's current readability are separate facts from
the recorded store. A present value says only that something reached this
result. It never means the stream was complete, and `None` never means the
child wrote nothing.

<!-- tested-example: strict-text-consumption -->

```python
import sys

from cuprum import Program, ProgramCatalogue, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="strict-text")
python = sh.make(Program(sys.executable), catalogue=catalogue)
result = python("-c", "print('hello')").run_sync()

# Strict policy: a missing stream is an error, and an empty one is not.
stdout, stderr = result.streams.require_values()
assert (stdout, stderr) == ("hello\n", "")
assert result.streams.stdout.require_value() == "hello\n"
```

`require_value` and `require_values` check presence alone. They preserve a real
empty payload, so a command that printed nothing yields `""` rather than an
error, and a command whose stream was never captured raises rather than
reporting a misleading empty string. Nothing is read from a file, and no claim
is made that the payload is the whole stream.

`require_captured()` remains the checked narrowing for a caller who wants the
narrowed `CapturedResult` class itself, with both streams typed `str`. For a
caller who only wants the two payloads, `streams.require_values()` says the
same thing without the class. Neither proves the output is untruncated: a
bounded capture is present and short, and its `capture` record reports the
shortfall.

When a default is required, `value_or` substitutes it only for an absent
payload. It is deliberately lossy: a text stream spilled to a file has no
inline payload, so it takes the default even though the child wrote a whole
stream. A defaulted string is therefore never evidence that the child produced
no output; read the record when that distinction matters.

Streams are captured independently, so one may be present while the other is
absent. Each view reports its own state, and the pair read raises only for the
stream that is missing:

<!-- tested-example: independent-stream-capture -->

```python
import sys

from cuprum import Program, ProgramCatalogue, RunOutputOptions, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="independent")
python = sh.make(Program(sys.executable), catalogue=catalogue)
command = python(
    "-c", "import sys; sys.stdout.write('kept'); sys.stderr.write('dropped')"
)

# Capture stdout alone; stderr is not retained at all.
result = command.run_sync(
    output=RunOutputOptions(capture_stdout=True, capture_stderr=False)
)
assert result.streams.stdout.require_value() == "kept"
assert result.streams.stderr.value is None
assert result.streams.stderr.value_or("<not captured>") == "<not captured>"
try:
    result.streams.require_values()
except ValueError as exc:
    assert "stderr" in str(exc) and "stdout" not in str(exc)
else:
    raise AssertionError("a missing stderr must fail the pair read")
```

<!-- tested-example: lossy-default-outcome -->

```python
import sys

from cuprum import Program, ProgramCatalogue, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="lossy-default")
python = sh.make(Program(sys.executable), catalogue=catalogue)
result = python("-c", "import sys; sys.stderr.write('oops')").run_sync()

# A deliberately lossy projection: an absent stream becomes an empty scalar.
outcome = {
    "exit_code": result.exit_code,
    "stdout": result.streams.stdout.value_or(""),
    "stderr": result.streams.stderr.value_or(""),
}
assert outcome["stdout"] == ""
assert outcome["stderr"] == "oops"
```

#### Project bytes into text, deliberately

A byte result's payload is the child's own bytes. Keep it that way for a
successful binary artefact, and project to text only when a diagnostic needs
text. `streams.as_text(encoding=..., errors=...)` decodes the bytes the run
retains and returns a fresh text view over the same capture records; the
original payloads and records are untouched.

<!-- tested-example: diagnostic-projection -->

```python
import sys

from cuprum import Program, ProgramCatalogue, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="diagnostic-projection")
python = sh.make(Program(sys.executable), catalogue=catalogue)
result = python(
    "-c",
    "import sys; sys.stdout.buffer.write(b'raw\\xffbytes'); sys.stderr.write('note')",
).run_bytes_sync()

# The success payload stays binary.
assert result.streams.stdout.require_value() == b"raw\xffbytes"

# The diagnostic asks for text, with an explicit codec and error policy.
text = result.streams.as_text(encoding="utf-8", errors="replace")
assert text.stdout.value == "raw�bytes"
assert text.stderr.value == "note"
```

Text projection is not a native text run. It decodes what the run retained,
which after a bound is a byte tail that may begin inside a code point. The last
two bytes of `"AéB".encode("utf-8")` decode with replacement to `"�B"`, whereas
native bounded text capture trims forwards to a code point boundary and yields
`"B"`. Neither recovers the bytes the bound discarded. Text parameters cannot
reinterpret text that was already decoded, so a `str` payload passes through
unchanged whatever codec is named. A text-only or absent stream consults no
codec at all, so it succeeds even if the codec name is unknown. For a `bytes`
payload, the codec name is checked whenever the bytes are decoded, but an
error-handler name is only checked when a decode actually fails, so clean bytes
can accept an unknown handler and raise `LookupError` only on later invalid
input; development mode (`-X dev`) and debug builds check it earlier.

A single adapter can consume either family through the common projection. The
published recipe reads the views, projects them to text once, and takes
explicit defaults, with no `isinstance` branch and no cast:

<!-- tested-example: common-diagnostic-outcome -->

```python
import sys

from cuprum import (
    BytesCommandResult,
    CommandResult,
    Program,
    ProgramCatalogue,
    sh,
)


def diagnostic(result: CommandResult | BytesCommandResult) -> dict[str, object]:
    """Normalize either result family into one text outcome."""
    text = result.streams.as_text(encoding="utf-8", errors="replace")
    return {
        "exit_code": result.exit_code,
        "stdout": text.stdout.value_or(""),
        "stderr": text.stderr.value_or(""),
    }


catalogue = ProgramCatalogue.from_programs(sys.executable, name="common-outcome")
python = sh.make(Program(sys.executable), catalogue=catalogue)
text_result = python("-c", "print('ok')").run_sync()
byte_result = python("-c", "print('ok')").run_bytes_sync()
assert diagnostic(text_result)["stdout"] == "ok\n"
assert diagnostic(byte_result)["stdout"] == "ok\n"
```

A binary success payload is kept binary; a diagnostic that needs text asks for
the projection explicitly; and a defaulted scalar is a lossy convenience, not a
completeness claim.

#### Project partial timeout output

A timed-out run reports whatever reached the parent before the deadline on
`TimeoutExpired.output` and `.stderr`, and each of those fields is independently
`str | bytes | None`. `project_partial_outputs` applies the same normalization
to that pair, taking each field's own union and preserving absence:

<!-- tested-example: partial-timeout-normalization -->

```python
from cuprum import TextDecoding, TimeoutExpired, project_partial_outputs

error = TimeoutExpired(cmd=("python", "-c", "pass"), timeout=0.5, output=b"part")
error.stderr = "problem"

views = project_partial_outputs(
    stdout=error.output,
    stderr=error.stderr,
    decoding=TextDecoding(encoding="utf-8", errors="replace"),
)
assert views.stdout.value == "part"
assert views.stderr.value == "problem"
# The exception is unchanged, and an absent field stays absent.
assert error.output == b"part" and error.stderr == "problem"
assert project_partial_outputs(stdout=None, stderr=None).stdout.value is None
```

The helper builds no result and claims no completeness: a timeout diagnostic
must not read as a settled success. The same two payloads that describe the
failure are what it normalizes, so nothing is invented.

### Line-level output

To react to each line as it arrives, pass a callback as `on_line`. It receives a
`LineEvent` carrying the stream name, the arrival time, and the line's text
without its terminator. It observes decoded lines even when capture and echo
are both off:

<!-- tested-example: output -->

```python
import sys

from cuprum import Program, ProgramCatalogue, RunOutputOptions, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="output")
python = sh.make(Program(sys.executable), catalogue=catalogue)
lines = []
result = python("-c", "print('one'); print('two')").run_sync(
    output=RunOutputOptions(capture=False, on_line=lines.append),
)
assert result.ok and result.stdout is None
assert [(line.stream, line.text) for line in lines] == [
    ("stdout", "one"),
    ("stdout", "two"),
]
```

The callback runs synchronously and should return promptly. Line order is
guaranteed within each stream, not across streams.

Three more facts are worth knowing before relying on a callback:

- **A callback that raises ends the run.** For a single command, Cuprum stops
  the child and the callback's error reaches the caller. A pipeline reports the
  error only once every stage has exited. See
  [When a line callback fails](#when-a-line-callback-fails).
- **A very long line arrives in pieces.** A line with no terminator is
  delivered in fragments of at most `max_line_chars` characters (64 Ki by
  default), so no single callback argument grows without limit. See
  [Lines that never end](#lines-that-never-end). The bound covers what a
  callback receives, not what the run keeps: with capture on, the whole output
  is still held in the parent's memory. To limit that, turn capture off or
  choose a [bounded](#bounded-capture) or [file-backed](#file-backed-capture)
  policy.
- **A pipeline observes its outward-facing streams.** `on_line` on a pipeline
  run sees final-stage stdout and every stage's stderr; interior stdout feeds
  the next stage instead.

Async code that wants to pull lines at its own pace, rather than be called
back, uses `SafeCmd.lines()` instead: an async iterator of the same `LineEvent`
values, with backpressure.
[Stream lines as they arrive](#stream-lines-as-they-arrive) shows it in use.

### When an echo destination fails

A sink can fail while echoing: a text-only console may be unable to encode the
child's output, or the reader at the other end of a pipe may go away.
`CommandResult.relay_fallbacks` records each handled sink failure by stream,
without including output content. A text-only sink that cannot encode the
child's bytes is always handled: echo stops for that stream while capture
completes. A sink whose destination has closed is handled only when the run
opts in.

Pass `RunOutputOptions(broken_pipe_policy=BrokenPipePolicy.BEST_EFFORT)` to
stop echoing the affected stream when it raises `BrokenPipeError`, so capture,
line observation, and child reaping continue and `run_sync` still returns a
result whose `relay_fallbacks` names the `broken_pipe` category. The default,
`BrokenPipePolicy.STRICT`, propagates the error and aborts the run. Only
`BrokenPipeError` is affected; any other sink `OSError` propagates under both
policies.

`BrokenPipePolicy` is exported from the package root next to
`RunOutputOptions`, so an existing
`from cuprum import Program, ProgramCatalogue, RunOutputOptions, sh` line only
needs `BrokenPipePolicy` added to it. Echo policy covers only cuprum's own
writes during a run;
[Preserve the exit status through a closed pipe](#preserve-the-exit-status-through-a-closed-pipe)
covers the interpreter's final flush at shutdown.

### Quiet children

A long build or download can go quiet for minutes, and a silent terminal is
hard to tell apart from a stuck one. `RunOutputOptions(idle_after=30.0)`
enables an optional heartbeat after 30 seconds without outward output, then
once per further silent interval. The default is off. The built-in notification
is one line, such as `[cuprum] still running cargo (idle 30s, total 4m10s)`,
written to the configured stderr sink or `sys.stderr`; it is never mixed into
captured child output. A pipeline monitors its final stdout and all stage
stderr streams.

`on_idle(total, idle)` replaces the built-in notification, receiving the
seconds since the run started and since output was last seen:

<!-- tested-example: idle-heartbeat -->

```python
import sys

from cuprum import Program, ProgramCatalogue, RunOutputOptions, sh
from cuprum.idle_observation import observe_idle

catalogue = ProgramCatalogue.from_programs(sys.executable, name="idle")
python = sh.make(Program(sys.executable), catalogue=catalogue)
heartbeats = []
events = []
with observe_idle(events.append):
    result = python("-c", "import time; time.sleep(0.6)").run_sync(
        output=RunOutputOptions(
            idle_after=0.1,
            on_idle=lambda total, idle: heartbeats.append((total, idle)),
        ),
    )
assert result.ok
assert heartbeats, "a silent child should produce at least one heartbeat"
assert [(e.elapsed_total, e.elapsed_idle) for e in events] == heartbeats
```

Without bounded delivery, the renderer's sink write and flush run on the
command's event loop; keep them prompt. `on_idle` is always called
synchronously on that loop, even when bounded delivery is enabled, so the
callback must also stay prompt. A heartbeat reports silence, not a deadlock,
and does not alter the deadline or exit status.

For structured observations, register a hook with
`cuprum.idle_observation.observe_idle` around the command or pipeline. Each
heartbeat supplies a frozen `IdleEvent` with the observation scope, elapsed
total and idle seconds, and an execution ID for single commands. Pipeline
events have no execution ID because one aggregate heartbeat watches output from
several stages. The hook runs synchronously on the run's event loop and must
return promptly. A blocking hook can delay stream reads, timeout handling and
cancellation. Hand slow exports off to a bounded queue without waiting for
space. Ordinary exceptions, an explicitly raised `asyncio.CancelledError` and
invalid return values are isolated from the command. As with the synchronous
heartbeat diagnostic, `KeyboardInterrupt` and `SystemExit` retain their
process-level behaviour. The existing `on_idle` callback continues to receive
its two elapsed values and replaces the text renderer. Registering a structured
observer does not replace either `on_idle` or the built-in renderer.

`cuprum.adapters.idle.IdleMetricsHook` records a heartbeat counter with only
the bounded command or pipeline scope label. `IdleTracingHook` adds the event
to a caller-owned span. Both adapters use the same failure-isolated channel.

A failed observer retires for the run. The `cuprum.idle` logger attempts one
warning with `cuprum_action=idle_observer_disabled`, `cuprum_scope`, a bounded
`cuprum_error_type` category and, for commands, `cuprum_exec_id`. There is no
disablement counter because the collector itself may have failed. For owned
handles, register around the first wait or stop, when the watchdog starts.

Observers receive the heartbeat before the notification attempt. If `on_idle`
raises an ordinary exception or returns a value other than `None`, the watchdog
stops for that run. A synchronous diagnostic write failure has the same effect.
The current observation still counts and no later events follow. A failed
observer alone leaves the watchdog running.

To move the built-in heartbeat write off the loop, opt in to bounded delivery
through `RunOutputOptions`:

<!-- tested-example: bounded-delivery-idle -->

```python
import io
import sys

from cuprum import (
    BoundedDelivery,
    ExecutionContext,
    Program,
    ProgramCatalogue,
    RunOutputOptions,
    sh,
)

catalogue = ProgramCatalogue.from_programs(sys.executable, name="idle-delivery")
python = sh.make(Program(sys.executable), catalogue=catalogue)
heartbeat_log = io.StringIO()
result = python("-c", "import time; time.sleep(0.08)").run_sync(
    output=RunOutputOptions(
        idle_after=0.02,
        delivery=BoundedDelivery(max_queued_bytes=64 * 1024),
    ),
    context=ExecutionContext(stderr_sink=heartbeat_log),
)

assert result.ok
assert heartbeat_log.getvalue().startswith("[cuprum] still running")
```

The same option moves echoed child output to one run-owned daemon worker. Its
single FIFO preserves the order in which the loop enqueues stdout and stderr
chunks, including in pipelines. `max_queued_bytes` bounds queued payload bytes,
accounted from each original output chunk before decoding; one payload already
being written can be in flight separately. If a chunk would exceed the bound,
Cuprum drops that presentation chunk without blocking the loop and reports its
byte count as `DROPPED`. Captured output remains complete.

A single chunk larger than `max_queued_bytes` is dropped even when the queue is
empty. Choose a bound at least as large as the largest expected output chunk.

### Send a stream to a file or the parent

Capture keeps output in memory for the caller to read. When output should land
somewhere else, such as a log file or the parent's own terminal, redirect the
stream instead. `RunOutputOptions.stdout` and `.stderr` accept a `StdioTarget`,
and the four kinds differ in who owns the destination (Table 4).

| Target                  | The child's stream goes to                                                | Owned by |
| ----------------------- | ------------------------------------------------------------------------- | -------- |
| `StdioTarget.pipe()`    | A pipe Cuprum reads, for capture, echo, line observation, or a heartbeat. | Cuprum   |
| `StdioTarget.inherit()` | The parent's own stream, passed straight through.                         | Parent   |
| `StdioTarget.path(p)`   | The file at `p`, opened just before the spawn and closed just after.      | Cuprum   |
| `StdioTarget.fd(f)`     | A descriptor or open file object; flushed before the spawn, never closed. | Caller   |

_Table 4: Standard-stream targets._

When a stream is left unset, Cuprum uses a pipe if something needs to read it
and discards the output otherwise. `inherit()` is therefore the way to let an
unobserved stream reach the parent's terminal. For `stdin`, an unset target
gives the child `devnull`, which reads end-of-file at once; `inherit()` is the
way to hand it the parent's own input. See
[A command with no input reads end-of-file](#a-command-with-no-input-reads-end-of-file).

Any target other than `pipe()` counts as a redirect. Capture is on by default,
so pass `capture=False` when redirecting stdout:

<!-- tested-example: redirect-stdout-to-a-file -->

```python
import sys
import tempfile
from pathlib import Path

from cuprum import Program, ProgramCatalogue, RunOutputOptions, StdioTarget, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="redirect")
python = sh.make(Program(sys.executable), catalogue=catalogue)
log = Path(tempfile.mkdtemp()) / "out.log"
result = python("-c", "print('redirected')").run_sync(
    output=RunOutputOptions(capture=False, stdout=StdioTarget.path(log)),
)
assert result.stdout is None, "a redirected stream is not captured"
assert log.read_text(encoding="utf-8") == "redirected\n"
```

A few combinations are contradictory, and Cuprum rejects them with `ValueError`
before the child starts, rather than silently choosing one side:

- **Capture or echo with a redirected stream, including `inherit()`.** Both
  read from a pipe, and a redirected stream has none. Line observation and the
  heartbeat are not rejected, but they see nothing from a redirected stream.
- **One path for both stdout and stderr.** Each open starts at offset 0, so
  the two streams would overwrite each other. Use two paths, or one `fd()`
  target the caller manages.
- **A redirected stdout with `lines()`, or either stream with `start()`.** Both
  read the child's output in the parent. Use `run()` or `run_sync()` instead.
- **An inherited stdin alongside a stdin source.**
  `RunOutputOptions(stdin=StdioTarget.inherit())` with `stdin=StdinInput(...)`
  or `stdin=StdinStream(...)` gives two answers to where the input comes from.
  This is checked when the run starts. A `pipe()` stdin target with a source is
  accepted, because the source is written through that pipe.
- **Targets on a `Pipeline`.** Redirect a single command instead.
- **`path()` or `fd()` on Windows.** File and descriptor redirection needs
  POSIX descriptors; `pipe()` and `inherit()` work everywhere.

Reusing one `fd()` target across several runs shares its file offset, so each
run continues where the previous one stopped. `RunOutputOptions.stdin` accepts
only `pipe()` and `inherit()`: the input itself is passed to the run call's
`stdin=` argument, as it has always been; see
[Stream input from a producer](#stream-input-from-a-producer).

### Binary output

Capture decodes by default, so `stdout` and `stderr` are strings and bytes the
child wrote that are not valid UTF-8 arrive with each offending byte replaced by
`U+FFFD`. That is the right answer for text and the wrong one for anything
else, such as an archive or an image: a decoded capture cannot be turned back
into the bytes the child wrote.

`SafeCmd.run_bytes()` and `Pipeline.run_bytes()`, with their `run_bytes_sync()`
counterparts, are the same runs as `run()` and `run_sync()` with capture left
undecoded:

<!-- tested-example: binary-output -->

```python
import sys

from cuprum import Program, ProgramCatalogue, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="binary-output")
python = sh.make(Program(sys.executable), catalogue=catalogue)
payload = bytes(range(256)) + b"\xff\x00\xfe\x80"
result = python(
    "-c", f"import sys; sys.stdout.buffer.write({payload!r})"
).run_bytes_sync()
assert result.ok
assert result.stdout == payload
```

The same command through `run_sync()` reports `stdout` as text: a `str` of the
same length whose invalid bytes have each become `U+FFFD`, which is why the
comparison above can only pass in binary mode.

A byte result exposes the same typed output interface as a text result:
`result.streams` is an `OutputStreams[bytes]`, and `require_value`, `value_or`,
and `require_values` keep the payload as `bytes`. Reach text only through an
explicit projection, `result.streams.as_text(encoding=…, errors=…)`, so a
successful binary artefact is never silently decoded. See
[Read any result through one typed output interface](#read-any-result-through-one-typed-output-interface).

#### What byte mode changes, and what it leaves alone

The byte-mode entry points take the same `output`, `timeout`, `context`, and
(for a single command) `stdin` arguments, and return `BytesCommandResult` or
`BytesPipelineResult` instead of their text-mode counterparts. Those two
classes declare the same fields as `CommandResult` and `PipelineResult`, so
each command or stage keeps the full set of measurements (`pid`, `started_at`,
`duration`, `max_rss_bytes`, `user_cpu_seconds`, `system_cpu_seconds`, and
`relay_fallbacks`). The output fields of a `BytesCommandResult` are
`bytes | None`, and each stage of a `BytesPipelineResult` is a
`BytesCommandResult`.

Byte-exact results carry `captures` too, with the same records and meaning as
in text mode, and `BytesPipelineResult.captures` reads the final stage exactly
as its `stdout` does. A byte payload cannot say on its own whether a policy
shortened it, moved it to a file, or failed to retain it, so the records are
how a `run_bytes()` caller learns any of that. This separation of payload from
record describes results the library returns: a result a caller builds by hand
may omit its `captures` records whatever its payloads are. A bounded byte
capture returns the retained bytes and reports the discarded count, and a
spilled byte capture returns the bytes read back from its file.

Text remains the default, and the mode is explicit: `run()` never returns bytes
and `run_bytes()` never returns text, so a mismatch is a bug rather than a
runtime surprise. Everything the text-mode entry points promise still holds —
timeout partial output is carried through in the same field, `capture=False`
still yields `None` rather than `b""`, and an external cancellation still
re-raises `asyncio.CancelledError` instead of being reported as a timeout.

Binary mode covers capture. A run that asks for `on_line` cannot be given one:
the capture it returns is byte-exact, so a callback carrying decoded text would
be a second, contradictory contract for the same stream.
`run_bytes(output=RunOutputOptions(on_line=lines.append))` is rejected with
`ValueError` before the child is spawned. Echoing, sinks, and idle heartbeats
are unaffected, since they mirror output rather than report it; a sink that
cannot encode the child's bytes records a `RelayFallback` exactly as it does in
text mode.

The refusal applies only to a caller-supplied `on_line`. Structured observation
registered with `sh.observe()` still fires in byte mode: those hooks receive
decoded lines, so undecodable bytes are replaced in the _event_ while the
captured payload keeps the child's own bytes. The two travel on separate
channels, and neither is a substitute for the other.

That replacement is scoped to byte mode. `ExecutionContext.errors` keeps its
meaning everywhere else: a text-mode run with `errors="strict"` still raises
`UnicodeDecodeError` from line observation and from echo on undecodable bytes.
A byte-exact run instead returns the child's own bytes for the caller to
validate. The capture cannot both promise bytes nobody decoded and let decoding
decide its outcome — though two narrow paths still decode, as
[Decoding captured output](#decoding-captured-output) records: an encoded
`StdinInput(text=...)` payload, and a bounded echo that truncates a line.

For a pipeline, the same rule applies to each stage: only the final stage's
stdout is captured, interior stdout feeds the next stage and is reported as
`None`, and each stage reports its own `stderr`.
[Byte-exact runs in telemetry](#byte-exact-runs-in-telemetry) describes how
logs, metrics, and traces tell the two modes apart.

### Keep less output in memory

Capture holds a child's whole output in the parent's memory. That is the right
default for the short output most commands produce, and the wrong one for a
command that can write far more than the caller will read. A capture policy
bounds what the result keeps: `BoundedCapture` retains only the tail of a
stream, `HeadBoundedCapture` retains only its head, and `FileBackedCapture`
moves a long stream to a file. Each stream can have its own policy, and the
result says what was dropped or moved. See
[Capture policies](#capture-policies).

## Supply input, environment, and a deadline

Everything about _how_ a command runs, as opposed to _what_ it runs, is passed
to `run_sync()` or `run()` rather than to the builder:

- **Input:** `stdin=StdinInput(text=...)` sends text, encoded with the
  context's encoding; `StdinInput(data=...)` sends bytes. Specify only one. For
  input too large to hold in memory, stream it instead; see
  [Stream input from a producer](#stream-input-from-a-producer). A command
  given no input reads `devnull` and sees end-of-file at once, so it never
  waits on the parent's terminal, redirected file, or open pipe; see
  [A command with no input reads end-of-file](#a-command-with-no-input-reads-end-of-file).
- **Environment and directory:** `context=ExecutionContext(...)` carries `env`,
  `cwd`, and the other per-run settings. `env` is layered over the live parent
  environment under the default `EnvMode.OVERLAY`, so an empty mapping still
  inherits it. `EnvMode.REPLACE` (imported from `cuprum.context`) instead
  starts the child from an empty environment, so only the supplied mapping is
  visible; see
  [Choose how a child environment is composed](#choose-how-a-child-environment-is-composed).
  `cwd` changes the child's working directory.
- **Deadline:** `timeout=` sets a limit in seconds. A call-level `timeout`
  overrides `ExecutionContext.timeout`.

<!-- tested-example: input-and-context -->

```python
import sys

from cuprum import Program, ExecutionContext, ProgramCatalogue, StdinInput, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="input")
python = sh.make(Program(sys.executable), catalogue=catalogue)
command = python(
    "-c", "import os,sys; print(os.getenv('CUPRUM_EXAMPLE'), sys.stdin.read())"
)
result = command.run_sync(
    context=ExecutionContext(env={"CUPRUM_EXAMPLE": "ready"}),
    stdin=StdinInput(text="hello"),
    timeout=5,
)
assert result.stdout == "ready hello\n"
```

A timeout raises `TimeoutExpired` rather than returning a result, so catch it
separately from a non-zero exit;
[Handle a slow command](#handle-a-slow-command) shows how. Cancelling an async
run also starts child teardown. `cancel_grace` in `ExecutionContext` configures
the wait between termination and forced kill, and defaults to 0.5 seconds. When
the caller needs to decide later when a child stops, `start()` hands back an
owned handle to stop by hand instead; see
[hold a running child](#hold-a-running-child-and-decide-when-to-stop-it).

### Stream input from a producer

`StdinInput` holds the whole payload in memory. For input that is large, or
that is produced as the run goes, pass `stdin=StdinStream(chunks=...)` with an
async iterable instead:

<!-- tested-example: streaming-stdin -->

```python
import sys
from collections.abc import AsyncIterator

from cuprum import Program, ProgramCatalogue, StdinStream, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="stream-input")
python = sh.make(Program(sys.executable), catalogue=catalogue)


async def rows() -> AsyncIterator[str]:
    for number in range(1, 1001):
        yield f"row {number}\n"


count_lines = python("-c", "import sys; print(sum(1 for _ in sys.stdin))")
result = count_lines.run_sync(stdin=StdinStream(chunks=rows()))
assert result.stdout == "1000\n"
```

Cuprum pulls one chunk, writes it, and waits for the write to drain before
pulling the next, so a slow reader slows the producer down rather than letting
input pile up in memory. A drained write is not proof that the child has read
the chunk: some bytes can still sit in the transport buffer or the OS pipe.
Each chunk is held in full while it is written, so yield chunks of a bounded
size when peak memory matters.

- **Chunk types:** a `str` chunk is encoded with the context's `encoding` and
  `errors`, and a character split across two chunks is still encoded correctly.
  A `bytes` chunk is written as it is.
- **Producer failure:** if the producer raises, or yields something that is
  neither `str` nor `bytes`, Cuprum terminates the child and raises
  `StdinSourceError`, with the original exception as `__cause__`. Cancellation
  propagates unchanged.
- **A child that stops reading:** closing stdin early, as `head` does, is not
  an error. The run continues to the child's exit code, and the cut-short write
  is reported as a `stdin_error` event.
- **Clean-up:** on every exit path, Cuprum closes the child's stdin and then
  calls the producer's `aclose()`, when it has one. Both waits are bounded: a
  producer whose `aclose()` takes longer is cancelled, and one that ignores the
  cancellation may still be cleaning up after the run returns. A generator
  needs no closing by the caller.

### A command with no input reads end-of-file

A run that supplies no `stdin=` source and no `RunOutputOptions.stdin` target
gives the child `devnull`. The child reads zero bytes and sees end-of-file
immediately, whatever the parent's own stdin is: a terminal, a redirected file,
or a pipe whose writer stays open. A command given no input therefore never
waits on input that will not arrive, and concurrent runs cannot compete for the
same parent stream.

<!-- tested-example: stdin-default -->

```python
import sys

from cuprum import Program, ProgramCatalogue, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="stdin-default")
python = sh.make(Program(sys.executable), catalogue=catalogue)
reader = python("-c", "import sys; print(repr(sys.stdin.read()))")
result = reader.run_sync(timeout=5)
assert result.stdout == "''\n"
```

This is a deliberate difference from `subprocess`, which inherits the parent's
stdin when no `stdin` argument is given. Inherit explicitly when the child
should read the parent's own input, such as a wrapper passing a redirected file
through:

<!-- tested-example: stdin-inherit -->

```python
import os
import sys
import tempfile
from pathlib import Path

from cuprum import Program, ProgramCatalogue, RunOutputOptions, StdioTarget, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="stdin-inherit")
python = sh.make(Program(sys.executable), catalogue=catalogue)
reader = python("-c", "import sys; print(repr(sys.stdin.read()))")

# Inheritance reads this process's own descriptor 0. Redirect it from a file so
# the example terminates from a terminal as well as under the test runner, then
# restore the descriptor afterwards.
payload = Path(tempfile.mkdtemp()) / "parent-stdin.txt"
payload.write_text("redirected parent input", encoding="utf-8")
saved = os.dup(0)
with payload.open(encoding="utf-8") as handle:
    os.dup2(handle.fileno(), 0)
    try:
        result = reader.run_sync(
            output=RunOutputOptions(stdin=StdioTarget.inherit()),
            timeout=5,
        )
    finally:
        os.dup2(saved, 0)
        os.close(saved)
assert result.stdout == repr("redirected parent input") + "\n"
```

`StdioTarget.inherit()` is the only way to hand a child the parent's stdin. An
explicit `StdioTarget.pipe()` with no source is different again: the child gets
a library-owned pipe that is closed at once, so it also reads end-of-file, but
the run owns a pipe rather than passing `/dev/null`. Naming `inherit()` beside a
`stdin=` source is refused before the child starts, because the two disagree
about where input comes from.

## Connect a pipeline

Join commands with `|`, as a shell does, to feed each command's stdout to the
next command's stdin. No shell is involved: Cuprum starts every stage and
connects them itself. Running the pipeline returns a `PipelineResult`. Its
`stdout` is the final stage's output, since only that stage's stdout is
captured, and `stages` holds one result per command. Check `ok`, or
`failure_index` for the stage that failed first, rather than the final stage's
exit code alone: the final stage can succeed after an earlier one failed.

<!-- tested-example: pipeline -->

```python
import sys

from cuprum import Program, ProgramCatalogue, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="pipeline")
python = sh.make(Program(sys.executable), catalogue=catalogue)
producer = python("-c", "print('hello')")
consumer = python("-c", "import sys; print(sys.stdin.read().upper(), end='')")
result = (producer | consumer).run_sync()
assert result.ok
assert result.stdout == "HELLO\n"
assert [stage.exit_code for stage in result.stages] == [0, 0]
```

With capture enabled, the final stage's `stdout` and every stage's `stderr` are
strings, including `""` for empty streams. The final stage can be narrowed with
`result.final.require_captured()`; an interior stage raises `ValueError`
because its `stdout` was passed to the next process. Pipeline results keep their
`PipelineResult` type and optional stream annotations.

The typed output views are reached through a stage, not the pipeline: use
`result.final.streams` for the last stage and `result.stages[i].streams` for
any other. There is no pipeline-wide `streams`, because a pipeline has no
single stdout/stderr pair — an interior stage's stdout is relayed to the next
stage and reported as `None`, while its stderr is its own. Reading each stage's
views is what keeps that distinction visible.

Timeouts still raise `TimeoutExpired`, whose `output` and `stderr` remain
`str | bytes | None` because the streams may be partial when the child stops.

When a non-final stage fails while peers remain active, Cuprum terminates those
peers. The first observed failure is recorded in `failure_index`;
near-simultaneous completions may use stage order as a tie-break. Interior
stdout is consumed by the next stage and appears as `None` in that stage's
result.

### When a stage stops reading early

This subsection describes what happens when a later stage exits before an
earlier one has finished writing, as `head` does. It matters for pipelines
whose producers write without limit; others can skip it.

An interior stage's stdout is pumped into the next stage's stdin. If a
downstream stage exits before the upstream producer has finished, Cuprum keeps
draining the upstream output for a bounded window, so a producer that writes a
finite burst usually finishes normally. If that window expires, Cuprum attempts
to close the upstream read transport rather than leaving it open and unread.
When that close succeeds, a producer that is still writing receives a broken
pipe and normally exits non-zero, so the pipeline settles promptly instead of
waiting for a stage blocked on a full pipe that nothing drains. That failure
counts like any other: it can be the pipeline's first failure, so the fail-fast
rule above also terminates any stage still running, including a downstream
stage that had stopped reading but had not yet exited. In that case
`PipelineResult.ok` is `False` because the producer failed, while every stage's
recorded exit status and captured output remain available in
`PipelineResult.stages`.

The release is best-effort, so it narrows the problem rather than removing it.
A burst can outlast the drain window, the reader may have no transport to close
or one that is already closing, a close can fail, and a producer can ignore the
broken pipe and keep writing. When completion must be bounded whatever the
producer does, pass a pipeline `timeout` so the run ends with `TimeoutExpired`
instead of waiting on that stage.

The bounded drain and the reader release apply to every hop, whichever backend
carries it. A hop that declines the Rust backend, every hop of a Python-backend
pipeline, and a successful native Rust hand-off all settle an early downstream
close the same way: the bounded window runs against the upstream reader, and
when it expires Cuprum attempts to close the reader transport. A producer that
never stops writing therefore reaches the same bounded window under either
backend, rather than running until the pipeline's own deadline on one of them.
Release remains best-effort on both backends: a transport that is absent or
already closing, a close that fails, or a producer that ignores the broken pipe
still leaves a pipeline `timeout` as the bound of last resort.

Because a forced close can be the reason a pipeline fails, Cuprum reports it at
`WARNING` on the `cuprum._streams_pump` logger rather than leaving it to debug
output. `stream_reader_released` means the transport was closed and the
producer should meet a broken pipe; `stream_reader_release_skipped` means the
reader had no transport to close or was already closing, so nothing was
released. Each record names `cuprum_operation`, the `cuprum_timeout_s` window,
and the `cuprum_discarded_bytes` the window absorbed. No payload, path, or file
descriptor is logged.

## Run commands concurrently

To run independent commands at the same time, pass them to
`run_concurrent_sync()`, or await `run_concurrent()` from async code. Each
command still runs as its own child with its own result; nothing connects them,
unlike a pipeline. Set `ConcurrentConfig.concurrency` to limit how many
children run at once. Results follow submission order. `failures` indexes the
returned result tuple; `failure_submission_indices` maps failures to the
original commands when fail-fast cancellation omitted some results.

<!-- tested-example: concurrent -->

```python
import sys

from cuprum import Program, ConcurrentConfig, ProgramCatalogue, run_concurrent_sync, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="concurrent")
python = sh.make(Program(sys.executable), catalogue=catalogue)
commands = [python("-c", f"print({number})") for number in (1, 2)]
result = run_concurrent_sync(*commands, config=ConcurrentConfig(concurrency=2))
assert result.ok
assert [item.stdout for item in result.results] == ["1\n", "2\n"]
assert result.submission_indices == (0, 1)
```

With `fail_fast=True`, remaining commands are cancelled after the first
non-zero exit. A command that already finished can still appear in results. Use
`submission_indices` rather than assuming a compacted result position equals
its original submission index.

## Apply a policy

Policy answers "what is this part of the application allowed to run?". Two
tools express it. A catalogue controls which programs can be built into
commands at all. A _scope_, a `with scoped(...)` block, additionally narrows
which commands may run while the block is active, so a deployment helper can be
held to `git` and `rsync` even though the application as a whole also runs
other tools. Nested scopes cannot widen their parent's allowlist. Registrations
such as `env()`, `before()`, `after()`, and `observe()` are context-local and
are removed when their context manager exits. They do not change global
environment variables.

`scoped(catalogue=catalogue)` activates a catalogue for the block, so
`sh.make()` inside it resolves the program from that catalogue without being
told again:

<!-- tested-example: scoped-catalogue-resolution -->

```python
import sys

from cuprum import ECHO, Program, ProgramCatalogue, UnknownProgramError, scoped, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="scoped-policy")

# Outside any catalogue scope, the default catalogue still applies.
assert sh.make(ECHO)("-n", "hello").project.name == "core-ops"

with scoped(catalogue=catalogue):
    build_python = sh.make(Program(sys.executable))
    assert build_python("-c", "pass").project.name == "scoped-policy"

# A builder resolved inside the scope keeps its catalogue after the block exits.
assert build_python("-c", "pass").project.name == "scoped-policy"

# A catalogue missing the program rejects it, rather than falling back.
other = ProgramCatalogue.from_programs(Program("some-other-tool"), name="other")
with scoped(catalogue=other):
    try:
        sh.make(Program(sys.executable))
    except UnknownProgramError:
        pass
    else:
        raise AssertionError("the scoped catalogue should reject the program")
```

`sh.make()` resolves its catalogue in this order: an explicit `catalogue`
argument, then the innermost active `scoped(catalogue=...)`, then
`DEFAULT_CATALOGUE` outside any catalogue scope. A scope that supplies only an
allowlist, such as `scoped(ScopeConfig(allowlist=...))`, does not change which
catalogue is active. Resolution happens once, when `sh.make()` is called: the
returned builder keeps its catalogue for its whole life, including after the
scope exits.

### Two enforcement points

Cuprum checks the catalogue when a builder is created and the allowlist when a
command runs. The two checks answer different questions, and they can disagree:

- **`sh.make()` checks membership.** It looks the program up in the resolved
  catalogue and raises `UnknownProgramError` if the catalogue does not list it.
  This catches a typo or a misconfigured catalogue before any builder exists.
- **The active scope checks permission.** When a command runs, the allowlist of
  whichever context is active at that moment decides whether the program may
  execute. If it may not, `run()` and `run_sync()` raise
  `ForbiddenProgramError` before a process starts.

A builder constructed from a catalogue the enclosing scope does not allow
therefore constructs successfully and fails only at run time:

<!-- tested-example: enforcement-points -->

```python
import sys

from cuprum import (
    ForbiddenProgramError,
    Program,
    ProgramCatalogue,
    current_context,
    scoped,
    sh,
)

allowed = ProgramCatalogue.from_programs(sys.executable, name="allowed")
foreign = ProgramCatalogue.from_programs(Program("some-other-tool"), name="foreign")
other = Program("some-other-tool")

with scoped(catalogue=allowed):
    # Construction consults the named catalogue, so this succeeds.
    command = sh.make(other, catalogue=foreign)("--version")
    # Execution consults the scope, which does not allow the program.
    assert not current_context().is_allowed(other)
    try:
        command.run_sync()
    except ForbiddenProgramError:
        pass
    else:
        raise AssertionError("the scope should forbid the foreign program")
```

The two catalogues need not agree: each is a separate policy surface. Naming a
catalogue explicitly is how a caller opts out of the scope's catalogue for
construction, but it never opts out of the scope's allowlist for execution.

`ScopeConfig` accepts allowlist, hook, timeout, and environment settings when a
catalogue alone is insufficient. `allow()` is the explicit way to widen policy:
it adds programs to the current allowlist, even inside a restricted scope,
until the registration is detached or its block exits. Calling `allow()` in the
default unrestricted context restricts it to exactly the programs allowed.
Review `allow()` calls as policy changes.

A failing `before` or `after` hook is application code and can affect a run; see
[Run code around every command](#run-code-around-every-command). Use
`observe()` for structured `ExecEvent` lifecycle events; telemetry adapters in
`cuprum.adapters` project them to logging, metrics, or tracing. Avoid making
untrusted arguments into metric labels or log fields.

## Observe production runs

Cuprum offers several observation channels, and each answers a different
question. Choose by the question:

- **Is a quiet job still alive?** Set `idle_after`; see
  [Quiet children](#quiet-children). A heartbeat means no monitored output was
  read; it says nothing about whether the child is stuck.
- **What is the child printing right now?** Use `on_line` or `lines()`; see
  [Line-level output](#line-level-output).
- **What ran, for how long, and how did it end?** Register lifecycle hooks or
  the ready-made logging, metrics, and tracing adapters; see
  [Log, measure, and trace runs](#log-measure-and-trace-runs).
- **Could a secret reach the logs?** Give the exporting adapters a redaction
  policy; see [Keep secrets out of telemetry](#keep-secrets-out-of-telemetry).
- **How is the job presented in CI?** On GitHub Actions,
  `RunOutputOptions(group=True, annotate_failure=True)` frames echoed output
  and failures; see
  [Present output in GitHub Actions](#present-output-in-github-actions).
- **How are the stream paths behaving?** Aggregate stream-operation events and
  Rust-pump events cover throughput and routing; see
  [Other observation channels](#other-observation-channels). A Rust pump
  decline means Cuprum used another stream path, not that the child failed.
- **What did a capture policy do to the output?** `observe_capture` reports a
  `CaptureEvent` when a bound discards bytes, a stream spills to a file, or a
  spill-file create, write, flush, or read-back fails; see
  [Other observation channels](#other-observation-channels).

Keep callbacks bounded, and avoid recording payloads or arguments as metric
labels.

## Migrate a caller

Moving a `subprocess` call to Cuprum is mostly a matter of moving each argument
to its new home. Here is the same command before and after:

<!-- tested-example: migrate-from-subprocess -->

```python
import subprocess
import sys
import tempfile
from pathlib import Path

from cuprum import ExecutionContext, Program, ProgramCatalogue, sh

script = "import os; print(os.path.basename(os.getcwd()))"
workdir = tempfile.mkdtemp()

# Before: subprocess, checking the exit status and capturing text.
before = subprocess.run(
    [sys.executable, "-c", script],
    capture_output=True,
    text=True,
    check=True,
    cwd=workdir,
)

# After: declare the program once, then build and run the command.
catalogue = ProgramCatalogue.from_programs(sys.executable, name="migrated")
python = sh.make(Program(sys.executable), catalogue=catalogue)
result = python("-c", script).run_sync(context=ExecutionContext(cwd=workdir))
if not result.ok:
    raise RuntimeError(f"exited with {result.exit_code}: {result.stderr}")

assert result.stdout == before.stdout == f"{Path(workdir).name}\n"
Path(workdir).rmdir()
```

Table 5 maps the other common `subprocess` arguments.

| `subprocess`                             | Cuprum                                                                                            |
| ---------------------------------------- | ------------------------------------------------------------------------------------------------- |
| `"git status --short"` with `shell=True` | `sh.make(GIT)("status", "--short")`: one Python argument per child argument                       |
| `capture_output=True, text=True`         | The default: `result.stdout` and `result.stderr` hold decoded text                                |
| `check=True`                             | Test `result.ok` and raise according to the application's error policy                            |
| `cwd=...`                                | `context=ExecutionContext(cwd=...)`                                                               |
| `env=...` (replaces the environment)     | `context=ExecutionContext(env=..., env_mode=EnvMode.REPLACE)`                                     |
| `input=...`                              | `stdin=StdinInput(text=...)` or `StdinInput(data=...)`                                            |
| `timeout=...`                            | `timeout=...`; catch `cuprum.TimeoutExpired`, a `TimeoutError`                                    |
| A shell pipe, `a \| b`                   | `(a_cmd \| b_cmd).run_sync()`; see [Connect a pipeline](#connect-a-pipeline)                      |
| `stdout=None` (inherit the terminal)     | `output=RunOutputOptions(capture=False, stdout=StdioTarget.inherit())`                            |
| `subprocess.Popen` and `.terminate()`    | `await cmd.start()`; see [Hold a running child](#hold-a-running-child-and-decide-when-to-stop-it) |

_Table 5: Where each `subprocess` argument goes in Cuprum._

Note the environment row: `subprocess` replaces the child's environment with
`env=`, whereas Cuprum layers `ExecutionContext.env` over the parent's unless
`EnvMode.REPLACE` (from `cuprum.context`) asks for a replacement. "Replacement"
means nothing is _inherited_ — not the parent's environment and not an outer
overlay — while the supplied mapping is applied. The child may still add its
own variables, and a platform interpreter does. See
[Choose how a child environment is composed](#choose-how-a-child-environment-is-composed).

The `text=True` row hides a second difference. `subprocess` decodes with
`locale.getencoding()` (or UTF-8 under UTF-8 Mode) and `errors="strict"`, so an
undecodable byte raises `UnicodeDecodeError`; Cuprum decodes as UTF-8 with
`errors="replace"`, so the same byte becomes `U+FFFD`. A migrated caller that
relied on the exception keeps the codec it already had and names
`errors="strict"` — `ExecutionContext(encoding="utf-8", errors="strict")` for
UTF-8 output, another codec where the child writes one; see
[Decoding captured output](#decoding-captured-output).

A third difference is a capability rather than a default. `subprocess.run()`
leaves the child in the caller's session and process group, so it keeps the
controlling terminal and — when that group is the terminal's foreground group —
receives terminal signals. Cuprum's default `ProcessGroupPolicy.INHERIT` does
the same; opting into `OWN_GROUP` for descendant reclamation gives that up. See
[Choose between descendant reclamation and the terminal](#choose-between-descendant-reclamation-and-the-terminal).

Note also the inherited-stdout row. `StdioTarget.inherit()` passes the child's
stream straight to the parent's own descriptor, as `stdout=None` does, so
arbitrarily long lines arrive intact. `echo=True` is not descriptor
inheritance: it mirrors parsed lines through a pipe and truncates each mirrored
line at `max_echo_line_bytes`, which defaults to 64 KiB. Use it to _also_ see
captured output, or to mirror a piped stream with `capture=False` while keeping
no copy ([Capture and echo](#capture-and-echo)); enabling echo for an inherited
stream is rejected, because that stream has no pipe. A `subprocess` call that
leaves stderr at its inherited default needs `stderr=StdioTarget.inherit()` as
well, because an unset stream whose pipe nobody reads is discarded.

Keep flags positional unless the tool accepts `--name=value`; see
[Build arguments deliberately](#build-arguments-deliberately). Applications
upgrading from Cuprum 0.1 should also read the
[0.2.0 migration guide](v0-2-0-migration-guide.md).

### Migrate from Plumbum

Plumbum's `local` command table and modifier contexts are concise, but they
carry application policy in call shapes: `local.env(...)` and `local.cwd(...)`
modify process-wide state, `local[...]` composes commands, and non-zero exits
raise exceptions. Cuprum uses a different shape. Declare each program as a
`Program`, approve it in a `ProgramCatalogue`, build a command with
`sh.make()`, and pass every execution setting through `ExecutionContext` and
`RunOutputOptions`. The six recipes below map those Plumbum patterns to native
Cuprum equivalents; each has an executed `tested-example` block, and the CmdMox
recipe adds one tested PEP 723 script alongside its main block.

The recipes use the public typed exports from `cuprum`, `cuprum.context`, and
`cuprum.executable_binding`; the sections they link give the full reference
rather than repeating it here. No recipe introduces a `local`, `FG`, `run_cmd`,
or `subprocess.run` compatibility facade, shell-string translation, or v0.3.0
typed-output API. Where `Plumbum` raises on a non-zero exit, Cuprum returns a
`CommandResult` and leaves the success policy to the caller; where Plumbum
implicitly composes commands with `|`, Cuprum's native
[pipeline](#connect-a-pipeline) uses typed `SafeCmd` stages and never a shell
string. The examples use POSIX shell fixtures and descriptor redirection; on
Windows, replace shell fixtures with Python child programs, and note that
`StdioTarget.path()` and `StdioTarget.fd()` are unavailable while `pipe()` and
`inherit()` remain portable. For a held child whose stdout and stderr may both
fill, consume both streams concurrently as
[Consume output from a running child as bytes](#consume-output-from-a-running-child-as-bytes)
describes; reading one stream to end-of-file before the other can deadlock a
child that filled the other pipe. A public concurrent drain helper is planned
under [#830](https://github.com/leynos/cuprum/issues/830) and is not part of
this candidate.

#### Environment and working directory

Plumbum's `local.env(...)` and `local.cwd(...)` contexts mutate the current
process while active, and `local.env` can replace or unset variables without
saying which policy applies. Cuprum keeps the parent process untouched:
`ExecutionContext(cwd=...)` names the child's directory and
`ExecutionContext(env=..., env_mode=...)` composes the child's environment.
`EnvMode.OVERLAY` is the default and layers the supplied mapping, `UNSET`
removes a name from the composed environment, and `EnvMode.REPLACE` starts from
an empty environment and discards outer overlays. A `scoped()` overlay applies
to runs made inside that scope and composes with the live parent environment at
spawn, so independent invocations do not share process-global state. Prefer an
absolute program path when using `REPLACE` with a minimal environment, because
a missing `PATH` also affects executable lookup; state the `PATH` explicitly
when the child needs one or the bound program is a bare name. See
[Choose how a child environment is composed](#choose-how-a-child-environment-is-composed).

<!-- tested-example: plumbum-environment-and-cwd -->

```python
import json
import os
import sys
import tempfile
from pathlib import Path

from cuprum import ExecutionContext, Program, ProgramCatalogue, ScopeConfig, scoped, sh
from cuprum.context import EnvMode, UNSET

catalogue = ProgramCatalogue.from_programs(sys.executable, name="plumbum-env")
python = sh.make(Program(sys.executable), catalogue=catalogue)
show = (
    "-c",
    (
        "import json, os; print(json.dumps({"
        "'cwd': os.getcwd(), "
        "'token': os.getenv('CUPRUM_TOKEN'), "
        "'child': os.getenv('CUPRUM_CHILD'), "
        "'scoped': os.getenv('CUPRUM_SCOPED'), "
        "'live': os.getenv('CUPRUM_LIVE'), "
        "'path': os.getenv('PATH')}, sort_keys=True))"
    ),
)

saved_token = os.environ.get("CUPRUM_TOKEN")
saved_live = os.environ.get("CUPRUM_LIVE")
parent_cwd = os.getcwd()
with tempfile.TemporaryDirectory() as scratch:
    first = Path(scratch, "first")
    second = Path(scratch, "second")
    first.mkdir()
    second.mkdir()
    controlled_path = os.pathsep.join([str(first), str(second)])
    os.environ["CUPRUM_TOKEN"] = "synthetic-secret"
    try:
        with scoped(
            ScopeConfig(
                env_overlay={"CUPRUM_SCOPED": "from-scope"},
                env_mode=EnvMode.OVERLAY,
            )
        ):
            os.environ["CUPRUM_LIVE"] = "live-value"
            first_result = python(*show).run_sync(
                context=ExecutionContext(cwd=first, env={"CUPRUM_CHILD": "first"})
            )
            second_result = python(*show).run_sync(
                context=ExecutionContext(cwd=second, env={"CUPRUM_CHILD": "second"})
            )
            isolated = python(*show).run_sync(
                context=ExecutionContext(
                    env={"PATH": controlled_path, "CUPRUM_CHILD": "isolated"},
                    env_mode=EnvMode.REPLACE,
                )
            )
        first_seen = json.loads(first_result.stdout)
        second_seen = json.loads(second_result.stdout)
        assert Path(first_seen["cwd"]).resolve() == first.resolve()
        assert Path(second_seen["cwd"]).resolve() == second.resolve()
        assert (first_seen["child"], second_seen["child"]) == ("first", "second")
        assert first_seen["scoped"] == "from-scope"
        assert first_seen["live"] == "live-value"
        assert first_seen["token"] == "synthetic-secret"

        redacted = python(*show).run_sync(
            context=ExecutionContext(env={"CUPRUM_TOKEN": UNSET})
        )
        assert json.loads(redacted.stdout)["token"] is None
        assert os.environ["CUPRUM_TOKEN"] == "synthetic-secret"

        seen = json.loads(isolated.stdout)
        assert seen["token"] is None and seen["scoped"] is None and seen["live"] is None
        assert seen["child"] == "isolated"
        assert seen["path"] == controlled_path
        assert os.getcwd() == parent_cwd
    finally:
        if saved_token is None:
            os.environ.pop("CUPRUM_TOKEN", None)
        else:
            os.environ["CUPRUM_TOKEN"] = saved_token
        if saved_live is None:
            os.environ.pop("CUPRUM_LIVE", None)
        else:
            os.environ["CUPRUM_LIVE"] = saved_live
```

The two invocations observe different directories and child values, while the
parent directory and `CUPRUM_TOKEN` remain unchanged. `REPLACE` keeps the
parent credential, the live environment variable, and the outer scope overlay
out of the isolated child; `UNSET` removes a variable for one run without
touching the parent. Replacing `PATH` changes which bare names executable
lookup can find; it is not an executable trust policy, because any directory it
names may still hold an attacker-controlled file.

#### Foreground commands and standard streams

Plumbum distinguishes a captured command from a foreground command, and its
`FG` helper presents output while keeping the child attached to the terminal.
In Cuprum,
`RunOutputOptions(capture=False, stdout=StdioTarget.inherit(),
stderr=StdioTarget.inherit())`
hands the child's descriptors directly to the parent's descriptors; those
streams arrive intact and `result.stdout` and `result.stderr` are `None`.
Capture plus `echo=True` is different: it reads through a pipe, keeps the
captured text, and mirrors lines through the parent's sinks. Do not treat echo
as a replacement for inherited stdio, and do not treat inherited stdio as a way
to deliver caller-supplied input.

A run with no `stdin=` source and no explicit `stdin` target gives the child
`/dev/null`, which reads end-of-file immediately. Supply input with
`stdin=StdinInput(...)` or `StdinStream(...)`, or select
`RunOutputOptions(stdin=StdioTarget.inherit())` to give the child the parent's
own descriptor. See
[Send a stream to a file or the parent](#send-a-stream-to-a-file-or-the-parent)
and
[A command with no input reads end-of-file](#a-command-with-no-input-reads-end-of-file).

Presentation is bounded and potentially lossy in beta4. On beta3, and in a tree
that predates [#826](https://github.com/leynos/cuprum/issues/826), omitting
`RunOutputOptions.delivery` keeps synchronous inline echo, the same as passing
`delivery=None`. The beta4 change required by #826 makes an omitted `delivery`
select a `BoundedDelivery` with a 256 KiB queue and a 50 ms settlement
allowance: echoed output is mirrored off the run loop, a saturated queue drops
presentation and records a `DROPPED` relay fallback, and capture and the
child's exit status are unchanged. Explicit `delivery=None` keeps synchronous
inline echo and immediate sink errors; `delivery=BoundedDelivery(...)` selects
an explicit bound, and a separately constructed `BoundedDelivery` without
`drain_grace_s` uses the 250 ms library default. This recipe passes
`delivery=None` for the inline example so it runs identically on beta3 and
beta4, and passes `BoundedDelivery(...)` explicitly for the bounded
demonstration. Inline writes and flushes are synchronous on the run loop, so a
slow destination can delay stream reads, timeouts, and cancellation;
`BoundedDelivery` moves echoed writes and flushes to a worker, as
[Keep blocking writes off the run loop](#keep-blocking-writes-off-the-run-loop)
explains. Echo also truncates each mirrored line at `max_echo_line_bytes` (64
KiB by default), whereas inherited descriptors pass arbitrarily long lines
intact. See [Capture and echo](#capture-and-echo).

Process-group policy is separate from stdio. The default
`ProcessGroupPolicy.INHERIT` keeps the child in the caller's group and session,
so a foreground child remains reachable by terminal-generated signals when the
caller is in the foreground group. `ProcessGroupPolicy.OWN_GROUP` gives the run
descendant reclamation on POSIX but starts a new session, so the child does not
inherit the controlling terminal and terminal signals no longer reach it.
Inherited descriptors still reach the caller's terminal under `OWN_GROUP`; the
loss is the terminal's signal path. On Windows, `OWN_GROUP` raises `ValueError`
at spawn because POSIX process groups do not exist, leaving `INHERIT` as the
only policy. See
[Choose between descendant reclamation and the terminal](#choose-between-descendant-reclamation-and-the-terminal).

<!-- tested-example: plumbum-foreground-stdio -->

```python
import io
import os
import sys
import tempfile
from pathlib import Path

from cuprum import (
    BoundedDelivery,
    EchoErrorCategory,
    ExecutionContext,
    ProcessGroupPolicy,
    Program,
    ProgramCatalogue,
    RunOutputOptions,
    StdioTarget,
    StdinInput,
    sh,
)

catalogue = ProgramCatalogue.from_programs(sys.executable, name="plumbum-stdio")
python = sh.make(Program(sys.executable), catalogue=catalogue)

with tempfile.TemporaryDirectory() as directory:
    out_path = Path(directory, "stdout.txt")
    err_path = Path(directory, "stderr.txt")
    saved_out = os.dup(1)
    saved_err = os.dup(2)
    try:
        with (
            out_path.open("w", encoding="utf-8") as out_file,
            err_path.open("w", encoding="utf-8") as err_file,
        ):
            os.dup2(out_file.fileno(), 1)
            os.dup2(err_file.fileno(), 2)
            inherited = python(
                "-c",
                "import sys; print('direct out'); print('direct err', file=sys.stderr)",
            ).run_sync(
                output=RunOutputOptions(
                    capture=False,
                    echo=False,
                    stdout=StdioTarget.inherit(),
                    stderr=StdioTarget.inherit(),
                )
            )
    finally:
        os.dup2(saved_out, 1)
        os.dup2(saved_err, 2)
        os.close(saved_out)
        os.close(saved_err)
    assert inherited.stdout is None and inherited.stderr is None
    assert out_path.read_text(encoding="utf-8") == "direct out\n"
    assert err_path.read_text(encoding="utf-8") == "direct err\n"

out_sink = io.StringIO()
err_sink = io.StringIO()
captured = python(
    "-c", "import sys; print('captured out'); print('captured err', file=sys.stderr)"
).run_sync(
    output=RunOutputOptions(capture=True, echo=True, delivery=None),
    context=ExecutionContext(stdout_sink=out_sink, stderr_sink=err_sink),
)
assert captured.stdout == "captured out\n" and captured.stderr == "captured err\n"
assert out_sink.getvalue() == "captured out\n"
assert err_sink.getvalue() == "captured err\n"

sink = io.StringIO()
bounded = python("-c", "print('bounded presentation')").run_sync(
    output=RunOutputOptions(
        capture=True,
        echo=True,
        echo_stderr=False,
        delivery=BoundedDelivery(max_queued_bytes=1, drain_grace_s=0.5),
    ),
    context=ExecutionContext(stdout_sink=sink),
)
assert bounded.stdout == "bounded presentation\n"
assert bounded.relay_fallbacks[0].error_category is EchoErrorCategory.DROPPED
assert sink.getvalue() == ""

reader = python("-c", "import sys; print(repr(sys.stdin.read()))")
assert reader.run_sync().stdout == "''\n"
assert reader.run_sync(stdin=StdinInput(text="from StdinInput")).stdout == (
    "'from StdinInput'\n"
)

assert ExecutionContext().process_group is ProcessGroupPolicy.INHERIT
assert (
    ExecutionContext(process_group=ProcessGroupPolicy.OWN_GROUP).process_group
    is ProcessGroupPolicy.OWN_GROUP
)
if os.name == "posix":
    session_probe = python("-c", "import os; print(os.getsid(0) == os.getpid())")
    assert session_probe.run_sync().stdout == "False\n"
    assert (
        session_probe.run_sync(
            context=ExecutionContext(process_group=ProcessGroupPolicy.OWN_GROUP)
        ).stdout
        == "True\n"
    )
```

The inherited run leaves the parent's redirected descriptor files containing
the child's exact output and reports no captured text; the echo run reports
both the captured text and the mirrored lines; the bounded run keeps its
complete capture while reporting that its presentation was dropped. Supplied
input and the default end-of-file are observable separately, and the session
probe is skipped where POSIX session identifiers do not exist.

#### Catalogue membership, executable binding, and resolution failures

A `ProgramCatalogue` controls which logical programs a builder may name, while
a scoped `bind_executable()` chooses the file a permitted program executes.
Those are separate decisions: the allowlist authorizes the logical `Program`
before a binding is resolved, and the binding never widens the allowlist. A
binding that names an explicit path is never looked up on `PATH`, including a
relative `./tool` anchored at `ExecutionContext.cwd`; an absolute path is used
as written. A static binding to a bare name such as `tool` is an intentional
platform lookup: with `ExecutionContext.cwd` it is anchored under that
directory, and without one the platform's own `PATH` search rules and
executable extensions apply. A resolver runs once per execution at spawn time,
its returned string is used verbatim without `cwd` anchoring, and an unbound
program retains its catalogued name for platform lookup even when `cwd` is set
— the CmdMox recipe relies on that last case. `cwd` is therefore not a `PATH`
trust boundary, and a registration, resolver, or launch failure is reported at
the stage where it happens. Catalogue membership and executable binding are
policy and selection, not authentication: neither proves who wrote a file on
`PATH`, and the filesystem can change between resolution and launch. See:

- [Two enforcement points](#two-enforcement-points)
- [the executable-binding reference](#bind-a-catalogued-program-to-a-specific-executable)
- [Apply a policy](#apply-a-policy)

<!-- tested-example: plumbum-catalogue-and-binding -->

```python
import os
import stat
import sys
import tempfile
from pathlib import Path

from cuprum import (
    ExecutableResolutionError,
    ExecutionContext,
    ForbiddenProgramError,
    InvalidExecutableBindingError,
    Program,
    ProgramCatalogue,
    ScopeConfig,
    UnknownProgramError,
    bind_executable,
    scoped,
    sh,
)
from cuprum.executable_binding import PathBindingRejection

TOOL = Program("review-tool")
catalogue = ProgramCatalogue.from_programs(TOOL, name="plumbum-binding")


def write_tool(directory: Path) -> Path:
    """Create an executable that prints its invoked path."""
    tool = directory / "review-tool"
    tool.write_text("#!/bin/sh\nprintf '%s\\n' \"$0\"\n", encoding="utf-8")
    tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    return tool


try:
    sh.make(Program("unlisted-tool"), catalogue=catalogue)
except UnknownProgramError:
    pass
else:
    raise AssertionError("a program outside the catalogue must be refused")

with tempfile.TemporaryDirectory() as scratch:
    root = Path(scratch)
    work = root / "work"
    pathdir = root / "path"
    work.mkdir()
    pathdir.mkdir()
    local = write_tool(work)
    decoy = write_tool(pathdir)
    tool = sh.make(TOOL, catalogue=catalogue)
    path_env = os.pathsep.join([str(pathdir), os.environ.get("PATH", "")])

    with (
        scoped(ScopeConfig(allowlist=frozenset([TOOL]))),
        bind_executable(TOOL, "./review-tool", allow_relative=True),
    ):
        result = tool().run_sync(
            context=ExecutionContext(cwd=work, env={"PATH": path_env})
        )
    assert result.resolved_path == str(local)
    assert (result.stdout or "").strip() == str(local)

    with (
        scoped(ScopeConfig(allowlist=frozenset([TOOL]))),
        bind_executable(TOOL, local),
    ):
        absolute_result = tool().run_sync(
            context=ExecutionContext(cwd=root, env={"PATH": path_env})
        )
    assert absolute_result.resolved_path == str(local)
    assert (absolute_result.stdout or "").strip() == str(local)

    with (
        scoped(ScopeConfig(allowlist=frozenset())),
        bind_executable(TOOL, local, allow_relative=True),
    ):
        try:
            tool().run_sync(context=ExecutionContext(cwd=work))
        except ForbiddenProgramError as exc:
            assert exc.program == TOOL
        else:
            raise AssertionError("an executable binding must not widen the allowlist")

    local.unlink()
    with (
        scoped(ScopeConfig(allowlist=frozenset([TOOL]))),
        bind_executable(TOOL, "./review-tool", allow_relative=True),
    ):
        try:
            tool().run_sync(context=ExecutionContext(cwd=work, env={"PATH": path_env}))
        except FileNotFoundError:
            pass
        else:
            raise AssertionError("an absent explicit path must not fall back to PATH")
    assert decoy.exists()

    with (
        scoped(ScopeConfig(allowlist=frozenset([TOOL]))),
        bind_executable(TOOL, "review-tool", allow_relative=True),
    ):
        path_result = tool().run_sync(context=ExecutionContext(env={"PATH": path_env}))
    assert path_result.resolved_path == "review-tool"
    assert (path_result.stdout or "").strip() == str(decoy)

    try:
        bind_executable(TOOL, "bin/review-tool")
    except InvalidExecutableBindingError as exc:
        assert exc.reason is PathBindingRejection.NOT_ABSOLUTE
        assert exc.path == "bin/review-tool"
    else:
        raise AssertionError("a relative binding needs allow_relative=True")

    def missing_tool() -> str:
        msg = "the toolchain is not installed"
        raise FileNotFoundError(msg)

    with (
        scoped(ScopeConfig(allowlist=frozenset([TOOL]))),
        bind_executable(TOOL, missing_tool),
    ):
        try:
            tool().run_sync()
        except ExecutableResolutionError as exc:
            assert exc.program == TOOL
            assert isinstance(exc.__cause__, FileNotFoundError)
        else:
            raise AssertionError("a failing resolver must be classified")

    directory = root / "directory-tool"
    directory.mkdir()
    with (
        scoped(ScopeConfig(allowlist=frozenset([TOOL]))),
        bind_executable(TOOL, directory),
    ):
        try:
            tool().run_sync()
        except PermissionError:
            pass
        else:
            raise AssertionError("an unusable explicit target must fail at launch")
```

The explicit path runs the working-directory file even though a decoy with the
same name comes first on `PATH`; the absolute binding runs that same resolved
file from a different `cwd`; deleting the file fails closed with
`FileNotFoundError` rather than falling back to the decoy. A scope whose
allowlist omits the program refuses it with `ForbiddenProgramError` even while
a binding is present, so a binding never widens the allowlist. A bare bound
name is an intentional lookup and runs the `PATH` file. Registration, resolver,
and launch failures are distinct: `InvalidExecutableBindingError` at
registration, `ExecutableResolutionError` with the resolver's exception as
`__cause__` at resolution, and `FileNotFoundError` or `PermissionError` at
launch. The catalogue is a policy list, not an authenticity check for whichever
file the filesystem selects.

#### Non-zero exits and failure classification

Plumbum's `command()` call usually raises `ProcessExecutionError` on a non-zero
exit, and `run(retcode=None)` returns a tuple. Cuprum never raises for a
child's exit status: `run_sync()` returns a `CommandResult` whose `exit_code`
and `ok` are data, and the caller writes the tool's success criterion. A
missing or unusable binary fails before the child starts (`FileNotFoundError` or
`PermissionError`, or a classified binding failure); a deadline raises
`TimeoutExpired` with whatever captured output reached the parent; and a parse
failure is an application decision on the returned text. Keep those outcomes
distinct instead of converting them to legacy library objects or uncaught
exceptions. See
[Handle failure](#handle-failure), [Handle a slow command](#handle-a-slow-command),
and [Timeouts](#timeouts).

A configured timeout is one execution deadline for waiting, reading the child's
streams, and settling the run where the route supports it. A direct run
measures that budget from before the child is spawned, while a pipeline starts
it when output collection begins. Expiry can exceed the budget only by the
documented cleanup allowances: `cancel_grace` before forced termination, a
bounded end-of-file window for readers, and the settlement wait for a forcibly
killed owned group. A timeout does not cancel a synchronous inline sink write,
a shielded spill write already handed to a worker, or a destination that
ignores the delivery grace, and under `ProcessGroupPolicy.INHERIT` a descendant
that inherited the pipes can outlive the run. Treat the deadline as a bound on
the managed work and report the cleanup allowances rather than promising an
exact wall-clock stop. The beta4 timeout documentation reconciles the remaining
settlement wording with [#821](https://github.com/leynos/cuprum/issues/821) and
[#836](https://github.com/leynos/cuprum/issues/836).

<!-- tested-example: plumbum-nonzero-and-failures -->

```python
import json
import sys
import tempfile
from pathlib import Path

from cuprum import (
    CommandResult,
    ExecutionContext,
    Program,
    ProgramCatalogue,
    ScopeConfig,
    TimeoutExpired,
    bind_executable,
    scoped,
    sh,
)

catalogue = ProgramCatalogue.from_programs(sys.executable, name="plumbum-failures")
python = sh.make(Program(sys.executable), catalogue=catalogue)

diff = python(
    "-c", "import sys; print('files differ', file=sys.stderr); sys.exit(1)"
).run_sync()
assert diff.exit_code == 1 and not diff.ok
assert diff.stderr == "files differ\n"


def classify_diff(result: CommandResult) -> str:
    """Translate this tool's documented exit codes into an outcome."""
    if result.exit_code == 0:
        return "same"
    if result.exit_code == 1:
        return "different"
    raise RuntimeError(f"unexpected diff exit status {result.exit_code}")


assert classify_diff(diff) == "different"
unexpected = python("-c", "import sys; sys.exit(2)").run_sync()
try:
    classify_diff(unexpected)
except RuntimeError as exc:
    assert "2" in str(exc)
else:
    raise AssertionError("an undocumented exit status must be classified as an error")


def classify_probe(result: CommandResult) -> str:
    """Interpret this capability probe's status before reading its payload."""
    if result.exit_code == 0:
        payload = json.loads(result.require_captured().stdout)
        return f"available:{payload['version']}"
    if result.exit_code == 1:
        return "unavailable"
    return f"error:{result.exit_code}:{(result.stderr or '').strip()}"


ready_probe = python(
    "-c", "import json; print(json.dumps({'version': '1.2'}))"
).run_sync()
unavailable_probe = python("-c", "import sys; sys.exit(1)").run_sync()
failed_probe = python(
    "-c", "import sys; print('probe failed', file=sys.stderr); sys.exit(2)"
).run_sync()
assert classify_probe(ready_probe) == "available:1.2"
assert classify_probe(unavailable_probe) == "unavailable"
assert classify_probe(failed_probe) == "error:2:probe failed"

parse_command = python("-c", "print('not-json')").run_sync()
try:
    json.loads(parse_command.require_captured().stdout)
except json.JSONDecodeError:
    pass
else:
    raise AssertionError("a non-JSON payload must fail the application parser")

missing_tool = Program("missing-tool")
fail_catalogue = ProgramCatalogue.from_programs(missing_tool, name="failures-binding")
with tempfile.TemporaryDirectory() as directory:
    missing = Path(directory, "missing-tool")
    not_executable = Path(directory, "not-executable")
    not_executable.mkdir()
    with (
        scoped(ScopeConfig(allowlist=frozenset([missing_tool]))),
        bind_executable(missing_tool, missing),
    ):
        try:
            sh.make(missing_tool, catalogue=fail_catalogue)().run_sync()
        except FileNotFoundError:
            pass
        else:
            raise AssertionError("a missing executable must fail at launch")
    with (
        scoped(ScopeConfig(allowlist=frozenset([missing_tool]))),
        bind_executable(missing_tool, not_executable),
    ):
        try:
            sh.make(missing_tool, catalogue=fail_catalogue)().run_sync()
        except PermissionError:
            pass
        else:
            raise AssertionError("an unusable executable must fail at launch")

slow = python(
    "-c", "import time; print('partial diagnostic', flush=True); time.sleep(30)"
)
try:
    slow.run_sync(timeout=5.0, context=ExecutionContext(cancel_grace=0.2))
except TimeoutExpired as exc:
    assert exc.timeout == 5.0
    assert exc.output == "partial diagnostic\n"
    assert exc.stderr == ""
else:
    raise AssertionError("the configured deadline should have expired")
```

The completed non-zero results remain data until the caller's classifier maps
exit status `1` to "different" and rejects `2`. The capability probe applies
the same rule before reading a payload: status `0` permits JSON interpretation,
status `1` is the tool's declared unavailable outcome, and any other status is
reported as a diagnostic rather than parsed. The missing and unusable binaries
never reach a classifier: they fail at launch with `FileNotFoundError` and
`PermissionError`. The slow child flushes `partial diagnostic` before sleeping
and raises `TimeoutExpired` with that partial stdout after the five-second
deadline, so the application can still report diagnostics without treating the
timeout as an ordinary exit. The deadline is one budget for the run; capture
and cleanup can take up to the documented allowances after it expires, and an
abandoned blocking write or a descendant that left the process group is outside
the guarantee. Set `ExecutionContext.cancel_grace` to adjust the wait between
termination and forced kill.

#### Complete and bounded capture

Plumbum callers often capture a command's whole stdout and parse it. Cuprum's
default `FullCapture()` keeps the complete stream in memory, while
`BoundedCapture(max_bytes=N)` keeps the last `N` bytes and
`HeadBoundedCapture(max_bytes=N)` keeps the first `N` bytes for diagnostics.
Every captured stream has a `CapturedStream` record stating its policy, total
bytes, dropped bytes, storage, path, ownership, and storage failure. A bounded
capture is still present inline, so `result.streams.stdout.require_value()`
succeeds even when the payload is truncated; that method proves presence, not
completeness. Check the record's `truncated` and `storage_failed` fields and
the inline payload before parsing machine-readable data. A complete empty
stream is present as `""` or `b""`; an uncaptured stream or a text spill has
`value is None`, which `require_value()` rejects rather than reporting an empty
string.

The retention checks confirm what the policy kept; they do not prove that the
drain reached end-of-file. A drain stopped early can finalize a prefix with the
same `truncated=False` and `storage_failed=False` record as a completed drain.
The examples below confine their complete-data claim to controlled Python
children that write a known payload and close stdout when they exit, so their
drains reach EOF. For a child that may leave descendants holding the inherited
pipe open, watch the public lifecycle diagnostics: `capture_eof_grace_expired`
reports a capturing drain that exhausted its fixed 0.25 s EOF grace with
readers pending, `teardown_error` with `operation="drain"` reports cleanup
failure, and a single-command consumer that stops cancelled before end of
stream raises `ConsumerCancelledError`. See
[Structured execution events](#structured-execution-events) and
[Aggregate Python stream-operation events](#aggregate-python-stream-operation-events),
whose `StreamOperationEvent.outcome` distinguishes an `eof` drain from
`cancelled` or `failed`. See also:

- [Capture policies](#capture-policies)
- [Bounded capture](#bounded-capture)
- [Head-bounded capture](#head-bounded-capture)
- [Reading a stream's capture metadata](#reading-a-streams-capture-metadata)
- [Read any result through one typed output
  interface](#read-any-result-through-one-typed-output-interface)

`FileBackedCapture` keeps small streams in memory and spills past its threshold
to a temporary file. In text mode the result's stream is `None` once spilled.
With the default `keep_file=False` the run attempts to remove the file before
returning; `record.owned` is `True` and, when removal succeeds, the path
remains only as metadata. A failed removal is absorbed without a diagnostic and
can leave the file behind, so treat `keep_file=False` as best-effort cleanup
rather than a guarantee for sensitive output. With `keep_file=True` the file
survives, `record.owned` is `False`, and the caller must read it with
`record.read_text()` before removing it. In byte mode (`run_bytes_sync()`),
Cuprum reads a spill back into the payload at a memory cost proportional to the
stream and still attempts to clean up the file under the default policy. A
failed spill leaves `storage_failed=True`; that flag rejects the payload as
evidence of complete storage even when the bytes are still in memory. See
[File-backed capture](#file-backed-capture).

<!-- tested-example: plumbum-complete-vs-truncated -->

```python
import json
import sys
import tempfile
from pathlib import Path

from cuprum import (
    BoundedCapture,
    BytesCommandResult,
    CommandResult,
    FileBackedCapture,
    HeadBoundedCapture,
    Program,
    ProgramCatalogue,
    RunOutputOptions,
    sh,
)

catalogue = ProgramCatalogue.from_programs(sys.executable, name="plumbum-capture")
python = sh.make(Program(sys.executable), catalogue=catalogue)
long_document = json.dumps({"items": list(range(20))})
ready_document = '{"status": "ready"}'
ready_size = len(ready_document.encode("utf-8"))
head_source = ready_document + '{"ignored": true}'
tail_source = "ignored prefix\n" + ready_document
head_bytes_source = head_source.encode("utf-8")
tail_bytes_source = tail_source.encode("utf-8")


def parse_json_stdout(result: CommandResult) -> object:
    """Parse text stdout only when retention is complete and inline."""
    view = result.streams.stdout
    record = view.capture
    if record is None:
        raise ValueError("stdout has no capture metadata")
    if record.storage_failed:
        raise ValueError("capture storage failed")
    if record.truncated:
        raise ValueError("stdout capture is truncated")
    if view.value is None:
        raise ValueError("stdout payload is absent")
    try:
        return json.loads(view.value)
    except json.JSONDecodeError as exc:
        raise ValueError(f"stdout was not JSON: {exc.msg}") from exc


def parse_json_bytes_stdout(result: BytesCommandResult) -> object:
    """Parse byte stdout only when retention is complete and inline."""
    view = result.streams.stdout
    record = view.capture
    if record is None:
        raise ValueError("stdout has no capture metadata")
    if record.storage_failed:
        raise ValueError("capture storage failed")
    if record.truncated:
        raise ValueError("stdout capture is truncated")
    payload = view.value
    if payload is None:
        raise ValueError("stdout payload is absent")
    try:
        return json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"stdout was not UTF-8 JSON: {exc}") from exc


machine = python("-c", f"import sys; sys.stdout.write({ready_document!r})").run_sync(
    output=RunOutputOptions(capture_stdout=True, capture_stderr=False)
)
assert machine.ok
assert machine.streams.stdout.capture is not None
assert machine.streams.stdout.capture.policy == "full"
assert machine.streams.stdout.capture.truncated is False
assert parse_json_stdout(machine) == {"status": "ready"}

diagnostic_tail = "diagnostic tail\n"
noisy_stderr = "diagnostic head\n" + ("x" * 80) + "\n" + diagnostic_tail
mixed = python(
    "-c",
    f"import sys; sys.stdout.write({ready_document!r}); "
    f"sys.stderr.write({noisy_stderr!r})",
).run_sync(
    output=RunOutputOptions(
        capture_stdout=True,
        capture_stderr=BoundedCapture(max_bytes=len(diagnostic_tail.encode())),
    )
)
assert parse_json_stdout(mixed) == {"status": "ready"}
stderr_view = mixed.streams.stderr
assert stderr_view.capture is not None
assert stderr_view.capture.policy == "bounded"
assert stderr_view.capture.truncated is True
assert stderr_view.capture.dropped_bytes > 0
assert stderr_view.require_value() == diagnostic_tail

complete_bounded = python(
    "-c", f"import sys; sys.stdout.write({ready_document!r})"
).run_sync(
    output=RunOutputOptions(
        capture_stdout=BoundedCapture(max_bytes=ready_size), capture_stderr=False
    )
)
bounded_record = complete_bounded.streams.stdout.capture
assert bounded_record is not None
assert bounded_record.policy == "bounded"
assert bounded_record.truncated is False
assert parse_json_stdout(complete_bounded) == {"status": "ready"}

# The retained head is itself valid JSON; only retention metadata rejects it.
head_writer = python("-c", f"import sys; sys.stdout.write({head_source!r})")
head = head_writer.run_sync(
    output=RunOutputOptions(
        capture_stdout=HeadBoundedCapture(max_bytes=ready_size), capture_stderr=False
    )
)
assert head.stdout == ready_document
assert head.streams.stdout.require_value() == ready_document
assert head.streams.stdout.capture is not None
assert head.streams.stdout.capture.truncated is True
assert json.loads(head.streams.stdout.require_value()) == {"status": "ready"}
try:
    parse_json_stdout(head)
except ValueError as exc:
    assert "truncated" in str(exc)
else:
    raise AssertionError("a valid-looking retained head must not be parsed")

# The retained suffix is also valid JSON; only retention metadata rejects it.
tail_writer = python("-c", f"import sys; sys.stdout.write({tail_source!r})")
tail = tail_writer.run_sync(
    output=RunOutputOptions(
        capture_stdout=BoundedCapture(max_bytes=ready_size), capture_stderr=False
    )
)
assert tail.stdout == ready_document
assert tail.streams.stdout.require_value() == ready_document
assert tail.streams.stdout.capture is not None
assert tail.streams.stdout.capture.truncated is True
assert json.loads(tail.streams.stdout.require_value()) == {"status": "ready"}
try:
    parse_json_stdout(tail)
except ValueError as exc:
    assert "truncated" in str(exc)
else:
    raise AssertionError("a valid-looking retained suffix must not be parsed")

empty = python("-c", "pass").run_sync(
    output=RunOutputOptions(capture_stdout=True, capture_stderr=False)
)
assert empty.streams.stdout.capture is not None
assert empty.streams.stdout.capture.truncated is False
assert empty.streams.stdout.value == ""
assert empty.streams.stdout.require_value() == ""

uncaptured = python("-c", "print('ignored')").run_sync(
    output=RunOutputOptions(capture_stdout=False, capture_stderr=False)
)
assert uncaptured.streams.stdout.capture is None
assert uncaptured.streams.stdout.value is None
try:
    uncaptured.streams.stdout.require_value()
except ValueError:
    pass
else:
    raise AssertionError("absence must not be mistaken for an empty stream")
try:
    parse_json_stdout(uncaptured)
except ValueError as exc:
    assert "no capture metadata" in str(exc)
else:
    raise AssertionError("an uncaptured stream must be rejected before parsing")

# Bounded byte-mode variant: check payload and record before decoding.
ready_bytes = ready_document.encode("utf-8")
complete_bytes = python(
    "-c", f"import sys; sys.stdout.buffer.write({ready_bytes!r})"
).run_bytes_sync(
    output=RunOutputOptions(
        capture_stdout=BoundedCapture(max_bytes=ready_size), capture_stderr=False
    )
)
bytes_record = complete_bytes.streams.stdout.capture
assert bytes_record is not None
assert bytes_record.policy == "bounded"
assert bytes_record.truncated is False
assert complete_bytes.streams.stdout.require_value() == ready_bytes
assert parse_json_bytes_stdout(complete_bytes) == {"status": "ready"}

malformed = python(
    "-c", "import sys; sys.stdout.buffer.write(b'not-json')"
).run_bytes_sync(
    output=RunOutputOptions(
        capture_stdout=BoundedCapture(max_bytes=64), capture_stderr=False
    )
)
assert malformed.streams.stdout.capture is not None
assert malformed.streams.stdout.capture.truncated is False
try:
    parse_json_bytes_stdout(malformed)
except ValueError as exc:
    assert "not UTF-8 JSON" in str(exc)
else:
    raise AssertionError("malformed complete bytes must fail parsing")

empty_bytes = python("-c", "pass").run_bytes_sync(
    output=RunOutputOptions(
        capture_stdout=BoundedCapture(max_bytes=8), capture_stderr=False
    )
)
assert empty_bytes.streams.stdout.capture is not None
assert empty_bytes.streams.stdout.capture.truncated is False
assert empty_bytes.streams.stdout.value == b""
assert empty_bytes.streams.stdout.require_value() == b""
try:
    parse_json_bytes_stdout(empty_bytes)
except ValueError as exc:
    assert "not UTF-8 JSON" in str(exc)
else:
    raise AssertionError("complete empty bytes are not JSON")

uncaptured_bytes = python("-c", "print('ignored')").run_bytes_sync(
    output=RunOutputOptions(capture_stdout=False, capture_stderr=False)
)
assert uncaptured_bytes.streams.stdout.capture is None
assert uncaptured_bytes.streams.stdout.value is None
try:
    parse_json_bytes_stdout(uncaptured_bytes)
except ValueError as exc:
    assert "no capture metadata" in str(exc)
else:
    raise AssertionError("absent byte metadata must be rejected")

head_bytes = python(
    "-c", f"import sys; sys.stdout.buffer.write({head_bytes_source!r})"
).run_bytes_sync(
    output=RunOutputOptions(
        capture_stdout=HeadBoundedCapture(max_bytes=ready_size), capture_stderr=False
    )
)
assert head_bytes.stdout == ready_bytes
assert head_bytes.streams.stdout.capture is not None
assert head_bytes.streams.stdout.capture.truncated is True
assert json.loads(head_bytes.streams.stdout.require_value()) == {"status": "ready"}
try:
    parse_json_bytes_stdout(head_bytes)
except ValueError as exc:
    assert "truncated" in str(exc)
else:
    raise AssertionError("a valid-looking truncated byte head must be rejected")

tail_bytes = python(
    "-c", f"import sys; sys.stdout.buffer.write({tail_bytes_source!r})"
).run_bytes_sync(
    output=RunOutputOptions(
        capture_stdout=BoundedCapture(max_bytes=ready_size), capture_stderr=False
    )
)
assert tail_bytes.stdout == ready_bytes
assert tail_bytes.streams.stdout.capture is not None
assert tail_bytes.streams.stdout.capture.truncated is True
assert json.loads(tail_bytes.streams.stdout.require_value()) == {"status": "ready"}
try:
    parse_json_bytes_stdout(tail_bytes)
except ValueError as exc:
    assert "truncated" in str(exc)
else:
    raise AssertionError("a valid-looking truncated byte suffix must be rejected")

writer = python("-c", f"import sys; sys.stdout.write({long_document!r})")

with tempfile.TemporaryDirectory() as directory:
    blocked = Path(directory, "not-a-directory")
    blocked.write_text("occupied", encoding="utf-8")
    failed = writer.run_sync(
        output=RunOutputOptions(
            capture_stdout=FileBackedCapture(
                spill_threshold_bytes=8, directory=blocked
            ),
            capture_stderr=False,
        )
    )
    assert failed.streams.stdout.capture is not None
    assert failed.streams.stdout.capture.storage_failed is True
    assert failed.streams.stdout.capture.storage == "memory"
    try:
        parse_json_stdout(failed)
    except ValueError as exc:
        assert "storage failed" in str(exc)
    else:
        raise AssertionError("failed retention must be rejected before parsing")

    failed_bytes = writer.run_bytes_sync(
        output=RunOutputOptions(
            capture_stdout=FileBackedCapture(
                spill_threshold_bytes=8, directory=blocked
            ),
            capture_stderr=False,
        )
    )
    assert failed_bytes.streams.stdout.capture is not None
    assert failed_bytes.streams.stdout.capture.storage_failed is True
    assert failed_bytes.streams.stdout.require_value() == long_document.encode()
    try:
        parse_json_bytes_stdout(failed_bytes)
    except ValueError as exc:
        assert "storage failed" in str(exc)
    else:
        raise AssertionError("failed byte retention must be rejected")

    kept = writer.run_sync(
        output=RunOutputOptions(
            capture_stdout=FileBackedCapture(
                spill_threshold_bytes=8, directory=directory, keep_file=True
            ),
            capture_stderr=False,
        )
    )
    kept_record = kept.streams.stdout.capture
    assert kept.stdout is None
    assert kept_record is not None and kept_record.path is not None
    assert kept_record.storage == "file" and kept_record.owned is False
    assert kept_record.path.exists()
    assert kept_record.read_text() == long_document
    try:
        parse_json_stdout(kept)
    except ValueError as exc:
        assert "payload is absent" in str(exc)
    else:
        raise AssertionError("a spilled text stream must not be parsed inline")
    kept_record.path.unlink()

    cleaned = writer.run_sync(
        output=RunOutputOptions(
            capture_stdout=FileBackedCapture(
                spill_threshold_bytes=8, directory=directory
            ),
            capture_stderr=False,
        )
    )
    cleaned_record = cleaned.streams.stdout.capture
    assert cleaned.stdout is None
    assert cleaned_record is not None and cleaned_record.path is not None
    assert cleaned_record.owned is True
    assert not cleaned_record.path.exists()

    byte_run = writer.run_bytes_sync(
        output=RunOutputOptions(
            capture_stdout=FileBackedCapture(
                spill_threshold_bytes=8, directory=directory
            ),
            capture_stderr=False,
        )
    )
    byte_record = byte_run.streams.stdout.capture
    assert byte_run.stdout == long_document.encode()
    assert byte_record is not None and byte_record.path is not None
    assert byte_record.storage == "file"
    assert byte_record.owned is True
    assert not byte_record.path.exists()
    assert parse_json_bytes_stdout(byte_run) == json.loads(long_document)
```

The full and complete bounded text and byte runs parse only after their
retention records show no truncation or storage failure and an inline payload.
The mixed run keeps full stdout for the JSON parser while capturing noisy
stderr independently as a bounded tail for diagnostics; that record reports
truncation, and `require_value()` retrieves the tail only for the diagnostic,
not as evidence of complete stderr. The head and tail runs retain valid JSON
documents as their prefix or suffix and still satisfy `require_value()`, so the
guards, not JSON syntax, reject them because `truncated` is `True`. Complete
bounded bytes parse, malformed complete bytes fail JSON parsing, and a complete
empty byte stream is `b""` with a record rather than `None`; an uncaptured
stream has no record or payload. A failed spill sets `storage_failed` and is
rejected even if the complete payload stayed in memory. A kept spill is the
caller's file to read and delete; under the default policy the run attempts to
clean the spill up and, when removal succeeds, leaves the path only as
metadata, though a failed removal can leave the file behind without a
diagnostic. Byte mode reads a spill back at memory cost proportional to the
stream while still attempting cleanup under the default policy.

Those checks confirm what the policy retained; they do not establish
end-of-file for a producer with descendants that may keep the pipe open, or for
a drain stopped early. The completeness claim in this recipe rests on its
controlled children, which close stdout when they exit. For other commands,
treat capture metadata as retention evidence and use the public lifecycle
diagnostics linked above, notably `capture_eof_grace_expired` and
`teardown_error` with `operation="drain"`, before trusting an untruncated
record as a complete document. The aggregate stream-operation events linked
above distinguish an `eof` drain from a `cancelled` or `failed` one.

#### Testing a command with CmdMox

CmdMox intercepts executable lookup through a temporary `PATH` shim and records
a journal of invocations. Use a real public Cuprum command built with
`sh.make()` and the production catalogue so the test covers the same catalogue,
builder, `ExecutionContext`, and `RunOutputOptions` path as production. The
recipe below uses a public `CmdMox` controller and a mock shim; the pytest
plugin and spy patterns are described in
[Mocking external executables](scripting-standards.md#mocking-external-executables-with-cmd-mox-record--replay--verify).
The mock assertions cover argv, environment, exit status, and call order. They
cannot cover cwd: CmdMox's `Invocation` does not record the invoked working
directory and a `runs()` handler executes in the test process, not in the shim.
That limitation is tracked as
[`leynos/cmd-mox#544`](https://github.com/leynos/cmd-mox/issues/544), and the
recipe proves cwd propagation separately with a real passthrough child that
reports its own directory. Keep that real-child check separate from the mocked
command assertions.

CmdMox works by placing shim executables first on `PATH`, so a command run by
bare name inside the controller's context resolves the shim. An explicitly
bound executable bypasses `PATH` and therefore bypasses the shim: to test a
resolved-path boundary intentionally, bind the catalogued program to the
intended shim path (`mox.environment.shim_dir` plus the command name, or
`cmd-mox`'s shim launcher on Windows). Do not weaken executable validation or
pass an unvalidated path to make a mock reachable. In this recipe the shim
directory is on the controller's active `PATH` only while the controller is
entered, and the real-child witness passes that directory explicitly through
`ExecutionContext.env` so its shim lookup is explicit in the Cuprum context
rather than relying on the controller's parent `PATH` mutation (the shim still
uses the `CMOX_IPC_SOCKET` variable that the controller exports for IPC).
CmdMox's POSIX shim starts with `#!/usr/bin/env python3`, so run these tests
with the development interpreter active on `PATH` (as `uv run` does) so the
shim finds the installed `cmd_mox` package. On CPython 3.12, CmdMox's symlinked
shim places its `cmd_mox` directory on `sys.path` before its bootstrap runs, so
a standard-library import such as `uuid` can resolve `platform` to
`cmd_mox/platform.py`; pass `PYTHONSAFEPATH=1` in the invocation environment
until [`leynos/cmd-mox#425`](https://github.com/leynos/cmd-mox/issues/425) is
resolved. The [`cmd-mox`][cmd-mox-pypi] dependency is development-only and is
not a Cuprum runtime dependency. The currently published `cmd-mox==0.3.0b1`
declares no transitive Cuprum pin; its `main` branch pins `cuprum==0.2.0b3`, so
state both versions explicitly until a beta4 pin exists. The examples use the
public typed API planned for beta4, but its published artefacts are not yet
available. After beta4 is published, move both pins to the released beta4
artefacts and qualify the examples against those installed artefacts; that
published-artefact qualification remains outstanding until then. The following
PEP 723 script carries a `uv run --script` launch header and its own dependency
pins, while its Python body is executed by the documentation-example gate with
the development interpreter and the checkout candidate:

[cmd-mox-pypi]: https://pypi.org/project/cmd-mox/

<!-- tested-example: plumbum-cmdmox-pep723 -->

```python
#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["cuprum==0.2.0b3", "cmd-mox==0.3.0b1"]
# ///
import sys

from cmd_mox import CmdMox
from cuprum import ExecutionContext, Program, ProgramCatalogue, sh

DEPLOY = Program("deploy-tool")
CATALOGUE = ProgramCatalogue.from_programs(DEPLOY, name="deploy")


def run_deploy(workdir: str) -> None:
    """Exercise the production command shape under CmdMox."""
    with CmdMox(verify_on_exit=False) as mox:
        mox.mock("deploy-tool").with_args("--env", "staging").returns(
            stdout="deployed\n", exit_code=0
        )
        mox.replay()
        result = sh.make(DEPLOY, catalogue=CATALOGUE)("--env", "staging").run_sync(
            context=ExecutionContext(cwd=workdir, env={"PYTHONSAFEPATH": "1"})
        )
        mox.verify()
    assert result.ok, f"deploy failed: {result.stdout}\n{result.stderr}"
    assert result.stdout == "deployed\n"
    assert result.exit_code == 0


if __name__ == "__main__":
    run_deploy(sys.argv[1] if len(sys.argv) > 1 else ".")
```

The gate executes this body against the checkout candidate with the development
interpreter; the PEP 723 header records the standalone `uv run --script` pins
to move to beta4 after release.

<!-- tested-example: plumbum-cmdmox -->

```python
import json
import os
import shlex
import stat
import sys
import tempfile
from pathlib import Path

from cmd_mox import CmdMox
from cuprum import (
    ExecEvent,
    ExecutionContext,
    Program,
    ProgramCatalogue,
    ScopeConfig,
    bind_executable,
    scoped,
    sh,
)

PREPARE = Program("prepare-tool")
DEPLOY = Program("deploy-tool")
catalogue = ProgramCatalogue.from_programs(PREPARE, DEPLOY, name="cmd-mox-demo")
prepare = sh.make(PREPARE, catalogue=catalogue)
deploy = sh.make(DEPLOY, catalogue=catalogue)

with tempfile.TemporaryDirectory() as scratch:
    work = Path(scratch, "work")
    work.mkdir()
    with CmdMox(verify_on_exit=False) as mox:
        mox.mock("prepare-tool").with_args("--check").with_env({
            "CUPRUM_TOKEN": "synthetic",
            "CUPRUM_STAGE": "prepare",
        }).returns(stdout="prepared\n", exit_code=0).in_order()
        mox.mock("deploy-tool").with_args("--env", "staging").with_env({
            "CUPRUM_TOKEN": "synthetic",
            "CUPRUM_STAGE": "deploy",
        }).returns(stdout="deployed\n", stderr="warning\n", exit_code=7).in_order()
        mox.replay()
        events: list[ExecEvent] = []
        with (
            scoped(ScopeConfig(allowlist=frozenset([PREPARE, DEPLOY]))),
            sh.observe(events.append),
        ):
            first = prepare("--check").run_sync(
                context=ExecutionContext(
                    cwd=work,
                    env={
                        "CUPRUM_TOKEN": "synthetic",
                        "CUPRUM_STAGE": "prepare",
                        "PYTHONSAFEPATH": "1",
                    },
                )
            )
            second = deploy("--env", "staging").run_sync(
                context=ExecutionContext(
                    cwd=work,
                    env={
                        "CUPRUM_TOKEN": "synthetic",
                        "CUPRUM_STAGE": "deploy",
                        "PYTHONSAFEPATH": "1",
                    },
                )
            )
        mox.verify()
        journal = list(mox.journal)

    assert [event.cwd for event in events if event.phase == "plan"] == [work, work]
    assert first.stdout == "prepared\n" and first.exit_code == 0
    assert second.stdout == "deployed\n" and second.stderr == "warning\n"
    assert second.exit_code == 7
    assert [(entry.command, entry.args, entry.exit_code) for entry in journal] == [
        ("prepare-tool", ["--check"], 0),
        ("deploy-tool", ["--env", "staging"], 7),
    ]
    assert journal[0].env["CUPRUM_STAGE"] == "prepare"
    assert journal[1].env["CUPRUM_STAGE"] == "deploy"
    assert journal[0].env["CUPRUM_TOKEN"] == "synthetic"

    bound = Program("bound-tool")
    bound_catalogue = ProgramCatalogue.from_programs(bound, name="bound-demo")
    with CmdMox(verify_on_exit=False) as mox:
        mox.mock("bound-tool").times(0).returns(stdout="from shim\n")
        mox.replay()
        with (
            scoped(ScopeConfig(allowlist=frozenset([bound]))),
            bind_executable(bound, sys.executable),
        ):
            direct = sh.make(bound, catalogue=bound_catalogue)("-c", "print('direct')")
            direct_result = direct.run_sync()
        mox.verify()
        assert direct_result.stdout == "direct\n"
        assert direct_result.resolved_path == sys.executable
        assert list(mox.journal) == []

    with CmdMox(verify_on_exit=False) as mox:
        mox.mock("bound-tool").with_args("--shimmed").returns(
            stdout="through shim\n"
        ).in_order()
        mox.replay()
        shim_dir = mox.environment.shim_dir
        assert shim_dir is not None
        shim = shim_dir / ("bound-tool.cmd" if os.name == "nt" else "bound-tool")
        with (
            scoped(ScopeConfig(allowlist=frozenset([bound]))),
            bind_executable(bound, shim),
        ):
            shimmed = sh.make(bound, catalogue=bound_catalogue)("--shimmed").run_sync(
                context=ExecutionContext(env={"PYTHONSAFEPATH": "1"})
            )
        mox.verify()
        assert shimmed.stdout == "through shim\n"
        assert shimmed.resolved_path == str(shim)
        assert [(entry.command, entry.args) for entry in mox.journal] == [
            ("bound-tool", ["--shimmed"])
        ]

    tools = Path(scratch, "tools")
    witness_work = Path(scratch, "witness-work")
    tools.mkdir()
    witness_work.mkdir()
    # Real-child cwd witness, separate from the mocked Invocation assertions:
    # CmdMox does not record cwd, so the passthrough child reports its own.
    # Launch the interpreter through /bin/sh so a sys.executable path with
    # spaces stays quoted instead of being split in a shebang line.
    witness_script = tools / "cwd_tool.py"
    witness_script.write_text(
        "import json, os\n"
        "print(json.dumps({'cwd': os.getcwd(), 'token': os.getenv('CUPRUM_TOKEN')}))\n",
        encoding="utf-8",
    )
    witness_tool = tools / "cwd-tool"
    witness_tool.write_text(
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} "
        f'{shlex.quote(str(witness_script))} "$@"\n',
        encoding="utf-8",
    )
    witness_tool.chmod(witness_tool.stat().st_mode | stat.S_IXUSR)
    witness_program = Program("cwd-tool")
    witness_catalogue = ProgramCatalogue.from_programs(
        witness_program, name="cmd-mox-cwd"
    )
    with CmdMox(verify_on_exit=False) as mox:
        spy = mox.spy("cwd-tool").passthrough()
        mox.replay()
        shim_dir = mox.environment.shim_dir
        assert shim_dir is not None
        # Put the CmdMox shim before the real fixture without mutating the
        # parent process environment.
        witness_path = os.pathsep.join([
            str(shim_dir),
            str(tools),
            os.environ.get("PATH", ""),
        ])
        witness_events: list[ExecEvent] = []
        with sh.observe(witness_events.append):
            witness = sh.make(witness_program, catalogue=witness_catalogue)(
                "--probe"
            ).run_sync(
                context=ExecutionContext(
                    cwd=witness_work,
                    env={
                        "PATH": witness_path,
                        "CUPRUM_TOKEN": "synthetic",
                        "PYTHONSAFEPATH": "1",
                    },
                )
            )
        mox.verify()
    assert [event.cwd for event in witness_events if event.phase == "plan"] == [
        witness_work
    ]
    observed = json.loads(witness.stdout)
    assert Path(observed["cwd"]).resolve() == witness_work.resolve()
    assert observed["token"] == "synthetic"
    assert spy.call_count == 1
    assert spy.invocations[0].args == ["--probe"]
```

The two mocks record the exact argv, selected environment values, exit status,
and registration order; `mox.verify()` fails if a call is missing, unexpected,
out of order, or mismatched. The public `ExecEvent` `plan` events record the
configured `cwd` for both mocked runs because CmdMox's `Invocation` journal
cannot carry it. The explicit binding to `sys.executable` bypasses the `PATH`
shim and is observed by the real child, while binding to the shim path routes
the catalogued name through CmdMox and is recorded in its journal. The
passthrough child is the separate real-child witness for actual `cwd`
propagation: it reports its own `os.getcwd()` and environment, while a second
public `ExecEvent` assertion checks the configured directory. Its lifecycle
assertions stay separate from the mocked invocation assertions.

## Troubleshoot a run

| Symptom                                                     | Check                                                                                                                                                                           |
| ----------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ImportError` or `AttributeError` for a name in this guide  | An older Cuprum may be installed; see [Install Cuprum](#install-cuprum).                                                                                                        |
| `UnknownProgramError`                                       | Register the exact program in the builder's catalogue, or in the active `scoped(catalogue=...)`.                                                                                |
| `ForbiddenProgramError`                                     | Inspect the active scope and parent allowlist; see [Two enforcement points](#two-enforcement-points).                                                                           |
| `TypeError` while building a command                        | The message names the problem: an unsupported value type, `None`, or a reserved execution option.                                                                               |
| `FileNotFoundError`                                         | Confirm the executable path or inherited `PATH`.                                                                                                                                |
| `ExecutableResolutionError`                                 | An executable-binding resolver failed; its own exception is chained as `__cause__`. Import it from `cuprum`.                                                                    |
| `TimeoutExpired`                                            | Set an appropriate deadline; inspect the child for slow or blocked work.                                                                                                        |
| `ValueError` naming a redirected stream                     | See the rejected combinations in [Send a stream to a file](#send-a-stream-to-a-file-or-the-parent).                                                                             |
| `StdinSourceError`                                          | The stdin producer failed; its own exception is chained as `__cause__`.                                                                                                         |
| `ConsumerCancelledError`                                    | An output consumer ended cancelled before end of stream; inspect `.stream`, and do not treat it as caller cancellation.                                                         |
| `RedactionError`                                            | A redaction rule failed; nothing was exported unredacted. Check the rule it names.                                                                                              |
| `RunningEventLoopError`                                     | A `*_sync()` method was called from a coroutine; await `run()` or `run_bytes()` there instead.                                                                                  |
| `LiveStreamError`                                           | A live byte reader's drain failed; the original error is chained as `__cause__`.                                                                                                |
| `StreamClaimedError`                                        | Another live consumer owns the reader; inspect `.stream` and `.owner`, and let the in-flight read or drain finish first.                                                        |
| `SignalAfterExitError`                                      | The child has already exited; treat the recorded outcome as the command's ending.                                                                                               |
| `UnsupportedSignalError`                                    | Use `terminate()` or `kill()`, which use the platform's own signals.                                                                                                            |
| Non-zero `exit_code`                                        | Use captured stderr and the tool's documented exit codes.                                                                                                                       |
| No visible output                                           | Capture is silent by default; pass `RunOutputOptions(echo=True)` or read `result.stdout`.                                                                                       |
| No heartbeat                                                | Supply a positive `idle_after`; output activity resets its clock.                                                                                                               |
| Descendant processes outlive a timeout                      | Opt in to [process-group ownership](#reclaim-a-descendant-with-process-group-ownership) on POSIX.                                                                               |
| Child cannot open `/dev/tty`, or misses a terminal `SIGINT` | It runs under `OWN_GROUP`, which leads a new session — or the caller has no controlling terminal; see [the trade-off](#choose-between-descendant-reclamation-and-the-terminal). |
| An undecodable byte became `U+FFFD` rather than raising     | Capture replaces by default; see [Decoding captured output](#decoding-captured-output).                                                                                         |
| A replacement child still sees `LC_CTYPE`                   | The interpreter added it at start-up; see [Choose how a child environment is composed](#choose-how-a-child-environment-is-composed).                                            |
| No native speed-up                                          | The optional extension may be unavailable or this operation may use Python.                                                                                                     |

_Table 6: First checks for common execution outcomes._

For the optional native extension, see
[Choosing a stream backend](#choosing-a-stream-backend) and
[Troubleshooting the native extension](#troubleshooting-the-native-extension).
Benchmarking and the implementation's verification are maintainer topics,
covered in the
[developers' guide](developers-guide.md), [Rust boundary verification](rust-boundary-verification.md),
and the [Cuprum design](cuprum-design.md); none of them is needed to run
commands.

## Going further

These recipes build on the sections above for tasks that come up once an
application relies on Cuprum. Each stands alone and includes an executed
example, so read only the ones a task calls for. Several use `asyncio`, because
they keep a child running while other code works; where a recipe has a
synchronous form, it says so. Table 7 groups them by task.

| To…                                            | Read                                                                                                                                                                                                                                                                                                  |
| ---------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Describe an application's programs             | [Define an application catalogue](#define-an-application-catalogue), [Wrap commands in project builders](#wrap-commands-in-project-builders)                                                                                                                                                          |
| React to output while a command runs           | [Stream lines as they arrive](#stream-lines-as-they-arrive), [Consume output from a running child as bytes](#consume-output-from-a-running-child-as-bytes)                                                                                                                                            |
| Bound or stop a command                        | [Handle a slow command](#handle-a-slow-command), [Hold a running child and decide when to stop it](#hold-a-running-child-and-decide-when-to-stop-it), [Bound a held handle's lifetime](#bound-a-held-handles-lifetime)                                                                                |
| Start a process that outlives the launcher     | [Launch a detached command](#launch-a-detached-command)                                                                                                                                                                                                                                               |
| Limit how much output is kept                  | [Capture policies](#capture-policies), [Bounded capture](#bounded-capture), [Head-bounded capture](#head-bounded-capture), [File-backed capture](#file-backed-capture), [Reading a stream's capture metadata](#reading-a-streams-capture-metadata)                                                    |
| Keep a tool's exit status when its reader goes | [Preserve the exit status through a closed pipe](#preserve-the-exit-status-through-a-closed-pipe)                                                                                                                                                                                                     |
| Constrain what runs, and with what environment | [Restrict a block of code to specific programs](#restrict-a-block-of-code-to-specific-programs), [Bind a catalogued program to a specific executable](#bind-a-catalogued-program-to-a-specific-executable), [Choose how a child environment is composed](#choose-how-a-child-environment-is-composed) |
| Hook into runs and report on them              | [Run code around every command](#run-code-around-every-command), [Log, measure, and trace runs](#log-measure-and-trace-runs), [Other observation channels](#other-observation-channels), [Present output in GitHub Actions](#present-output-in-github-actions)                                        |

_Table 7: Recipes in this part, grouped by task._

### Define an application catalogue

Give an application's programs a named project so that every command carries
its documentation links and log-noise rules. `ProgramCatalogue.from_project()`
builds a catalogue from one `ProjectSettings`; use
`ProgramCatalogue(projects=(...))` when several projects must each own their
programs. Cuprum stores `noise_rules` for downstream log processing but does
not filter output itself.

<!-- tested-example: application-catalogue -->

```python
import sys

from cuprum import Program, ProgramCatalogue, ProjectSettings, sh
from cuprum.catalogue import DuplicateProgramError

PYTHON = Program(sys.executable)
settings = ProjectSettings(
    name="report-builder",
    programs=(PYTHON,),
    documentation_locations=("docs/reports.md",),
    noise_rules=(r"^progress:",),
)
catalogue = ProgramCatalogue.from_project(settings)

command = sh.make(PYTHON, catalogue=catalogue)("-c", "print('ok')")
assert command.project.name == "report-builder"
assert command.project.noise_rules == (r"^progress:",)
assert catalogue.lookup(PYTHON).project.documentation_locations == ("docs/reports.md",)

try:
    ProgramCatalogue.from_programs(PYTHON, PYTHON)
except DuplicateProgramError as exc:
    assert exc.program == PYTHON
else:
    raise AssertionError("a program listed twice should be rejected")
```

`catalogue.visible_settings` returns a read-only mapping from project name to
`ProjectSettings` for services that propagate this metadata. An absolute
program path is allowlisted exactly as written, so `/usr/bin/git` does not also
permit `git` found on `PATH`.

### Wrap commands in project builders

Centralize argument construction in small functions that validate input and
return a `SafeCmd`. Callers then cannot build an unvalidated command line.
`cuprum.builders` provides ready-made builders for git, rsync, and tar, plus the
`safe_path()` and `git_ref()` validators they use. Those builders resolve
their program from the active catalogue — the default catalogue outside any
`scoped(catalogue=...)` block — so building their commands does not require the
tools to be installed; running them does. Inside a catalogue scope, that
scope's catalogue must list the tool.

<!-- tested-example: project-builders -->

```python
import sys
import tempfile
from pathlib import Path

from cuprum import Program, ProgramCatalogue, SafeCmd, sh
from cuprum.builders import git_rev_parse, safe_path

PYTHON = Program(sys.executable)
CATALOGUE = ProgramCatalogue.from_programs(PYTHON, name="line-counter")


def count_lines(path: Path) -> SafeCmd:
    """Build a command that counts the lines in one existing file."""
    checked = safe_path(path.resolve())
    script = "import sys; print(sum(1 for _ in open(sys.argv[1])))"
    return sh.make(PYTHON, catalogue=CATALOGUE)("-c", script, str(checked))


with tempfile.TemporaryDirectory() as workdir:
    notes = Path(workdir) / "notes.txt"
    notes.write_text("one\ntwo\nthree\n", encoding="utf-8")
    result = count_lines(notes).run_sync()
assert result.ok and result.stdout == "3\n"

command = git_rev_parse("main")
assert command.argv_with_program == ("git", "rev-parse", "main")
try:
    git_rev_parse("main..evil")
except ValueError:
    pass
else:
    raise AssertionError("an unsafe ref should be rejected")
```

`safe_path()` rejects empty paths, NUL characters, and `..` segments, and
requires a **host-native** absolute path unless `allow_relative=True` is
passed. Absoluteness is decided by `pathlib` for the running host, so on POSIX
a Windows drive spelling such as `C:/file` is a relative path and is rejected
by default. It accepts names that begin with `-`; separating those names from
options is the builder's job, not the validator's.

`rsync_sync()` accepts local operands only. Both the source and the destination
are rejected when they use rsync remote syntax — `host:path`,
`host::module/path`, `user@host:path`, `[::1]:path`, or `rsync://host/module` —
and that rejection applies even with `allow_relative=True`. To name a local
file that contains a colon, put a directory separator first, as in
`dir/name:part`; rsync reads a colon before the first `/` as a remote
specification. Callers on Windows must spell operands the way their rsync port
does, for example `/cygdrive/c/...` with `allow_relative=True`, because rsync
itself interprets `C:/...` as a remote endpoint. Remote transfers are outside
the core builder set and need a custom builder.

`git_ref()` rejects whitespace, a leading `-`, `..`, `@{`, and other constructs
that Git would interpret as options or revision syntax.

`git_checkout()` selects revisions only. In its switch modes — the default,
`force=True`, and `detach=True` — it emits a trailing `--`, so Git must resolve
the operand as a branch, tag, remote-tracking ref, or commit. A value that
matches only a tracked path is refused and leaves the worktree unchanged; the
builder never restores paths. `create_branch=True` names a new branch that
starts at `HEAD` and emits no separator.

The tar and rsync builders emit `--` before their positional path operands.
`tar_create()` places it after the archive value, so a source named
`--checkpoint=1` is archived as a file rather than parsed as an option, and
`rsync_sync()` places it after the generated flags, so source and destination
names beginning with `-` are copied rather than read as rsync options. A
relative operand spelled like a remote-shell option, such as `--rsh=cmd`, is
therefore a path operand: it names a file to copy and cannot select the local
program rsync would run to carry a transfer. `tar_extract()` needs no
separator: its archive and destination are the values of `-f` and `-C`, and an
option's value is never re-read as an option, so leading dashes there are
already literal. A bare `-` is still special: `tar_extract()` reads the archive
from standard input, while `tar_create()` writes it to standard output when its
archive value is `-`.

### Stream lines as they arrive

Use `lines()` when a caller should react to output before the command finishes.
It returns a `LineStream`: an async iterator of `LineEvent(stream, at, text)`
values, bounded so that a slow consumer slows the child rather than piling
output up in memory. Pipelines have no `lines()` method; use `on_line` there, as
[Line-level output](#line-level-output) describes.

Breaking out of the loop does not stop the child. Use the stream as an async
context manager whenever the loop can exit early: leaving the block closes the
stream, which terminates the child in the same way as a cancelled `run()`.
`await stream.aclose()` does the same by hand.

<!-- tested-example: stream-lines -->

```python
import asyncio
import sys

from cuprum import Program, ProgramCatalogue, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="follow")
python = sh.make(Program(sys.executable), catalogue=catalogue)
command = python(
    "-c", "import time\nfor n in range(100):\n print(n, flush=True); time.sleep(0.01)"
)


async def first_line() -> str:
    async with command.lines() as stream:
        async for event in stream:
            # Leaving the block closes the stream and stops the child.
            return event.text
    raise AssertionError("the child should print at least one line")


assert asyncio.run(first_line()) == "0"
```

After a loop that runs to completion, `stream.result` holds the same
`CommandResult` that `run()` would have returned, including the wall-clock
spawn instant in `started_at`.

When the options configure a presentation sink — `group=True` or
`annotate_failure=True` on GitHub Actions, or an explicit `sink=` — the sink
frames the stream for exactly as long as it is alive. The session opens on the
first pull, not when the stream is built, so a stream that is never iterated
writes no group and takes no stop-commands lease. It closes on exhaustion, on
an early close, and on cancellation, releasing the lease, so the runner honours
its workflow commands again; a failed run's annotation is written at that point
too. Mirrored output therefore reaches the job log inside the frame, whether it
arrives through `run()` or through `lines()`.

`lines()` is lazy: it validates the program and resolves the deadline when the
stream is built, but it does not plan or spawn the child until the first event
is requested. Because those two moments can sit in different scopes, every
decision the building scope made on the caller's behalf is made again in the
task that pulls the first event. A program forbidden by the scope that iterates
the stream raises `ForbiddenProgramError` then — with no plan or start event,
no before hook, and no child — and `stream.result` stays `None`. Preparing a
stream is not, by itself, permission to run the program, and the timeout it was
prepared with does not outlive the scope that supplied it.

The same applies to the executable binding and the environment policy, because
a scope can change more than whether a program may run. If the consuming scope
binds the program to a different file, the stream runs _that_ file: the
prepared binding is discarded rather than reaching the spawn as the child's
executable. `CommandResult.resolved_path` and the `cuprum.resolved_path` span
attribute report the consuming scope's binding accordingly. The environment
overlay and mode are likewise re-read, so the `env_mode` and `env` values on the
`plan`, line, and terminal events describe the policy the run actually used.
The child's own environment already came from the consuming scope at the spawn;
without this the events would have described a policy the run never had.

Registered hooks are re-collected in the consuming scope for the same reason. A
`before`, `after`, or `observe` hook registered around the constructing scope
does not run for a stream that is pulled after that scope has exited: the hooks
that fire are the ones registered where the first event is requested, and the
events describe the same set. Hooks an inner scope inherits through nesting
still apply, because registration layers onto the outer set; it is only the
hooks of a scope the caller has since _left_ that are dropped.

An unterminated line reaches `lines()` in bounded fragments too, exactly as it
reaches `on_line`: each event carries at most `max_line_chars` decoded
characters, the bound applies to both streams, and terminator characters are
not counted. A slow iterator keeps working because the event queue is finite:
the child's drain waits for a free slot instead of buffering output without
limit. Neither mechanism changes what is captured; `max_line_chars` only bounds
how much any single event carries.

`lines()` accepts the same `timeout` as `run()`, and the deadline it enforces
includes the time the iterator spends waiting on a caller that has stopped
consuming. A line already yielded is never taken back; once the deadline
expires, iteration ends with `TimeoutExpired` and whatever had been captured
stays available on the exception.

A caller that has stopped iterating is a suspended coroutine, so nothing can be
raised _into_ it at the deadline. The expiry is recorded when it happens and is
observed when the caller next asks for an item: an idle consumer is not woken
at the deadline, and the exception arrives on the next `async for` step, not
from the line it has already received. Consuming promptly is therefore what
makes the timeout prompt.

#### When a line callback fails

These rules cover both `RunOutputOptions.on_line` and the callbacks behind
`SafeCmd.lines()`.

For a single command — `SafeCmd.run()` and `SafeCmd.lines()` — a callback that
raises ends the run at that point rather than after the child's exit. The error
reaches the caller unchanged, and is not reported as this run's timeout even
when the callback raised `TimeoutError` itself. Cuprum then terminates and
reaps the child — and its owned process group, when one was requested — cancels
the other stream's consumer, and discards any captured output, because no
result is returned to carry it. Output the callback was never given is lost,
including lines `SafeCmd.lines()` had read but not yet yielded: iteration ends
by raising the callback's error. The one exception is an exit wait that has
already settled with its own timeout when the callback's failure is observed:
that timeout is then the run's outcome, so the caller does not receive the
callback's error. An expiry that has merely elapsed while the exit wait is
still pending changes nothing — precedence follows that settlement, not the
clock. Awaitable observe hooks follow a different contract: each is a delivery
task whose earliest failure is reported when the run finalizes, so one failing
hook does not by itself end the run.

If the stdin source failed as well, the run reports that failure instead,
because it is what stopped the input the child was waiting on: a producer's own
error, raised as `StdinSourceError` with the original chained, or whatever
escaped a supplied payload's write. The writer publishes its failure before its
own teardown runs — for a payload, before the pipe close that can leave that
teardown waiting — so a run that ends during the teardown still reports it
rather than the callback's error; the callback's error is then not reported.

A consumer can also end **cancelled** rather than failed: an output callback
may raise `asyncio.CancelledError`, or something may cancel the consumer task
while the run is still live. That ending leaves the child's pipe undrained
exactly as a failure does, so the run ends there too. It reports
`ConsumerCancelledError`, which carries the affected stream in its `stream`
attribute and is deliberately not an `asyncio.CancelledError`: a caller
cancelling the run itself still receives `CancelledError`, and neither
`except asyncio.CancelledError` nor `asyncio.timeout` can mistake the
consumer's ending for its own. Cuprum terminates and reaps the child on this
route as well. Pipelines and running-command handles differ: they settle their
readers only after the process, or every stage, has exited, so a consumer
cancellation there is reported at finalization rather than ending the run early.

A pipeline is where that early end stops applying: a pipeline run waits for
every stage to exit before it settles its readers, so a callback that raises
there is reported when the run finalizes, and a final stage that keeps writing
into an undrained pipe is not stopped by it. Set `timeout=` on a pipeline run
whose lines are observed.

Line observation decodes for display, so an undecodable byte in text mode
raises under `ExecutionContext(errors="strict")`, exactly as it always has.
That failure ends the run on the same terms as a raising callback, because the
consumer task carrying it is what failed. The [byte-exact mode](#binary-output)
is the one place observation replaces such bytes instead, so that the bytes
returned to the caller are not decided by a decode the caller never asked for.

An awaitable observe hook observing the same lines is retained and bounded
differently; see
[Awaitable hooks and line backpressure](#awaitable-hooks-and-line-backpressure).

#### Lines that never end

A child that never terminates a line would otherwise grow the retained text
without limit, and rescan it for every read. Observation therefore keeps at most
`max_line_chars` decoded characters (64 Ki by default) for one line, and
publishes anything longer through the same callback as fragments of exactly
that many characters. The count covers line content only; terminators are not
counted, so a line of exactly the bound with a terminator is still one event. A
fragment is not a line in the grammatical sense: it can split a grapheme
cluster, and the same fragmenting applies to `SafeCmd.lines()` and pipeline
`on_line` callbacks. The bound is independent of `capture` and `echo` — a run
with capture off retains no more than a capturing one — and it is distinct from
`max_echo_line_bytes`, which bounds the mirrored copy in bytes only. Set
`max_line_chars=None` only when retaining one unbounded line is appropriate.
Both bounds accept a positive integer or `None`. A non-integer, including
`bool`, raises `TypeError`; zero or a negative integer raises `ValueError`.

### Handle a slow command

Pass `timeout` to `run()` or `run_sync()` and catch `TimeoutExpired`, which
subclasses the built-in `TimeoutError`. `ExecutionContext.cancel_grace` sets
how long Cuprum waits after asking the child to terminate before killing it.
Output captured before the deadline stays available on the exception.

The same `timeout` argument exists on `lines()` and on `Pipeline.run()`. It
limits the command as a whole rather than each stage separately, and it keeps
running after the child exits: a descendant still holding the pipes counts
against it. See [Timeouts](#timeouts) for the exact bound on how far a run can
overshoot.

<!-- tested-example: slow-command -->

```python
import sys

from cuprum import ExecutionContext, Program, ProgramCatalogue, TimeoutExpired, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="slow")
python = sh.make(Program(sys.executable), catalogue=catalogue)
slow = python("-c", "import time; time.sleep(30)")

try:
    slow.run_sync(timeout=0.5, context=ExecutionContext(cancel_grace=0.2))
except TimeoutExpired as exc:
    assert exc.timeout == 0.5
    assert exc.output == "" and exc.stderr == ""
else:
    raise AssertionError("the command should have timed out")
```

[Timeouts](#timeouts) in the reference covers scope-level defaults, pipeline
deadlines, and the log records each expiry writes.

### Hold a running child and decide when to stop it

`start()` spawns the child and hands back an owned `RunningCommand` instead of
awaiting it. Await the handle's `wait()` to get the outcome, read `result` once
the handle has settled, or stop the child with `terminate()` — `SIGTERM`, the
cancel grace, then `SIGKILL` if it is still there — or `kill()`, which sends
`SIGKILL` without asking. The `async with` block below is what guarantees
teardown; leaving it stops a child still running.

<!-- tested-example: hold-a-handle -->

```python
import asyncio
import sys

from cuprum import ExecutionContext, Program, ProgramCatalogue, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="handle")
python = sh.make(Program(sys.executable), catalogue=catalogue)
command = python("-c", "import time; time.sleep(30)")


async def stop_a_child() -> int | None:
    async with await command.start(
        context=ExecutionContext(cancel_grace=0.2),
    ) as handle:
        assert handle.pid is not None and handle.result is None
        result = await handle.terminate()
        assert result.exit_code == -15
        return handle.result.exit_code if handle.result is not None else None


assert asyncio.run(stop_a_child()) == -15
```

`wait(timeout=...)` bounds one call: its expiry stops the child the way a
timed-out `run()` does and raises `TimeoutExpired` with whatever the child had
written before it. The deadline is a stop deadline for a child that is still
running: if the child has already exited when it fires, there is nothing to
stop, so the wait returns the ordinary result once the output has been
collected, a moment later, rather than raising. Because the child is stopped
and reaped before that error arrives, the outcome it produced is recorded as
well — the expiry reaches the wait whose clock ran out and no other, so a later
`wait()`, `terminate()`, `kill()`, or teardown on the same handle reports the
exit code instead of re-raising an error about a child that is already gone. A
`timeout` passed to `start()` is instead the default deadline for every
`wait()` on that handle, because the clock a timeout is measured against starts
at the wait that asks for one. Neither bounds a child while the handle is
merely held: a caller that never waits has not armed the timeout.
[Bound a held handle's lifetime](#bound-a-held-handles-lifetime) composes a
spawn-inclusive bound from the same wait. Capture is always on for a handle, so
a stopped child still reports its output on the result. A per-stream `False`
value inherits the forced-on shorthand; an explicit capture policy still
controls how that stream is retained. Because `start()` reads both streams
through parent-side pipes, it raises `ValueError` for redirected stdout or
stderr targets even when that stream's capture field is `False`. Use `run()` or
`run_sync()` when redirecting output.

`terminate(grace=...)` overrides the cancel grace for one call. The example's
exit code of `-15` is the POSIX convention for a child ended by `SIGTERM`; one
that had to be killed reports `-9`.

`signal()` delivers one POSIX signal without settling the run. The two refusals
are separate errors because the remedy differs: `SignalAfterExitError` (a
`ProcessLookupError`) means the child has gone, and `UnsupportedSignalError`
means the platform has no route to a caller-named signal, so `terminate()` or
`kill()` is the only option there. Stopping an already-exited child is not an
error: `terminate()` and `kill()` are no-ops that report the recorded outcome,
so both are safe to call twice or from two places at once. That describes an
`INHERIT` run; an `OWN_GROUP` run whose child has exited still tears down the
group its child led, as
[process-group ownership](#reclaim-a-descendant-with-process-group-ownership)
explains.

#### Bound a held handle's lifetime

`start(timeout=...)` is a default for waits, not a watchdog: a caller that
holds a handle and does something other than wait has not armed any deadline.
To bound the child's total lifetime independently of waiting, compose a
watchdog from `wait()` itself. Sample an absolute monotonic deadline before
`start()`, so admission and spawn are included, then run one named background
wait while the interaction proceeds. The example drives a child that announces
itself and then blocks; the handshake after the announcement never arrives, so
only the budget can end it.

<!-- tested-example: owned-handle-lifetime-budget -->

```python
import asyncio
import sys
import tempfile
import time
from pathlib import Path

from cuprum import (
    ExecutionContext,
    Program,
    ProgramCatalogue,
    TimeoutExpired,
    observe,
    sh,
)
from cuprum.events import ExecEvent, TerminalOutcome

catalogue = ProgramCatalogue.from_programs(sys.executable, name="lifetime")
python = sh.make(Program(sys.executable), catalogue=catalogue)
BUDGET_S = 0.3


async def _wait_for_marker(marker: Path, deadline: float) -> None:
    while time.monotonic() < deadline:
        if marker.exists():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the child never became ready")


async def _join(task, cancellation):
    """Wait for *task* through cancellation, returning its failure."""
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            if task.cancelled():
                break
            cancellation = cancellation or exc
        except BaseException:
            break
    if task.cancelled():
        return cancellation, asyncio.CancelledError()
    return cancellation, task.exception()


def _cancellation_count():
    """Return this task's outstanding cancellation count."""
    current = asyncio.current_task()
    return 0 if current is None else current.cancelling()


async def _reap(task, cancellation):
    """Join an already-cancelled task, returning any unwinding failure."""
    baseline = _cancellation_count()
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            if _cancellation_count() > baseline:
                cancellation = cancellation or exc
            if task.cancelled():
                break
        except BaseException:
            break
    if task.cancelled():
        return cancellation, None
    return cancellation, task.exception()


def _cancel_pending(interaction):
    """Cancel the interaction only when it has no cancellation pending."""
    if (
        interaction is not None
        and not interaction.done()
        and interaction.cancelling() == 0
    ):
        interaction.cancel()


async def _bounded(handle, deadline, interact):
    """Run *interact* until it ends, the budget expires, or the caller cancels."""

    async def watchdog_wait():
        return await handle.wait(timeout=max(0.0, deadline - time.monotonic()))

    watchdog = asyncio.create_task(
        watchdog_wait(), name="owned-handle-lifetime-watchdog"
    )
    cancellation = None
    block_error = None
    interaction = None
    value = None
    keep_interaction = False
    interaction_cancelled = False
    baseline = _cancellation_count()
    try:
        async with handle:
            interaction = asyncio.create_task(interact())
            try:
                done, _ = await asyncio.wait(
                    {interaction, watchdog}, return_when=asyncio.FIRST_COMPLETED
                )
                if interaction in done:
                    try:
                        value = interaction.result()
                    except BaseException as exc:
                        # The interaction's own outcome is its block error,
                        # whether it failed or cancelled itself. It is captured
                        # before the context exit can replace it.
                        block_error = exc
                elif (
                    watchdog.done()
                    and not watchdog.cancelled()
                    and watchdog.exception() is None
                ):
                    # The child settled without the watchdog expiring. The
                    # interaction is joined, not reaped, so a foreground wait
                    # can still deliver its own outcome.
                    keep_interaction = True
            finally:
                if (
                    interaction is not None
                    and not interaction.done()
                    and not keep_interaction
                    and interaction.cancelling() == 0
                ):
                    interaction.cancel()
                    interaction_cancelled = True
    except asyncio.CancelledError as exc:
        if _cancellation_count() > baseline:
            cancellation = cancellation or exc
        elif block_error is None:
            # A context exit's CancelledError is a teardown outcome, not a
            # caller request. It must not replace an interaction error.
            block_error = exc
        if not interaction_cancelled:
            _cancel_pending(interaction)
            interaction_cancelled = True
    except BaseException as exc:
        # A teardown failure outranks an interaction that ended as cancelled.
        block_error = exc
        if not interaction_cancelled:
            _cancel_pending(interaction)
            interaction_cancelled = True
    if interaction is not None:
        cancellation, reaped = await _reap(interaction, cancellation)
        if reaped is not None and (
            block_error is None
            or (
                cancellation is None and isinstance(block_error, asyncio.CancelledError)
            )
        ):
            # A teardown CancelledError is not a caller request. A failure the
            # interaction raised while unwinding outranks it.
            block_error = reaped
        if (
            keep_interaction
            and not interaction_cancelled
            and interaction.cancelled()
            and block_error is None
        ):
            # Kept, yet ended on its own as cancelled: an outcome, not success.
            # It becomes the block error so precedence ranks it; it cannot
            # displace a caller cancellation or a context-exit failure.
            block_error = asyncio.CancelledError()
        if (
            value is None
            and interaction.done()
            and not interaction.cancelled()
            and interaction.exception() is None
        ):
            value = interaction.result()
    cancellation, expiry = await _join(watchdog, cancellation)
    if cancellation is not None:
        raise cancellation
    if isinstance(expiry, TimeoutExpired):
        if block_error is not None:
            raise expiry from block_error
        raise expiry
    if block_error is not None:
        raise block_error
    if expiry is not None:
        raise expiry
    return value


def _blocking_child(marker: Path):
    """Return a child that announces readiness and then blocks."""
    return python(
        "-c",
        "; ".join((
            "import pathlib, sys, time",
            "sys.stdout.write('ready\\n')",
            "sys.stdout.flush()",
            "pathlib.Path(sys.argv[1]).write_text('ready')",
            "time.sleep(30)",
        )),
        str(marker),
    )


async def _independent_cancel(marker: Path) -> None:
    """Expire a zero budget beside an interaction that cancels itself."""
    handle = await _blocking_child(marker).start(
        context=ExecutionContext(cancel_grace=1.0)
    )

    async def interact() -> None:
        await asyncio.sleep(0)
        raise asyncio.CancelledError

    try:
        await _bounded(handle, time.monotonic(), interact)
    except TimeoutExpired as expired:
        assert isinstance(expired.__cause__, asyncio.CancelledError), expired
    else:
        raise AssertionError("the watchdog expiry must outrank the interaction")
    assert handle.result is not None


async def _cancel_owner(marker: Path) -> None:
    """Run a second child whose owner is cancelled while it waits."""
    handle = await _blocking_child(marker).start(
        context=ExecutionContext(cancel_grace=1.0)
    )
    started = asyncio.Event()

    async def interact() -> None:
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(_bounded(handle, time.monotonic() + 30.0, interact))
    await started.wait()
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("the caller's cancellation must reach it")
    assert handle.result is not None
    assert handle.result.exit_code in (-15, -9, 1), handle.result


async def main() -> None:
    with tempfile.TemporaryDirectory() as directory:
        marker = Path(directory) / "ready"
        child = _blocking_child(marker)

        ready = False

        async def interact() -> None:
            nonlocal ready
            await _wait_for_marker(marker, time.monotonic() + 10.0)
            ready = True
            await asyncio.Event().wait()  # the next handshake never arrives

        events: list[ExecEvent] = []
        with observe(events.append):
            deadline = time.monotonic() + BUDGET_S
            handle = await child.start(context=ExecutionContext(cancel_grace=1.0))
            try:
                await _bounded(handle, deadline, interact)
            except TimeoutExpired as expired:
                # A start that consumed the whole budget can stop the child
                # before its readiness line is written. The capture is empty
                # then, and it is the readiness line once the child has
                # flushed one. Observation of the marker can lag the flush, so
                # both captures are permitted; observing readiness narrows it.
                assert expired.output in ("", "ready\n"), expired
                if ready:
                    assert expired.output == "ready\n", expired
            else:
                raise AssertionError("the spawn-inclusive budget must expire")

        result = handle.result
        assert result is not None and result.exit_code in (-15, -9, 1), result
        assert (await handle.wait()).exit_code in (-15, -9, 1), (
            "a late wait reads the result"
        )
        settled = [event for event in events if event.phase == "settled"][-1]
        assert settled.terminal_outcome is TerminalOutcome.TIMEOUT, settled
        assert not any(event.phase == "timeout" for event in events), events

        await _independent_cancel(Path(directory) / "independent-ready")
        await _cancel_owner(Path(directory) / "cancel-ready")


asyncio.run(main())
```

The budget covers everything from the sample before `start()`: admission,
process creation, the `start` event, task attachment, and the interaction. It
does not bound `start()` itself. A `start()` slower than the budget returns a
handle whose watchdog wait has already elapsed, and the expiry then happens
deterministically as soon as the watchdog runs.

The watchdog is an ordinary `wait(timeout=...)`: its expiry stops the child
down the same `SIGTERM`, cancel-grace, `SIGKILL` path, drains the streams,
records the `CommandResult`, and raises `TimeoutExpired` to the watchdog task.
Capture is forced on for a handle, so that error carries the output the child
had written. The example accepts either the empty capture or the readiness
line, and insists on the line when the interaction observed readiness. The
marker can be observed slightly after the line was flushed, so observation
alone is not a reliable test of what the capture contains.

Expiry is visible in two places, and in neither of the streamed paths' timeout
diagnostics. The recorded result carries the real exit code (`-15` when the
child took the `SIGTERM`, `-9` when the host's scheduling forced the
escalation, and `1` for the Windows termination status) and the drained output,
and the `settled` event carries `terminal_outcome` of `timeout`; the `exit`
event is retained. The handle path emits no ancillary `timeout` event and
writes no `cuprum.timeout` record for an expiry. A later `wait()`,
`terminate()`, `kill()`, or context exit reads the recorded result, and a
concurrent unbounded `wait()` receives that same result rather than the expiry.

Cancelling the watchdog must not be used to end the scope. Cancelling it
cancels only that caller's await of the shared settlement; the settlement is
shielded and keeps the child running. When the watchdog expires or the caller
cancels, the example cancels the interaction before leaving the context and
joins it afterwards, so a cleanup that awaits the child's settlement cannot
keep the child alive until the deadline. When the watchdog completes without
expiring, the child has already settled; the interaction is joined rather than
reaped, so a foreground `wait(timeout=...)` that expired first still delivers
its own `TimeoutExpired`. The interaction must finish once the child has
settled: the join is cancellation-resistant, so a caller that cannot guarantee
that must bound the interaction itself. Neither the context exit nor the outer
cancellation handler cancels the interaction a second time. When the caller's
cancellation coincides with the interaction finishing as cancelled, a
cancellation count sampled before the join distinguishes them, so a
cancellation delivered during the join is still the one raised, and a count the
caller already kept is not mistaken for a new one. A caller that catches
`CancelledError` and continues must clear the count with `Task.uncancel()`;
otherwise the count it kept is history, not a new request. A kept interaction
that ends on its own as cancelled is an outcome, not a successful value. The
example joins the watchdog through cancellation, retrying `asyncio.shield`
until the task is done, and applies this precedence: the caller's cancellation,
then the lifetime `TimeoutExpired` (with a block error chained as its cause),
then the block error, then any other watchdog failure. Within the block
outcomes, a context-exit failure outranks an interaction that ended as
cancelled. A context exit's own `CancelledError` with no new caller request is
a teardown outcome, not a caller cancellation, and a failure the interaction
raises while unwinding outranks that teardown cancellation. Leaving the
`async with` block remains the cleanup guarantee; the watchdog is merely one
more caller of the same settlement.

The budget is a stop deadline for a child that is still running, not a minimum
lifetime: early completion can stop the child sooner, and cleanup can finish
later. It is not a wall-clock promise. Expiry begins cleanup, which can
overshoot by the cancel grace, the direct reap after `SIGKILL`, the one-second
cap on owned-group settlement, the 0.25 s capture end-of-file grace, the stdin
writer's reclaim budget, and loop scheduling. Under the default `INHERIT`
policy no process group is signalled, so a descendant that inherited the pipes
can survive the expiry and hold them open; only the EOF grace bounds the wait.
Under `OWN_GROUP` the group is signalled and descendants that stayed in it are
reclaimed, subject to the identifier-reuse residual described under
[process-group ownership](#reclaim-a-descendant-with-process-group-ownership),
and a descendant that leaves the group is beyond reach. An outer
`asyncio.timeout` is not a substitute: it cancels the whole interaction rather
than only stopping the child, losing the interaction's partial state and the
distinction between expiry and interaction failure.

The composition is recorded in
[ADR-033](adrs/adr-0033-owned-handle-lifetime-budget.md). It is a documented
use of the existing wait, not a new lifetime option on `start()`; the
wait-relative contract above is unchanged.

### Consume output from a running child as bytes

`start_bytes()` is the live counterpart of `start()`. It spawns the child,
returns an owned `RunningBytesCommand`, and exposes the child's `stdout` and
`stderr` as independent `ByteStreamReader` objects. Each reader yields
`ByteChunk` values — the stream name, the child's bytes untouched, and a
per-stream sequence number — while the child is still running.

`start_bytes()` is new in 0.2.0-beta3; earlier prereleases do not provide it.

#### Consume both streams with `drain()`

`handle.drain()` is new in 0.2.0-beta4. It consumes both live readers
concurrently and returns each stream's terminal `StreamClosure`. It is the
supported way to read a child whose protocol uses both streams, because reading
one to end-of-stream before the other can deadlock the child. That is worth
explaining before showing the code.

stdout and stderr are independent operating-system streams, each with a finite
capacity. Cuprum deliberately delivers live bytes losslessly: while a reader is
live, its queue waits for space rather than dropping a byte, so a consumer that
stops reading applies backpressure. Even with a full queue, the asyncio
transport and OS pipe may still have space. If the child blocks writing stderr
before it can write or close stdout, a parent waiting for stdout EOF before
reading stderr can deadlock. Reversing the read order has the same risk.

`drain()` removes that avoidable deadlock by servicing both live streams at
once, including a stream the caller does not want. It cannot guarantee progress
if something else in the process prevents it — an application callback that
blocks, a stdin protocol the child never satisfies, a descendant holding a pipe
open — but it removes the one ordering hazard the library itself creates.

<!-- tested-example: live-byte-drain -->

```python
import asyncio
import sys

from cuprum import Program, ProgramCatalogue, StreamClosure, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="live-drain")
python = sh.make(Program(sys.executable), catalogue=catalogue)
# Fill stderr well past the queue bound, then write four bytes to stdout.
CHILD = (
    "import sys\n"
    "sys.stderr.write('e' * 200_000)\n"
    "sys.stderr.flush()\n"
    "sys.stdout.write('done')\n"
    "sys.stdout.flush()\n"
)


async def drain_both() -> tuple[bytes, int]:
    async with asyncio.timeout(10):
        async with await python("-c", CHILD).start_bytes(
            max_buffered_bytes=1024
        ) as handle:
            out, err = bytearray(), bytearray()

            async def take_stdout(chunk):
                out.extend(chunk.data)

            async def take_stderr(chunk):
                err.extend(chunk.data)

            closures = await handle.drain(stdout=take_stdout, stderr=take_stderr)
            # Both streams reached their own end; the child may still be running.
            assert closures.stdout is StreamClosure.EOF
            assert closures.stderr is StreamClosure.EOF
            assert closures.both_ended_cleanly()
            result = await handle.wait()
            assert result.stdout == bytes(out)
            assert result.stderr == bytes(err)
            return bytes(out), len(err)


assert asyncio.run(drain_both()) == (b"done", 200_000)
```

Each consumer is an asynchronous callable taking the `ByteChunk` and returning
an awaitable of `None`. It is awaited before the next chunk is taken on that
stream, so per-stream order holds and a slow consumer applies its own
backpressure. The four call shapes are all supported:

| Call                                     | Behaviour                                      |
| ---------------------------------------- | ---------------------------------------------- |
| `await handle.drain()`                   | Consume and discard both streams concurrently. |
| `await handle.drain(stdout=consumer)`    | Deliver stdout, consume and discard stderr.    |
| `await handle.drain(stderr=consumer)`    | The converse.                                  |
| `await handle.drain(stdout=a, stderr=b)` | Deliver each stream to its own consumer.       |

An omitted consumer discards that stream's chunks. Discarding changes nothing
else: capture, echo, and their policies are untouched, and a bounded live queue
does not bound a full capture or any memory a caller's own callback retains.

`drain()` returns only once both readers have stopped and every invoked
callback has completed. Inspect the `StreamClosures` before trusting the data:
require `EOF` on both streams when complete live delivery matters. Reject
`READER_CLOSED` even though closing an empty reader may lose no bytes, and
reject `TRUNCATED_BY_SETTLEMENT`. An ended or closed reader reports its earlier
closure. Even `EOF` cannot prove that this call delivered historical bytes
already consumed or discarded. Ordinary exhaustion alone does not establish a
clean end-of-file.

`drain()` does not settle the run. It does not call `wait()`, close stdin,
signal the child, or release the live queues, so a clean drain means both
streams reached their own end — not that the child has exited. Call `wait()`
afterwards for the byte result. Starting a `wait()` _before_ or _during_ a
drain is a settlement, and can truncate live delivery; when complete live
delivery matters, drain first. The child's exit and the two stream ends are
three distinct events.

#### Choose between `run_bytes()`, settlement, and `drain()`

The three shapes answer different questions:

| Shape                          | Use it when                                                                                                                      |
| ------------------------------ | -------------------------------------------------------------------------------------------------------------------------------- |
| `run_bytes()`                  | The child's completed output is all that is needed. It waits for the child and returns a `BytesCommandResult`.                   |
| `start_bytes()` then `wait()`  | The child must be held and controlled, but lossless live delivery is not required. A `wait()` that starts first is a settlement. |
| `start_bytes()` then `drain()` | Ordinary concurrent live observation is required, with the result still available from `wait()` afterwards.                      |

`wait()` is settlement, not a lossless drain: it releases the live queues so a
stalled consumer cannot hold the child open, and bytes that no longer fit are
discarded from the reader and reported as `TRUNCATED_BY_SETTLEMENT`. That is
the right trade when the result is all that matters; it is the wrong one when
the live observation must be complete.

#### Bound the whole interaction

`drain()` takes no timeout of its own. `wait(timeout=...)` bounds one caller's
wait and starts its clock at that call, so passing the same relative value to a
drain and then to a wait is not one total budget. When a single deadline must
cover both, enclose the owned context in an outer `asyncio.timeout()`:

<!-- tested-example: live-byte-drain-deadline -->

```python
import asyncio
import sys

from cuprum import Program, ProgramCatalogue, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="live-deadline")
python = sh.make(Program(sys.executable), catalogue=catalogue)
CHILD = "import sys\nsys.stdout.write('ready')\nsys.stdout.flush()\n"


async def bounded() -> bytes:
    async with asyncio.timeout(10):
        async with await python("-c", CHILD).start_bytes() as handle:
            out = bytearray()

            async def take(chunk):
                out.extend(chunk.data)

            await handle.drain(stdout=take)
            result = await handle.wait()
            assert result.ok
    return bytes(out)


assert asyncio.run(bounded()) == b"ready"
```

The outer timeout is a cancellation of the whole interaction. With cooperative
consumers, when it expires the context exits, which stops and settles the
child, and the caller sees `TimeoutError`. That guarantee requires cooperative
consumers: a consumer that catches `asyncio.CancelledError` and keeps awaiting
I/O keeps its worker alive, and `drain()` joins its workers without a deadline,
so the drain can fail to return to the context exit and expiry need not stop or
settle the child. A cancelled `drain()` does not return a `StreamClosures`
pair; to learn how each stream actually ended, read `handle.stdout.closure` and
`handle.stderr.closure` after the context exits. That cancellation can truncate
either stream, so a closure read after a timeout may be
`TRUNCATED_BY_SETTLEMENT`. Cleanup remains best-effort within the limits
described under
[Bound the teardown's wait for a live byte handle](#bound-the-teardowns-wait-for-a-live-byte-handle):
an inherited pipe, a descendant that holds it open, or a non-cooperative
consumer can outlast it.

#### One consumer per reader

Exactly one consumer may own a reader at a time. A `drain()` refuses a reader
that another in-flight drain owns, or one a manual read is awaiting, and
acquires both readers or neither; a second manual read that starts while one is
awaiting the same reader is refused too. The refusal is `StreamClaimedError`,
naming the stream. This is a misuse rather than an ordinary outcome, and it
exists because two consumers on one reader would each receive half the chunks
and a plausible-looking subsequence of the child's output.

The rule covers genuine overlap only. A manual loop that has finished releases
its reader, so reading one stream by hand and then handing both to `drain()` is
supported. To hand off without losing bytes, stop issuing manual reads and let
any in-flight read finish before calling `drain()`; do not call `aclose()` to
stop the loop first, because closing the reader discards queued bytes and drops
later live bytes. A manual iterator that is merely idle cannot be identified as
an owner, so leaving one open across a drain is a caller error rather than a
supported pattern; finish the loop before draining, and reserve `aclose()` for
intentionally discarding the remainder.

Per-stream order is guaranteed. There is no total cross-stream order: two
drains read the two pipes independently, and a chunk boundary is the parent's
read boundary, not the child's write boundary. A protocol consumer must not
infer record boundaries from chunks.

Each reader reaches its own end independently of the other stream and of the
process. `wait_eof()` waits for this stream's terminal state and returns it;
`at_eof` reports whether that state is `EOF`; `closure` reports the terminal
state or `None` while the reader is live; `capacity_waiting` reports whether
the drain is parked waiting for this reader to make room. `aclose()` closes one
reader without stopping the child, the other stream, or the capture; it
discards anything that reader had queued, and keeps a terminal state that was
already published. `capacity_waiting` is diagnostic only: a full queue is not
by itself proof of backpressure, because a read can end exactly at the bound,
whereas the flag is true only while a `put` is parked with no space. It clears
when the consumer frees space, not when the notified producer resumes.

`StreamClosure` has four members:

- `EOF` — the drain observed the stream's end and nothing was discarded.
- `READER_CLOSED` — `aclose()` released the reader; queued bytes are discarded
  and later live bytes are dropped from the reader while capture continues.
- `TRUNCATED_BY_SETTLEMENT` — settlement began before the reader reached a
  clean end. Bytes that did not fit the queue afterwards exist only in the
  run's capture, and nowhere at all when that stream's capture is off.
- `FAILED` — the drain or the supervisor failed. Iteration and `wait_eof()`
  raise `LiveStreamError`, chained to the original cause, except that iteration
  calls started after `aclose()` has closed the reader stop normally. A call
  already waiting for a chunk when the failure is published raises, as
  `wait_eof()` does.

`EOF` and `TRUNCATED_BY_SETTLEMENT` drain queued chunks before iteration stops.
`READER_CLOSED` discards them, as does closing the reader after another
terminal state is published, which keeps that state — so read what is wanted
before closing. `FAILED` outranks pending chunks, so a protocol consumer sees
the failure rather than a silently shortened stream.

A reader can observe `EOF` once it has read the buffered bytes and every
_write_ handle to the pipe has closed. Closing the original Python `sys.stdout`
object alone can leave descriptor 1 open. To end stdout early, flush the
buffered output and close the descriptor with `os.close(1)` or redirect it with
`os.dup2()`. A duplicate write handle or a descendant that inherited the pipe
can delay `EOF` even past the direct child's exit.

On Windows, too, early EOF depends on closing the last write handle. A protocol
that needs a signal while the child is running should use an explicit record
unless it controls the lifetime of every write handle.

While a reader is live, delivery is lossless: a consumer that stops reading
applies backpressure to the child rather than losing a byte. This is the
opposite of `BoundedDelivery`, which governs _echo_ and must drop rather than
stall the run; the live queue bounds observation, and the two policies are
independent. `max_buffered_bytes` (64 KiB by default) is the payload-byte bound
for each stream's queue and also caps each stream's read size. The bound covers
queued live bytes only: it excludes the capture policy's retention, the chunk
being written, transport buffers, and the operating system's pipe buffer.

Once settlement begins, a queue that has not reached a clean end stops waiting
for capacity: a chunk that still fits is enqueued, the remainder is discarded
and counted, and a blocked producer is woken. `terminate()`, `kill()`, and the
`async with` teardown release both queues before the child is stopped, so a
child that writes a shutdown trailer from its signal handler is not blocked
behind a full queue; the trailer reaches the capture, when that stream is
captured, and the live reader may report truncation. That trailer is a POSIX
behaviour: on Windows `terminate()` ends the process outright, so no handler
runs, no trailer is written, and the child's exit code is `1`. The reader
reports `EOF` only when the drain observed the stream's end, finalized its
capture successfully, and discarded no byte. A reader that never reaches an end
before reconciliation finishes, one whose drain fails finalization, or one
whose discarded remainder was non-empty, reports `FAILED` or
`TRUNCATED_BY_SETTLEMENT` as appropriate. Queue release does not change
capture, so the settled `BytesCommandResult` reports whatever the active
capture policy retained: `FullCapture` keeps every byte, while a bounded or
file-backed policy may discard or spill and records that on its capture record.
Consume to end-of-stream before awaiting the result when the live stream and
the capture must agree; a `wait()` that starts first is already a settlement.

Settlement that discarded live bytes writes one `cuprum.stream` warning per
affected stream, naming the execution, the stream, and the discarded byte
count; the payload itself is never logged. The warning can also accompany
`READER_CLOSED` or `FAILED`: a reader closed with `aclose()`, or failed by its
drain, may still have live bytes arriving that it will not receive, and the
count reports those late drops. The closure name remains the one the reader
published, so only `TRUNCATED_BY_SETTLEMENT` means settlement truncated a
reader that was still live.

Only three errors from `drain()` trigger the best-effort `cuprum.stream` warning
`live_byte_drain_failed`. They are `LiveStreamError`,
`ConsumerCancelledError`, and `StreamClaimedError`. Other callback exceptions
such as `ValueError` propagate without this warning. The structured fields are
`cuprum_exec_id`, `cuprum_stream`, and `cuprum_error_type`. The stream is
`stdout`, `stderr`, or `unknown`. The error type is the public class name. A
claim refusal also records `cuprum_owner` as `the drain helper`,
`another consumer`, or `unknown`. The warning contains no exception message or
byte payload. A logging failure is suppressed, and the original drain error is
re-raised. The helper emits no `StreamOperationEvent`: it consumes the existing
live readers and starts no separate stream operation. Neither warning replaces
the reader contract: the consumer still observes `READER_CLOSED`,
`TRUNCATED_BY_SETTLEMENT`, or `LiveStreamError` as appropriate. No metric is
emitted for either event.

A cancellation request on one `wait()` caller cancels only that caller's await.
The shielded settlement keeps running because the handle still owns the child;
a later `wait()`, `terminate()`, `kill()`, or the `async with` teardown settles
it. `signal()` deliberately does not. Cancelling the task that holds the handle
_inside_ `async with` is what stops and settles it, and repeated cancellation
is absorbed the same way.

The boundary is the context, not the cancellation. A handle held outside
`async with` is settled only by an explicit `wait()`, `terminate()`, `kill()`,
or teardown call on that handle; cancelling some other task, or cancelling the
task that merely stored the handle, does not settle it. `signal()` does not
settle it. Keep the handle owned by an `async with` block, or call one of those
methods, so every exit path still stops and reaps the child.

#### Why the independent readers remain

`drain()` is the safe default for ordinary concurrent observation, but it is
not a replacement for the readers. ADR-032 introduced `handle.stdout` and
`handle.stderr` because some consumers need separate, incremental byte-level
control that completed results, decoded lines, or a single coupled output
iterator cannot provide. That capability is still first-class, and `drain()` is
built on it rather than hiding it.

An interactive or scripted protocol client is the clearest case. It may observe
a stdout prefix or a binary protocol record, coordinate an application barrier,
and send or close stdin while the child stays alive — all while stderr remains
a separately serviced diagnostic channel. A process fake is exactly this shape.
A callback-driven exchange can sometimes be expressed through `drain()`: a
stdout consumer that collects a prefix and sets an event lets a stdin producer
send the token without waiting for the drain to return. The readers remain
necessary when the interaction needs direct control of iteration itself —
breaking out of the loop at a prefix, closing one reader, or reading under a
condition the drain's fixed consume-to-end loop cannot express.

The two streams also end independently. One may finish while the other and the
child remain live, and an application may close an unneeded reader with
`aclose()` without closing the other or stopping the child, while capture
continues. A stream ends when every _write_ handle to its pipe is closed.
Closing the original `sys.stdout` object does not close the descriptor, so a
child that wants to end stdout early must first flush buffered output or close
`sys.stdout`, then close descriptor 1 itself with `os.close(1)` or `os.dup2()`.
On both platforms, closing the descriptor can end stdout before the child
exits; a descendant that inherited the pipe keeps it open and can delay `EOF`
past the direct child's exit.

The streams may also need different framing, destinations, consumers, and
backpressure. Binary stdout and diagnostic stderr are a natural pair; each
keeps its own order, and no total order across the two is promised.

An advanced consumer that orchestrates reads, input, independent closure, and
process control is responsible for arranging progress on both live streams — or
for explicitly releasing an unused reader — before waiting for an event that
depends on the child's progress. The low-level example below does exactly that
with `asyncio.gather()` over the two readers:

<!-- tested-example: live-byte-independent-streams -->

```python
import asyncio
import sys

from cuprum import Program, ProgramCatalogue, StreamClosure, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="live-gather")
python = sh.make(Program(sys.executable), catalogue=catalogue)
CHILD = (
    "import sys\n"
    "sys.stderr.write('e' * 200_000)\n"
    "sys.stderr.flush()\n"
    "sys.stdout.write('done')\n"
    "sys.stdout.flush()\n"
)


async def gather_both() -> tuple[bytes, int]:
    async with asyncio.timeout(10):
        async with await python("-c", CHILD).start_bytes(
            max_buffered_bytes=1024
        ) as handle:

            async def read_all(reader):
                received = bytearray()
                async for chunk in reader:
                    received.extend(chunk.data)
                return bytes(received)

            # Both readers are serviced at once, so neither can block the child
            # while the other is being awaited.
            out, err = await asyncio.gather(
                read_all(handle.stdout),
                read_all(handle.stderr),
            )
            assert handle.stdout.closure is StreamClosure.EOF
            assert handle.stderr.closure is StreamClosure.EOF
            result = await handle.wait()
            assert result.stdout == out
            return out, len(err)


assert asyncio.run(gather_both()) == (b"done", 200_000)
```

This shape is correct, and `drain()` is its library-supported spelling: it adds
the ownership rule, the failure handling, and the closure reporting a
hand-rolled `gather()` does not. Reach for the readers directly when the
interaction needs one of the capabilities above, not merely to read both
streams concurrently.

An interactive exchange is where retaining the separate readers makes the
control flow clearer than the helper would. The child waits for a token on
stdin, and stdout is read only far enough to reach a prefix; stderr is closed
because this protocol does not use it:

<!-- tested-example: live-byte-interactive -->

```python
import asyncio
import sys

from cuprum import Program, ProgramCatalogue, StdinStream, StreamClosure, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="live-repl")
python = sh.make(Program(sys.executable), catalogue=catalogue)
# Binary I/O on purpose: text mode translates newlines on Windows, which would
# make the byte assertion below platform-dependent.
CHILD = (
    "import sys\n"
    "sys.stdout.buffer.write(b'ready>')\n"
    "sys.stdout.buffer.flush()\n"
    "line = sys.stdin.buffer.readline()\n"
    "sys.stdout.buffer.write(b'echo:' + line)\n"
    "sys.stdout.buffer.flush()\n"
)


async def interactive() -> bytes:
    released = asyncio.Event()

    async def produce():
        await released.wait()
        yield b"ping\n"

    async with asyncio.timeout(10):
        async with await python("-c", CHILD).start_bytes(
            stdin=StdinStream(produce())
        ) as handle:
            await handle.stderr.aclose()  # this protocol does not use stderr
            seen = bytearray()
            async for chunk in handle.stdout:
                seen.extend(chunk.data)
                if seen.endswith(b"ready>"):
                    break
            assert bytes(seen) == b"ready>"
            assert handle.result is None, "the child is still running at the barrier"
            released.set()
            async for chunk in handle.stdout:
                seen.extend(chunk.data)
            assert handle.stdout.closure is StreamClosure.EOF
            assert handle.stderr.closure is StreamClosure.READER_CLOSED
            result = await handle.wait()
            assert result.ok
            return bytes(seen)


assert asyncio.run(interactive()) == b"ready>echo:ping\n"
```

`aclose()` here is the deliberate release of an unused reader, which is how an
advanced consumer keeps the child's stdout flowing without pretending to read
stderr. When the protocol does use both streams but the caller still wants
manual control, arrange progress on both — as the `gather()` example does — or
hand them to `drain()` rather than leaving one unread.

#### Bound the teardown's wait for a live byte handle

Leaving the `async with` block stops the child, reaps it, and settles the run,
and by default the block waits for all three however long they take. On POSIX
the grace between `SIGTERM` and `SIGKILL` is bounded, but the reap that follows
is not: a child the kernel is holding in uninterruptible sleep receives
`SIGKILL` only when its kernel wait finishes, so the reaper waits that long
too. On Windows both stop operations use `TerminateProcess` rather than sending
`SIGTERM` and `SIGKILL`: the first stop is already forced, so `cancel_grace` is
a wait _after_ it rather than a delay before it, and the wait for the child to
be reaped is likewise unbounded.

A caller that owns one generation of a child at a time can bound its own part
of that wait with `ExecutionContext.teardown_timeout`. The bound covers the
caller that sets it only: a later `terminate()` or `kill()` on the same handle
queues behind the same stop lock and can stay blocked for as long as the
outstanding reap, so the bound does not make a handle's control operations
prompt while a child is in uninterruptible sleep. The example sets a ceiling
generous enough for a cooperative child, so the block settles exactly as it
would without the option:

<!-- tested-example: bounded-teardown -->

```python
import asyncio
import sys

from cuprum import ExecutionContext, Program, ProgramCatalogue, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="bounded-teardown")
python = sh.make(Program(sys.executable), catalogue=catalogue)


async def run_one_generation() -> None:
    """Start a child, then leave the block under a caller-facing ceiling."""
    context = ExecutionContext(cancel_grace=1.0, teardown_timeout=5.0)
    async with await python("-c", "import time; time.sleep(30)").start_bytes(
        context=context
    ) as handle:
        assert handle.result is None, "nothing settles while the block runs"
    # A cooperative child exits well inside the ceiling, so the block waited
    # for the reap and the outcome is already recorded. POSIX reports the
    # signal; Windows ends the child with a status of 1.
    expected = {1} if sys.platform == "win32" else {-15, -9}
    result = await handle.wait()
    assert result.exit_code in expected, result.exit_code


asyncio.run(run_one_generation())
```

The pathological case it exists for cannot be published as a runnable example,
because it needs a child the kernel holds in uninterruptible sleep:

- `uninterruptible-child`:
  a `D`-state child receives `SIGKILL` only when its kernel wait finishes, and
  no unprivileged test can put a child into that state, so the handoff is
  demonstrated by the gated child doubles in
  `cuprum/unittests/test_byte_teardown_bound.py` rather than here. The shape is
  the example above with a bound smaller than the reap: the block returns, the
  overrun appears as the `reap` event, and `wait()` reports the settlement when
  the child is finally reaped.

When the bound expires, three things happen rather than one. The caller
proceeds. The same stop, reap, and settlement keep running under a task Cuprum
retains, so the child is still reaped and no waiter is leaked. And the overrun
is reported, once, on the `teardown_error` observe event with
`operation="reap"`, alongside a `cuprum.lifecycle` log record naming the same
child and bound.

The trade is the one fact the caller no longer receives: a failure discovered
after the handoff is reported on those two channels rather than raised from the
block. That is why the option is opt-in. With the field left `None` — the
default — the block waits for the teardown and raises its failure exactly as
before, and `RunningCommand` (`start()`) ignores the field entirely.

The bound is the caller's alone. It does not shorten `cancel_grace`: if the
child is still unsettled when the grace expires, the `SIGKILL` is sent after it
however small the bound, and a child that does not act on that signal keeps
running. On POSIX those are `SIGTERM` then `SIGKILL`; on Windows both stop
operations use `TerminateProcess`, so the grace elapsing is what decides
escalation there too. It does not bound the child, and it does not replace
`wait(timeout=...)`, which bounds one caller's wait for the outcome. A
cancellation a caller absorbed while waiting still reaches it, so an enclosing
timeout or task group sees the request it made.

Two limitations are worth stating plainly. First, the bound is the caller's
only: `asyncio.run()` cancels every task still pending when it closes the loop
and then _waits_ for those cancellations, and a cancelled supervised task
re-enters its own shielded, unbounded wait, so **program shutdown can block
until the child is reaped**. A log record names an abandoned teardown only if
the task reaches completion, which a reap that never finishes does not. This
wait already exists on the default path — a caller that awaited teardown
indefinitely has the same exposure — and the bound does not remove it. A
program that must guarantee the reap should await the handle's `wait()` before
its loop ends.

Second, a later `terminate()` or `kill()` on the same handle queues behind the
stop lock, which the supervised stop still holds while it waits for that
unbounded reap, so a second control call can stay blocked even with a bound set.

A `StdinStream` producer that fails while the handle is merely held also
requests an immediate stop, so the child cannot stay blocked on input nobody
will send. Settlement then raises `StdinSourceError`, and the failure keeps its
precedence over a consumer failure. A child that closes its stdin early remains
a non-fatal observation.

`start_bytes()` accepts the same `StdinSource` as `run()`: a complete
`StdinInput` payload or a `StdinStream` producer. A streaming producer is
pulled one chunk at a time, so a consumer can observe an output prefix, release
a producer through an `asyncio.Event`, and only then send the token the child
is waiting for.

`wait(timeout=...)` bounds one caller's wait exactly as it does on
`RunningCommand`, and a `timeout` passed to `start_bytes()` is the default
deadline for every `wait()` on that handle. Expiry stops the child, reaps it,
records the outcome, and raises `TimeoutExpired` with the bytes captured
through teardown. That is the capture retained after the child was stopped, so
a child that writes from its `SIGTERM` handler can add bytes written after the
deadline.

Capture defaults on and is byte-exact, but a byte handle honours an explicit
`capture=False` or per-stream opt-out: the live readers are its primary
channel, and a protocol client may want to avoid retaining a full capture. Both
streams are still read through library-owned pipes, and a non-pipe target is
refused. A caller-supplied `on_line` observer is refused with `ValueError`,
because decoded text and byte-exact capture would give one stream two
contradictory contracts; registered observe hooks still receive decoded lines.
A redirected stdout or stderr target is refused for the same reason `start()`
refuses one. `terminate()`, `kill()`, `signal()`, `result`, and the
`async with` teardown are the same as on `RunningCommand`.

Containment has the documented limits. `ProcessGroupPolicy.OWN_GROUP` reaches a
descendant that stays in the child's group; a descendant that leaves the group
is outside the guarantee. On Windows, a timed-out live-byte run can stop the
direct child but cannot reap a descendant that inherited a pipe.

### Launch a detached command

Every other way of running a command keeps the child under Cuprum's care until
it exits. A detached launch is the deliberate exception, for a worker that must
keep running after the script that started it has finished. Both entry points
are new in 0.2.0-beta3.

`launch_detached()` is async; `launch_detached_sync()` is for synchronous
callers. Either starts a command whose lifetime leaves Cuprum's ownership. The
allowlist, executable binding, argument vector, environment, and working
directory are resolved exactly as for a managed run; then the child is placed
in its own POSIX session and process group, all three standard streams are
connected to `/dev/null`, and the call returns a `DetachedLaunch` receipt.

<!-- tested-example: detached-launch -->

```python
import os
import signal
import sys

from cuprum import Program, ProgramCatalogue, ScopeConfig, scoped, sh

python = Program(sys.executable)
catalogue = ProgramCatalogue.from_programs(python, name="detached")
build = sh.make(python, catalogue=catalogue)

with scoped(ScopeConfig(allowlist=frozenset({python}))):
    command = build("-c", "import time; time.sleep(60)")
    if os.name != "posix":
        try:
            command.launch_detached_sync()
        except ValueError as error:
            assert "POSIX process groups" in str(error)
        else:
            raise AssertionError("a detached launch must be refused without POSIX")
    else:
        receipt = command.launch_detached_sync()
        assert receipt.program == python
        assert receipt.executable == str(python)
        assert os.getsid(receipt.pid) == receipt.pid
        os.killpg(receipt.pid, signal.SIGKILL)
        os.waitpid(receipt.pid, 0)  # The caller reaps the worker it detached.
```

The receipt has three fields: `pid`, the worker's process identifier;
`program`, the catalogued program the command named; and `executable`, the file
that ran. On POSIX the worker leads a new session and process group, so
`os.getsid` and `os.getpgid` both report the receipt's PID.

A receipt means the worker's `exec` succeeded. It does not mean the worker is
ready, or even still running: a command that exits immediately after starting
still produces one. Readiness is the caller's contract with the worker.

From the receipt onward, stopping and reaping the worker belong to the caller.
Signal `receipt.pid`, or its group with `os.killpg`, which also reaches
descendants that stayed in the group; a descendant that calls `setsid()` or
`setpgid()` leaves it and survives the signal. A PID is meaningful only while
the process it names is alive and unreaped; once the worker has been reaped the
number may be reused, so confirm that a stored receipt still names the original
worker before signalling it. While the launcher lives, a worker that exits
stays a zombie until the launcher exits, because reaping it would be the
ownership the launch gave away. A long-lived process that detaches workers
should reap them itself.

Detachment is POSIX-only. A platform without POSIX process groups receives
`ValueError` before any child is created. A program outside the allowlist raises
`ForbiddenProgramError`, and an executable that cannot be started raises the
error `Popen` reports, such as `FileNotFoundError`; neither leaves a child
behind.

Cancellation follows the same boundary. A cancellation requested while the
launch is running is not silently swallowed: if it arrives after the worker
started but before the caller holds the receipt, Cuprum stops the worker and
re-raises the cancellation. The caller therefore ends up with either a receipt
or no child.

Dropping a `RunningCommand` or leaving its `async with` block never detaches
anything. Leaving the block settles the child and stops it; dropping the handle
runs no Cuprum settlement, so Cuprum does not stop that child either. No option
on `run()` or `start()` turns a managed run into a detached one. Only these
entry points transfer lifetime. Capture, echo, timeouts, and `process_group`
have no effect on a detached launch: it never captures, never streams, and
never supervises the child. Registered `before()`, `after()`, and `observe()`
hooks do not run, and no `ExecEvent` is emitted, so logging, metrics, and
tracing adapters see nothing for a detached launch. Pass an `ExecutionContext`
for its `env`, `env_mode`, and `cwd` when the worker needs an environment
overlay or a different working directory.

Survival of the launcher is not survival of the host. Job cleanup, container
shutdown, and external termination still end the worker.

### Capture policies

By default a run keeps all of a child's output in memory, as
[Capture and echo](#capture-and-echo) describes. This recipe and the four after
it are for commands whose output is too large for that.

Capture is configured per stream, and a stream's policy decides where its bytes
are kept. `capture=True` and `capture=False` are the shorthands for the
whole-run switch, and each stream can name its own policy with `capture_stdout`
and `capture_stderr`:

| Policy                            | What the run reports                                                                                                               |
| --------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------- |
| `True`                            | Complete text, held in the parent's memory. The default.                                                                           |
| `False`                           | Nothing: `None` for that stream, and no record.                                                                                    |
| `FullCapture()`                   | The same as `True`, stated explicitly.                                                                                             |
| `BoundedCapture(max_bytes=N)`     | The last `N` bytes, held in memory.                                                                                                |
| `HeadBoundedCapture(max_bytes=N)` | The first `N` bytes, held in memory.                                                                                               |
| `FileBackedCapture(...)`          | Text in memory until the threshold, then a named file retained on request by `keep_file=True`; failed removal can leave it behind. |

_Table 8: Capture policies and what each stream reports._

For `run()` and pipelines, a per-stream field left at `None` inherits
`capture`, and a per-stream value always wins for its own stream:
`capture=True, capture_stderr=False` captures stdout in full and nothing on
stderr. `SafeCmd.start()` is the handle-specific exception: it forces both
streams on, while retaining any explicit capture policy. Mixing `capture=` with
`capture_stdout=` is allowed and well defined, not an error. A value that is
neither a policy nor a `bool` is refused with `ValueError` before the child is
spawned.

A stdout or stderr target other than `pipe` is refused while that stream's
resolved capture policy or echo is enabled, because the parent has no pipe to
read. Redirection never disables capture or echo automatically. Set the matching
`capture_stdout`/`capture_stderr` field to `False` (or use `capture=False`
while leaving that field unset), and set the matching
`echo_stdout`/`echo_stderr` field to `False` (or use `echo=False` while leaving
that field unset). An explicit per-stream field still overrides its shorthand.

### Bounded capture

`BoundedCapture` keeps the tail of a stream in memory and reports what it
dropped. The bound counts **bytes, not characters**, so a multi-byte character
is never split _in text capture_; a text run's retained tail is always
decodable on its own. A byte-exact run (`run_bytes()`) asks for the child's own
bytes, so it is handed the exact byte tail instead: trimming it to a code-point
boundary would discard data the caller asked for, and that tail need not be
independently decodable.

<!-- tested-example: users-guide-bounded-capture -->

```python
import sys

from cuprum import BoundedCapture, Program, ProgramCatalogue, RunOutputOptions, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="bounded-capture")
command = sh.make(Program(sys.executable), catalogue=catalogue)(
    "-c", "import sys; sys.stdout.write('abcdefghij')"
)
options = RunOutputOptions(
    capture_stdout=BoundedCapture(max_bytes=4), capture_stderr=False
)
result = command.run_sync(output=options)
assert result.stdout == "ghij"

# The record says how much of the stream the result does not show.
(record,) = result.captures
assert record.stream == "stdout"
assert record.policy == "bounded"
assert record.total_bytes == 10
assert record.dropped_bytes == 6
assert record.truncated is True
```

A bound is a decision about what the _result_ keeps. It never shortens what a
pipeline stage hands to the stage after it, and it never shortens the mirrored
copy an echo sink receives; those read the child's own pipe.

A capture record reports retention, not whether the reader reached EOF. Require
a record for the stream and reject either `truncated` (the bound dropped bytes)
or `storage_failed` (the spill route failed). An empty retained text tail is
`""`. A missing or file-backed text payload is `None`.

A descendant can keep a pipe open after the direct child exits. If the capture
EOF grace expires, the retained prefix may pass both record checks. Observe the
run with `sh.observe()` and reject any `capture_eof_grace_expired` event. The
event identifies the run but does not identify which reader was pending, so the
example rejects the whole run. It uses a fresh event list for each isolated
command.

For a checksum or signature, use `run_bytes()` and validate its `stdout`
payload after checking the capture record. Decoded text is not byte-exact:
invalid UTF-8 bytes are replaced by the default decoder, even when the capture
record says that no bytes were dropped. Capture metadata proves byte retention,
while the text value may have changed during decoding.

The guard below proves those capture-condition fields only; it does not prove
that a spilled payload is still readable. A file-backed record can report
`storage == "file"` and no `storage_failed` while its owned file was removed
before the run returned unless `keep_file=True` was used, and a later read can
still fail with `OSError`. Check `storage`, `path`, and `owned` for a
file-backed policy and handle read failures; for the in-memory policy
demonstrated here, those two flags check retention only. The check is
deliberately fail-closed: a memory-backed capture whose spill failed at
creation sets `storage_failed` and is rejected even though its text is
complete, because the requested storage policy did not succeed.

<!-- tested-example: users-guide-fail-closed-capture -->

```python
import sys

from cuprum import BoundedCapture, Program, ProgramCatalogue, RunOutputOptions, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="fail-closed")
command = sh.make(Program(sys.executable), catalogue=catalogue)(
    "-c", "import sys; sys.stdout.write('abcdefghij')"
)
options = RunOutputOptions(
    capture_stdout=BoundedCapture(max_bytes=4), capture_stderr=False
)


def require_complete_stdout(records, events):
    """Reject expired drains and missing, truncated, or failed storage."""
    if any(event.phase == "capture_eof_grace_expired" for event in events):
        raise ValueError("capture reader did not reach EOF in time")
    record = {captured.stream: captured for captured in records}.get("stdout")
    if record is None:
        raise ValueError("stdout was not captured")
    if record.truncated:
        raise ValueError(f"stdout capture dropped {record.dropped_bytes} bytes")
    if record.storage_failed:
        raise ValueError("stdout capture storage policy failed")
    return record


# Fail closed: the bounded run is refused rather than acted on.
try:
    events = []
    with sh.observe(events.append):
        result = command.run_sync(output=options)
    require_complete_stdout(result.captures, events)
except ValueError as error:
    assert "dropped 6 bytes" in str(error), error
else:  # pragma: no cover - the bound must truncate this stream
    raise AssertionError("a truncated capture must be refused")

# The same guard accepts a complete capture.
events = []
with sh.observe(events.append):
    complete = command.run_sync(output=RunOutputOptions(capture_stderr=False))
record = require_complete_stdout(complete.captures, events)
assert record.truncated is False
assert record.storage_failed is False
assert complete.stdout == "abcdefghij"
```

Capture truncation is not the same thing as a live reader's closure. A bounded
capture discards bytes from the _result_ while the live reader still receives
them, so a truncated `CapturedStream` can accompany a live `EOF`; conversely, a
`TRUNCATED_BY_SETTLEMENT` reader can accompany a complete `FullCapture`,
because settlement discards from the live queue and not from capture. Check the
record for the result and the closure for the live observation, and never infer
one from the other. `dropped_bytes` and `truncated` describe what the policy
kept; `storage_failed` describes whether its spill route failed; `captures` is
empty when the run captured nothing at all.

Because the head of the stream is gone, a bounded _text_ capture can only be
trimmed back to a character boundary for encodings whose boundaries survive
that loss. UTF-8, the fixed-width UTF-16 and UTF-32 codecs, and single-byte
encodings such as Latin-1 or CP1252 all qualify. A multi-byte East Asian codec
— Shift-JIS, EUC-JP, GBK, Big5, and their relatives — does not: once the lead
byte is dropped, its trail byte is indistinguishable from a character of its
own. A run that pairs `BoundedCapture` with such an encoding is refused with
`ValueError` before the child is spawned, rather than returning text the child
never wrote. Use `FullCapture` or `FileBackedCapture` for those encodings, or
capture the stream as bytes, where nothing is decoded and no cut can be misread.

### Head-bounded capture

`BoundedCapture` keeps the _end_ of a stream. A caller who validates the
beginning — a version banner, a first-error line, the opening of a document —
needs the other end, and slicing the head off a fully captured stream would
defeat the memory bound. `HeadBoundedCapture` keeps the first `max_bytes` of
the stream, keeps reading the rest so the child is not held back by the _bound_
itself, and reports the exact dropped byte count on the same `CapturedStream`
record:

<!-- tested-example: users-guide-head-bounded-capture -->

```python
import sys

from cuprum import HeadBoundedCapture, Program, ProgramCatalogue, RunOutputOptions, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="head-bounded")
command = sh.make(Program(sys.executable), catalogue=catalogue)(
    "-c", "import sys; sys.stdout.write('abcdefghij')"
)
options = RunOutputOptions(
    capture_stdout=HeadBoundedCapture(max_bytes=4), capture_stderr=False
)
result = command.run_sync(output=options)
assert result.stdout == "abcd"

# The record says how much of the stream the result does not show.
(record,) = result.captures
assert record.stream == "stdout"
assert record.policy == "head_bounded"
assert record.total_bytes == 10
assert record.dropped_bytes == 6
assert record.truncated is True
```

Like the tail policy, a head bound is a byte count and a decision about what
the _result_ keeps: it never shortens the relay to a downstream stage or the
mirror an echo sink receives. A byte-exact run (`run_bytes()`) still applies
the bound — it keeps the first `max_bytes` exactly, without text-boundary
repair — so it is not the whole stream for a stream longer than the bound. The
bound itself never stops the run reading the stream, but it confers no
exemption from backpressure: if a consumer of the stream stalls — a line sink
that blocks, an echoed destination that cannot keep up — the drain waits on it
and the child's pipe can fill, exactly as it can with any capture policy. A
head always begins at the stream's first byte and is only ever cut at its
_end_, so its trailing edge is all a decoder has to repair. That repair works
for every prefix-monotonic text encoding, so unlike `BoundedCapture` a
`HeadBoundedCapture` admits the multi-byte East Asian codecs the tail policy
refuses; only codecs whose decoded text is not a prefix of the stream's — IDNA
and punycode, which decode whole labels, and the unicode-escape family, where a
cut escape changes meaning — are refused for a head-bounded text capture.

### File-backed capture

`FileBackedCapture` keeps the stream on the parent's heap until it passes
`spill_threshold_bytes`, then moves it to a file and appends there. Past the
threshold the parent's memory stops tracking the child's output, so a long or
noisy command no longer costs memory proportional to what it wrote:

<!-- tested-example: users-guide-file-backed-capture -->

```python
import sys
import tempfile

from cuprum import FileBackedCapture, Program, ProgramCatalogue, RunOutputOptions, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="file-backed")
command = sh.make(Program(sys.executable), catalogue=catalogue)(
    "-c", "import sys; sys.stdout.write('z' * 4096)"
)
with tempfile.TemporaryDirectory() as directory:
    options = RunOutputOptions(
        capture_stdout=FileBackedCapture(spill_threshold_bytes=64, directory=directory),
        capture_stderr=False,
    )
    result = command.run_sync(output=options)
    (record,) = result.captures
    assert record.storage == "file"
    # Text mode reports the spill as a file rather than reading it back, so
    # the result carries no text for a stream the parent did not retain.
    assert result.stdout is None
    assert record.path is not None
    # The run removes its own file before returning; the record is a statement
    # that the spill happened, not a promise the file is still there.
    assert not record.path.exists()
```

In byte mode (`run_bytes()`) a spilled capture is read back, because a caller
who asked for the child's own bytes cannot be handed anything less. That read
is O(stream size), so byte mode does not carry the bounded-memory guarantee
that text mode does.

`directory` defaults to the system temporary directory, and the file's name is a
`NamedTemporaryFile` name. Pass `keep_file=True` to keep it: the file then
survives the run, `record.owned` is `False`, and removing it is the caller's
job. Without it, `record.owned` is `True` and the run removes the file before
returning the result — on the success path, on a non-zero exit, on a timeout,
and on cancellation alike. In text mode the spilled text is then discarded, and
only the record's byte count and path metadata remain; byte mode has already
read the bytes back into the result, as above. A failed removal is absorbed
silently and leaves the file behind, as described under the failure policy
below. One cancellation is the exception: if the run stops before the initial
spill's prefix is written, the file has not become the caller's yet and cleanup
removes it even under `keep_file=True`.

Spill I/O runs off the event loop but is shielded, so a write already handed to
a worker is never abandoned mid-flight. The operational cost is that a stalled
spill filesystem — a hung NFS mount, a frozen FUSE filesystem — stalls the run
with it: the child's deadline may terminate the process, but the run cannot
settle until the blocked write returns. Put `directory` on a local, responsive
filesystem when the timeout and cancellation guarantees matter.

A failure on any of the spill file's routes — create, append, read back in byte
mode, or remove at the end of the run — is absorbed rather than raised: a
failure of the storage is not a failure of the command that produced it. When
the run otherwise returns, the caller still receives a result and the three
retention failures set `storage_failed=True` on the record. Read that flag
together with `storage`, because the pair distinguishes the cases:

- The file could not be created. The stream never left memory, so `storage`
  stays `"memory"`, `path` is `None`, and the capture is _complete_ — the
  caller has the whole stream and only lost the spill.
- An append failed after the spill began. `storage` is `"file"` and `path`
  names the file; no further writes are accepted, but the bytes accepted before
  the failure are offered in a final flush. If that flush and byte-mode
  read-back succeed, the returned payload includes those bytes. If the flush
  also fails, the earlier append-failure event remains authoritative, and
  buffered bytes are not guaranteed in the payload. `storage_failed=True` is
  what tells the difference between a short capture and an incomplete one.
- Byte-mode read-back failed. `storage` is `"file"` but no text or bytes are
  reported, because the bytes could not be recovered. The file follows the
  policy rather than the failure: it is kept when `keep_file=True`, which lets
  the caller retry the read at `record.path`. Under the default, cleanup
  removes the file before the run returns unless removal fails, in which case
  it remains at `record.path` and a retry can succeed.

A failed removal sets nothing: it is housekeeping, and cleanup runs on the way
out of every run, including one already carrying the caller's own timeout or
cancellation. An error about a temporary file must not replace either, so that
route absorbs its own failure silently: it sets no flag and emits no
`CaptureEvent`, and the surviving file is the only trace. A storage failure
never turns a timeout or cancellation into an ordinary result; it is absorbed
so the run's own outcome stands.

### Reading a stream's capture metadata

Every captured stream contributes one `CapturedStream` to `result.captures`, in
stdout-then-stderr order, and a stream that was not captured contributes none.
The record is how a caller learns that a result is a tail rather than the whole
stream, or that the payload is a file rather than text:

| Field            | Meaning                                                      |
| ---------------- | ------------------------------------------------------------ |
| `stream`         | `"stdout"` or `"stderr"`.                                    |
| `policy`         | `"full"`, `"bounded"`, `"head_bounded"`, or `"file_backed"`. |
| `total_bytes`    | What the drain received, not what was kept.                  |
| `dropped_bytes`  | What the bound discarded. `0` for the others.                |
| `storage`        | `"memory"` or `"file"`.                                      |
| `path`           | The spill file, when the storage is a file.                  |
| `owned`          | Whether this run still must remove that file.                |
| `storage_failed` | Whether the spill failed, as above.                          |
| `truncated`      | Derived: `dropped_bytes > 0`.                                |

_Table 9: Fields of a captured stream record._

For a kept spill, `record.read_text()` reads the path synchronously and may
block. A memory-backed record raises `ValueError`; a missing or unreadable path
raises `OSError`. Unknown encodings or error handlers raise `LookupError`, and
strict decoding can raise `UnicodeError`. Callers that need to avoid blocking
can offload the read to a worker thread.

`truncated` is derived rather than stored, so it cannot disagree with the count
beside it. Spill transitions and storage failures are also published as
`CaptureEvent`s; see [Observe production runs](#observe-production-runs).

On a pipeline, `PipelineResult.captures` reports the final stage alone: an
interior stage relays its stdout to the next stage rather than capturing it, so
those bytes have no record anywhere. An interior stage's stderr, when that
stage captures it, is recorded on that stage's own `stages[i].captures`; a
stage that captured neither stream has an empty `captures`.

### Preserve the exit status through a closed pipe

`BrokenPipePolicy` governs cuprum's own echo writes while a run is in progress.
A command-line tool has a second, later opportunity to lose its status: CPython
flushes `sys.stdout` and `sys.stderr` after every `atexit` callback has run, so
a reader that has gone away by then makes that final flush fail, and the
interpreter reports status 120 in place of the status the application asked for.
[When an echo destination fails](#when-an-echo-destination-fails) cannot help
here, because the run is already over.

`cuprum.install_exit_status_guard()`, new in 0.2.0-beta3, closes that gap. Call
it once at the entry point of a command-line tool, before the tool writes any
output. The example runs a small tool twice, closing its stdout before it exits
each time, and compares the status each run reports. It uses `subprocess`
directly because it needs to close the reading end of the tool's pipe by hand:

<!-- tested-example: exit-status-guard -->

```python
import os
import subprocess
import sys

# A stand-in command-line tool: it buffers a report, waits until its reader has
# gone away, and then asks to exit with status 3.
TOOL = """
import sys
import cuprum

if sys.argv[1] == "guarded":
    cuprum.install_exit_status_guard()
print("report")
sys.stdin.readline()
sys.exit(3)
"""


def exit_status(mode: str) -> int:
    tool = subprocess.Popen(
        [sys.executable, "-c", TOOL, mode],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    assert tool.stdin is not None and tool.stdout is not None
    tool.stdout.close()  # The reader leaves, as `tool | head -0` would.
    tool.stdin.write(b"\n")
    tool.stdin.close()
    return tool.wait()


if os.name == "posix":
    assert exit_status("unguarded") == 120, "CPython reports the failed flush"
    assert exit_status("guarded") == 3, "the guard preserves the requested status"
```

Without the guard the tool's requested status is lost; with it, the caller sees
the `3` the tool asked for. The rest of this section states exactly what the
guard repairs and what it leaves alone.

#### What the guard does at shutdown

`cuprum.install_exit_status_guard()` arms a process-level guard. It registers
one `atexit` callback; the callback flushes each of `sys.stdout` and
`sys.stderr`, and when — and only when — a flush raises `BrokenPipeError` it
points that stream's descriptor at the null device, so the interpreter's own
final flush succeeds harmlessly. A dead stream that yields no usable descriptor
— because it has no callable `fileno()`, raises from it, or reports a value the
redirection rejects — is replaced by a sink that discards writes. When the
descriptor is redirected successfully the stream object keeps its identity, so
later writes and `fileno()` calls still address the same stream; if the null
device cannot be opened or duplicated, the stream is replaced by the same sink
instead. A stream that is `None`, healthy, or deliberately closed (which raises
`ValueError` rather than `BrokenPipeError`) is left untouched, and the callback
never raises. A flush that fails for any other reason — including that
deliberate close — is reported, best effort, on `sys.stderr` and the stream is
left alone, so a defect other than a closed reader is not silently masked.

The guard is opt-in and per process, and calling it more than once is harmless.
Importing `cuprum` does not install it. `atexit` runs handlers in reverse
registration order, so the guard protects only output still buffered when its
callback runs. A handler registered after the guard runs before it and must
handle its own `BrokenPipeError` if it flushes a closed stream. A handler
registered before the guard runs after it, so a later write it makes through
`sys.stdout` or `sys.stderr` meets the repaired stream: after a descriptor
redirection that handler can still use the same descriptor, which now names the
null device, and its write is discarded; after a stream replacement the module
attribute names the discarding sink.

Whether that helps a handler that captured the stream depends on the repair
that ran. A captured reference to a redirected stream is safe, because the
repair changed the descriptor behind the object both references name. A
captured reference to a replaced stream object is not: the replacement rebinds
`sys.stdout` or `sys.stderr`, so the handler's own reference still writes
through the old object and still fails. The guard repairs only the current
standard streams; it does not touch any other stream object or file that writes
to the same closed destination. Install the guard at the entry point rather
than in a library, since only the entry point chooses the process's exit status.

The guard does not repair writes that fail while the application runs. Those
remain the province of `BrokenPipePolicy` and of the application itself; in
particular, a write to an unbuffered stream fails at the write itself, before
any shutdown callback runs, and needs write-time handling. The guard's
protection begins at finalization, when it repairs the descriptor behind the
current `sys.stdout` and `sys.stderr`. It observes CPython's finalization
order, and `os._exit` skips finalization, so neither a different interpreter
nor an immediate exit is protected.

The guard preserves the exit status on POSIX only. On Windows it installs
without error but has no effect on the outcome: a write to a pipe whose reader
has gone fails there with `OSError: [Errno 22] Invalid argument` rather than
`BrokenPipeError`, so the guard does not recognize the closed pipe. It reports
`cuprum exit-status guard: could not inspect stdout` on stderr, and the
interpreter still exits with status `120`. This was observed on CPython 3.12,
3.13, and 3.14 on a Windows Server 2022 runner, with the same tool as the
example above; the behavioural scenarios are skipped on Windows for that reason.

### Restrict a block of code to specific programs

A scope narrows which catalogued programs may run inside a `with` block.
Running anything else raises `ForbiddenProgramError`, a `PermissionError`
subclass, before a process starts. Inside a restricted scope,
`current_context().is_allowed()` checks a program without running it. It tests
membership of the allowlist, so in the default, unrestricted context, whose
allowlist is empty, it returns `False` for a program that would still run. A
`scoped(catalogue=...)` block narrows the allowlist to the catalogue's programs
_and_ supplies that catalogue to `sh.make()`; a
`scoped(ScopeConfig(allowlist=...))` block narrows only the allowlist and
leaves the active catalogue alone. See
[Two enforcement points](#two-enforcement-points).

Each entry derives its policy from the context active at that moment. A scope
manager constructed before a restriction therefore still intersects with that
restriction when entered. Managers may be reused sequentially, nested, or in
different async tasks; every entry derives fresh policy and must exit in
last-in, first-out order in the context where it was entered. An out-of-order
or foreign-context exit raises `RuntimeError` without changing the active
context. Use `allow()` when code needs to widen an active allowlist explicitly.

<!-- tested-example: restricted-scope -->

```python
import sys

from cuprum import (
    ForbiddenProgramError,
    Program,
    ProgramCatalogue,
    ScopeConfig,
    current_context,
    scoped,
    sh,
)

PYTHON = Program(sys.executable)
OTHER = Program("some-other-tool")
catalogue = ProgramCatalogue.from_programs(PYTHON, OTHER, name="policy")
python = sh.make(PYTHON, catalogue=catalogue)

with scoped(ScopeConfig(allowlist=frozenset([OTHER]))):
    assert not current_context().is_allowed(PYTHON)
    try:
        python("-c", "pass").run_sync()
    except ForbiddenProgramError:
        pass
    else:
        raise AssertionError("the scope should forbid the interpreter")
```

### Bind a catalogued program to a specific executable

A `Program` is the catalogue's name for a program, and by default it is also
the string that the operating system executes. It is often convenient for those
to differ: a build may need a pinned absolute path, a virtual-environment
executable, or a controlled replacement during a test. `bind_executable()`
supplies the second without changing the first.

Inside the scope, the logical program runs the bound executable while the
allowlist, project metadata, and telemetry go on carrying the logical name. The
binding is a scope, so nested scopes override only the program they name, and
nothing leaks to a sibling scope, thread, or task. A
[prepared line stream](#stream-lines-as-they-arrive) is bound by the scope that
pulls its first event, not the one that built it. `CommandResult.resolved_path`
reports what actually ran and is `None` when nothing was bound.

A binding never widens the allowlist. Binding an unlisted program and running
it still raises `ForbiddenProgramError`, and the resolver is not called.

The second argument is either a path or a resolver. A path may be a `str` or any
`os.PathLike`, so a `Path`, a `PurePosixPath`, or a `PureWindowsPath` all bind
the same way and are stored normalized. A resolver is a zero-argument callable
returning the executable string; it is stored unchanged and called once per
execution, at spawn time. Any other value — an `int` where a path was meant,
say — is rejected with `TypeError` naming the type supplied, rather than being
stored as a resolver that only fails much later, at spawn time, against a
resolver the caller never supplied.

A binding selects its executable in one of two namespaces, and the spelling the
caller writes chooses which. An **explicit path** — anything with a directory
component, such as `./tool` or `bin/tool`, or an absolute path — names a file
that is executed directly and is **never** looked up on `PATH`. A **bare name**
like `tool` is an intentional platform lookup, and with no execution directory
it may be found on `PATH`.

The distinction is preserved through validation and normalization. A relative
`"./tool"` keeps its `./`; only redundant separators and `.` segments are
collapsed. So `executable_path("./tool", allow_relative=True)` returns
`"./tool"`, and it still means an explicit path when it is reused to build
another binding. Rejected as a _directory spelling_, rather than collapsed to a
searchable bare name, are `"."`, `"./"` and a trailing separator such as
`"tool/"`, because running a directory or searching for `tool` is not what the
caller meant.

Which directory an explicit relative path is anchored at depends on the
execution. When `ExecutionContext.cwd` is set, the path is anchored there once
and `resolved_path` reports the anchored file. When no directory is supplied,
the explicit path is passed through with its separator intact, so the child
resolves it against the directory it inherits and never on `PATH`. The bound
directory is also the one the event reports, so `ExecEvent.cwd` (and its
`cuprum_cwd` and `cuprum.cwd` projections) carries the directory the caller
configured, normalized as a `Path`, not an anchored form.

Placing a file named `tool` in the working directory and a _different_ one on
`PATH` is the arrangement the semantics above protect against. The example
below binds `./tool` and checks that the working-directory file is the one that
ran, that its absolute path is reported, and that changing `PATH` does not
change the selection:

<!-- tested-example: executable-binding-explicit-path -->

```python
import os
import stat
import tempfile
from pathlib import Path

from cuprum import (
    ExecutionContext,
    Program,
    ProgramCatalogue,
    RunOutputOptions,
    ScopeConfig,
    bind_executable,
    scoped,
    sh,
)

SCRIPT = "#!/bin/sh\nprintf '%s\\n' \"$0\"\n"


def _write_tool(directory: Path) -> Path:
    """Create an executable named *tool* that prints its own path."""
    tool = directory / "tool"
    tool.write_text(SCRIPT, encoding="utf-8")
    tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    return tool


TOOL = Program("tool")
catalogue = ProgramCatalogue.from_programs(TOOL, name="explicit-path")

with tempfile.TemporaryDirectory() as scratch:
    workdir = Path(scratch, "work")
    pathdir = Path(scratch, "path")
    workdir.mkdir()
    pathdir.mkdir()
    local = _write_tool(workdir)
    # A same-named decoy earlier on PATH would win if "./tool" became a lookup.
    _write_tool(pathdir)

    context = ExecutionContext(
        cwd=str(workdir),
        env={"PATH": os.pathsep.join([str(pathdir), os.environ["PATH"]])},
    )
    with (
        scoped(ScopeConfig(allowlist=frozenset([TOOL]))),
        bind_executable(TOOL, "./tool", allow_relative=True),
    ):
        result = sh.make(TOOL, catalogue=catalogue)().run_sync(
            output=RunOutputOptions(capture=True, echo=False),
            context=context,
        )

    assert result.resolved_path == str(local), "the explicit path was anchored"
    assert (result.stdout or "").strip() == str(local), "the local file ran"
```

An intentional bare name stays a lookup, and an explicit `cwd` anchors a bare
name under it rather than leaving it to `PATH`:

<!-- tested-example: executable-binding-bare-name -->

```python
from cuprum import Program
from cuprum.executable_binding import executable_binding

TOOL = Program("tool")

absolute = executable_binding(TOOL, "/opt/tools/tool")
assert absolute.path == "/opt/tools/tool", "an absolute path is stored as written"

bare = executable_binding(TOOL, "tool", allow_relative=True)
assert bare.path == "tool", "a bare name stays a name, for the platform to find"

explicit = executable_binding(TOOL, "./tool", allow_relative=True)
assert explicit.path == "./tool", "an explicit path keeps its directory marker"
```

Prefer an absolute binding when the same file must run regardless of where the
execution starts.

A resolver must return a `str`. Returning anything else is rejected, because
`None` is reserved to mean "no binding"; a resolver returning it silently runs
the catalogued name instead of the executable the caller selected.

Which exception reports that rejection depends on the boundary. Calling
`resolve_binding(binding, cwd=...)` from `cuprum.executable_binding` directly
raises `TypeError` naming the type the resolver returned. Running a command or
pipeline that reaches the same resolver raises `ExecutableResolutionError`
instead, with that `TypeError` chained as `__cause__`. At the execution
boundary, whatever a resolver raises or returns wrongly is reported as
`ExecutableResolutionError`, which names the logical program and chains the
resolver's own exception as its `__cause__`. Import it from `cuprum`, beside
`UnknownProgramError` and `ForbiddenProgramError`; `cuprum.sh` re-exports it
too, and its definition site, `cuprum.executable_binding`, remains importable.
It subclasses `RuntimeError`, so `except FileNotFoundError` around the call no
longer catches a resolver that failed to find its virtual environment, and
`except TypeError` does not catch a resolver that returned the wrong type.

<!-- tested-example: executable-bindings -->

```python
import sys

from cuprum import Program, ProgramCatalogue, ScopeConfig, bind_executable, scoped, sh

PYTHON = Program("python")
OTHER = Program("some-other-tool")
catalogue = ProgramCatalogue.from_programs(PYTHON, OTHER, name="bindings")
python = sh.make(PYTHON, catalogue=catalogue)

with (
    scoped(ScopeConfig(allowlist=frozenset([PYTHON]))),
    bind_executable(PYTHON, sys.executable),
):
    result = python("-c", "import sys; sys.stdout.write(sys.executable)").run_sync()
    assert result.program == PYTHON, "the logical identity is preserved"
    assert result.resolved_path == sys.executable, "the bound path was executed"
    assert (result.stdout or "").strip() == sys.executable, "the child agrees"
```

Path validation is advisory, not a guarantee, and it is also purely syntactic.
Construction rejects an empty path, a relative path unless
`allow_relative=True`, a path containing NUL or `..` segments, and a directory
spelling such as `"."` or `"tool/"`, raising `InvalidExecutableBindingError`,
which names the program, quotes the path, and carries a classified `reason`; its
`path` keeps the exact original spelling. The exception is a `ValueError`, and
it is importable from `cuprum`, from `cuprum.executable_binding`, and from
`cuprum.executable_paths`, all the same object. Construction never consults the
filesystem, so a binding may be registered before the file it names exists; the
file is only required when a command actually executes. The file may still be
replaced between the advisory check and the `exec`. Keeping the bound path
unwritable to the executing user, and read-only where binaries must not change,
is the operator's responsibility; see
[§5.1.2 of the design document](cuprum-design.md#512-executable-bindings).

Which failure a caller sees depends on _when_ it happens, and the timing is
part of the contract:

- **Registration** — `bind_executable(...)` and `executable_binding(...)`
  validate the spelling immediately and raise `InvalidExecutableBindingError`
  for a bad one. A misspelt binding therefore fails where it is written, not
  when a command later runs.
- **Execution, resolution** — a lazy resolver runs once per execution at spawn
  time; whatever it raises, or a non-`str` result, is reported as
  `ExecutableResolutionError` naming the logical program and chaining the
  original exception as `__cause__`.
- **Execution, launch** — an explicit target that is absent, is a directory, or
  is not executable fails through the operating system's own launch error
  (`FileNotFoundError` or `PermissionError`), with no fallback to the
  catalogued name or to a same-named executable elsewhere.

Binding selection happens at execution, not at build: a command built before a
scope is entered still picks up the binding when it runs inside that scope, and
a nested scope overrides and then restores the outer binding. Catching the
registration failure before starting a cooperating child stops a failed binding
from stranding a consumer that waits for a process that never began:

<!-- tested-example: executable-binding-registration-timing -->

```python
from cuprum import InvalidExecutableBindingError, Program, bind_executable

TOOL = Program("tool")
started: list[str] = []

try:
    with bind_executable(TOOL, "bin/tool"):
        started.append("publisher")  # never reached: no allow_relative
except InvalidExecutableBindingError:
    started.append("refused")

assert started == ["refused"], "a refused binding must not start a publisher"
```

A path-like object may already have discarded its spelling — `Path("./tool")`
typically exposes `"tool"` through `os.fspath`. Cuprum cannot recover a marker
the object dropped, so such a value is an intentional bare name at this
boundary. Pass `"./tool"` as a `str` (or an absolute path) to request
local-path intent explicitly, and because normalizing an input twice cannot
restore a lost directory marker, do so at the point the value is created.

Separator handling is host-native rather than a blanket replacement. On POSIX a
backslash is an ordinary filename character, so a spelling that uses only
backslashes and has no drive-letter prefix — including a backslash UNC such as
`\\server\share` — is a single bare name on this host, exactly as the
filesystem would treat it. It is then anchored against the working directory
rather than handed to `PATH`, so it fails closed. A forward-slash UNC
(`//server/share/tool`), a drive-letter spelling, and a POSIX absolute path are
all explicit paths and never become lookups.

A program can also fail to reach the point of starting a child for two reasons
that have nothing to do with a binding: the catalogue does not list it, or the
active scope forbids it. All three refusals are importable from `cuprum`, so an
adapter that classifies _why a command never ran_ needs one import line rather
than one per module.

<!-- tested-example: preparation-refusals -->

```python
from cuprum import (
    ExecutableResolutionError,
    ForbiddenProgramError,
    Program,
    ProgramCatalogue,
    ScopeConfig,
    UnknownProgramError,
    bind_executable,
    scoped,
    sh,
)

PYTHON = Program("python")
ABSENT = Program("not-in-this-catalogue")
catalogue = ProgramCatalogue.from_programs(PYTHON, name="preparation-refusals")
PREPARATION_REFUSALS = (
    UnknownProgramError,
    ForbiddenProgramError,
    ExecutableResolutionError,
)


def missing_toolchain() -> str:
    msg = "no toolchain is selected"
    raise FileNotFoundError(msg)


def refusal(build) -> str:
    """Run what *build* returns and name the preparation refusal it hits."""
    try:
        build().run_sync()
    except PREPARATION_REFUSALS as exc:
        return type(exc).__name__
    return "none"


assert refusal(lambda: sh.make(ABSENT, catalogue=catalogue)()) == (
    "UnknownProgramError"
), "a catalogue miss is caught by the same handler"

with scoped(ScopeConfig(allowlist=frozenset([ABSENT]))):
    assert refusal(lambda: sh.make(PYTHON, catalogue=catalogue)()) == (
        "ForbiddenProgramError"
    ), "so is a scope refusal"

with (
    scoped(ScopeConfig(allowlist=frozenset([PYTHON]))),
    bind_executable(PYTHON, missing_toolchain),
):
    assert refusal(lambda: sh.make(PYTHON, catalogue=catalogue)()) == (
        "ExecutableResolutionError"
    ), "and so is a resolver that fails"
```

### Choose how a child environment is composed

`EnvMode.OVERLAY` is the default environment policy. It resolves values against
the live `os.environ` when a subprocess is spawned, rather than against an
import-time or scope-entry snapshot. Variables added after a scope starts (the
common `monkeypatch.setenv` case under pytest) remain visible to its children.

`EnvMode.OVERLAY` and `EnvMode.INHERIT` compose identically: each keeps the
mode selected by an outer scope while layering its values over the inherited
overlay. `EnvMode.REPLACE` alone creates a boundary: it starts from an empty
environment, applies only its mapping, and discards every outer overlay. Use the
`UNSET` singleton as a value to remove a variable from a composed child
environment.

"Empty" describes what the child _inherits_, not what it ends up with: no
variable from the live `os.environ` and no outer overlay reaches it, and the
mapping passed with the context is then applied. An empty mapping therefore
does not guarantee an empty child environment, because the child can add
variables itself before its own code runs. A platform interpreter is the case
that matters: on glibc, CPython's legacy-locale coercion (PEP 538) _may_ set
`LC_CTYPE` to a UTF-8 locale such as `C.UTF-8` before running a program, so a
Python child started under `REPLACE` can report a variable no overlay supplied.
The coercion is conditional: it needs an available target locale, and an
`LC_ALL=C` in the mapping, or `PYTHONCOERCECLOCALE=0`, prevents it. `UNSET`
cannot remove it: the variable does not exist at spawn time, so there is
nothing to unset. `PYTHONCOERCECLOCALE=0` stops that locale addition and
nothing else — other child code can still export `PWD`, `SHLVL`, or anything of
its own. Read the child's environment when it must contain only what was
supplied, rather than assuming it equals the mapping.

<!-- tested-example: env-modes -->

```python
import os
import sys

from cuprum import Program, ProgramCatalogue, sh
from cuprum.context import EnvMode, UNSET, env

catalogue = ProgramCatalogue.from_programs(sys.executable, name="env-modes")
python = sh.make(Program(sys.executable), catalogue=catalogue)
show = "-c", "import os; print(os.getenv('CUPRUM_DEMO'), os.getenv('CUPRUM_KEEP'))"

# Save the original value, so the example leaves os.environ as it found it.
missing = object()
saved = os.environ.get("CUPRUM_KEEP", missing)
os.environ["CUPRUM_KEEP"] = "kept"
try:
    with env({"CUPRUM_DEMO": "overlaid"}, CUPRUM_DEMO="won"):
        assert python(*show).run_sync().stdout == "won kept\n"
    with env({"CUPRUM_DEMO": UNSET, "CUPRUM_KEEP": UNSET}):
        assert python(*show).run_sync().stdout == "None None\n"
    with env({"CUPRUM_DEMO": "only"}, mode=EnvMode.REPLACE):
        assert python(*show).run_sync().stdout == "only None\n"
finally:
    if saved is missing:
        del os.environ["CUPRUM_KEEP"]
    else:
        os.environ["CUPRUM_KEEP"] = saved
```

<!-- tested-example: replace-locale-coercion -->

```python
import os
import sys

from cuprum import ExecutionContext, Program, ProgramCatalogue, sh
from cuprum.context import EnvMode, UNSET

catalogue = ProgramCatalogue.from_programs(sys.executable, name="replace-env")
python = sh.make(Program(sys.executable), catalogue=catalogue)
show = "-c", "import os; print(' '.join(sorted(os.environ)))"
missing = object()
saved = os.environ.get("CUPRUM_PARENT_ONLY", missing)
os.environ["CUPRUM_PARENT_ONLY"] = "leaked"


def child_keys(*overlay_maps: dict[str, str]) -> list[str]:
    overlay = {key: value for mapping in overlay_maps for key, value in mapping.items()}
    context = ExecutionContext(env=overlay, env_mode=EnvMode.REPLACE)
    return python(*show).run_sync(context=context).stdout.split()


supplied = {"CUPRUM_CHILD": "1"}
try:
    # REPLACE keeps the parent's variables out and the supplied mapping in.
    keys = child_keys(supplied)
    assert "CUPRUM_PARENT_ONLY" not in keys, "REPLACE keeps the parent out"
    assert "CUPRUM_CHILD" in keys, "REPLACE keeps the supplied mapping"

    # With the interpreter's locale coercion disabled, no locale variable
    # appears.
    assert "LC_CTYPE" not in child_keys(supplied, {"PYTHONCOERCECLOCALE": "0"}), (
        "a coercion-free interpreter adds no locale variable"
    )

    # Where the interpreter did coerce, the variable it added is outside the
    # mapping, so an UNSET for it has nothing to remove.
    if "LC_CTYPE" in keys:
        assert "LC_CTYPE" in child_keys(supplied, {"LC_CTYPE": UNSET}), (
            "UNSET cannot remove a variable that does not exist at spawn time"
        )
finally:
    if saved is missing:
        del os.environ["CUPRUM_PARENT_ONLY"]
    else:
        os.environ["CUPRUM_PARENT_ONLY"] = saved
```

The last case shows a replacement policy discarding the inherited
`CUPRUM_KEEP`. Cuprum never mutates `os.environ`; the examples set a variable
to demonstrate inheritance and restore it afterwards, including when an
assertion fails.

Precedence, from lowest to highest, is:

1. The current process's `os.environ`, read at spawn time.
2. Ambient scoped overlays, with inner values winning. A nested `REPLACE`
   discards every outer overlay and the live parent environment.
3. The per-call `ExecutionContext.env` mapping. Its values win overall; a
   per-call `REPLACE` also discards the ambient policy.

`env()` accepts both positional mappings and keyword arguments, mirroring
`dict(...)`, including `UNSET` values. The function returns an
`EnvRegistration` handle which can be used as a context manager or detached
manually. `ExecutionContext.cwd` remains a per-call setting, independent of
`env_mode`. On POSIX, executable lookup uses the child environment's `PATH` and
the supplied `cwd`; a replacement policy that omits `PATH` can therefore make a
bare executable name fail to resolve. Prefer an absolute program path when
using a deliberately minimal replacement environment.

### Run code around every command

`before(hook)` receives each command before it starts, and `after(hook)`
receives the command and its `CommandResult` once it finishes. Before hooks run
in registration order and after hooks in reverse order, so an outer scope's
setup runs first and its cleanup last. `logging_hook()` pairs the two to write
start and exit records through the standard `logging` module.

<!-- tested-example: before-and-after-hooks -->

```python
import logging
import sys

from cuprum import Program, ProgramCatalogue, after, before, logging_hook, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="hooks")
python = sh.make(Program(sys.executable), catalogue=catalogue)
seen = []


def note_start(cmd):
    seen.append(("before", cmd.argv[-1]))


def note_finish(cmd, result):
    seen.append(("after", result.exit_code))


logger = logging.getLogger("myapp.commands")
with before(note_start), after(note_finish), logging_hook(logger=logger):
    python("-c", "pass").run_sync()
assert seen == [("before", "pass"), ("after", 0)]
```

An exception from a before or after hook propagates to the caller, so keep
hooks that must never affect a run defensive. The start record that
`logging_hook()` writes includes the argument vector; its exit record holds
output lengths, never the output itself. To keep a secret out of that start
record, see [Keep secrets out of telemetry](#keep-secrets-out-of-telemetry).

### Log, measure, and trace runs

The adapters in `cuprum.adapters` turn lifecycle events into structured log
records, metrics, and trace spans. Each is an observe hook, so register it with
`sh.observe()`. `InMemoryMetrics` and `InMemoryTracer` are reference backends;
production code implements the `MetricsCollector` protocol, or the `Tracer` and
`Span` protocols, over its telemetry library.

<!-- tested-example: telemetry-adapters -->

```python
import logging
import sys

from cuprum import Program, ProgramCatalogue, sh
from cuprum.adapters.logging_adapter import structured_logging_hook
from cuprum.adapters.metrics_adapter import InMemoryMetrics, MetricsHook
from cuprum.adapters.tracing_adapter import InMemoryTracer, TracingHook

catalogue = ProgramCatalogue.from_programs(sys.executable, name="telemetry")
python = sh.make(Program(sys.executable), catalogue=catalogue)
metrics = InMemoryMetrics()
tracer = InMemoryTracer()
logger = logging.getLogger("myapp.telemetry")

with (
    sh.observe(structured_logging_hook(logger=logger)),
    sh.observe(MetricsHook(metrics)),
    sh.observe(TracingHook(tracer)),
):
    python("-c", "print('traced')").run_sync()

assert metrics.counters["cuprum_executions_total"] == 1
assert [span.name for span in tracer.spans] and tracer.spans[0].ended
```

The structured log record carries the execution's effective environment policy
as `cuprum_env_mode` (`inherit`, `overlay`, or `replace`), alongside the other
correlation fields. The value is projected from the typed `ExecEvent.env_mode`
field, which only Cuprum sets, so no caller input can forge it. The tag of the
same name is reserved for the same reason: a caller-supplied `env_mode` tag is
stripped when the observation tags are built, and a replacement run's trusted
value is grafted in its place.

It also carries the run's capture mode as `cuprum_capture_mode` (`text` or
`bytes`), projected from the typed `ExecEvent.capture_mode` field under the
same trust rule. The mode names how the run reports its captures, never their
contents, so the extra holds no output, argument vector, or other unbounded
value. Without it a byte-exact run and a text run of the same command are
identical in every record and counter, and a timeout or teardown failure cannot
be attributed to the mode that hit it.

#### Keep secrets out of telemetry

The adapters export what a run looked like, and that can include secrets:
structured logging and tracing record the full argument vector, and events can
carry environment values, output lines, notes, and tag values. Passing a secret
in a file, rather than as an argument or environment value, keeps it out of
these records. Where that is not possible, a `RedactionPolicy` from
`cuprum.redaction` masks the text it is told about before it is exported:

<!-- tested-example: telemetry-redaction -->

```python
import logging
import re
import sys

from cuprum import Program, ProgramCatalogue, sh
from cuprum.adapters.logging_adapter import structured_logging_hook
from cuprum.adapters.tracing_adapter import InMemoryTracer, tracing_hook
from cuprum.redaction import RedactionPolicy, redacting_hook

catalogue = ProgramCatalogue.from_programs(sys.executable, name="redaction")
python = sh.make(Program(sys.executable), catalogue=catalogue)
policy = RedactionPolicy(
    literals=("token-value",),
    patterns=(re.compile(r"session-[0-9]+"),),
)
tracer = InMemoryTracer()
exports = []
logger = logging.getLogger("myapp.telemetry")
with (
    sh.observe(structured_logging_hook(logger=logger, redaction=policy)),
    sh.observe(tracing_hook(tracer, redaction=policy)),
    sh.observe(redacting_hook(exports.append, policy)),
):
    result = python(
        "-c", "import sys; print(sys.argv[1])", "token-value session-314"
    ).run_sync()

assert result.stdout == "token-value session-314\n"
assert exports and tracer.spans
assert "token-value" not in repr(exports) + repr(tracer.spans)
assert "session-314" not in repr(exports) + repr(tracer.spans)
```

How a policy behaves:

- **It masks only what it is given.** Rules are literal strings
  (`literals=`) and compiled regular expressions (`patterns=`); the policy does
  not guess at secrets. Each match becomes the mask, `[REDACTED]` by default,
  or the `mask=` text. Overlapping matches become a single mask.
- **It is opt-in at each destination.** Pass `redaction=policy` to
  `structured_logging_hook()`, `tracing_hook()` or `TracingHook`,
  `logging_hook()`, and `GitHubActionsSink`, and wrap any other observer as
  `redacting_hook(observer, policy)`. A destination without a policy exports
  text unchanged, so configure every destination that leaves the process.
- **It changes exports, not the run.** The command's arguments and
  environment, the captured result, and events seen by other observers are
  untouched.
- **It covers free text.** Argument items, environment values, output lines,
  notes, and top-level string tag values are redacted. The program name,
  project, paths, tag keys, and numeric and enum fields are not.
- **It fails closed.** If a rule fails, `RedactionError` is raised and nothing
  is exported in raw form. Like any observe-hook failure, it fails the run.

Metrics need no policy: their labels never carry arguments, environment values,
output, or tags. [Metrics adapter](#metrics-adapter) and
[Tracing adapter](#tracing-adapter) list every metric and span attribute.

### Other observation channels

`sh.observe()` reports each execution's lifecycle. A few narrower facts travel
on channels of their own, so that a dashboard can count them without parsing
logs and without every lifecycle hook having to understand them. Each channel
is registered the same way: call its `observe_*` function with a hook, and use
the returned registration as a context manager or call its `detach()` method.
Registrations are context-local, like the policy registrations in
[Apply a policy](#apply-a-policy).

| Channel               | Register with                    | Reports                                                                                                                                                                 | Ready-made metrics hook                                             |
| --------------------- | -------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------- |
| Execution lifecycle   | `sh.observe(hook)`               | An `ExecEvent` per phase; see [Structured execution events](#structured-execution-events)                                                                               | `MetricsHook` in `cuprum.adapters.metrics_adapter`                  |
| Control operations    | `observe_control(hook)`          | A `ControlEvent` per `signal()`, `terminate()`, or `kill()` on a `RunningCommand`                                                                                       | `control_metrics_hook` in `cuprum.adapters.control_metrics`         |
| Capture outcomes      | `observe_capture(hook)`          | A `CaptureEvent` when a bound discards bytes or a spill file moves or fails; see [Bounded capture](#bounded-capture)                                                    | Not applicable                                                      |
| Echo fallbacks        | `observe_echo(hook)`             | An `EchoEvent` when echo truncates a line, a sink fails, or bounded delivery drops or abandons output                                                                   | `EchoMetricsHook` in `cuprum.adapters.echo_metrics`                 |
| Line-stream lifecycle | `observe_line_stream(hook)`      | A `LineStreamEvent` as a `SafeCmd.lines()` stream spawns, saturates, tears down, or ends                                                                                | `line_stream_metrics_hook` in `cuprum.adapters.line_stream_metrics` |
| Stream operations     | `observe_stream_operation(hook)` | A `StreamOperationEvent` per completed drain, transfer, or native-hop settle; see [Aggregate Python stream-operation events](#aggregate-python-stream-operation-events) | `stream_operation_metrics_hook` in `cuprum.adapters.stream_metrics` |
| Rust-pump routing     | `observe_pump(hook)`             | A `PumpEvent` per routing decision; see [Counting pump routing decisions](#counting-pump-routing-decisions)                                                             | `PumpMetricsHook` in `cuprum.adapters.pump_metrics`                 |
| Rust-pump hop spans   | `observe_pump_span(tracer)`      | A span per native hop; see [Rust-pump executor-hop spans](#rust-pump-executor-hop-spans)                                                                                | Not applicable                                                      |

_Table 10: Observation channels and their metrics adapters._

Echo and stream-operation hooks are synchronous and should return `None`.
Cuprum closes a returned native coroutine without awaiting it; it does not
await, cancel, or close other awaitables or objects. Other non-`None` returns
retain their existing warning behaviour. An ordinary `Exception` raised while
closing a coroutine is logged at `WARNING` and absorbed, so later hooks still
receive the event. The warning actions are `echo_observer_disposal_failed` and
`stream_operation_observer_disposal_failed`. `SystemExit`, `KeyboardInterrupt`,
and `asyncio.CancelledError` raised during closure propagate unchanged.

`EchoMetricsHook` counts bounded-delivery drops, sink write or flush failures,
and undelivered groups in `cuprum_echo_delivery_events_total`, labelled only by
the output stream and closed event category. It also adds dropped and
undelivered source bytes to `cuprum_echo_delivery_bytes_total` with the same
labels. The adapter never uses sink metadata or output content as a metric
label.

The `observe_*` functions are importable from `cuprum`, with one exception:
`observe_stream_operation` lives in `cuprum.stream_observation` only. For
example, a supervisor can record how each stop request went:

<!-- tested-example: control-observation -->

```python
import asyncio
import sys

from cuprum import ExecutionContext, Program, ProgramCatalogue, observe_control, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="control")
python = sh.make(Program(sys.executable), catalogue=catalogue)
command = python("-c", "import time; time.sleep(30)")
events = []


async def stop_a_child() -> None:
    async with await command.start(
        context=ExecutionContext(cancel_grace=0.2),
    ) as handle:
        await handle.terminate()


with observe_control(events.append):
    asyncio.run(stop_a_child())
assert [(event.operation, event.outcome) for event in events] == [
    ("terminate", "delivered"),
]
```

An outcome of `escalated` means the child ignored `SIGTERM` and had to be
killed; `refused_exited` and `refused_unsupported` mirror the two `signal()`
refusals described under
[Hold a running child](#hold-a-running-child-and-decide-when-to-stop-it).

Only `sh.observe()` hooks can fail a run. Every other channel is fail-open: a
hook that raises an ordinary exception is logged with its traceback, and the
operation it was observing carries on. The record is a `WARNING`, except on the
line-stream and hop-span channels, which log it at `ERROR`. Their events carry
only bounded values — no output, argument vectors, or exception text — so the
metrics hooks can label series without unbounded cardinality.

### Present output in GitHub Actions

On GitHub Actions, Cuprum can frame a run's echoed output in a collapsible log
group and turn a failed run into an `::error::` annotation. Both are
presentation only: capture, exit codes, and the returned result are unchanged.
The framing activates only when the parent process runs on GitHub Actions
(`GITHUB_ACTIONS` is `true`); elsewhere, a run behaves as if it were absent.

#### Group and annotate flags

The `group` and `annotate_failure` flags on `RunOutputOptions` are the
shorthand for the common case. They build a `GitHubActionsSink` and store it as
the options' sink, so shared options can carry them safely:

<!-- tested-example: group-and-annotate-flags -->

```python
import dataclasses
import io
import sys

from cuprum import Program, ProgramCatalogue, RunOutputOptions, sh
from cuprum.sinks import GitHubActionsSink

catalogue = ProgramCatalogue.from_programs(sys.executable, name="ci-flags")
python = sh.make(Program(sys.executable), catalogue=catalogue)

shared = RunOutputOptions(echo=True, group=True, annotate_failure=True)
assert isinstance(shared.sink, GitHubActionsSink)
result = python("-c", "print('building')").run_sync(output=shared)
assert result.ok and result.stdout == "building\n"

# An explicit sink wins, so shared flagged options never displace it.
explicit = GitHubActionsSink(io.StringIO(), force=True)
assert dataclasses.replace(shared, sink=explicit).sink is explicit

try:
    RunOutputOptions(group="yes")
except ValueError:
    pass
else:
    raise AssertionError("a non-bool flag should be rejected")
```

The flags are independent, and both default to `False`:

- `group=True` frames the run in a `::group::` / `::endgroup::` pair and
  protects echoed output with a stop-commands lease, so child output cannot
  inject workflow commands. A single command's group title defaults to its
  bounded run label, `"<project>: <program>"`; a pipeline receives one group
  titled `pipeline` for the whole run.
- `annotate_failure=True` writes one `::error::` annotation when the run ends
  in a non-zero exit, a timeout, or an error. On its own it frames no group and
  takes no lease: echoed output keeps its usual destinations, and child output
  keeps its usual ability to emit workflow commands.

Workflow commands go to the parent's stderr. An explicit `sink=` takes
precedence and makes both flags no-ops, which is what makes the flags safe in
shared options. Pass the sink on a new `RunOutputOptions` object or through
`dataclasses.replace(shared, sink=...)`; `run()` has no separate `sink`
argument. When `dataclasses.replace` changes a flag on flag-built options, the
sink is rebuilt to match, while an explicitly supplied sink is left alone.

The flags carry no `force` and are validated: anything but a `bool` raises
`ValueError`. Overlapping grouped runs that write to the same destination
object share one stop-commands lease: the first session opens a single group
and later sessions join it without writing, so child output stays shielded
until the last of them closes. Failure annotations raised while the lease is
active are published after it is released, in close order. Hand every
overlapping run the same destination object — the parent's stderr is one object
— rather than separate wrappers over the same stream, which are not recognized
as the same destination. Ungrouped runs and other writers on that stream are
not coordinated with the lease.
[ADR-013](adrs/adr-0013-opt-in-github-actions-presentation-sink.md) records why
the flags construct the sink rather than teach the execution layer workflow
commands.

#### Configure the sink directly

Use `GitHubActionsSink` from `cuprum.sinks` for anything the flags do not
cover: a custom `title`, another `destination`, `force=True` to reproduce the
framing locally, `emit_group=False` / `emit_annotation=False` to switch off
either half of the frame, or `redaction=policy` to mask group and annotation
titles (see [Keep secrets out of telemetry](#keep-secrets-out-of-telemetry)).
The flags have no redaction setting, and redaction never alters the mirrored
child output. The default single-command title is the bounded run label
`"<project>: <program>"`; an explicit `title` takes precedence over
`argv_title=True`. Pipelines continue to use `pipeline` by default.

The group header is written before the child starts, regardless of `echo` or
`capture`. A buffered custom text stream receives each framing block already
flushed, so child output cannot overtake the group opening, lease release, or
annotation; Cuprum still never closes a caller-owned stream. `argv_title=True`
writes the full program and every argument to the job log, joined with plain
spaces, without shell quoting. Arguments may contain secrets, so enable this
only when that disclosure is intentional. A caller-provided `title`, project
name and program name also enter workflow logs. Workflow-command escaping
protects the command syntax; it does not redact values. See the
[structured logging argv warning](#keep-secrets-out-of-telemetry) for the same
disclosure concern in telemetry records.

<!-- tested-example: github-actions-sink -->

```python
import io
import sys

from cuprum import Program, ProgramCatalogue, RunOutputOptions, sh
from cuprum.sinks import GitHubActionsSink

catalogue = ProgramCatalogue.from_programs(sys.executable, name="ci")
python = sh.make(Program(sys.executable), catalogue=catalogue)
workflow_log = io.StringIO()
sink = GitHubActionsSink(workflow_log, title="Build", force=True)
result = python("-c", "print('building')").run_sync(
    output=RunOutputOptions(echo=True, sink=sink),
)
assert result.ok and result.stdout == "building\n"
assert workflow_log.getvalue().startswith("::group::Build")
```

To use command arguments as a group title, opt in explicitly:

<!-- tested-example: github-actions-argv-title -->

```python
import io
import sys

from cuprum import Program, ProgramCatalogue, RunOutputOptions, sh
from cuprum.sinks import GitHubActionsSink

catalogue = ProgramCatalogue.from_programs(sys.executable, name="ci-argv")
python = sh.make(Program(sys.executable), catalogue=catalogue)
workflow_log = io.StringIO()
sink = GitHubActionsSink(workflow_log, argv_title=True, force=True)
command = python("-c", "print('building')", "--target", "release")
result = command.run_sync(output=RunOutputOptions(echo=False, sink=sink))
assert result.ok
assert workflow_log.getvalue().splitlines()[0] == (
    f"::group::{' '.join(command.argv_with_program)}"
)
```

That title includes every argument, including credentials if they are present.
Caller-provided titles and the project and program names in the default label
also enter workflow logs. Escaping does not redact them; configure
`redaction=policy` or use safe values. Structured logging and tracing have the
same argv disclosure risk; see
[Keep secrets out of telemetry](#keep-secrets-out-of-telemetry).

#### Keep blocking writes off the run loop

Sink writes and flushes are synchronous by default. A slow destination can
therefore delay stream reads, timeouts, and cancellation. Select
`BoundedDelivery` to move echoed output writes and flushes to a shared worker
for the run:

<!-- tested-example: bounded-delivery-sink -->

```python
import io
import sys

from cuprum import (
    BoundedDelivery,
    Program,
    ProgramCatalogue,
    RunOutputOptions,
    sh,
)
from cuprum.sinks import GitHubActionsSink

catalogue = ProgramCatalogue.from_programs(sys.executable, name="bounded-delivery")
python = sh.make(Program(sys.executable), catalogue=catalogue)
workflow_log = io.StringIO()
sink = GitHubActionsSink(workflow_log, title="Build", force=True)

result = python("-c", "print('building')").run_sync(
    output=RunOutputOptions(
        echo=True,
        sink=sink,
        delivery=BoundedDelivery(
            max_queued_bytes=256 * 1024,
            drain_grace_s=0.5,
        ),
    ),
)
assert result.ok and result.stdout == "building\n"
assert workflow_log.getvalue().startswith("::group::Build")
```

When `delivery` is omitted, the current synchronous behaviour is unchanged. The
queue drops and reports a chunk that cannot fit as `DROPPED`; capture and the
command's exit status are unaffected. A worker `write` or `flush` exception
disables further delivery and is reported as `DELIVERY_ERROR`, with the
affected stream identified and no exception text included. The stdout and
stderr chunks from a command or pipeline share one FIFO in the order the run
loop enqueues them. Any queued output discarded after a worker failure is also
reported as `UNDELIVERED`.

The opening frame is the exception. A session writes and flushes its group
opening before the child starts, on the task that opens the run, so it is
already written when the session is returned. Bounded delivery does not move
that write to its worker: the run cannot start until the frame has reached the
destination. A destination whose reader has stalled therefore delays the start
of the run even with bounded delivery; the worker covers the output written
after the child starts.

The same guarantees apply to `SafeCmd.lines()`: delivery setup is deferred
until iteration begins, and its worker closes before the final result is
published or during stream cleanup. A stream refused by the consuming scope
closes the worker it prepared before the denial propagates, so a denial cannot
leave the delivery thread parked.

At shutdown, Cuprum lets the worker drain for 0.25 seconds by default. Set
`drain_grace_s` to a finite, non-negative number to choose another bound. If a
write is still blocked when that grace expires, Cuprum abandons the worker as a
daemon thread and reports queued and in-flight bytes as `UNDELIVERED`. Python
cannot forcibly stop a running worker thread, so it may remain alive until the
destination returns. The run does not close caller-owned destinations; keep a
destination valid if an abandoned write might later return.

When a presentation sink is active, its closing frame is serialized behind the
delivery worker's last active write and its close runs off the execution loop.
The run waits only for the configured delivery grace. If a destination write
never returns, the closing frame may remain unfinished rather than race that
write; any background finalizer remains a daemon thread. If that finalizer
still has queued GitHub Actions failure annotations when the interpreter exits,
those annotations are lost; the lease release and group close share the same
bounded-delivery policy.

#### Diagnose a shielded destination

Lease records use the `cuprum.sinks.github_actions` logger. Debug records name
each transition (`open`, `join`, `release`, `contend`, `queue`, `defer`,
`abandon`, and `retire`) with the holder count, the pending annotation count,
and the destination's type; `contend` marks a close that found the destination
lock held. A failure logs one warning naming the boundary (`open`, `release`,
`annotate`, or `acquire_lock`), the exception type, the holder count, the
queued annotations dropped, and the destination type. The records exclude the
stop token, annotation titles, and frame bodies.

A failed opening or release can leave the step shielded. If an opening failed
after its stop command reached the runner, or a release failed before its
resume line did, later Cuprum frames are not interpreted, and the adapter does
not retry on the same lease. Scan the affected step's section of the job log
from its start: each step begins with command processing enabled, so an earlier
step's stopped state does not carry over. The first `::stop-commands::<token>`
in that step is interpreted and activates that token, and every command line
after it is inert until a line whose command matches that token,
case-insensitively, resumes interpretation (`::ABCD::` resumes the token
`AbCd`). If the scan reaches the end while stopped, the step is shielded. Later
stop commands are inert while stopped, so the last stop command in the step is
not evidence that it resumed. If the log masks the token, for example as
`::***::`, the comparison cannot establish whether the runner resumed; treat
the step's state as unknown rather than concluding either way. Start a new step
or job to regain workflow-command processing, because the runner's stop state
lasts for the step.

## Operational reference

These contracts support diagnosis and integration after the first run. They
retain the exact event and configuration names used by telemetry. Nothing here
is needed to run commands: this part is written to be searched and consulted,
not read through. It covers three areas:

- **Deadlines and teardown:**
  - [Timeouts](#timeouts), including
    [where a timeout comes from](#where-a-timeout-comes-from).
  - [Process groups](#reclaim-a-descendant-with-process-group-ownership),
    including [the choice between descendant reclamation and the
    terminal](#choose-between-descendant-reclamation-and-the-terminal).
  - The [cleanup](#cleanup-diagnostics), [timeout](#timeout-diagnostics), and
    [startup reclaim](#startup-reclaim-diagnostics) diagnostics.
- **Events and adapters:**
  [Structured execution events](#structured-execution-events), the
  [Metrics adapter](#metrics-adapter), the [Tracing adapter](#tracing-adapter),
  and [Byte-exact runs in telemetry](#byte-exact-runs-in-telemetry).
- **The optional native backend:**
  - [Choosing a stream backend](#choosing-a-stream-backend)
  - [Checking the native extension](#checking-the-native-extension)
  - [Why a hop fell back to Python](#why-a-hop-fell-back-to-python)
  - [Counting pump routing decisions](#counting-pump-routing-decisions)
  - [Build prerequisites for native extensions](#build-prerequisites-for-native-extensions)
  - [Troubleshooting the native extension](#troubleshooting-the-native-extension)

### Timeouts

Use the `timeout` parameter on `run()` / `run_sync()` to enforce a wall-clock
limit in seconds. Timeouts are opt-in; when left as `None` no limit is
enforced. When a timeout expires, Cuprum terminates the subprocess, waits for
`cancel_grace`, forcibly kills it if needed (`SIGKILL` on POSIX,
`TerminateProcess` on Windows), and raises `TimeoutExpired` (mirroring
`subprocess.TimeoutExpired`).

What reached the exception depends on each stream's capture policy, exactly as
it would on a completed result; a bounded policy may also have discarded part
of what the child wrote. `TimeoutExpired.output` and `.stderr` are
`str | bytes | None`: text in text mode, the child's bytes in byte-exact mode,
and `None` when the stream was not captured or a `FileBackedCapture` spilled it
to a file that mode did not read back. A text-mode spill therefore reports
`None`, while a byte-mode spill reports the bytes unless the read-back failed.
A stream captured in memory that produced nothing before the deadline reports
the empty value, `""` or `b""`, never `None`.

A pipeline reports `stderr` differently. It joins the captured stderr of the
stages that had already settled, in stage order, and the stage that was stopped
by the deadline contributes whatever its drain had returned: in a measured
case, a stopped second stage's stderr was absent while the first stage's was
present. A captured pipeline `stderr` is the empty value for the pipeline's
mode — `""` in text mode, `b""` in byte-exact mode — when no stage left any
payload, and `None` only when that stream was not captured.

Once the process has died, Cuprum gives its readers a brief, fixed window to
observe end of file (EOF). A reader that is still waiting when the window
closes is cancelled, but keeps whatever it had already read. This happens when
a grandchild process inherited the pipe and holds it open; the window is fixed
because teardown must never wait on a pipe that may never close.

A timeout also covers reading the child's streams, not only waiting for it to
exit. A child that has exited still counts against the deadline if something
else keeps the run's pipes open — a descendant that inherited them, which is
the same situation
[process-group ownership](#reclaim-a-descendant-with-process-group-ownership)
addresses. Under `OWN_GROUP` the timeout expires as normal, settling the
process group rather than merely giving up on the readers, so a descendant that
stayed in the group is reclaimed and the run reports `TimeoutExpired` just as
it would have if the child itself had overrun. Under `INHERIT` only the direct
child is signalled: the run still reports `TimeoutExpired` when the deadline
passes, but a descendant that holds the pipes can outlive the run, and only the
fixed end-of-file window bounds how long the readers wait for it.

This holds for all three ways of running a command: `run()` / `run_sync()`,
`lines()`, and `Pipeline.run()`. In every case, the deadline is a single budget
for the whole run. Whatever the wait for the child leaves unused is what the
collection that follows gets, so a run whose child exited promptly still ends
at the configured deadline if its readers cannot finish.

A pipeline starts that budget when output collection begins, so the time spent
spawning its stages is not deducted from it. The deadline is therefore measured
from slightly later than the moment `Pipeline.run()` was called, while a direct
run or `lines()` measures it from before the child was spawned.

A run can exceed the deadline by the cleanup allowances and nothing else:

- `ExecutionContext.cancel_grace` (0.5 s by default) — the wait after asking a
  process to terminate before it is killed.
- The 0.25 s end-of-file window above, once per capturing run whose readers
  have not already finished.
- Up to 1.25 s to settle a stdin writer, for a run given `stdin` data: the
  0.5 s pipe close, two 0.25 s producer-finalization windows, and one 0.25 s
  scheduling grace.

Any run with `ProcessGroupPolicy.OWN_GROUP` — a command, `lines()`, or a
pipeline — adds a bounded settlement wait of up to one second after it forcibly
kills the group because a descendant adopted by an init process can take that
long to disappear. Without a timeout configured (`timeout=None`), there is no
run deadline for any of these bounds to be measured against and no expiry to
report. A direct run's post-exit wait for its stdin writer is still bounded, by
the shared settle window rather than by a deadline, because an unbounded wait
there would hang on a descendant that inherited the run's stdin and never reads
it; every other route behaves as it did before.

With `lines()`, a caller that stops consuming is the thing that can keep a run
open: the line queue is bounded, so a lagging consumer parks the reader, and
the run is still inside its deadline while that happens. That backpressure
counts against the deadline like any other post-exit delay. When the deadline
does expire, lines already yielded to the caller are not withdrawn — a
delivered line stays delivered, and the `TimeoutExpired` reports whatever else
had been captured.

#### Where a timeout comes from

Cuprum uses the first of these that is set:

1. An explicit `timeout` argument on `run()` / `run_sync()` / `lines()`.
2. `ExecutionContext.timeout`.
3. A `ScopeConfig(timeout=...)` default from the enclosing `scoped()` block.

For `lines()` the third term is the scope in force when the _first event is
pulled_, not the scope the stream was built in. An explicit timeout — including
`0`, which expires immediately — still wins, then `ExecutionContext.timeout`;
leaving the argument as `None` falls through to the consuming scope rather than
disabling timeouts. Only a stream that _inherits_ its deadline is bounded by
the consuming scope: an explicit timeout, such as `lines(timeout=60)` iterated
under `ScopeConfig(timeout=1)`, still wins and may exceed that scope's deadline.

`ScopeConfig(timeout=...)` and `CuprumContext(timeout=...)` validate their
timeouts when constructed. Values must be finite and non-negative; `None` means
no timeout, and numeric values are stored as `float`. Negative values, `NaN`,
and positive or negative infinity raise `ValueError`, as does a value too large
to convert to `float`.

A scope-level default applies to every command run inside it. The expired
command's partial output is still available on the exception:

<!-- tested-example: scope-timeout -->

```python
import sys

from cuprum import Program, ProgramCatalogue, ScopeConfig, TimeoutExpired, scoped, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="timeouts")
python = sh.make(Program(sys.executable), catalogue=catalogue)
command = python("-c", "import time; print('started', flush=True); time.sleep(30)")

with scoped(ScopeConfig(timeout=1.0)):
    try:
        command.run_sync()
    except TimeoutExpired as exc:
        assert exc.timeout == 1.0
        # A slow start can expire before the child prints anything.
        assert exc.output in {"", "started\n"}
    else:
        raise AssertionError("the scope timeout should have expired")
```

#### Non-positive timeouts

A `timeout` of `0` or a negative value is treated as an already-elapsed
deadline, so the command expires immediately, without waiting for the process
to exit on its own. Cuprum terminates the running process (or every pipeline
stage), waits for it to exit — honouring `cancel_grace` and force-killing it if
needed — drains the stream consumers, and then raises `TimeoutExpired`.

#### Pipeline timeouts

A pipeline enforces its deadline once for the whole run; partial output follows
the same capture rules as a successful run. Expiry is reported per stage: each
stage gets a `timeout` event, a `cuprum.timeout` record with its `pid`, and one
`cuprum_timeouts_total` increment. The fields and `timeout_mode` values match
the single-command case.

The deadline covers collecting each stage's output as well as waiting for the
stages to exit. A pipeline takes no `stdin`, so the stdin-writer settlement
allowance does not apply to it, but the same end-of-file window does: a stage
that exits while a descendant keeps its stderr or the final stage's stdout open
does not extend the run indefinitely. On expiry, stages are terminated first —
including an owned group whose leader has already exited — so readers can still
capture what their stage wrote before they are settled. Output captured that
way is preserved on the `TimeoutExpired`, and, for
`ProcessGroupPolicy.OWN_GROUP`, a descendant still in the owned group is
reclaimed exactly as it is for a single command. Reclamation reaches the group,
not the family tree: a descendant that has left the group is beyond it, as the
bounded guarantee below explains.

#### Reclaim a descendant with process-group ownership

When a command whose deadline expires has spawned descendants of its own,
terminating the direct child does not terminate them. Cuprum then gives the run
a brief window to observe end of file, cancels whatever is still waiting when
it closes, and raises `TimeoutExpired` — correct, but the work the timeout was
meant to stop continues in the background, holding the pipe open.

`ExecutionContext.process_group` addresses that. It defaults to
`ProcessGroupPolicy.INHERIT`, which tears down the direct child only; set it to
`ProcessGroupPolicy.OWN_GROUP` to have the child lead a new session and process
group, so teardown can signal the whole group and every descendant still in it:

<!-- tested-example: process-group-ownership -->

```python
import sys

from cuprum import ExecutionContext, ProcessGroupPolicy, Program, ProgramCatalogue, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="process-group")
command = sh.make(Program(sys.executable), catalogue=catalogue)(
    "-c", "import os, sys; print(os.getpgrp() == os.getpid())"
)
owned = ExecutionContext(process_group=ProcessGroupPolicy.OWN_GROUP)
assert owned.process_group is ProcessGroupPolicy.OWN_GROUP
assert command.run_sync(context=owned).stdout == "True\n"
assert ExecutionContext().process_group is ProcessGroupPolicy.INHERIT
```

That last assertion is the compatibility promise: a context that says nothing
about the policy keeps the child in the caller's group, so no existing run is
affected. Only a caller that names `OWN_GROUP` gets a new group.

Under `OWN_GROUP` the child's process-group identifier equals its PID, because
the spawn made it a session and process-group leader. Teardown addresses that
group, never the caller's. The identifier is reserved only while the group has
a member, so the kernel may recycle it once the last member is reaped. Teardown
probes the group before signalling and treats an absent name as conclusive, but
a live answer cannot prove the group is this run's: reuse before the probe, and
between the probe and the signal, remain possible. Those windows are the
residual recorded in [ADR-021](adrs/adr-0021-process-group-ownership.md); an
unrelated process group is therefore not signalled in the ordinary case, but
the guarantee is bounded rather than absolute. The two-phase grace is unchanged:
`SIGTERM`, wait for `cancel_grace`, then `SIGKILL` on the same group. A
descendant that ignores `SIGTERM` and keeps a pipe open is therefore reached by
the escalation, and the run settles instead of waiting out the EOF window.

For an owning run, settlement is decided by the group rather than by the direct
child. A run whose child has already exited — even one already reaped — is
still torn down, and the group is signalled again, for as long as the group
holds a member. That is what reaches a descendant the child left behind before
teardown began: the child's exit alone settles nothing while its group outlives
it. Under `INHERIT`, a completed direct child settles the run and no group
signal is involved at all.

The teardown is the same when the caller, rather than a configured `timeout`,
ends the run. Cancelling an async run — most often by wrapping it in
`asyncio.wait_for` or `asyncio.timeout` — signals the owned group in the same
two phases before the cancellation is re-raised, so a process tree the child
started stops with it. This is the role `start_new_session=True` plays for a
handwritten `subprocess` call, with the group teardown supplied:

<!-- tested-example: process-group-cancellation -->

```python
import asyncio
import os
import sys

from cuprum import ExecutionContext, ProcessGroupPolicy, Program, ProgramCatalogue, sh

python = Program(sys.executable)
catalogue = ProgramCatalogue.from_programs(python, name="cancelled-tree")
# The child starts a descendant that inherits its output pipes, then waits on it.
tree = sh.make(python, catalogue=catalogue)(
    "-c",
    "import subprocess, sys; "
    "subprocess.run([sys.executable, '-c', 'import time; time.sleep(60)'])",
)


async def run_with_deadline() -> bool:
    owned = ExecutionContext(
        process_group=ProcessGroupPolicy.OWN_GROUP, cancel_grace=0.2
    )
    try:
        await asyncio.wait_for(tree.run(context=owned), timeout=0.5)
    except TimeoutError:
        return True
    return False


if os.name == "posix":
    assert asyncio.run(run_with_deadline())
```

The call returns once the teardown has finished or has stopped waiting, not
once the group is known to be empty. A signal the kernel refuses, or a forcibly
killed group that still holds a member when the bounded settlement wait
expires, ends the teardown with something left behind; the
[cleanup diagnostics](#cleanup-diagnostics) record each such outcome. The call
therefore outlasts the caller's deadline: by `cancel_grace` when a member
ignores `SIGTERM`, by up to one second more while a forcibly killed group
disappears, and by whatever reaping the direct child and releasing the run's
other resources takes. Those are separate allowances, not one total deadline.

A cancelled run under `INHERIT` returns just as promptly, because a reader
still waiting on a pipe is cancelled rather than awaited to end of file; the
descendant is not signalled, though, and goes on running with the pipe it
inherited.

The guarantee is bounded, and the bound is a property of the kernel rather than
of this option: a descendant that calls `setsid()` or `setpgid()` leaves the
group deliberately, and no non-privileged mechanism can contain it. Ancestors
and siblings are outside the group for the same reason. Containment of
processes that actively escape needs a supervisor, a cgroup, or a container; a
command runner cannot promise it.

`OWN_GROUP` raises `ValueError` at spawn on Windows, where POSIX process groups
do not exist. The nearest equivalent, a Job Object, cannot be assigned
atomically with process creation, so containment there could begin only after
the child had a chance to spawn a descendant. Cuprum refuses rather than
accepting the option and delivering no containment. `INHERIT` works everywhere
and remains the default on every platform.

**Do not signal a process group the run does not lead.** Under `INHERIT` the
child stays in the caller's group, and the documented limitation applies in the
other direction too: signalling that group reaches the caller's own process and
its siblings. Ownership is what makes the group signal safe, which is why it is
not the default.

#### Choose between descendant reclamation and the terminal

Ownership and session leadership are the same switch, and in this release there
is no way to have one without the other. `OWN_GROUP` is implemented by passing
`start_new_session=True` to the spawn, so the child leads a new POSIX session
as well as a new process group; `INHERIT` does neither. A caller that needs the
caller's session preserved — as `subprocess.run` leaves it — therefore cannot
also ask Cuprum to reclaim descendants. Table 11 gives the two outcomes, and
the choice is made once per run, before the child starts. Its `INHERIT` column
inherits the caller's position rather than granting one: a caller with no
controlling terminal, or outside the terminal's foreground process group,
passes that state on unchanged.

| Behaviour                                     | `INHERIT` (default)              | `OWN_GROUP`                       |
| --------------------------------------------- | -------------------------------- | --------------------------------- |
| Child's session                               | The caller's                     | A new one, led by the child       |
| Child's process group                         | The caller's                     | A new one, led by the child       |
| `os.getsid(0) == os.getpid()` in the child    | False                            | True                              |
| Opens `/dev/tty` (a controlling terminal)     | Only if the caller has one       | Not initially; it may acquire one |
| Terminal `SIGINT` reaches child (from caller) | Only if the caller is foreground | No                                |
| Terminal hang-up reaches child (from caller)  | Only if the caller is foreground | No                                |
| Teardown reclaims a descendant in the group   | No                               | Yes                               |

_Table 11: What `ProcessGroupPolicy` changes, beyond which processes teardown
signals._

Terminal-generated signals are the least obvious rows, and the two signals do
not travel the same way. A terminal `SIGINT` goes to the foreground process
group of the terminal's session; under `INHERIT` the child is normally in that
group and receives it with the caller, while a caller that is not in the
foreground group neither receives it nor passes it on.

A hang-up is different. The terminal sends `SIGHUP` to the _session leader_,
not to the foreground group, and it is the leader's termination that then
signals the foreground group. Sharing a session therefore does not deliver it
on its own: a child in a background process group is not the foreground group,
so the kernel's second step passes it by. A shell that forwards the signal can
still deliver it, but that is the shell's behaviour rather than the kernel's. A
leader that ignores the hang-up leaves the group unsignalled as well, which is
again the leader's behaviour rather than a property of the policy.

Under `OWN_GROUP` the child is in a different session, which inherits no
controlling terminal, so neither terminal signal reaches it. The run still ends
normally when the child exits, and anything that can signal the child's process
group directly still can; what is lost is the terminal as a way to end it,
which leaves Cuprum's own teardown and the child's deadline as the
terminal-free paths. An abrupt parent death can therefore leave an owning group
running where `INHERIT` would have let the terminal end it.

The prohibition is about the initial state rather than a permanent one. The
child does not inherit the caller's controlling terminal, so a child that asks
for one — by opening `/dev/tty`, or by a job-control operation such as
`tcsetpgrp` — gets nothing at start-up. A session leader may later acquire an
_unused_ terminal with `TIOCSCTTY`, after which both `/dev/tty` and terminal
signals are available to it. Prompts are a third case and need none of this:
`setsid` removes the controlling-terminal relationship, not the descriptors a
child was given, so a child whose stdin and stdout are explicitly inherited with
`StdioTarget.inherit()` can read from and write to the caller's terminal and
prompt on it throughout.

The session change is observable directly. This example reads the child's
session identifier under both policies. Off POSIX, it checks only `INHERIT`;
`OWN_GROUP` is refused before a child starts there:

<!-- tested-example: own-group-session-change -->

```python
import os
import sys

from cuprum import ExecutionContext, ProcessGroupPolicy, Program, ProgramCatalogue, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="session-change")
python = sh.make(Program(sys.executable), catalogue=catalogue)

if os.name != "posix":
    # os.getsid and os.getpgrp are Unix-only, so the POSIX probe cannot run
    # here; OWN_GROUP is refused before a child starts, so INHERIT is the only
    # policy and there is no session change to observe.
    portable = "-c", "import sys; print(sys.stdin is not None)"
    assert python(*portable).run_sync().stdout == "True\n", (
        "a default run still works where process groups do not exist"
    )
else:
    probe = (
        "-c",
        "import os; print(os.getsid(0) == os.getpid(), os.getpgrp() == os.getpid())",
    )
    owned = ExecutionContext(process_group=ProcessGroupPolicy.OWN_GROUP)
    inherited = python(*probe).run_sync()
    owned_result = python(*probe).run_sync(context=owned)
    assert inherited.stdout == "False False\n", "INHERIT keeps the caller's session"
    assert owned_result.stdout == "True True\n", (
        "OWN_GROUP leads a new session and group"
    )
```

**What a launcher should do.** Cuprum offers no policy that owns the group
without calling `setsid`, so a downstream that must preserve the caller's
session has two honest options: keep `INHERIT` and accept that a timed-out
descendant outlives the run, or take `OWN_GROUP` and accept that the child
loses the controlling terminal. If the first is unacceptable and the second
changes observable behaviour, the descendant reclamation has to come from
outside Cuprum — a supervisor, a cgroup, or a container — which is the same
conclusion the bounded guarantee below reaches for descendants that leave the
group. Recording the coupling here is deliberate: it is a limit of this release
rather than a property of POSIX, because `setpgid(0, 0)` would create a group
without a session. Cuprum does not use it, and a caller should not assume a
future release will choose differently without a documented decision.

#### Cleanup diagnostics

A teardown reports the outcomes it cannot resolve, so a run that left something
behind is visible rather than silent. The available records depend on the
policy: `cuprum.teardown_signal_failed` is raised under either policy, because
a direct child can refuse a signal too, while the two `process_group` records
can only come from a run that owns its group. Each record goes to the
`cuprum._group_teardown` logger at `WARNING`:

- `cuprum.teardown_signal_failed` — a signal the kernel refused for a target
  the run still believed was running. It names the signal, so a refused
  `SIGTERM` (a process never asked to leave) is distinguishable from a refused
  `SIGKILL` (a process asked and unmoved). A target that had already gone is
  not a failure and is not recorded. This one is recorded for any teardown,
  owned or not: a direct child can refuse a signal too.
- `cuprum.process_group_settlement_timeout` — the bounded wait after the
  escalation expired with group members still outstanding. Recorded only for a
  run that owns its group, since only an owned group can be left outstanding.
- `cuprum.process_group_unsignalable` — the group holds members this process
  may not signal, so it was reported unreachable rather than settled. Also
  recorded only for a run that owns its group.

A refused signal therefore reads as `cuprum.teardown_signal_failed`, and the
message reports `pid=… signal=… owns_group=… error=…` — for example
`pid=4319 signal=9 owns_group=True`. These values are part of the message text
rather than separate attributes on the log record; the `group_teardown` event
described below carries them as fields. The trailing clause states the
consequence: the target was not signalled, so a process the run believes is
running may have outlived its teardown.

The records propagate to the root logger, so an application that configures
logging receives them with no further setup; with no handler configured,
Python's last-resort handler still prints them to standard error.

Each record is also published as a `group_teardown` observe event when the run
has an observation to report against, so an adapter can count a failed teardown
rather than leave it in a log. The event carries a bounded outcome category,
not the record's prose — the metrics adapter turns that into
`cuprum_group_teardowns_total{outcome=…}`, plus a `cuprum_group_settle_seconds`
observation on the settlement timeout alone, which is the only outcome that
measured a wait. A run that reaches teardown with no execution to report
against — a spawn failure, or a run already abandoned — keeps the log record
alone; see
[Observability of group teardown](developers-guide.md#observability-of-group-teardown)
in the developers' guide for why.

#### Timeout diagnostics

An expiry on the streamed `run()` / `run_sync()`, `lines()`, and pipeline paths
writes a structured `WARNING` record to the `cuprum.timeout` logger, even when
no observe hook is registered. One route is quieter: a `run()` whose child had
already exited, and whose deadline then passed while its output was still being
collected, raises `TimeoutExpired` without this record and without the
`timeout` event, so `cuprum_timeouts_total` does not count it either. Its
`settled` event still reports a `terminal_outcome` of `timeout`, which is the
signal to count where every expiry matters. The
`subprocess_timeout_expired pid=… timeout=… mode=…` record carries:

- `cuprum_operation`: `"wait"`
- `cuprum_pid`: the subprocess process ID (PID), or `None` when no process was
  spawned
- `cuprum_timeout_s`: the configured timeout in seconds
- `cuprum_timeout_mode`: `"elapsed_deadline"` or `"non_positive_immediate"`
- `cuprum_error_type`: `"TimeoutError"`

If cleanup fails to drain a stream consumer, an `ERROR`
`subprocess_teardown_drain_failed pid=… errors=… streams=…` record carries
`cuprum_operation` (`"drain"`), `cuprum_teardown_outcome` (`"drain_error"`),
`cuprum_pid`, `cuprum_error_type` with the comma-joined failure classes, and
`cuprum_streams` with the comma-joined failing streams. Each failing reader
also emits a `DEBUG` `stream_consumer_failed` record on the
`cuprum._subprocess_wait` logger, labelled `drain_stdout` or `drain_stderr`,
whether or not the run has an observation.

The drain failure is absorbed so it cannot displace `TimeoutExpired` or
`CancelledError`. Logging is best-effort; whenever a record is written, the
same values are emitted as `timeout` and `teardown_error` events, so the two
channels cannot disagree.

An owned handle's `wait(timeout=...)` expiry is the exception. It stops and
reaps the child and records the result, and the `settled` event reports
`terminal_outcome` of `timeout`, but it emits no ancillary `timeout` event and
writes no `cuprum.timeout` record.
[Bound a held handle's lifetime](#bound-a-held-handles-lifetime) shows the
composition and its observations.

A stream callback that raises and ends the run is reported through these same
diagnostics: the child is terminated and reaped, the records and event above
name the reader that failed, and the run settles with `terminal_outcome` of
`error`. See
[the developers' guide](developers-guide.md#subprocess-execution-module-boundaries)
for why the failure reuses the teardown channels instead of an event of its
own.

#### Startup reclaim diagnostics

A startup that fails after the child was spawned is reclaimed before the
failure reaches the caller. Each step of that reclaim is suppressed
independently, so one cleanup failure cannot abort the rest or replace the
error being unwound. A suppressed failure is still reported, on two channels
that carry the same bounded category:

- a `WARNING` record on the `cuprum.reclaim` logger with the message
  `subprocess_reclaim_failed exec_id=… pid=… operation=… start_operation=… error=…`,
  carrying the matching `cuprum_exec_id`, `cuprum_pid`, `cuprum_operation`,
  `cuprum_start_operation`, and `cuprum_error_type` attributes.
  `start_operation` names the public entry point whose start was being
  reclaimed, and appears on the log record only;
- a `teardown_error` observe event carrying `pid`, `operation`, and
  `error_type`.

`operation` is one of `terminate`, `task_settle`, `stdin_close`,
`output_discard`, `transport_close`, or `capture_cleanup`, so an operator can
tell a child that could not be stopped from a descriptor or spill file that
could not be released. A live byte handle's teardown that outlived its
`ExecutionContext.teardown_timeout` reports `operation="reap"` instead. That
label names the teardown overrun rather than any particular step: the bound
covers the stop and the settlement together, so a child already reaped while
the settlement still waits on its capture may raise it. Read it as "the caller
stopped waiting here", not as "the child is unreaped" — the `settled` event
reports how the run actually ended. Only the error's class name is recorded,
never its message, so a path or command payload does not reach a log. Reporting
is best-effort: a handler that raises cannot replace the error the caller is
already unwinding, and the steps after the failed one still run.

### Structured execution events

For richer observability, register an observe hook with `sh.observe()`. Observe
hooks receive `ExecEvent` values describing:

- `plan` — intent to execute the program (argv/cwd/env resolved).

- `start` — subprocess spawned (pid available).

- `stdout` / `stderr` — decoded output emitted as lines.

- `exit` — subprocess finished (exit code and duration).

- `settled` — the single definitive terminal outcome for every execution
  whose `plan` event began observation. It carries `terminal_outcome` with one
  of `exit_zero`, `exit_nonzero`, `timeout`, `cancelled`, or `error`, plus
  `pid` when available, `exec_id`, and a real `exit_code` only when supplied
  from an actual child exit. It never carries exception details. Spawn failure
  and cancellation therefore settle without an invented exit code.

- `stdin` — bytes were written to the child's stdin; `byte_count` records how
  many. `StdinInput` emits one for its payload. `StdinStream` emits one per
  chunk that produced bytes, and possibly a final one for text the encoder was
  still holding when the producer finished.

- `stdin_error` — writing or closing the child's stdin failed, typically
  because the child stopped reading early, as `head` does. `operation` names
  the failing step (`write`, `close`, or `early_close`), and execution
  continues.

- `stdio_error` — a standard-stream step failed: the stdin producer, an
  invalid chunk, the encoder, opening a `StdioTarget.path()` file, or flushing
  a borrowed file object. `operation` names the step (`produce`, `write`,
  `open`, or `flush`), `error_type` the exception class, and `error_category`
  which boundary failed. The event accompanies the exception the caller
  receives, such as `StdinSourceError` or `OSError`; it never replaces it, and
  a failing observe hook cannot mask it. No `exit` event follows, but `settled`
  does.

- `timeout` — a streamed `run()` / `run_sync()`, `lines()`, or pipeline run
  exceeded its deadline (ancillary; emitted before the preserved `exit` event
  and the public `TimeoutExpired`). An owned handle's wait expiry records
  `terminal_outcome` of `timeout` on `settled` instead; it emits no `timeout`
  event.

- `teardown_error` — a cleanup step failed and its error was absorbed to
  preserve the primary exception (ancillary). The bounded `operation` names the
  step: `drain` for a stream consumer drained with an unexpected error, or one
  of the startup reclaim's categories listed under
  [Startup reclaim diagnostics](#startup-reclaim-diagnostics). For a `drain`
  failure the `note` names the failing streams and the `error_type` the
  comma-joined failure classes, so an adapter can tell which reader stopped
  without parsing the log record.

- `capture_eof_grace_expired` — a capturing drain exhausted its fixed EOF grace
  budget while one or more readers remained pending (ancillary).

- `group_teardown` — a teardown outcome Cuprum could not resolve, as listed
  under [Cleanup diagnostics](#cleanup-diagnostics) (ancillary). It carries
  `owns_group`, the bounded `group_outcome` (`signal_refused`,
  `settlement_timeout`, or `unsignalable`), and `settle_s` for a settlement
  timeout.

- `pipeline_fail_fast` — a pipeline is being torn down early because a
  non-final stage was the first to fail. Emitted at most once per pipeline,
  before every other still-running stage — upstream producers and downstream
  consumers alike — is terminated, and carrying `stage_index`, `stage_count`,
  `exit_code`, and `duration_s` for the failing stage. It is a decision rather
  than a lifecycle phase: the failing stage's own `exit` event still follows,
  and no stage's events are skipped or reordered because of it. Read
  `stage_index` and `stage_count` from these typed fields rather than from the
  event's tags: `ExecutionContext.tags` are merged last, so a caller that sets
  its own `pipeline_stage_index` or `pipeline_stages` tag shadows the tag
  copies, whereas the typed fields always report the stage the pipeline
  actually acted on.

Line events omit their line terminators. A carriage-return and line-feed (CRLF)
pair split across internal reads is held until both bytes arrive, so it emits
one line event and never an empty event for the boundary. A line that never
receives a terminator is published in fragments of at most `max_line_chars`
characters, so a very long line yields several events rather than one; the
fragments join back to the child's exact text.

Hooks can be used for structured logging, metrics, or tracing without coupling
Cuprum to a specific telemetry library.

The `timeout` event carries `operation` (`"wait"`), `pid`, `timeout_s`,
`error_type` (`"TimeoutError"`), and `timeout_mode`: `"elapsed_deadline"` for a
positive elapsed deadline or `"non_positive_immediate"` for a non-positive
deadline that expires without awaiting the process. The `teardown_error` event
carries `pid`, `operation`, and `error_type`. A `drain` event reports the
comma-joined classes raised while cancelling and draining stream consumers and
fires at most once per execution. A startup reclaim reports one event per
failed step, so an execution can emit several; each names its step and the
class of the error that step absorbed. Both forms exclude expected
`CancelledError` failures.

The `capture_eof_grace_expired` event carries the execution's `exec_id` and
`pid`, `operation` (`"drain"`), `eof_grace_s`, and `pending_readers` (one or
two). It is emitted only when a capturing drain reaches the fixed grace limit;
the corresponding `cuprum_capture_eof_grace_expired_total` metric uses only the
`program` and `project` labels, and tracing adds a
`cuprum.capture_eof_grace_expired` event to the matching span. The grace-expiry
event itself carries no captured stdout or stderr payload.

Catalogue lookup failures (`UnknownProgramError`) and allowlist rejection
happen before an `exec_id` is minted. They emit neither `plan` nor `settled`
and are outside the observed-execution contract. A timeout on a streamed run
retains its `timeout` and `exit` events before `settled`; an owned handle's
wait expiry retains `exit` and `settled` with `terminal_outcome` of `timeout`,
and emits no `timeout` event. Spawn failure and external cancellation can
settle without an `exit` event.

These ancillary events preserve the public outcome: `start` and `exit` are
unchanged, and synchronous hook failures handling `timeout`, `teardown_error`,
or `capture_eof_grace_expired` are suppressed rather than masking
`TimeoutExpired` or `CancelledError`. Terminal-hook failures are also
suppressed while preserving an existing timeout, cancellation, or other run
error.

Each event carries a stable `exec_id` correlation token: every lifecycle event
for one execution — a single command, or one stage of a pipeline — shares the
same token. Hooks that track per-execution state should correlate by `exec_id`
rather than `pid`, which the operating system can recycle across executions.
Events with `exec_id=None` cannot be correlated, so correlation-consuming hooks
(such as the tracing adapter) drop them.

Every event also carries `env_mode`: the effective environment policy for the
execution, once the active context and any per-call policy have been composed.
It is one of `EnvMode.INHERIT`, `EnvMode.OVERLAY`, or `EnvMode.REPLACE`, and it
is present on every phase — including `plan`, `pipeline_fail_fast`, and the
ancillary `timeout`, `teardown_error`, `capture_eof_grace_expired`, and
`group_teardown` events — because it is known before the child is spawned and
describes the whole execution rather than one measurement. The value is `None`
only on legacy or manually constructed events; the execution paths always
resolve a mode.

`capture_mode` travels the same way and for the same reason. It is
`CaptureMode.TEXT` for a decoded run and `CaptureMode.BYTES` for one started
with `run_bytes()` or `run_bytes_sync()`, and every phase of an execution
carries the mode that execution resolved. A byte-exact run and a text run of
the same command otherwise emit the same counters and span attributes, so
without the field a timeout, teardown failure, or terminal failure could not be
attributed to the mode that hit it. Like `env_mode` it is a trusted field on
the typed event rather than an observation tag, because a caller may shadow any
tag key; `None` appears only on legacy or hand-built events.

A hook may be any callable whose return value is awaitable, including
`async def` functions, bound async methods, objects with `async def __call__`,
and plain functions or lambdas that return a coroutine. An awaitable result is
scheduled as an `asyncio.Task` and awaited before the run completes.

The decision is made on the result, not on the hook. A hook that returns
`None` — what a synchronous function returns when it does not name a value —
costs no scheduling, and any other result is checked for awaitability. Cuprum
never asks you to declare a hook synchronous or asynchronous at registration
time, and a hook that returns a coroutine from behind a wrapper or a lambda
still works.

Each output line produces a fresh `ExecEvent` with a fresh timestamp. A run
with no observe hook and no `on_line` callback creates no line callback at all,
so observing lines costs nothing until something asks for them.

Dispatching each line to a synchronous hook is cheaper still. Cuprum used to ask
`inspect.isawaitable` of every hook's return value for every line; it now
dismisses a `None` result by identity and recognizes a native coroutine by
exact type, so only the remaining shapes reach the general test. In the
benchmarked dispatch loop a hook that returns `None` costs about 167 ns per
event instead of 433 ns, a 2.6x reduction. An `async def` hook is unchanged,
because its cost is the `asyncio.Task` that carries the coroutine, not the
check. On the full line-callback workload the geometric-mean candidate/control
wall-time ratio was 0.9355 across six paired runs, with a 95% interval of
[0.8977, 0.9748]. See the
[evidence record](tee-hotpath-observe-hook-dispatch-5-2-2.md).

#### Aggregate Python stream-operation events

For opt-in aggregate telemetry from the pure-Python stream paths, register a
hook with `cuprum.stream_observation.observe_stream_operation`:

<!-- tested-example: stream-operation-metrics -->

```python
import sys

from cuprum import Program, ProgramCatalogue, sh
from cuprum.adapters.metrics_adapter import InMemoryMetrics
from cuprum.adapters.stream_metrics import stream_operation_metrics_hook
from cuprum.stream_observation import observe_stream_operation

catalogue = ProgramCatalogue.from_programs(sys.executable, name="stream-metrics")
python = sh.make(Program(sys.executable), catalogue=catalogue)
metrics = InMemoryMetrics()
with observe_stream_operation(stream_operation_metrics_hook(metrics)):
    python("-c", "print('hello')").run_sync()
assert metrics.counters["cuprum_stream_operation_bytes_total"] > 0
```

One `StreamOperationEvent` is emitted when each completed stream drain,
pipeline transfer, or native-hop settle finishes. It reports aggregate
`bytes_consumed`, completed `read_operations` (including EOF), and monotonic
`duration_s`. Its closed `operation` values are `stream_drain`,
`pipeline_transfer`, and `native_hop_settle`; its closed `outcome` values are
`eof`, `cancelled`, `failed`, `downstream_closed`, and
`post_close_drain_timeout`. No event is emitted per read or per chunk, and no
payload is included.

`native_hop_settle` covers only the bounded post-close window a Rust-backed hop
runs after its worker has settled, because the worker wrote that hop's bytes
and the coordinator does not own the transfer. Its `bytes_consumed` counts what
the window itself read, not the transfer.

Observer failures are best-effort and do not alter stream execution. `exec_id`
is present only when an existing pipeline-stage correlation context safely
provides it; direct drains carry `None`.

The optional `stream_operation_metrics_hook` records these metrics, all in the
units named by their metric:

- `cuprum_stream_operation_bytes_total` (bytes counter)
- `cuprum_stream_operation_read_operations_total` (read-operation counter)
- `cuprum_stream_operation_duration_seconds` (seconds histogram)

Metrics use only the bounded `operation` and `outcome` labels. They never label
payload, read size, path, PID, descriptor, command argument, exception text, or
another unbounded value.

#### When an observe hook raises

A failing observe hook normally fails the run. Cuprum logs the failure and
re-raises the hook's _own_ exception type out of `run()` / `run_sync()`. When a
run already has a primary timeout, cancellation, or other error, failures from
terminal telemetry are suppressed so they cannot replace it. The two hook kinds
differ in when a failure surfaces:

- A **synchronous** hook raises inline, at the moment the event is emitted.
  Emission of an ordinary event stops there, so hooks registered after it do
  not receive that event, and the exception surfaces immediately — before the
  subprocess is spawned, if the hook failed on `plan`. For `settled`, Cuprum
  attempts every hook before surfacing the first synchronous failure, allowing
  stateful adapters to release execution state. The raised exception is the
  hook's own; Cuprum's internal wrapper appears only as its `__cause__`.
- An **awaitable** hook raises inside its scheduled task. Every hook still
  receives the event, and the exception surfaces when Cuprum awaits the pending
  tasks before the run returns. When several awaitable hooks fail, only the
  first is raised.

A synchronous hook that raises on `start` needs one extra guarantee, because
the child already exists at that point and no caller has been handed a run for
it. Cuprum terminates and reaps that child before the hook's exception
propagates, releases its stdin, stdout, and stderr pipes, and leaves no writer
or consumer task behind. Any capture spill file that setup had already opened
is removed too, so a failed start never leaves a temporary file behind. That
guarantee holds on `run()`, `run_sync()`, `lines()`, and each stage of a
pipeline. `start()` and `start_bytes()` reap the child and settle its tasks
through the guarded failed-start reclaim, which also attempts to release the
output transports. The shared release helper may report an internal close
failure without adding a note to the startup error, so a descendant that
escaped the process group can still hold the parent's descriptor open on that
route.

A failure in the setup that follows the spawn — creating the stdin writer or
starting a stream consumer — is reclaimed the same way on `run()`,
`run_sync()`, and `lines()`. The line iterator builds its tasks inside the same
guard, so a builder that fails partway still has every task it had already
started cancelled and settled, and the child is stopped, reaped, and its pipes
and capture accumulators released.

When the run owns its process group (`OWN_GROUP`), the teardown signals that
group rather than the child alone. The output discard is bounded: a descendant
that escaped the group can hold a pipe end open, so Cuprum waits no longer than
its fixed end-of-file grace for stdout and stderr to reach end-of-file, and
then closes its own end of each pipe rather than leave the descriptor to be
collected later. That close happens on every route that releases transports:
`run()`, `run_sync()`, each stage of a pipeline, and every `lines()` route that
stops a run before its streams have necessarily drained — a failing `on_line`
callback, the configured deadline, an early `aclose()`, a post-exit expiry or
cancellation, and a raising `start` hook once the run was fully built.
`start()` omits it, as the paragraphs above record; see
[ADR-021](adrs/adr-0021-process-group-ownership.md). That grace bounds the
discard step alone. A cleanup step that fails is reported and suppressed, so
the error the caller meets is always the setup failure that ended the run,
never a failure of the reclaim itself. The child teardown and the stdin close
are bounded separately, by the run's cancel grace and the close grace
respectively, so neither is truncated by the end-of-file window; settling the
started tasks and removing capture spill files carry no separate deadline.

This matters most for hooks that match exhaustively on `ExecEvent.phase` and
reject unknown values. The set of phases can grow between releases, so such a
hook raises on a new phase — and so fails the run — until it grows an arm for
it. Give exhaustive hooks a default arm that ignores phases they do not track.
A hook that must never influence the run should catch its own exceptions.

#### Awaitable hooks and line backpressure

An awaitable observe hook is scheduled as one task per event and retained until
the run finishes. Cuprum therefore bounds retention per execution: the
unfinished count is admitted against a ceiling of 256 tasks, shared by every
stage of a pipeline. A child that floods output cannot grow the list with the
number of lines it writes, whether or not capture and echo are enabled.

Settled successes are pruned as the run proceeds, along with every failure
later than the first: finalization reports the earliest failed or cancelled
task, and a later failure could never be raised. Each failure derived from
`Exception` is still logged when its task fails, so pruning hides nothing from
the logs; cancellations and other `BaseException` instances are not logged.
Delivery stays lossless and per-stream ordered throughout.

When the bound is reached, Cuprum stops reading new output until a hook task
settles. A slow hook therefore slows how fast the child's output is read; a
hook blocked indefinitely eventually pauses the child once the operating
system's pipe buffers fill. Final completion also waits for pending hook tasks,
so a blocked hook holds the run open even after the child has exited: a
`timeout` bounds the child's run, not that final wait. Pass a `timeout` when
observing output from an untrusted child, and make awaitable hooks finish
promptly rather than waiting indefinitely; a hook that must block should
observe cancellation or apply its own deadline.

Capacity is checked once per decoded line event, so one line that schedules
several awaitable hooks can briefly take the list to the ceiling plus one fewer
than the number of hooks it schedules. Lifecycle events — `plan`, `start`,
`exit`, `settled`, and the other phases — are emitted without an admission
check, so their hook tasks are added without waiting for a slot. There are only
a fixed handful of them per run, so what a child's output can grow stays
bounded.

Retention is observable without new public API. Entering backpressure logs
`observe_task_capacity_wait` at `INFO`; admissions, prunes, and each wait's
exit log at `DEBUG` on the `cuprum._retention_telemetry` logger. The metrics
adapter projects refusals, depth, pruned tasks, and capacity waits as
`cuprum_observe_hook_*` metrics, and `TracingHook` records capacity waits and
effective prunes as span events; see [Metrics adapter](#metrics-adapter) and
[Observe-hook retention span events](#observe-hook-retention-span-events).

`ExecHook` is defined in `cuprum.events` and re-exported from `cuprum`. Import
it with `from cuprum import ExecHook` or `from cuprum.events import ExecHook`.
The former `from cuprum.context import ExecHook` path is no longer supported;
update that import without changing the hook implementation.

`ExecutionContext.tags` is merged into each event's `tags` mapping. Cuprum also
adds default tags such as the project name and pipeline stage metadata.

### Metrics adapter

The `metrics_adapter` module provides a Prometheus-style metrics hook that
collects counters and histograms. It uses a protocol class so the backend can
be implemented with any preferred metrics library.

The hook collects:

- `cuprum_executions_total`: Counter incremented on each command start
- `cuprum_terminal_outcomes_total`: Counter labelled by `terminal_outcome`,
  incremented once for each `settled` event
- `cuprum_failures_total`: Counter incremented for every terminal category
  except `exit_zero`
- `cuprum_duration_seconds`: Histogram of durations carried by `settled`
- `cuprum_stdout_lines_total`: Counter of stdout lines emitted
- `cuprum_stderr_lines_total`: Counter of stderr lines emitted
- `cuprum_stdin_bytes_total`: Counter of successful stdin bytes written
- `cuprum_stdin_errors_total`: Counter of stdin writer failures
- `cuprum_stdio_errors_total`: Counter of standard-stream boundary failures,
  labelled by `error_category`
- `cuprum_timeouts_total`: Counter of subprocess timeout expiries
- `cuprum_teardown_errors_total`: Counter of teardown failures, labelled by
  the bounded `operation` naming the cleanup step that failed, alongside the
  `program` and `project` labels every metric carries. `drain` counts a
  stream-consumer drain that could not finish on a run that was handed back to
  its caller, and `reap` counts a live byte handle's teardown that outlived its
  `ExecutionContext.teardown_timeout` and continued under supervision. The
  remaining values — `terminate`, `task_settle`, `stdin_close`,
  `output_discard`, `transport_close`, and `capture_cleanup` — each count one
  step of the reclaim that runs when a child's startup fails after its spawn,
  and only the routes that implement that reclaim emit them. A `teardown_error`
  event naming any other operation is counted as `unknown`, so a hand-built
  event cannot shatter the series. If you previously summed this counter
  expecting drain failures alone, filter on `operation="drain"`: a sum over
  every operation also includes each reclaim step and the `reap` overruns.
  Grouping by `operation` gives the breakdown. Treat the label set as a
  compatibility surface: a release may add an operation, so a collector,
  dashboard, or alert that enumerates these values should tolerate an
  unfamiliar one rather than drop the sample or fail the scrape
- `cuprum_capture_eof_grace_expired_total`: Counter of capturing drains that
  reach the fixed EOF-grace limit with readers still pending
- `cuprum_pipeline_fail_fast_total`: Counter incremented once per pipeline torn
  down early because a non-final stage was the first to fail
- `cuprum_group_teardowns_total`: Counter incremented for each
  `group_teardown` event, labelled by `outcome`, including direct-child signal
  refusals and owning group teardowns
- `cuprum_group_settle_seconds`: Histogram of how long the capped
  post-`SIGKILL` group wait had run when it expired, observed only on the
  `settlement_timeout` outcome
- `cuprum_resource_usage_measurements_total`: Counter incremented once per
  terminal `exit` event that recorded a `resource_usage_mode`, including
  `unavailable`
- `cuprum_child_max_rss_bytes`: Histogram of the child's maximum resident set
  size (RSS) in bytes, recorded only when the operating system's `wait4` call
  attributes it to that child
- `cuprum_child_user_cpu_seconds`: Histogram of child user CPU seconds,
  observed only where that figure was actually measured
- `cuprum_child_system_cpu_seconds`: Histogram of child system CPU seconds,
  observed only where that figure was actually measured

All metrics carry `program` and `project` labels; missing, empty, or explicit
`None` project tags fall back to `unknown`.

The observe-hook retention metrics are the exception: they describe the run's
shared retention list rather than one child, so they carry only the closed
`phase` and `outcome` labels and never the per-run execution token. They are:

- `cuprum_observe_hook_depth`: Histogram of the unfinished observe-hook tasks
  the prune path measured
- `cuprum_observe_hook_saturations_total`: Counter of refused line admissions
- `cuprum_observe_hook_pruned_total`: Counter of settled tasks dropped
- `cuprum_observe_hook_pruned_failures_total`: Counter of dropped failures,
  incremented only when at least one was dropped
- `cuprum_observe_hook_capacity_wait_seconds`: Histogram of how long a line
  waited for capacity, labelled by `outcome` (`resumed`, `cancelled`, or
  `interrupted`)

The two pruned counters count dropped _tasks_, not prune operations, so a prune
that drops nothing changes neither value; the collector still receives a zero
increment of `cuprum_observe_hook_pruned_total` for it. A successful admission
has no metric at all: it is logged at `DEBUG` only, because a counter
incremented once per admitted line would grow with the child's output.

`cuprum_executions_total` and `cuprum_failures_total` additionally carry an
`env_mode` label holding the execution's effective policy — `inherit`,
`overlay`, or `replace` — and a `capture_mode` label holding `text` or `bytes`.
Both are bounded by construction (`EnvMode` and `CaptureMode` are closed enums
resolved by Cuprum, never by caller input), so neither can give the series
unbounded cardinality, and both are applied only to those two metrics: the
per-line stream counters omit them, because a line's environment and capture
mode say nothing that its execution's mode does not already carry.

`cuprum_stdio_errors_total` also carries an `error_category` label naming the
boundary that failed: `producer`, `invalid_chunk`, `encoder`, `pipe`,
`owned_path_open`, or `borrowed_flush`. Use it to tell a failure in the
application's own producer from a pipe fault, since both raise `OSError`. The
values form a closed set, so the label cannot grow without bound, and the
counter carries no path, payload, argument, or error message.

A spawn failure has no `start` or `exit` event, because no child ran, but it
does emit one `settled` event with `terminal_outcome="error"`. The metrics hook
therefore increments `cuprum_terminal_outcomes_total` and
`cuprum_failures_total`; the failure counter carries the execution's `env_mode`
and `capture_mode` labels when those are known. The `pid` and `exit_code`
fields remain absent because there is no child status to report.

The four resource metrics also carry a low-cardinality `resource_usage_mode`
label naming how the measurement was obtained: `wait4_child`,
`aggregate_cpu_delta`, or `unavailable`. The label applies only to those four
because it means nothing for any other metric. The three resource histograms
are observed only where a figure was actually measured, while the counter is
emitted for every mode, including `unavailable`. A platform that measures
nothing therefore stays countable, and distinguishable from a run whose samples
went missing.

`cuprum_timeouts_total` counts both modes; use the `timeout` event's
`timeout_mode`, or the `cuprum.timeout` record, to distinguish an elapsed
deadline from an immediate non-positive expiry.

`cuprum_pipeline_fail_fast_total` does **not** use `exec_id`, stage index, exit
code, command arguments, or paths as labels. `exec_id` is unique per execution
and would give the series unbounded cardinality; the others would multiply
series for no aggregate a dashboard needs. Those fields remain on the
`pipeline_fail_fast` event and on the trace span, where per-incident detail
belongs.

A counter spike therefore cannot be joined to a span through the metric itself.
Use `ExecEvent.exec_id` on the observe event, or `cuprum_exec_id` on the
matching structured log record: both carry the same execution token, which
identifies the stage spans behind the spike.

To integrate with a metrics library, implement the `MetricsCollector` protocol.

### Tracing adapter

The `tracing_adapter` module provides an OpenTelemetry-style tracing hook that
creates spans for command execution. It defines protocol classes, so any
tracing library can back it.

The hook creates spans with these attributes:

- `cuprum.program`: The program being executed
- `cuprum.argv`: Full argument vector; configured text is redacted when the
  tracing hook receives a `RedactionPolicy`
- `cuprum.pid`: Process ID
- `cuprum.cwd`: Working directory (when set)
- `cuprum.exit_code`: Actual child exit code, when an `exit` event occurred
- `cuprum.duration_s`: Duration in seconds, when an `exit` event occurred
- `cuprum.terminal_outcome`: Bounded terminal category set on `settled`
- `cuprum.project`: Project name from tags; when a configured rule redacts the
  `project` tag, tracing uses the trusted event project when available
- `cuprum.resolved_path`: The bound executable that ran, when an
  [executable binding](#bind-a-catalogued-program-to-a-specific-executable)
  applied
- `cuprum.env_mode`: The execution's effective environment policy
  (`inherit`, `overlay`, or `replace`), set when the span starts
- `cuprum.capture_mode`: The run's capture mode (`text` or `bytes`), set when
  the span starts
- `cuprum.pipeline_stage_index`: Pipeline stage index (if applicable)
- `cuprum.pipeline_stages`: Total pipeline stages (when applicable)
- `cuprum.max_rss_bytes`, `cuprum.user_cpu_seconds`,
  `cuprum.system_cpu_seconds`, `cuprum.resource_usage_mode`: Terminal child
  resource figures and the mode naming their source, set from `exit`. The mode
  is carried on every terminal `exit` event — `wait4_child`,
  `aggregate_cpu_delta`, or `unavailable` — while the three figures alone are
  absent rather than null when no measurement applies

Output lines (stdout/stderr) are recorded as span events when
`record_output=True` (the default).

#### Ancillary span events

The `stdin_error`, `stdio_error`, `timeout`, `teardown_error`,
`capture_eof_grace_expired`, and `group_teardown` phases are recorded as
`cuprum.<phase>` events on the execution's open span. They leave the span
neither ended nor marked; `settled` closes it and sets its status from the
terminal category. `timeout` is followed by `exit` and then `settled`, while
spawn failure and cancellation can settle without `exit`.

Ancillary events carry whichever of the `line`, `operation`, `error_type`,
`note`, `timeout_s`, `timeout_mode`, `eof_grace_s`, `pending_readers`,
`owns_group`, `group_outcome`, `settle_s`, and `error_category` fields are set.
An event without a matching open span is dropped. The grace-expiry event
carries no captured stdout or stderr payload.

On a `stdio_error` event, `error_category` reaches the tracing backend as its
plain value, such as `producer`, and tells a producer failure apart from a pipe
fault, as it does on the metrics counter.

#### Observe-hook retention span events

`TracingHook` also records what explains a run that paused its child. A line
that waits for observer capacity is recorded as a
`cuprum.observe_task_capacity_wait` event on the waiting execution's span,
carrying the fixed `operation` value `observe_task_capacity_wait`, the wait's
`outcome` (`resumed`, `cancelled`, or `interrupted`), `wait_seconds`, `depth`,
and the phase. A prune is recorded as `cuprum.observe_task_retention` only when
it actually dropped settled tasks, carrying `kind`, `depth`, `pruned`,
`pruned_failures`, and the phase.

Both events run on the per-line path: a run held at the ceiling takes one wait
per deferred line, and may prune once for each. Each kind is therefore recorded
at most once per execution span, which keeps a verbose child's span from
growing with its line count. The span keeps one event of each kind; the
aggregate lives in the metrics adapter, which records capacity-wait durations
by outcome and counts the tasks a prune drops.

Depth and saturation samples are not recorded as span events at all, although
the metrics adapter does project them; they repeat on the same per-line path.

#### Correlating events with spans

The hook matches every event to its span by `ExecEvent.exec_id`, a stable token
minted once per execution, or once per stage in a pipeline. It does not use
`pid`, because the operating system can reuse a process ID for a later
execution; `pid` is still recorded as the `cuprum.pid` attribute.

Events emitted by Cuprum always carry an `exec_id`, so ordinary usage is
unaffected. The hook ignores hand-built or legacy events that omit it:

- a `start` event without an `exec_id` creates no span;
- any other event without one is dropped.

A pipeline's `pipeline_fail_fast` event is recorded as a
`cuprum.pipeline_fail_fast` span event on the failing stage's already-open
span, carrying `stage_index`, `stage_count`, `exit_code`, and `duration_s`. It
is `cuprum_exec_id` that joins the record, the event, and that span: the
decision reuses the failing stage's existing execution token rather than
minting one of its own, so the teardown appears in the trace of the stage that
caused it. No separate span is started, and each stage's `settled` event closes
and marks its span.

OpenTelemetry integrations implement the `Tracer` and `Span` protocols.

### Byte-exact runs in telemetry

Every run reports which capture mode it used through its structured telemetry:
the `cuprum_capture_mode` log extra, the `cuprum.capture_mode` span attribute,
and the `capture_mode` label on `cuprum_executions_total` and
`cuprum_failures_total`. The label carries only the mode, `text` or `bytes`,
never the captured payload, so a byte-exact run stays distinguishable from a
text one in dashboards without any captured output entering the metrics series.

A `run_bytes()` call that also asks for `on_line` is refused before the spawn,
so it emits no execution event. The refusal is recorded instead as a warning on
the `cuprum._bytes_run` logger naming the mode that was turned away; without
that record the only trace of a byte-exact run the caller asked for and did not
get would be the exception the caller saw. The warning names the refused
callback no more than the exception does — neither renders the callback object
itself.

### Choosing a stream backend

Most applications should leave the backend on `auto`. The
`CUPRUM_STREAM_BACKEND` environment variable accepts three values:

- `auto` (default): uses the Rust pathway when the native extension is
  installed and falls back to pure Python otherwise. The choice is recorded
  once as a `DEBUG` `resolved stream backend` record on the `cuprum._backend`
  logger, whose `resolved_backend` field names the pathway.
- `python`: forces the pure Python pathway, for example when debugging or
  reproducing an issue from a pure Python installation.
- `rust`: requires the native extension. If it is unavailable, the pipeline
  raises `ImportError` before starting any stage. This also applies when the
  downstream command reads until end of input and the pipeline has no deadline.
  If the extension is available, an individual hop can still decline the native
  handoff and use the Python pump.

Set `CUPRUM_STREAM_BACKEND` before first backend resolution in the process.
Cuprum resolves the backend during pipeline startup and caches the choice for
the process. Importing `cuprum` alone does not select a backend.

The backend applies only to inter-stage pipeline pumping. The Rust pathway runs
outside the global interpreter lock (GIL) on a dedicated worker pool that
Cuprum owns, independent of the event loop's default executor.

For stdout/stderr capture, Cuprum always uses the Python pathway, so line
callbacks, echo, and custom encodings behave identically on either backend.

Even with `rust` selected, an individual hop falls back to the Python pump when
its descriptors cannot be borrowed safely; on Windows every asyncio
subprocess-pipe hop does so. Fall-backs never change pipeline output. See
[Why a hop fell back to Python](#why-a-hop-fell-back-to-python) to detect them.

Rust acceleration pays off for large, multi-stage pipelines, especially on
Linux, where the pump uses the zero-copy `splice()` system call between pipes.
macOS uses a read and write loop. For small outputs the difference is usually
negligible, because the saving is per chunk and small payloads have few chunks.
Measure a representative workload before standardizing on `rust`: from a source
checkout, `make benchmark-e2e` runs the end-to-end throughput suite, and the
[developers' guide](developers-guide.md#running-the-benchmark-suite) explains
its scenarios.

#### Testing a specific backend

A test that must exercise one named backend should start a fresh process with
`CUPRUM_STREAM_BACKEND` already set. Each backend then gets its own interpreter
and its own resolution cache. Running the same tests twice, once per value,
covers both selections, not necessarily both pathways: a `rust` value only
requests the Rust pathway, and the per-hop fall-back described above still
applies, so a green run there does not by itself establish that any hop ran
natively.

A test that must prove native execution should require an `observe_pump_span`
span with `cuprum.outcome` of `succeeded`, which is the outcome that means the
hop ran. An `observe_pump` hook complements it: assert that a `handoff` event
carries `RustPumpHandoffOutcome.SUBMITTED`, and that no `declined` event fires.
The phase alone is not enough — the pump emits `handoff` for abandoned and
failed hand-offs too, and `SUBMITTED` means the executor accepted the
submission, not that the worker started, finished, or moved any bytes. Neither
event names the hop it describes, so treat both as evidence about the run
rather than proof about one hop. These assertions cannot pass on a hop that
always falls back, such as every Windows asyncio subprocess pipe, so a
native-coverage test must skip or mark that case rather than fail on it. See
[Counting pump routing decisions](#counting-pump-routing-decisions).

A succeeded hop can still move zero bytes, so require `cuprum.total_bytes` to
be greater than zero only when the test must prove that data actually moved. Be
precise about what the span proves. Its attributes are `cuprum.operation`,
`cuprum.buffer_size`, `cuprum.outcome`, and `cuprum.total_bytes`, and none of
them identifies which hop it belongs to. In a pipeline with several hops, a
succeeded span proves that _some_ hop ran natively; it cannot be paired with a
particular hop's `handoff` event. For a per-hop guarantee, keep the pipeline to
a single inter-stage hop and observe it in isolation, because a span from
another pipeline observed in the same context is equally unattributable.

The fresh-process rule is easiest to follow from the test that needs it. Here a
parent process pins `CUPRUM_STREAM_BACKEND` for a child interpreter, the child
runs a pipeline, and the parent asserts the backend the child's resolver
actually chose. The child reads that value from the `resolved stream backend`
record rather than assuming its request was honoured:

<!-- tested-example: backend-per-process -->

```python
import json
import os
import subprocess
import sys

program = """
import json
import logging
import sys

from cuprum import Program, ProgramCatalogue, sh

resolved = []


class Capture(logging.Handler):
    def emit(self, record):
        if getattr(record, "event", "") == "cuprum.stream_backend_resolved":
            resolved.append(record.resolved_backend)


logger = logging.getLogger("cuprum._backend")
logger.addHandler(Capture())
logger.setLevel(logging.DEBUG)

catalogue = ProgramCatalogue.from_programs(sys.executable, name="pinned")
python = sh.make(Program(sys.executable), catalogue=catalogue)
up = python("-c", "print('up')")
passed = python("-c", "import sys; sys.stdout.write(sys.stdin.read())")
pipeline = up | passed
assert pipeline.run_sync(timeout=30).stdout == "up\\n"
print(json.dumps(resolved))
"""
child = subprocess.run(
    [sys.executable, "-c", program],
    env={**os.environ, "CUPRUM_STREAM_BACKEND": "python"},
    capture_output=True,
    text=True,
    check=True,
    timeout=60,
)
assert json.loads(child.stdout) == ["python"]
```

The deadlines matter as much as the value, and there are two of them. The
pipeline's own `timeout=30` asks Cuprum to tear the stages down inside the
child. The child's outer `timeout=60` then bounds the interpreter itself:
`subprocess.run` kills only its direct child on timeout, so a pipeline deadline
that never fires would leave the child's stages running.

Leave the child's deadline a margin above the pipeline's, not merely larger.
When the pipeline deadline fires, each running stage gets a termination signal
and then up to `cancel_grace` seconds (0.5 by default, in `ExecutionContext`)
before a forced kill. On POSIX that is `SIGTERM` then `SIGKILL`; on Windows it
is `TerminateProcess`, which is already a forced termination, so there is no
second signal to escalate to but the grace window still applies to the wait. If
the child's timeout expired inside that window it would kill only the
interpreter and leave the stages behind. A margin comfortably above the grace
period — the 30 seconds here against 0.5 — makes it far more likely that the
pipeline teardown finishes before the outer timeout fires. It reduces the risk
of orphaned stages; it does not guarantee cleanup. The pipeline deadline starts
after the stages are spawned, and teardown adds its own time on top, so an
outer timeout can still win the race. When the pipeline deadline never fires,
only the outer timeout applies, and it kills just the child interpreter.

Pass the value through explicitly, as above: a child started with no `env`
argument inherits the parent's `CUPRUM_STREAM_BACKEND`, so without an explicit
mapping it would silently run under the parent's backend instead of the one the
test names. Use one child per value of the variable, and check the child's exit
status and recorded backend rather than assuming the run took the path the
value names.

Setting the variable with `monkeypatch.setenv` inside a running test is not
enough once a pipeline has resolved the backend. The cached choice applies to
every later test in that interpreter. A fixture that sets the variable before
the process's first pipeline still takes effect, because resolution is lazy.

There is no public in-process reset. Cuprum's own tests use a private
`cuprum._testing` seam, but it is not supported API, and it does not override
an explicit `CUPRUM_STREAM_BACKEND=python` or `=rust`. A downstream test that
must change backends should use a fresh process.

### Checking the native extension

`is_rust_available()` reports whether the native backend can be used. It returns
`False` on a pure Python installation rather than raising, while other import
failures still surface so that a broken installation is visible:

<!-- tested-example: rust-availability -->

```python
import cuprum

assert isinstance(cuprum.is_rust_available(), bool)
```

The same check runs from a shell:

<!-- shell-example: rust-availability -->

```shell
python -c "import cuprum; print(cuprum.is_rust_available())"
```

Native stream transfers accept a `buffer_size` argument, defaulting to 65536
bytes (64 KiB). Any size from 1 byte to 1 GiB (`1 << 30`) inclusive is
accepted; a value outside that window raises `ValueError`, whether the refusal
comes from the extension or from the Python code in front of it. An integer too
large for the native boundary to represent at all — beyond `i64::MAX`, or below
`i64::MIN` — is a different failure and keeps `OverflowError`, because it never
reaches the size check.

Both stream entry points (`rust_pump_stream` and `rust_consume_stream`) read
from a caller-supplied descriptor and apply the same descriptor policy before
any native call. The value may be any object implementing `__index__`. A
negative value, or one above `i32::MAX` (2147483647), raises `ValueError`; a
value outside the `i64` range raises `OverflowError`. The buffer size is
checked first, so a call whose buffer and descriptor are both invalid always
reports the buffer failure.

An I/O failure while transferring raises `OSError`. When the failure came from
the operating system, the exception carries its own code — `errno` on POSIX
platforms, `winerror` on Windows — so branch on those attributes rather than on
the message text, which is not a stable interface. Expected broken-pipe
conditions do not surface at all: the standalone `rust_pump_stream` treats a
closed downstream as non-fatal, swallows the broken-pipe condition, and keeps
draining the reader so the upstream process does not block on a full pipe
buffer. A pipeline hop instead uses the stopping pipeline entry point: it ends
at the downstream close, and its coordinator runs the bounded window before
releasing the reader, as described under
[When a stage stops reading early](#when-a-stage-stops-reading-early). A broken
downstream is therefore not reported as an error on either path.

### Stream telemetry in profiling reports

The tee hot-path profiling harness writes bounded aggregate stream telemetry
into its JSON artefacts, so a report can be read without instrumenting a
production run. Two keys carry it:

- `stream_telemetry` in each scenario's `worker-result.json`, covering that
  worker run, including every repeat in its repeat loop;
- `stream_telemetry_summary` in a read-size sweep's `read-size-sweep.json`,
  combining the telemetry of every completed sample in the sweep.

Both use the same shape: a `groups` mapping keyed first by the closed operation
(`stream_drain`, `pipeline_transfer`, or `native_hop_settle`) and then by the
closed outcome (`eof`, `cancelled`, `failed`, `downstream_closed`, or
`post_close_drain_timeout`), plus a `totals` group summed over every group
present. Each group carries four aggregate fields, and nothing else:

| Field              | Type    | Meaning                                                          |
| ------------------ | ------- | ---------------------------------------------------------------- |
| `bytes_consumed`   | `int`   | Bytes returned by completed readers in the group.                |
| `read_operations`  | `int`   | Completed reader calls, including the read that returns EOF.     |
| `operation_count`  | `int`   | Completed operations in the group.                               |
| `duration_seconds` | `float` | Sum of monotonic operation durations, in seconds, for the group. |

_Table 12: Aggregate fields of each `stream_telemetry` group._

The telemetry observes every completed stream-operation event, including the
bounded post-close settle that follows a native Rust pipeline hop. A
`pipeline_transfer` group may therefore be absent when the Rust backend handles
a pipeline hop, and a `native_hop_settle` group appears only when that settle
runs: an absent group means the path did not run, so it is not a failure. No
per-read or per-chunk telemetry is emitted, and the telemetry does not change
stream read behaviour or read-size and line-ending handling. These artefacts
are profiling output rather than production telemetry; the opt-in production
channel is
[aggregate Python stream-operation events](#aggregate-python-stream-operation-events).

### Rust-pump executor-hop spans

Rust-backed pipelines can expose the executor hop that moves bytes between
stages as an opt-in span. Set `CUPRUM_STREAM_BACKEND=rust` before backend
resolution, then register a `Tracer` with `observe_pump_span` in the context
where the pipeline runs. The registration is context-local and can be used as a
context manager.

`observe_pump_span` is importable from `cuprum`. One span, named
`cuprum.rust_pump_hop`, is opened for each registered tracer and each Rust-pump
hop that is actually scheduled. A fast-path decline creates no hop span. The
span starts immediately before executor scheduling and ends from the completion
callback, after the native worker has settled; cancellation therefore includes
the cleanup drain. The pump's own Rust-side span is not parented to it, because
trace context does not cross PyO3, the layer that binds the Rust extension to
Python.

Hop spans contain only bounded attributes: `cuprum.operation` (currently
`rust_pump`), `cuprum.buffer_size`, and `cuprum.outcome`, whose values are
`succeeded`, `failed`, `cancelled`, or `failed_after_cancel`. Successful hops
also include `cuprum.total_bytes` and receive status `OK`; other outcomes do
not receive a success status. The existing `PumpEvent` channel and
`observe_pump` registrations are unchanged. Ordinary tracer observer failures
are contained so they do not alter pump execution, while control-flow
exceptions continue to propagate.

### Why a hop fell back to Python

Selecting the `rust` backend does not guarantee that every inter-stage hop
takes it. Handing the raw pipe descriptors to the Rust pump can fail in ways
that are not errors: the hop runs on the Python pump instead and produces the
same result, more slowly. Nothing surfaces to the caller, so a deployment that
has quietly stopped taking the fast path looks exactly like one that never had
it.

Each fall-back is recorded at `DEBUG` on the `cuprum._pipeline_streams` logger
with a `cuprum_action` of `rust_pump_declined` and one of these `cuprum_reason`
values:

| `cuprum_reason`             | Meaning                                                                                                                                           |
| --------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------- |
| `raw_fd_unavailable`        | at least one asyncio transport exposed no raw descriptor, so there was nothing to hand over                                                       |
| `reader_unresumable`        | the reader transport exposes `pause_reading` but not `resume_reading`, so it was left unpaused                                                    |
| `reader_pause_failed`       | the reader transport could not be paused, or was already closing, so asyncio might still consume the descriptor                                   |
| `blocking_mode_unavailable` | the descriptors could not be switched to the blocking mode the pump requires                                                                      |
| `duplicate_fds_unavailable` | the worker's copy of a transport descriptor could not be opened or duplicated — for example, it had closed, or the process ran out of descriptors |
| `platform_unsupported`      | Windows Proactor pipes use overlapped handles that synchronous Rust I/O cannot safely use                                                         |
| `pipeline_pump_unavailable` | the installed extension has no private pipeline entry point, so the hop falls back to the Python pump to stop at a downstream close               |
| `native_load_failed`        | the native extension could not be imported, so the hop falls back to the Python pump rather than treating a broken installation as an older wheel |

_Table 13: Reasons an inter-stage hop declines the Rust pump._

These records sit at `DEBUG` rather than `WARNING` because a fall-back is a
routing decision, not a fault; on platforms where the fast path does not apply,
every hop would otherwise warn. Raise that one logger when investigating
throughput:

<!-- tested-example: decline-logging -->

```python
import logging

logging.basicConfig(level=logging.INFO)
logging.getLogger("cuprum._pipeline_streams").setLevel(logging.DEBUG)
assert logging.getLogger("cuprum._pipeline_streams").isEnabledFor(logging.DEBUG)
```

`raw_fd_unavailable` on every hop usually means the streams are not real
operating-system pipes. The other reasons mean the descriptors were found but
could not be borrowed safely, which is worth investigating rather than
accepting. On Windows, every asyncio subprocess-pipe hop records
`platform_unsupported` and uses the Python pump.

### A pump failure hidden by cancellation

Cancelling a pipeline while the Rust pump is mid-transfer reports the
cancellation to the caller, not any failure inside the pump. Such a failure is
recorded on the same logger with a `cuprum_action` of
`rust_pump_failed_after_cancel` and the original traceback attached, so it
stays diagnosable. It also sits at `DEBUG`, so the logger adjustment above
reveals it.

### A teardown step that failed and was ignored

Returning descriptors after a native hop is best-effort: an error while closing
a worker-owned duplicate, restoring blocking mode, or resuming the reader is
suppressed rather than raised, because the transfer itself has already settled.
Each suppression records a `DEBUG` event with a `cuprum_action` of
`rust_pump_teardown_failed`, a `cuprum_site` naming the step, and the exception
class and `errno`.

The `resume`, `reader_close`, and `restore_blocking` sites log on
`cuprum._pipeline_stream_fds`; the `writer_close`, `resume_reader`, and
`restore_state` sites log on `cuprum._pipeline_streams`. The record carries
nothing drawn from the transferred data. Any of these records indicates a
teardown problem worth investigating.

### A pump hand-off failed before submission

When Cuprum cannot prepare the worker-owned descriptors, it rolls the hand-off
back. Descriptor acquisition or blocking-mode activation declines, and the hop
falls back to the Python pump; failure to create the later worker duplicates,
or a rejected executor submission, is re-raised instead. The recording steps
emit a bounded `DEBUG` diagnostic with
`cuprum_action="rust_pump_handoff_failed"`, `cuprum_outcome="failed"`, a
`cuprum_phase` naming the step, `cuprum_error_type` holding the exception
class, and `cuprum_errno` when one is available. The `duplicate_writer` and
`executor_submission` phases log on `cuprum._pipeline_streams`; the
`reader_preparation` and `platform_writer_transfer` phases log on
`cuprum._streams_rs`.

A writer that could not be duplicated records the `duplicate_writer` phase,
declines with `duplicate_fds_unavailable`, and counts the
`duplicate_writer_failed` hand-off outcome. Descriptors that could not be
switched to blocking mode write no hand-off record: the hop declines with
`blocking_mode_unavailable`, and `blocking_setup_failed` appears only as the
hand-off outcome counted by the [pump metrics](#pump-metrics). A buffered drain
that fails or is cancelled after the pair is acquired releases the pair,
resumes the reader, and re-raises the original exception. The two cases count
different outcomes: an error raised by the drain counts `drain_failed`, and the
caller's cancellation reaching it counts `drain_cancelled`. A shutdown signal
from a hold observer raised while the acquisition is being published, before
the drain starts, counts `hold_observer_shutdown`, because it is not a drain
failure at all. The hop owns no descriptors past any of these points, so the
counter is the only record that the drain window closed without a submission.

One exception outranks that re-raise. If a pump observer raises a shutdown
signal, such as `KeyboardInterrupt`, while the hold is being released or while
one of those three outcomes is being emitted, the signal propagates and the
original error stays reachable in its `__context__` chain. A signal raised on
the release carries the original error as its immediate `__context__`; if the
outcome observer then raises a distinct signal, that signal propagates with the
release signal as its immediate `__context__`, leaving the original error one
link further down. A signal raised on the release does not lose the outcome: it
is still counted before the signal travels. Shutdown signals must travel, and
the pair has already been released by then, so nothing is stranded. A shutdown
signal raised on the hold release that follows a successful drain and
activation is handled the same way: the activated pair is rolled back —
blocking mode restored, both descriptors closed, the reader resumed — the hop
counts the `submission_abandoned` outcome, and the signal then travels. Every
registered pump observer sees the event before any such signal propagates, so a
metrics hook registered behind the observer that raised still records the
release.

Two setup failures still reach the caller. A rejected executor submission
reports `executor_submission_rejected` and re-raises after rollback, because
every later hop would be rejected the same way. A failure to duplicate
descriptors that Cuprum already owns means descriptor exhaustion, which a
fall-back cannot route around. Both close the writer transport first, so the
downstream stage exits and the failure reaches the caller promptly instead of
waiting for a deadline.

### Counting pump routing decisions

Aggregating debug logs answers "why did this hop fall back?" one record at a
time. To count the same decisions instead, register a pump observer. It is a
separate channel from `sh.observe`: pump events describe an internal routing
decision rather than a command's lifecycle, so they are not `ExecEvent` values
and never reach an observe hook. An `ExecEvent` consumer registered elsewhere
in the process is unaffected.

The channel counts declines, Rust writer-resource hand-off outcomes,
post-cancellation failures, and native-pump cleanup. A successful hand-off
emits a `handoff` event and increments
`cuprum_rust_pump_handoff_total{outcome="submitted"}` once. The same counter
records each failed hand-off outcome once, so it can show both the number of
hops that were submitted successfully and each terminal hand-off failure.

A hand-off also emits two `handoff_hold` events around the window in which it
holds its acquired descriptor pair: one with `PumpEvent.held_delta` set to `1`
before the buffered drain, and one with `held_delta` set to `-1` when the pair
is released. Every settling path releases exactly once, so a consumer that
accumulates the deltas reports the pairs currently held across pending drains
and returns to zero when none are.

#### Cleanup after cancellation

When a pipeline is cancelled mid-hop, the native worker keeps ownership of its
descriptors until it settles, and the caller waits for that cleanup. The pump
channel reports each step:

- `cleanup_started` when the caller begins waiting for the native worker;
- `cleanup_completed` when the worker releases descriptor ownership, with the
  monotonic wait in `PumpEvent.duration_s`;
- `cleanup_grace_expired` when the caller stops waiting, with the time spent in
  `PumpEvent.elapsed_s`;
- `cleanup_deferred` when the worker later settles and its completion callback
  finishes the cleanup.

`ExecutionContext(native_pump_cleanup_grace=seconds)` bounds the caller's wait;
the default is 0.5 seconds. When the grace expires, the caller receives its
original `CancelledError` straight away. The worker's descriptors stay
quarantined until its completion callback closes them, and the paused reader
transport is closed at expiry, while its event loop can still run the close.
The native worker pool is independent of `asyncio.run()` shutdown, so the same
bound holds for `run_sync()`, and a callback that completes after the loop has
closed still releases its descriptors.

To place these steps in a trace, register the same `TracingHook` with both
`sh.observe(hook)` and `observe_pump(hook.record_pump_event)`. The hook adds
`cuprum.cleanup_started`, `cuprum.cleanup_completed`,
`cuprum.cleanup_grace_expired`, and `cuprum.cleanup_deferred` events to the
source stage's open span, found through its `ExecId`. Each event carries the
bounded attributes `operation="native_pump_cleanup"` and `outcome`, plus
`duration_s` or `elapsed_s` in monotonic seconds where they apply.

The token is not added as a trace attribute, and no PID, descriptor number,
command argument, or exception text is emitted. An event without a matching
open span is dropped; cleanup tracing neither changes span status nor ends the
span.

#### Cleanup DEBUG records

Cancellation cleanup also emits `DEBUG` records on the
`cuprum._pipeline_streams` logger. Each record has
`cuprum_action="rust_pump_cleanup"` and
`cuprum_operation="native_pump_cleanup"`, and a `cuprum_outcome` naming the
step:

- `cuprum_outcome="started"` when the wait begins;
- `cuprum_outcome="completed"`, with `cuprum_duration_s`, on normal
  completion;
- `cuprum_outcome="grace_expired"`, with `cuprum_elapsed_s`, when the caller
  stops waiting;
- `cuprum_outcome="deferred"` from the eventual completion callback, emitted
  only after the native worker has released descriptor ownership.

#### Pump metrics

`PumpMetricsHook` takes the same `MetricsCollector` protocol as `MetricsHook`,
so one collector can back both channels:

<!-- tested-example: pump-metrics -->

```python
import sys

from cuprum import Program, ProgramCatalogue, sh
from cuprum.adapters.metrics_adapter import InMemoryMetrics, MetricsHook
from cuprum.adapters.pump_metrics import HeldPairCounterRegistry, PumpMetricsHook
from cuprum.pump_observation import observe_pump

catalogue = ProgramCatalogue.from_programs(sys.executable, name="pump-metrics")
python = sh.make(Program(sys.executable), catalogue=catalogue)
pipeline = python("-c", "print('hello')") | python(
    "-c", "import sys; print(sys.stdin.read(), end='')"
)
metrics = InMemoryMetrics()
registry = HeldPairCounterRegistry()
with (
    sh.observe(MetricsHook(metrics)),
    observe_pump(PumpMetricsHook(metrics, registry=registry)),
):
    result = pipeline.run_sync()
assert result.ok
assert metrics.counters["cuprum_executions_total"] == 2
# Pump counters appear only when a hop reaches the Rust pump decision.
pump_counters = [name for name in metrics.counters if "_rust_pump_" in name]
assert all(name.startswith("cuprum_rust_pump_") for name in pump_counters)
```

| Metric                                         | Labels    | Incremented when                                                 |
| ---------------------------------------------- | --------- | ---------------------------------------------------------------- |
| `cuprum_rust_pump_declined_total`              | `reason`  | a hop fell back from the Rust pump to the Python pump            |
| `cuprum_rust_pump_failed_after_cancel_total`   | none      | a cancelled hop's Rust worker failure was consumed and recorded  |
| `cuprum_rust_pump_cleanup_total`               | none      | native cleanup completed after cancellation                      |
| `cuprum_rust_pump_cleanup_duration_seconds`    | none      | one monotonic duration was observed for completed native cleanup |
| `cuprum_rust_pump_cleanup_grace_expired_total` | none      | caller-facing cleanup grace expired                              |
| `cuprum_rust_pump_cleanup_deferred_total`      | none      | deferred callback cleanup completed                              |
| `cuprum_rust_pump_handoff_total`               | `outcome` | a Rust writer-resource hand-off outcome was reached              |
| `cuprum_rust_pump_held_pairs`                  | none      | a hand-off acquired or released the pair held across a drain     |

_Table 14: Metrics emitted by `PumpMetricsHook`._

`cuprum_rust_pump_held_pairs` is a gauge rather than a counter: it is set to
the number of descriptor pairs currently held across pending buffered drains. A
hand-off sets it one higher on acquisition and one lower on release, and the
release lands on every settling path — submission, activation failure, drain
failure, and cancellation.

Sharing that gauge is an explicit dependency, not process-wide state.
`PumpMetricsHook` takes an optional `registry`. Construct a
`HeldPairCounterRegistry` from `cuprum.adapters.pump_metrics` at the
composition root and pass the same registry to every hook that reports to one
collector: those hooks then share one running total, so a hook registered per
pipeline scope still reports that collector's total held pairs. Passing
`registry=None`, the default, reports no gauge at all — the hook neither
registers itself anywhere nor publishes a private total that a second hook for
the same collector would contradict. Counters and histograms are unaffected
either way, because they need no sharing. Two registries give one collector two
unrelated totals, so every hook reporting to a collector must use the same one.

Keep the registry alive for as long as the count must be. Each registration
ties the hook to the registry through a weak-reference finalizer, so the
registry stays alive while any hook that reports to it lives, and binding it to
a name the caller keeps holds the count even after every such hook has been
collected. A registry created afresh for each hook gives that collector an
unrelated total per hook, and one discarded with a hold still outstanding loses
the hold, so a later release reports a count below zero instead of back at zero.

<!-- tested-example: pump-held-pair-registry -->

```python
from cuprum.adapters.metrics_adapter import InMemoryMetrics
from cuprum.adapters.pump_metrics import HeldPairCounterRegistry, PumpMetricsHook
from cuprum.pump_events import PumpEvent

metrics = InMemoryMetrics()
registry = HeldPairCounterRegistry()
hook = PumpMetricsHook(metrics, registry=registry)
hook(PumpEvent(phase="handoff_hold", held_delta=1))
assert metrics.gauges["cuprum_rust_pump_held_pairs"] == 1.0
hook(PumpEvent(phase="handoff_hold", held_delta=-1))
assert metrics.gauges["cuprum_rust_pump_held_pairs"] == 0.0
```

The same total is shared by a collector that cannot be weakly referenced. If
one event reaches more than one of those hooks — nested `observe_pump`
registrations both receive every event — it moves the total once, so the gauge
counts held pairs rather than hook deliveries. A hook that emits an event of
its own while it is being called reports a separate hold, and that hold moves
the total once as well.

Gauge support is optional. A collector receives this gauge by implementing
`GaugeMetricsCollector` from `cuprum.adapters.gauge_metrics`, a
runtime-checkable protocol that adds one method to the two-method
`MetricsCollector` contract:
`set_gauge(name: str, value: float, labels: Mapping[str, str]) -> None`. `name`
is the metric name, `value` is the level to report — an absolute value, not a
delta added to whatever the collector already holds — and `labels` maps label
names to values, which is empty for `cuprum_rust_pump_held_pairs` because that
gauge carries no labels. The shared counter calls the method while holding its
own count lock, so an implementation should record the value and return; it
must not block. A collector written against only the two methods keeps
receiving the counters and histograms and is skipped for gauges.
`InMemoryMetrics` implements both, and stores the latest gauge value in its
`gauges` mapping, which `reset()` clears.

The cleanup metrics are emitted only when callers register
`observe_pump(PumpMetricsHook(metrics))`. `cuprum_rust_pump_cleanup_total` is
incremented once for every completed native cleanup, and
`cuprum_rust_pump_cleanup_duration_seconds` records one duration observation
for each normal cleanup. The grace-expiry and deferred-cleanup counters each
increment once for their respective outcome. All cleanup metrics are
unlabelled. The `reason` label on the decline counter retains the bounded
cardinality described below.

The `outcome` label on `cuprum_rust_pump_handoff_total` is closed to exactly
`submitted`, `blocking_setup_failed`, `drain_failed`, `drain_cancelled`,
`hold_observer_shutdown`, `submission_abandoned`,
`executor_submission_rejected`, `native_load_failed`,
`buffer_validation_failed`, `platform_writer_transfer_failed`,
`native_io_failed`, `duplicate_writer_failed`, `reader_preparation_failed`,
`prefix_downstream_closed`, and `windows_raw_handle_rejected`. The last value
represents the deliberate Windows raw-handle rejection exposed by the Python
shim. `outcome` is the only label on this counter. Descriptor numbers, Windows
handle values, errno values, exception types, exception messages, and
tracebacks never become metric labels.

The `reason` label takes exactly the values in Table 13, plus `unknown`, and
nothing else. Table 13's values are published as the `RustPumpDeclineReason`
enum and `unknown` as `cuprum.adapters.pump_metrics.UNKNOWN_DECLINE_REASON`, so
a dashboard can enumerate the series it will see:

<!-- tested-example: decline-reason-series -->

```python
from cuprum import RustPumpDeclineReason
from cuprum.adapters.pump_metrics import UNKNOWN_DECLINE_REASON

series = [reason.value for reason in RustPumpDeclineReason] + [UNKNOWN_DECLINE_REASON]
assert "platform_unsupported" in series and series[-1] == "unknown"
```

`unknown` is a guard rather than an outcome: it is what a decline whose reason
is not an enum member would be labelled, and no call site produces one. It is
listed because a dashboard filtering on the enum alone would drop such a
decline silently rather than showing it.

`PumpEvent` is a public dataclass and performs no run-time validation, so a
caller can construct one carrying any object as its `reason`. The hook
therefore checks the value against `RustPumpDeclineReason` before labelling and
degrades anything else to `unknown`; a hand-built event cannot widen the label
domain.

Nothing derived from a descriptor, an argument vector, or an exception reaches
a label, so the series count is fixed. A successful hand-off increments the
handoff counter once with `outcome="submitted"`. The `DEBUG` records above are
unchanged — the counters supplement them rather than replacing them.

> [!NOTE]
> A pump hook that raises is reported on the `cuprum.pump_observation` logger
> at `WARNING` with its traceback, and the hop continues. This differs from
> `sh.observe` hooks, whose exceptions fail the command being observed. The
> difference is deliberate: a misconfigured metrics backend must not be able to
> abort a pipe hop that would otherwise have succeeded.
>
> Only `Exception` instances are suppressed. `SystemExit`, `KeyboardInterrupt`,
> and `asyncio.CancelledError` propagate unchanged, because some emission sites
> run during cancellation unwinding, where a hook must not absorb the
> cancellation the caller asked for. Hooks must be synchronous; one that returns
> an awaitable is reported and its result discarded.

### Build prerequisites for native extensions

Building the optional Rust extension from source, for example on a platform
without a native wheel, needs:

- **Rust 1.88 or later**, including `cargo`, because the crates use
  `edition = "2024"`, the pipe constructor needs `std::io::pipe`, and
  `encoding_rs` declares Rust 1.88. Install the toolchain with
  [rustup](https://rustup.rs/), which provides `cargo` as well.
- **maturin**, the Rust-to-Python build bridge. The project pins
  `maturin==1.15.0`.

From a source checkout, run `maturin develop` inside the target Python
environment to compile the extension and install it there, then confirm it with
`is_rust_available()` as shown in
[Checking the native extension](#checking-the-native-extension). Pure Python
wheels need no Rust toolchain. Contributors should use `make develop` instead;
the [developers' guide](developers-guide.md#building-the-native-extension)
covers that workflow and distributable wheel builds.

### Troubleshooting the native extension

#### No native wheel for this platform

Pre-built native wheels are published for glibc-based Linux (x86_64, aarch64),
macOS (x86_64, arm64), and Windows (x86_64). Each targets the CPython stable
ABI, so one wheel serves CPython 3.12 and every later version. On other
platforms, and on free-threaded CPython builds, `pip install cuprum` installs
the pure Python wheel, which provides the same functionality without Rust
acceleration. To add acceleration anyway, build the extension as described in
[Build prerequisites for native extensions](#build-prerequisites-for-native-extensions).

#### A forced Rust backend raises `ImportError`

With `CUPRUM_STREAM_BACKEND=rust`, pipeline execution raises `ImportError` when
the extension is not installed, instead of silently using the fallback. Check
the installation with `is_rust_available()`, or set `CUPRUM_STREAM_BACKEND` to
`auto` to fall back to the Python pathway automatically.

Cuprum logs a warning on `cuprum._backend` and raises the error before any
stage starts. Catch `ImportError` around the run without setting a pipeline
deadline. A declined native handoff after successful backend selection uses the
Python pump instead.

#### Hops use the Python fallback on Windows

Windows native wheels remain useful even though every pipeline hop there uses
the Python pump: the restriction protects the event loop's overlapped pipe
handles, and `CUPRUM_STREAM_BACKEND=rust` still runs those hops correctly
through the fallback. On other platforms, a hop that falls back records its
reason as described in
[Why a hop fell back to Python](#why-a-hop-fell-back-to-python).

#### Benchmark results show little difference

Small payloads show little difference between the backends, because the
overhead the Rust pump avoids is per chunk. `splice()` acceleration is
Linux-only. Benchmark comparisons report speed-up as `python_mean / rust_mean`,
so values above `1.0x` mean Rust was faster. The
[developers' guide](developers-guide.md#reading-benchmark-results) explains how
to read the full benchmark output.

## Glossary

- **Allowlist:** the set of programs a context permits to run, checked when a
  command runs. The default context permits every program; a scope narrows it.
  The catalogue separately controls which programs can be built into commands.
- **Builder:** the callable that `sh.make()` returns. Calling it with arguments
  produces a `SafeCmd`. Its catalogue is fixed when `sh.make()` is called, so
  the builder still works after the scope that supplied the catalogue exits.
- **Byte mode:** running with `run_bytes()`, `run_bytes_sync()`, or
  `start_bytes()`, so that output is reported as the child's own bytes rather
  than decoded text.
- **Capture:** keeping a child's output on the result as `stdout` and
  `stderr`. On by default; independent of echo.
- **Capture policy:** the rule for how one stream's capture is retained: in
  full, as a bounded tail (`BoundedCapture`), as a bounded head
  (`HeadBoundedCapture`), or spilled to a file (`FileBackedCapture`).
- **Catalogue:** a `ProgramCatalogue`, the set of programs for which builders
  may be created, grouped into projects with metadata. Checked when a builder
  is created. `sh.make()` uses an explicit `catalogue` argument first, then the
  innermost active `scoped(catalogue=...)`, then `DEFAULT_CATALOGUE`; a caller
  outside any catalogue scope still names its application catalogue.
- **Descriptor:** an operating-system handle for an open pipe or file. The Rust
  pump borrows the descriptors of the pipes it connects.
- **Detached launch:** `launch_detached()` or `launch_detached_sync()`, which
  starts a command in its own POSIX session with all three standard streams on
  `/dev/null`, returns a `DetachedLaunch` receipt, and stops owning the child.
  Detachment is never inferred from dropping a handle.
- **Echo:** mirroring a child's output to the parent's streams, or to the
  sinks an `ExecutionContext` names, as it arrives. Off by default.
- **End of file (EOF):** the signal that a pipe's writer has closed and no more
  data will arrive.
- **Executable binding:** a scoped mapping, made with `bind_executable()`, from
  a catalogued program to the file that actually runs, leaving the program's
  catalogue identity unchanged.
- **Execution ID (`exec_id`):** a token shared by every event from one
  execution, used to correlate events with each other and with trace spans.
- **Global interpreter lock (GIL):** the CPython lock that lets only one thread
  run Python code at a time. The Rust pump moves data without holding it.
- **Hop:** one transfer of data from a pipeline stage's stdout to the next
  stage's stdin.
- **Observe hook:** a callable registered with `sh.observe()` that receives
  every `ExecEvent`.
- **Pipeline:** commands joined with `|`, so that each stage's stdout feeds
  the next stage's stdin. Cuprum connects the stages itself; no shell runs.
- **Process ID (PID):** the operating system's number for a running process.
  Numbers are reused, so Cuprum correlates by execution ID instead.
- **Pump:** the component that performs a hop, either in Python or in the
  optional Rust extension.
- **Program:** a `Program`, the typed name of an executable. It is both the
  catalogue's identity for the program and, unless bound, the name the
  operating system runs.
- **Redaction policy:** a `RedactionPolicy`, the literal strings and patterns
  an exporting adapter masks before telemetry leaves the process. Opt-in at
  each destination; it never changes the run itself.
- **Resident set size (RSS):** the memory a process holds in RAM; Cuprum
  reports the child's peak where the platform measures it.
- **Result:** the `CommandResult` a finished run returns, carrying the exit
  code, the captured output, and timing. `ok` is true when the exit code is
  zero.
- **Running-command handle:** the `RunningCommand` that `SafeCmd.start()`
  returns, or the `RunningBytesCommand` that `start_bytes()` returns, which
  owns a started child until it is waited for or stopped.
- **SafeCmd:** a built command — a program plus its argument vector — ready to
  run. Builders produce them; `run()`, `run_sync()`, `run_bytes()`, `lines()`,
  `start()`, and `start_bytes()` execute them, and `launch_detached()` hands
  the started child to the caller.
- **Scope:** a `with scoped(...)` block that narrows the allowlist and can add
  hooks, a timeout, or environment overlays for the code inside it. A
  `scoped(catalogue=...)` scope also activates that catalogue for `sh.make()`
  inside the block.
- **Standard-stream target:** a `StdioTarget`, naming where a child's stdout
  or stderr goes: a pipe Cuprum reads, the parent's stream, a file, or a
  descriptor the caller owns.
- **Stdin stream:** a `StdinStream`, which feeds a child's stdin from an async
  producer one chunk at a time.
