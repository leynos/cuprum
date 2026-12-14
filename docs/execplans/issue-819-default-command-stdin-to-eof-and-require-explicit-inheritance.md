# Default standalone command stdin to end-of-file and require explicit inheritance

This ExecPlan (execution plan) is a living document. The sections `Constraints`,
`Tolerances`, `Risks`, `Progress`, `Surprises & discoveries`, `Decision log`,
`Outcomes & retrospective`, `Conformance basis`, and `Verification plan` must
be kept up to date as work proceeds.

Status: IN PROGRESS — plan authored from the verified current behaviour. The
resolver, spawn mapping, writer dispatch, tests, and documentation are being
changed together.

Branch:
`issue-819-default-command-stdin-to-eof-and-require-explicit-inheritance`

Roadmap item: none directly. This work closes issue
[#819](https://github.com/leynos/cuprum/issues/819), which supersedes the
documentation-only plan in that issue's earlier review comment.

## Purpose / big picture

Cuprum is an automation and orchestration API. Today a standalone command that
is given no stdin source inherits the parent's stdin, following Python's
`subprocess` convention. When the parent's stdin is a terminal, a redirected
file, or an open pipe, a child that reads stdin can block until its deadline,
or indefinitely when it has none. During the BeatCue adoption of Cuprum
0.2.0-beta3 this was reported as the single largest source of debugging time
for a command-runner adapter, and CmdMox shims that record invocations exposed
the same stall.

After this change, a standalone command that supplies neither an input source
nor an explicit stdin target reads from `os.devnull`: an empty readable stream
that reports end-of-file immediately. Explicit inheritance remains available,
and is the only way to hand the parent's own stdin to a child:

```python
from cuprum.sh import RunOutputOptions, StdioTarget

# New default: the child reads zero bytes and sees EOF at once.
python("-c", "import sys; print(repr(sys.stdin.read()))").run_sync()

# Opt in to the previous behaviour when the parent's input is genuinely wanted.
python("-c", "import sys; print(repr(sys.stdin.read()))").run_sync(
    output=RunOutputOptions(stdin=StdioTarget.inherit()),
)
```

The change is deliberately a behavioural compatibility change, not a
documentation correction, and it lands in the next 0.2.0 prerelease before
0.2.0 is stabilized. It also removes an internal inconsistency: the first stage
of a pipeline has always received `DEVNULL` while a standalone command
inherited, and `Pipeline.run_bytes()` documented the pipeline as inheriting,
which was never true.

Every execution entry point that can spawn a standalone child is in scope:
`run()`, `run_sync()`, `run_bytes()`, `run_bytes_sync()`, `lines()`, `start()`,
and `start_bytes()`. Detached launch is already fully disconnected (all three
streams on `/dev/null`) and its semantics do not change; that difference is
documented rather than altered.

## Constraints

- Explicit inheritance must keep working, unchanged:
  `RunOutputOptions( stdin=StdioTarget.inherit())` with no source passes the
  parent's descriptor through.
- An explicit `StdioTarget.pipe()` with no source keeps its current child-side
  view: an immediately closed library-owned pipe, not `/dev/null`.
- A supplied source (`StdinInput` or `StdinStream`) keeps its current
  semantics, including delivery through an explicit pipe, and its existing
  refusal when combined with explicit inheritance.
- The default must not depend on TTY-ness, capture, echo, idle observation,
  line observation, or the selected spawn backend.
- The implementation must not close the child's descriptor 0. It must hand the
  child a readable stream, and `DEVNULL` is the chosen realization.
- No new public API. `StdioTarget`, `RunOutputOptions`, and every run signature
  keep their shapes.
- One resolved plan, one spawn value, one pipe-ownership answer, and one writer
  decision must agree. No plan may attach a writer task to a stream cuprum does
  not own, and no plan may open a pipe nothing writes to.
- Pipelines keep their first-stage `DEVNULL` default and all inter-stage
  semantics. Explicit stdio targets on a pipeline stay rejected.
- Detached launch keeps `DEVNULL` on all three streams and changes only in
  documentation.
- Production modules may not exceed the 400-line Pylint ceiling. Three files
  named below sit near it and must be edited without net growth past the cap.
- All prose is en-GB-oxendict; Markdown paragraphs wrap at 80 columns and code
  blocks at 120.
- Public docstrings are NumPy-style and must state the new default.
- The release number and publication stay with the release process. This change
  supplies the next prerelease's breaking-change entry and migration guidance
  only; `pyproject.toml` and `rust/cuprum-rust/Cargo.toml` versions do not move.
- Historical documents are untouched: completed ExecPlans under
  `docs/execplans/` and accepted ADR text are not rewritten. The new decision
  is recorded in a new ADR and cross-referenced from the design document.

## Tolerances (exception triggers)

Counted against a comparison base of `origin/main` at the branch point,
excluding this ExecPlan file from every count. Code is production source plus
tests; configuration is manifests and CI; documentation is prose excluding
ExecPlans. All limits are net lines (additions minus deletions).

- Files: more than 24 non-ExecPlan files, stop and escalate.
- Code: more than 1,100 net lines, stop and escalate.
- Configuration: more than 20 net lines, stop and escalate.
- Documentation: more than 450 net lines, stop and escalate.
- Interface: any public signature or public type change, stop and escalate.
- Dependencies: any new dependency, stop and escalate.
- Architecture: extracting a new production module beyond the one contingency
  named in the Decision log, stop and escalate.
- Iterations: a test still failing after three focused fix attempts, stop and
  escalate.
- Time: a single milestone taking more than 4 hours, stop and escalate.
- Ambiguity: two readings that materially change the public contract, stop and
  present options.

No comparable historical ExecPlan exists for this subsystem's budgets. The code
budget is sized from the current test-module sizes for stdin and stdio policy
(four modules of 250-550 lines, of which the new modules are a fraction) plus
the small production edit; the documentation budget from the existing
stdin/stdio sections of the users' guide and migration guide, plus one ADR.

## Risks

- Risk: a test or example silently relies on the old inheritance default and
  starts failing, or worse, starts passing for the wrong reason. Severity: high
  Likelihood: medium Mitigation: audit every child script that reads stdin
  without a supplied source (enumerated in Context and orientation) and
  classify each as pipeline interior, explicitly supplied, or standalone.

- Risk: `_stdio_plan.py`, `_subprocess_stdin.py`, and `sh/output.py` are at or
  near the 400-line ceiling, so the edit overruns it. Severity: medium
  Likelihood: high Mitigation: keep the new variant's docstring short, fold
  both no-writer plan variants into one match arm, reword rather than append in
  `sh/output.py`, and measure with `wc -l` before running the gate. The
  contingency is recorded in the Decision log.

- Risk: treating `DEVNULL` as "closing fd 0". They are different contracts, and
  closing would make a child that writes to stdin fail instead of seeing EOF.
  Severity: high Likelihood: low Mitigation: the spawn value is
  `asyncio.subprocess.DEVNULL`, and tests assert a successful read of zero
  bytes.

- Risk: the held-open-parent-pipe regression test hangs the suite instead of
  failing it. Severity: high Likelihood: medium Mitigation: the scenario child
  carries the inner deadline and the test carries an independent outer one; the
  scenario child is started in its own session and killed by group on expiry.

- Risk: the writer task is started for the default plan, leaving a task attached
  to a stream cuprum does not own. Severity: medium Likelihood: low Mitigation:
  the plan dispatch returns `None` for both no-writer variants, and a test
  asserts no `stdin` phase event is emitted for a default run.

- Risk: downstream adopters are misclassified because their repositories cannot
  be searched with the available credentials. Severity: low Likelihood: medium
  Mitigation: record what was verified, what was not, and name the unverified
  callers explicitly.

## Progress

- [x] Survey current stdin resolution, spawn mapping, pipe ownership, writer
      dispatch, and every entry point.
- [x] Draft and commit this ExecPlan.
- [x] Red: add the held-open-pipe scenario tests and watch them fail with the
      child's own deadline (nine failing, one inheritance control passing).
- [x] Green: introduce the default plan variant, update the resolver, the spawn
      mapping, the pipe-ownership property, and the writer dispatch.
- [x] Add the plan-mapping contract test, the no-writer-event test, the entry
      point sweep, the explicit-inheritance and explicit-pipe cases, and the
      pipeline head EOF case.
- [ ] Audit tests and documentation examples for reliance on the old default.
- [ ] Update public docstrings and the pipeline docstring.
- [ ] Update the users' guide, migration guide, design document, roadmap,
      changelog, and add the ADR plus its index entries.
- [ ] Record the downstream assessment.
- [ ] Run the full local gates, then CodeRabbit review, then push and open a
      draft pull request.

Milestone EP-M1 through EP-M4 are implemented and locally green: the new
`test_stdin_default_eof`, `test_stdin_plan_contract`, and
`test_stdin_default_no_writer` modules pass, the existing stdin suites pass
unchanged, and the pipeline docstrings now state the head default. The two
`DEVNULL`-to-`None`/`PIPE` mutations and the pipeline-head `DEVNULL`-to-`None`
mutation each fail the suite for the intended reason.

## Surprises & discoveries

- The reproduction provokes the blocking path exactly as the issue describes:
  a child that reads stdin to EOF, run with `timeout=1` while the parent's
  stdin is a pipe held open, raises `TimeoutExpired`.
- `_resolve_stdin_plan` resolves a *source* first and consults the target only
  when there is none, so explicit inheritance is currently indistinguishable
  from omission. The fix is therefore in the resolver: omission and explicit
  inheritance must become distinct variants.
- `_ResolvedStdio.pipes` contributes `STDIN_STREAM` for every plan that is not
  the inheritance variant, and `_stdin_stdio` maps the same predicate to
  `PIPE`. A new plan variant must therefore be excluded from both, or the child
  would receive a pipe with no writer.
- `Pipeline.run()` also first-stage `DEVNULL`s, so only its `run_bytes()`
  docstring is wrong; no pipeline behaviour changes.

## Decision log

- Decision: distinguish omission from explicit inheritance with two plan
  variants, and give the omission variant `DEVNULL`. Rationale: the issue
  requires the two intentions to stay distinct, and the spawn layer must remain
  a translation rather than a second decision. Date: 2026-12-14.

- Decision: name the variants `_DefaultStdin` (omitted) and `_InheritStdin`
  (explicit), replacing `_NoStdin`, whose docstring already claimed inheritance
  for a case that is now several different intentions. Rationale: `_NoStdin`
  would read as "nothing was supplied" while meaning the opposite of what it
  does now; a rename makes the two intentions legible at every match site.
  Date: 2026-12-14.

- Decision: keep `_PipeStdin` and the payload writer untouched.
  Rationale: an explicit pipe with no source must stay an immediately closed
  pipe, which is observably different from `/dev/null` to a child that inspects
  the descriptor. Date: 2026-12-14.

- Decision contingency: if `cuprum/_stdio_plan.py` or
  `cuprum/_subprocess_stdin.py` overruns 400 lines, move the stdin plan
  vocabulary into `cuprum/_stdin_plan.py` and re-export it from `_stdio_plan`
  with an entry in `test_module_size_split_seams.py`. This is the only
  additional production module the tolerances permit. Date: 2026-12-14.

- Decision: record the change as a new ADR (ADR-034) rather than only as prose.
  Rationale: `AGENTS.md` requires an ADR for a substantive decision, and this
  one is a deliberate pre-1.0 behavioural break that adopters must be able to
  find. Date: 2026-12-14.

- Decision: no new public API and no deprecation shim for the old default.
  Rationale: `StdioTarget.inherit()` already expresses the old behaviour, and
  the package is pre-1.0; a compatibility flag would add a second way to say
  one thing. Date: 2026-12-14.

## Context and orientation

The stdin decision lives in `cuprum/_stdio_plan.py`. `_resolve_stdin_plan`
turns the already-resolved source (`bytes | StdinStream | None`) plus
`RunOutputOptions` into one of `_NoStdin`, `_PayloadStdin`, `_StreamStdin`, or
`_PipeStdin`. `_ResolvedStdio` exposes `pipes`, the frozenset naming the
streams cuprum holds a parent-side pipe for, which is the one fact neither
spawn backend can re-derive from the child object.

The spawn mapping is `cuprum/_stdio_ownership.py`'s `_stdin_stdio`, which today
returns `None` for `_NoStdin` and `PIPE` otherwise, and `_output_stdio`, which
distinguishes a consumed pipe, `DEVNULL`, and a borrowed descriptor. The spawn
value is passed into `_wait4_spawn.DirectProcessConfig` from
`cuprum/_subprocess_spawn.py`, and `DirectProcessConfig.pipes` decides whether
the `wait4` route attaches a `StreamWriter`.

The writer decision is `cuprum/_subprocess_stdin.py`'s `_spawn_stdin_writer`,
whose four plan variants map onto three outcomes: no task for inheritance, the
streaming writer for a producer, and the payload writer for a payload or an
explicit empty pipe.

Execution entry points and how they reach `_resolve_stdio`, all through
`_build_subprocess_execution` in `cuprum/_command_execution_config.py`:

- `SafeCmd.run()` / `run_sync()` — `cuprum/sh/safe_cmd.py`.
- `SafeCmd.run_bytes()` / `run_bytes_sync()` —
  `cuprum/sh/bytes_entry_points.py`.
- `SafeCmd.lines()` — `cuprum/sh/line_options.py`.
- `SafeCmd.start()` — `cuprum/_process_handle/owned_start.py`.
- `SafeCmd.start_bytes()` — `cuprum/_byte_stream/owned_start.py`.

Detached launch (`cuprum/_detached_spawn.py`) bypasses all of this and sets
`stdin=subprocess.DEVNULL` directly.

The pipeline's stage descriptors are chosen by
`cuprum/_pipeline_stage_streams.py`'s `_get_stage_stream_fds`, which already
gives stage 0 `DEVNULL`. `Pipeline.run_bytes()` in `cuprum/sh/pipeline.py`
documents the opposite.

Existing child scripts that read stdin, and their classification:

- Pipeline interiors (unchanged, fed by the predecessor): the
  `producer | consumer` cases in `test_pipeline_*`, `test_env_context.py`,
  `test_tracing_adapter.py`, `test_sink_run_lifecycle.py`,
  `test_bounded_delivery_pipeline.py`,
  `tests/behaviour/test_pipeline_execution.py`, and the documentation examples
  for pipelines.
- Standalone with a supplied source (unchanged): `test_safe_cmd_stdin.py`,
  `test_stdin_*`, `test_streaming_stdin_public_api.py`, and the users' guide's
  input examples.
- Standalone reading the parent's stdin intentionally: none found; that is the
  behaviour being removed, and no test depends on it.

Documentation that states the old default: `cuprum/sh/safe_cmd.py`,
`cuprum/sh/bytes_entry_points.py`, `cuprum/sh/execution.py`,
`cuprum/sh/output.py`, `cuprum/sh/stdio.py`, `cuprum/_command_internals.py`,
`docs/users-guide.md` (input section and Table 3), and
`docs/v0-2-0-migration-guide.md`.

## Conformance basis

- Issue #819, with the public contract table reproduced verbatim as the
  authority for every row. Requirement identifiers used below:

  - `REQ-omitted-eof`: omitted `stdin`, or `stdin=None`, with no target, gives
    an empty readable stream and immediate EOF.
  - `REQ-supplied`: `StdinInput` and `StdinStream` keep their delivery and
    lifecycle.
  - `REQ-inherit`: explicit `StdioTarget.inherit()` without a source passes the
    parent's stdin through.
  - `REQ-conflict`: explicit inheritance beside a source is still refused
    before spawning.
  - `REQ-pipe`: explicit `StdioTarget.pipe()` without a source keeps an
    immediately closed pipe, and an explicit pipe beside a source keeps source
    delivery.
  - `REQ-invariant`: the default does not depend on TTY, capture, echo, or
    backend.
  - `REQ-owned`: no unwritten pipe and no writer task on an unowned stream.
  - `REQ-entrypoints`: every standalone entry point honours the contract.
  - `REQ-pipeline`: the pipeline head still sees EOF, interiors stream, and
    explicit pipeline targets remain rejected; docstrings state the truth.
  - `REQ-docs`: users' guide, migration guide, docstrings, design, and
    changelog identify the break and show the migration.
  - `REQ-downstream`: known downstream reliance is assessed and recorded.

- `AGENTS.md`: file-size, docstring, error-handling, spelling, gate, and
  documentation-maintenance rules.
- `docs/documentation-style-guide.md`: prose, Markdown, ADR, and migration
  conventions.
- `docs/cuprum-design.md` §8.1 and §6.2: the current statement that stdin may
  be inherited.

Trace links:

```plaintext
#819/REQ-omitted-eof -> EP-M1 -> test_stdin_default_eof::test_omitted_input_reads_end_of_file[omitted]
#819/REQ-omitted-eof -> EP-M1 -> test_stdin_default_eof::test_omitted_input_reads_end_of_file[explicit-none]
#819/REQ-supplied    -> EP-M2 -> test_safe_cmd_stdin::test_input_feeds_stdin (existing)
#819/REQ-inherit     -> EP-M1 -> test_stdin_default_eof::test_explicit_inheritance_delivers_the_parent_bytes
#819/REQ-inherit     -> EP-M1 -> test_stdin_default_eof::test_the_default_consumes_nothing_from_the_parent
#819/REQ-conflict    -> EP-M2 -> test_safe_cmd_stdin::test_an_inherited_stdin_beside_a_source_is_refused (existing)
#819/REQ-pipe        -> EP-M2 -> test_stdin_plan_contract::test_spawn_value_matches_the_caller_intention[explicit-pipe]
#819/REQ-invariant   -> EP-M3 -> test_stdin_default_eof::test_capture_and_echo_do_not_change_the_default
#819/REQ-owned       -> EP-M3 -> test_stdin_default_no_writer::test_omitted_input_emits_no_stdin_phase
#819/REQ-owned       -> EP-M3 -> test_stdin_plan_contract::test_pipe_ownership_matches_the_spawn_value
#819/REQ-entrypoints -> EP-M1 -> test_stdin_default_eof::test_every_entry_point_reads_end_of_file
#819/REQ-pipeline    -> EP-M4 -> test_stdin_default_eof::test_a_pipeline_head_reads_end_of_file_under_a_held_open_parent
#819/REQ-pipeline    -> EP-M4 -> test_pipeline_stdio_policy::test_pipeline_docstrings_describe_the_head_default
#819/REQ-docs        -> EP-M5 -> docs/users-guide.md, docs/v0-2-0-migration-guide.md, CHANGELOG.md, adr-0034
#819/REQ-downstream  -> EP-M6 -> ExecPlan "Downstream assessment" section
```

## Verification plan

### Abstract model

A run resolves its standard input into one plan, and the plan determines three
things that must agree: the value handed to the spawn layer, the streams in the
pipe-ownership set, and the writer task (if any). The five plans are: omitted
input, explicit inheritance, payload, producer, and explicit empty pipe.

The spawn layer is a translation. `DEVNULL` and `PIPE` are distinct readable
streams: `DEVNULL` yields EOF immediately with no parent-side object; `PIPE`
yields a parent-side stream that cuprum owns. Inheritance is `None`, which
passes the parent's descriptor through.

### Invariants and lemmas

- `INV-default-eof`: a standalone run with no source and no target hands the
  child `DEVNULL`; the child reads zero bytes and sees EOF without waiting for
  the parent's stream.
- `INV-inherit`: a standalone run with `StdioTarget.inherit()` and no source
  hands the child `None`, and the child reads the parent's own bytes.
- `INV-agreement`: for every plan, `pipes` contains `stdin` if and only if the
  spawn value is `PIPE`; and a writer task exists only for a plan in `pipes`.
- `INV-independence`: the default does not read TTY-ness, capture, echo, idle
  observation, line observation, or a backend flag.
- `L-entry`: every standalone entry point builds its state through
  `_build_subprocess_execution`, so `INV-default-eof` follows from the resolver
  for all of them.
- `L-pipeline`: `_get_stage_stream_fds` is unchanged, so the pipeline head's
  `DEVNULL` is preserved independent of this change.

### Axioms

- `subprocess.DEVNULL` and `asyncio.subprocess.DEVNULL` are the same sentinel
  and open `os.devnull` for the child, which reads as an immediate EOF. This is
  standard-library behaviour and is exercised, not proven.
- `Popen.stdin` and `Process.stdin` are `None` for `DEVNULL`, so `wait4`'s
  `connect_pipes` attaches no writer. This is exercised by the backend matrix.

### Method, artefact, and discharge

- `INV-default-eof` — a real-child scenario whose enclosing process stdin is a
  pipe whose write end the test keeps open. The scenario child runs the command
  with an inner deadline and reports the child's stdout; the test uses an
  independent outer deadline and kills the scenario's session on expiry. The
  obligation is discharged when the test fails before the change with the
  child's `TimeoutExpired` and passes after it with `"''"`.
- `INV-inherit` — the same harness, pre-loading known bytes into the pipe and
  running the default once (asserting zero bytes and no `stdin` event) and then
  the explicit-inherit run (asserting the exact bytes). Discharged when the
  inherit run's assertion fails if the default run consumed the pipe.
- `INV-agreement` — a parameterized pure test over the five plan constructors
  asserting the `_stdin_stdio` value and `_ResolvedStdio.pipes` for each, and a
  behavioural test asserting no `stdin` event for the default plan. Discharged
  when a deliberately wrong mapping (for example, `DEVNULL` for the explicit
  pipe) fails it. Non-vacuity: every plan is constructed, including the two
  no-writer and the three writer-bearing plans.
- `INV-independence` — a parameterized matrix over capture on/off, echo on/off,
  idle observation, and line observation, run through both spawn backends via
  the existing `spawn_backend` fixture. Each row asserts zero bytes and a
  prompt exit. Discharged when the child's reported payload is non-empty for
  any row.
- `L-entry` — the entry-point test exercises `run`, `run_sync`, `run_bytes`,
  `run_bytes_sync`, `lines`, `start`, and `start_bytes`; each asserts zero
  bytes. Discharged by the pre-change failure of every arm that can block and
  the post-change pass of all arms.
- `L-pipeline` — the existing pipeline suites plus a new head-EOF test, and a
  docstring contract test that fails while `Pipeline.run_bytes` still claims
  inheritance.

### Non-vacuity and negative controls

- The held-open-pipe harness is the negative control for the whole change: it is
  the exact reproduction from the issue, and it fails for the intended reason
  (the child's own deadline) before the fix.
- The plan-mapping test would pass vacuously if it compared a value to itself,
  so it constructs each plan through the production resolver rather than the
  dataclass directly.
- The backend matrix records the route each case reached, because the existing
  `spawn_backend` fixture asserts the selected route at teardown; a case that
  ran the wrong route fails rather than passing as evidence.

### Residual gaps

- macOS and Windows coverage comes from the repository's CI legs, not from this
  host. The plan records which legs ran and which cases are POSIX-only.
- CmdMox's own fidelity gap (a shim reading input a real command would not) is
  out of scope by the issue and is recorded, not changed.

## Plan of work

### Milestone EP-M1 — the default becomes end-of-file

End state: a standalone run with no source and no target reads zero bytes and
sees EOF; explicit inheritance still delivers the parent's stdin; every
standalone entry point shares the behaviour.

Work: add the held-open-pipe scenario harness and its explicit-inheritance
twin; watch them fail; introduce the two plan variants, update
`_resolve_stdin_plan`, `_stdin_stdio`, `_ResolvedStdio.pipes`, and the writer
dispatch; add the entry-point sweep.

Acceptance: the new scenario tests fail before the production edit for the
expected reason and pass after it; `make typecheck` passes.

Recovery: the production edit is confined to four private modules and is
revertable independently of the tests.

Remaining gaps: no documentation yet, so the old default is still described.

### EP-M2 — preserve every existing stdin contract

End state: payloads, producers, explicit empty pipes, explicit pipes beside a
source, and the conflict refusal behave exactly as before.

Work: run the existing stdin suites unchanged; add a test pinning the explicit
empty pipe's child-side view and the plan mapping for all five plans.

Acceptance: `cuprum/unittests/test_safe_cmd_stdin*.py`, `test_stdin_*.py`, and
`test_streaming_stdin_public_api.py` pass with no edits beyond the docstring
corrections the next milestone owns.

### EP-M3 — the default is invariant

End state: capture, echo, idle, line observation, and backend selection cannot
change the default.

Work: the parameterized matrix through both spawn backends, and the
no-`stdin`-event assertion.

Acceptance: every row passes on both backends, and the `wait4` arm skips only
where `os.wait4` is unavailable.

### EP-M4 — pipelines and their documentation

End state: the pipeline head still sees EOF, interiors still stream, explicit
targets are still rejected, and the docstrings state the truth.

Work: correct `Pipeline.run_bytes` and any adjacent pipeline prose; add the
head-EOF and docstring contract tests.

Acceptance: `test_pipeline_stdio_policy.py`, `test_pipeline_stdio_targets.py`,
and the pipeline output suites pass.

### EP-M5 — public documentation and migration

End state: a reader of the users' guide, the migration guide, the changelog, or
the API docs knows the default changed, why, and exactly how to retain
inheritance.

Work: update the public docstrings that state the old default; rewrite the
users' guide input section and Table 3; add a beta3-to-beta4 migration section
with a required-review row and a tested example; add the changelog entry under
one undated next-prerelease heading; add ADR-034 and index it; update the
design document and the roadmap.

Acceptance: `make markdownlint`, `make spelling`, `make nixie`, and
`tests/behaviour/test_documentation_examples_behaviour.py` pass.

### EP-M6 — downstream assessment

End state: known adopters are classified as relying, not relying, or
unverified, with follow-ups named.

Work: search the known adoption candidates with the available credentials,
record the exact queries and results, and link a follow-up issue only where a
concrete migration need is found.

Acceptance: the assessment is recorded in this plan and summarized in the pull
request; unverified callers are named as unverified.

### EP-M7 — gates, review, and delivery

End state: the full local gate set passes, CodeRabbit's concerns are cleared,
and a draft pull request is open against `main`.

Work: `make check-fmt`, `make lint`, `make typecheck`, `make test`,
`make markdownlint`, `make nixie` in order, then `coderabbit review --agent`,
then push and open the draft pull request naming `(#819)` and `Closes #819`.

Acceptance: each gate's log ends green and the pull request exists.

## Downstream assessment

Searched 2026-12-14 with `gh search code`, authenticated as `leynos`, against
the known adoption candidates and every repository importing `cuprum`.

- **BeatCue (`leynos/beatcue`)** — **Does not rely on inheritance.**
  `beatcue/adapters/outbound/commands_cuprum.py` passes
  `stdin=StdinInput(text=request.stdin_text or "")` on both `run_sync()` and
  `run_bytes_sync()`, and its module docstring already stated that Cuprum
  leaves stdin inherited when no source is given and that the adapter therefore
  always supplies one. The new default changes nothing for it. Its adoption
  postmortem (`docs/postmortems/cuprum-v0-2-0-beta3-adoption.md`) is the source
  of the motivating evidence and needs no edit.
- **CmdMox (`leynos/cmd-mox`)** — **Not a consumer.** Its repository refers to
  Cuprum only for structure and release-pipeline precedent; it does not depend
  on or import the package. The shim-reads-stdin observation is the motivating
  evidence, not a downstream migration, and its fidelity question is out of
  scope by the issue.
- **claude-q (`leynos/claude-q`)** — **Cannot be affected yet.**
  `claude_q/command_runner.py` calls
  `cmd.run_sync(context=…, echo=…, capture=…)` with no `stdin`, so it would
  take the new default, but its `pyproject.toml` pins `cuprum>=0.1.0, <0.2.0`,
  which excludes every 0.2.0 prerelease. It adopts the change only when it
  moves to 0.2.0, at which point the migration guide covers it.
- **zamburak (`leynos/zamburak`)** — **Takes the new default; no regression
  expected, unverified at runtime.** `scripts/monty_sync.py` calls
  `command(*args).run_sync(context=context)` with no `stdin`, and
  `scripts/_cuprum_helpers.py` builds the commands. Its commands are `tofu` and
  `monty`, which do not read stdin, so end-of-file is the correct input for
  them. This was established by reading the call sites and the command
  catalogue, not by running zamburak, so it is recorded as unverified at
  runtime.
- **Scripting-standards copies** — the remaining search hits are vendored copies
  of `docs/scripting-standards.md` and `docs/cuprum-users-guide.md` in other
  repositories. They are documentation, not call sites, and none of them
  describes the omitted-stdin default.

No follow-up issue is required: no adopter relies on the former default, and
the one that takes the new default runs only commands that do not read stdin.
The BeatCue postmortem's evidence is preserved unchanged.

## Outcomes & retrospective

The default is implemented and locally green. A command that supplies no input
now reads `/dev/null` and sees end-of-file at once across `run`, `run_sync`,
`run_bytes`, `run_bytes_sync`, `lines`, `start`, and `start_bytes`; explicit
inheritance and the explicit empty pipe are unchanged; the pipeline head keeps
its own default and its docstrings now state it.

Three mutations confirmed the tests are not vacuous: mapping the default plan to
`None` fails the held-open-pipe cases and the plan-mapping contract; mapping
it to `PIPE` fails the no-writer-event case; and mapping the pipeline head to
`None` fails the pipeline-head scenario. The BeatCue adoption evidence is
preserved and no adopter depends on the removed default.

Lesson: the harness had to own the parent's descriptor 0 in a supervised
interpreter. pytest's own stdin is usually already at end-of-file, so an
in-process test of the old default passed by accident and could not distinguish
it from the new one. A pre-loaded pipe also had to be *released*, not merely
written to, before a correct inheritance could observe end-of-file.

Gate outcomes on the final tree:

- `make check-fmt`, `make lint`, `make typecheck`, `make markdownlint`, and
  `make nixie` all pass. `make lint` first reported an interrogate miss on an
  undocumented test helper initializer; documenting it cleared the gate.
- The spelling gate caught four `-ise` spellings in the new ADR and ExecPlan
  that the en-GB-oxendict dictionary spells with `-ize`; they were corrected.
- CodeScene flagged two regressions in the new tests — seven near-identical
  entry-point scenario functions and a five-argument test-case initializer.
  Both were refactored: the scenarios share one driver and assertion behind a
  table, and the case is a frozen dataclass. CodeScene's delta review now
  passes.
- A full `make test` on this host reported 59 failures, every one in an
  unrelated file under a load average above 100 on 24 cores (the fixed
  30-second pytest timeout firing on contended process-lifecycle tests). The
  branch's own suites pass, including the 26 backend-parameterized entry-point
  cases and the existing stdin and pipeline suites. The reference CI run on
  GitHub's infrastructure is the authority for the whole-suite result.
- Pull-request CI on GitHub: every check passes. Three failure rounds on the
  way there were transient and unrelated to the change — a load-sensitive
  live-byte queue-release scenario (`terminate_releases_a_blocked_trailer`,
  which passes on isolated re-run), a macOS wheel-build artefact upload that
  failed with `ENOTFOUND`, and a Windows orphan-pipe platform test. The Windows
  one was a real regression the branch introduced and then fixed: the new
  `module` parameter on `run_scenario` had captured `_SCENARIO_MODULE` as a
  default argument, which defeated the test's monkeypatch of that global; it
  now resolves the global at call time. Extracting the rescue path into
  `_await_with_rescue` kept `run_scenario` under CodeScene's Large Method
  threshold after the parameter was added.

## Revision note

Initial draft, 2026-12-14: authored from the verified current behaviour, the
issue's public contract, and the coding plan supplied with the task.

Second revision, 2026-12-14: recorded the downstream assessment and the
implemented outcome, and noted the mutation checks that establish the tests are
not vacuous.

Third revision, 2026-12-14: recorded the gate outcomes, the spelling-gate
correction, and the CodeScene-driven test refactor.

Fourth revision, 2026-12-15: recorded the pull-request CI outcome, including
the Windows orphan-pipe regression the branch introduced and fixed and the
transient failures that cleared on re-run.
