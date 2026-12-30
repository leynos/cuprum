# Cuprum

A typed, async, observable command execution library for Python 3.12+

______________________________________________________________________

## 1. Overview

Cuprum is a Python library for running external commands in a way that is
**type-aware, observable, and concurrency-friendly**, intended as a modern
replacement for ad‑hoc shell scripts and stringly‑typed `subprocess` calls.

It is inspired by libraries like `plumbum` and the `sh` package, but takes a
more opinionated stance on:

- **Compile‑time safety** – use the typechecker and curated builders to
  constrain *what* can be executed and *how* arguments are constructed.
- **Contextual safety at runtime** – scoped allowlists and hooks applied via
  execution contexts, not process‑global switches.
- **Async‑first execution** – support for `asyncio` (and by extension
  structured concurrency) as a first‑class concern.
- **Observability** – logging, tracing, and metrics hooks with structured,
  `logging`‑compatible events, including a principled equivalent of Bash’s
  `set -x`.

The primary target is **utility and automation code** that would otherwise be
implemented as shell scripts or piecemeal `subprocess` usage: deployment
helpers, CI/CD glue, maintenance scripts, administration tools, and service
orchestration logic.

This document describes the intended behaviour and public surface of Cuprum. It
deliberately avoids locking in a specific internal class layout; the goal is to
give implementers a clear, consistent direction rather than a rigid blueprint.

______________________________________________________________________

## 2. Goals and Non‑Goals

### 2.1 Goals

Cuprum aims to:

- Provide a **safe, explicit default API** for running commands:
  - commands are identified by curated `Program` values, not arbitrary strings;
  - high‑level code calls *builders* rather than assembling argv by hand.
- Offer a **tiered interface**:
  - a low‑level core for fine‑grained control over execution, I/O, and
    environment;
  - a high‑level `sh` facade that makes common scripting patterns concise and
    safe.
- Support **asynchronous execution and structured concurrency**:
  - single commands and pipelines must be awaitable;
  - cancellation must terminate subprocesses cleanly.
- Provide **tee‑style output handling** as a first‑class feature:
  - echo to terminal or logger while capturing for later processing.
- Integrate with **Python’s logging ecosystem** and observability stacks:
  - structured events for command start/finish/output;
  - pluggable hooks for metrics and tracing.
- Make unsafe patterns **visibly unsafe**:
  - dynamic / unchecked commands live in a separate namespace or type;
  - widening allowlists and bypassing builders is possible but explicit.

### 2.2 Non‑Goals

Cuprum does *not* aim to:

- Become a full shell replacement (no general shell grammar, globbing,
  conditionals, etc.).
- Automatically discover every executable on a system or generate builders from
  `$PATH`.
- Encode full pipeline structure or shell semantics in the type system.
- Provide remote execution, SSH orchestration, or process supervision beyond a
  single host.

Cuprum is a **local command runner** with a strong bias towards clarity and
safety, not a general-purpose shell framework.

______________________________________________________________________

## 3. Problems with Existing Approaches

Python’s `subprocess` module is powerful but low-level. In practice, code
frequently runs into the following issues:

1. **Stringly APIs and shell injection risk**

   - Ad‑hoc calls like `subprocess.run(f"rm -rf {user_input}", shell=True)` are
     compact but fragile and dangerous.
   - Even when `shell=False` is used, `argv` strings are manually constructed
     across the codebase with little centralization or validation.

2. **No compile‑time structure**

   - Every command is just a `list[str]` or a bare `str`; type checkers cannot
     distinguish `"git"` from `"rm"`, or a path from a ref.
   - There is no way to encode at the type level “this function can only run
     `git status`, not arbitrary commands”.

3. **Awkward output handling**

   - The standard APIs force a choice between
     `check_output`/`run(..., capture_io=True)` (capture but no streaming)
     and letting the process inherit `stdout`/`stderr` (streaming but no
     capture).
   - Implementing tee‑like behaviour requires manual threads or async loops.

4. **Limited observability**

   - There is no standard way to log or trace *which commands* are executed and
     *how* (arguments, cwd, env diffs, timings).
   - Bash’s `set -x` has no direct analogue; developers often print commands
     manually, inconsistently.

5. **Async and structured concurrency are tedious**

   - `asyncio.create_subprocess_exec` exists but requires significant plumbing
     to handle I/O, cancellation, and error propagation.
   - Spawning multiple commands concurrently and tying them into an
     application’s lifecycle is repetitive and error‑prone.

6. **Globals and hidden state**

   - Many wrappers (including innocent ones) rely on module‑global
     configuration and side effects that are hard to reason about in concurrent
     or test scenarios.

Cuprum is designed explicitly to address these issues.

______________________________________________________________________

## 4. Design Principles

Cuprum’s behaviour is guided by a small set of principles:

### 4.1 Compile‑Time First, Runtime as Backstop

Wherever possible, Cuprum pushes safety into **static structure**:

- commands are represented by a `Program` NewType rather than arbitrary strings;
- arguments with special semantics (filesystem paths, git refs, patterns) are
  represented by their own NewTypes or builder types;
- high‑level code calls command builders that assemble argv in one place.

Runtime checks (allowlists, hooks, argument validation) still exist, but are
treated as **defence in depth**, not the primary enforcement mechanism.

### 4.2 Explicit and Non‑Magical

Magic APIs such as `from sh import grep` or `sh.ls` implicitly bound to
whatever is on `$PATH` are avoided in the core design:

- the primary way to obtain a command is `sh.make(program)` where `program` is
  a `Program` defined in curated code;
- optional syntactic sugar may exist, but only after explicit registration, and
  never via implicit PATH introspection.

This improves readability, type‑checking, and auditability.

### 4.3 Contextual Safety, not Process‑Global Knobs

Cuprum maintains a per‑execution **context** backed by a `ContextVar`. A
context holds:

- the current allowlist of permitted `Program` values;
- the catalogue activated by the innermost `scoped(catalogue=...)`, if any,
  which `sh.make` resolves builders against;
- the registered pre‑ and post‑execution hooks;
- configuration related to logging and observability.

Contexts can be **nested** (via context managers) and are **scoped** to logical
tasks (threads and async tasks), rather than a single process‑global state.
This makes it possible to:

- enforce different policies in different subsystems;
- write tests that adjust Cuprum’s behaviour without affecting other tests;
- enable debugging hooks or tracing for a specific block of code.

### 4.4 Async‑First, with Sync Parity

Cuprum is built on top of `asyncio` (or a compatible abstraction) and treats
asynchronous execution as the default. Every operation should have:

- an **async** method (`await cmd.run()`, `await pipeline.run()`), and
- a **sync** convenience method (`cmd.run_sync()`) that creates and owns a
  fresh event loop. Because it owns that loop, it cannot run while another loop
  is running in the same thread; a call from a coroutine raises
  `RunningEventLoopError`, which names the async method to await instead.

This ensures Cuprum integrates cleanly with async applications while remaining
usable from simpler scripts.

### 4.5 Observability as a First‑Class Concern

Command execution is an important part of a system’s behaviour. Cuprum exposes
**structured events** for:

- command planning (intention to run);
- command start (including resolved argv, cwd, env diff, pid);
- stdout/stderr output (optional, per line or per chunk);
- command completion (exit status, duration).

Users can attach hooks that:

- log these events via `logging`;
- emit metrics or traces;
- perform custom auditing.

This is the analogue of `set -x`, but integrated with modern observability
tooling.

______________________________________________________________________

## 5. Conceptual Model

### 5.1 `Program` – identifying executables

A `Program` is a small, nominal type describing an executable Cuprum may run:

```python
from typing import NewType

Program = NewType("Program", str)
```

Projects define their own curated set of programs in modules that are easy to
review, e.g.:

```python
# cmds.py
from cuprum import Program

LS = Program("ls")
GREP = Program("grep")
GIT = Program("git")
```

Higher‑level code imports these names instead of sprinkling raw strings
throughout the codebase. This is both a readability and safety device:
grep‑and‑replace, review, and static analysis become easier.

#### 5.1.1 Catalogue metadata

A `ProgramCatalogue` defines the curated allowlist that guards the safe command
surface. Each entry belongs to a `ProjectSettings` record that holds:

- `programs`: curated `Program` values owned by the project;
- `documentation_locations`: runbooks or background docs for reviewers and
  operators, defaulting to an empty tuple;
- `noise_rules`: output patterns downstream loggers may drop to cut chatter,
  defaulting to an empty tuple.

`ProgramCatalogue.from_programs()` builds the single-project catalogue that a
standalone script needs — a project owning the given programs, named after
their base names unless the caller supplies one — without requiring the caller
to state `ProjectSettings` and the `ProgramCatalogue(projects=(...))` wrapper.
`ProgramCatalogue.from_project()` supplies the same convenience when the caller
already holds a complete `ProjectSettings` record. Multi-project catalogues
continue to use the explicit form so that ownership of each program is stated.

Cuprum ships with `DEFAULT_CATALOGUE`, anchored by the `core-ops` project and
extended with project-specific metadata. The catalogue rejects unknown
executables via `UnknownProgramError`, making the allowlist the default gate.
Downstream services (for example, logging hooks) can read the
`visible_settings` property to obtain the cached, read-only mapping of project
names to settings without mutating the catalogue. Property access is preferred;
the former `visible_settings()` call remains a compatibility path during the
next-minor migration and returns the same mapping.

#### 5.1.2 Executable bindings

A `Program` names a *logical* program. It is the catalogue's identity for the
program, the key policy is written against, and the label telemetry carries —
but it is also, by default, the string handed to the operating system as
`argv[0]`. Those two roles coincide for a script that runs whatever `ls` the
`PATH` resolves, and diverge as soon as a project needs to run a pinned
absolute path, a virtual-environment executable, or a controlled replacement in
a test.

`bind_executable(program, path_or_resolver, *, allow_relative=False)` supplies
the second role without disturbing the first. Inside the scope it opens, the
logical `program` executes the bound executable; the identity used for
allowlisting, project metadata, and telemetry stays the logical `Program`. The
arguments may be a path (validated at construction) or a zero-argument
resolver, evaluated once per execution at spawn time. Nesting composes: an
inner binding for a program overrides the outer one for the inner scope alone,
and bindings for other programs are left intact.

Two authorities stay separate, and the separation is the design's point:

- The **allowlist** decides which logical programs may run at all. A binding
  never widens it. Binding an unlisted program and running it still raises
  `ForbiddenProgramError`, and the binding's resolver is never called.
- A **binding** decides only which executable a *permitted* program runs.
  Resolution therefore happens strictly after allowlist enforcement, so a
  refused command never starts a resolver that might have side effects.

Because resolution happens after enforcement and once per execution, the
resolved string is the same value the child was started with and the value
published on the lifecycle events. `CommandResult.resolved_path` and
`ExecEvent.resolved_path` are `None` for an unbound program, which is what lets
a consumer distinguish "ran under its catalogued name" from "a binding named
something else".

##### What a resolver returns, and what it reports when it fails

A resolver is typed as returning `str`, and that contract is enforced rather
than assumed. `None` is the sentinel the execution layer reads as *unbound*, so
a resolver returning it would send the child to the catalogued name instead — a
different executable, and an accidental substitution indistinguishable from a
deliberate fallback. Since every other substitution in this feature is
deliberate, the accidental one must not be reachable: `resolve_binding` raises
`TypeError` for any non-`str` result rather than passing it through.

A resolver that raises is reported as `ExecutableResolutionError`, which names
the logical program and chains the resolver's own exception as `__cause__`. A
resolver generally consults state that may legitimately be absent — a virtual
environment that was never created, a toolchain that is not installed — and
each of those is a failure of the *binding*, so it is reported as one. Letting
the underlying exception escape would present a path the caller never
configured as though it were part of the contract, and would leave a caller
filtering on `FileNotFoundError` unable to distinguish a missing bound tool
from a missing system file. The error subclasses `RuntimeError`, and a resolver
that raises `ExecutableResolutionError` itself is propagated unchanged rather
than wrapped a second time.

`ExecutableResolutionError` is exported from the package root beside
`UnknownProgramError` and `ForbiddenProgramError`, and `cuprum.sh` re-exports
it next to `UnknownProgramError` as well. The three answer one question — why
did this command not reach the point of starting a child? — even though each is
raised by a different layer. A caller that classifies preparation failures
catches them together, and forcing it to learn which module each name lives in
would be a discovery cost with no behavioural payoff. Importing all three from
`cuprum` is the intended route; `ForbiddenProgramError` is not bound on
`cuprum.sh`, so a facade-only importer takes that one from the package root.
The definition remains in `cuprum.executable_binding`, which stays importable,
so neither import path loses identity.

##### Path intent and the resolution namespace

An executable string is selected in one of two namespaces, and the spelling
chooses which. An **explicit path** — anything carrying a directory component
(`./tool`, `bin/tool`) or an absolute path — names a file the operating system
executes directly; it is never looked up on `PATH`. A **bare name** (`tool`) is
an intentional platform lookup. This distinction is an invariant of the
feature, not an incidental detail: a binding is an intentional mapping from a
logical catalogue identity to an executable, so accidental substitution by a
same-named `PATH` executable is as unacceptable as the resolver-returns-`None`
substitution the module already refuses.

The invariant is established where the intent is still legible — in the raw
string, before any lossy `pathlib` normalization, since
`PurePath("./tool").as_posix()` is `"tool"`.
`executable_path("./tool", allow_relative=True)` therefore returns `"./tool"`,
and the intent-preserving normalizer in `cuprum.executable_intent` re-attaches a
`./` prefix to any explicit relative path whose normalized form lost its
directory component. A bare name is left bare. Directory spellings — `"."`,
`"./"`, and a trailing separator such as `"tool/"` — are refused with a
classified rejection rather than collapsed to a searchable bare name.

`resolve_binding` then preserves the namespace at the spawn boundary. An
absolute path is returned unchanged. An explicit relative path is anchored at
the execution directory when one is supplied, and otherwise returned verbatim:
its separator is what stops the operating system from treating it as a bare
name, so the child resolves it against its inherited directory and never on
`PATH`. A bare name keeps its existing contract — anchored at a supplied
directory, and otherwise handed to the platform, including on `PATH`. A foreign
drive-letter spelling on a POSIX host carries no POSIX separator, so it is
anchored against the working directory rather than passed through, which makes
the lookup fail closed instead of finding an unrelated executable. A `cwd` of
`"."` would compose an explicit path down to a bare name the same way; the
helper keeps the explicit spelling instead, so the invariant holds even off the
execution path, which always supplies an absolute anchor.

The pure resolver is deliberately not made absolute for a relative execution
directory: its documented contract is a verbatim join, the execution path
already supplies an absolute `_execution_cwd`, and splitting the two keeps the
single-anchoring guarantee falsifiable on its own. A path-like input is defined
by the representation it actually exposes through `os.fspath`; `Path("./tool")`
has already discarded the marker, so it is an intentional bare name at this
boundary, and a caller requests local-path intent by passing the `"./tool"`
`str` or an absolute path.

##### Resolution and its limits

Validation of an `ExecutablePath` is **advisory**. Construction is purely
syntactic: it checks the shape of the string (it is non-empty, absolute unless
`allow_relative=True`, carries no NUL or `..` segment, and names a file rather
than a directory) and consults the filesystem not at all, so a path may be
validated and bound before the file it names exists. The optional filesystem
probe is separate and opt-in: callers that want an early warning invoke
`advisory_path_rejection`, which reports an obviously unusable path via an
existence check, a regular-file test, and an `os.access` execute-bit probe.
That probe is itself partial, skipping bare names (whose `PATH` resolution
Cuprum does not replicate) and the whole check on Windows, where the execute
bit is not part of a file's identity. No step, alone or combined with the
other, guarantees that the file executed later is the file inspected:

- the path may be replaced, renamed, or re-pointed by a symlink between the
  check and the `exec`, a time-of-check-to-time-of-use (TOCTOU) window that no
  amount of pre-checking closes;
- the underlying file may be modified in place;
- the `os.access` result reflects the *effective* user's permissions at the
  moment it runs, which may differ from the child's if privileges change.

Closing the window properly requires holding a descriptor across the spawn and
`exec`-ing it directly (`O_PATH` plus `fexecve`), which the current async
subprocess machinery does not expose. Cuprum therefore documents the boundary
rather than claiming a guarantee it cannot make: filesystem ownership, write
permissions on the bound path, and read-only deployment where binaries must not
change are the **operator's responsibility**. A deployment that must be certain
which bytes ran should make the bound path unwritable to the executing user and
mount it read-only, rather than relying on the construction-time check.

### 5.2 Safe vs Dynamic Commands

Cuprum distinguishes between:

- **`SafeCmd`** – commands created from curated `Program` values and typed
  argument builders;
- **`DynamicCmd`** – commands constructed directly from arbitrary argv (user
  input, legacy integration).

The public “safe” API produces `SafeCmd` instances. The `cuprum.unsafe`
namespace exposes functions that construct `DynamicCmd` for the rare cases
where arbitrary composition is required.

High‑level facilities (pipelines, context‑scoped allowlists, etc.) are
optimized for `SafeCmd`. `DynamicCmd` can be adapted into these facilities, but
doing so is visually explicit and reviewable.

### 5.3 Execution Context

An execution context (`CuprumContext`) contains the current configuration for
command execution in a logical scope:

- **allowlist:** `frozenset[Program]` – which programs are permitted;
- **before hooks:** a list/tuple of callbacks invoked prior to execution;
- **after hooks:** callbacks invoked after completion;
- **output hooks (optional):** callbacks observing stdout/stderr lines;
- **runtime defaults:** optional execution defaults (for example, a scoped
  timeout) applied when a call does not supply explicit runtime overrides.

Internally, a `ContextVar[CuprumContext]` holds the current context. Public APIs
(`sh.allow`, `sh.before`, `sh.scoped`) update this context in a controlled way.

Each `scoped()` entry derives its context from the context active at entry,
then restores that exact parent on exit. The context-state module holds an
immutable last in, first out (LIFO) stack of `(manager, token)` entries in a
`ContextVar`. This lets one manager be reused sequentially or nested without
sharing mutable token state, and keeps concurrent async task entries isolated.
An out-of-order, foreign-manager, or foreign-context exit raises `RuntimeError`
before changing either context.

For screen readers: The diagram shows a scope manager moving from prepared to
active on entry. It permits nested or repeated entry. An inner LIFO exit
restores the outer active context. An outermost LIFO exit restores the prepared
state. An out-of-order, foreign-manager, or foreign-context exit by an active
manager reports an error and leaves the active context unchanged. Calling
`__exit__()` on a prepared manager while another scope is active is also
rejected; the manager, entry stack and active context remain unchanged.

```mermaid
stateDiagram-v2
    [*] --> Prepared: scoped(config)
    Prepared --> Active: __enter__()
    Active --> Active: nested or reused __enter__()
    Active --> Active: inner __exit__() in LIFO order
    Active --> Prepared: outermost __exit__() in LIFO order
    Active --> Error: out-of-order, foreign-manager, or foreign-context __exit__()
    Prepared --> Error: unmatched __exit__() during another active scope
    Error --> Active: context unchanged
    Error --> Prepared: manager and context unchanged
    Prepared --> [*]
```

*Figure 1: Scope-manager lifecycle: preparation, entry, nested reuse and LIFO
restoration.*

Scope lifecycle records use `DEBUG` for entry and successful exit, and
`WARNING` for a rejected exit. Their structured fields identify the operation,
transition, outcome, restriction state and allowlist cardinality. They omit
manager representations, restoration tokens and program names.

These checks guard different boundaries. Entry-time narrowing prevents a
preconstructed scope manager from widening the context it enters. Deferred
line-stream authorization runs on the first pull because `SafeCmd.lines()` does
not spawn until then; it checks the context of the task that consumes the
stream. Keep both checks so an earlier, broader manager or prepared stream
cannot evade the context active when execution begins.

### 5.4 Hooks

Cuprum supports three “levels” of hooks, all backed by the same underlying
mechanism:

- **Context‑wide hooks:** registered via `sh.before` / `sh.after`, affecting
  all commands in the current context.
- **Scoped hooks:** registered via context managers (`with sh.before(...):`,
  `with sh.scoped(ScopeConfig(before=[...])):`), active only in a block.
- **Per‑command hooks:** attached to a specific `SafeCmd` instance
  (`cmd.before(...)`, `cmd.after(...)`).

All registrations return a `HookRegistration` object with:

- `.detach()` – to remove the hook from the current context; and
- context manager methods – so `with sh.before(hook): ...` is equivalent to
  register‑for‑block.

Allowlist modifications use an analogous mechanism, returning
`AllowRegistration` objects that can also be used as context managers.

______________________________________________________________________

## 6. Public API Surface

Cuprum’s public surface is divided into three layers:

- `cuprum.core` – low‑level primitives (`Program`, base command types, result
  objects);
- `cuprum.sh` – high‑level facade for safe command execution and context
  manipulation;
- `cuprum.unsafe` – explicitly marked, less‑safe constructors for
  dynamic/legacy usage.

### 6.1 Core Types (conceptual)

> **Note:** Names here are illustrative; implementers may adjust module/class
> names as long as the behaviour matches.

#### 6.1.1 `Program`

Nominal identifier for an executable, as described above:

```python
Program = NewType("Program", str)
```

#### 6.1.2 `SafeCmd`

Represents a prepared command instance that, when run, yields a value (e.g.
`str`, `bytes`, or a user type):

- constructed from a `Program` and arguments;
- carries execution options (cwd, env overrides, timeout, echo options);
- exposes both async and sync run methods.

For implementation cohesion, `SafeCmd` inherits its byte-mode entry points from
the private `_BytesEntryPoints` mixin in `cuprum/sh/bytes_entry_points.py`.
That mixin groups `run_bytes` and `run_bytes_sync` with their byte-specific
execution helpers; it is not a general command base or an extension point for
other command classes.

Typing sketch (run implementations omitted):

```python
class SafeCmd:
    program: Program
    argv: tuple[str, ...]  # not including program name

    def before(self, hook: BeforeHook) -> "SafeCmd": ...
    def after(self, hook: AfterHook) -> "SafeCmd": ...

    @overload
    async def run(
        self,
        *,
        output: None = None,
        timeout: float | None = None,
        context: ExecutionContext | None = None,
        stdin: StdinSource | None = None,
    ) -> CapturedResult: ...
    @overload
    async def run(
        self,
        *,
        output: RunOutputOptions,
        timeout: float | None = None,
        context: ExecutionContext | None = None,
        stdin: StdinSource | None = None,
    ) -> CommandResult: ...
    @overload
    async def run(
        self,
        *,
        output: RunOutputOptions | None,
        timeout: float | None = None,
        context: ExecutionContext | None = None,
        stdin: StdinSource | None = None,
    ) -> CommandResult: ...
    async def run(
        self,
        *,
        output: RunOutputOptions | None = None,
        timeout: float | None = None,
        context: ExecutionContext | None = None,
        stdin: StdinSource | None = None,
    ) -> CommandResult: ...
    @overload
    def run_sync(
        self,
        *,
        output: None = None,
        timeout: float | None = None,
        context: ExecutionContext | None = None,
        stdin: StdinSource | None = None,
    ) -> CapturedResult: ...
    @overload
    def run_sync(
        self,
        *,
        output: RunOutputOptions,
        timeout: float | None = None,
        context: ExecutionContext | None = None,
        stdin: StdinSource | None = None,
    ) -> CommandResult: ...
    @overload
    def run_sync(
        self,
        *,
        output: RunOutputOptions | None,
        timeout: float | None = None,
        context: ExecutionContext | None = None,
        stdin: StdinSource | None = None,
    ) -> CommandResult: ...
    def run_sync(
        self,
        *,
        output: RunOutputOptions | None = None,
        timeout: float | None = None,
        context: ExecutionContext | None = None,
        stdin: StdinSource | None = None,
    ) -> CommandResult: ...

    def __or__(self, other: "SafeCmd") -> "Pipeline": ...
```

The overloads above describe the public typing surface; the implementations
remain annotated as returning `CommandResult`. Calls with omitted `output` or
`output=None` are typed as returning `CapturedResult`. An explicit
`RunOutputOptions` value, or a variable typed `RunOutputOptions | None`, returns
`CommandResult` statically because those values can disable capture. At
runtime, a direct single-command run with default text capture constructs
`CapturedResult`, whose streams are `str` and use `""` for empty output. An
explicit `RunOutputOptions(capture=True)` call also constructs
`CapturedResult`, though its static type remains `CommandResult`. Call
`CommandResult.require_captured()` to check and narrow it: an already narrowed
result is returned unchanged, two present text streams produce a captured copy,
and an unavailable stream raises `ValueError`. This also prevents an uncaptured
diagnostic from being silently replaced with `""`. The decision and its
compatibility limits are recorded in
[ADR-024](adrs/adr-0024-captured-command-output-types.md).

`CapturedResult` is constructed only when both settled payloads are decoded
text. A run that captures one stream and not the other, or whose
`FileBackedCapture` spilled a stream to a file, reports those payloads and the
capture records on an ordinary `CommandResult`: a spilled stream's text is at
the record's `path` rather than in the payload, and the narrowed class cannot
say so without inventing an empty string. A default `RunOutputOptions()` run
captures both streams in full, so it is unaffected; the restriction and its
consequences are recorded in
[ADR-026](adrs/adr-0026-narrowed-results-only-for-complete-text-capture.md).

The `RunOutputOptions | None` overload accepts variables that may hold either
explicit options or `None` and returns `CommandResult`. Its broader return type
reflects that capture may be disabled by the options value.

#### 6.1.3 `DynamicCmd[Out]`

Similar shape to `SafeCmd`, but constructed from raw argv. Only created through
`cuprum.unsafe` or deliberate adapters.

#### 6.1.4 `Pipeline`

Represents a pipeline of commands connected via stdin/stdout:

```python
class Pipeline:
    parts: tuple[SafeCmd, ...]

    async def run(
        self,
        *,
        # capture: final stage stdout and all stderr; echo: tee to sinks.
        output: RunOutputOptions | None = None,
        timeout: float | None = None,
        context: ExecutionContext | None = None,
    ) -> PipelineResult: ...
    def run_sync(
        self,
        *,
        output: RunOutputOptions | None = None,
        timeout: float | None = None,
        context: ExecutionContext | None = None,
    ) -> PipelineResult: ...
```

`Pipeline.run` / `run_sync` share the `output: RunOutputOptions` calling
convention with `SafeCmd.run` / `run_sync`. The flat `capture` / `echo` keyword
arguments remain accepted for backwards compatibility but are deprecated and
emit a `DeprecationWarning`. Supplying both `output=RunOutputOptions(...)` and
legacy `capture` / `echo` flags in the same call raises `ValueError`, because
the intended output behaviour would be ambiguous.

The shipped class is non-generic. Section 8.2.2 proposes typed joins on a
separate surface.

#### 6.1.5 `PipelineResult`

Pipelines return a structured result, so callers can inspect per-stage exit
metadata alongside the final output:

```python
@dataclass(frozen=True, slots=True)
class PipelineResult:
    stages: tuple[CommandResult, ...]
    failure_index: int | None

    @property
    def captures(self) -> tuple[CapturedStream, ...]: ...  # final stage only

    @property
    def failure(self) -> CommandResult | None: ...

    @property
    def final(self) -> CommandResult: ...

    @property
    def stdout(self) -> str | None: ...
```

Contract notes:

- When output capture is enabled (`RunOutputOptions(capture=True)`, the
  default), the final stage stdout and every stage's stderr are strings unless a
  `FileBackedCapture` spilled that stream to a file; a spilled text stream is
  `None`, because text mode never reads a spill back. `PipelineResult.stdout`
  contains the final stage stdout.
- Interior stage stdout is still `None` because it is sent directly to the next
  process. `require_captured()` succeeds on the final stage only when both of
  its text payloads are present, and raises `ValueError` for an interior stage
  and for a final stage whose text stream spilled to a file.
- When capture is disabled (`RunOutputOptions(capture=False)`),
  `PipelineResult.stdout` is `None`. The same field is `None` when the final
  stage's stdout was spilled to a file; on a library-produced pipeline the
  final stage's `captures` record tells the two apart.
- `captures` reports the final stage's records: its stdout and its stderr.
  Interior stdout is relayed to the next stage rather than captured, so it has
  no record anywhere; an interior stage's stderr, when that stage captures it,
  is reported on the stage's own `stages[i].captures`, which is where a caller
  inspecting every stage's stderr reads it. An uncaptured stream contributes no
  record at all, so `stages[i].captures` is empty for a stage that captured
  neither stream. A caller reading only `PipelineResult.captures` sees the
  final stage alone. The policy for a stream therefore bounds what the *result*
  keeps and never what a stage hands downstream.
- `PipelineResult.failure_index` records the first observed non-zero exit,
  even when no termination follows. Section 8.2 describes the ordering rule.

`TimeoutExpired.output` and `stderr` remain `str | bytes | None` and may
contain partial output. A timeout can stop a child before its streams have been
fully drained, so timeout exceptions do not use `CapturedResult`.

#### 6.1.5a Shared typed output views

Both result families expose one typed, non-owning view over their streams, so
an adapter can read a text result and a byte result through the same operations
without branching on the concrete class:

```python
@dataclass(frozen=True, slots=True)
class StreamOutput[T]:
    value: T | None
    capture: CapturedStream | None

    def require_value(self) -> T: ...
    def value_or(self, default: T) -> T: ...
    def as_text(
        self, *, encoding: str = "utf-8", errors: str = "replace"
    ) -> "StreamOutput[str]": ...


@dataclass(frozen=True, slots=True)
class OutputStreams[T]:
    stdout: StreamOutput[T]
    stderr: StreamOutput[T]

    def require_values(self) -> tuple[T, T]: ...
    def as_text(
        self, *, encoding: str = "utf-8", errors: str = "replace"
    ) -> "OutputStreams[str]": ...
```

`CommandResult.streams` and `CapturedResult.streams` are `OutputStreams[str]`;
`BytesCommandResult.streams` is `OutputStreams[bytes]`. The views live in
`cuprum.sh.output_views`. `cuprum.sh.partial_output_views` holds
`project_partial_outputs`, which applies the same normalization to the two
independently typed fields a `TimeoutExpired` carries, and `TextDecoding`, the
codec-and-error policy value it takes so the decode choice travels as one
parameter.

The contract is deliberately narrow.

- A view is built on each access from the payloads and records the result
  already holds. It adds no dataclass field, no cache, no payload copy, and no
  cleanup duty. Reading `.streams` opens, stats, materializes, and deletes
  nothing, so a result's equality, layout, and spill-file lifetime are
  unaffected.
- The operations are inline operations. `require_value` and `require_values`
  check presence alone and preserve an empty payload; `value_or` substitutes
  only for `None`; `as_text` decodes retained bytes under an explicit codec and
  returns text and absence untouched. None of them reads a file or asserts that
  a capture was complete. A bounded capture stays present and short, and a text
  spill stays absent, both reported by the record beside the payload.
- A capture record is provenance, not proof of capture. A hand-built public
  result may carry a payload with `captures=()`, an uncaptured stream
  contributes no record, and a recorded path does not guarantee a readable
  file. The view reports the record it was given and invents no more precise
  absence.
- Text projection decodes the bytes the run retains. It cannot recreate a native
  text run after truncation, cannot recover original bytes from a string, and
  never re-applies a codec to text. The codec name is validated whenever bytes
  are decoded. An error-handler name is consulted only when a decode fails, so
  an unknown handler escapes notice on decodable bytes in a normal run; CPython
  validates handler names eagerly, and so raises earlier, under development mode
  (`-X dev`) and in debug builds.
- The generic is invariant where `T` is consumed by `value_or(default: T)`. A
  union of the two result families reaches one `OutputStreams[str]` through
  `as_text`; no cast, `Any`, or widened field is required of the caller.

#### 6.1.5b Typed output and settlement (proposed)

[RFC 0004][output-contract] proposes the following v0.3.0 boundary. Section
6.1.5a remains the shipped inline contract. The accepted capture and
owned-reader decisions remain in force. [Roadmap §18][output-plan] requires
explicit decision records before changing those guarantees.

A command produces ordered byte chunks per pipe. A single pump forwards
mandatory data under credit, retains raw bytes under a separate policy and
offers optional presentation independently. A bounded suffix is suitable for
diagnostics even when parsing the entire output would fail. A spill changes the
backing store for both text and byte consumers. Only an explicit read
materializes it. Borrowers replay within the owning scope or transfer a file
before exit.

For example, inside an async function with a permitted `SafeCmd` named `cmd`,
this proposed operation checks both execution and capture before parsing. The
read enforces independent byte and character limits.

```python
from cuprum import output

async with output.open_run(
    cmd, stdout=output.full(), stderr=output.tail(max_bytes=4096)
) as run:
    report = await run.run()
    stage = report.final
    assert isinstance(stage, output.ProcessOutcome)
    if not report.ok:
        raise RuntimeError(report.failure_index)
    projection = await stage.stdout.aread_text(max_bytes=128, max_chars=32)
    count = int(projection.text)
```

[Heterogeneous composition][output-flow] uses the same stream facts. A
`Source[bytes]` can feed a `Filter[bytes, str]` that frames strict UTF-8 lines.
A parser can then produce records. A `Collector[Record, Summary]` closes the
chain to `Flow[Summary]`. The [worked examples][output-cases] show the explicit
inverse serializer and a command-only migration path. No pipe accepts Python
objects directly.

The terminal acknowledgement drives completion alongside both EOFs, reaping and
task cleanup. A child exit cannot authorize truncating a mandatory queue. Keep
the existing owned handle's release behaviour for observation. A
`Settlement[Summary]` reports process and host dispositions separately. Only
complete successful delivery publishes `Value(summary)`. A deadline raises with
partial evidence even if diagnostics decode cleanly.

[output-contract]: rfcs/rfc-0004-typed-stream-output-and-result-contracts.md
[output-plan]: roadmap.md#18-typed-output-and-settlement
[output-flow]: https://github.com/leynos/cuprum/pull/856
[output-cases]: rfcs/rfc-0004-typed-stream-output-and-result-contracts.md#7-public-contract-examples

#### 6.1.6 Byte-exact results

`SafeCmd.run_bytes` / `run_bytes_sync` and the matching `Pipeline` methods
report the same execution through a second, parallel pair of result classes
rather than by widening the text ones:

```python
@dataclass(frozen=True, slots=True)
class BytesCommandResult:
    program: Program
    argv: tuple[str, ...]
    exit_code: int
    pid: int
    # Captured bytes; b"" when captured and empty, and None when the stream was
    # not captured or a spilling FileBackedCapture could not be read back.
    stdout: bytes | None
    stderr: bytes | None


@dataclass(frozen=True, slots=True)
class BytesPipelineResult:
    stages: tuple[BytesCommandResult, ...]
    failure_index: int | None

    @property
    def final(self) -> BytesCommandResult: ...

    @property
    def stdout(self) -> bytes | None: ...
```

The fields, defaults, and helpers mirror `CommandResult` and `PipelineResult`
exactly; only the captured-output fields differ, so a caller that switches
entry point switches the static type of what it reads rather than the shape of
the record. Both are exported from `cuprum` and `cuprum.sh`. A byte run is not
a separate runner: it is an ordinary run carrying `capture_bytes` on its
resolved state, and it recomputes no measurement. Text mode remains the
default, and text results are byte-for-byte what they were before byte mode
existed.

The two classes rather than one generic result is a deliberate trade. A single
`CommandResult[str | bytes]` would make every consumer of an ordinary text run
narrow a payload that can only be text, and it would let a mode/payload
mismatch reach a caller as a replacement character instead of an error. The
separation instead puts the guarantee in the type, and
`cuprum._result_assembly._require_bytes` / `_require_text` re-take it at the
one seam where a shared drain widens the payload.

Byte mode preserves the child's bytes exactly, so no encoding applies to a
capture. The invariants that follow from that:

- Captured output is the child's bytes untouched; invalid UTF-8 and embedded
  NUL survive the round trip.
- A captured but empty stream is `b""`. `None` means the stream was not
  captured, or a spilled `FileBackedCapture` could not be read back; on a
  library-produced result the stream's `captures` record reports
  `storage_failed` and the two are told apart there, while a caller-built
  result may omit records regardless of payload. Text mode draws the same
  `""`/`None` distinction, widened by the fact that it never reads a spill
  back, so every spilled stream reports `None`.
- Timeout and cancellation partial output is byte-preserving: the bytes read
  before the deadline are returned rather than decoded under a possibly wrong
  encoding.
- `on_line` observes decoded text, so a caller-supplied callback is refused
  before anything spawns rather than silently half-honoured. Observer and echo
  views still receive replacement-decoded text, because a view must not end the
  run it observes.
- `stdin`, sink handling, and registered `sh.observe()` hooks behave exactly as
  they do in text mode.

`ExecEvent.capture_mode` names which of the two a run used, so telemetry can
distinguish them; see [execution events](#71-execution-events) below and
[ADR-007](adrs/adr-0007-subprocess-execution-module-boundaries.md).

### 6.2 `cuprum.sh` – Safe Facade

The `sh` facade provides the main entry point for safe usage.

#### 6.2.1 Creating commands

The primary constructor is
`sh.make(program: Program, *, catalogue: ProgramCatalogue | None = None) ->
SafeCmdBuilder`:

```python
from cuprum import RunOutputOptions, scoped, sh, Program
from cmds import LS, GREP, CATALOGUE  # curated Program values

with scoped(catalogue=CATALOGUE):
    ls = sh.make(LS)
    grep = sh.make(GREP)

cmd = ls("-l", "/var/log")
result = cmd.run_sync(output=RunOutputOptions(echo=True))
print(result)  # `result` is text output by default
```

The catalogue is resolved once, in this order: the explicit `catalogue`
argument, then the catalogue of the innermost active `scoped(catalogue=...)`,
then `DEFAULT_CATALOGUE` outside any catalogue scope. A scope that carries only
an allowlist does not change the active catalogue. The resolved catalogue is
bound to the returned builder, so the builder keeps working after the scope
that supplied it exits.

Catalogue lookup happens at construction, and is a separate check from the
allowlist enforced at run time. A builder constructed from a catalogue the
active scope does not allow therefore constructs successfully and raises
`ForbiddenProgramError` when the command runs.

For screen readers: The following flowchart shows how `sh.make` resolves the
catalogue for a new builder. An explicit argument wins; otherwise the innermost
active scoped catalogue applies, and `DEFAULT_CATALOGUE` applies only outside
any catalogue scope. The resolved catalogue is looked up at construction, which
either rejects the program or binds the catalogue to the returned builder.

```mermaid
flowchart TD
    A["sh.make(program, catalogue=None)"] --> B{Explicit catalogue?}
    B -->|Yes| C[Use explicit catalogue]
    B -->|No| D{Active context catalogue?}
    D -->|Yes| E[Use innermost scoped catalogue]
    D -->|No| F[Use DEFAULT_CATALOGUE]
    C --> G["lookup(program) at construction"]
    E --> G
    F --> G
    G -->|Missing| H[UnknownProgramError]
    G -->|Found| I[Return builder with catalogue bound]
```

*Figure 2: `sh.make` catalogue resolution order and construction-time lookup.*

`sh.make` returns a `SafeCmdBuilder`: a callable that accepts positional and
keyword arguments, each of which must be a `str`, `int`, `float`, `bool`, or
path-like value — `Path` or any other `os.PathLike[str]` (the public `ArgValue`
alias) — and returns a `SafeCmd`. Values are converted into argv strings
according to internal rules, with path-like values going through `os.fspath()`
and everything else through `str()`. The parameter types are part of the
published contract, so a static checker rejects an unsupported argument at the
call site rather than letting `str()` render its `repr` onto a command line,
and the runtime raises `TypeError` for the same values. Because `os.PathLike`
is a structural protocol, the runtime re-checks the `os.fspath()` result and
rejects a `__fspath__` that returns `bytes`; the domain check tests the value's
real type rather than `isinstance`, so an object that spoofs `__class__` cannot
smuggle its `repr` onto the command line. For more control, projects are
expected to wrap `sh.make` with **builders** (see below).

`sh.build_argv(*args, **kwargs)` exposes those argv-construction rules as a
pure helper for tests and wrapper code that need to inspect normalization
without performing a catalogue lookup. It intentionally shares the same
coercion path as `sh.make`, so positional ordering, keyword flag formatting,
underscore-to-hyphen normalization, and rejection of `None` and unsupported
argument types (including `bytes`, whose message quotes the value) stay in
lockstep with builders.

`build_argv` stays generic; the *builder* reserves the names that describe how
a command runs. A keyword naming an `ExecutionContext` field or a `run_sync`
parameter is rejected with `TypeError` (see
[Execution options are reserved](#626-execution-options-are-reserved)) rather
than rendered as a child flag, because the caller almost always meant the
execution setting and a child that ignores unknown flags would otherwise run
with the wrong configuration in silence.

#### 6.2.2 Command builders

Command builders centralize and type arguments for a given command. Builders
are regular functions defined by the host project, not generated by Cuprum:

```python
from typing import NewType
from pathlib import Path
from cuprum import RunOutputOptions, sh, Program

Program = Program  # alias for clarity
SafePath = NewType("SafePath", str)

LS = Program("ls")


def safe_path(p: Path) -> SafePath:
    # e.g. enforce absolute paths, prevent "..", etc.
    return SafePath(p.as_posix())


def ls(path: SafePath | None = None, long: bool = False) -> SafeCmd[str]:
    args: list[str] = []
    if long:
        args.append("-l")
    if path is not None:
        args.append(path)
    return sh.make(LS)(*args)


# Usage
result = ls(safe_path(Path("/var/log")), long=True).run_sync(
    output=RunOutputOptions(echo=True),
)
```

Builders:

- hide `sh.make` in one place;
- perform argument validation and normalization;
- serve as the primary public API within a codebase (`ls(...)`,
  `git_checkout(...)`, etc.).

#### 6.2.3 Pipelines

Safe commands can be composed into pipelines using an operator:

```python
from cmds import LS, GREP
from cuprum import sh

ls = sh.make(LS)
grep = sh.make(GREP)

pipeline = ls("-l", "/var/log") | grep("ERROR")
result = pipeline.run_sync(output=RunOutputOptions(echo=True))
text = result.stdout
assert text is not None
```

##### Implementation notes for the first iteration

- `sh.make` validates the program against the active catalogue when the builder
  is created, surfacing `UnknownProgramError` immediately.
- Positional arguments are stringified with `str()`. Keyword arguments are
  serialized as `--flag=value`, replacing underscores with hyphens in flag
  names to align with common CLI conventions.
- `None` and `bytes` are rejected as argument values; `None` catches accidental
  omissions early, and `bytes` would otherwise reach the child as its Python
  `repr`. Builders should decide whether to omit the flag or substitute a
  value, and decode filesystem bytes before passing them.
- `SafeCmd` instances carry the owning `ProjectSettings`, making catalogue
  noise rules and documentation links visible to downstream hooks without an
  extra lookup.

For screen readers: The following class diagram shows the relationships in the
typed command core. `ProgramCatalogue.lookup` returns a `ProgramEntry`, which
pairs a `Program` with its `ProjectSettings`. `SafeCmd` carries both the
program and the project settings, so a downstream hook can read the owning
settings without another lookup. `SafeCmdBuilder` accepts an `ArgValue` and
builds a `SafeCmd`, and the `sh` module uses the catalogue and returns builders
that construct commands.

```mermaid
classDiagram
    class Program {
    }

    class ProjectSettings {
    }

    class ProgramCatalogue {
        +lookup(program: Program) ProgramEntry
    }

    class ProgramEntry {
        +program: Program
        +project: ProjectSettings
    }

    class SafeCmd {
        +program: Program
        +argv: tuple~str,...~
        +project: ProjectSettings
        +argv_with_program() tuple~str,...~
    }

    class SafeCmdBuilder {
        <<protocol>>
        +__call__(*args: ArgValue, **kwargs: ArgValue) SafeCmd
    }

    class ArgValue {
        <<alias>>
        str | int | float | bool | Path | os.PathLike[str]
    }

    class sh_module {
        +_stringify_arg(value: ArgValue) str
        +_serialize_kwargs(kwargs: dict~str,ArgValue~) tuple~str,...~
        +build_argv(*args: ArgValue, **kwargs: ArgValue) tuple~str,...~
        +make(program: Program, catalogue: ProgramCatalogue) SafeCmdBuilder
    }

    ProgramCatalogue --> ProgramEntry : returns
    ProgramEntry --> Program : has
    ProgramEntry --> ProjectSettings : has

    SafeCmd --> Program : uses
    SafeCmd --> ProjectSettings : uses

    SafeCmdBuilder --> SafeCmd : builds
    SafeCmdBuilder --> ArgValue : accepts

    sh_module --> ProgramCatalogue : uses
    sh_module --> SafeCmdBuilder : returns
    sh_module --> SafeCmd : constructs
```

*Figure 3: Relationships among the typed command core types.*

Composition produces a non-generic `Pipeline`. Running it starts the component
processes and streams data between them.

##### Design decisions

- Pipeline execution returns a `PipelineResult` so consumers can access
  per-stage exit metadata (`result.stages`) without relying on side channels.
- Only the final stage's stdout is captured. Intermediate stage stdout is
  streamed into the next stage and represented as `None` on its stage result.
- `echo=True` tees the final stage stdout and all stage stderr streams.
- The first observed non-zero exit determines `result.failure` and
  `result.failure_index`. Only a non-final first failure triggers fail-fast
  termination of other eligible stages in a command-only pipeline.

#### 6.2.4 Context manipulation and allowlists

The `sh` facade exposes operations for manipulating the current execution
context.

**Allowing programs in the current context:**

```python
from cuprum import sh
from cmds import GIT, LS

# Extend current context’s allowlist
reg = sh.allow(GIT, LS)

# ... commands here can run GIT and LS ...

reg.detach()  # remove these from the allowlist again
```

`sh.allow` returns an `AllowRegistration`, which can also be used as a context
manager:

```python
from cuprum import sh
from cmds import RSYNC

with sh.allow(RSYNC):
    # RSYNC temporarily added to the allowlist in this block
    await run_backup()
# RSYNC no longer allowed (unless allowed by an outer scope)
```

Context managers build on a `ContextVar` so they behave correctly with threads
and async tasks.

**Scoped contexts:**

`sh.scoped` creates a nested execution context with optional allowlist and
hooks:

```python
from cuprum import sh
from cmds import GIT


async def deploy():
    with sh.scoped(
        ScopeConfig(
            allowlist=frozenset([GIT]),
            before_hooks=(audit_hook,),
            after_hooks=(metrics_hook,),
        )
    ):
        cmd = make_git_deploy_cmd()
        await cmd.run()
```

`sh.scoped` semantics:

- Derive a new context from the context active at each entry.
- Intersect the provided allowlist with a restricted parent's allowlist. An
  unrestricted empty parent can establish a base allowlist; a restricted empty
  parent remains empty.
- Extend hooks with the provided `before`/`after` lists.
- Restore the previous context on exit.
- Require nested entries to exit in LIFO order. Use `allow()` for explicit
  widening.

#### 6.2.5 Hooks via `sh.before` / `sh.after`

Hooks are callbacks that observe or modify execution around commands.

Example:

```python
from cuprum import sh


def log_before(cmd):
    logger.info("About to run %s", cmd)


def log_after(cmd, result):
    logger.info("Done %s: exit=%s", cmd, result.exit_code)


# Register context-wide hooks
before_reg = sh.before(log_before)
after_reg = sh.after(log_after)

# Hooks apply to all commands in this context
await do_some_work()

before_reg.detach()
after_reg.detach()
```

As with allowlists, hooks can be registered for a limited scope:

```python
with sh.before(log_before):
    await do_debuggy_thing()
# hook no longer active here
```

Per‑command hooks are attached directly to `SafeCmd` instances:

```python
cmd = make_deploy_cmd()
cmd.before(per_call_before).after(per_call_after)
await cmd.run()
```

Hook call order is deterministic. A reasonable order is:

- **before:** global/baseline → outer context → inner context → per‑command;
- **after:** per‑command → inner context → outer context → global/baseline.

Exact ordering must be documented when implemented.

#### 6.2.6 Execution options are reserved

A builder keyword is rendered as a child argument, so a name that configures
the *run* rather than the *child* is ambiguous. `cwd`, `env`, `timeout`, and
`stdin` are the first four a subprocess caller reaches for, and forwarding them
silently produces the wrong execution: `git("tag", cwd=repo_dir)` runs
`git tag --cwd=<path>` in the ambient directory. A tool that rejects the
unknown flag fails loudly, but one that ignores it succeeds in the wrong place.

The builder therefore rejects the union of two name sets before rendering:

- the `ExecutionContext` fields, derived at import time from
  `dataclasses.fields(ExecutionContext)`, so a new field cannot silently become
  a child flag;
- `run_sync`'s keyword-only parameters (`output`, `timeout`, `context`,
  `stdin`), written by hand and pinned by a drift guard that compares the set
  with `inspect.signature(SafeCmd.run_sync)`. Every `run` and `lines` parameter
  is either shared with `run_sync` or one of the context fields, so `run_sync`
  alone is the authoritative surface to guard.

The `TypeError` names the correct spelling. Context fields are reported as
`cwd is an execution option; pass ExecutionContext(cwd=...) to run_sync`, and
`run_sync`'s parameters directly, as
`timeout is an execution option; pass timeout=... to run_sync`. `timeout`
appears in both sets and takes the direct form, which matches the parameter the
caller can pass straight through. The first reserved keyword in insertion order
is the one reported, so a call mixing several names gets a stable message.

Two properties are preserved deliberately:

- **`build_argv` stays generic.** It is a pure serializer with no knowledge of
  execution, and its property tests check that it agrees with the builder. The
  restriction lives in the builder, not the serializer.
- **Positional rendering is unchanged.** A tool whose command line genuinely
  takes `--cwd` still receives it as `"--cwd=<dir>"`, which keeps the escape
  hatch open without an opt-out on `SafeCmdBuilder`. Only the exact reserved
  names are rejected, so `working_dir` and `stdin_file` keep rendering as
  `--working-dir=…` and `--stdin-file=…`.

A warning was rejected as too weak: the failure it guards against is silent
misconfiguration, which a warning in a long continuous integration (CI) log
does not prevent. A per-builder opt-out was rejected because the positional
form already covers every tool that needs those flags, and an opt-out would
reintroduce the ambiguity for any caller that set it out of habit.

### 6.3 `cuprum.unsafe` – Explicit Escape Hatch

The `cuprum.unsafe` namespace houses constructors and helpers that bypass some
of the safe‑by‑construction guarantees:

Examples (conceptual):

```python
from cuprum import unsafe

# Construct from raw argv (no Program NewType, no builder)
cmd = unsafe.command_from_argv(["bash", "-lc", user_supplied_script])
await cmd.run()
```

or

```python
from cuprum import sh, unsafe

cmd = unsafe.dynamic("/usr/local/bin/custom-tool", "--flag", user_input)
await cmd.run()
```

These commands **still** pass through the runtime allowlist (if enabled) and
hooks, but their use should be rare and clearly marked for code review.
Documentation should strongly discourage wrapping arbitrary user input in these
calls without higher‑level validation.

______________________________________________________________________

## 7. Observability and Logging

[ADR-023](adrs/adr-0023-opt-in-telemetry-redaction.md) defines an opt-in
redaction policy at export boundaries. Raw execution observations remain
available to trusted consumers; configured logging, tracing, argv-derived
presentation titles, and explicitly wrapped observers receive sanitized
projections. Execution inputs and captured results remain unchanged, and metric
labels retain their bounded vocabulary.

Cuprum provides primitives to make command execution observable in a structured
way.

### 7.1 Execution Events

Internally, command execution can be described in terms of events:

- `plan` – intention to run a particular `Program` with argv/cwd/env;
- `start` – process successfully spawned, with pid and timestamp;
- `stdout` / `stderr` – output lines or chunks (optional);
- `stdin` – bytes written to the child's standard input, with a byte count;
- `stdin_error` – a standard-input write or close failed, with the failing
  operation and the raised error's type;
- `stdio_error` – a standard-stream boundary outside the stdin writer's own
  pipe operations failed, with the failing operation, the raised error's type,
  and a bounded boundary category;
- `timeout` – a run exceeded its deadline;
- `teardown_error` – a stream consumer drained with an unexpected error
  during cleanup;
- `capture_eof_grace_expired` – a capturing drain reached the fixed EOF-grace
  limit while one or more stream consumers were still pending;
- `pipeline_fail_fast` – a pipeline coordinator decision, emitted before it
  terminates remaining running stages after the first qualifying failure;
- `exit` – process finished, with exit code and duration.
- `settled` – execution reached its definitive terminal outcome, whether or
  not a child process was spawned.

These are the twelve declared `ExecPhase` values. Hooks must still handle
unrecognized runtime values defensively: manually constructed or future events
may carry a value such as `unheard-of`.

These events are surfaced to user code via hooks. A typical hook signature
might be:

```python
@dataclass
class ExecEvent:
    phase: Literal[
        "plan",
        "start",
        "stdout",
        "stderr",
        "exit",
        "settled",
        "stdin",
        "stdin_error",
        "timeout",
        "teardown_error",
        "capture_eof_grace_expired",
        "pipeline_fail_fast",
    ]
    program: Program | None
    argv: tuple[str, ...]
    cwd: Path | None
    env: EnvOverlay | None
    pid: int | None
    timestamp: float
    line: str | None
    exit_code: int | None
    duration_s: float | None
    tags: Mapping[str, object]
    exec_id: ExecId | None  # stable per-execution correlation token
    project: str | None  # trusted configured project for metrics projection
    stage_index: int | None  # pipeline_fail_fast: failing stage's position
    stage_count: int | None  # pipeline_fail_fast: pipeline width
    eof_grace_s: float | None  # capture_eof_grace_expired: fixed grace budget
    pending_readers: int | None  # capture_eof_grace_expired: 1 or 2
    max_rss_bytes: int | None  # exit: child max RSS in bytes, from wait4 only
    user_cpu_seconds: float | None  # exit: child user CPU seconds
    system_cpu_seconds: float | None  # exit: child system CPU seconds
    resource_usage_mode: ResourceUsageMode | None  # exit: source of figures
    env_mode: EnvMode | None  # effective policy; on every phase
    resolved_path: str | None  # bound executable; absent for fail-fast
    capture_mode: CaptureMode | None  # text or bytes; on every phase


ExecHook = Callable[[ExecEvent], None | Awaitable[None]]
```

`ExecEvent` and `ExecHook` are defined in `cuprum.events` and re-exported from
top-level `cuprum`. The context package consumes `ExecHook` for annotations and
registration but does not own or re-export the type.

The concrete shape is an implementation detail, but the design assumes:

- Events can be consumed synchronously or asynchronously.
- Hooks may choose to ignore most phases and only act on `start`/`exit`.

#### Echo fallback diagnostics

Echo disablement has a dedicated projection alongside the command lifecycle
events. When a text-only echo sink raises `UnicodeEncodeError`, the first
handled failure for that drain disables further echo writes while capture and
stream consumption continue. The transition emits one `EchoEvent` through
`observe_echo` and appends one `RelayFallback` to the caller-owned diagnostics
collector. Independent stdout and stderr drains, commands, and pipeline stages
have independent collectors.

`RelayFallback` is a frozen record with exactly two categorical fields:
`stream`, one of `EchoStream.STDOUT` or `EchoStream.STDERR`, and
`error_category`, one of the closed `EchoErrorCategory` vocabulary. The
warning, the `EchoEvent`, and the result record carry these bounded values
only. They do not carry the rejected output, decoded text, sink type or
encoding, exception object or text, traceback, or command arguments.

`CommandResult.relay_fallbacks` is a trailing, defaulted tuple, so existing
six-argument positional construction remains valid. A successful single-command
result lists stdout records before stderr records; this order is a projection,
not a reconstruction of cross-stream timing. A pipeline stage owns the records
from its own stderr drain and, for the final stage only, its stdout drain. The
same stdout-then-stderr order applies within each stage, and `PipelineResult`
retains stage order.

Timeout and cancellation paths do not return a `CommandResult`, so they expose
no result-level fallback tuple. Their collectors are reconciled as part of
teardown, while any `EchoEvent` emitted synchronously before the transition is
still available through `observe_echo`. Observer failures remain isolated from
capture and fallback collection.

The broken-pipe diagrams below describe explicit inline delivery
(`delivery=None`). Default worker failures disable presentation for the run.

For screen readers: The following flowchart shows how one inline drain handles
a broken-pipe echo failure. An echo is issued as a write or a flush; when that
call does not raise `BrokenPipeError`, the drain simply continues. When it
does, the configured `BrokenPipePolicy` decides. Under the default
`BrokenPipePolicy.STRICT` the error propagates to the caller unchanged and no
echo is disabled, so the caller gets no result. Under
`BrokenPipePolicy.BEST_EFFORT`, `_disable_echo` runs: it stops echoing for the
affected drain only, leaving the other stream's drain untouched, and emits the
same three bounded projections as the unencodable-payload recovery — a
`RelayFallback` appended to the drain's diagnostics, an `EchoEvent` on the
`observe_echo` channel, and a structured warning on the `cuprum.stream` logger.
Capture, line observation, and child reaping continue, and the run still
returns a `CommandResult` carrying the recorded fallback. The clause matches
`BrokenPipeError` by name rather than the wider `OSError`, so no other I/O
failure is affected by this policy, and the unencodable-payload recovery above
keeps its own unconditional handling.

```mermaid
flowchart TD
    A[Echo write or flush] --> B{BrokenPipeError?}
    B -->|No| C[Continue draining]
    B -->|Yes| D{Policy is BEST_EFFORT?}
    D -->|No| E[Propagate error]
    D -->|Yes| F[_disable_echo]
    F --> G[Disable affected drain echo]
    F --> H[Append RelayFallback]
    F --> I[Emit EchoEvent]
    F --> J[Emit structured WARNING]
    G --> K[Continue capture, line observation, and child reaping]
    H --> L[Return CommandResult]
    I --> L
    J --> L
    K --> L
```

*Figure 4: Broken-pipe echo recovery under `BrokenPipePolicy.BEST_EFFORT`, from
the failing write or flush to the disabled drain and its bounded projections.*

For screen readers: The following sequence diagram retells the same broken-pipe
recovery as a message exchange between the caller, `run_sync`, one stream's
echo drain, the echo sink, and the returned `CommandResult`. The caller invokes
`run_sync` with `RunOutputOptions`; the run starts a drain for the stream, and
the drain writes or flushes to the echo sink. When the sink answers with
`BrokenPipeError`, the configured `BrokenPipePolicy` selects one of two
alternatives. Under `BrokenPipePolicy.BEST_EFFORT`, the drain calls
`_disable_echo` with `EchoErrorCategory.BROKEN_PIPE`, which stops echoing for
that stream, appends a `RelayFallback` to the caller-owned result diagnostics,
and emits the `EchoEvent` and `cuprum.stream` warning; capture and line
observation continue, the drain then completes normally, and `run_sync` returns
a `CommandResult` carrying the recorded fallback. Under the default
`BrokenPipePolicy.STRICT`, the drain instead propagates `BrokenPipeError` back
through the run, so no result is produced and the caller receives the error.
The two arms therefore differ in outcome rather than in detection: best-effort
yields a result with a recorded fallback, strict yields an exception.

```mermaid
sequenceDiagram
    participant Caller
    participant Run as run_sync
    participant Drain as Echo drain
    participant Sink as Echo sink
    participant Result as CommandResult

    Caller->>Run: run_sync(output=RunOutputOptions(...))
    Run->>Drain: drain stream
    Drain->>Sink: write / flush
    Sink-->>Drain: BrokenPipeError
    alt broken_pipe_policy is BEST_EFFORT
        Drain->>Drain: _disable_echo(error_category=BROKEN_PIPE)
        Drain->>Drain: capture bytes and observe lines
        Drain->>Result: append RelayFallback
        Drain-->>Run: complete drain
        Run-->>Caller: CommandResult
    else broken_pipe_policy is STRICT
        Drain-->>Run: propagate BrokenPipeError
        Run-->>Caller: error
    end
```

*Figure 5: Broken-pipe echo recovery as a message sequence, from the `run_sync`
call through the drain and sink to the returned `CommandResult` or the
propagated error.*

#### Observation-hook coroutine disposal boundary

The pump, echo, and stream-operation observation channels share the
module-private `cuprum._hook_disposal._close_returned_coroutine` helper for one
narrow responsibility: closing a native coroutine returned by a synchronous
observer hook. Each channel supplies its own logger, warning action, and event
context, so the shared close boundary does not merge their diagnostics. An
ordinary `Exception` from `close()` is logged at `WARNING` with its traceback
and absorbed, allowing delivery to continue. Other awaitables and objects are
not awaited, cancelled, or closed. `SystemExit`, `KeyboardInterrupt`, and
`asyncio.CancelledError` propagate unchanged.

#### Aggregate Python stream-operation observation

The pure-Python stream paths have a separate, opt-in completion channel for
aggregate operation telemetry. `observe_stream_operation` stores synchronous
hooks in a context-local `ContextVar`; without a registration, stream drains
and pipeline transfers do not emit events or collect metrics. The channel is
independent of both `ExecEvent` and the Rust-pump routing channel.

One `StreamOperationEvent` is emitted after each completed operation, including
any bounded post-close drain. It distinguishes `stream_drain` from
`pipeline_transfer`, reports one of the closed outcomes `eof`, `cancelled`,
`failed`, `downstream_closed`, or `post_close_drain_timeout`, and carries
aggregate bytes consumed, completed reader-operation count (including EOF),
monotonic duration, and existing execution correlation only when it can be
inherited safely. No event is emitted per read or per chunk.

The optional metrics adapter records byte and reader-operation counters and a
duration histogram. Its labels are limited to the closed operation and outcome
vocabularies; read sizes, descriptors, paths, process identifiers, command
arguments, payloads, and exception text are excluded. Hook and collector
failures are logged and suppressed so observation remains fail-open and cannot
alter stream execution.

#### Rust-pump routing events

Rust-pump declines, failures recovered after cancellation, and native cleanup
are routing facts, not command lifecycle phases. They are therefore represented
by `PumpEvent` on the separate `observe_pump` channel. Its
`phase="cleanup_started"` event marks cancellation beginning to wait for the
native worker, while `phase="cleanup_completed"` marks the worker releasing
descriptor ownership. The latter carries `PumpEvent.duration_s`, the monotonic
cleanup wait duration; other phases leave it unset. Cleanup is required because
the executor worker retains descriptor ownership until it settles.

`PumpMetricsHook` emits `cuprum_rust_pump_cleanup_total` once for each
completed native cleanup and one observation of
`cuprum_rust_pump_cleanup_duration_seconds` for each such cleanup. Both cleanup
metrics are unlabelled and emitted only on completion. `RustPumpDeclineReason`
bounds the `reason` label on the decline metric, and `PumpMetricsHook` emits
counters without extending the closed `ExecPhase` contract. See
[ADR-008](adrs/adr-0008-rust-pump-observation-channel.md).

`cuprum_rust_pump_held_pairs` is a level rather than an event count, and it
carries no labels, so its scope is the collector every reporting hook publishes
to. The coordinator reports a hold around the buffered drain: `handoff_hold`
with `held_delta=1` after the pair is acquired, and `held_delta=-1` when that
hold ends, on every settling path. Because the metric name is unlabelled, two
hooks publishing to one collector would otherwise report two private totals,
and one hook's release could publish zero while the other still held a pair.
`HeldPairCounterRegistry` supplies that sharing, and it is an explicit
dependency rather than process-wide state: `PumpMetricsHook` accepts the
registry its composition root supplies, and a hook constructed without one
reports no held-pair gauge and registers nowhere. The registry
(`cuprum/adapters/_pump_held_registry.py`) keys one counter per collector
identity, and the counter (`cuprum/adapters/_pump_held_counter.py`) holds the
count. One lock in the counter guards the claim, the update, and the
publication, so two threads cannot publish the running total out of order; the
registry's lock guards only its entries. The registry's lock can be acquired
while the counter's is held, because a weak-reference finalizer may run during
publication and retire an entry. That nesting is one-way and deliberate:
nothing in the registry acquires the counter's lock — retirement reads its
total without it — so the locks form no cycle, and a finalizer that did take
the counter's lock could deadlock against the very publication that triggered
it.

The registry's lifetime rule follows whoever owns the count. A collector that
can be weakly referenced retires its entry when the collector dies, so a hold
outlives the hook that reported it. A collector that cannot give that signal is
held by its entry, which keeps the identity used as the key unique, and the
entry retires once the last hook reporting to it is gone and nothing is still
held — the only end of use such a collector can signal. One emission that
reaches several hooks reporting to one collector moves the shared total once:
the emitter stamps each delivery with a `PumpEmission` token and closes it once
delivery ends, and the counter claims each event by that token, so the gauge
counts held pairs rather than hook deliveries. The adapter consumes the token
from the event and imports no private core state. Gauge publication is a
separate, optional capability: `GaugeMetricsCollector` in
`cuprum/adapters/gauge_metrics.py` is a runtime-checkable protocol that adds
`set_gauge`, which reports an absolute level, and a collector implementing only
the two-method `MetricsCollector` contract is skipped for gauges.

Cleanup tracing remains an opt-in adapter on the separate synchronous pump
observation channel, not an extension of `ExecEvent`. A caller registers the
same `TracingHook` on both `sh.observe(hook)` and
`observe_pump(hook.record_pump_event)`. For an inter-stage hop, each cleanup
event carries the source stage's existing `ExecId` solely for lookup of its
open pipeline-stage span; it is not a trace attribute, and the correlation does
not use a PID. The hook records `cuprum.cleanup_started` when cleanup begins and
`cuprum.cleanup_completed` when descriptor ownership is released. Both events
have `operation="native_pump_cleanup"` and a bounded `outcome` (`"started"` or
`"completed"`); only completion has `duration_s`, the monotonic cleanup wait in
seconds. Descriptor numbers, command arguments, exception text, and other
unbounded values are excluded. Events without a matching active span are
dropped, and cleanup events neither set span status nor end the span.

### 7.2 Logging via `logging`

A common usage pattern is to register a hook that logs events using the standard
`logging` module.

Example:

```python
def log_to_logging(ev: ExecEvent) -> None:
    if ev.phase == "start":
        logger.info(
            "cuprum.start program=%s argv=%r cwd=%s pid=%s",
            ev.program,
            ev.argv,
            ev.cwd,
            ev.pid,
        )
    elif ev.phase == "exit":
        logger.info(
            "cuprum.exit program=%s exit=%s dur=%.3fs",
            ev.program,
            ev.exit_code,
            ev.duration_s or 0.0,
        )


with sh.before(lambda cmd: None), sh.observe(log_to_logging):
    await run_workload()
```

(The exact `sh.observe` API is left open; it may be implemented as a
specialized hook registration.)

This provides a structured, configurable alternative to `set -x`: instead of
printing opaque lines to stderr, events go through the logging system with
fields that log processors can inspect, filter, and route.

### 7.3 Metrics and Tracing

The same events can feed into metrics and tracing systems:

- A metrics hook can increment counters and record durations based on
  `start`/`settled` events, while resource metrics use `exit` details.
- A tracing hook can start and finish spans per command, attaching program
  name, argv, and exit code as span attributes.

Cuprum itself should not depend on any particular telemetry library; instead,
it should offer hooks that are trivial to adapt to whatever the host
application uses.

### 7.4 Tee and Output Observation

Cuprum’s tee behaviour (echo while capturing) is implemented by reading from
subprocess stdout/stderr and writing to:

- a capture buffer (per command/pipeline), and
- configured sinks (e.g. `sys.stdout`, `sys.stderr`, or logging hooks).

Output hooks may be invoked on each line or chunk. Care must be taken to:

- avoid blocking the event loop on slow sinks (e.g. logging to a remote
  service);
- handle partial lines correctly.

Default bounded delivery moves sink writes and flushes to one run-owned daemon
worker with a byte-bounded queue shared by stdout and stderr. Saturated chunks
are dropped from presentation and reported; capture remains complete. The
worker has a bounded shutdown drain and reports output left queued or in flight
as undelivered if it must be abandoned. See
[ADR-040](adrs/adr-0040-default-bounded-presentation-delivery.md) for the
delivery, ownership, and failure contract.

Bounded brackets defer opening during synchronous preparation. The spawn
boundary samples the existing execution clock and awaits `_DeliveryStartup` on
the original worker before creating a child. A handshake decides whether the
caller claims the result or the worker retires it. Routing properties are
resolved on the worker, with partial setup closed there on failure. The GitHub
Actions adapter snapshots its default destination before dispatch. Inline
brackets retain immediate opening. Without a sink, a configured mirror admits
its worker on the first nonempty presentation payload.

For a declared binary descriptor, only the worker resolves the actual view. If
it returns `None`, the worker uses a text decoder specific to that drain. It
limits pending input to one read and reports a delivery failure on overflow. An
empty stream needs no worker to flush this decoder. The first accepted data
item reserves one additional zero-byte EOF record per descriptor-backed drain.
Only that drain can consume the reservation, once, in FIFO order. This permits
decoder completion even with all ordinary data slots occupied.

Call `EchoMetricsHook.sample_delivery()` from a metrics scrape to update
optional gauges. `cuprum_delivery_workers` counts live reservations with
`state="reserved"`, including starts, and abandoned drain owners still alive
with `state="stranded"`. The latter is a subset. A stalled close after a
successful drain counts only as reserved. The bracket records a claimed opening
under the worker's queue condition, including when a sink declines the session.
The startup callback can still be returning at zero-grace close. That delay
alone counts only as reserved and produces no loss warning.

`cuprum_delivery_queued_bytes` samples queued source bytes across those
workers, excluding active writes. Concurrent updates can span a sample.
Collector calls run outside accounting locks. A framed setup refusal emits
`capacity_exhausted` on stderr.

A daemon blocked in a buffered standard write can cause CPython to abort during
shutdown. Bounded workers therefore bypass the text and buffer locks on the
[supported standard streams](developers-guide.md#presentation-ownership). This
trades ordering against caller-buffered output for shutdown safety. Unbuffered
streams and custom adapters keep their normal methods.

The `cuprum.delivery` logger propagates to configured handlers. A null handler
prevents implicit fallback to stderr, whose pipe may already be full.
Application handlers must avoid blocking shutdown. Relay diagnostics remain
available without logging configuration. The logger reports failed late
retirement and warns about delivery failure or abandonment on worker exit. A
permanently stalled worker cannot emit its exit warning. Use the gauges and
loop-side events for timely diagnosis. The worker emits categories without
destination or exception text.

Adapters inheriting the internal `_StderrSink` marker receive a routed
`SessionStart` for bounded opening. The bracket pins the default stderr and the
adapter's plain destination field before admission. A subclass descriptor runs
on the owner, with the original stderr as its fallback. The marker keeps
adapter callbacks and copy hooks out of loop-side setup. Other sinks retain
their ordinary start metadata. After opening, the bracket adopts the session
before checking the execution budget again so expiry still has a close owner.

The private `_DeliveryResources` bundle supplies the delivery worker with a
pool and factories for a fresh FIFO, writer and settlement state. The default
`_DELIVERY_POOL` is a deliberate interpreter-wide singleton so independent runs
cannot bypass the worker cap. Tests and internal embeddings can supply a pool
through `_DeliveryResources` and pass its `sample` method as
`EchoMetricsHook(delivery_sampler=...)` to measure the same population. Tests
can inject an isolated pool and observe the writer at dequeue without changing
worker accounting. Construction does not start a thread. Opening and the first
enqueue call `start()` to reserve capacity explicitly. The bracket schedules
the finalizer before awaiting drain so cancellation cannot strand an unclaimed
terminal operation.

The bracket retains the resolved policy. Its `_SessionRoutes` holds destination
bindings independently of the take-once close. `_WorkerLease` publishes the
admitted thread only after a successful start. The delivery condition orders
publication and opening claims with queue admission so a late bootstrap cannot
read partially transferred state. `_DeliverySettlement` tracks adoption and
chooses whether to join the worker or wait only for drain. The preparation
caller starts the worker and reports capacity refusal before asking the opening
coordinator to transfer the result. Pipeline spawn carries
`presentation_started_at` through `_PipelineSpawnResult` so collection reuses
the pre-opening clock. Inline collection samples its clock after spawn.

The Python delivery pool in `_delivery_admission` shares 16 permits across runs
and event loops in one interpreter. Only delivery workers draw from it. Each
reservation precedes thread construction. A confirmed refusal returns the
permit. The pool registers a launch record before thread construction, so an
interrupt after launch cannot strand an anonymous permit. An interrupted launch
retains its reservation through bootstrap. A false liveness sample counts as
exit after a normal return from start or entry into that attempt's target. This
lets a worker that exits before calling its target return credit when its
launcher completed normally. An ambiguous interruption with no subsequent
target entry can permanently consume one slot. CPython registers starting
threads before native launch, so ordinary synchronous refusals can be
distinguished from pending starts. On CPython, `_delivery_bootstrap` also
checks an interrupted `Thread.start` traceback for the same thread before the
unique native launcher lookup. Only then can it remove that thread's pending
entry under the interpreter's registry lock. This mirrors CPython's normal
failure cleanup. The pool delegates rollback to an injected `_ThreadRegistry`.
The interpreter adapter checks ownership of the registry lock before removing a
pending entry. A failed rollback keeps the reservation. Unrecognized layouts
and interruptions at or after the launch site retain the reservation if startup
is uncertain. Subsequent admissions reclaim successful starts only after
observing thread exit, even if a run has already abandoned its writer. A
blocked worker can consume a permit indefinitely. The pool holds no lock across
startup, joins, sink calls or observer hooks.

For a source limit of N bytes, the shared queue accepts at most N data entries.
Count bytes directly and text at four bytes per code point. Together payloads
may cost up to four times N plus four times the length of one ASCII truncation
marker with a maximum unsigned 64-bit count. This leaves room for generated
text in very small queues. One dequeued payload may separately occupy that same
bound. Object headers, allocator slack, thread stacks, caller storage and
adapter buffers are outside this payload measure. Test the prospective source,
retained and item totals under the queue lock before changing any. Generated
decoder tails with no source charge report their retained size on loss.
Aggregate delivery records by stream and category within each drain. Occurrence
and byte counters saturate at the unsigned 64-bit maximum.

The decision follows Cuprum #757, Wireframe #987 and #988 and Netsuke #1205 and
issue #1207. Their Rust collectors illustrate failure-atomic byte admission.
Here a Python deque, a condition and a lock-protected set of launch records
cover the separate queue and thread lifetimes. An injected pool admits
deterministic exhaustion tests. An asyncio semaphore cannot follow cross-thread
ownership. Bridging bytebudget, qubit-budget or budget-context would require a
native adapter and a second implementation for Python-only installations,
without replacing the synchronized queue transition or observing Python thread
exit.

For a run with a session, `_DeliverySettlement` connects the drain and the
bracket. The worker signals drain completion, then waits for the terminal
outcome outside all writer locks. The bracket transfers the session once. Both
waits use one monotonic expiry. A deferred GitHub Actions annotation keeps that
worker charged until its lease retires, as described in
[ADR-0013](adrs/adr-0013-opt-in-github-actions-presentation-sink.md). The final
holder already has its own worker, so release needs no spare slot.

The delivery benchmark also exercises the production line limiter with an
unterminated child line and measures workflow-command title escaping. A
configured line bound L retains at most L source bytes plus one pending CR per
stream. Completing a line copies that prefix and constructs a payload whose
marker and terminator share L. Python bytearray allocation slack, object
headers and transient copies remain separate from this logical bound. With no
line limiter the adapter forwards chunks without accumulating a line. Its
incremental decoder can still retain incomplete input before queue admission;
bounded delivery limits that pending input to one configured read. An oversized
sequence resets the decoder and disables the mirror for that drain. This avoids
resuming a stateful encoding mid-sequence. Partial-line source and loss counts
saturate at the unsigned 64-bit maximum.

Workflow-command data and property escaping expand each input character to at
most three characters. Intermediate replacement strings coexist during
construction. Caller-provided titles and argv titles have caller-selected size,
and redaction runs before escaping. These metadata and callback costs are
distinct from the worker payload queue. The bounded lifecycle must account for
generated frames before claiming a complete presentation memory bound. The
benchmark reports logical prefix bytes and escaped title characters, including
a four-byte-per-character payload estimate, without treating either measurement
as the allocator's resident footprint.

Output ownership also has a process-level complement outside any run. CPython
flushes `sys.stdout` and `sys.stderr` after every `atexit` callback, so a
reader that leaves before shutdown makes the final flush fail and replaces the
requested exit status with 120. `cuprum.install_exit_status_guard()` registers
one `atexit` callback that flushes both standard streams and, only for
`BrokenPipeError`, points an existing descriptor at the null device, or
replaces the dead stream with a discarding sink when it has no usable
descriptor or the redirection itself fails. It is deliberately separate from
`BrokenPipePolicy`: that policy governs inline echo writes during a run, while
the guard governs the interpreter's own flush after the run has ended. The hook
never raises, is idempotent, has no import-time side effect, and leaves `None`,
healthy, and deliberately closed streams untouched. A flush that fails for any
reason other than `BrokenPipeError` is contained at the per-stream boundary and
reported, best effort, on `sys.stderr`, so an unexpected defect is not masked
while the remaining stream is still guarded.

Command and pipeline configuration keep their destination resolution and
partial-setup cleanup local to their execution modules because each path owns
different context and failure inputs. Shared session ownership and serialized
close ordering remain in `_sink_lifecycle`.

Users should be able to choose:

- `echo=True, capture=True` – tee behaviour;
- `echo=True, capture=False` – stream only;
- `echo=False, capture=True` – capture silently.

Echo is per stream: `echo_stdout` and `echo_stderr` override the `echo`
shorthand independently, so a command can capture stdout silently while stderr
still mirrors to the log. Capture is per stream in the same way:
`capture_stdout` and `capture_stderr` each take a policy, and the `capture`
shorthand sets both. A per-stream field left at `None` inherits the shorthand
and an explicit per-stream value wins for its own stream, which is exactly how
`echo_stdout` and `echo_stderr` already resolve from `echo` — one rule for both
options, so a caller who has learnt one has learnt the other. A value that is
neither a policy nor a `bool` is rejected with `ValueError` before the spawn
rather than at the drain, so a caller learns of a typo before a child runs
rather than after it has captured something unintended.

Four policies exist. `FullCapture` retains the stream completely in the
parent's memory and is what `capture=True` and the default resolve to.
`BoundedCapture(max_bytes=N)` retains the last `N` bytes in memory.
`HeadBoundedCapture(max_bytes=N)` is its mirror, retaining the first `N` bytes
for a caller that validates the head of a stream and treats a full capture as a
fail-closed truncation signal.
`FileBackedCapture(spill_threshold_bytes=…, directory=…, keep_file=…)` retains
the stream on the heap until it passes the threshold, then moves it to a file
and appends there, so retention stops tracking the child's output.

The bound is a **byte** count on the raw stream: the accumulator discards the
oldest buffered bytes as new ones arrive, so retention is bounded by
construction and a caller reasoning about memory pays for bytes. Discarding raw
means the *kept* buffer can begin inside a code point, so a text capture needs
one repair at its *leading* edge when it is finalized. This is a different
operation from the echoed copy's bound: `max_echo_line_bytes` walks an
incremental decoder and encoder pair over each line, which keeps the copy's own
ending intact, whereas a capture bound has already thrown the beginning away
and can only trim what survived.

The repair runs only when the bound actually discarded bytes. The leading edge
is moved forwards to a code-point boundary — for UTF-8, past any leading
continuation byte; for the fixed-width encodings, by realigning against the
stream offset the retained tail starts at, dropping a leading low surrogate
half-pair as well — and any *incomplete* trailing code point is then dropped.
Both edges need a step: a buffer cut arbitrarily can be damaged at either one,
and a strict decoder raises on both. When the stream was not truncated there is
no damaged edge, and the raw bytes are decoded exactly as a full capture of the
same stream would decode them. A byte-exact capture likewise skips the repair:
its tail is the child's own bytes, and a binary stream ending in a
continuation-shaped byte is data, not a broken character.

Resolving the codec is part of the same repair, because a bound can discard the
mark that selected it. A `utf-8-sig` stream whose head is gone is plain UTF-8,
and the surviving tail must be trimmed under that name: the trim does not
recognize `utf-8-sig` as UTF-8, so a cut inside a multi-byte character would
survive at the tail's leading edge. A `utf-16` or `utf-32` family name carries
the loss of the mark into the decode: a tail cut from a stream whose mark
announced the order other than the platform's decodes in native order and
produces wrong text. The tail is therefore resolved to a concrete codec. The
stream's own opening bytes settle that whenever the mark was really there: the
accumulator keeps the first few bytes of the stream beside the retained tail,
so a mark a bound has since discarded still selects the byte order it
announced. Only a stream that carried no mark at all — one written under a
concrete `utf-16-le`/`utf-32-be` codec, or cut before any mark arrived — falls
back to the platform's native order, which is the rule a whole-stream decode of
that stream would have applied too. Only a truncated capture resolves this way:
while the mark survives it stays part of the retained bytes and the family
codec strips it, so the caller is never handed a leading U+FEFF that a full
capture does not report. The bytes the repair costs are counted as dropped, so
the reported drop count stays exact.

The repair covers exactly two families, so a bounded *text* capture is accepted
only where one of them applies. UTF-8 announces its own continuation bytes and
the fixed-width codecs can be realigned by offset; a single-byte encoding has
no interior boundary to repair at all, and the classifier establishes that
property by probing rather than by naming codecs, so the registry's full
breadth is covered without a list that could go stale. Everything else —
Shift-JIS, EUC, GBK, Big5, the ISO-2022 escape families — can leave a trail
byte that is an ordinary byte value, which a decoder handed the headless tail
would read as a character of its own. A Shift-JIS slice cut between `b"\x81"`
and `b"a"` decodes the orphaned `b"a"` and reports text the child never wrote,
so the run is refused with `ValueError` before the child is spawned. The
refusal is the honest answer to a request whose result cannot be correct: the
alternatives are a truncation that invents a character, or silently ignoring
the bound, and neither is one a caller could want. A byte-exact capture is
never restricted, because it is never decoded; a caller needing those encodings
as text can use `FullCapture` or `FileBackedCapture`, which do not truncate the
leading edge. Both the single-command and the pipeline paths consult the same
check before spawning, so no entry point can reach the drain with a policy the
other refuses.

`HeadBoundedCapture` keeps the leading `N` bytes and is the mirror of
`BoundedCapture` in everything a caller reasons about: the same byte bound, the
same exact `dropped_bytes`, and the same guarantee that memory does not track
the child's output. Its one structural difference decides its treatment of
encodings. A tail can begin inside a code point, so the tail path must find a
boundary the bound has already discarded, and the repair covers only two
families. A head always begins at the stream's first byte and is only ever cut
at its *end*. `cuprum._capture_decode._trim_head_to_code_point` therefore drops
the decoder's *pending* bytes only when a strict final decode of the whole head
fails: a codec can hold trailing bytes pending that nonetheless decode to real
text (UTF-7 buffers an open shift sequence that already means a character), so
the pending report alone is not a reliable signal. The trim applies no
leading-edge realignment and confines the byte-exact exemption to the same
place the tail path does. Because a head is a prefix whose decode is
prefix-monotonic for every ordinary codec, a head-bounded text capture admits
the Shift-JIS and ISO-2022 families the tail policy refuses. The one exception
is a codec whose decoding is not prefix-monotonic at all: IDNA and punycode
decode a whole label rather than a prefix of one, and the unicode-escape family
gives a backslash sequence a meaning that changes when it is cut, so a
byte-truncated head under them is not the beginning of the stream's text. A
head-bounded text capture refuses that handful before spawning. A head keeps
the front of the stream and discards the back, so the trimming it needs is
strictly simpler than the tail's.

A capture policy governs what the *result* retains. It does not govern what a
pipeline stage hands to the next stage: an interior stage's stdout is the
child's own pipe, and the parent never reads it, which is why the relay's
fidelity is a structural property rather than a property of the bound. Nor does
a bound shorten the mirrored copy an echo sink receives, which
`max_echo_line_bytes` bounds separately and on its own path.

Every captured stream contributes one `CapturedStream` record, in
stdout-then-stderr order, and an uncaptured stream contributes none — so a
record's presence is itself the statement that the stream was captured. For a
single command the records are on `CommandResult.captures`. For a pipeline,
`PipelineResult.captures` carries the final stage's records, and each interior
stage's stderr records are on that stage's own `stages[i].captures`; interior
stdout is relayed rather than captured, so it has no record. The record carries
`total_bytes` (what the drain received) beside `dropped_bytes` (what the bound
discarded) and a `truncated` property derived from the two, so a caller can
always tell a short stream from a shortened one and the two counts cannot
disagree. A run whose reader stopped early — a timeout, say — has no way to
count bytes the child wrote after the parent stopped reading, so the record
describes the bytes the drain received rather than the bytes the child wrote.
`storage` distinguishes memory from file, `path` names the spill, `owned` says
whether the run still must remove it, and `storage_failed` says the file is
incomplete rather than merely short.

The records are the whole of what a text run reports for a stream it spilled:
that stream's payload is `None`, and the file is the only place its text is
kept. A single-command text run whose payloads are not both decoded text is
therefore reported as a `CommandResult` rather than the narrowed
`CapturedResult`, which promises two strings; see
[ADR-026](adrs/adr-0026-narrowed-results-only-for-complete-text-capture.md).

The sink seam is asynchronous, `absorb` and `finalize` included, because
retention is the child's output and a file-backed capture cannot retain a chunk
without writing to disk. A synchronous seam would force that write onto the
run's event loop, where it delays the child's other stream, the deadline, and
cancellation for as long as the filesystem takes. File-backed storage therefore
runs every blocking call on a worker thread through `cuprum._capture_spill_io`,
which serializes one accumulator's calls with a lock: `asyncio.to_thread` alone
starts a separate worker per call, so the buffered prefix, the appends, the
flush, and the byte-mode read-back could otherwise reach the file in
executor-scheduling order rather than the order the child wrote. Each call is
shielded, so a drain cancelled while a worker write is in flight waits for that
write before teardown closes and unlinks the file underneath it. The two
in-memory policies answer without suspending, which costs a coroutine step per
chunk and keeps one protocol for the drain rather than a policy test between
two. The leaf module and the protocol change it serves are recorded in the
[ADR-007](adrs/adr-0007-subprocess-execution-module-boundaries.md) addendum of
2026-10-18.

A storage failure is absorbed rather than raised: a failure to retain output is
not a failure of the command that produced it, so the child is still reaped and
a run that otherwise returns still hands the caller a result. On the timeout
and cancellation routes there is no result to attach anything to; the storage
failure is absorbed so that the run's own outcome stands. A failed *creation*
leaves the stream on the heap, where it is still reported complete; a failed
*append* stops accepting new writes and reports `storage_failed`, but the
prefix that reached the file is not truncated to the bytes the last flush
carried: appends are buffered, so finalization attempts one flush before a
byte-mode read-back even on the failed path. If that flush and the read-back
succeed, the payload includes every byte the accumulator had accepted. If the
flush also fails, buffered bytes are not guaranteed in the payload, and the
earlier append-failure event remains authoritative. A flush failure is reported
separately only when no earlier failure already explains the capture. Both
failures emit a `CaptureEvent` and name the error's class rather than its
message, because the event channel's consumers treat fields as low-cardinality
labels.

A failed *read-back*, which only byte mode performs, reports `storage_failed`
too, and the record's payload is absent. The file follows the policy rather
than the failure: it is left in place only under `keep_file=True`, which is the
one setting that hands it to the caller, and is otherwise removed by the same
cleanup every settled run performs — so the record's path records where the
spill went, not a location the caller can still read. A failed *removal* is the
one route that sets no flag. Cleanup runs on the way out of every run,
including ones already carrying the caller's own timeout or cancellation, and a
failure to delete a temporary file must not replace either, so the unlinking
call absorbs its own error. The three retention routes report
`storage_write_failed`, `storage_flush_failed`, and `storage_read_failed`; the
removal route is silent because its failure changes nothing the caller can
observe but the presence of the file.

Spill cleanup is a pair of steps with one owner. The run's result-construction
site closes the handle every settled drain reports, which removes the file
before the result is returned — so a long-lived process cannot accumulate spill
files across runs. Teardown reconciles the accumulators themselves as well,
which is the only path that reaches a drain cancelled mid-await: such a drain
re-raises without finalizing, so no result is built and the accumulator is the
last reference to the file. `SpillHandle.close` is idempotent and both callers
run it under `_shielded_cleanup`, so the two paths agree rather than racing.
That shield completes the release and then re-raises the caller's cancellation,
so every pipeline finalizer reaches the capture release through a `finally`
that encloses the delivery-worker close, the presentation-session close, and
the terminal events: a cancellation, or a session close that raises, must not
be the exit that leaves the run's spill files behind. The handle's own close
and unlink are blocking filesystem calls, so they too run on a worker rather
than on the loop that is unwinding the run. `keep_file=True` is the sole
exception: the descriptor is closed and the file is left for the caller. The
one cancellation that still removes a kept file is the one landing before the
initial spill's prefix is written: `_publish_spill` published the handle with
`keep=False` and the accumulator promotes it only once the prefix has landed,
so until then the file is the run's.

`RunOutputOptions.max_echo_line_bytes` bounds only the mirrored copy. Its
default is 64 KiB, and the bound includes retained child bytes, the encoded
`… [truncated N bytes]` marker (or its ASCII-compatible fallback), and the `\n`/
`\r\n` ending. `capture=True` still retains the complete stream, and
`max_echo_line_bytes=None` restores chunk-for-chunk mirroring. CRLF recognition
is independent of read boundaries, so a `\r` held at the end of one read is
accounted as part of the ending when the following read supplies `\n`. The
bound follows the mirroring, not the call: a `SafeCmd.lines()` iteration that
enables echo bounds its mirrored lines the same way, while `on_line` observers
receive the line the child wrote, because line observation reads the decoded
stream rather than the mirrored copy. Only the copy is shortened; capture
remains byte-for-byte complete on every path.

Line observation is an independent pipe-consumption reason. `SafeCmd.lines()`
chains its queue sink before spawning so it receives stdout and stderr even
when capture and echo are disabled; the final result still leaves both captured
fields as `None` in that configuration.

Another reason the parent reads a child's stream is idle reporting: when
`idle_after` is set, a run-owned heartbeat emits one keepalive line for every
interval in which no monitored stream produces output, and any non-empty read
resets the timer. The line reports the absence of observed output and never
terminates a child or extends a timeout. For a single command, either stream
resets it. A pipeline observes the final stage's stdout and every stage's
stderr, while inter-stage transfers do not reset it. The pipeline label is
`pipeline output idle`. The line goes to the parent's stderr sink, resolved at
emission time, so it never enters capture, echo, line observers, or the
activity tracker. An `on_idle` callback is synchronous and replaces the
built-in renderer rather than joining it.

Structured idle observation follows the proposed design in
[ADR-039](adrs/adr-0039-isolate-structured-idle-observation.md). The dedicated
context-local channel in `cuprum.idle_observation` exposes
`observe_idle(hook)`, which registers a synchronous hook for the current
context and returns a token-backed registration that can be used as a context
manager or detached in last-in-first-out order. A monitor captures the current
registrations when its watchdog starts. Each due tick delivers one frozen
`IdleEvent` to those hooks before the existing diagnostic or `on_idle`
callback. The event records `scope` (`command` or `pipeline`), `elapsed_total`
and `elapsed_idle` in seconds, and an optional `exec_id`. Single-command events
carry that command's existing execution ID. Aggregate pipeline events omit it
because their parent-side reads span several stages. The channel has no
process-ID field and its durations describe the parent's monotonic observations.

Hooks run synchronously on the run's event loop and must return promptly. An
`Exception`, an explicitly raised `asyncio.CancelledError`, or a non-`None`
return disables that hook for the rest of this run and produces one sanitized
warning under `cuprum.idle`. A returned native coroutine is closed. The other
hooks and command continue. There is no observer task to add to timeout or
cancellation cleanup. `ExecPhase` and `MetricsHook` retain their existing
closed, fail-propagating contract. `SystemExit` and `KeyboardInterrupt` retain
their normal process-level behaviour.

The metrics adapter increments `cuprum_idle_heartbeats_total`, labelled only by
the closed `scope` value. The tracing adapter adds a `cuprum.idle` event to a
caller-owned span with scope, the two elapsed durations, and `exec_id` when
present. Adapter errors follow the channel's observer-failure policy. These
adapters make no process or argument values metric labels.

For screen readers: The following flowchart shows how per-stream echo
resolution and fd gating flow from `RunOutputOptions` to the stream consumers.
`RunOutputOptions.__post_init__` first resolves the `echo` shorthand into the
independent `echo_stdout` and `echo_stderr` gates. Two execution paths then
consume those gates: `_spawn_subprocess` for a single command and
`_get_stage_stream_fds` for a pipeline. For a single command, each stream
independently becomes a `PIPE` or `DEVNULL` according to its own
parent-consumption gate (capture, that stream's echo, idle reporting, or line
observation). `SafeCmd.lines()` adds its queue observer before spawning, so
both streams remain `PIPE` for line delivery even when `capture=False` and echo
is disabled; the resulting `CommandResult` still has `None` for both captured
fields. For a pipeline, the stdout of a non-final stage is always a `PIPE` so
that it can relay into the next stage, while the stdout of the final stage and
the stderr of every stage follow their own independent gates. Capture is
resolved per stream by the same rule as echo — an explicit per-stream policy
wins, and a stream left at `None` inherits the `capture` shorthand — so a run
may bound one stream while leaving the other complete. The flow ends at the
stream consumers: `_spawn_stream_consumers` for a single command and
`_create_stage_capture_tasks` for pipeline stages.

```mermaid
flowchart TD
    A[RunOutputOptions] --> B[__post_init__ resolves echo_stdout and echo_stderr from echo]
    B --> C{Execution path}
    C -->|single command| D[_spawn_subprocess]
    C -->|pipeline| E[_get_stage_stream_fds]
    D --> F{capture, stream echo, idle reporting, or line observation enabled}
    F -->|stdout gate| G[stdout PIPE or DEVNULL]
    F -->|stderr gate| H[stderr PIPE or DEVNULL]
    G --> I[_spawn_stream_consumers]
    H --> I
    E --> J[non-final stdout always PIPE for relay]
    E --> K[final stdout and every stderr use independent consumption gates]
    J --> L[_create_stage_capture_tasks]
    K --> L
```

*Figure 6: Per-stream echo resolution and fd gating, from RunOutputOptions to
stream consumers.*

Beyond the tee sinks above, a run may opt into a *presentation sink* through
`RunOutputOptions.sink` (see ADR-013). A presentation sink reshapes the
parent-facing output — framing it in a GitHub Actions log group and annotating
failures — without changing capture, success semantics, or the returned result.
The execution layer knows only the narrow protocol in `cuprum.sinks.base`: open
one session before the subprocess starts, route echoed output through the
session's `log` writer by default, and close the session with a bounded
categorical outcome. A session may opt out of echo redirection with
`redirects_echo = False`; the annotation-only `GitHubActionsSession` uses this
to leave stdout and stderr on their usual destinations while still writing
workflow commands through its `log` writer. A session that redirects echo
flushes `log` after each framing block. Echo writes a binary-capable
destination through `log.buffer` and flushes that buffer itself, so without the
framing flush a buffered text destination could surface child bytes before the
group opening, lease release, or annotation that is meant to bracket them. In
bounded-delivery mode, the worker and session finalizer share a per-run lock;
finalization runs off-loop, waits behind an active write, and may leave the
session open if that write never returns. All presentation knowledge
(workflow-command syntax, escaping, injection shielding) stays inside the
adapter: `cuprum/sinks/github_actions.py` owns the framing lifecycle,
`cuprum/sinks/_github_actions_commands.py` owns the wire vocabulary it writes,
`cuprum/sinks/_github_actions_lease.py` owns destination-scoped lease
coordination, `cuprum/sinks/_github_actions_lease_log.py` owns the lease's
structured log records, and `cuprum/_fail_open_logging.py` provides the shared
fail-open emission boundary those records use. Runs without a sink are
unchanged. The single-command and pipeline runners share this contract and
shield the bounded finalization against cancellation.

Overlapping grouped sessions that share a destination object also share one
stop-commands lease. The lease is adapter-owned coordination, not an execution
concern: it keys one entry per destination identity, opens the group and stop
command for the first grouped session, admits later sessions without writing,
and lets only the final close resume interpretation and close the group.
Failure annotations raised inside the lease are deferred and published after it
is released. The execution layer remains unaware of the lease, because it still
opens and closes one opaque session per run. See ADR-013's 2026-12-01 amendment
for the identity limits and the rejected alternatives.

Activation policy is also adapter-local: `GitHubActionsSink` reads
`GITHUB_ACTIONS` from the parent environment at `open_session` time and
declines activation (returning `None`) unless it holds the runner's `true`
value, unless the caller passes `force=True`; the execution layer itself never
inspects the environment.

______________________________________________________________________

## 8. Async Execution Model

Cuprum builds on `asyncio.create_subprocess_exec` (or an equivalent
abstraction) for process execution.

### 8.1 Single Command Execution

For a single `SafeCmd`:

- `cmd.run()` starts the process and awaits its completion;
- stdin can be provided as a bytes object, string, or async iterator (design
  detail). A run that supplies no source and no `RunOutputOptions.stdin` target
  hands the child `devnull`, so it reads end-of-file at once;
  `StdioTarget.inherit()` is the only way to pass the parent's stdin through,
  and `StdioTarget.pipe()` gives a library-owned pipe closed at once. The
  reasoning is recorded in
  [ADR-034](adrs/adr-0034-default-standalone-command-stdin-to-end-of-file.md);
- stdout/stderr are read asynchronously, optionally feeding tee sinks and
  capture buffers;
- on completion, `run()` returns the captured output (or a richer result
  object).

Cancellation behaviour:

- If the surrounding task is cancelled while a command runs, Cuprum must send a
  termination signal to the subprocess and wait (with a configurable grace
  period) before killing it.
- Cancellation must also clean up any background tasks used for I/O.

Implementation notes (current state):

- `SafeCmd.run` yields a `CommandResult` containing `stdout`, `stderr`,
  `exit_code`, `pid`, `started_at`, `duration`, `max_rss_bytes`,
  `user_cpu_seconds`, and `system_cpu_seconds`, plus an `ok` helper for
  convenience.
- `started_at` is a wall-clock timestamp and `duration` is a monotonic duration
  in seconds. On Linux and macOS, the direct-command path owns the child reap
  through `os.wait4`, so it can report that child's user CPU time, system CPU
  time, and maximum RSS. Linux reports `ru_maxrss` in KiB and macOS reports it
  in bytes; both are normalized to `max_rss_bytes` in bytes. This path never
  subtracts process-global `RUSAGE_CHILDREN.ru_maxrss` high-water marks. On
  platforms without the child-specific wait interface, the CPU fields use the
  existing aggregate `RUSAGE_CHILDREN` fallback and are approximate under
  `run_concurrent`; `max_rss_bytes` remains `None`. Windows and platforms
  without child-resource accounting return `None` for all three resource
  fields. Pipeline-stage resource fields are always `None` because concurrent
  reaping cannot be attributed to individual stages.
- Output streams are decoded as UTF-8 with `errors="replace"` for undecodable
  bytes to avoid runtime errors while keeping observability. Both are
  `ExecutionContext` defaults (`_DEFAULT_ENCODING`, `_DEFAULT_ERROR_HANDLING`),
  so a caller can name another codec or handler per run. The pair deliberately
  differs from `subprocess.run(..., text=True)`, which uses
  `locale.getencoding()` (UTF-8 under UTF-8 Mode) and `errors="strict"`; a
  caller migrating a call that relied on `UnicodeDecodeError` names the strict
  handler explicitly, and a caller that needs the child's bytes uses byte mode
  instead.
- Environment overrides are supplied via an `ExecutionContext` and composed
  without mutating global state. The base they compose over depends on the
  active `EnvMode`: `INHERIT` and `OVERLAY` merge the overrides on top of
  `os.environ`, while `REPLACE` starts from an empty environment and keeps only
  what the overlays supply. "Empty" is a statement about what Cuprum renders,
  not a promise about what the child observes: the child's own start-up may add
  variables, and CPython's PEP 538 locale coercion sets `LC_CTYPE` in a child
  on a glibc host even when the rendered environment was empty. That variable
  is outside the composition, so `UNSET` cannot remove it.
- Cancellation sends `terminate`, waits 0.5s, and escalates to `kill` to ensure
  child processes are not left running.

### 8.1.1 CuprumContext Design Decisions

The following design decisions were made during implementation:

**Allowlist narrowing semantics:**

- When `narrow()` is called on the unrestricted default context with an empty
  allowlist, the empty allowlist is used directly as the new base, so the scope
  is explicitly restricted to no programs.
- When `narrow()` is called on a context with a non-empty allowlist, the
  provided allowlist is intersected with the parent's. This ensures narrowing
  can only remove programs, never add them.
- When narrowing an explicit restricted scope produces an empty allowlist, that
  empty allowlist remains restrictive. Nested scopes cannot use it as a new
  unrestricted base.
- This two-mode behaviour balances safety (can't widen) with usability (can
  establish base scopes).

**Hook ordering:**

- Before hooks are stored and executed in registration order (FIFO): parent
  hooks run before child hooks.
- After hooks are prepended and thus execute in reverse order (LIFO): child
  hooks run before parent hooks. This enables cleanup patterns similar to
  context managers.

**Catalogue activation:**

- `CuprumContext.catalogue` holds the catalogue the innermost
  `scoped(catalogue=...)` activated, or `None` outside any catalogue scope. The
  default context never carries a catalogue, so "no scope" stays
  distinguishable from "a scope activating `DEFAULT_CATALOGUE`".
- `_resolve_narrowed_catalogue` in `cuprum/context/_policy.py` replaces rather
  than intersects: a scope naming a catalogue wins outright, because a
  catalogue supplies program metadata as well as permissions, and entries from
  two catalogues cannot be merged. A `ScopeConfig` that names no catalogue
  inherits the active one.
- The field is `dc.field(default=None, compare=False)`. It is excluded from
  equality because it carries no permission semantics: two contexts that allow
  the same programs are equivalent for enforcement regardless of which
  catalogue supplied them.
- `sh.make` reads it through `_resolve_catalogue`, but the catalogue is
  consulted only at construction. The allowlist check at run time is a separate
  enforcement point and is unaffected by which catalogue built the command.

**ContextVar usage:**

- The global `_current_context` is a `ContextVar[CuprumContext]` with a default
  singleton context. The frozen dataclass design ensures the default is
  effectively immutable.
- Registration handles (`AllowRegistration`, `HookRegistration`) modify the
  context by replacing the current value rather than mutating it, preserving
  immutability guarantees.

**Hook and allow registration:**

- Both `HookRegistration` and `AllowRegistration` support manual `.detach()` and
  context manager usage.
- Detach is idempotent: calling it multiple times is safe.
- Registration modifies the current context immediately on construction; exiting
  a context manager block calls detach automatically.

### 8.1.2 Logging hook implementation notes

- A built-in `logging_hook()` registers paired before/after hooks that emit
  `cuprum.start` and `cuprum.exit` messages via the standard `logging` module.
- The default logger is `logging.getLogger("cuprum")` with start and exit levels
  set to `INFO`; both the logger and levels are configurable.
- Start events include the program and argv (with the program name prefixed) so
  that downstream log processors can reconstruct the full command line.
- Exit events include program, pid, exit code, duration (measured with
  `time.perf_counter()`), and lengths of captured stdout/stderr; lengths are
  zero when capture is disabled.
- Start times are tracked in a thread-safe `WeakKeyDictionary[SafeCmd, float]`
  guarded by a `threading.Lock` so entries are reclaimed even when after hooks
  are skipped (for example, on cancellation).
- Detaching the logging hook unregisters the after hook ahead of the start hook
  to respect `ContextVar` token order.

### 8.1.3 Structured execution events (observe hooks)

Implemented as `_LineEventEmitter`, a frozen slotted private dataclass in
`cuprum/_line_event_emitter.py`, built once per observed stream, after spawn,
when the pid is known. The composition table and factory remain in
`cuprum/_line_callbacks.py`. It binds the invariant half of a line event —
program, argv with the program name first, cwd, env, pid, stream, tags,
project, and exec_id — together with the observation's own `_emit_event`
dispatcher. The factory returns `None` when no observe hook is installed, so a
stream nobody emits events for prepares nothing. Every line then needs only
itself: `emit_line` passes a fresh frozen `ExecEvent`, one fresh clock read,
and the line to that unchanged dispatcher. The per-line `_EventDetails`
construction and the per-line `argv_with_program` walk are gone.

**The construction share is measured, not projected.** Pre-hoist the median was
34.2928%; post-hoist it is 29.9087%, over three matched capture pairs with a
candidate spread of 0.0423 points, against a limit of 30.0 that was revised
from 10% to 28% and then to 30%, both on 2026-09-27 with user approval, the
second revision on the measurement rather than a further projection. 100% of
the residual numerator now sits inside the generated `ExecEvent.__init__`, whose
`frozen=True` guard makes 27 `object.__setattr__` calls per construction; two
faster constructions were measured and declined as public-API or correctness
trades. The evidence is in
[`tee-hotpath-line-event-emission-5-2-1.md`](tee-hotpath-line-event-emission-5-2-1.md),
with raw captures under
[`profiling/5-2-1-line-event-emission/`](profiling/5-2-1-line-event-emission/README.md)
and the plan in
[the 5.2.1 plan](execplans/5-2-1-hoist-the-invariant-exec-event-and-event-details.md).

The structured event stream (`ExecEvent`) is exposed via `sh.observe()` and
implemented with the following decisions:

- **Event phases:** Cuprum emits `plan`, `start`, `stdout`, `stderr`, `stdin`,
  `stdin_error`, `exit`, `settled`, `timeout`, `teardown_error`,
  `capture_eof_grace_expired`, `pipeline_fail_fast`, and `stdio_error` phases
  for both single commands and pipeline stages — the declared `ExecPhase`
  values. `timeout`, `teardown_error`, `capture_eof_grace_expired`, and
  `stdio_error` are ancillary diagnostics rather than lifecycle phases.
  `capture_eof_grace_expired` is emitted only when a capturing drain exhausts
  its fixed `_CAPTURE_EOF_GRACE_S` budget with one or more readers still
  pending. `stdio_error` reports a standard-stream boundary that failed outside
  the stdin writer's pipe operations, and its `error_category` is what
  separates boundaries that raise the same exception class, letting an operator
  tell a failure in the caller's own producer from one in cuprum's write path.
  Pipeline stage events are tagged with a stage index and stage count.
- **Fail-fast decision:** a pipeline emits one `pipeline_fail_fast` event when
  a non-final stage is the first to fail and at least one other stage remains
  running. It is published before every other still-running stage — upstream
  producers and downstream consumers alike — is terminated, and carries that
  stage's `exec_id`, `stage_index`, and `stage_count`. The typed stage fields
  are not derived from caller-supplied tags. `MetricsHook` renders it as the
  `cuprum_pipeline_fail_fast_total` counter, labelled only by `program` and
  `project`; `TracingHook` renders it as a `cuprum.pipeline_fail_fast` span
  event on the failing stage's open span.
- **Correlation:** every event for one execution carries the same
  `ExecEvent.exec_id`, a stable token minted once per execution (per pipeline
  stage for pipelines). Consumers that track per-execution state — such as the
  tracing adapter's span map — must key on `exec_id` rather than `pid`, because
  the operating system can recycle a `pid` across executions. `pid` remains
  available for observability but is not a reliable correlation key. Legacy or
  manually constructed events may omit `exec_id` (`None`); such events cannot
  be correlated. Consumers should ignore an uncorrelatable `start` and create
  no span for it, and likewise ignore ambiguous `stdout`, `stderr`, `timeout`,
  `teardown_error`, `capture_eof_grace_expired`, `pipeline_fail_fast`, `exit`,
  and `settled` events rather than guess.
- **Line emission:** `stdout`/`stderr` phases are emitted per decoded line. Line
  terminators are removed, and the final partial line (when output does not end
  with a newline) is still emitted.
- **Environment mode:** every event carries `ExecEvent.env_mode`, the effective
  environment policy for the execution once the active context and any per-call
  policy have been composed. It is one of `EnvMode.INHERIT`, `EnvMode.OVERLAY`,
  or `EnvMode.REPLACE`, and it is present on every phase — including `plan`,
  `pipeline_fail_fast`, and the ancillary diagnostics — because it is known
  before the child is spawned and describes the whole execution rather than one
  measurement. It is `None` only on legacy or manually constructed events. A
  `REPLACE` policy discards the live parent environment, so a child that omits
  `PATH` can fail to resolve a bare program name before it ever starts; without
  the field a consumer sees an ordinary spawn failure and cannot tell it apart
  from an overlay run. The mode is a trusted value projected by Cuprum, never
  read from a caller tag: it is carried on the typed event, and `env_mode` is
  additionally a reserved observation-tag key — stripped from caller-supplied
  tags when the tags are built, with the REPLACE tag grafted only by production
  code. The logging adapter emits it as the `cuprum_env_mode` extra, the
  tracing adapter as the `cuprum.env_mode` span attribute, and the metrics
  adapter as the `env_mode` label on `cuprum_executions_total` (on the `start`
  phase) and `cuprum_failures_total`. A spawn failure has no `exit` event or
  child details, but its `settled(error)` event still records the terminal and
  failure counters with the effective mode. The typed policy and its
  composition rules are specified in
  [ADR-018](adrs/adr-0018-typed-environment-policies.md).
- **Capture mode:** every event carries `ExecEvent.capture_mode`, naming how the
  execution reports its captures: `CaptureMode.TEXT` for a decoded run and
  `CaptureMode.BYTES` for one started with `run_bytes()` or `run_bytes_sync()`.
  It follows `env_mode` in shape and in justification. It is present on every
  phase — including `plan`, `pipeline_fail_fast`, and the ancillary diagnostics
  — because it is resolved before the child is spawned and describes the whole
  execution rather than one measurement, and it is `None` only on legacy or
  hand-built events. It rides the typed event rather than an observation tag,
  because a caller may shadow any tag key and a mode a consumer cannot rely on
  would not serve its purpose; unlike `env_mode` it reserves no tag key, so
  nothing is stripped or grafted for it. The mode names how output is
  *reported* and never its contents, so it adds no unbounded value to any
  surface: the logging adapter emits `cuprum_capture_mode`, the tracing adapter
  `cuprum.capture_mode`, and the metrics adapter a `capture_mode` label on
  `cuprum_executions_total` and `cuprum_failures_total`. The label matters
  because a byte-exact run and a text run of the same command are otherwise
  identical in every counter and span attribute, leaving a timeout or teardown
  failure unattributable to the mode that hit it. The byte-preserving capture
  path the mode names is the addendum of 2026-10-01 in
  [ADR-007](adrs/adr-0007-subprocess-execution-module-boundaries.md).
- **Timing:** `ExecEvent.timestamp` uses wall-clock time (`time.time()`), while
  `ExecEvent.duration_s` uses a monotonic measurement (`time.perf_counter()`)
  between subprocess spawn and subprocess exit.
- **Tags:** Cuprum attaches a default `project` tag and runtime tags such as
  `capture`/`echo`. Callers can attach additional tags via
  `ExecutionContext.tags`; caller tags take precedence when keys overlap, with
  one exception: `env_mode` is a reserved key, so a caller-supplied value is
  stripped rather than honoured, and the effective policy is grafted by
  production code alone.
- **Async observers:** Observe hooks may be synchronous or async. Async hooks
  are scheduled as background tasks during execution and awaited before
  returning results, so `run_sync()` does not leak pending tasks. Retention is
  bounded per execution, not per stream: every stage of a pipeline shares one
  `pending_tasks` list, and the unfinished count is admitted against
  `_OBSERVE_TASK_CEILING` (256). Without a bound, a child that floods output
  while an async hook is installed schedules one task per line and retains
  every one of them until finalization, exhausting parent memory even when
  capture and echo are off. Two rules keep it bounded. First, settled tasks are
  pruned *during* execution: a successful task can never fail, and finalization
  reports only the earliest failed or cancelled task in list order, so
  everything else is discarded once its exception has been retrieved. Second,
  line observation admits work before dispatch — it checks the shared list and,
  when the unfinished count has reached the ceiling, waits for a task to settle
  before scheduling the next line's observation. Delivery therefore stays
  lossless and per-stream ordered, while a slow or blocked observer applies
  backpressure to the child through its pipe rather than growing the list.
  Capacity is checked once per event, so one event carrying several async hooks
  can leave the unfinished count at the ceiling plus one fewer than that hook
  count; the one settled failure finalization still needs may add one more
  entry to the raw list. Retention is observable through the same hooks: one
  that implements the one-method retention sink port receives each bounded
  sample, so the metrics and tracing adapters project retention without a
  second registration API, and a run nothing observes pays nothing. The metrics
  adapter projects every sample kind: depth, saturation, pruning, and
  capacity-wait duration. The tracing adapter records only what explains a
  backpressure episode — the capacity wait, and a prune that actually dropped
  settled tasks — because depth and saturation samples arrive on the per-line
  path, and tracing each one would grow the span with the line count. Because
  the dispatcher runs once per output line per hook, it decides whether to
  schedule from the hook's *result*, never from a classification of the hook: a
  `None` result — the only result a synchronous hook returns — is dismissed by
  one identity comparison, a native coroutine — the only result an `async def`
  hook returns — is recognized by one exact-type comparison against
  `types.CoroutineType`, and only a result that is neither reaches
  `inspect.isawaitable`. Every hook shape that works today keeps working,
  including a plain function or lambda that returns a coroutine, a bound async
  method, and an object with `async def __call__`. No hook classification may
  decide whether a result is scheduled: static classification cannot see a
  lambda or a decorated wrapper that returns a coroutine, so it could at best
  select a fast path, never establish correctness.

**The optimizations are proved equivalent, not merely asserted.** Roadmap item
5.2.3 adds a combinatorial event-parity suite in `tests/helpers/event_parity/`
that runs a matrix of real children — the full product of four hook kinds,
eight output modes, and three subjects, plus byte mode and concurrent runs —
and judges every line event against one specification: that it equals its
stage's `start` event outside the line fields, carries the workload's literals,
arrives once in order, and is stamped with its own fresh reading of the
injected wall clock. The reading relation is checked in sequence, not only as a
set: the k-th emission must carry the k-th reading the injected clock took
after the per-stage spawn reads are removed, so two events that exchange their
readings are rejected even though every reading is still a fresh, distinct one
that the result's `started_at` accounts for. Each optimization was judged
within its own pair of single-commit trees (`7b86b904`/`71aaf3ebe` for 5.2.1,
`4419c7c6`/`c0e871fc5` for 5.2.2): both trees satisfy the clauses their runs
checked, in every cell, so by that determination each pair emits the same
values for the fields the item names. Which clauses those were is part of the
result, and the pairs were re-run three times as the checker was repaired. The
first pass compared every line event with its stage's `start` event and checked
the literals for all fields but `env_mode`, whose literal it had no row for; it
covered the line semantics and which clock readings occur, but not their
multiplicities, because its time rule compared the readings as a set. It also
copied the pipeline stage tags from the event it was judging, so it establishes
nothing about those tags. The second added the `env_mode` literal, the
independent tag expectation and attribution, T4 as a multiset, and T5 on `at`,
plus the exact witnesses. The third, and only the third, added the
reading-sequence relation (T6) described above, together with the iterator,
raw-byte, and pinned-backend checks. So the sequence relation is established by
the third pass alone, and the earlier passes' identical figures show that the
stricter checker found nothing the looser ones missed — they do not extend what
the looser ones proved. The timestamp clause is the one relation that is not a
per-field literal: it ties each event to the reading taken for that emission in
the order the hooks observed the events, so two trees emit the same timestamp
for the same emitted event. It does not order stdout against stderr — Cuprum
does not guarantee that — so a named line on each stream may carry either
reading depending on which stream the run drained first; both are the correct
reading of the emission that delivered it. The wall-clock invariant carries a
per-child term as well as a per-event one, because `wall_clock_started_at` is
read once when a child is spawned, over and above the once-per-event reading a
line takes. `SafeCmd.lines()` reports the same spawn-time wall-clock reading on
its completed result, so T4 compares it against the reading no event carries
just as it does for every other subject. The full commands, counts, and results
are in [the developers' guide][event-parity-guide] and the completed execution
plan `docs/execplans/5-2-3-combinatorial-event-parity-suite.md`.

### 8.1.4 Timeouts

This section describes Cuprum's timeout behaviour and the resolution order used
when defaults are layered.

Execution timeouts remain optional. The default 50 ms presentation settlement
allowance limits the wait for delivery and closing independently of execution.

- **Default off:** Timeout is `None` unless explicitly set.
- **Per call:** `timeout` parameters on `SafeCmd.run` / `run_sync` and
  `Pipeline.run` / `run_sync` offer a one-shot timeout.
- **Scoped default:** `CuprumContext` carries runtime defaults, so a context
  manager can set a timeout once and have it apply to calls that do not pass a
  `timeout` value.

Rationale: The explicit parameter matches `subprocess.run` and plumbum, keeping
timeouts discoverable at the call site. The scoped default uses existing
context mechanics to apply policy without mutating global state.

Example usage:

```python
cmd.run(timeout=5.0)
cmd.run_sync(timeout=2.5)

with sh.scoped(ScopeConfig(timeout=3.0)):
    cmd.run_sync()
```

Resolution order for timeouts:

1. Explicit `timeout` argument to `run` / `run_sync` when not `None`.
2. If an `ExecutionContext` is provided and its `timeout` is not `None`, use
   it. When the context is omitted, or when it is provided with `timeout=None`,
   continue to the scoped default instead of forcing "no timeout".
3. `CuprumContext` runtime default; when unset, no timeout is enforced.

Providing `ExecutionContext(timeout=None)` is treated the same as omitting the
context; resolution continues to the scoped default when present.

`SafeCmd.lines()` resolves its deadline twice. Preparation resolves it eagerly,
so a stream is not prepared with an obviously stale record, but iteration is
deferred: the generator body runs in the task that pulls the first event, which
may be a different task, and possibly a different `scoped()` block, from the
one that called `lines()`. `_iter_line_events` therefore re-runs the same
resolution in the consuming context, and the result replaces the prepared value
on the execution bundle. The important consequence is that the scoped-default
term is read from the *consuming* scope: a stream built with no timeout, then
iterated under a deadline, runs under that deadline rather than unbounded. An
explicit non-`None` argument (including `0`) and `ExecutionContext.timeout`
still take precedence, and an argument of `None` falls through rather than
disabling timeouts.

Deferred authorization follows the same pattern. The eager `_enforce_allowlist`
call in `lines()` remains a fail-fast check, but the binding check happens in
`_iter_line_events` before the queue, the result future, the plan event, the
before hooks, or the coordinator task exist. A denial there raises
`ForbiddenProgramError` to the consumer, leaves `stream.result` as `None`, and
spawns nothing; if preparation had already started the bounded output-delivery
worker, the refusal path closes it so a denied stream cannot park a daemon
thread.

Test scenario: within `with sh.scoped(ScopeConfig(timeout=3.0)):`, passing
`ExecutionContext(timeout=None)` should still apply the 3.0s scoped timeout.

Semantics (aligned with `subprocess.run` and plumbum):

- `timeout` is a wall-clock limit in seconds (float accepted).
- A configured `timeout` gives the exit wait and post-exit collection one
  shared budget. With bounded delivery, a command or pipeline samples its
  monotonic clock before sink opening. Opening and slow process creation reduce
  the remaining time. With explicit inline delivery, a direct command or
  `lines()` starts its clock before spawn, while a pipeline starts at
  collection after spawning its stages. Inline sink operations can block
  deadline handling. Preparation before the clock sample lies outside the
  budget. Expiry reports the configured timeout in diagnostics and
  `TimeoutExpired.timeout`.
- On expiry during bounded opening, Cuprum retires any late session without
  spawning a child. For a running process, Cuprum requests termination, waits
  for `cancel_grace` and kills if needed.
- Raise a `TimeoutExpired` exception that mirrors
  `subprocess.TimeoutExpired`:
  - `.cmd` contains the executed argv (or a pipeline description).
  - `.timeout` contains the configured timeout value.
  - `.stdout` / `.stderr` carry any captured output, so callers can inspect
    partial results (set to `None` when `capture=False`).
- Pipeline stages share the same deadline. On expiry Cuprum terminates all
  running stages. Partial output is surfaced using the same capture rules as
  successful runs (final stage stdout plus all stderr when capture is enabled).

For screen readers: The following sequence diagram shows the logging hook's
start and exit sequence around one command. The user calls `run_sync()` on a
`SafeCmd`, which invokes the `on_start` hook. That hook first asks the logger
whether the *exit* level is enabled — not the start level — because the only
reason to take a timestamp now is to compute a duration for the exit record
later; when it is enabled, the hook takes the store's lock, records
`time.perf_counter()` against the command, and releases the lock. It then asks
whether the start level is enabled and, if so, logs the `cuprum.start` record.
The `SafeCmd` executes the process, then invokes the `on_exit` hook with the
command and the resulting `CommandResult`, and only then returns that result to
the user — `_execute_with_hooks` dispatches the after-hooks before its own
return, so a hook cannot observe a command the caller has already been told
about. The exit hook asks again whether the exit level is enabled: if it is
disabled it returns immediately, leaving nothing to clean up because nothing
was stored; if it is enabled it takes the lock, pops the recorded start time —
removing the entry, so the store cannot grow without bound — releases the lock,
computes `duration_s`, and logs the `cuprum.exit` record.

```mermaid
sequenceDiagram
    actor User
    participant SafeCmd
    participant BeforeHooks as on_start
    participant AfterHooks as on_exit
    participant StartTimes as start_times_store
    participant Logger

    User->>SafeCmd: run_sync()
    SafeCmd->>BeforeHooks: on_start(cmd)

    Note over BeforeHooks,StartTimes: Start hook
    BeforeHooks->>Logger: isEnabledFor(exit_level)
    alt exit logging enabled
        BeforeHooks->>StartTimes: lock.acquire()
        BeforeHooks->>StartTimes: start_times[cmd] = time.perf_counter()
        BeforeHooks->>StartTimes: lock.release()
    end
    BeforeHooks->>Logger: isEnabledFor(start_level)
    alt start logging enabled
        BeforeHooks->>Logger: log(start_level, cuprum.start ...)
    end

    SafeCmd->>SafeCmd: execute process

    SafeCmd->>AfterHooks: on_exit(cmd, result)

    Note over AfterHooks,StartTimes: Exit hook
    AfterHooks->>Logger: isEnabledFor(exit_level)
    alt exit logging disabled
        AfterHooks-->>SafeCmd: return
    else exit logging enabled
        AfterHooks->>StartTimes: lock.acquire()
        AfterHooks->>StartTimes: started_at = start_times.pop(cmd, None)
        AfterHooks->>StartTimes: lock.release()
        AfterHooks->>AfterHooks: compute duration_s
        AfterHooks->>Logger: log(exit_level, cuprum.exit ...)
    end

    SafeCmd-->>User: CommandResult
```

*Figure 7: Sequence of start/exit logging hook execution.*

For screen readers: The following sequence diagram shows how a subprocess
timeout is turned into the public `TimeoutExpired`.
`_handle_subprocess_timeout` first calls `_resolve_timeout_payload`, passing
the timeout exception and a `_TimeoutFallback`, and receives a
`_SubprocessTimeoutDetails` payload carrying the timeout, captured stdout and
stderr, and the exit time. It then reads the process exit code through
`_get_exit_code`, emits an exit event via `_emit_exit_event` using
`_ExitEventDetails`, and finally calls `_raise_timeout_expired`, which raises
`TimeoutExpired` back to the caller.

```mermaid
sequenceDiagram
    participant Caller
    participant _handle_subprocess_timeout
    participant _resolve_timeout_payload
    participant _emit_exit_event
    participant _raise_timeout_expired
    participant _get_exit_code

    Caller->>_handle_subprocess_timeout: ctx, exc
    _handle_subprocess_timeout->>_resolve_timeout_payload: exc, _TimeoutFallback
    _resolve_timeout_payload-->>_handle_subprocess_timeout: _SubprocessTimeoutDetails payload
    _handle_subprocess_timeout->>_get_exit_code: ctx.process
    _get_exit_code-->>_handle_subprocess_timeout: exit_code
    _handle_subprocess_timeout->>_emit_exit_event: _ExitEventDetails
    _handle_subprocess_timeout->>_raise_timeout_expired: _TimeoutContext, exc
    _raise_timeout_expired-->>Caller: TimeoutExpired (exception)
```

*Figure 8: Subprocess timeout handling, from payload resolution to
`TimeoutExpired`.*

Both timeout variants converge on one payload, so the resulting
`TimeoutExpired` reports a concrete timeout whichever path expired: a
`_SubprocessTimeoutError` from the stream-timeout path already carries its
captured payload and is used verbatim, while a bare `TimeoutError` is resolved
from the `_TimeoutFallback`.

### 8.1.5 Subprocess execution module boundaries

The private subprocess implementation is divided by lifecycle concern while
preserving the `SafeCmd.run()` execution contract:

- `cuprum/_subprocess_execution.py` owns runner orchestration and assembling
  the `CommandResult`. It remains the composition root for a run: it decides
  whether each stream is consumed, and it calls `_spawn_subprocess`,
  `_build_stream_config`, and `_spawn_stream_consumers` to act on that decision.
- `cuprum/_subprocess_spawn.py` owns the spawn binding: mapping each resolved
  stdio onto the value the spawn layer receives, opening a cuprum-owned target
  file immediately before the fork and closing cuprum's copy immediately after,
  and the spawn call itself. Its ownership rule is narrow on purpose — only
  library-owned resources are closed — so a borrowed descriptor or file object
  is never closed by cuprum, while a borrowed file object is flushed before the
  spawn so buffered caller-side bytes reach the child. The mapping is where
  borrowed and owned descriptors are told apart, which is why pipe-ness travels
  as an explicit `pipes` set: the one piece of the resolution the stdio value
  cannot express for itself. It was split out of `_subprocess_execution` so
  that module stays within the Pylint module ceiling, and
  `_subprocess_execution` re-exports `_spawn_subprocess`, so callers and
  monkeypatch targets resolve the same name as before. See the
  [ADR-007](adrs/adr-0007-subprocess-execution-module-boundaries.md) addendum
  of 2026-09-27.
- `cuprum/_subprocess_startup_abandon.py` owns the reclaim of a child whose
  startup failed after the spawn but before any route that would wait for,
  drain, and reap it was entered. `_abandon_started_process` runs one fixed
  sequence behind a single `_shielded_cleanup`: terminate and reap the child
  under the run's own process-group policy, cancel and gather every task the
  failed setup had already started, close stdin, discard stdout and stderr to
  end-of-file, close their parent-side transports, then release the capture
  accumulators. Ordinary cleanup failures are suppressed per step, so the error
  the caller is already unwinding reaches it unchanged; a cancellation
  propagates only after the sequence completes. `_record_started` is the
  companion the setup calls as it creates each task, so a consumer that fails
  to start cannot hide one that is already running. See the
  [ADR-007](adrs/adr-0007-subprocess-execution-module-boundaries.md) addendum
  of 2026-10-30.

For screen readers: The following sequence diagram shows how a child spawned by
`_start_owned_process` is reclaimed when the startup step that follows the
spawn fails. `_start_owned_process` guards only the `start` event emission and
the construction of the started run, so it passes no task list to
`_abandon_started_process`: a failure there means no consumer or writer had
been started yet. The reclaim terminates and reaps the child, closes stdin,
discards stdout and stderr to end-of-file, and closes their parent-side
transports, so the observer's error reaches the caller only after the child and
its pipes have been released. When the `start` event returns, the started run
is returned instead. The streamed run and the direct run guard their own
post-spawn setup the same way, passing the tasks and captures each had recorded
by the point of failure.

```mermaid
sequenceDiagram
    participant Caller
    participant Spawn as _start_owned_process
    participant Process as ChildProcess
    participant Abandon as _abandon_started_process
    participant Tasks as StartedTasks
    participant Pipes as ProcessPipes

    Caller->>Spawn: _start_owned_process()
    Spawn->>Process: spawn child
    Spawn->>Spawn: observation.emit("start")
    alt the start event raises
        Spawn->>Abandon: _abandon_started_process(process, stamped)
        Abandon->>Process: _terminate_all_shielded()
        Abandon->>Process: reap child
        Abandon->>Tasks: no started task to cancel
        Abandon->>Pipes: _close_stdin()
        Abandon->>Pipes: _discard_to_eof(stdout, stderr)
        Abandon->>Pipes: close output transports
        Abandon-->>Spawn: cleanup complete
        Spawn-->>Caller: re-raise the observer's error
    else the start event returns
        Spawn-->>Caller: return _StartedRun
    end
    Note over Caller,Abandon: Streamed and direct runs guard their own setup,<br/>passing recorded tasks and captures.
```

*Figure 9: Startup abandonment after a post-spawn failure, from
`_start_owned_process` to `_abandon_started_process`.*

- `cuprum/_subprocess_stream_run.py` owns streamed single-command execution:
  waiting for process exit, reconciling the stdin writer and both stream
  consumers exactly once, and returning their captured payloads and settled
  relay diagnostics. `_StreamConsumerSpawnContext` carries the stream
  configuration, process identifier, and per-stream collectors into the
  consumer tasks; `_RunTaskOwnership` retains those consumers and collectors
  until the one success or teardown reconciliation point.
- `cuprum/_subprocess_streams.py` owns single-command stream-consumer
  *construction* and *routing*: `_create_stream_callback` composes the per-line
  callback, `_prepare_stream_spawn` resolves the config pair before any
  consumer starts, and `_spawn_stream_consumers` creates the pair of consumer
  tasks. The config construction itself lives in `cuprum/_stream_config.py`:
  `_resolve_stream_sink` chooses the destination for each mirrored stream — a
  live presentation-sink session's log, the execution context's configured
  sink, or the process's own stream — `_build_stream_config` assembles the
  stdout `_StreamConfig`, and `_resolve_stream_configs` derives the stderr
  config from it. Fixing the stderr config's echo, sink, and
  `EchoStream.STDERR` on the derived config is what keeps the two streams
  distinguishable when both sinks resolve to one object, and it is where the
  idle monitor's mirror cursor reaches the configs whose resolved sink is the
  keepalive's destination. The per-line callback is composed from the observe
  hooks and the caller's `on_line`, so `SafeCmd.run()` and `SafeCmd.lines()`
  share one composition point. Because both entry points reach the consumers
  through this one module, a patched reader covers both. It is the
  single-command counterpart of `cuprum/_pipeline_stage_streams.py`;
  `cuprum/_subprocess_streams.py` re-exports the three config helpers, and
  `cuprum/_subprocess_execution.py` re-exports `_build_stream_config`, so
  callers and monkeypatch targets resolve the same names as before. This
  boundary exists to keep `_subprocess_execution` within the Pylint module
  ceiling once the idle-heartbeat wiring joined the stream configs; see the
  [ADR-007](adrs/adr-0007-subprocess-execution-module-boundaries.md) addendum
  of 2026-09-16.
- `cuprum/_idle_heartbeat.py` owns the idle heartbeat's *timing*: interval
  validation and normalization, the `_IdleSchedule` state machine that decides
  when a keepalive is due, the `_IdleMonitor` watchdog task, its start/stop
  lifecycle, and the activity hook the stream consumers drive. It also creates
  and retains the `_MirrorCursor`, which records where the keepalive's
  destination ended up.
- `cuprum/_idle_diagnostic.py` owns the heartbeat's *presentation*: rendering
  one bounded, ASCII-safe keepalive line, resolving and writing it to the
  parent's diagnostic sink, and the failure policy when that write raises.
  Nothing there reads a clock, a process, or a child's output.
- `cuprum/_subprocess_stdin.py` owns writing supplied stdin as a complete
  payload, closing the pipe, early-close diagnostics through the `cuprum.stdin`
  logger, and `_spawn_stdin_writer`, the single entry point either kind of
  source is started from. `_spawn_run_stdin_writer` is the single entry a run's
  start paths call: it creates the `_StdinWriterLog` its exit race reads and
  binds the run-scoped `_StdinWriterContext` — the stream encoder, the
  observation and that log — so neither is assembled per caller.
- `cuprum/_subprocess_stdin_stream.py` owns the streaming source: pulling an
  async producer's chunks one at a time, writing each and draining it before
  the next pull, and deciding which failures are the producer's rather than the
  child's.
- `cuprum/_subprocess_stdin_errors.py` owns building the `StdinSourceError` a
  classified producer or encoder failure raises. It reads neither the sink nor
  the process, so it sits below the pull loop rather than inside it.
- `cuprum/_subprocess_timeout.py` owns timeout data and translation to the
  public `TimeoutExpired` error, plus exit-event helpers shared with normal
  completion.
- `cuprum/_subprocess_deadline.py` owns the child-exit half of ending a run:
  how long to wait for a child, which exception a cancelled wait raises, and
  what a deadline expiry does to the child. `_wait_for_exit_code` awaits the
  process and terminates it on cancellation, without a timeout of its own, and
  `_wait_for_exit_code_within_timeout` applies `execution.timeout` around it
  and translates expiry into the public timeout surface. Termination goes
  through `_terminate_all_shielded`, so a caller cancelling during the grace
  period cannot skip the `SIGKILL` escalation. `_deadline_for_collection` sits
  beside them because the remainder it returns is only meaningful against the
  reference the exit wait was scheduled from. Nothing here touches the parent's
  stream tasks, which is what keeps a reader wedged on a pipe from delaying the
  termination that lets it reach EOF. It was split out of `_subprocess_wait`,
  which re-exports its names, so the single-command run, the line-stream
  coordinator, and the timeout test modules keep one import path. See the
  [ADR-007](adrs/adr-0007-subprocess-execution-module-boundaries.md) addendum
  of 2026-09-27.
- `cuprum/_stream_consumer_errors.py` is the leaf that owns
  `ConsumerCancelledError` and the `ConsumerStreamName` literal. The error is
  the public spelling of a consumer that ended cancelled before end of stream;
  both `cuprum` and `cuprum.sh` re-export it, and the stream vocabulary is
  cross-checked against `cuprum.lines.LineStreamName` in the public-surface
  tests.
- `cuprum/_subprocess_task_outcomes.py` owns the classification of a settled
  monitored task: the writer's pre-unwind `_StdinWriterLog` publication, the
  writer and consumer outcome queries, and the completion-ordered post-exit wait
  `_await_consumer_outcomes`. The rendezvous imports `_consumer_failure` and
  `_stdin_writer_failure` from it. See the ADR-007 addendum of 2026-11-27.
- `cuprum/_subprocess_rendezvous.py` owns the race that ends a run on a stream
  task's failure rather than on the child's exit.
  `_await_exit_or_writer_failure` waits on the exit wait, the stdin writer, and
  the observed stream consumers together, and a settled exit is its outcome
  outright even while a monitored task is still pending. A producer that dies,
  or a callback that raises while the child would still be running, therefore
  surfaces as its own error instead of being reported as `TimeoutExpired`. A
  consumer that ends cancelled, or returns while preserving a partial capture,
  is an outcome too: its pipe is undrained, so the run ends there and reports a
  `ConsumerCancelledError` naming the stream rather than waiting on an exit
  that cannot arrive. A cancelled stdin writer remains quiet teardown, and a
  task that merely finishes leaves the exit wait running. After the exit, both
  single-command supervisors share `_await_consumer_outcomes`, which classifies
  completions in order and stops on the first failure. Every settled consumer
  is classified before it is dropped, including one whose done callback has not
  run yet, and consumers already settled when the wait begins are attributed in
  stream order. The `_CapturedDrain.reached_eof` marker is what distinguishes a
  short preserving drain from an end-of-file one. The owned-handle and pipeline
  routes do not race their readers: they wait for the process, or every stage,
  and reconcile afterwards, so a reader failure there surfaces at finalization.
  A route that stops the run before its streams drained also has to release the
  child's output transports: a reader cancelled before end-of-file leaves its
  descriptor with the transport that owns it, and a descendant holding an
  inherited write end prevents the end-of-file that would otherwise close it.
  `_release_output_transports` and the `_releasing_output_transports` context
  manager it is composed through live in
  `cuprum/_subprocess_startup_abandon.py`, so every early stop uses one
  primitive. The streamed exit wait releases them from each of its failure
  handlers; the streamed route's own post-exit collection does so in
  `_settle_group_and_reconcile_consumers`; the line stream does so in
  `_run_line_stream_teardown`, which every line-stream early stop reaches, and
  in the shielded abandonment of a run whose startup failed, heartbeat stop
  included. Each composes the release with its reconciliation under one shield,
  so a cancellation interrupting the settling cannot skip it. The pipeline
  coordinator does not release transports itself: `cuprum/_pipeline_collect.py`
  waits for every stage and reconciles its readers afterwards, and its
  early-close behaviour is tracked by issue #552. The exit wait is passed in
  already constructed, so each caller resolves
  `_wait_for_exit_code_within_timeout` from its own module namespace. It was
  split out of `_subprocess_wait`, which re-exports the name, so the
  single-command run, the line-stream coordinator, and the timeout test modules
  keep one import path. See the
  [ADR-007](adrs/adr-0007-subprocess-execution-module-boundaries.md) addenda of
  2026-09-27, 2026-11-15, and 2026-11-27.
- `cuprum/_subprocess_wait.py` owns the reconciliation half of *ending* a run:
  cancelling the stdin writer and settling the run's stream consumers as one
  shielded cleanup unit. It keeps `_drain_context` beside
  `_reconcile_run_tasks`, its only consumer, because the context exists to
  serve that one reconciliation and reads its cancellation policy from the
  tasks it is given, and it re-exports the deadline names so callers keep one
  import path. The race that decides *which* of the two ends the run lives in is
  `_subprocess_rendezvous.py`. `cuprum/_stream_drain.py` owns the drain rules
  that reconciliation runs: draining the stream consumers exactly once. Its
  explicit drain interface uses `_RunTaskOwnership` to bundle the optional
  stdin-writer task with the stdout and stderr consumer tasks, `_DrainContext`
  to carry capture and observability settings, and
  `_reconcile_run_tasks(tasks, context)` to cancel stdin before settling both
  consumers as one shielded cleanup unit. The two shared types live in
  `cuprum/_subprocess_wait_types.py`, which is what lets the wait module import
  them without reaching into the drain. A capturing drain gives readers a
  bounded `_CAPTURE_EOF_GRACE_S` window to observe EOF before cancellation,
  maps an absent reader result to the empty value of the run's capture mode,
  and therefore keeps captured timeout output deterministic; non-capturing
  drains skip the window and retain `None`. Both were split out of
  `_subprocess_execution` so that module stays about orchestration — spawning,
  wiring streams, assembling the result.
- When the `_CAPTURE_EOF_GRACE_S` window expires with readers still pending,
  `_stream_drain` uses `_timeout_reporting` to emit one correlated
  `capture_eof_grace_expired` `ExecEvent`. The event carries the execution's
  `exec_id` and `pid`, `operation="drain"`, `eof_grace_s`, and
  `pending_readers`. `MetricsHook` projects it to
  `cuprum_capture_eof_grace_expired_total` with only `program` and `project`
  labels, while `TracingHook` adds a `cuprum.capture_eof_grace_expired` event
  to the matching span. No captured stream payload is emitted in that event.
  Unexpected reader failures remain separately reported as `teardown_error`.
  The reporting itself lives in `_report_eof_grace_expiry`, which takes the
  readers the caller awaited as an arbitrary-length tuple. It is shared because
  the condition it describes is not specific to a two-stream run: a pipeline
  awaits one stderr reader per stage plus at most one final stdout reader, and
  both routes must count pending readers and report the expiry identically.
  Only the *wait* stays route-specific, because the direct run's hookable
  `_await_capture_eof_grace` is typed over its stdout/stderr pair while the
  pipeline composes its own `asyncio.wait` over N readers.
- The deadline bounds the post-exit collection, not only the wait for the
  child. `_subprocess_wait._deadline_for_collection` computes what is left of
  the configured `timeout` at the point collection begins, measured from the
  same reference the exit wait used, so a child that exited promptly does not
  hand the following collection a fresh full budget. Bounded pipelines reuse
  the pre-opening timestamp described below. An inline pipeline starts its
  clock at collection. With `timeout=None` there is no execution deadline.
  Bounded delivery allows one separate settlement window for drain and close
  (50 ms by default). The process cleanup allowances include `cancel_grace`,
  the 0.25 s `_CAPTURE_EOF_GRACE_S` window once per capturing run, and up to
  1.25 s to settle a stdin writer for a run given `stdin` data: its 0.5 s pipe
  close, two 0.25 s producer-finalization windows, and one 0.25 s scheduling
  grace. A pipeline takes no stdin, so it owes only the first two. Every run
  that owns its process group owes one more allowance on an expiry route: the
  `_POST_KILL_SETTLEMENT_S` wait of up to one second that `_process_group`
  applies after forcibly killing the group. Every owning teardown reaches that
  wait, but not through one helper: a direct run, a streamed run, and a
  `lines()` run call `_settle_owned_group_before_draining`, the owned handle
  has its own equivalent in `cuprum._process_handle.coordinator`, and a
  pipeline reaches the same wait through `_terminate_all_shielded`, because it
  owns several stage groups rather than one. A run that inherits its caller's
  group settles nothing and owes no such wait.

For screen readers: The following sequence diagram shows how
`_drain_stream_consumers` gives capturing stream readers a bounded EOF-grace
period. The drain asks consumers to read chunks; if EOF arrives within grace,
the captured payload is returned. If grace expires while readers remain
pending, telemetry records the expiry, consumers are settled once, and their
deterministic captured result is returned.

```mermaid
sequenceDiagram
    participant Drain as _stream_drain
    participant Consumers as Stream consumers
    participant Reader as StreamReader
    participant Telemetry as Exec telemetry

    Drain->>Consumers: _drain_stream_consumers(consumers, context)
    Drain->>Consumers: _await_capture_eof_grace(consumers, context)
    Consumers->>Reader: read(_READ_SIZE)
    alt EOF observed within grace
        Reader-->>Consumers: empty chunk
        Consumers-->>Drain: captured payload
    else grace expires with readers pending
        Drain->>Telemetry: _report_capture_eof_grace_expiry(...)
        Drain->>Consumers: _settle_consumers(consumers, discard_on_cancel)
        Consumers-->>Drain: deterministic captured result
    end
```

*Figure 10: Capturing drain EOF-grace sequence.*

- `cuprum/_pipeline_settlement.py` owns the one sequence that ends an expired
  pipeline and reports what its readers had captured: terminate the stages,
  reconcile the inter-stage pumps, and settle the readers. Settlement supplies
  its own bounded EOF grace there, because the expiry route has already spent
  the run's budget and has no remaining deadline to observe under; see the
  pipeline collection passage below. Both routes that can discover an expiry,
  the stage wait and the final output gather, call this one sequence so they
  cannot drift apart. The module is the pipeline counterpart of the
  `_stream_drain` entry above: that one owns the direct run's two-stream drain,
  this one owns the collection a pipeline runs after its stages have been
  waited on.
- `cuprum/_timeout_reporting.py` owns the two channels a timeout or teardown
  failure is reported on — the structured `cuprum.timeout` log record and the
  `timeout` / `teardown_error` observe events — and the `_report_*` helpers
  that pair them so the channels cannot drift. It is a separate module because
  the surface is shared: both the single-command wait path and the pipeline
  deadline path report through it, and the pipeline caller cannot import
  `_subprocess_timeout` without closing an import cycle.
- `cuprum/_subprocess_context.py` owns small shared context helpers used across
  the subprocess modules (`_cwd_arg`, `_sh_module`, and
  `_ownership_spawn_kwargs`, which converts a process-group policy into the
  spawn keyword `start_new_session` for both spawn routes).

Pipeline spawning applies the same ownership rule per stage. `_pipeline_spawn`
uses `_SpawnedPipelineStages` to retain started processes, capture tasks, start
times, and the stderr/final-stdout collector pairs while stages are being
spawned. `_pipeline_stage_streams` selects descriptors and creates those
consumers; `_pipeline_collect` settles and reads each collector after its stage
outputs settle, then `_pipeline_results` assigns the records to the owning
stage result in stage order.

Pipeline stage waits and output gathering share one absolute deadline. For
bounded delivery, `_prepare_pipeline_presentation` samples the first stage's
monotonic clock before sink opening and stage spawn. `_collection_deadline`
adds the configured timeout to that timestamp. With explicit inline delivery it
uses the start of collection after spawn instead. `_collect_pipeline_inputs`
gives the stage wait the remaining budget and the gather only what is left. A
descendant holding inherited pipes cannot renew the budget.

`_pipeline_stream_results._bounded_payloads` expresses the bound as
`asyncio.wait`'s remaining timeout rather than as a cancellation, so a reader
that already produced a payload keeps it and one still running is reported
unfinished. Unfinished readers are then settled through
`cuprum._pipeline_settlement`, which terminates the stages before it cancels
anything — the termination is what releases the pipes and lets a reader capture
what its stage had already written. Both the wait-timeout route and the success
route that discovers an unfinished gather call that one sequence, so a pipeline
cannot report output that depends on which route ended it.

The expiry route observes nothing. Both ways it is reached have already spent
the run's budget — the stage wait consumed it, or the final gather did — so a
second bounded wait could only report every reader unfinished, and would give a
reader's own failure the chance to replace the expiry the caller is owed.
`_unobserved_pipeline_outputs` therefore reports the readers with no
observation and `finished=False`, and the settlement supplies the bounded EOF
grace itself before cancelling and reading them. The success route keeps its
deadline-bounded gather, because there the failure of a reader is what ends the
run and must be reported.

Pipeline startup is separated from pipeline termination for the same reason the
single-command path separates them. `cuprum/_pipeline_spawn.py` starts the
stages, arms the idle heartbeat once the first stage is actually running, and
owns `_cleanup_spawned_processes`, the teardown of a *partial* spawn.
`cuprum/_process_lifecycle.py` keeps the subprocess handles and the shared
`_shielded_cleanup` primitive, and executes the fail-fast, timeout, and error
teardown decisions the waiter makes. It delegates the two per-process questions
teardown asks — what a signal is delivered to, and what a completed teardown
waits for — to `cuprum/_process_signal.py`, which is the only module that has
to know whether a run owns its child's process group. The second question is
answered per policy: an inherited-group run settles when its direct child does,
while an owning run settles only when the group its child led has emptied, so a
descendant left running after the child exits — the child having been reaped
included — is still reached. Splitting startup from termination keeps each
module within the Pylint module ceiling while leaving every helper that
existing importers reach importable from its previous definition site.

The runner composes the specialized modules; neither specialized module owns
public command APIs or creates subprocesses. This separation keeps the timeout
and stdin lifecycles independently testable without altering observable
execution, cancellation, timeout, or event semantics. The accepted rationale
and alternatives are recorded in
[ADR-007](adrs/adr-0007-subprocess-execution-module-boundaries.md).

### 8.1.6 Detached command launch

Every entry point described above owns its child: `run()` and `lines()` wait
for exit and reconcile the streams, a timeout terminates the child, and an
`OWN_GROUP` run tears down the group it created. That ownership is the reason
the managed surface is safe to offer, and it is also why none of it can express
"start this program and let it outlive me". A caller who drops a
`RunningCommand` handle does not detach anything — the child was never handed
over, so it keeps running as an untracked child of the launcher and no receipt
names it.

`SafeCmd.launch_detached()` and `SafeCmd.launch_detached_sync()` are therefore
a separate entry point rather than a flag on the existing ones. A detach flag
would have to answer the capture, echo, timeout, and process-group questions
differently inside the runner, and every answer would be a managed execution
default that some other caller depends on. The separate entry point leaves the
managed surface untouched and makes the ownership change legible at the call
site, which is the property a reviewer of a consuming codebase most needs.

The launch keeps everything that selects *what* runs: the allowlist check
against the current scope, the executable binding, the argument vector, the
environment overlay and its mode, and the working directory are resolved by the
same helpers a managed run uses. What changes is the lifecycle. The child is
spawned with `start_new_session=True`, so it leads its own POSIX session and
process group; its three standard streams are the kernel's null device, so it
holds no launcher-owned pipe and reads end-of-file on stdin; and the process
object is a private `Popen` subclass whose finalizer does nothing, so dropping
it neither warns about the worker nor reclaims it.

For screen readers: The following sequence diagram follows one synchronous
detached launch from the caller to the worker. `SafeCmd` delegates to
`_launch_detached`, which runs the allowlist check, the platform guard, the
executable resolution, and the executable binding in that order, then calls
`_spawn_detached`. The spawn starts the worker with its standard streams on the
kernel's null device and a new POSIX session, and hands back a private `Popen`
object once `exec` succeeds and a PID exists. `_launch_detached` builds the
`DetachedLaunch` receipt from that object. Once the receipt reaches the caller,
the worker is the caller's to terminate and reap.

```mermaid
sequenceDiagram
    participant Caller
    participant SafeCmd
    participant LaunchCore as _launch_detached
    participant Spawn as _spawn_detached
    participant Worker

    Caller->>SafeCmd: launch_detached_sync(context)
    SafeCmd->>LaunchCore: _launch_detached(cmd, context)
    LaunchCore->>LaunchCore: _enforce_allowlist(cmd)
    LaunchCore->>LaunchCore: _ownership_spawn_kwargs(OWN_GROUP)
    LaunchCore->>LaunchCore: _resolve_executable_for(cmd, cwd)
    LaunchCore->>LaunchCore: _bound_executable(program, path)
    LaunchCore->>Spawn: _spawn_detached(argv, env, cwd, start_new_session)
    Spawn->>Worker: Popen with DEVNULL streams and new session
    Worker-->>Spawn: exec succeeds, pid
    Spawn-->>LaunchCore: _DetachedPopen
    LaunchCore->>LaunchCore: DetachedLaunch(pid, program, executable)
    LaunchCore-->>SafeCmd: DetachedLaunch receipt
    SafeCmd-->>Caller: ownership transferred
    Note over Caller,Worker: Caller terminates and reaps the worker
```

*Figure 11: Detached launch sequence, from `launch_detached_sync` through the
spawn to the caller-owned receipt.*

On success the caller receives a `DetachedLaunch` receipt carrying the worker's
actual PID, program, and resolved executable path. The receipt is a name, not a
handle: it retains no transports, descriptors, tasks, or event-loop
registrations, so the launcher can exit, or drop its event loop, without
affecting the worker. Termination and reaping pass to the caller at that point,
which is why the launch reports no readiness signal — a worker that fails after
its first instruction is still a successful launch, and only the worker can say
otherwise.

The transfer boundary is the one place where cancellation has to be defined.
The awaitable entry point yields once before returning the receipt, and a
cancellation landing on that yield abandons the launch: cuprum kills the
worker's process group and reaps it before re-raising `CancelledError`, so a
cancelled caller is never left with an untracked child. Before the spawn there
is nothing to abandon; after the receipt is returned, the worker is the
caller's. A `Popen` constructor that raises after the fork is the same case
seen from the child's side: the spawn holds the partially constructed object,
kills the child it created, and reaps it before the error propagates. A
platform without POSIX process groups is refused before a child exists, and a
start-up failure surfaces as the underlying error rather than as a receipt. The
accepted rationale, the rejected alternatives, and the residual limits — PID
reuse, the zombie window while the launcher lives, and host-level cleanup after
a launcher crash — are recorded in
[ADR-028](adrs/adr-0028-detached-command-launch.md).

For screen readers: The following state diagram shows the outcomes of a
detached launch. Validation ends either in refusal, before any child exists, or
in a spawn. A spawn that fails during `exec` ends in the start-up failure
reported to the caller. A spawn that succeeds enters the transfer-pending
state: a receipt returned to the caller makes the worker caller-owned, while a
failure while building the receipt or a cancellation at that boundary abandons
the worker, which cuprum kills and reaps. Every path ends with no child, a
reported error, or a worker the caller owns.

```mermaid
stateDiagram-v2
    [*] --> Validating
    Validating --> Refused: allowlist or POSIX check fails
    Validating --> Spawning: checks pass
    Spawning --> StartupFailed: exec or spawn fails
    Spawning --> TransferPending: worker started
    TransferPending --> Abandoned: receipt construction or cancellation fails
    TransferPending --> CallerOwned: DetachedLaunch returned
    Abandoned --> [*]: kill process group and reap
    Refused --> [*]: no child created
    StartupFailed --> [*]: underlying error
    CallerOwned --> [*]: caller terminates and reaps
```

*Figure 12: Detached launch outcomes, from validation to a caller-owned worker
or a stopped one.*

### 8.2 Pipelines and Structured Concurrency

For command-only pipelines, Cuprum must:

- spawn all component processes;
- connect stdout of each process to stdin of the next using pipes;
- run I/O loops that shuttle data between processes without deadlocking (e.g.
  non‑blocking reads/writes, backpressure awareness);
- coordinate completion across all process waits and stream settlement,
  applying the failure policy even if the last stage has already exited.

Using `TaskGroup` (where available) or an equivalent pattern, Cuprum treats the
pipeline as a **single structured task**: entering the context starts all
subprocesses, leaving it ensures they are either completed or terminated.

#### 8.2.1 Pipeline helper ownership

The former combined `_run_before_hooks` helper has been superseded by separate
authorization and query operations. `_enforce_allowlist` performs authorization
and may raise before hook dispatch. `_collect_hooks` reads and copies
registered hooks without performing authorization, dispatching hooks, or
mutating the context. Pipeline execution preserves this ordering for every
stage before emitting its `plan` event and dispatching before-hooks.

`cuprum._pipeline_observation` owns pipeline preflight and event setup: it
enforces the allowlist, collects hooks, builds stage observations, then emits
each plan before dispatching its before-hooks. `cuprum._pipeline_internals`
coordinates process execution and completion, finalizes the run, and assembles
stage results. It re-exports the observation helpers for existing internal
importers. `cuprum._pipeline_types` contains the passive shared dataclasses and
types used by those modules; it does not perform execution logic. Do not
reintroduce the combined `_run_before_hooks` responsibility in
`_pipeline_types`.

`cuprum._pipeline_results` owns per-stage *reporting*, split out of
`_pipeline_internals` so that module stays about *running* a pipeline: the
actual child `exit` event, the definitive `settled` outcome, and the
`CommandResult` assembly alongside them. `_pipeline_internals` calls into
`_pipeline_results` on both the success and timeout paths, so a stage never
reports a `timeout` and then falls silent.

`cuprum._sink_lifecycle` defines the shared `_SinkBracket` and maps results and
errors to `SessionOutcome` through `_outcome_for_result` and
`_outcome_for_error`. The bracket transfers an adopted session at most once.
For pipelines, `_pipeline_result_outcome` in `cuprum._pipeline_sink` reports
the first failing stage's exit code.

`cuprum._sink_session_operations` defines `_open_sink_session` for inline
opening and `_close_sink_session` for both policies. Bounded delivery keeps
opening and finalization on the original worker.

`cuprum._command_internals` owns *single-command* orchestration, the
counterpart of `_pipeline_internals` for one process rather than a graph of
them: `_prepare_execution_observation` builds the stage observation,
`_run_prepared_command` sequences a validated command's execution after its
public inputs are resolved, and `_execute_with_hooks` drives the bundle with
after-hook dispatch and finalizes the run's sink session on every terminal path.
`_RunInputs` carries one public run's arguments exactly as the caller supplied
them — still optional, because "not supplied" is what each one means before
resolution — and `_resolve_execution_state` turns that request into
`_ExecutionState`, which holds the same inputs already resolved: context,
output options, resolved stdin, and the settled deadline. The resolved state
keeps the spawn helper a translation from what the run decided to what the
subprocess layer consumes. `SafeCmd.run` resolves those inputs, builds the
state, and hands it to `_run_prepared_command`; the helper never reconstructs
it, which is what keeps its own signature small while leaving the public
method's resolution order unchanged. Finalization is the reason the sequence
lives in one module: the sink session must close *before* the observe-hook
tasks drain, because the drain aggregates a hook failure with the error that
ended the run, so closing afterwards would record the aggregate — an `error`
annotation standing in for a timeout — and a drain that raised would skip the
close entirely. The module was split out of `cuprum/sh.py` to resolve a
file-level CodeScene `Low Cohesion` finding; see the
[ADR-007](adrs/adr-0007-subprocess-execution-module-boundaries.md) addendum of
2026-09-19.

For command-only pipelines, `PipelineResult.failure` and
`PipelineResult.failure_index` identify the first observed non-zero exit. If
that stage precedes the final position, Cuprum terminates other eligible stages
upstream and downstream. A final-stage first failure remains visible without
triggering fail-fast termination.

For screen readers: The following sequence diagram shows how fail-fast
termination selects which stages to stop.
`_terminate_pipeline_remaining_stages` passes the failure index and each wait
task's completion state to the pure `_stages_to_terminate` reducer, which
returns the list of stage indices to terminate. For each selected index the
caller schedules `_terminate_process_via_wait_task` with `asyncio.create_task`,
then awaits the scheduled tasks together using `asyncio.gather`. It returns one
outcome per selected target, and the fail-fast caller counts only outcomes that
verify process exit. When the reducer selects no stages — every other stage has
already settled — no tasks are created and no gather occurs.

```mermaid
sequenceDiagram
    participant Caller
    participant _terminate_pipeline_remaining_stages
    participant _stages_to_terminate
    participant asyncio_create_task as asyncio.create_task
    participant _terminate_process_via_wait_task
    participant asyncio_gather as asyncio.gather

    Caller->>_terminate_pipeline_remaining_stages: processes, wait_tasks, failure_index, cancel_grace
    _terminate_pipeline_remaining_stages->>_stages_to_terminate: failure_index, [wait_task.done()]
    _stages_to_terminate-->>_terminate_pipeline_remaining_stages: list[int] targets
    alt targets is non-empty
        loop for each idx in targets
            _terminate_pipeline_remaining_stages->>asyncio_create_task: _terminate_process_via_wait_task(...)
            asyncio_create_task->>_terminate_process_via_wait_task: process, wait_task, cancel_grace
        end
        _terminate_pipeline_remaining_stages->>asyncio_gather: termination_tasks
        asyncio_gather-->>_terminate_pipeline_remaining_stages: termination outcomes
        _terminate_pipeline_remaining_stages-->>Caller: per-target outcomes
    else targets is empty
        _terminate_pipeline_remaining_stages-->>Caller: return without gathering
    end
```

*Figure 13: Fail-fast termination selection via the `_stages_to_terminate`
reducer.*

Keeping the selection in `_stages_to_terminate` makes the rule testable without
processes: it excludes the failed stage, which owns its own exit, and any stage
whose wait task has already settled. Cleanup is therefore idempotent — a second
pass over settled stages selects nothing.

#### Completion ordering seam

Deciding *which* completion triggers that termination is separated from the
asyncio machinery that observes it, so the ordering rules can be verified
without processes or a clock. `cuprum/_pipeline_wait.py` splits the decision
into a command and a query on `_PipelineWaitState`, following the project's
command/query segregation rule.

That seam is also a module boundary. `cuprum/_pipeline_wait_state.py` owns the
pure `_PipelineWaitState` transition — the command, the query, and the
`from_processes` constructor — while `cuprum/_pipeline_wait.py` owns the
asyncio orchestration (`_wait_for_pipeline`, `_process_completed_task`, and the
`asyncio.wait` batch tie-break). The class is imported into `_pipeline_wait.py`
from the state module, and the existing importers — `_pipeline_wait_records.py`
and the symbolic, state-machine, and async test modules — keep reaching it
through `cuprum._pipeline_wait`, so the compatibility surface is the import
target rather than the definition. New code imports it from
`cuprum._pipeline_wait_state` directly.

- `record_completion(completed_idx, exit_code, *, ended_at)` is the command. It
  stamps the stage's exit code and end time — the clock is injected rather than
  read, so the transition is deterministic — and latches the first non-zero
  exit **in completion order** as `failure_index`. Completion order, not stage
  order, is what decides: a stage that fails earlier in wall-clock time wins
  over a lower-indexed stage that fails later.
- `should_terminate_others(completed_idx)` is the query. It inspects state
  without changing it, so it is repeatable, and answers `True` only when the
  completion is the latched first failure and its position precedes the final
  stage. This positional guard says nothing about whether an upstream writer is
  still running.

Completion order governs, but it cannot separate stages that settle together.
`asyncio.wait` returns the settled tasks as an unordered set, so
`_wait_for_pipeline` feeds each batch through in ascending stage-index order.
That is a tie-break rather than a priority: across batches the stage that
completed first still latches `failure_index`, and the sort only decides the
order *within* one `asyncio.wait` batch, where set iteration would otherwise let
`failure_index` vary between runs of the same pipeline. The tie is broken
towards the earliest stage because an upstream failure is what causes the
downstream failures it triggers, so the lowest index names the cause rather
than a symptom.

`_process_completed_task` is the only caller that joins the two: it reads the
clock, invokes the command, then acts on the query by awaiting
`_terminate_pipeline_remaining_stages`. Keeping the I/O there leaves the
ordering rules as a pure transition, which is verified twice over — Hypothesis
drives randomized completion orders, and CrossHair confirms the same invariants
symbolically over a bounded model of at most three stages.

Fail-fast is also observable rather than silent. `_process_completed_task`
emits three structured records, distinguished by a stable `cuprum_action` field:
`pipeline_stage_first_failure` when a completion newly latches `failure_index`,
`pipeline_fail_fast_termination` immediately before termination is awaited, and
`pipeline_fail_fast_terminated` once it returns. All carry the stage index,
the pipeline width, the exit code, the elapsed duration, and the stage's
execution token; the closing record adds how many stages were terminated and
how long that took. Emitting the outcome separately is what distinguishes a
teardown that finished from one still blocked on a stage that will not stop.

The token is the existing per-stage `ExecId` the observe hooks already publish,
so a fail-fast record joins to that stage's span and lifecycle events without a
new identifier. Cuprum has no pipeline-level correlation id, and fail-fast is
not the place to mint one: that would change the `ExecEvent` contract every
adapter reads.

When the same decision has targets to terminate, the wait path also publishes a
sanitized `pipeline_fail_fast` `ExecEvent` before termination begins. It
retains the program, typed decision fields, and `exec_id`, but has an empty
`argv` and tags, with no `cwd` or environment overlay. Registered adapters
project that event independently: `MetricsHook` increments
`cuprum_pipeline_fail_fast_total`, `TracingHook` adds a
`cuprum.pipeline_fail_fast` span event, and `structured_logging_hook()` renders
it at `LogLevels.fail_fast_level`.

The record payload lives in `cuprum/_pipeline_wait_records.py`, apart from the
decision that fires it, so the published field contract and the verified
ordering transition are not edited by accident together. The logging lives with
the runtime concerns for the same reason the clock read does: the command and
query must stay free of side effects to remain symbolically verifiable. The
developers' guide documents the fields and the verification commands.

#### 8.2.2 Heterogeneous typed pipelines (proposed)

[RFC 0003](rfcs/rfc-0003-heterogeneous-typed-pipelines.md) proposes a v0.3.0
extension for [#818](https://github.com/leynos/cuprum/issues/818). Today
`SafeCmd | SafeCmd` yields the command-only `Pipeline` of §6.1.4. Keep its flat
command tuple, output rules, byte and text results, errors, events, native
dispatch and synchronous entry points. No migration is needed. The following
names describe the proposal only.

A `Source[T]` joined to a `Filter[T, U]` produces a `Source[U]`. Joining a
matching `Sink[U]` closes the chain into `Flow[None]` for per-item effects. A
`Collector[U, R]` instead reduces the iterator to one value and closes the
chain into `Flow[R]`. Neither terminal can feed another stage. Check invariant
port classes and framing before execution and validate items at delivery for
untyped callers.

Awaiting `Flow[R].run()` returns the shared `Settlement[R]` on ordinary
completion. A successful sink has a present `None`. A successful collector has
a present reduction result, even for an empty stream. Publish neither on early
return, failed delivery or late process failure. Keep the tagged value separate
from retained output and per-stage status.

For example, given two safe commands, a byte source, a strict UTF-8 line
decoder, a line selector and matching terminal consumers, the proposed
compositions read as follows.

```python
await (data | flow.command(first) | lines | select | store_lines).run()
await (flow.start(first) | rewrite_bytes | flow.command(second) | store_bytes).run()
await (data | lines | select | store_lines).run()
```

`start` supplies immediate EOF. `command` takes bytes from its predecessor.
Only stdout feeds the next stage. Decode across chunk boundaries, cap the
pending frame and flush a final unterminated line. Require explicit encoding
and framing to return to bytes. Use `bytes`, `TextChunk` for decoded pieces and
`str` for lines, then admit nominal records and collectors in the joint v0.3.0
increment. A record requires an explicit serializer to cross a process
boundary. For example, `records | flow.collect(Entry, count)` closes a
`Source[Entry]` into a `Flow[int]` when `count` asynchronously consumes the
iterator and returns its length.

[RFC 0004][flow-contract] and [roadmap §18][flow-output-plan] under
[#835](https://github.com/leynos/cuprum/issues/835) own representation,
storage, outcome types, record adapters, collectors and the joint contract
scenarios. Section 17 owns command adapters, composition, execution and
qualification. Use the shared closure contract in the first byte slice and the
shared framing contract for line joins. Arbitrary object retention and tee
remain deferred.

The following lifecycle shows where the single owner joins successful and
interrupted runs. Each acquisition enters its rollback set immediately.

```plaintext
validate every stage -> acquire downstream first -> release demand
                              |                         |
                         partial start           EOF on each edge
                              |                   or interruption
                              v                         |
                         stop and unwind <--------------+ on failure
                              |                         |
                              +-> join tasks and reap <-+ on success
                                          |
                                settle and report
```

Apply §8.2.1 preflight to every expanded command before starting any stage.
Preserve scoped allowlists, validation, explicit argv and execution context.
Host callbacks run with the caller's privileges outside command policy. Only
cooperative tasks qualify. Blocking code needs a separate process if the caller
requires enforceable interruption.

Reserve finite credit before each pull. Writer drain or consumption releases
it. Bound chunks separately from item counts and application-owned memory. Keep
one drain per stream, including concurrent stderr drainage. Share reads with
capture and echo. A lossless tee waits for all consumers. Presentation sinks
and optional telemetry cannot take data ownership. Reuse eligible native pumps
between commands without a second reader. Unlike a live reader in §13.11, a
successful join must deliver every accepted item before settling.

Reuse the completion ordering but drop the final-position guard for mixed
execution. A failing sink or collector must wake blocked writers and stop
upstream work even though it occupies the last position.

On early closure wake writers, stop the upstream prefix, drain the suffix and
report incomplete delivery. Extend completion ordering to host failures and
non-zero exits, keeping the first observed failure and resolving batch ties by
stage index. On failure, timeout or cancellation, close inputs, cancel tasks,
terminate remaining children and join all owned work. Repeated cancellation
rejoins one shielded cleanup under a shared teardown budget. Report overruns
and retain ownership until joined. Uncooperative Python code can outlive that
budget.

Keep actual exits and terminal process events distinct from stage outcomes.
Identify host work by position and kind, with success, failure, cancellation,
timeout, abandonment or early closure and no synthetic process fields. Emit
redacted terminal observations even for skipped positions. The
[roadmap](roadmap.md#17-heterogeneous-typed-pipelines) gates these changes on
real-child delivery, teardown, compatibility and performance evidence.

[flow-contract]: https://github.com/leynos/cuprum/blob/59b161c22d49bfc207481e27ea096d1b99b5021e/docs/rfcs/rfc-0004-typed-stream-output-and-result-contracts.md
[flow-output-plan]: https://github.com/leynos/cuprum/blob/59b161c22d49bfc207481e27ea096d1b99b5021e/docs/roadmap.md#18-typed-output-and-settlement

### 8.3 Parallel Execution (non‑pipeline)

Cuprum provides `run_concurrent` for executing multiple `SafeCmd` instances
concurrently with optional concurrency limits. The implementation uses
`asyncio.Semaphore` for throttling and preserves hook semantics per command.

#### 8.3.1 Concurrent execution design decisions

**Result ordering:**

- Results are returned in submission order, not completion order. This
  provides predictable behaviour and matches the user's mental model of the
  input list.

**Hook handling:**

- Hooks fire per command to maintain consistency with single-command
  execution. Before hooks run when each command starts (may be interleaved),
  after hooks run when each command completes (may be interleaved), and observe
  hooks receive `ExecEvent` values for each command.
- Commands share the execution context, so all commands see the same hooks and
  allowlist.

**Concurrency limiting:**

- When `concurrency=N` is provided, an `asyncio.Semaphore(N)` gates command
  execution. Each command acquires the semaphore before spawning and releases
  it after completion.
- When `concurrency=None` (the default), all commands run in parallel without
  limit. When `concurrency=1`, commands execute sequentially.

**Pre-flight allowlist check:**

- Before any command executes, `run_concurrent` iterates all commands and
  calls `current_context().check_allowed(cmd.program)` for each. If any
  command's program is forbidden, `ForbiddenProgramError` is raised immediately
  before any execution begins.

**Failure modes:**

- Collect-all mode (default, `fail_fast=False`): All commands run to
  completion regardless of failures. The `ConcurrentResult.failures` tuple
  contains indices of commands that exited non-zero, in ascending order.
- Fail-fast mode (`fail_fast=True`): Uses `asyncio.TaskGroup` for structured
  cancellation. When a command exits non-zero, an internal exception is raised
  to trigger TaskGroup cancellation. Commands that were already running receive
  cancellation; commands that had not yet started are not scheduled.

**Cancellation semantics:**

- External cancellation: When the `run_concurrent` coroutine is cancelled, all
  running command tasks receive `CancelledError`. Each command's cancellation
  handler sends SIGTERM, waits the grace period, then SIGKILL. The
  `CancelledError` propagates to the caller after cleanup.
- Fail-fast cancellation: First non-zero exit cancels pending commands;
  partial results are returned for completed commands.

**ConcurrentResult structure:**

- `results`: Tuple of `CommandResult` in submission order. In fail-fast mode it
  is compacted to the completed (non-cancelled) commands.
- `failures`: Tuple of positions within `results` where commands exited
  non-zero, ascending. Because `results` is compacted in fail-fast mode, these
  are not original submission positions.
- `submission_indices`: Tuple parallel to `results` giving each result's
  original submission index (the identity sequence in collect-all mode). It
  defaults to the identity sequence when omitted; a supplied sequence whose
  length differs from `results` raises `ValueError` so misuse fails fast.
- `ok`: Property returning `True` when `failures` is empty.
- `first_failure`: Property returning the first failed `CommandResult`, or
  `None` if all succeeded.
- `failure_submission_indices`: Property mapping each failure back to its
  original submission position, uniformly across both execution modes.

For screen readers: The following sequence diagram shows how `run_concurrent`
executes several commands at once. The caller invokes `run_concurrent` with the
commands and a config. It first validates every program against the context
allowlist in one step, and if any is forbidden it raises a
`ForbiddenProgramError` to the caller immediately, before anything runs.
Otherwise each `SafeCmd` runs concurrently: it acquires the semaphore when one
is configured, which gates how many run at once; fires its before hook;
executes the process; fires its exit hook; records its result and status with
the result aggregator; and releases the semaphore. Once all have finished, the
aggregator returns the results in submission order and `run_concurrent` returns
a `ConcurrentResult` carrying the results, the failures, and the `ok` flag.

```mermaid
sequenceDiagram
    participant Caller
    participant run_concurrent
    participant AllowlistCheck
    participant Semaphore
    participant SafeCmd as SafeCmd<br/>(per instance)
    participant ResultAggregator

    Caller->>run_concurrent: run_concurrent(*commands, config)

    run_concurrent->>AllowlistCheck: Validate all programs<br/>against context allowlist
    alt Any forbidden
        AllowlistCheck-->>Caller: ForbiddenProgramError
    end

    loop For each SafeCmd (concurrent)
        run_concurrent->>Semaphore: Acquire (if configured)
        Semaphore-->>SafeCmd: Gate concurrent execution
        SafeCmd->>SafeCmd: Fire before hook
        SafeCmd->>SafeCmd: Execute process
        SafeCmd->>SafeCmd: Fire exit hook
        SafeCmd->>ResultAggregator: Record result & status
        Semaphore->>Semaphore: Release
    end

    ResultAggregator->>run_concurrent: Aggregate results<br/>in submission order
    run_concurrent-->>Caller: ConcurrentResult<br/>(results, failures, ok)
```

*Figure 14: Concurrent execution flow with allowlist validation and semaphore
gating.*

For screen readers: The following sequence diagram shows what changes when
fail-fast mode is enabled. The caller invokes `run_concurrent` with a config
whose `fail_fast` is true. Every command is launched as a task in a task group.
When the first non-zero exit is detected, the group raises `_FirstFailureError`
and cancels the tasks still pending. Tasks whose process had already spawned
are signalled with `SIGTERM`, given a grace period, then `SIGKILL`; tasks
cancelled before spawning simply never start. The group returns the partial
results — the commands that *completed*; cancelled ones produced no
`CommandResult` and are omitted — and `run_concurrent` returns a
`ConcurrentResult` carrying those, compacted, alongside `submission_indices`
mapping each back to its original position and the failure indices within the
compacted tuple.

```mermaid
sequenceDiagram
    participant Caller
    participant run_concurrent
    participant TaskGroup

    Caller->>run_concurrent: run_concurrent(*commands,<br/>config with fail_fast=True)

    rect rgb(200, 150, 255)
        Note over TaskGroup: Fail-fast mode
        loop Launch commands in TaskGroup
            run_concurrent->>TaskGroup: spawn command task
        end

        alt First non-zero exit detected
            TaskGroup->>TaskGroup: Raise _FirstFailureError
            TaskGroup->>TaskGroup: Cancel pending tasks
            Note over TaskGroup: Send SIGTERM→grace→SIGKILL
        end
    end

    TaskGroup-->>run_concurrent: Completed results only<br/>(cancelled produced none)
    run_concurrent-->>Caller: ConcurrentResult<br/>(compacted results,<br/>submission indices,<br/>failure indices)
```

*Figure 15: Fail-fast mode cancellation behaviour.*

### 8.4 Telemetry Adapter Design Decisions

Cuprum provides example adapters in `cuprum.adapters` that demonstrate how to
integrate `ExecEvent` streams with common telemetry backends. The following
design decisions guide these adapters:

**Protocol-based decoupling:**

- Adapters define `typing.Protocol` classes (`MetricsCollector`, `Tracer`,
  `Span`) rather than depending on external telemetry libraries.
- This keeps Cuprum's dependency footprint minimal while allowing users to
  implement the protocols with their preferred backend (Prometheus,
  OpenTelemetry, statsd, custom solutions, etc.).
- Reference implementations (`InMemoryMetrics`, `InMemoryTracer`) serve as
  documentation and test utilities.

**Non-blocking execution:**

- All adapter hooks are synchronous and complete quickly.
- Hooks do not perform I/O or network operations directly; they update
  in-memory structures that can be flushed asynchronously by the backend.
- For high-throughput scenarios, users should configure their telemetry
  backends with buffering and async export.

**Thread safety:**

- Reference implementations use `threading.Lock` to protect shared state.
- Protocol implementations must be thread-safe since hooks may be invoked from
  multiple threads or async tasks concurrently.

**Shared projection and store scaffolding:**

- The adapters use `cuprum.adapters._support` for the common `ExecEvent`
  projection and reference-collector locking pattern.
- `_event_common_fields` is the canonical logging/tracing projection helper for
  optional execution fields. Each adapter supplies its own key-naming function
  so the wire shape remains backend-specific without duplicating
  field-selection rules.
- `_project_tag` centralizes the low-cardinality project tag lookup for
  metrics and any future adapter that needs the same semantics. It returns
  `str | None`; `MetricsHook` maps the empty or missing case to `"unknown"`.
- `_LockedStore` owns the reference collectors' lock and reset behaviour so new
  in-memory adapter collectors inherit the shared concurrency contract instead
  of re-implementing it.
- `_support.py` begins after an `ExecEvent` is emitted. Construction of the
  event's shared environment overlay and stage tags belongs to
  `cuprum._observability`, keeping execution-path inputs separate from
  backend-specific projection.

**Metrics adapter specifics:**

- Counter metrics (`cuprum_executions_total`, `cuprum_failures_total`,
  `cuprum_stdout_lines_total`, `cuprum_stderr_lines_total`,
  `cuprum_stdin_bytes_total`, `cuprum_stdin_errors_total`,
  `cuprum_stdio_errors_total`, `cuprum_pipeline_fail_fast_total`,
  `cuprum_capture_eof_grace_expired_total`, `cuprum_group_teardowns_total`,
  `cuprum_resource_usage_measurements_total`) are incremented on the
  corresponding event phases. The EOF-grace counter has only the low-cardinality
  `program` and `project` labels; duration and pending-reader count remain
  event fields, not labels. The group-teardown counter adds the closed
  `GroupTeardownOutcome` category as an `outcome` label — bounded by
  construction, so a teardown left holding a process is countable without the
  pid, which would shatter the series. It and the `cuprum_group_settle_seconds`
  histogram are built by `_group_teardown_operations` rather than the
  unit-counter path, so the metric name keeps one definition. The
  standard-stream-error counter carries the bounded `error_category` label,
  because the boundary that failed — not the exception class, which several
  boundaries share — is what an operator filters on. The resource-measurement
  counter belongs to the resource series and therefore carries
  `resource_usage_mode` alongside `program` and `project`.
- The `cuprum_duration_seconds` histogram and terminal-category/failure
  counters are emitted on `settled` events. Resource metrics remain on `exit`
  events: the three `cuprum_child_*` histograms are observed only where the
  figure was actually measured, while
  `cuprum_resource_usage_measurements_total` is emitted for every recorded
  mode, including `unavailable`.
- All metrics carry `program` and `project` labels for multi‑dimensional
  analysis. The `project` label uses `_project_tag` and falls back to
  `"unknown"` when the event carries no usable project tag. The four resource
  series additionally carry a low-cardinality `resource_usage_mode` label
  naming how the measurement was obtained; that label is scoped to those four,
  because it is meaningless for every other metric.

**Tracing adapter specifics:**

- Spans are started on `start` events. `exit` records known child details, and
  `settled` records the terminal category and ends the span.
- Active spans are tracked in a dictionary keyed by the per-execution
  `ExecEvent.exec_id` correlation token, not by PID, so a recycled PID and
  delayed output/exit events cannot cross between executions. `pid` is kept
  only as the `cuprum.pid` span attribute for observability. This follows the
  canonical correlation policy in the structured execution events section
  (8.1.3).
- Events without an `exec_id` (legacy or manually constructed) are ambiguous
  and are ignored: no span is created for such a `start`, and their `stdout`/
  `stderr`/`stdin_error`/`stdio_error`/`timeout`/`teardown_error`/
  `capture_eof_grace_expired` /`pipeline_fail_fast`/`exit` events are dropped
  rather than guessed from PID.
- Output lines can optionally be recorded as span events (controlled by
  `record_output` parameter). `stdin_error`, `stdio_error`, `timeout`, and
  `teardown_error` are also recorded as span events, unconditionally, without
  ending the span. `capture_eof_grace_expired` is recorded as a
  `cuprum.capture_eof_grace_expired` event on the matching `exec_id` span with
  its `eof_grace_s` and `pending_readers` fields. The grace-expiry event itself
  carries no captured stream payload. `stdio_error` carries `error_category`,
  the one ancillary field whose value is an enum member rather than a plain
  string; a backend receives its value rather than the member's `repr`.
- Span status is successful only for `exit_zero`; all other bounded terminal
  outcomes set an error status.
- Pipeline stages create separate spans with `pipeline_stage_index` attribute.
- The active-span registry has no eviction policy. Each planned execution
  emits one `settled` event, and terminal dispatch attempts every observer even
  after a synchronous hook failure, so the tracing hook can always retire its
  state without ending a still-live span due to registry pressure.

**Structured logging adapter specifics:**

- Builds on observe hooks rather than before/after hooks for richer event data.
- Attaches structured `extra` fields with `cuprum_` prefix to log records.
- Provides configurable log levels per phase (plan, start, output, exit,
  fail-fast), the last defaulting to `WARNING`.
- Includes a `JsonLoggingFormatter` for log aggregation systems.

**Event-to-operation reduction:**

- `MetricsHook` does not touch the collector while deciding what to record.
  The pure `_metric_operations` reducer maps an `ExecEvent` to a tuple of
  `_CounterOp` and `_HistogramOp` records, and `_apply` is the only step that
  reaches the `MetricsCollector`. That split is the single source of truth for
  which counters and observations each phase yields, and it lets the mapping be
  property-tested without a collector at all.
- Labels are resolved only when the reducer yields at least one operation, so a
  `plan` event — which records nothing — never projects labels off the event.
- The reducer is total over `ExecPhase` — every declared phase has an arm,
  including `capture_eof_grace_expired` — and fail-closed beyond it: any other
  phase raises `_UnhandledMetricsPhaseError` rather than being silently
  ignored. That is deliberate, and its cost is worth stating plainly. A hook
  exception is not swallowed, so adding a value to `ExecPhase` without adding
  an arm here would raise for every caller that has already registered
  `MetricsHook`. A new phase therefore cannot reach metrics without a decision
  in this reducer. The structured logging adapter is fail-open by contrast,
  formatting an unrecognized phase generically.

For screen readers: The following sequence diagram shows how one execution
event becomes collector calls. The observe-hook dispatcher invokes
`MetricsHook` with the `ExecEvent`; the hook asks `_metric_operations` for the
operations that event yields and receives a tuple of `_MetricOp` records. When
the tuple is empty the hook returns immediately without computing labels.
Otherwise it extracts the `program` and `project` labels once, then applies
each operation in turn: a `_CounterOp` becomes
`inc_counter(name, value, labels)` on the collector, and a `_HistogramOp`
becomes `observe_histogram(name, value, labels)`.

```mermaid
sequenceDiagram
    participant ExecEvent
    participant MetricsHook
    participant Reducer as _metric_operations
    participant Collector as MetricsCollector

    ExecEvent ->> MetricsHook: __call__(event)
    MetricsHook ->> Reducer: _metric_operations(event)
    Reducer -->> MetricsHook: tuple[_MetricOp]

    alt no operations
        MetricsHook -->> ExecEvent: return
    else has operations
        MetricsHook ->> MetricsHook: _extract_labels(event)
        loop for each operation
            MetricsHook ->> MetricsHook: _apply(operation, labels)
            alt _CounterOp
                MetricsHook ->> Collector: inc_counter(name, value, labels)
            else _HistogramOp
                MetricsHook ->> Collector: observe_histogram(name, value, labels)
            end
        end
    end
```

*Figure 16: Metrics hook dispatch, from `ExecEvent` to collector calls.*

The loop is the contract, and it is deliberately **not** atomic. Each event
yields a sequence of operations, applied as independent collector calls in that
order. An `exit` event yields the resource counter and resource histograms. A
`settled` event yields the terminal-category counter, a failure counter for
every category except `exit_zero`, and the duration observation when measured.
Atomicity is not attempted: the collector wraps an arbitrary backend
(`prometheus_client`, statsd, OpenTelemetry) that this adapter cannot make
transactional, and buffering the sequence to apply together would only move the
problem while delaying when metrics appear.

Three consequences follow, and collector implementations depend on them:

- **Partial application is possible.** If the collector raises part-way
  through an event, earlier calls stay applied — a terminal category can be
  recorded without its duration.
- **The order is fixed.** For `settled`, the terminal-category counter is
  applied before the failure counter and duration observation. For `exit`, the
  resource counter precedes the resource histograms. A partial application is
  always the prefix of that event's sequence.
- **The exception propagates, and the command fails with it.**
  `cuprum._observability._emit_exec_event` wraps the error so already-scheduled
  observe tasks survive cleanup; for `settled`, it first attempts later hooks
  so stateful adapters can release execution state. `_StageObservation.emit`
  then re-raises the collector's original exception. A broken metrics backend
  therefore takes the user's command down rather than being absorbed, so a
  collector that must not do that has to swallow its own errors.

So a collector must treat each call as independent and ordered, and must never
assume that seeing a `cuprum_failures_total` increment guarantees a matching
`cuprum_duration_seconds` observation will follow.

Note what the adapter does *not* offer. No event or operation identifier is
passed to `inc_counter` or `observe_histogram`, so a collector has nothing to
deduplicate on: a repeated call increments again. Nothing here is idempotent,
and the adapter never retries a failed call — which is why a partial
application stays partial rather than being replayed. A collector that wants
exactly-once semantics has to obtain the identity from somewhere else.

The label mapping is read-only for the duration of the loop — it is extracted
once, before the first call, and the same mapping is passed to every operation.

______________________________________________________________________

## 9. Error Model

Cuprum should define a small hierarchy of exceptions for error conditions, for
example:

- `CuprumError` – base class for all library errors.
- `ForbiddenProgramError` – attempting to run a `Program` not in the current
  allowlist.
- `ExecutionFailed` – a command/pipeline exited with non‑zero status when
  `check=True`.
- `PipelineError` – aggregate error when a multi‑stage pipeline fails.
- `UnsafeUsageWarning` (as a warning class) – emitted when obviously risky
  patterns are detected (e.g. dynamic command from raw user input without
  validation).

The default behaviour for the high‑level API:

- `run()` raises `ExecutionFailed` if exit code is non‑zero, including captured
  stderr and other context in the exception.
- Callers can opt out with `check=False` and inspect the return value instead.

Pipeline errors should be particularly well documented, as debugging failures
in multi‑stage flows is otherwise painful.

______________________________________________________________________

## 10. Security Considerations and Recommended Patterns

Cuprum cannot **prevent** misuse, but it can:

- make safe patterns ergonomic; and
- make unsafe patterns obvious and easy to flag in review and tooling.

Key recommendations that the design encourages:

- Map user‑visible actions to **builders**, not to arbitrary command strings.
  For example:

  ```python
  actions: dict[str, Callable[..., SafeCmd[str]]] = {
      "status": git_status,
      "deploy": git_deploy,
  }

  cmd = actions[user_choice](...)
  await cmd.run()
  ```

  Here, the user controls *which builder* is called, but not the argv contents
  directly.

- Avoid passing raw, unvalidated user input into `Program` or `unsafe`
  constructors.

- Use `Program` values and NewTypes (e.g. `SafePath`, `GitRef`, `SafePattern`)
  to encode assumptions at the type level.

- Restrict `cuprum.unsafe` to well‑understood integration points (e.g. calling
  a legacy shell wrapper) and keep its use centralized.

Documentation should explicitly **pour scorn** on patterns like
`unsafe.command_from_argv(user_input.split())` without prior validation, and
provide better alternatives.

______________________________________________________________________

## 11. Implementation Phases

A phased implementation helps ensure a solid core before advanced features.

### 11.1 Phase 1 – Foundation

Focus:

- **Core command representation:**

  - `Program` NewType;
  - `SafeCmd[str]` representing a single command with text output;
  - `sh.make(program)` returning callables that create `SafeCmd`.

- **Execution context and allowlists:**

  - `CuprumContext` stored in a `ContextVar`;
  - `sh.allow` / `AllowRegistration` with `.detach()` and context manager
    support;
  - semantics for narrowing/deriving allowlists.

- **Basic hooks:**

  - `sh.before` / `sh.after` with registration and scoping as described;
  - per‑command hooks on `SafeCmd`.

- **Single command execution:**

  - async `run()` and sync `run_sync()` for `SafeCmd`;
  - optional tee behaviour (echo + capture) for stdout/stderr;
  - cancellation behaviour that terminates the subprocess.

- **Minimal observability:**

  - basic execution events for `start` and `exit` exposed to hooks;
  - a simple logging hook implementation as example.

At the end of Phase 1, Cuprum should be usable for simple scripts that run
single commands with good safety and observability.

### 11.2 Phase 2 – Pipelines and Rich Observability

Focus:

- **Pipeline support:**

  - `Pipeline[str]` as composition of `SafeCmd`;
  - full streaming behaviour between stages;
  - defined error propagation and cancellation semantics.

- **Parallel execution helpers:**

  - convenience APIs for running multiple commands concurrently (or
    documentation for how to do it with `asyncio.gather`).

- **Extended observability:**

  - richer `ExecEvent` shapes (stdout/stderr lines, tags);
  - example integrations with OpenTelemetry (spans) and metrics libraries.

### 11.3 Phase 3 – Builder Libraries and Optional Sugar

Focus:

- Provide optional, project‑agnostic builder sets for common tools (`git`,
  `tar`, `rsync`), as separate packages or modules.
- Consider optional sugar layers (e.g. opt‑in attribute access like
  `sh.register("ls", LS)`, enabling `sh.ls`) while preserving the explicit core.
- Refine APIs based on feedback and real‑world usage, without compromising the
  core safety and context model.

#### 11.3.1 Core builder library decisions

Cuprum ships a small core builder library in `cuprum.builders` for `git`,
`rsync`, and `tar`. These builders are optional, but they provide a canonical
reference for typed argument validation that project-specific builders can
extend. The following decisions guide the core builder set:

- `SafePath` validation rejects empty strings, embedded NUL characters, and
  `..` path segments. Absolute paths are required by default, with an
  `allow_relative=True` opt-in for relative paths.
- `GitRef` validation accepts only `[A-Za-z0-9._/-]` and rejects whitespace,
  leading `-`, `..`, `//`, `@{`, trailing `.lock`, and trailing `.`.
- `git_checkout()` is revision-only. Its switch modes emit a trailing `--`, so
  an operand that matches only a tracked path is refused instead of being
  restored, and the builder never restores paths. `create_branch=True` names a
  new branch at `HEAD` and emits no separator.
- Builders validate inputs internally and expose `allow_relative` parameters
  on option dataclasses where relative paths are expected to be legitimate.
- The rsync builders accept local operands only. `rsync_sync()` runs its
  local-path check and then rejects rsync's remote operand grammar for both the
  source and the destination: a colon before the first `/` (as in `host:path`,
  `user@host:path`, `host::module/path`, and `[::1]:path`), and an `rsync://`
  prefix in any letter case. `allow_relative=True` widens which *local*
  spellings are accepted; it does not admit remote syntax. A remote transfer is
  an explicit extension point and needs a custom builder, because the colon
  grammar is rsync's own path syntax and no option separator disarms it.
- `RsyncOptions` and `TarCreateOptions` bundle flag choices to keep builder
  function signatures short and lint-friendly. `TarCreateOptions.compression`
  is a single `Compression` enum (`NONE`, `GZIP`, `BZIP2`, `XZ`) rather than
  mutually-exclusive booleans, so selecting two algorithms at once is not a
  representable state.

______________________________________________________________________

## 12. Summary

Cuprum is intended to make “Python instead of shell scripts” a genuinely safe,
pleasant choice:

- **Safe by default** via curated `Program` values, builders, and NewTypes.
- **Contextual safety** via scoped allowlists and hooks backed by `ContextVar`.
- **Async‑first** while still friendly to synchronous scripts.
- **Observable** through structured logging and pluggable telemetry hooks.
- **Explicitly unsafe escape hatches** for the few places where dynamic
  behaviour is unavoidable.

This document defines the desired behaviour and public surface. Implementers
should treat it as a set of behavioural contracts and design constraints rather
than a rigid class diagram, and should favour boring, explicit implementations
over cleverness—especially in the type‑system and configuration layers.

[ADR-009](adrs/adr-0009-enforce-oxford-spelling-in-source.md) governs
en-GB-oxendict spelling for identifiers and source prose; the repository
spelling gate enforces that policy.
[ADR-011](adrs/adr-0011-audited-rust-boundaries.md) governs the separation
between safe stream policy and the audited native resource boundary. The
inventory and verification status are maintained in
[Rust boundary verification](rust-boundary-verification.md).

______________________________________________________________________

## 13. Performance-Optimized Stream Operations

Cuprum's stream operations route data through Python's asyncio event loop in
small chunks. For typical command execution, this overhead is negligible.
However, for high-throughput pipelines processing large data volumes, the
overhead accumulates. This section describes an optional Rust extension that
addresses these bottlenecks whilst preserving Cuprum's existing API and
behavioural guarantees.

### 13.1 Motivation

The pure-Python implementation now reads and writes data in 64 KiB chunks
(defined by `_READ_SIZE = 65536` in `cuprum/_streams_pump.py`). The previous 4
KiB value was the subject of the original profiling baseline. A fresh,
interleaved 15-round sweep selected 64 KiB: the tee scenario improved by
22.9997% (95% paired-bootstrap interval 22.5508% to 23.2037%) against its
same-session 4 KiB control. The complete measurements are in
[`tee-hotpath-read-size-sweep-2026-08-29.md`](tee-hotpath-read-size-sweep-2026-08-29.md).

The read size is a Python-side slice size; it does not change the asyncio
transport's independent pipe reads. The measured plateau is the call-count
floor at one 64 KiB slice per pipe-full, not a new pipe-capacity setting. The
core functions affected are:

- `_pump_stream()` in `cuprum/_streams_pump.py` – transfers data between
  pipeline stages with backpressure;
- `_consume_stream()` in `cuprum/_streams.py` – dispatcher that routes to one
  of the two functions below based on whether line callbacks are registered;
- `_drain()` – canonical read/echo/capture loop shared by both consume
  variants;
- `_consume_stream_without_lines()` – reads subprocess output without line
  parsing, optionally teeing to sinks;
- `_consume_stream_with_lines()` – handles line-by-line callbacks with
  incremental decoding configured by `config.encoding` and the mode-scoped view
  policy: byte-exact runs replace undecodable bytes so an observer view cannot
  end the run, text runs keep `config.errors` (see `OBSERVER_ERROR_POLICY`
  below).

`cuprum/_streams_pump.py` owns the pump implementation and `_READ_SIZE`, while
`cuprum/_streams.py` owns stream consumption and re-exports the pump surface
for compatibility. The bounded echo renderer sits beside the drain loop in
`cuprum/_stream_echo.py`, which owns the sink write and the incremental decoder
and records where a mirrored sink ended up; the cursor itself is created and
retained by the idle heartbeat.

`_drain()` owns the shared mechanics for reading stream chunks, forwarding
echoed text to a configured sink, and accumulating captured bytes. The
line-emitting consume variant layers one incremental decoder per invocation on
top of this loop by passing an `on_chunk` delivery hook; the hook itself does
not own shared state. Fixes to read, echo, and capture behaviour belong in
`_drain()`, so the capture-only and line-emitting paths cannot diverge.

Observation and echo both render a *view* of the child's bytes rather than the
run's capture. In a byte-exact run the view must not end the run it observes:
reading `config.errors` in the view decoder would let a registered
`sh.observe()` hook, or the line feeder the idle partition attaches, raise
`UnicodeDecodeError` from the read loop and kill a byte-exact run that would
otherwise have returned the child's bytes intact. So byte-mode views decode
under `cuprum._constants.OBSERVER_ERROR_POLICY` and replace undecodable input.
A text run is untouched — its views and its capture both decode under
`config.errors`, so a strict text run raises from the read loop exactly as it
did before byte mode existed. `cuprum._streams._StreamConfig.view_errors`
derives that choice once for both view decoders. Capture retention is provided
by `CaptureSink`; `_drain()` gives each raw chunk to that sink, then
`_finish_drain()` awaits its finalization. The sink returns a `CaptureFinal`,
and `_CapturedDrain` carries its payload, `CapturedStream` metadata, and
optional `SpillHandle` together into result assembly and cleanup. For in-memory
captures, `_capture_decode._render` decodes text under the stream's configured
encoding and error policy, or preserves the exact bytes in byte mode. A
file-backed text capture reports its spill path without reading the file back.
New consume variants should reuse `_drain()` unless they deliberately replace
the whole stream-consumption contract.

The bounded echo path is deliberately a Python consumer concern. When
`RunOutputOptions.max_echo_line_bytes` is set, `_stream_echo.py` splits raw
reads with `_echo_truncation.py` and keeps a per-stream limiter across chunks.
The limiter reserves space for the encoded truncation marker and line ending,
so each mirrored line stays within the inclusive byte bound; it resets its body
and dropped-byte counters at every line boundary. A carriage return is held
until the next byte identifies CRLF, which keeps a CRLF ending equivalent when
reader chunks split between `\r` and `\n`; at EOF or before a non-LF byte it
remains line data. The limiter never sees the capture buffer: complete child
output remains owned by `_drain()`'s capture path. Text sinks receive complete
characters through the configured incremental decoder, while sinks exposing
`.buffer` receive the kept raw bytes and marker bytes. The text-sink prefix
search is linear in the retained bytes: it records the last safe source and
encoded lengths and copies each prefix once, and every marker-adjustment pass
re-runs that linear search under the loop's fixed pass ceiling. The marker
follows the configured encoding and error policy, using an ASCII-compatible
fallback when the preferred ellipsis cannot be represented; `None` leaves the
existing unbounded echo path unchanged. For a positive bound too small for a
complete marker or CRLF terminator, it abbreviates the marker or omits the
terminator to preserve the inclusive bound.

At the former 4 KiB setting, a 1 GiB data stream required approximately 262,000
parent-side read iterations. At the tuned setting, the same stream requires
approximately 16,000 iterations. Each iteration still allocates and processes a
returned `bytes` object, so this tuning reduces fixed event-loop overhead but
does not remove the Python implementation's allocation or GIL costs:

- approximately 16,000 round-trips through the Python event loop;
- approximately 16,000 `bytes` object allocations;

That hook awaits each per-line sink, so a sink that must apply backpressure
holds the read loop rather than letting lines queue without bound; a single
`_READ_SIZE` chunk can carry thousands of lines, so the bound cannot be
enforced between reads alone. Two modules divide the work:
`cuprum/_stream_line_consumer.py` owns the awaited emission, through
`_emit_line` and the `publish` helper inside `_consume_stream_with_lines`, while
`cuprum/_stream_line_boundaries.py` owns the stateful `_LineAccumulator` and
the pure splitting rules, so the rules can be tested directly and the consumer
and its tests cannot drift apart. `_streams.py` dispatches to
`_consume_stream_with_lines` when a line observer is registered. The await
stays with the consumer because awaiting a sink is the drain's contract, not a
splitting rule.

Each line stream also carries a settlement event. Teardown sets it before
cancelling readers, so a publisher parked on a full queue can stop trying to
publish. If cancellation reaches that publisher before the settlement waiter
resumes, it propagates rather than being absorbed. A capturing line consumer
then finalizes the raw chunk it absorbed before publishing its lines; a
discarding consumer still propagates cancellation without retaining output. The
same event covers the final unterminated line, which is otherwise published
after the read loop returns.

The accumulator exists because the earlier concatenate-and-rescan approach was
quadratic: every chunk copied the whole pending line and searched it again, so
a child that never sent a terminator both exhausted memory and burned CPU in
proportion to the square of its line length. Retaining the pending chunks in a
deque and searching only the new chunk makes the work linear, and
`max_line_chars` bounds retention by publishing a longer line as fragments of
exactly the bound through the same awaited sink. Fragments are emitted as soon
as the bound is exceeded, not only when the terminator arrives, because the
unterminated case is the one that must be bounded. Terminators are excluded
from the count, so a line of exactly the bound is one event rather than a
fragment plus an empty one.

The bounded echo path is deliberately a Python consumer concern. When
`RunOutputOptions.max_echo_line_bytes` is set, `_streams.py` splits raw reads
with `_echo_truncation.py` and keeps a per-stream limiter across chunks. The
limiter reserves space for the encoded truncation marker and line ending, so
each mirrored line stays within the inclusive byte bound; it resets its body
and dropped-byte counters at every line boundary. A carriage return is held
until the next byte identifies CRLF, which keeps a CRLF ending equivalent when
reader chunks split between `\r` and `\n`; at EOF or before a non-LF byte it
remains line data. The limiter never sees the capture buffer: complete child
output remains owned by `_drain()`'s capture path. Text sinks receive complete
characters through the configured incremental decoder, while sinks exposing
`.buffer` receive the kept raw bytes and marker bytes. The marker follows the
configured encoding and error policy, using an ASCII-compatible fallback when
the preferred ellipsis cannot be represented; `None` leaves the existing
unbounded echo path unchanged. For a positive bound too small for a complete
marker or CRLF terminator, it abbreviates the marker or omits the terminator to
preserve the inclusive bound.

- repeated buffer copying between Python and OS buffers;
- Global Interpreter Lock (GIL) contention when multiple asyncio tasks compete
  for CPU.

A Rust extension can address these bottlenecks by:

- handling the pump loop entirely outside the GIL;
- using a single reusable memory buffer to reduce allocation churn;
- handling I/O interrupts more efficiently than the asyncio event loop;
- on Linux, using `splice()` to zero-copy move data between pipe file
  descriptors.

### 13.2 Extension Architecture

The Rust extension provides alternative implementations of the stream
operations. Both pathways remain available and are treated as first-class:

**Pure Python pathway (`cuprum._streams`):**

- The existing asyncio-based implementation;
- Used when the Rust extension is unavailable or explicitly disabled;
- Remains the reference implementation for behavioural correctness.
- Owns line-level observation: `SafeCmd.lines()` and the `on_line` option
  deliver decoded `LineEvent` values stamped with a monotonic arrival time, and
  any registered line callback keeps a stream on the Python pathway because the
  incremental decoder and per-line fan-out have no Rust counterpart.

**Rust pathway (`cuprum._streams_rs`):**

- Handles the pump loop outside the GIL;
- Uses a single reusable memory buffer to reduce allocation churn;
- Provides faster I/O interrupt handling than asyncio;
- On Linux, leverages `splice()` for zero-copy between pipe file descriptors.

The native Rust functions are exported from `cuprum._rust_backend_native`. A
thin Python shim module `cuprum._streams_rs` re-exports the stream functions
and performs any platform-specific file descriptor conversion (for example,
translating Windows file descriptors into OS handles). This keeps the native
module name stable while allowing Python-only adaptations.

The Rust implementation is split internally by safety responsibility:
`cuprum-streams` contains safe orchestration, state-machine policy, fallback
selection, and checked UTF-8 decoding; `cuprum-native-io` contains lifetime
bound operating-system borrows, unique writer adoption, single-call native I/O,
and platform fixtures; and `cuprum-rust` remains the thin PyO3/maturin
integration boundary. Only the latter two approved boundaries contain unsafe
Rust, and only `cuprum-rust` reconstructs resources from Python raw values.
This preserves the public module and maturin path while allowing
`cuprum-streams` to forbid unsafe code.

The availability probe is separate from the stream shim. The Python module
`cuprum._rust_backend` exposes the raw `is_available()` probe, which imports
`cuprum._rust_backend_native`, returns `False` when that native module is
missing, and re-raises other import failures after logging a warning. The
cached resolver in `cuprum._backend._check_rust_available()` wraps that probe
for `cuprum.rust.is_rust_available()` and — through the
`_probe_rust_availability()` seam — `get_stream_backend()`. Section 13.4
describes the full `_parse_backend_value` → `_probe_rust_availability` →
`_resolve_backend` resolution; `get_stream_backend()` does not delegate to
`_check_rust_available()` directly.

For screen readers: The following flowchart shows how Cuprum selects between
the Python and Rust stream pathways based on environment configuration and
extension availability.

```mermaid
flowchart TD
    subgraph Public API
        A[Pipeline.run / SafeCmd.run]
    end

    subgraph Dispatcher
        B["get_stream_backend()"]
        C[Check CUPRUM_STREAM_BACKEND env]
        D[Check extension availability]
    end

    subgraph Python Pathway
        E[cuprum._streams]
        F[_pump_stream]
        G[_consume_stream]
    end

    subgraph Rust Pathway
        H[cuprum._streams_rs]
        I[rust_pump_stream]
        I2[rust_pump_pipeline_stream]
        J[rust_consume_stream implemented, not integrated]
    end

    A --> B
    B --> C
    C --> D
    D -->|rust unavailable or disabled| E
    D -->|rust available and enabled| H
    E --> F
    E --> G
    H --> I
    H --> I2
    H -. exposes .-> J
    J -. Phase 2 candidate .-> G
```

*Figure 17: Stream-backend selection between the Python and Rust pathways.*

For screen readers: The following state diagram shows the lifecycle of a
`SafeCmd.lines()` iteration. It moves from creation through the first
`__anext__()` call to the streaming state, then ends either by publishing the
`CommandResult` and closing, or — when an enclosing `async with` scope exits
after incomplete iteration, the caller explicitly awaits `stream.aclose()`, or
the caller is cancelled — by tearing the child process down through the
existing SIGTERM, grace-wait, and SIGKILL path before the consumers drain and
the stream closes. A bare `async for` break does not close the custom iterator.
Creation only prepares the run; the first `__anext__()` re-checks the allowlist
and re-resolves the timeout in the task that pulls it, so a scope entered after
`lines()` returns can still refuse the spawn (transitioning straight to
`Refused`) or shorten its deadline.

```mermaid
stateDiagram-v2
    [*] --> Created: SafeCmd.lines()
    Created --> Refused: first __anext__() under a denying scope
    Refused --> [*]: ForbiddenProgramError, nothing spawned
    Created --> Running: first __anext__() re-authorizes and resolves the deadline
    Running --> Streaming: subprocess and consumers active
    Streaming --> Streaming: yield LineEvent
    Streaming --> Completed: CommandResult published
    Completed --> Closed: result exposed
    Streaming --> Cancelling: async with LineStream exit, await stream.aclose(), or cancellation
    Cancelling --> Terminated: SIGTERM, grace wait, SIGKILL if needed
    Terminated --> Closed: consumers drained
    Streaming --> TimedOut: timeout
    TimedOut --> Terminated: existing timeout termination path
    Closed --> [*]
```

*Figure 18: Lifecycle of a `SafeCmd.lines()` iteration from creation through
streaming to completion, timeout, or cancellation-driven teardown.*

For screen readers: The following state diagram shows the lifecycle of a
`SafeCmd.lines()` stream at the seam that implements deferred authorization. A
prepared stream is not permission to run: the first `__anext__()` under a
denying scope refuses it and raises `ForbiddenProgramError` without spawning
anything. An allowed pull instead passes through
`_refresh_line_stream_execution()`, which re-checks the allowlist in the task
that pulls the event and re-resolves every decision the preparing scope made on
the caller's behalf: the deadline, the executable binding, and the environment
policy. Re-resolving the binding is what stops a stream prepared under one
binding from executing outside the consuming scope's binding; re-resolving the
environment policy keeps the events the run emits describing the policy it
actually ran under. Only then does `_start_line_stream_run()` spawn the
subprocess and its consumers. Once streaming, the run ends either by publishing
the `CommandResult` or by closing through `aclose()` or cancellation.

```mermaid
stateDiagram-v2
    [*] --> Prepared: SafeCmd.lines()
    Prepared --> Refused: first __anext__() under denying scope
    Refused --> [*]: ForbiddenProgramError
    Prepared --> Authorized: _refresh_line_stream_execution()
    Authorized --> Running: _start_line_stream_run()
    Running --> Streaming: subprocess spawned
    Streaming --> Completed: CommandResult published
    Completed --> [*]
    Streaming --> Closed: aclose() or cancellation
    Closed --> [*]
```

*Figure 19: Seam-level lifecycle of a `SafeCmd.lines()` stream, from
preparation through deferred authorization and spawning to completion or close.*

For screen readers: The following flowchart shows how each decoded output line
is fanned out to observe hooks, the synchronous line hook, the line-stream
queue, capture, and echo. Observe hooks produce `ExecEvent` records; the hook
and queue produce `LineEvent` records for their respective consumers.

```mermaid
flowchart LR
    decoded[Decoded output line] --> compose[_compose_observation_line_callback]
    compose --> observe[Observe hooks]
    compose --> hook[RunOutputOptions.on_line]
    compose --> queue[LineStream queue]
    observe --> exec[ExecEvent]
    hook --> event[LineEvent]
    queue --> event
    event --> consumer[Async iterator consumer]
    decoded --> capture[Capture]
    decoded --> echo[Echo]
```

*Figure 20: Line observation fan-out from decoded output to lifecycle events,
line events, capture, and echo.*

For screen readers: The following sequence diagram shows one full
`SafeCmd.lines()` iteration. The caller receives a `LineStream` from
`SafeCmd.lines()`, the first `__anext__()` call re-checks the allowlist and
re-resolves the deadline in the consuming task and only then drives a
coordinator that spawns the subprocess and starts the stdout and stderr
consumers, decoded `LineEvent` values are enqueued and yielded as they arrive,
and after the process exits the consumers are drained, the `CommandResult` is
published, and iteration ends with `StopAsyncIteration` before the caller reads
the `result` attribute. The re-authorization step is what lets a scope entered
after `lines()` returned still govern the run: a forbidden command ends
iteration with `ForbiddenProgramError` before any process or task exists.

```mermaid
sequenceDiagram
    participant Caller
    participant SafeCmd
    participant LineStream
    participant Coordinator
    participant Process
    participant Consumers

    Caller->>SafeCmd: lines(output, timeout, context, stdin)
    SafeCmd->>SafeCmd: provisional allowlist check, resolve timeout
    SafeCmd-->>Caller: LineStream
    Caller->>LineStream: __anext__()
    LineStream->>LineStream: re-authorize and resolve deadline
    LineStream->>Coordinator: start line stream
    Coordinator->>Process: spawn subprocess
    Coordinator->>Consumers: consume stdout and stderr
    loop decoded lines
        Consumers->>LineStream: enqueue LineEvent(stream, at, text)
        LineStream-->>Caller: LineEvent
    end
    Process-->>Coordinator: exit
    Coordinator->>Consumers: drain consumers
    Coordinator->>LineStream: publish CommandResult
    LineStream-->>Caller: StopAsyncIteration
    Caller->>LineStream: result
```

*Figure 21: Sequence of a `SafeCmd.lines()` iteration from `lines()` through
per-line events to the published `CommandResult` and `StopAsyncIteration`.*

### 13.3 API Boundary

The Rust extension exposes four functions via PyO3: `rust_pump_stream`,
`rust_pump_pipeline_stream`, `rust_consume_stream`, and `is_available`.
`rust_pump_stream` preserves the standalone drain-to-EOF contract that existing
callers rely on. `rust_pump_pipeline_stream` is the private pipeline entry
point: it stops at a downstream close and returns
`(bytes_written, downstream_closed)`, and pipeline hops route through it when
the deferred `resolve_pipeline_pump_backend()` check reports `AVAILABLE` after
raw descriptor extraction. The dispatch plan carries an optional explicit
backend and otherwise resolves it only when a Rust hop reaches that check, so a
hop selected for the Python backend never imports the native extension. A wheel
that predates that entry point resolves as `ABSENT` and declines each hop with
`pipeline_pump_unavailable`; a native installation that cannot be loaded
resolves as `LOAD_FAILED` and declines with `native_load_failed`, so a broken
installation is not disguised as an old wheel. Both declines fall back to the
Python pump. `rust_consume_stream` is implemented, tested, and exported for
direct internal experimentation, but stdout and stderr consumption still uses
the Python implementation until ADR-002 Phase 2 lands. The Python helper
supports native consume on Windows by duplicating the caller's CRT descriptor,
setting only that duplicate to binary mode, and closing it after the
synchronous native call. The Windows consume boundary uses CRT `_read`; it does
not reinterpret a descriptor as a Win32 handle or relax the pump's
synchronous-handle checks. The platform-specific helpers live in
`cuprum/_streams_windows.py`; production use is limited to the extension shim's
Windows setup and cleanup boundary.

#### Python adapter argument policy

Both Python entry points in `cuprum/_streams_rs.py` apply one order before any
native call: load the extension, normalize and validate `buffer_size`,
normalize and validate the raw reader descriptor, apply the platform step, then
invoke the export. `_validate_buffer_size` and `_validate_raw_reader` live in
`cuprum/_stream_argument_policy.py` and implement the shared policy once;
`_prepare_native_reader` composes the raw check with the pump's platform
conversion.

The raw reader policy is the one the native boundary already enforces:
`operator.index`, then the PyO3 `i64` extraction range, then non-negativity,
then the signed 32-bit descriptor range. Running it in Python is what keeps a
negative or oversized CRT descriptor away from `msvcrt.get_osfhandle` and
`os.dup`, where it would otherwise surface as an `OSError` rather than the
documented `ValueError`. It does not establish that an in-range descriptor is
open. The pump leaves the writer untransferred until the reader has passed both
validation and conversion.

`rust_consume_stream` remains implemented but not integrated. Its validation
now precedes the Windows duplication, and Unix consume passes the validated raw
descriptor to a native entry that rechecks the same policy. No production
dispatcher routes a consume through it.

#### Compatibility decision: unified adapter validation (2026-11-19)

Before this reconciliation the two wrappers prepared arguments in different
orders. The pump validated `buffer_size` in Python, normalized the reader, and
converted it for the platform. Consume converted the reader first: on Windows
that step is `msvcrt.get_osfhandle`, which already rejected a negative or
closed descriptor with `OSError` before any duplication, and on Unix it is the
identity. The native entry then validated the buffer, so Unix consume already
reported a buffer error ahead of an invalid descriptor for any value PyO3 could
extract. Issue #659 unified the order in Python. The observable changes for
callers of `rust_pump_stream` and `rust_consume_stream` are:

1. On Unix, a `buffer_size` error now precedes PyO3's extraction errors for the
   reader: `buffer_size=0` paired with a non-index-like or out-of-`i64` reader
   raises the buffer `ValueError` rather than `TypeError` or `OverflowError`.
   In-range descriptor failures also carry the wrapper's messages rather than
   the native entry's. Integers that extract cleanly already saw the buffer
   error first.
2. On Windows, consume raises `ValueError` for a negative or above-`i32::MAX`
   reader instead of the `OSError` that `msvcrt.get_osfhandle` produced, and it
   rejects those values before `os.dup` can see them.
3. A pump reader below `i64::MIN` now raises `OverflowError` from the wrapper
   rather than `ValueError`. Values anywhere inside the `i64` range keep
   `ValueError`, so this affects integers no descriptor API accepts.
4. A Windows pump reader below zero now reports
   `file descriptor must be non-negative` rather than
   `file handle must be non-negative`. The class stays `ValueError`; only the
   wording becomes platform-independent.
5. A Windows pump reader above `i32::MAX` now raises
   `ValueError: file descriptor out of range` before conversion; previously it
   reached `msvcrt.get_osfhandle` and surfaced as `OSError`.

These changes follow from validating in Python on both platforms; they remove
platform-dependent classification and extraction-order dependence. No
successful call changes behaviour, and the native boundary is unchanged.

```python
# cuprum/_streams_rs.pyi (type stubs)
from __future__ import annotations


def rust_pump_stream(
    reader_fd: int,
    writer_fd: int,
    *,
    buffer_size: int = 65536,
) -> int:
    """Pump data between file descriptors outside the GIL.

    Parameters
    ----------
    reader_fd:
        File descriptor to read from (stdout of upstream process). Any object
        implementing ``__index__`` is accepted; the normalized value must be
        non-negative and within the signed 32-bit descriptor range.
    writer_fd:
        File descriptor to write to (stdin of downstream process).
    buffer_size:
        Size of the internal transfer buffer in bytes. Any object implementing
        ``__index__`` is accepted; the value must be at least 1 and no larger
        than 1 GiB (``1 << 30``).

    Returns
    -------
    int
        Total bytes transferred.

    Raises
    ------
    ImportError
        When the native module cannot be imported.
    OverflowError
        When ``buffer_size`` or ``reader_fd`` does not fit PyO3's ``i64``
        range.
    ValueError
        When ``buffer_size`` is not positive or exceeds the 1 GiB maximum, or
        when ``reader_fd`` is negative or above the signed 32-bit descriptor
        range.
    OSError
        When an I/O error occurs during transfer. Expected broken-pipe
        conditions are swallowed while the reader continues draining.

    """
    ...


def rust_pump_pipeline_stream(
    reader_fd: int,
    writer_fd: int,
    *,
    buffer_size: int = 65536,
) -> tuple[int, bool]:
    """Pump one pipeline hop, stopping at a downstream close.

    The private pipeline entry point shares ``rust_pump_stream``'s argument
    policy and writer hand-off. Unlike the standalone pump, it stops when the
    downstream closes and reports that outcome so the coordinator can run the
    bounded settle and release the upstream reader.
    """
    ...


def rust_consume_stream(
    reader_fd: int,
    *,
    buffer_size: int = 65536,
) -> str:
    """Consume a stream and return decoded output.

    Parameters
    ----------
    reader_fd:
        File descriptor to read from. Any object implementing ``__index__`` is
        accepted; the normalized value must be non-negative and within the
        signed 32-bit descriptor range.
    buffer_size:
        Size of the internal read buffer in bytes. Any object implementing
        ``__index__`` is accepted; the value must be at least 1 and no larger
        than 1 GiB (``1 << 30``).

    Returns
    -------
    str
        Decoded stream content.

    Raises
    ------
    ImportError
        When the native module cannot be imported.
    OverflowError
        When ``buffer_size`` or ``reader_fd`` does not fit PyO3's ``i64``
        range.
    ValueError
        When ``buffer_size`` is not positive or exceeds the 1 GiB maximum, or
        when ``reader_fd`` is negative or above the signed 32-bit descriptor
        range.

    Notes
    -----
    On Windows the native entry duplicates the caller's CRT descriptor, sets
    only that duplicate to binary mode, and closes it after the read, so the
    caller's descriptor's translation mode is neither relied on nor changed.
    The caller must keep the source descriptor bound to the intended readable,
    synchronous resource until duplication completes, because the native entry
    reads the number it is handed. Duplication establishes ownership and
    translation mode only; whether the underlying handle is suitable for a
    synchronous ``_read`` stays the caller's obligation, as the Win32 API
    offers no documented query for that property.

    """
    ...


def is_available() -> bool:
    """Return True if the Rust extension is functional."""
    ...
```

`rust_consume_stream` performs incremental UTF-8 replacement decoding through
`encoding_rs`. The decoder is created without BOM handling, so a leading BOM is
preserved as U+FEFF to match Python's `utf-8` codec. An incomplete trailing
sequence is retained between reads: later bytes can complete that sequence or
invalidate it, which emits U+FFFD before EOF. Only a tail that is still
incomplete at finalization is replaced when the stream ends. Chunk boundaries
therefore do not affect output.

The Phase 1 tee hot-path profiling baseline
([2026-06-12](tee-hotpath-profiling-baseline-2026-06-12.md)) supports wiring a
future capture-only dispatcher: the measured tee scenario spends about 51% of
parent CPU in capture double-touch (`bytearray` growth plus final full-buffer
decode), which is the overhead `rust_consume_stream` targets. That evidence
does not broaden the first integration boundary. The Phase 2 dispatcher should
select Rust only for fd-backed, UTF-8/replace, capture-only streams with no
echo sink and no line callbacks, and should keep Python fallback as the
behavioural reference.

For screen readers: The following sequence diagram shows the Python-to-Rust
call flow for `rust_consume_stream`, including platform-specific reader
preparation and the shared incremental decoder.

```mermaid
sequenceDiagram
    actor PyCaller
    participant PyShim as cuprum__streams_rs
    participant PyRust as cuprum__rust_backend_native
    participant RustFn as rust_consume_stream
    participant Impl as consume_stream
    participant ImplFiles as consume_stream_files

    PyCaller->>PyShim: rust_consume_stream(reader_fd, buffer_size)
    PyShim->>PyShim: validate buffer_size
    PyShim->>PyShim: validate raw reader (sign, i32 range)
    alt Windows CRT descriptor
        PyShim->>PyShim: duplicate reader and set O_BINARY
        PyShim->>PyRust: rust_consume_stream(duplicate_crt_fd, buffer_size)
    else Unix descriptor
        PyShim->>PyRust: rust_consume_stream(reader_fd, buffer_size)
    end

    PyRust->>RustFn: call via PyO3
    RustFn->>RustFn: validate_buffer_size(buffer_size)
    alt Windows CRT descriptor
        RustFn->>RustFn: validate CRT descriptor
        RustFn->>Impl: detach and call consume_crt_stream(reader_fd, buffer_size)
        Note over RustFn,Impl: GIL released during I/O
        Impl->>ImplFiles: read_crt_stream with _read
    else Unix descriptor
        RustFn->>RustFn: borrow descriptor
        RustFn->>Impl: detach and call consume_stream(reader_fd, buffer_size)
        Note over RustFn,Impl: GIL released during I/O
        Impl->>ImplFiles: consume_stream_files(reader_fd, buffer_size)
    end

    loop read loop until a zero-length read
        ImplFiles->>ImplFiles: read(buffer)
        ImplFiles->>ImplFiles: decoder.decode(&buffer[..read_len], output)
        Note over ImplFiles: encoding_rs retains any incomplete tail
    end

    ImplFiles->>ImplFiles: decoder.finish(output) at EOF
    ImplFiles-->>Impl: Ok(output_string)
    Impl-->>RustFn: Ok(output_string)
    RustFn-->>PyShim: Python str result
    PyShim-->>PyCaller: decoded text
```

*Figure 22: Python-to-Rust call flow for `rust_consume_stream`.*

For screen readers: The following flowchart outlines the wrapper around
`encoding_rs`, including bounded output-scratch sizing, fallible appends,
output-full retries, and the stall guard that prevents a non-progressing retry.

```mermaid
flowchart TD
    A[Start decode] --> B[remaining = input]
    B --> C[Query max_utf8_buffer_length for remaining]
    C -->|None| D[LengthOverflow]
    C -->|Some| E[Size bounded output scratch from worst case]
    E --> G[decode_to_utf8 remaining into scratch]
    G --> H[Append produced UTF-8 after fallible reservation]
    H -->|Refused| F[BufferAllocationFailed]
    H --> I[Advance remaining by bytes read]
    I --> J{Result}
    J -->|InputEmpty| K[Stop]
    J -->|OutputFull with no read or write| L[DecoderStalled]
    J -->|OutputFull with progress| C
```

*Figure 23: Decode, append, and retry flow around the `encoding_rs` decoder.*

The extension accepts raw file descriptors rather than asyncio stream objects.
This enables operation outside the Python runtime whilst the dispatcher handles
the translation between asyncio streams and file descriptors.

The raw availability probe lives in `cuprum._rust_backend`. Its
`is_available()` function imports `cuprum._rust_backend_native`, returns
`False` when that native module is missing, and re-raises other import failures
after logging a warning. The cached resolver in
`cuprum._backend._check_rust_available()` wraps this probe and feeds both
`cuprum.rust.is_rust_available()` and — through the
`_probe_rust_availability()` seam — `get_stream_backend()`.

#### Native error classification

The two exported stream entry points classify every failure through one
crate-private enum, `RustStreamError`, in the crate root,
`rust/cuprum-rust/src/lib.rs`. It has three variants: `InvalidBufferSize` and
`InvalidDescriptor` carry the argument-validation messages, and
`Stream(#[from] PumpError)` wraps the stream engine's own error. Unifying the
two kinds in one type is what lets `stream_pyfunctions::run_stream_operation`
be a single common boundary for both exports — validate the buffer size,
convert the reader descriptor, prepare the operation — with one `map_err` at
the end rather than a conversion at every call site.

`From<RustStreamError> for PyErr` in `rust/cuprum-rust/src/errors.rs` is the
boundary's single conversion entry point: every fallible step builds a typed
`Result`, and `run_stream_operation` converts it once through
`map_err(PyErr::from)`, so the exception class a caller branches on is decided
in exactly one place. The two argument variants become `ValueError`; `Stream`
becomes `OSError` carrying the engine's own code, so callers branch on a number
— `errno` on POSIX, `winerror` on Windows — rather than parsing English out of
a message. Where an I/O failure carries no operating-system code, because Rust
synthesized it rather than receiving it from a syscall, the conversion falls
back to PyO3's `ErrorKind` mapping rather than fabricating one.

`Stream` wraps `PumpError` rather than copying its variants into the boundary
enum. That keeps `cuprum-streams` the single owner of the safe stream policy, as
[ADR-011](adrs/adr-0011-audited-rust-boundaries.md) requires, and avoids a
parallel taxonomy that could drift from the engine's. Module-initialization and
PyO3 argument-extraction failures stay outside the conversion: they are not
stream-domain failures, and PyO3 already maps them to the right classes.

Inside the engine crate, the consume path is its own module.
`rust/cuprum-streams/src/consume.rs` owns both `consume_stream` entry points,
their `consume_stream_files` targets, and the shared `consume_with_reader`
loop; the crate root keeps the pump path, `BufferSize`, the error enum, and the
module declarations that re-export `consume_stream`. The boundary keeps each
file inside the 400-line module limit without widening the Windows
synchronous-handle capability, because the shared loop takes a read closure and
only the platform entry points in that module name a stream type.

### 13.4 Fallback Strategy

Cuprum selects the stream backend at runtime using the following precedence:

1. **Environment variable (`CUPRUM_STREAM_BACKEND`):**

   - `rust` – force Rust pathway; raise `ImportError` if unavailable;
   - `python` – force pure Python pathway;
   - `auto` (default) – use Rust when the availability probe reports it is
     available, fall back to Python otherwise.

2. **Availability resolution:**

   - Pipeline startup runs the before hooks, then
     calls `get_stream_backend()` before spawning any stage. A forced
     but unavailable Rust backend raises `ImportError` inside the startup
     cleanup guard. The private spawn result carries the resolved
     `StreamBackend` into the dispatch plan shared by the hops. Each hop
     still checks its own native feasibility.
   - `get_stream_backend()` resolves the backend through three seams.
     `_parse_backend_value(raw)` parses the `CUPRUM_STREAM_BACKEND` value,
     `_probe_rust_availability(requested)` performs the availability probe
     honouring each mode's failure policy, and
     `_resolve_backend(requested, *, rust_available)` is the pure decision core
     that never returns `AUTO`;
   - `_probe_rust_availability()` wraps the cached
     `cuprum._backend._check_rust_available()`, so the cached availability answer
     still drives dispatch. `_check_rust_available()` is
     `functools.lru_cache(maxsize=1)`, honours
     `set_rust_availability_for_testing()`, and delegates to
     `cuprum._rust_backend.is_available()`, which returns `False` when the native
     module is missing and re-raises other import failures after logging a
     warning;
   - the three seams are composed inside one boundary `try`/`except`, so a
     forced-`rust` failure emits the `cuprum.stream_backend_unavailable` warning
     whether the probe reports unavailable or itself raises. See the developers'
     guide for details.

3. **Pipeline pump feasibility check (dispatch-time):**

   - For inter-stage pumping, Rust requires extractable raw file descriptors
     for both reader and writer transports;
   - if extraction fails for either side, dispatch falls back to Python
     `_pump_stream()` for that transfer;
   - the Rust pump implementation itself lives in `cuprum._streams_rs` and is
     only entered after `get_stream_backend()` resolves `StreamBackend.RUST`.

A hop that falls back therefore inherits the Python pump's cleanup rule,
including the upstream-reader release after a post-close drain timeout
described in [section 13.6](#136-thread-safety-and-asyncio-integration). The
`python` backend, an `auto` resolution that falls back, and every declined or
unprepared native hand-off all reach the same `_pump_stream` entry point, so
every path that selects it shares that rule. A successful native hop settles
through the same bounded window, but after its worker has settled: the native
transfer stops at the downstream close, and the dispatcher runs the window once
the worker's reader duplicates are gone, so the reader release happens on both
backends by the same rule.

Final stdout and stderr consumption currently bypasses this Rust dispatch
pathway. `rust_consume_stream()` remains a Phase 2 candidate behind the ADR-002
measurement and parity-test gates, so backend selection does not change capture
semantics yet.

This strategy ensures:

- existing pure Python installations continue to work unchanged;
- users can opt into or out of the Rust pathway explicitly;
- Continuous Integration (CI) can test both pathways in isolation.

Forced Rust mode remains strict: when `CUPRUM_STREAM_BACKEND=rust` and the
extension is unavailable, backend resolution raises `ImportError` and execution
fails fast rather than silently falling back.

### 13.4.1 Profiling Backend Selector Guard

The parent-side tee profiling harness needs to run the same workload under
different backend selections without changing the public pipeline API. It uses
an injectable `BackendSelector` around each worker run to set
`CUPRUM_STREAM_BACKEND`, clear Cuprum's backend cache, execute the workload,
and then restore the previous environment.

This selector mutates process-wide state, so the implementation serializes the
critical section with a process-local `threading.RLock`. `_EnvBackendSelector`
holds `_BACKEND_LOCK` across the complete `repeat_count` loop, including every
`run_sync` subprocess execution. Concurrent workers therefore cannot run their
repeat loops in parallel while they need different, process-local stream
backend selections. A thread-local reentrancy guard rejects nested activation
on the same thread with `ReentrantBackendSelectorError`, a `RuntimeError`
subclass, before any environment mutation occurs. The lock permits well-formed
helper code to re-acquire the same lock while preserving the stronger selector
invariant that only one active backend override owns the environment/cache pair
at a time.

The rejected reentry path emits a warning that includes the requested backend,
the current thread id, and the active-selector flag. This makes accidental
nested selector use visible in CLI and CI logs while keeping recovery simple:
after the exception, the outer selector still restores `CUPRUM_STREAM_BACKEND`
and refreshes the cached backend choice.

#### Selector observability metrics

Each `_EnvBackendSelector` instance owns a `_MetricsState` object backed by
`threading.local`. `_MetricsState` accumulates two per-run counters that are
exposed through the `BackendSelector.metrics_state` protocol property:

- **`lock_wait_seconds`** – total wall-clock time the current thread spent
  waiting to acquire `_BACKEND_LOCK` during this worker run.
- **`reentrant_rejection_count`** – number of nested selector activations that
  were rejected on the current thread.

`run_tee_profile_worker` calls `selector.metrics_state.reset()` before starting
the repeat loop and reads a snapshot afterwards; the snapshot values appear
verbatim in `TeeProfileWorkerResult` as `lock_wait_seconds` and
`reentrant_rejection_count`. Both counters are therefore scoped to a single
worker invocation and do not accumulate across calls.

`_EnvBackendSelector` accepts an optional `clock` parameter (a zero-argument
callable returning `float`) so tests can inject a deterministic time source.
The selector records `clock()` before and after each `_BACKEND_LOCK`
acquisition and adds the difference to `metrics_state.lock_wait_seconds`.

For screen readers: The following flowchart illustrates the backend selection
algorithm, showing how the environment variable and availability checks
determine which pathway is used.

```mermaid
flowchart TD
    A["Pipeline startup before spawning stages"] --> B["Call get_stream_backend()"]
    B --> C["Read CUPRUM_STREAM_BACKEND
(env var or default auto)"]

    C -->|"python"| D["Resolve StreamBackend.PYTHON"]
    C -->|"rust"| E["Probe Rust availability
(_probe_rust_availability)"]
    C -->|"auto"| E

    E -->|"true"| F["Resolve StreamBackend.RUST"]
    E -->|"false and rust"| G["Raise ImportError
(rust forced but unavailable)"]
    E -->|"false and auto"| D

    D --> H["Use cuprum._streams
(_pump_stream / _consume_stream)"]
    F --> I["Use cuprum._streams_rs
(rust_pump_pipeline_stream for pipeline hops)"]

    H --> J["Return result to caller"]
    I --> J
    G --> K["Error propagated to caller"]

    subgraph Availability Probe
        Q["cuprum._backend._probe_rust_availability()"]
        L["cuprum._backend._check_rust_available()"]
        M["cuprum._rust_backend.is_available()"]
        N["Import cuprum._rust_backend_native"]
        O["Return False if native module is missing"]
        P["Log warning and re-raise other ImportError"]
    end

    E -.-> Q
    Q --> L --> M --> N
    N --> O
    N --> P
```

*Figure 24: Selector backend-selection algorithm and its availability probe.*

### 13.5 Performance Characteristics

The following table summarizes when each pathway is recommended:

| Scenario                       | Recommended pathway | Rationale                               |
| ------------------------------ | ------------------- | --------------------------------------- |
| Small commands (\<1 MB output) | Either              | Overhead difference is often negligible |
| Large data pipelines (>100 MB) | Rust                | Avoids event loop round-trips           |
| Many concurrent pipelines      | Rust                | Reduced GIL contention                  |
| Debugging/tracing output lines | Python              | Capture path remains Python-based       |
| Platform without a Rust wheel  | Python              | Automatic fallback                      |

*Table 1: Recommended pathway by scenario.*

Current Rust acceleration applies to inter-stage pipeline pumping, not
stdout/stderr capture.

The Python `_READ_SIZE` setting is an independently measured baseline for later
consume-path work. It is not coupled to the native wrappers' default buffer
size. Both native wrapper entry points now share `DEFAULT_NATIVE_BUFFER_SIZE`,
which `NATIVE_PUMP_BUFFER_SIZE` re-exports, so that default cannot drift
between pump and consume; the Rust signatures still declare their own literal
`65536` defaults and are deliberately unchanged.

The `rust_consume_stream()` helper targets a measured capture-only hotspot but
is not yet integrated. The tee profiling baseline found that capture plus echo
is 2.1 times slower than echo-only for the large deterministic fixture, with
about half of parent CPU in Python buffer growth and final decode. It also
found that line-callback workloads are dominated by Python event construction,
and that pseudo-terminal echo cost is mostly kernel-side. Those findings keep
the first consume integration scoped to capture-only streams and leave
callbacks, echo sinks, and terminal-specific work on later phases.

The Rust pathway provides the greatest benefit for:

- `_pump_stream()` in multi-stage pipelines (data transfer between stages);
- large pipe-to-pipe transfers, especially on Linux, where `splice()` can keep
  the transfer inside the kernel.

The Python pathway remains preferable when:

- line-by-line observation hooks (`on_line`) are registered;
- teeing to sinks (`echo=True`) is required;
- stdout/stderr capture behaviour must exactly follow the current Python decode
  and sink-handling path;
- debugging requires visibility into the event loop;
- platform wheels are unavailable.

#### Rust pathway limitations

The Rust extension intentionally does not support all features of the Python
pathway. The following behaviours are only available via the Python backend:

- **Line callbacks (`on_line`):** The `_consume_stream_with_lines()` code path
  requires Python callbacks for each decoded line. When an `on_line` handler is
  registered, stream consumption stays on the Python pathway.

- **Teeing to sinks (`echo=True`):** The Python pathway can write chunks to a
  `sink` (e.g. `sys.stdout`) whilst simultaneously capturing output. The Rust
  extension does not support this; `echo=True` keeps consumption on the Python
  path.

- **Custom encodings:** The Rust extension always decodes as UTF-8 with
  replacement semantics. Other encodings or error modes require the Python
  pathway.

Only pump-side routing has Rust backing today: `_pump_stream_dispatch` can use
Rust for inter-stage pipe transfer, but final stdout/stderr consumption still
uses the Python `_consume_stream` path directly. Phase 2 deferment remains in
force until a production `_consume_stream_dispatch` for `rust_consume_stream()`
is wired and tested, so callers do not need to manage consume routing
explicitly.

### 13.6 Thread Safety and Asyncio Integration

The Rust extension releases the GIL during I/O operations, allowing other
Python threads and asyncio tasks to proceed. Integration with asyncio uses
`loop.run_in_executor()`.

Pipeline startup resolves the stream backend before launching any stage. Each
inter-stage task receives that choice in its dispatch plan. A Python selection
or a missing reader goes straight to the Python pump. With Rust selected and a
reader present, `_try_rust_pump` checks whether this particular hop can use the
native worker. Only a declined attempt falls back to Python.

`_try_rust_pump` extracts both descriptors — declining with
`raw_fd_unavailable` if either is missing — and hands off to `_run_rust_pump`,
which drives `_pump_over_raw_fds` under the pause and blocking-mode lifecycle
described below and closes the writer only once the pump has returned.

The layering matters, and this example used to get it wrong. Awaiting
`_try_rust_pump` and *then* calling the native pump entry point would run the
native pump twice, and extracting the descriptors in the dispatcher would
restore their state before `_run_rust_pump_with_blocking_fds` had let the
worker thread finish with them — which is the exact hazard that its completion
callback exists to prevent.

Error propagation from Rust to Python uses standard exception mechanisms. The
Rust extension raises `OSError` for I/O failures, matching the behaviour of
Python's built-in I/O operations.

The Python pipeline retains ownership of the original reader and writer
descriptors held by the asyncio transports. Before native I/O starts, it pauses
the reader transport and acquires the worker descriptor pair synchronously,
before the hand-off first awaits. The hand-off carries descriptor numbers, so
acquiring after the buffered drain would let a transport that closed during
that await release its number for another pipeline to reuse, and the worker
would attach to the wrong pipe. Acquiring first keeps the numbers naming the
pipe the hand-off was authorized to borrow; a failed acquisition resumes the
reader and falls back without draining, leaving the buffered prefix for the
Python pump.

Only then does the hand-off let callbacks queued before the pause settle and,
if the `StreamReader` has bytes in `_buffer`, deliver them once to the
downstream writer, clearing the buffer only after delivery succeeds or
downstream closure is known. Blocking activation stays after the drain because
non-Linux `os.dup` duplicates share the transport's status flags: switching
early would make asyncio's own descriptor blocking while the drain still
awaits. A drain failure or cancellation closes the unactivated pair exactly
once and resumes the reader without restoring blocking mode, since none was
engaged. The native worker then handles the remaining raw bytes. It receives
worker-owned duplicates for both descriptors: Rust borrows the worker reader
duplicate without closing it; it consumes the worker writer duplicate and
closes it on every exit path. The Python hand-off owner closes the reader
duplicate after the worker settles, and closes either duplicate itself when
preparation or executor submission fails. On Windows the shim converts the
worker duplicates to independently owned Win32 handles and closes the temporary
CRT descriptors at the native boundary. No descriptor number is shared between
asyncio and the worker.

Blocking mode is applied only to worker-owned duplicates. After the native
worker settles, Python closes the remaining reader duplicate, restores the
worker descriptor modes, and resumes the reader transport in that order. Rust
has already closed the consumed writer duplicate. When a hop's cleanup grace
expires before that settlement, the caller instead releases the paused reader
transport at expiry — the asyncio-owned original, not a worker duplicate —
because the loop that would otherwise resume it cannot outlive the deferral;
the post-settlement resume is then a no-op. Cancellation therefore cannot close
or reuse the descriptors native I/O is still using: the release never touches
the worker's duplicates, and the descriptor it closes is the transport's own.
If any safe hand-off preparation step fails, the dispatcher keeps the original
asyncio descriptors with the Python fallback.

The same release principle covers the pure-Python pump, which owns no worker
duplicates. After an early downstream close, `_relay_chunks` keeps draining the
upstream reader for a bounded window (`_POST_CLOSE_DRAIN_TIMEOUT_S`, 0.25 s)
and then stops. Stopping alone leaves that reader attached to a pipe nothing
will read again: a producer that keeps writing fills the pipe buffer and blocks
with no timeout, while pipeline completion waits for every stage to exit. So
when the bounded drain reports `POST_CLOSE_DRAIN_TIMEOUT`,
`_release_stream_reader_transport` closes the reader transport through
`cuprum._stream_transport._stream_transport`, the lookup the hand-off also uses
— what the loop would have done at EOF. The producer's next write then normally
fails with a broken pipe and the stage exits. That exit is an ordinary pipeline
failure, so fail-fast may terminate stages still running, including a
downstream stage that had stopped reading but not yet exited; the recorded
status and captured output of every stage remain in `PipelineResult.stages`.
Nothing is released when the transport is absent, and a `RuntimeError` or
`OSError` from `close()` is logged at `WARNING` with `reason=close_failed` and
suppressed so teardown still completes; an already-closing transport may finish
the closure itself. The release runs when the bounded window times out or when
cancellation interrupts that window; EOF, `DOWNSTREAM_CLOSED`, and the
writerless drain are unchanged.

The release is best-effort, so it makes the hang unlikely rather than
impossible. A finite burst can outlast the 0.25 s window before the producer
ever writes into a full pipe, a skipped or failed close may leave the reader
open, and a producer that handles the broken pipe without exiting keeps
running. A run that must settle whatever the producer does needs its own
pipeline timeout; the release shortens the common case, it does not replace
that deadline.

Every hop inherits this rule, whichever backend carries it. A hop that falls
back to the Python pump reaches `_pump_stream` (see
[section 13.4](#134-fallback-strategy)); a successful native Rust hand-off
reaches the same window once its worker has settled. The two differ in *when*
the window runs, not in what it does. The native transfer loop stops at the
first downstream close and reports the bytes it delivered, rather than draining
the reader to end of input: draining would keep the upstream read end open for
as long as the producer writes. Once the worker settles, the completion
callback closes the worker's reader duplicates and resumes the transport, and
`_pump_stream_dispatch` runs `_settle_downstream_close` against that transport
only when the worker reports a downstream close. A clean transfer already
reached end of input, so the dispatcher skips settlement entirely: no
`native_hop_settle` event is emitted and nothing is released. A hop the worker
stopped short of spends the 0.25 s window and then releases the reader, so a
still-writing producer meets a broken pipe exactly as it does after a Python
hop. The release is best-effort on both paths, and a pipeline `timeout` remains
the bound of last resort.

The window cannot run earlier, and the ordering is a correctness requirement
rather than a simplification. Before the hop's cleanup grace expires, nothing
outside the worker may close the transport while the worker holds its
duplicates: the producer's next write fails only when *every* read end of its
stdout pipe is closed, and the worker's worker-owned duplicate and the `os.dup`
it lends to Rust keep the pipe readable regardless of what happens to the
transport's descriptor. Closing the transport mid-transfer would therefore
release nothing and race a live descriptor. If the grace expires first, the
caller does close the paused reader transport so it cannot outlive its loop,
but that close leaves the worker's duplicates open, so the pipe stays readable
and the release still waits on settlement. The window runs after settlement,
when the duplicates are provably gone.

Observability follows the same split. The native hop runs its window through
`_settle_native_hop`, which measures it as a `native_hop_settle` stream
operation, separate from the pure-Python `pipeline_transfer` because the worker
wrote the hop's bytes and the coordinator must not report a transfer it did not
perform. The release itself — the forced close that can make a producer fail
and, through fail-fast, stop other stages — is reported at `WARNING`, so an
operator can attribute a broken-pipe pipeline failure without raising the log
level. Its records carry only bounded fields: the operation, the window length,
and the discarded byte count.

#### Raw descriptor lifecycle

Handing descriptors to the Rust pump requires a safe hand-off from asyncio for
the duration of the transfer, and that hand-off has several partial-failure
paths: a descriptor may not be extractable from the transport, the reader
transport may refuse to pause, buffered reader data may not be transferable, or
a worker duplicate may refuse to switch to blocking mode.
`cuprum/_pipeline_stream_fds.py` owns that lifecycle behind two seams so each
path is testable without a live pump:

- `_BlockingModeGuard` — the FD-state object. `engage()` switches the reader and
  writer *worker duplicates* to blocking mode while capturing their prior
  modes, rolling back a partial change if the second switch fails; `restore()`
  returns both worker descriptors to their captured modes. The original asyncio
  transport descriptors are never changed to blocking mode.
- `_paused_reader` — a context manager that pauses the reader transport and
  resumes it on every exit path, including exceptions and cancellation, so a
  resume can never be skipped. Exactly one resume fires per pause attempt, but
  not always at block exit. The caller settles callbacks queued before the
  pause and completes the one-time delivery of any bytes in `_buffer` before
  handing descriptors to the worker. A transport exposing no `pause_reading`
  needs none. A `pause_reading()` that *raises* gets one corrective
  `resume_reading()` immediately, at the failure site rather than at block
  exit, because the transport may have set its paused flag before whatever
  raised — leaving a reader nobody resumes while the Python fallback reads a
  descriptor nothing is watching. Having already been corrected, it is not
  resumed again on exit. A completed pause yields an outcome carrying both the
  way back (`resume`) and the way out (`release`): the caller closes the paused
  transport through `release` when a deferred hand-off outlives the loop, so
  the descriptor cannot survive past `loop.close()`. Its `decline_reason` is
  `None` when the descriptor may be handed to the Rust pump — a failed pause
  sets `reader_pause_failed`, because asyncio may still be consuming the
  reader, and the caller falls back to the Python pump rather than racing it. A
  transport with no `pause_reading` leaves `decline_reason` `None`, since it
  has no callbacks to suspend. A transport with `pause_reading` but no
  `resume_reading` sets `reader_unresumable` and is never paused: the pause
  hook shows callbacks that would race the pump, yet pausing it could never be
  undone, and the Python fallback reads the same stream and would wait forever
  on a reader nothing can restart.

Cancellation is handled explicitly rather than implicitly. `run_in_executor`
cannot interrupt the worker thread running the Rust pump, and that thread still
operates with the borrowed reader duplicate and consumed writer duplicate, so
cancelling the awaiting task waits for the worker to return before its
duplicates are closed, blocking mode is restored, and the transport resumed.
That wait is bounded by `ExecutionContext.native_pump_cleanup_grace` (default
0.5 s): on expiry the caller receives its original `CancelledError` while the
worker keeps its quarantined duplicates and its one completion callback
finishes cleanup later. On that deferred path the paused reader transport is
closed at expiry, while the loop can still run the close, so the descriptor is
released rather than left to outlive its loop. The writer descriptor stays
asyncio-owned throughout, as does the reader on the ordinary path. Restoring or
resuming earlier would hand reader or writer state back to asyncio while native
code was still mid-transfer.

The module's scope is deliberately narrow: descriptor extraction plus the pause
and blocking-mode lifecycle for the Rust pump hand-off. Its production
consumers are `cuprum/_pipeline_streams.py` and the
`cuprum/_pipeline_stream_native_*` modules that carry out that hand-off; the
`cuprum/unittests/test_pipeline_stream*` modules also import the seams
directly, to inject the partial failures the public entry point cannot provoke.
The transport lookup those seams share belongs to the leaf module
`cuprum/_stream_transport.py`, so a caller that only needs a stream's transport
— the reader release above, or the abandoned-startup reclaim — imports that
instead of reaching into the hand-off. Its reuse policy is that new descriptor
lifecycle concerns for that hand-off belong here rather than being inlined into
the pump, but the seams are not a general-purpose descriptor utility — anything
serving a different caller should be designed against that caller's real
requirements instead of widening these.

### 13.7 Linux splice() Optimization

On Linux, the Rust extension can use the `splice()` system call for zero-copy
transfer between pipe file descriptors. This optimization:

- avoids copying data into userspace entirely;
- reduces memory bandwidth requirements;
- provides the greatest speedup for large pipeline transfers.

#### Runtime Detection

The extension detects splice availability at runtime through the following
sequence:

1. **Platform check**: `#[cfg(target_os = "linux")]` gates the splice code
   path at compile time. Non-Linux builds use only the read/write loop.

2. **First splice attempt**: The first `splice()` call tests whether both file
   descriptors support the operation. Unsupported file descriptor (FD) types
   return `EINVAL`.

3. **Fallback decision**: If `splice()` returns `EINVAL`, the extension falls
   back to the read/write loop for the remainder of the transfer. Other errors
   (e.g., `EBADF`, `ESPIPE`) are considered fatal and propagate to the caller.

#### Supported File Descriptor Types

| Source FD | Destination FD | Splice Support     |
| --------- | -------------- | ------------------ |
| Pipe      | Pipe           | Yes (optimal)      |
| Pipe      | Socket         | Platform-dependent |
| File      | Pipe           | No (fallback)      |
| File      | File           | No (fallback)      |

*Table 2: `splice()` support by source and destination descriptor type.*

For maximum benefit, ensure pipeline stages use pipes (the default for
`Pipeline` execution) rather than temporary files.

#### Splice Flags

The implementation uses the following splice flags:

- `SPLICE_F_MOVE` (0x01): Advisory hint to move pages instead of copying.
- `SPLICE_F_MORE` (0x04): Hint that more data will follow (for TCP corking).

#### Error Handling

The splice implementation handles errors as follows:

- `EINVAL`: FD type not supported; fall back to read/write
- `EPIPE` / `ECONNRESET`: Broken pipe; end the write phase. The pipeline
  transfer stops and reports the bytes written with `downstream_closed` set,
  leaving the reader for the caller; the standalone pump drains the reader to
  end of input and reports `downstream_closed` false
- `EBADF` / `ESPIPE` / other errors: Propagate to caller as `OSError`

#### Stream instrumentation

Both pathways emit bounded `tracing` diagnostics without installing a
subscriber (the Python boundary owns subscriber configuration). The read/write
seams log a `debug` event per successful transfer, a `warn` per `EINTR` retry,
and an `error` on a fatal read/write failure, a zero-progress write, or a
length-conversion overflow, so no fatal boundary stays silent.
`pump_stream_readwrite` and `consume_stream` wrap the loop in an operation span
created at `error` level — so `warn`/`error` events keep their context under a
`warn`/`error`-only production filter, where an `info` span would be disabled.
The span carries `operation` and `buffer_size` and, on completion, records
`total_bytes` plus the cumulative `EINTR` retry counts: `pump_stream_readwrite`
records both `read_retries` and `write_retries`, while the read-only
`consume_stream` records `read_retries` alone. Those retry counts accumulate in
operation-scoped thread-local counters that the loops reset at operation start
(keeping the seams parameter-free). See the developers' guide for the full
contract.

#### Read/write fallback state machine

The non-splice read/write loop keeps its control flow — how each read and write
outcome moves the running byte total and the latched writer state — in a pure,
`io::Error`-free state machine in `rust/cuprum-streams/src/pump_machine.rs`,
separate from the descriptor I/O that feeds it.

`advance_with` is the shared transition policy. It takes a `PumpState`, the
length just read, a `TransferMode`, and a closure that performs one write, and
it returns a `Flow` (`Continue` / `Stop` / `DownstreamClosed`):

```rust,ignore
pub(crate) fn advance_with<E>(
    state: &mut PumpState,
    read_len: usize,
    mode: TransferMode,
    write_once: impl FnOnce() -> Result<WriteEvent, E>,
) -> Result<Flow, E>;
```

`TransferMode` carries the one policy difference between the two pump contracts:
`DrainToEof` keeps reading after a downstream close for the standalone pump,
while `StopAtClose` stops the pipeline hop so its caller can release the
reader. The read/write loop (`pump_stream_with_io` in `transfer.rs`) calls
`advance_with` with the mode chosen by the public entry point. The test-only
`advance` wrapper remains as an `advance_with` call fixed to `DrainToEof`;
production code does not call it directly.

Taking the *raw read length* rather than a pre-built read event is what puts
the loop's write precondition inside the machine: `advance_with` calls
`write_once` only for a non-zero read while the writer is still open, and
otherwise drains or stops without calling it at all. So
`pump_stream_files_readwrite` and the property tests cannot disagree about that
rule — neither one gets to decide it.

The precondition is then enforced by the guard in `advance_with` rather than
re-checked in `step`. That function constructs the private `Transition`
(`Wrote`/`Eof`) and never builds `Transition::Wrote` for a zero-length read or
a writer that has already latched closed, so the internal `step` needs no
defensive `writer_open` check — a second check would only mask a caller that
got it wrong. Keeping `Transition` and `step` module-private prevents external
code from bypassing that guard; a compile-fail doctest for each, on the
`mod pump_machine` declaration in `cuprum-streams/src/lib.rs`, pins that
external boundary and fails if its item is widened, even to `pub(crate)`. The
doctests do not constrain code inside the module, so the guarantee is the guard
in `advance_with`, not type-level impossibility. Compile-time contracts are
doctests and ordinary test code rather than `trybuild` cases, so that none is
compiled by a nested build inside a timed test
([ADR-027](adrs/adr-0027-compile-contracts-in-the-build-graph.md)).

`io_utils::classify_write` is the adapter between the two halves. It collapses
`WriteOutcome` and the non-fatal error partition into the machine's two-variant
`WriteEvent` (`Complete { bytes }` / `Closed { bytes }`), so a broken pipe or
connection reset latches the writer closed carrying the bytes accepted before
the failure, while genuinely fatal failures propagate as `PumpError` and never
reach the machine at all. Byte accounting uses saturating `u64` addition, so
the running total is monotonic even at the integer bound.

Keeping the decision `io::Error`-free is what makes it verifiable. Proptests
fold random event scripts through `drive`, a `#[cfg(any(test, kani))]` helper
that calls `advance_with`, under `StopAtClose`; Kani proves the
pure-state-machine invariants over symbolic read lengths, symbolic write byte
counts, and arbitrary starting states: the total is monotonic across steps, the
writer never reopens once latched, a closed writer accrues no further bytes and
invokes no write, the loop stops exactly on end of input or a downstream close
in `StopAtClose` mode, and `DrainToEof` continues without writing while the
writer stays latched closed. The byte total uses saturating `u64` arithmetic,
so the assertions establish monotonicity, not an exact mathematical total beyond
`u64::MAX`, and write counts are not related to the read length. The draining
harness assumes a non-zero read where it asserts `Continue`, because a
zero-length read is end of input and is covered by the separate EOF harness.
The compile-fail doctests pin external visibility of the transition boundary,
not the transfer behaviour itself. These are bounded results: they do not prove
unbounded iteration, eventual EOF while draining, descriptor cleanup, error
classification, scheduling, or producer termination.

Kani's scope stops at that pure state machine. The Linux `splice` path in
`splice/mod.rs` shares the `TransferMode` and `PumpSummary` contract but has
its own `accumulate_splices` and `finish_after_close` loop rather than calling
`advance_with`; its behaviour is covered by separate Rust unit tests and Unix
BDD scenarios, not by these harnesses. Nor do the harnesses prove descriptor
I/O, error mapping, or the end-to-end pipeline producer-release lifecycle,
which are covered by the Rust transfer tests, the extension-gated regressions,
and the pipeline behavioural tests. The developers' guide records the commands
and the bounds.

### 13.8 Build and Distribution

The Rust extension is built using maturin and distributed as platform-specific
wheels, alongside a source distribution (sdist):

- Linux: x86_64 and aarch64;
- macOS: x86_64 and arm64;
- Windows: x86_64.

Windows arm64 is deferred to a later 0.2.0 beta; see
[ADR-016](adrs/adr-0016-stable-abi-native-wheels.md) and roadmap item 8.5.1.

A pure Python wheel is always published alongside native wheels to ensure
fallback availability on platforms without native wheel support. Cuprum does
not use cibuildwheel; native wheels are built with `maturin build` in
manylinux-compatible environments, while pure Python wheels and the sdist are
built with `uv_build`.

`release.yml` collects the sdist and every wheel, attests them as one batch with
`actions/attest-build-provenance`, and hands the attested files and a
run-unique Sigstore bundle on to the publishing jobs as a single artefact, so
every later job ships exactly the bytes this run built and attested. PyPI
publication uses Trusted Publishing through `pypa/gh-action-pypi-publish`
rather than `uv publish`, because that action also signs and uploads a PEP 740
attestation for every file it accepts.

The GitHub Release for the tag is created, or reused, as a draft before
publication and is only made visible once PyPI and the release agree on every
artefact's bytes. Because a re-pushed tag rarely rebuilds byte-identical
wheels, and neither PyPI nor the release may have an artefact silently
replaced, each filename's canonical bytes are the ones already published:
PyPI's first, then an existing GitHub Release asset, and this run's freshly
built file only when neither destination already has the name. Each destination
then receives only the names it lacks, and a re-run of the same tag is safe to
repeat because nothing is ever overwritten. A name the two destinations already
hold with different bytes fails publication and leaves the release a draft
until an administrator removes the offending asset. See
[ADR-017](adrs/adr-0017-release-pipeline.md) for the full job graph, the
reconciliation algorithm, and its telemetry.

Contributors building from source require a Rust toolchain (rustc 1.88+, cargo)
in addition to Python. The `maturin develop` command builds and installs the
extension in development mode.

### 13.9 Testing Strategy

Both pathways are tested as first-class implementations:

- all stream-related tests are parametrized to run against both backends;
- behavioural parity tests verify identical output for edge cases (empty
  streams, partial UTF-8, broken pipes);
- property-based tests (Hypothesis) verify byte-preservation across randomized
  payloads and randomized chunk boundaries by asserting deterministic hex
  output through real pipeline execution under both backends;
- pure line-splitting property tests in
  `cuprum/unittests/test_line_splitting.py` cover `_split_complete_lines()` and
  `_strip_line_ending()`, while
  `cuprum/unittests/test_stream_line_boundaries.py` covers `_LineAccumulator`,
  all from `cuprum/_stream_line_boundaries.py`. The accumulator property
  compares its events with a `splitlines()` oracle for arbitrary chunkings and
  asserts no event exceeds `max_line_chars`. Drain-level tests in
  `cuprum/unittests/test_stream_drain_line_observation.py` pin fragment
  delivery, the at-bound case, and the rate at which decoded characters are
  scanned, while `cuprum/unittests/test_safe_cmd_lines_line_bounds.py` covers
  the public iterator end to end. Together they prove that line-callback text
  is not dropped, that recognized line endings are stripped consistently, that
  trailing partial lines remain buffered, and that an unterminated line is
  retained only up to the bound. The rules live in `_stream_line_boundaries.py`
  so both the drain loop and its tests can depend on them without importing the
  loop; `cuprum/_streams.py` re-exports the pure helpers, and
  `cuprum/_stream_line_consumer.py` owns the drain-side emission that awaits
  each result;
- CrossHair symbolically checks bounded PEP 316 contracts for the same
  line-splitting invariants. These checks are development-only and skip on
  Python versions where CrossHair cannot trace the active bytecode set.
- integration tests exercise pathway selection logic, including environment
  overrides, forced fallback when Rust FDs are unavailable, and `ImportError`
  propagation when Rust is explicitly requested but unavailable.
- microbenchmarks use `pytest-benchmark` in
  `benchmarks/test_stream_microbenchmarks.py` to track:
  - pump latency (small payload, pipeline pump path), and
  - consume throughput (captured stdout throughput).
- end-to-end throughput uses `hyperfine` through
  `benchmarks/pipeline_throughput.py`, which drives
  `benchmarks/pipeline_worker.py` for scenario execution and emits JSON output.
  The rendered `hyperfine` scenario commands invoke the active Python
  interpreter directly rather than `uv run`, so the Rust ratchet measures
  pipeline worker execution instead of dependency-environment launcher
  overhead. Each measured worker command runs a batch of pipeline executions
  inside one worker process, and dry-run plans record a benchmark profile
  version plus the worker iteration count so older single-run artefacts are not
  compared against batched-worker results.
- the throughput scenario matrix covers three payload sizes (small at 1 KB,
  medium at 1 MB, large at 100 MB), two pipeline depths (single-stage with zero
  passthrough stages, and multi-stage with one passthrough stage), and two
  line-callback modes (with and without), for each backend. This produces 12
  scenarios per backend (24 total when Rust is available). Smoke mode exercises
  the same matrix shape with reduced payload sizes for fast validation.
  Scenarios follow a systematic naming convention:
  `{backend}-{size}-{depth}-{callbacks}` (for example
  `python-small-single-nocb` or `rust-large-multi-cb`). The CI ratchet does not
  sweep that matrix: `--ci-ratchet` replaces the three payload tiers with the
  single `CI_RATCHET_PAYLOAD_BYTES` tier, labelled `ratchet`, so that the ratio
  it compares is the same measurement from run to run — and one where the
  pipeline, not the fixed per-run cost, is most of what is timed. That leaves
  eight planned scenarios (one payload × two depths × two callback modes × two
  backends), of which `ci_benchmark_ratchet_profile.py` keeps the four that are
  two stages deep — one per backend and callback mode.

CI includes a benchmark ratchet job on pushes to `main` and on pull requests
that change performance-relevant paths. The job runs on a paid runner, so a
cheap path filter decides whether a pull request can plausibly move the
numbers; pushes to `main` are never filtered, because that run publishes the
baseline artefact every later comparison depends on. Detector failure is fail
closed for every event, including pushes to `main`, so an unknown path verdict
cannot spend paid-runner time. The gate summary records both the detector
status and the resulting benchmark decision. The gate and its rationale are
described under "Gating the paid benchmark job" in the developers' guide. The
job executes the ratchet payload — the single 64 MiB tier `--ci-ratchet`
selects, not the throughput sweep and not the smoke matrix — for the current
checkout (with a release build of the Rust extension) and compares each
scenario's within-run Rust-to-Python mean ratio against compatible rolling
history from completed `main` runs, falling back to the latest completed `main`
baseline artefact when no compatible history is available. The CI profile
measures twenty runs per command and orders the selected scenarios by payload,
then callback mode, then backend, so hyperfine runs the matched Python and Rust
commands of one callback mode adjacently — `python-nocb`, `rust-nocb`,
`python-cb`, then `rust-cb`. Hyperfine 1.20.0 does not interleave a command's
runs with the next command's (upstream issue 21), so a pair is adjacent rather
than simultaneous and slow drift still biases each ratio; the adjacency keeps
the two backends of a pair close enough in time that the drift they see is
largely common, which is one reason the gate compares ratios across runs rather
than absolute wall clock, and one reason the payload is large enough that the
drift is a small part of what is timed. On pushes to `main`, the new benchmark
output is uploaded as the next baseline artefact for future runs. When no prior
`main` baseline is available yet, or when the existing baseline uses an
incompatible (older) benchmark profile whose sampling protocol is not
comparable, the job writes a skip report instead of failing the workflow. The
baseline fetch helper follows GitHub’s signed archive redirects without
forwarding GitHub-only authentication headers to the storage host, avoiding
cross-origin 401 responses during artefact download. The same job also
generates a Python-versus-Rust comparison report from the candidate benchmark
artefacts and appends a Markdown summary table to `$GITHUB_STEP_SUMMARY`, so
reviewers can inspect backend speedups even when the Rust ratchet later fails
the job. The summary names the workload the plan recorded and the protocol the
plan carried, and states that the compared scenarios are the ones the ratchet
compares — because a table rendered from a throughput-sweep plan would look the
same while describing a different measurement. A plan that omits a protocol
field is summarized without it rather than with a default, so no field the plan
did not record is presented as fact.

The ratchet rule is:

- scenario ratio = `rust_mean / python_mean` within one benchmark run
- baseline ratio = the median of the last seven `main` runs' ratios for that
  scenario
- regression ratio = `(candidate_ratio - baseline_ratio) / baseline_ratio`
- noise band = `3 * 1.4826 * MAD` for those same samples, expressed relative to
  the median and capped at `1.00`
- flag a scenario when its regression ratio exceeds both `0.30` and the noise
  band
- fail only when a flagged scenario is still flagged by a second measurement
  taken in the same job

Comparing within-run ratios rather than absolute wall-clock means reduces the
gate's sensitivity to runner-speed differences between the two CI jobs that
produced the baseline and candidate runs. It does not remove them: a ratio only
cancels a cost the two backends pay in the same proportion, and the backends do
not respond to contention identically, so load that falls unevenly across the
two measured blocks still moves the ratio.

The interpreter start, the `cuprum` import, and the per-iteration pipeline
set-up are the clearest case of that: they do not scale with the payload, and
the two backends pay different amounts of them, so at a small payload those
fixed costs are most of both means and the ratio compares start-up times: it is
the spread of *those*, not of the pipeline, that decides whether a scenario is
flagged. The ratchet therefore measures one payload large enough for the
streaming work to dominate — 64 MiB, above the 32 MiB floor — the first tier
past every crossover measured between the four backend/callback combinations,
where streaming draws level with the per-iteration set-up cost — and below the
128 MiB ceiling that keeps one measured run to a few seconds — and
`ci_benchmark_ratchet_profile.py` rejects any scenario outside that band rather
than comparing it. `--ci-ratchet` also defaults its `--worker-iterations` to
the count the job measures at, because the count is part of the profile
metadata the comparability check reads: a local reproduction at another count
was previously not an error but a silently incomparable sample, which made the
reproduction unrepresentative rather than visibly wrong. Because a payload size
is not recorded in a sample, that change also bumped
`BENCHMARK_PROFILE_VERSION`: samples measured at the old payloads are not
comparable with the new ones and the window refills with compatible runs. Until
the second such run lands the window yields at most one sample, which is the
pre-window bar — the flat threshold decides alone and confirmation
re-measurement guards the transition — and until the first such run lands there
is no compatible history at all and the job skips the comparison rather than
failing it. This is the fix for the false positives reported in
[issue #219](https://github.com/leynos/cuprum/issues/219); the measurements
behind it are recorded in
`docs/debugging/debugging-plan-2026-09-16-ratchet-overhead-noise.md`.

The median, rather than the latest sample, is the bar because a single run is
not an estimate of anything: one anomalous measurement on `main` used to become
the bar and fail every pull request after it until the next merge happened to
measure low enough to squeeze under the threshold. The spread is measured
rather than assumed for the same reason the threshold exists at all — `0.30` is
a guess about how noisy the benchmark is, and the window can simply observe it.
The two compose as a maximum: the flat threshold is the floor when the samples
agree, and the noise band widens it when they do not. Spread is estimated from
the median absolute deviation, which the outlier being tolerated barely moves,
rather than from a standard deviation, which it would inflate in proportion to
itself.

The window makes the bar robust to one noisy run but cannot make the candidate
robust, since a pull request is measured once on whichever runner CI gave it. A
flagged scenario is therefore measured again in the same job and fails only if
it is flagged twice, so a flake has to land on the same scenario twice to
survive. The second benchmark is spent only on runs that were about to fail.
Confirmation may only turn a failure into a pass — a scenario the first
measurement did not flag is never failed by the second — and a confirmation
that could not compare leaves the first verdict standing. The re-measurement
writes under its own prefix so the sample recorded into the window remains the
primary measurement, one per merge.

Every non-cancelled completed `main` run records its sample, whatever the
ratchet decided, and publishes the baseline artefact. Recording only the runs
that passed is what biased the old baseline: a measurement faster than the bar
was always accepted, while the slower measurements that would have corrected it
were exactly the ones rejected. For the same reason CI fetches the baseline with
`--run-status completed`, so a run that failed its own ratchet is still read.
A cancelled run publishes nothing.

The window is pruned to samples sharing the current `benchmark_profile_version`
and `worker_iterations`, because a different sampling protocol measures a
different question. A window emptied that way — or absent, on a first run or
after an artefact expires — falls back to comparing against the latest completed
`main` baseline artefact as a single sample, which is the bar this ratchet
used before the window existed.

Artefacts uploaded by CI include:

- `main-baseline/main-plan.json` when a previous `main` baseline artefact was
  available for comparison
- `main-baseline/main-throughput.json` when a previous `main` baseline artefact
  was available for comparison
- `candidate-plan.json`
- `candidate-throughput.json`
- `comparison-report.json`
- `comparison-summary.md`
- `ratchet-report.json`
- `ratchet-report-primary.json` and `ratchet-report-confirmation.json` when a
  flagged scenario was measured a second time
- `main-plan.json`, `main-throughput.json` and `main-baseline-history.json` on
  pushes to `main`, published as the baseline artefact consumed by later
  ratchet runs

The workflow summary table is generated from matched Python and Rust candidate
scenarios using the backend-independent scenario label (for the ratchet,
`ratchet-single-nocb` or `ratchet-single-cb`; for the throughput sweep,
`small-single-nocb`). Each row reports:

- Python mean runtime in seconds
- Rust mean runtime in seconds
- speedup ratio = `python_mean / rust_mean`
- faster backend (`python`, `rust`, or `tie`)

Values above `1.0x` indicate Rust was faster for that row; values below `1.0x`
indicate Python was faster.

Benchmark execution is opt-in for normal development loops. `make test` skips
the benchmark pytest module by default, while dedicated commands run benchmarks:

- `make benchmark-micro` for `pytest-benchmark` JSON artefacts;
- `make benchmark-e2e` for `hyperfine` throughput JSON artefacts.

The throughput runner also supports `--dry-run` for deterministic plan JSON
generation without invoking `hyperfine`, used by behavioural smoke tests.

See ADR-001 (`docs/adrs/adr-0001-rust-extension.md`) for detailed design
decisions and alternatives considered.

### 13.10 Owned running-command handle

`SafeCmd.run` and `SafeCmd.lines` both own a child from start to finish: `run`
awaits it, `lines` iterates it. Neither lets a caller hold a running child and
decide later what to do with it. The workaround was to derive a PID from a
public `start` event and signal it with `os.kill`, which hands the caller four
races the library can see and they cannot: a child that exits before the first
signal, a PID the operating system has already reused, a set of stream
consumers nobody is draining, and a child left with no one holding it when the
cancellation that should have stopped it goes astray. `SafeCmd.start()` and the
`RunningCommand` handle it returns exist so those outcomes belong to the
library rather than to a caller's signal handler.

#### 13.10.1 Ownership

`SafeCmd.start()` spawns the child and returns before it exits, so the caller
decides what happens next. The handle owns everything that ownership implies:

- the spawned process, reaped exactly once;
- the execution bundle its streams and deadline came from, so a wait's deadline
  is applied without mutating the bundle the child was spawned with;
- the tracking that owns the run's sink bracket and observe-hook tasks;
- the task ownership that reconciles the stdin writer and both stream
  consumers.

Output capture is forced on, because a handle exists so its caller can inspect
the child after the fact and a child whose streams were routed to `DEVNULL`
cannot be asked what it said. A per-stream `False` value inherits the forced-on
shorthand, while an explicit capture policy still controls that stream's
retention. Echo and every other presentation decision remain the caller's. The
handle runs the same sequence `run()` does — the `before` hooks, the
presentation-sink session, and the `plan`/`start`/`settled` events — and runs
the `after` hooks at settlement, because they take the result and there is no
result until the run has one. `_prepare_owned_command` is the shared prefix for
both, so the handle is a second way to own a `run()` rather than a second
implementation of one.

There is deliberately one assembly path. `terminate()` and `kill()` do not
build a result of their own: they stop the child, and the ordinary wait that
follows observes the death and reports the signal that caused it. A second
assembly path would be a second place for the exit code, the exit event, and
the relay diagnostics to be read at different moments.

The exit event and the result report one resource source and deliberately not
the other. The child's own `wait4` measurement is reported: the kernel
attributes it to the PID whenever the wait began, so it describes the child
rather than a window this path chose, and holding the handle does not change it.
`run()` reports that same figure for the same command, so a handle that
reported nothing would make a resource measurement depend on which entry point
the caller happened to use. The aggregate `RUSAGE_CHILDREN` delta is the one
left unmeasured, and the reason is singular to this path: that figure is a
window measurement, and measuring it late would describe a different window
than the one it claims. `resource_usage_for` is therefore called with no
before-spawn snapshot, which selects the child's own figure and leaves the
fallback unreachable. Where no direct figure exists the event and the result
both say `unavailable` rather than reporting zeros that would read as a child
that consumed nothing.

#### 13.10.2 Settlement

Settlement happens once. The handle holds the single task that drives a run to
its end, and every operation that needs an outcome awaits that same task rather
than starting a second one. That is what makes concurrent `wait` calls one
settlement with several readers, and it is also what keeps `terminate` from
racing a wait: stopping the child first unblocks the shared task, which then
completes normally and hands every waiter the result.

Because the task is a task rather than a lock held across the wait, a caller
who is cancelled leaves the settlement running, and the next caller awaits the
same task and gets the same outcome — whether that is a result or the error the
first caller never saw. Nothing can deadlock a stop behind a wait with no
deadline. `result` publishes what `wait` returned and never waits itself.

The settlement task carries no deadline at all. It waits for the child, and the
child only ends early because some caller stopped it, so what `wait` applies is
a deadline on *its own* await of the shared task: `wait(timeout=...)` bounds
one caller's wait, not the handle's. A caller whose deadline elapses stops the
child through the same `SIGTERM`, cancel-grace, `SIGKILL` path a cancelled
`run()` takes, and the shared task — unblocked by that stop — records the
outcome it produced. No other caller receives that error: one that named a
longer deadline, or none, keeps waiting for the child it was always waiting
for. The stop does end the child for every caller, so a concurrent or later
wait returns the recorded outcome rather than continuing to wait; what the
other callers do not see is the expiry itself.

The deadline is recorded on the settlement before the child is stopped, so the
one settlement can tell that a clock rather than the child ended the run: the
terminal outcome it publishes is `TIMEOUT`, matching the streamed path, while
the exit code the recorded result carries is the real one the signal produced.
The deadline-ran-out caller is then owed its own `TimeoutExpired`, built from
its own deadline and the outcome the settlement drained, so the error reports
the command, the deadline, and the output the child had written before it was
stopped. It reaches the caller whose clock produced it and no other: every later
`wait`, `terminate`, `kill`, or teardown reads the recorded outcome, and a
caller arriving after the child is gone has nothing left for a fresh deadline
to interrupt.

Unlike the streamed `run()` path, no deadline is enforced while the handle is
merely held: the clock a timeout is measured against starts at the `wait` that
asks for one. `start(timeout=...)` is therefore the default deadline for every
`wait()` on the handle rather than a limit on how long the child may live. A
caller that needs a bound while it is not waiting composes one from a
background wait; §13.10.8 states that composition, its observation rules, and
its limits. Because the deadline is applied by the wait rather than carried
into the settlement, it is translated on the one path that drains the run: the
output captured before the deadline is drained exactly once and carried onto
the raised `TimeoutExpired`, exactly as the streamed path does.

A positive deadline that fires *after* the child has exited is not recorded and
does not raise. The settlement can outlive the child, because the drain that
follows the exit waits out an EOF grace that a grandchild holding an inherited
pipe can extend, and a clock landing in that window would otherwise publish
`TIMEOUT` — and skip the run's `after` hooks — for a child that ended on its
own. The caller reads the child's own outcome instead, which is the same thing
the streamed path's exit-wait deadline gives it. A non-positive deadline is
exempt, because that value means "already elapsed" and is required to expire
deterministically.

#### 13.10.3 Control operations

The three control operations are ordered by how much they ask of the child.

- `signal(signal_number)` asks for exactly what was named and takes no view on
  how the child should respond. It does not settle the run: a child sent
  `SIGSTOP`, or sent a signal it ignores, is still the caller's to wait on or
  stop. Delivery is synchronous because `send_signal` is, so there is nothing
  to await.
- `terminate(grace=None)` asks for the cooperative stop: `SIGTERM`, the grace
  period, then `SIGKILL` if the child is still there. The grace defaults to the
  execution context's `cancel_grace`, which is the same window a cancelled
  `run()` allows.
- `kill()` skips the request entirely and compels the child to go with
  `SIGKILL`.

Kill is a separate path rather than the escalation with a zero grace, because
the two answer different questions. A zero-grace escalation still sends
`SIGTERM` first, so a child that dies from it reports `-15` — the signal that
happened to end the child, not the one the caller asked for. A caller who
chooses `kill()` has already decided the child is not to be asked, so `-9` is
what the outcome reports. Both paths reap the child before returning, and both
are idempotent: a second call reports the recorded outcome and delivers
nothing, so a stop coordinated from two places cannot reap the child twice or
build a second result that disagrees with the first.

Every path stops the process before the caller reconciles its stream tasks,
never after. Cancelling a stream consumer while the child is still writing
would turn a clean shutdown into a broken pipe, and a cancellation landing
mid-drain would leave consumers nobody holds.

#### 13.10.4 Cancellation and teardown guarantees

Every control path runs shielded. The shield is what makes teardown a guarantee
rather than a best effort: a cancellation arriving mid-grace — a task group
tearing down the block that owns the handle, say — must not leave a child
running with nobody holding it. The helper waits through the cancellation, and
the caller's cancellation is re-raised afterwards.

Leaving an `async with` block settles the handle on every exit, and never
suppresses the block's own exception. Stopping and settling are separate
guarded steps rather than one, because a cancellation arriving during the stop
would otherwise skip the settle entirely: the child would be reaped while
`result` stayed `None` forever, leaving a handle that reports nothing about a
child it has already dealt with. Reaping without settling is half-ownership,
which is the state this ordering exists to prevent. A teardown failure is
raised only when the block itself succeeded, since otherwise it would replace
the error that caused the exit; it is recorded on the run's event stream either
way.

Each step runs through `_run_shielded_step`, the refinement of
`_shielded_cleanup` that *reports* how a shielded step ended instead of raising
it. The distinction it preserves is the one the policy above depends on: a
cancellation and an ordinary failure are owed different treatment, so a step
returns which of the two it absorbed, and the handle weighs the stop's result
against the settle's before deciding what the caller is owed. Deciding inside
the helper would settle the question too early — the stop's outcome must be
known before the settle's failure can be ranked against it — and raising there
would abandon the settle, which is exactly the half-owned handle the ordering
exists to prevent. A cancellation is taken from the first step that absorbed
one, because the request that arrived is the one the caller is owed and a
second is a repeat of it.

Because capture is forced on and the drain is the same one `run()` uses, a
terminated or killed child still reports what it wrote before it ended.

#### 13.10.5 Signalling on an unsupported platform and after exit

`signal()` distinguishes two refusals, because the caller's remedy differs.

A platform that cannot deliver a caller-named signal is a limitation no retry
can fix. The Windows proactor transport asyncio uses for subprocesses accepts
only its own terminate and kill pairs, so a caller-named signal number has no
route to the child; everywhere else `send_signal` is `os.kill`. That condition
raises `UnsupportedSignalError`, carrying the signal that was asked for and the
platform that declined it. A caller on such a platform has to reach for
`terminate` or `kill`, which use the platform's own signals.

A child that has already exited is an ordinary racing outcome rather than a
misuse, because a caller coordinating several signals cannot avoid racing the
child's own exit. That condition raises `SignalAfterExitError`, a
`ProcessLookupError` subclass carrying the child's exit code and the PID it
belonged to — and nothing is delivered. Subclassing `ProcessLookupError` is
what keeps a caller who already tolerates a lost process working once the
handle names the condition.

The exit code that refusal carries is established two ways, and the handle
needs both. A child that exited *before* the call is a zombie until its owner
reaps it, so `returncode` still reads `None` while the status is right there to
be observed — the handle reads it without collecting it, leaving the reap to
the thread that owns it. A child reaped *concurrently* is the harder half: once
the status has been collected the kernel has no child at that PID, so nothing
can be observed about how it ended, and detection has to come from the delivery
itself.

Three mechanisms do that, and they cover different collectors. The first is the
guard's kernel question: `send_signal` asks the kernel whether this owner still
has a waitable child, so a refusal does not depend on the code having been
published first. The second is that the guard and the kill are taken together
under the same lock the reaper publishes under, which makes the window between
the collection and the recorded status unreachable rather than narrow. The
reaper reaches the lock having already waited for the child *outside* it, so
the locked section is a few instructions long and never spans the child's
lifetime. A delivery to a healthy child therefore takes the lock freely; only a
delivery arriving while a collection is in flight waits, and what it waits for
is the publication rather than the child.

The third exists because the first cannot be asked everywhere. A platform
without the non-reaping probe has no way to read a zombie's ending at all, so
the guard collects instead: it calls the same non-blocking
`wait4(..., WNOHANG)` the probe-less reap polls with, under the same lock, and
a child that has exited is reaped and its code published *before* the refusal
is raised. The refusal therefore still carries the child's own exit code, which
is the promise that separates this refusal from a bare race — an unwaited child
that exited while its handle was merely held is reported with how it ended, not
with the `-1` placeholder. A child that is merely running answers `WNOHANG`
with nothing collected, so the delivery proceeds and a live child is signalable
as before. The collection also disarms the guard: the code is published before
the lock is released, so every later delivery refuses without touching the
kernel. Nothing can be collected twice, because both the guard and the reaper
take the lock first and whichever arrives second finds the code already
published.

How the reaper waits for the child outside the lock depends on what the
platform can say. Where a non-reaping probe exists — `os.waitid` with `WEXITED`
and `WNOWAIT`, consuming nothing — the wait is a blocking call and the lock is
entered exactly once, after the child is already a zombie. Where it does not,
the reap becomes a poll: the child is collected with `wait4(..., WNOHANG)`
*under* the lock, which cannot block, and a poll that finds nothing is retried
after a capped backoff with the lock released between attempts. The guarantee
is the same on both routes, and reaching it a different way does not weaken it:
the lock is held for one non-blocking syscall plus the publication, never
across the child's lifetime, so a delivery to a live child is never made to
wait on a reap. Releasing the lock between polls is safe because a child that
has not been collected is running or a zombie, and neither state frees its PID
for reuse — only the collection does that, and the collection publishes before
the lock is released.

That second route is not hypothetical. CPython exposes `wait4` on macOS while
guarding `os.waitid` behind `!defined(__APPLE__)` in 3.12, so a macOS host on
Python 3.12 takes it; the exclusion is gone in 3.13. The route is therefore
covered by its own tests against the same guarantees, driven by switching the
platform question rather than by skipping: one proves the fallback still reaps
the child and attributes its resource usage, one proves a delivery arriving
during the fallback's collection waits for the publication and is then refused
with the child's own code, and one proves a delivery to a live child is not
made to wait on the fallback's reap. The last of these is what fails if the
fallback is ever "simplified" into a lock held across its own waiting. The
guard's own collection is covered the same way: a delivery to a child that
exited before anything waited on it is asserted to report that child's exit
code, and a delivery to a live child on that route is asserted to land and to
be reaped with the signal's negation.

That wait is also what the refusal reports. A delivery that waited reads a
`returncode` the reaper has already written, so `SignalAfterExitError` carries
the child's own exit code. A child collected outside the handle's
synchronization — by a caller's own `wait`, or by a foreign reaper the backend
cannot see — leaves nothing for the handle to read, and that is the one case
where a refusal falls back to the `-1` placeholder: no code was ever
established. The placeholder is a declared limitation rather than a silent one,
and it is confined to refusals whose collection the handle did not own.

What remains is the gap between the guard's question and the kill for a child
collected by code the library does not control: that is the same irreducible
race `Popen` documents between its own liveness check and its own kill. Within
the handle's own reap the gap is closed, because the collector must take the
lock the delivery holds; outside it, the library cannot serialize against code
it does not own. The handle catches either refusal and reports the code the
reaper published, which is why the backend does not suppress the error the way
`Popen.send_signal` does. A backend that swallowed it would make the handle
claim a delivery to a process that no longer exists.

The platform is checked before the child's state, so a caller on a platform
that cannot deliver the signal at all learns that, rather than being told the
child happened to be gone. Only one of the two refusals is actionable: a caller
told the child had exited gives up, while a caller told the platform cannot
take the request knows to reach for `terminate` or `kill` instead.

`terminate()` and `kill()` take the opposite view of an already-exited child:
that is a no-op which reports the recorded outcome, because a caller stopping a
child has no use for a refusal.

For screen readers: The following state diagram shows the lifecycle of a
`SafeCmd.start()` handle. There is no separate creation state to observe: the
handle exists because `start()` spawned the child, so the first state is the
child already running. From there a signal leaves the handle running — it is
delivered, or it is refused and nothing changes — while a wait starts the
settlement that will end in a published `CommandResult`. `terminate()` and
`kill()` stop the child directly, and the exit from an `async with` block and a
cancellation converge on the same state; a timeout converges on it too, through
the existing timeout termination path. Termination is the shared SIGTERM,
cancel-grace, and SIGKILL sequence a cancelled `run()` uses — a child that
obeys the SIGTERM ends the settlement there, while one that ignores it is
killed once the grace expires — and both routes then publish the settled
record. Once the run is reconciled and its result published, the handle is
closed: no work it owns is outstanding, and every later wait or stop reports
the recorded outcome rather than starting again.

```mermaid
stateDiagram-v2
    [*] --> Running: SafeCmd.start() spawns the child
    Running --> Running: signal(signal_number) delivered
    Running --> Running: SignalAfterExitError or UnsupportedSignalError
    Running --> Running: await wait() starts the settlement
    Running --> Completed: the child exits on its own
    Running --> Cancelling: terminate(), kill(), async with exit, or cancellation
    Running --> TimedOut: a wait's deadline expires
    Cancelling --> Terminated: the stop the caller asked for — SIGTERM then SIGKILL, or SIGKILL alone
    TimedOut --> Terminated: existing timeout termination path
    Terminated --> Completed: the settlement records how the child ended
    Completed --> Closed: the run reconciled, CommandResult published
    Closed --> [*]
```

*Figure 25: Lifecycle of a `SafeCmd.start()` handle from creation through
waiting to completion, timeout, or control-driven termination.*

For screen readers: The following sequence diagram shows one handle stopping
and then settling a cooperative child. The caller starts the child, receives a
handle, and leaves the child running for as long as it chooses. When the caller
calls `terminate()`, the handle sends SIGTERM and arms a grace window: a child
that obeys the signal ends the stop there, while one that ignores it is sent
SIGKILL once the window expires, so termination is the escalation rather than
the pairing of two separately requested signals. The wait that follows observes
the death, and its result is handed back from `terminate()` itself as the
handle's one `CommandResult`. Every later `wait()` on the same handle reports
that same result rather than building another.

```mermaid
sequenceDiagram
    participant Caller
    participant SafeCmd
    participant Handle as RunningCommand
    participant Settlement
    participant Process as Child process

    Caller->>SafeCmd: start(output, timeout, context, stdin)
    SafeCmd->>Process: spawn subprocess
    SafeCmd->>Handle: own the run
    SafeCmd-->>Caller: RunningCommand
    Note over Caller,Process: the caller keeps the child for as long as it needs
    Caller->>Handle: terminate(grace=None)
    Handle->>Process: SIGTERM
    Note over Handle,Process: within the grace, then SIGKILL if it expired
    Handle->>Settlement: await the wait that observes the death
    Settlement->>Settlement: reconcile consumers, build one CommandResult
    Settlement-->>Handle: publish result
    Handle-->>Caller: CommandResult
    Caller->>Handle: wait()
    Handle-->>Caller: the same CommandResult, nothing redelivered
```

*Figure 26: Sequence of a handle owned through `SafeCmd.start()`, from spawn
through `terminate()` to the single published `CommandResult`.*

#### 13.10.6 Observing control operations

A control operation's outcome does not survive in the settled `CommandResult`,
which reports how the child *ended* rather than what was *done* to end it. The
code narrows the question but does not answer it: a graceful stop reports `-15`
where a forced escalation reports `-9`, so the child's own end can be read,
while everything *around* that end stays invisible. A stop refused because the
child was already gone leaves a status indistinguishable from one the child
chose for itself, and nothing in the code says how long the stop took or
whether the grace window was exhausted to get there. Control observation exists
to say which of those happened.

Because the outcome is a fact about one child and one run, it travels on the
event. `ControlEvent` carries the closed `operation` and `outcome`, the measured
`duration_s`, and the run's `exec_id` where the handle safely provides one, the
`signal_number` where one was asked for, and the child's `pid` where the
handle had one. A caller registers a `ControlHook` through `observe_control`,
which returns a context-local registration handle; with no hook registered,
starting a measurement returns immediately, so an unobserved run pays no clock
read and allocates nothing.

Emission is fail-open, and that is the load-bearing property rather than a
courtesy. A control operation has a job to do — the child has to be signalled
or stopped — and an observer that raises must not be able to prevent it, nor to
replace the refusal the caller is owed with an observer's own error. A raising
hook is reported at `WARNING` and the remaining hooks continue; a hook that
returns a value rather than `None` is reported the same way, and an accidental
coroutine is closed so an incorrectly declared async hook cannot leak a
never-awaited warning. Neither can interrupt the cleanup the operation is
performing.

The same reasoning that closed `ExecPhase` to pump routing
([ADR-008](adrs/adr-0008-rust-pump-observation-channel.md)) closes it here.
The channel is separate because `ExecEvent` consumers match their phases
exhaustively and their hook exceptions propagate, so a new phase would start
raising inside code that was correct when it was written. A caller who does not
register a control hook sees no behavioural change at all. The decision itself
is recorded in [ADR-019](adrs/adr-0019-control-observation-channel.md).

The span needs no new channel, and must not get one. A control operation is
part of its run's story rather than a run of its own, so it is recorded as a
span *event* on the execution span the run's `TracingHook` has already opened,
keyed by the run's `exec_id`. That is why the join is a recorder function
rather than a control span: the span's lifetime is the execution's, and an
operation can complete after the run has settled — a `kill()` on a child that
had already exited, or a stop whose reaping outlives the run's own span — so a
self-owned control span would either outlive the execution it describes and
report a duration the run never had, or have to be parented across two channels
to be placed correctly. Those are the same two objections
[ADR-010](adrs/adr-0010-rust-pump-hop-span.md) raised for executor-hop spans,
and they resolve the same way.
`TracingHook.record_event_on(exec_id, name, attributes)` is the seam;
`record_control_events(hook)` is the join. Two registrations are needed and
both are explicit. The projection itself — the bounded attribute set, and the
drop for an unknown or settled token — lives in
`cuprum/adapters/_tracing_control_join.py`, alongside the sibling `_tracing_*`
modules that `TracingHook` mixes in; `cuprum/adapters/tracing_adapter.py`
re-exports the join.

Bounded metrics are projected separately by `ControlMetricsHook`.
`cuprum_control_operations_total` and
`cuprum_control_operation_duration_seconds` carry exactly the closed
`operation` and `outcome` labels, and `cuprum_control_refusals_total` carries
only `operation`, so a stop the handle never delivered is countable on its own.
The label set is re-validated against the enums at emission rather than trusted
from the annotation, because `ControlEvent` is dataclass-constructible with any
string in either field. The PID is the one field that reaches the event and the
span event but never a label: its domain is unbounded, and a recycled PID would
fold two unrelated children into one series.

Refusal is a first-class outcome rather than an inference from a missing
delivery. The two refuse for opposite reasons — a platform with no route to a
caller-named signal is a limitation no retry can fix, while a child that has
already exited is an ordinary racing outcome — so `ControlOutcome` distinguishes
`REFUSED_UNSUPPORTED` from `REFUSED_EXITED`, and each is paired with the
public error the caller receives. `_TerminationOutcome` carries a fourth fact,
`refused`, which the stop helpers in `cuprum/_process_lifecycle.py` never set:
they cannot tell a delivery the platform would not make from a child that had
already gone, because both reach them as the same `ProcessLookupError`. Only
the child's own status separates them, and the handle reads that — one caller
that can weigh the two against each other rewrites it.

#### 13.10.7 Module boundaries

The handle is a package rather than a single module, split by responsibility
the way the subprocess execution path is split by lifecycle concern:

- `cuprum/_process_handle/state.py` owns `RunningCommand`, the text-result
  specialization of `_OwnedCommandHandle`: its public `wait` and `result`
  annotations and the text settlement plan. It delegates the question of how
  the run ends rather than answering it locally.
- `cuprum/_process_handle/base.py` owns `_OwnedCommandHandle`, the lifecycle
  both public handles share: the process record, the one settlement, the
  control operations, the optional stop hook a live byte handle uses to release
  its queues, and the shielded `async with` teardown. It is the one place a
  stop or a signal is implemented, so the text and byte handles cannot drift.
- `cuprum/_process_handle/settlement.py` owns the single settlement: the one
  task that drives a run to its end, the record it produced, and the rule
  deciding which caller hears about a deadline. It is generic over the result
  type, so both handles share it. It is held by the handle rather than derived
  from it, because the state that matters — which task is driving the run, what
  it produced, and whether it has run at all — is exactly the state that must
  not be duplicated.
- `cuprum/_process_handle/tasks.py` owns the spawn seam: `_HandleRun`, the
  deadline-stripping `_build_handle_execution`, and `_start_handle_run`, which
  spawns the child, emits its `start` event, attaches the run tasks, and
  reclaims the child if either step raises. A `start` event whose synchronous
  observe hook raises is the immediate hazard, since the child is already
  running and the caller is about to be told the start failed; a failure while
  the run tasks are attached is the quieter one, because it leaves a child
  nobody is driving — no stdin writer, no consumers to drain its pipes — which
  is why the attach sits inside the same guard rather than after it.
  `_HandleRun.default_timeout` carries the deadline `start()` resolved, because
  the bundle cannot hold it without the spawn path acting on it;
  `RunningCommand.wait` consults it whenever the caller supplies no deadline of
  their own.
- `cuprum/_process_handle/control.py` owns signal delivery and termination, and
  is where the ordering of the platform and child-state checks lives.
- `cuprum/_process_handle/coordinator.py` owns waiting, settling, and the
  reconcile hooks: the one convergence point every route to the end passes
  through. A byte run supplies a hook that releases its live queues before the
  drain and its output transports after it.
- `cuprum/_process_handle/results.py` owns result assembly: the shared fields
  every handle result carries, and the overloaded `_assemble_handle_result`
  that narrows a settled payload to `CommandResult` or `BytesCommandResult`.
- `cuprum/_process_handle_errors.py` owns the two refusals and the platform
  predicate, beside the error that reports when it declines.

The idle monitor is armed when the handle starts waiting rather than at spawn,
so the time a caller spends holding a handle without waiting is not counted as
the child's silence. It is not detached from the execution bundle, and that is
load-bearing in the other direction: the monitor's presence is what decides
whether the child's streams are piped at all, so detaching it would change how
the child is wired.

#### 13.10.8 Bounding a held handle's lifetime

The handle enforces no deadline while it is merely held. A caller that needs
one composes it from the wait the handle already provides, rather than asking
the library for a second lifetime mechanism. The composition is stated in
[ADR-033](adrs/adr-0033-owned-handle-lifetime-budget.md) and published as an
executable recipe in the users' guide.

The caller samples an absolute monotonic deadline *before* awaiting `start()`,
so the budget includes admission, spawn, the `start` event, and task
attachment. It then creates one named background task whose coroutine reads the
remaining budget when it starts:

```python
async def _watchdog_wait() -> CommandResult:
    return await handle.wait(timeout=max(0.0, deadline - time.monotonic()))


watchdog = asyncio.create_task(
    _watchdog_wait(),
    name="owned-handle-lifetime-watchdog",
)
```

The budget is read at coroutine start, not when the task is created: a task may
wait for its first scheduling step, and computing at creation would overstate
the remaining budget by that delay and let the run overshoot the deadline.

The watchdog is an ordinary per-caller wait. Its expiry stops the child down
the existing `SIGTERM`, cancel-grace, `SIGKILL` path, drains the streams once,
records the `CommandResult`, and raises `TimeoutExpired` to the watchdog task.
Nothing about the settlement, the stop serialization, the process-group policy,
or the terminal-outcome reporting changes. The watchdog must not be cancelled:
cancelling it cancels only that caller's await of the shared settlement, which
is shielded and keeps the child running.

Expiry is observed twice, and the two observations are deliberately separate.
The recorded `CommandResult` carries the real exit code the stop produced and
the drained output. The one `settled` event carries `terminal_outcome` of
`timeout`, and the `exit` event is retained because the child was reaped
through the ordinary path. The handle path emits no ancillary `timeout` event
and writes no `cuprum.timeout` record; those belong to the streamed paths. A
later `wait()`, `terminate()`, `kill()`, or context exit reads the recorded
result, and a concurrent unbounded `wait()` receives that same result rather
than the expiry. A positive deadline that fires after the child exited is not
recorded as a timeout: the watchdog completes with the child's own outcome. A
natural exit and an explicit stop likewise settle the child, so the watchdog
completes with the recorded result instead of raising; if the stop and the
watchdog wake together, the composition may reap the interaction after the stop
was delivered, and the recorded result remains authoritative.

The zero clamp is the one exception to those natural-outcome guarantees. A
watchdog that starts at or after the deadline passes a non-positive timeout,
and §13.10.2 requires that value to expire deterministically even when the
child has already exited. That watchdog raises `TimeoutExpired`; the recorded
result is still readable, and the guarantees above describe a watchdog that
starts with a positive remaining budget.

The composition's precedence is cancellation, then the lifetime
`TimeoutExpired` (with a concurrent block error chained as its cause), then the
block error, then any other watchdog failure. Within the block outcomes, a
context-exit failure outranks an interaction that ended as cancelled, in either
ordering. A context exit's `CancelledError` with no new caller request is a
teardown outcome rather than a caller cancellation, and a failure the
interaction raises while unwinding outranks that teardown cancellation. A
caller cancellation remains above every block outcome. A foreground
`wait(timeout=...)` is an interaction operation: if it expires first, its own
`TimeoutExpired` is the block error, and a watchdog that completes without
expiring joins the interaction rather than reaping it so that expiry is
delivered; if the watchdog's own expiry wins the race, the recorded result is
authoritative. The interaction must finish once the child has settled, and the
cancellation- resistant join means a caller that cannot guarantee this must
bound it itself. The watchdog is joined with a shield-retry loop before any of
those is raised, so its exception is retrieved and no unobserved task failure
survives the scope. The interaction is cancelled before the context is left
when the watchdog expires or the caller cancels, and joined after it. Neither
the context exit nor the outer cancellation handler cancels it a second time,
so a cleanup that awaits the child's settlement cannot delay the stop until the
deadline or be interrupted while it is still unwinding. A caller cancellation
still reaches the caller after both tasks are joined, including when it
coincides with the interaction finishing as cancelled: a `Task.cancelling()`
count sampled before the join is the witness, because the surfaced
`CancelledError` alone cannot distinguish the two sources, and a count the
caller already kept is history rather than a new request; a caller that catches
`CancelledError` and continues must clear the count with `Task.uncancel()`. A
kept interaction that ends on its own as cancelled is an outcome, not a
successful value.

The budget is spawn-inclusive but not a hard wall-clock bound. Expiry begins
cleanup, and the run can overshoot by the cancel grace, the uncapped direct
reap, the one-second owned-group settlement cap, the 0.25 s capture EOF grace,
the stdin writer's reclaim budget, and loop scheduling. `INHERIT` never signals
a group, so a pipe-holding descendant can survive expiry and only the EOF grace
bounds the wait. `OWN_GROUP` reaches descendants that remained in the group,
retains both PGID-reuse windows described in
[ADR-021](adrs/adr-0021-process-group-ownership.md), and remains unavailable on
Windows.

Ownership and session leadership are one decision in this release because
`_ownership_spawn_kwargs` maps `OWN_GROUP` to `start_new_session=True` and to
nothing else. The child therefore leads a new POSIX session and inherits no
controlling terminal: `/dev/tty` and terminal signals are unavailable until it
acquires one with `TIOCSCTTY`, and neither `SIGINT` (sent to the foreground
process group) nor a hang-up's `SIGHUP` (sent to the session leader) reaches
anything it owns. A descendant reclamation the caller wants without that
detachment is not expressible through the policy; `setpgid(0, 0)` would create
a group without a session, and is deliberately unused. The users' guide states
the trade-off as a capability choice, and
[ADR-021](adrs/adr-0021-process-group-ownership.md) records that the coupling
was accepted with the option rather than reviewed as a separate decision.

[Proposed ADR-038](adrs/adr-0038-containment-and-workload-lifetime-boundaries.md)
explains how a future held launch would let a caller verify placement before
execution and account for surviving work independently of command settlement.

### 13.11 Owned live byte-stream handle

`SafeCmd.start()` keeps a child alive but exposes its output only after the run
settles. `SafeCmd.start_bytes()` is the live counterpart: it returns a
`RunningBytesCommand` whose two streams can be consumed incrementally as bytes
while the child is running, with the same owned process, stdin writer,
supervisor, and settlement guarantees. The decision and its rejected
alternatives are recorded in
[ADR-032](adrs/adr-0032-owned-live-byte-streams.md); the module boundaries this
section describes follow
[ADR-007](adrs/adr-0007-subprocess-execution-module-boundaries.md), and the
live queue is deliberately distinct from the presentation queue of
[ADR-040](adrs/adr-0040-default-bounded-presentation-delivery.md).

#### 13.11.1 Ownership and reuse

`start_bytes()` is a second `start`, not a second implementation of one. It
enforces the allowlist, defaults the execution context, resolves the default
wait deadline, accepts a `StdinSource`, reuses `_prepare_owned_command`, the
spawn and announcement in `_start_handle_run`, the partial-attachment reclaim,
the stop lock, the control operations, and the single-settlement rule. It
differs in exactly four resolved inputs:

- capture defaults on and the run is marked `capture_bytes=True`, so the
  settled result is a `BytesCommandResult` carrying the child's bytes; an
  explicit `capture=False` or per-stream opt-out is honoured, and both streams
  still use library-owned pipes so the live readers are always fed;
- the caller-supplied `on_line` observer is rejected before the spawn, because
  a live byte consumer and a line observer would give one stream two
  contradictory presentation contracts;
- a non-pipe stdout or stderr target is rejected, because a handle reads both
  streams through parent-side pipes;
- one live sink per stream is attached to the existing single consumer.

`RunningBytesCommand` and `RunningCommand` share an internal base that owns
`pid`, `exec_id`, `signal`, `terminate`, `kill`, `__aenter__`, `__aexit__`, and
the stop/settle arbitration in `cuprum/_process_handle/settle.py`. The public
text class keeps its own `wait`, `result`, and every existing annotation; the
byte class re-types `wait` and `result` to `BytesCommandResult` and adds
`stdout` and `stderr`. Ownership transfer is explicit at the call site rather
than selected by a flag on one class.

The handle does not add an execution phase and does not widen `LineEvent`. A
registered line observer still receives decoded lines during a byte run,
because observation and capture are independent channels; only the
*caller-supplied* `on_line` is refused, exactly as `run_bytes()` refuses it.

#### 13.11.2 Readers and byte events

Each stream is a `ByteStreamReader` over a per-stream queue. Iterating a reader
yields `ByteChunk` values:

- `stream` names `EchoStream.STDOUT` or `EchoStream.STDERR`;
- `data` is the child's bytes for that chunk, untouched;
- `sequence` is a zero-based per-stream counter, so order can be asserted
  without relying on read sizes.

Per-stream order is the only order promised. Chunks are the parent's reads, not
the child's writes, so a consumer must not infer protocol record boundaries
from them. There is no total cross-stream order: the two pipes are drained by
two tasks, and the event loop may interleave them arbitrarily.

A reader reaches its own end independently of the other stream and of the
process, except for one platform limit: Windows' asyncio named-pipe transport
does not report a pipe closed by a still-running child as end-of-stream, so the
early-close case is POSIX-only and a Windows reader sees `EOF` when the child
or the last pipe holder exits. `wait_eof()` waits for the producer-side
terminal status and returns the `StreamClosure`; `at_eof` reports whether that
status is `EOF`; `closure` reports the terminal status, or `None` while the
reader is live. `capacity_waiting` reports a `put` parked with no space on this
stream's queue, which is the only direct evidence of an outstanding
backpressure wait; a full queue alone is not, because a read can end exactly at
the bound. It clears when the consumer frees space, not when the notified `put`
resumes. `aclose()` stops one reader without touching the other, the child, or
the capture.

`StreamClosure` has four members. `EOF` means the drain observed the empty read
and no byte was discarded. `READER_CLOSED` means the consumer closed the
reader; queued items are discarded and later live chunks are dropped from the
reader while capture continues. `TRUNCATED_BY_SETTLEMENT` means settlement
began before the reader reached a clean end. `FAILED` means the drain or the
supervisor failed, and both iteration and `wait_eof()` raise `LiveStreamError`,
chained to the original cause — except that iteration calls started after
`aclose()` has closed the reader stop normally. A call already waiting for a
chunk when the failure is published raises, as `wait_eof()` does.

`EOF` and `TRUNCATED_BY_SETTLEMENT` drain queued items before iteration stops.
`READER_CLOSED` discards them, as does closing the reader after another
terminal status is published, which keeps that status. `FAILED` takes
precedence over pending items: a protocol consumer must see the failure rather
than a silently shortened stream. The first terminal state is final, so
`FAILED` is published only when it is the first state reached; a later failure
is retained for settlement and never rewrites a reader's closure.

#### 13.11.3 Lossless observation queue

The queue is deliberately not `BoundedDelivery`. Presentation and observation
have opposite saturation policies: a blocked presentation sink must not stall
the run, so `BoundedDelivery` drops and reports; a live observer is part of the
run's contract, so its queue applies backpressure instead.

- Capacity is accounted in actual payload bytes.
- A `put` that cannot fit waits for capacity; it never drops a byte while the
  reader is live.
- A chunk larger than the capacity is split into ordered pieces, each of which
  waits for space, so the bound holds even when a single read or a producer's
  chunk exceeds it.
- Terminal state is out of band. A reader can observe EOF while queued items
  remain, and iteration then drains those items before stopping.
- `release()` wakes a blocked `put` and makes a later chunk that does not fit
  discard rather than block. It is used for `READER_CLOSED` and for settlement.
- A failure is stored out of band and outranks pending items. The *first*
  terminal state is final, so a failure that arrives after `EOF`,
  `READER_CLOSED`, or `TRUNCATED_BY_SETTLEMENT` was published is recorded for
  the run's settlement without rewriting what the reader observed. A reader
  told a clean end is not then told it failed, and a closed reader is not owed
  bytes its consumer refused.

The read size of a byte run is capped at
`min(configured_read_size, max_buffered_bytes)` through `_StreamConfig`, so a
normal read fits one reservation. The split path remains the correctness
mechanism for a chunk the transport returns larger than the cap or for a queue
whose bound a caller set below the read size.

`max_buffered_bytes` covers queued live bytes only. It does not cover the
capture policy's retention, the chunk currently being written to the queue, the
transport buffers, or the operating system's pipe buffer. A caller who also
enables a full capture therefore retains up to the capture policy's own bound
in addition to this one.

#### 13.11.4 The single drain and the byte tap

The live tap travels on `_StreamConfig`, so a byte run and a text run call the
same consume entry points with the same argument counts. The drain's single
fan-out invokes the tap before the line feeder. A chunk is therefore handled in
one order by one task: capture first, then echo, then the byte tap, then line
decoding and line observation. Composing the tap into the line feeder as well
would deliver every chunk to the live queue twice, which is why the feeder only
decodes. Capture and echo failures keep their existing meaning: a capture
*storage* failure stops further writes and reports `storage_failed` without
ending the run, any other exception raised by the capture sink stops the drain
and the run, and an echo failure follows the configured broken-pipe policy. A
byte-tap failure is a queue-internal invariant failure and is reported as
`FAILED`; it cannot silently drop a chunk.

EOF is a separate, synchronous `on_eof` hook on the drain. It is called only
when the read loop observes the empty read, and before `_finish_drain`
finalizes the capture. It is deliberately not called when a read is cancelled,
when a chunk's delivery fails, or when a preserving line-stream finalization
runs, so a cancelled drain never claims EOF. The hook only *notes* the end: the
reader's terminal state is published when the drain task completes
successfully, so a finalization failure publishes `FAILED` instead of leaving a
reader with an EOF it observed before the failure.

#### 13.11.5 Supervisor and settlement

Each byte drain also publishes its own task's failure as soon as it happens,
without waiting for settlement to start: a reader that is iterating a live
stream has not called `wait()`, so a late `FAILED` would otherwise suspend it
forever. The settlement task is also the supervisor. It races the child's exit
against the stdin writer and both stream consumers through
`_await_exit_or_writer_failure`, so it inherits the fixed rendezvous
precedence: a settled exit wins, then the stdin writer, then stdout, then
stderr. An early consumer failure cancels the exit wait, whose cancellation
handler terminates the child, and the failure is published as a
`LiveStreamError` on that reader and propagated through settlement. A producer
failure remains a `StdinSourceError`. A child that closes its stdin early
remains a non-fatal observation.

Settlement releases both queues *before* it waits for the child. A blocked
`put` wakes and stops waiting; a chunk that still fits is enqueued, and only
the remainder is discarded and counted while capture continues. Releasing
before the exit wait is what stops a stalled consumer from keeping the child
alive: a full queue blocks the drain, the full pipe blocks the child, and the
exit the wait is for would never arrive.

A drain that fails while the child is still running publishes `FAILED` on its
queue from the task's own done callback and records a stop request. The handle
binds that request to the run's stop lock, so the child is stopped and reaped
without waiting for a caller to ask for an outcome; settlement awaits the same
task before reconciling.

The remaining settlement steps run under one shield:

1. Reconcile the run's tasks with the ordinary capture EOF grace. A drain that
   reaches EOF publishes `EOF` when nothing was discarded, otherwise
   `TRUNCATED_BY_SETTLEMENT`; a drain that does not reach EOF is finalized as
   `TRUNCATED_BY_SETTLEMENT`.
2. Release the child's output transports and close the delivery worker.

If reconciliation discovers that a consumer task ended with a non-cancellation
exception, every failed stream's reader is published as `FAILED` and the run
settles with the chained `LiveStreamError` rather than reporting a successful
result. The error the settlement raises keeps stdout-first precedence, while
each failed reader reports its own cause. A drain failure therefore cannot hide
behind a short capture, and a failure cannot leave a clean `EOF` observable.

The handle keeps the existing deadline rule: `wait(timeout=...)` bounds one
caller's wait, stops the child on expiry, and raises `TimeoutExpired` carrying
the bytes drained before the deadline. The settlement task itself carries no
deadline. `start_bytes(timeout=...)` supplies the default for every `wait()`.

Every owned reader and writer is settled. Repeated cancellation is absorbed by
the same shield as the text path, so a second cancellation cannot skip the
reconciliation or the transport release. No task is abandoned: the two drains,
the stdin writer, and the settlement task are either awaited, cancelled and
gathered, or reclaimed by the attachment failure path.

#### 13.11.5a A bounded, supervised teardown

The shielded teardown above has no ceiling, and for the reap that is not an
oversight: a child the kernel holds in uninterruptible sleep receives `SIGKILL`
only when its kernel wait finishes, so no bound on the child exists to apply.
What can be bounded is the caller's part of the wait, and
`ExecutionContext.teardown_timeout` does exactly that for a live byte handle.
The decision and its alternatives are recorded in
[ADR-037](adrs/adr-0037-bound-a-live-byte-handles-teardown-for-its-caller.md).

The bounded path is `_settle_teardown_bounded` in
`cuprum/_process_handle/settle.py`. It runs `_settle_teardown` — the same two
shielded steps and the same `_arbitrate` rule — inside one task, and awaits
that task through `asyncio.wait` against a single absolute deadline. One task
and not two, because a bound expiring between the stop and the settle would
skip the settle; one deadline and not one per turn, because a cancellation that
arrives and resumes must not renew the budget. `asyncio.wait` is the primitive
because it returns a pending set without cancelling it, which is what makes the
wait a supervision rather than a cancellation.

When the deadline expires, `cuprum/_teardown_supervisor.py` takes ownership: it
retains the task in a module-level strong reference set — the event loop holds
only a weak reference, so an unretained task could be collected mid-reap — and
attaches a done callback that retrieves the outcome and records how the
teardown ended on the `cuprum.lifecycle` logger. The handoff itself is reported
once on the `teardown_error` observe event with `operation="reap"`, which is a
member of the bounded operation set the metrics adapter labels from.

Two properties follow from reusing `_settle_teardown` rather than restating it.
The bounded and unbounded paths cannot drift apart in their arbitration, and
the child is reaped by the same task the unbounded path awaits, so the handoff
changes who waits and not who reaps. The default path is untouched: with the
field left `None`, `RunningBytesCommand.__aexit__` delegates to the shared base
and nothing in this section runs.

#### 13.11.6 Module boundaries

- `cuprum/byte_streams.py` owns the public vocabulary: `ByteChunk`,
  `StreamClosure`, and the re-exported reader.
- `cuprum/_byte_stream/byte_queue.py` owns the lossless, byte-bounded queue and
  its terminal state.
- `cuprum/_byte_stream/reader.py` owns `ByteStreamReader`, the iterator,
  closure, and capacity-wait surface over one queue.
- `cuprum/_byte_stream/wiring.py` builds the per-stream taps the stream spawn
  attaches, and owns the read-size cap decision.
- `cuprum/_byte_stream/owned_start.py` owns `start_bytes()` and the spawn that
  reuses the text handle's preparation.
- `cuprum/_byte_stream/handle.py` owns `RunningBytesCommand`.
- `cuprum/_byte_stream/settlement.py` owns the bytes result assembly, the
  settlement release point, the late-failure reconciliation, and the transport
  release.
- `cuprum/_process_handle_errors.py` owns `LiveStreamError`, beside the signal
  refusals, so the public facade can re-export it without importing the byte
  package.

The core stream modules were split to stay inside the 400-line ceiling, along
the seams the byte work exposed rather than around it: `cuprum/_stream_tap.py`
owns the per-stream tap record and the chunk and EOF callback types,
`cuprum/_stream_drain_loop.py` owns the drain state, read loop, and per-chunk
fan-out, and `cuprum/_stream_spawn_types.py` owns the records a run resolves
before its consumers exist. `cuprum/_process_handle/base.py` holds the
lifecycle the two public handles share, so neither reimplements a stop, a
signal, or the shielded teardown. `cuprum._streams` and
`cuprum._subprocess_streams` re-export the moved names, so the existing import
paths and test seams keep working.

[event-parity-guide]: developers-guide.md#proving-event-parity-across-hooks-and-output-modes

## 14. Benchmark artefact publication

### 14.1 Platform boundary

Artefact extraction requires POSIX descriptor-relative filesystem operations,
including `dir_fd`, `O_DIRECTORY`, and `O_NOFOLLOW`. It fails before creating
the output directory when those operations are unavailable. The Windows
`LockFileEx` support remains available to direct lock users, but extraction
itself is POSIX-only.

### 14.2 Publication and rollback ownership

Publication stages every validated archive member before changing destinations.
It snapshots each existing destination into an independent sibling copy, then
replaces each destination atomically in turn. The set of outputs is not
atomically visible as a whole. Rollback uses recorded inode, size,
modification-time, and permission-mode signatures to classify whether a
destination still belongs to the transaction. It leaves entries that fail the
ownership checks unresolved. A writer can still act between an ownership check
and the filesystem operation it guards. Each snapshot records its length and
SHA-256 digest, and rollback hashes the exact bytes copied into the restore
temporary and refuses to install a snapshot whose evidence no longer matches,
leaving the destination unresolved. Snapshot capture validates length and
detected metadata changes but is not a point-in-time snapshot under concurrent
writes, and snapshot logical bytes are bounded by the extraction's
`ArchiveLimits`. Independent snapshots trade extra copy I/O and disk use for
immunity from writes through descriptors opened on the destination before
publication, which the former hard-link strategy did not provide.

Rollback is best effort. If it cannot restore or remove every changed output,
it retains the staging directory and reports the unresolved destinations and
failures through `RollbackIncompleteError`. Recovery manifests in the retained
staging directory are diagnostic records for maintainers. Cuprum provides no
command that consumes those manifests to resume or perform recovery.

### 14.3 Durability boundary

The transaction syncs staged files, backups, manifests, and affected
directories where the platform supports directory syncing. Windows skips
directory syncing, and macOS `fsync` does not flush the drive cache. The
transaction therefore provides the strongest durability available through the
platform file APIs it uses, without promising an absolute power-loss guarantee.
