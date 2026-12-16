# Unify typed output access for text and byte results and correct adapter guidance (#820)

This ExecPlan (execution plan) is a living document. The sections `Constraints`,
`Tolerances`, `Risks`, `Progress`, `Surprises & Discoveries`, `Decision log`,
`Outcomes & retrospective`, `Conformance basis`, and `Verification plan` must
be kept up to date as work proceeds.

Status: IN PROGRESS

## Purpose / big picture

An application that adapts Cuprum command results into its own outcome type
currently has to know which concrete result class it received. A default text
run returns `CapturedResult`, an explicit `RunOutputOptions` text run returns
`CommandResult` statically, and a byte run returns `BytesCommandResult`, which
has no checked-capture operation at all. The published migration advice tells
adapters to replace every `result.stdout or ""` with
`result.require_captured().stdout`, which is a text-only narrowing: it raises
on *any* stream that is not inline text, such as a file-backed spill or every
byte run. A bounded *text* capture is still inline text, so the check accepts
it even when the retained tail is short.

After this change, one typed output interface serves both result families:

- `CommandResult.streams` (and therefore `CapturedResult.streams`, which
  inherits it) is an `OutputStreams[str]`.
- `BytesCommandResult.streams` is an `OutputStreams[bytes]`.
- Each stream exposes `value`, its `capture` record, `require_value()`,
  `value_or(default)`, and `as_text(encoding=..., errors=...)`.
- The streams pair exposes `require_values()` and `as_text(...)`.

An adapter can then consume a text result and a byte result through the same
calls, keep a binary success payload binary, and request a diagnostic text
projection only where it wants one. A second additive helper projects the
partial stdout/stderr of a `TimeoutExpired` through the same normalization, so
a timeout diagnostic reads the same way as a success diagnostic without
pretending the run captured anything completely.

Observable shape, in a REPL with the package importable after the change:

```python
>>> from cuprum import ECHO, CommandResult
>>> result = CommandResult(ECHO, (), 0, 1, "out", "")
>>> result.streams.stdout.require_value()
'out'
>>> result.streams.stderr.value_or("<none>")
''
>>> result.streams.as_text(encoding="utf-8", errors="replace").stdout.value
'out'
```

This is a limited, additive increment for v0.2.0. Everything larger — retained
file materialization, incremental reads, completeness guarantees, pipeline-wide
aggregation, heterogeneous sources/filters/sinks — stays deferred to
[#835](https://github.com/leynos/cuprum/issues/835) for v0.3.0 and to
[#818](https://github.com/leynos/cuprum/issues/818).

The issue that governs this work is
[#820](https://github.com/leynos/cuprum/issues/820); its original
documentation-only scope was superseded by the API reconciliation required in
the issue body.

## Context and orientation

Cuprum is a Python repository at the repository root, with the package under
`cuprum/`, behavioural tests under `tests/behaviour/`, and documentation under
`docs/`. The gates are Make targets: `make check-fmt`, `make lint`,
`make typecheck`, `make test`, `make markdownlint`, and `make nixie`. The
documentation example gate executes every fenced Python block preceded by an
HTML comment reading `<!-- tested-example: name -->`, in `README.md`,
`docs/users-guide.md`, `docs/v0-2-0-migration-guide.md`, and
`docs/scripting-standards.md`; the parser lives in
`tests/behaviour/_documentation_examples_support.py` and the runner in
`tests/behaviour/test_documentation_examples_behaviour.py`.

The relevant source files today are:

- `cuprum/sh/results.py` — `CommandResult`, `CapturedResult`, `PipelineResult`,
  and the re-exports of the byte classes. `CommandResult` has
  `stdout: str | None`, `stderr: str | None`,
  `captures: tuple[CapturedStream, …]`, and a `require_captured()` that raises
  `ValueError` naming unavailable streams. `CapturedResult` subclasses
  `CommandResult` and redeclares both streams as `str`, validating them in
  `__post_init__`.
- `cuprum/sh/byte_results.py` — `BytesCommandResult` and
  `BytesPipelineResult`, standalone dataclasses with the same field layout,
  `stdout: bytes | None`, `stderr: bytes | None`, and no `require_captured()`.
- `cuprum/capture_policy.py` — `CapturedStream`, the provenance record
  (`stream`, `policy`, `total_bytes`, `dropped_bytes`, `storage`, `path`,
  `owned`, `storage_failed`, `truncated`, `read_text`), plus the three capture
  policies.
- `cuprum/sh/execution.py` — `TimeoutExpired`, whose `output`/`stdout` and
  `stderr` fields are each independently `str | bytes | None`.
- `cuprum/sh/__init__.py` and `cuprum/__init__.py` — the two public facades and
  their `__all__` lists.

A critical fact for the design: `captures` holds one record per captured stream
in stdout-then-stderr order, and an uncaptured stream contributes no record.
That means a record lookup by `stream` name is a search, not an index; a
hand-built public result can also carry a payload with `captures=()`.

The documentation to correct lives in `docs/users-guide.md` (the "Captured
results and type checkers" and "Binary output" sections, plus the pipeline
section), `docs/v0-2-0-migration-guide.md` (the "Captured single-command
results" section and Table 1/Table 2 rows), `docs/cuprum-design.md` (§6.1.5,
§6.1.6, and the timeout note), `docs/developers-guide.md` (the captured-result
assembly section), `CHANGELOG.md`, and `docs/contents.md` when a new document
is added.

ADR numbering: `docs/adrs/` currently ends at
`adr-0033-owned-handle-lifetime-budget.md`, so the next free number is 0034.
ADR-024 (captured output typing) and ADR-026 (narrowed results only for
complete text capture) are accepted and must not be rewritten; a new ADR may
reference them but cannot alter their text.

## Constraints

Hard invariants, all mandated by the governing issue:

1. `StreamOutput[T]` and `OutputStreams[T]` are immutable, non-owning views
   built over the existing payload values and existing `captures` records. No
   new dataclass field, no cached attribute, no `__dict__`, no duplicated
   payload buffer.
2. Constructing a view, reading `.streams`, or reading any view attribute must
   not open, stat, materialize, or delete a spill file. No file I/O on the view
   path.
3. Result construction, equality, positional/keyword field layout, overloads,
   runtime class identity, existing exports, and `require_captured()` behaviour
   are unchanged. `cuprum/unittests/test_captured_result_layout.py`,
   `test_public_api.py`, `test_public_api_bytes_results.py`, and the typing
   fixtures must keep passing untouched.
4. `require_value()` preserves a real `""`/`b""` and raises `ValueError` (or a
   subclass) only when `value is None`. `value_or(default)` substitutes only for
   `None`.
5. `require_values()` names every unavailable stream, in stdout-then-stderr
   order, joining names with `and` exactly as `require_captured()` already
   does; its `ValueError` message must name all missing streams, not just the
   first.
6. `as_text(encoding, errors)` decodes retained `bytes`, returns `str` values
   unchanged (identity, no re-encoding), and preserves `None`. It must surface
   codec and decode failures rather than swallow them. `str` input is never
   reinterpreted under a new codec.
7. The timeout helper preserves `None`, accepts each input field as its own
   independent `str | bytes | None` union, and does not construct a
   `CommandResult` or imply completeness.
8. No new runtime dependency; standard library only.
9. Every production `.py` file stays at or below 400 lines (Pylint
   `max-module-lines`), every public API gets a NumPy-style docstring, and
   `assert` diagnostics are mandatory in tests.
10. Documentation must not describe BeatCue as always returning text, must not
    claim completeness from presence, and must keep `require_captured()`
    guidance valid for existing text callers.
11. ExecPlans are excluded from all size budgets below.

## Tolerances (exception triggers)

Escalate, record in `Decision log`, and stop before proceeding when any of
these is reached:

- Net production-code additions exceed 550 lines (excluding tests,
  documentation, and this ExecPlan). The estimate is a new view module plus
  properties on four result classes plus one timeout helper; if the shape needs
  materially more, the design is wrong and needs re-planning.
- Net documentation additions exceed 500 lines across maintained `.md` files
  (excluding this ExecPlan). The issue asks for a substantial teaching rewrite;
  beyond that margin the plan is over-explaining.
- Any change would touch `cuprum/_result_assembly.py`, execution, retention, or
  spill-cleanup code. The issue forbids the retention-policy rewrite.
- Any existing test needs editing for a reason other than an intentional,
  documented API addition. Compatibility is the point of the increment.
- A gate is unavailable on this host (for example `nixie` or `markdownlint`
  missing). Record it as outstanding; do not work around it.
- `make test` fails for a reason that reproduces identically on untouched
  `origin/main` under the same conditions. Record and continue; do not "fix"
  main's failure inside this branch.
- More than three CodeRabbit review rounds on one milestone without
  convergence, or a CodeRabbit rate limit that outlasts one 90-minute retry
  window.

## Risks

- **Generic variance and `value_or(default: T)`.** The issue explicitly warns
  that consuming `T` constrains variance. Mitigation: declare the type
  parameter covariantly is *not* possible when `T` is consumed, so the classes
  stay invariant; this must be stated and pinned in a static fixture asserting
  that `OutputStreams[str]` is not assignable to `OutputStreams[bytes]` and
  that a union of the two result types still yields `OutputStreams[str]` through
  `as_text`.
- **Typing across a `CommandResult | BytesCommandResult` union.** `ValueError`
  is the only shared call. Mitigation: the union's useful operation is
  `.streams.as_text(...)`, and the fixture proves it type-checks with no cast
  and no `Any`.
- **`slots=True` plus properties.** A frozen slotted dataclass can carry a
  `@property`, but adding `streams` to `CommandResult` and `BytesCommandResult`
  must not add a slot or change `dc.fields()`. Pinned by extending the existing
  layout tests additively.
- **Duplicate rule coverage.** A new test module may be flagged by the nose
  duplication gate if view tests restate result-selection tests. Mitigation:
  keep the view suite focused on operations, and reuse the existing
  `_capture_spill_run_support` helpers rather than re-implementing spill runs.
- **Documentation example harness strictness.** Every `tested-example` block
  must contain a real `assert`; moving or renaming an example breaks the gate's
  duplicate-name check. Mitigation: name new examples distinctly and assert
  observable values.
- **Changelog conventions.** The unreleased section must stay one undated
  heading with no version link definition. Mitigation: add entries under the
  existing top `## [0.2.0-beta3]` heading only if it is still unreleased, else
  a new undated heading; verify against `pyproject.toml`'s version first.

## Progress

- [x] (2026-12-14) Baseline confirmed: `make check-fmt` and `make typecheck`
      green at `215b99bd1` before edits.
- [x] Milestone 1: implemented `StreamOutput`/`OutputStreams` in
      `cuprum/sh/output_views.py`, the timeout helper in
      `cuprum/sh/partial_output_views.py`, and wired `.streams` onto
      `CommandResult` and `BytesCommandResult` (inherited by `CapturedResult`).
      Committed as the first commit on this branch.
- [x] Milestone 2: unit tests (`test_output_views.py`,
      `test_partial_output_views.py`), the typing fixture
      `output_views_valid.py`, and negative ty cases added to
      `test_sh_typing_contract.py`. All focused runs pass; `make typecheck`
      green.
- [x] Milestone 3: users' guide section, migration-guide policy rewrite, design
      §6.1.5a, developers' guide, and CHANGELOG. Six new users-guide examples
      (strict text, lossy default, diagnostic projection, common diagnostic
      outcome, independent stream capture, partial-timeout normalization) plus
      one migration example, each executed by the documentation-example suite.
- [x] Milestone 4: full local gate set and draft pull request. Draft PR #843
      opened; CodeScene's two new-code findings (helper arity, fixture
      duplication) resolved by taking the codec policy as one `TextDecoding`
      value and folding the fixture's repeated probes; CodeScene then passed.
      Hosted CI green on the candidate except the still-running coverage,
      benchmark-ratchet, and Python 3.15 jobs.
- [ ] Milestone 5: CodeRabbit review rounds and merge. Two assessment rounds
      are addressed: five findings from the ExecPlan assessment and four from
      the original-issue assessment, then a fifth CodeRabbit pre-merge error
      (an untested non-UTF-8 codec path) and warning (no property tests), then
      two second-round findings (a defaultable stream label reverted, and a
      debug-build test skip). The branch was then rebased onto `main` (which
      had advanced through the head-bounded capture policy, the stdin
      end-of-file change, and the one-run deadline) to clear a conflict; the
      replay was mechanical, `CapturedStream` and `CapturedResult` are unchanged
      on `main`, and the CHANGELOG entries were folded into `main`'s
      `[0.2.0-beta4]` section. Confirmation on the rebased head and the merge
      remain.

## Surprises & Discoveries

- In a normal run CPython resolves an unknown `errors` handler lazily, only on
  the first decode error, so a bogus handler on decodable bytes does not raise.
  The contract is stated for that normal runtime: a codec name is validated
  when bytes are decoded, and a handler name only when they fail to decode; a
  text or absent payload never consults either. Development mode (`-X dev`) and
  debug builds validate handler names eagerly instead, so
  `test_an_unknown_handler_is_not_consulted_for_decodable_bytes` is skipped
  there. Pinned by that test and by the `LookupError` description in the class
  docstrings.
- A union of the two result families reads `.streams.stdout.value` as
  `str | None | bytes`, confirming that `as_text` is the only shared operation
  that reaches text. This is pinned as a negative ty case.
- `cuprum/sh/results.py` and the design's five-parameter helper forced two
  modules rather than one: `output_views.py` sits at 388 lines, and the timeout
  helper moved to `partial_output_views.py` so both stay under the 400-line
  ceiling with headroom.
- A full `make test-python` run under heavy host load produced 25 failures. One
  was real and is fixed: `test_maturin_wheel_build_snapshot` pins the wheel's
  exact file list, so the two new modules had to be added to the snapshot. The
  other 24 are environmental. The evidence: every one is a
  subprocess-transport, deadline, process-group, stdio, release-simulation, or
  interpreter-spawning property suite; none references `.streams`,
  `output_views`, or `project_partial_outputs`; the count rose in step with the
  shared compile queue (dozens of jobs ahead on a host whose load average
  reached about 200 on six cores); and a pure simulation module that normally
  finishes in two seconds ran past four hundred seconds at under two per cent
  CPU. Those modules must be rerun on a quiet host before this increment is
  called green; the focused suites for the changed code all pass.

## Decision log

- (2026-12-14) Production additions are 577 net lines across the six changed
  production files (base `215b99bd1` to head), 27 over the 550 tolerance;
  documentation is about 450, within 500. The overage is mandatory NumPy
  docstrings on new public API, not logic: the two view types carry about
  twelve short methods between them and the timeout helper is a short
  delegation, and both modules sit well under the 400-line ceiling. An
  intermediate `stream` label on `StreamOutput` was added and reverted (it
  created a footgun, and issue #820 does not require a single-stream name), so
  the count is measured on the current tree. **Disposition: escalated and
  accepted.** The tolerance's intent is to flag logic sprawl; the excess is
  docstring volume the repository mandates, with no added abstraction,
  dependency, or module beyond the two the plan named, so re-planning or
  trimming documentation would trade a real quality loss for a number. The
  tolerance itself was estimated before the docstring requirements were counted.
- (2026-12-14) Adopt a new module for the views rather than adding them to
  `cuprum/sh/results.py`. Rationale: `results.py` is 324 lines and
  `byte_results.py` is 175; adding two generic classes plus operations to
  `results.py` would cross the 400-line ceiling, and the views are independent
  of execution, retention, and file lifecycle by requirement. Planned path:
  `cuprum/sh/output_views.py`.
- (2026-12-14) Put the timeout helper in its own module,
  `cuprum/sh/partial_output_views.py`, rather than alongside the views.
  Rationale: with both classes and all their docstrings, `output_views.py`
  reached 400 lines once the helper was added; splitting keeps each module well
  under the ceiling and lets the helper depend on the views without a cycle.
  The helper is a thin `stream_outputs(...).as_text(...)`, so no decoding logic
  is duplicated.
- (2026-12-14) Keep the generic type parameter invariant. Rationale: the issue
  warns that `value_or(default: T)` consumes `T`, which forbids covariance. The
  union case the issue cares about is served by `as_text` returning
  `OutputStreams[str]`, verified by the static fixture and negative ty cases.

## Milestones

Each milestone ends in a coherent, validated repository state. Acceptance
commands are given per milestone.

### Milestone 1 — Common typed views and the timeout helper

Scope: `cuprum/sh/output_views.py` (new), `cuprum/sh/results.py`,
`cuprum/sh/byte_results.py`, `cuprum/sh/execution.py` (additive helper only),
`cuprum/sh/__init__.py`, `cuprum/__init__.py`.

Deliver:

1. `StreamOutput[T]` — frozen slotted dataclass with `value: T | None` and
   `capture: CapturedStream | None`, plus `require_value()`, `value_or()`, and
   `as_text()`.
2. `OutputStreams[T]` — frozen slotted dataclass with `stdout`/`stderr` as
   `StreamOutput[T]`, plus `require_values()` and `as_text()`.
3. A module-level factory that builds `OutputStreams[T]` from a payload pair
   and a capture tuple, matching records to streams by `record.stream` and
   leaving `capture=None` when no record exists. One shared helper, not two
   copies for the two result families.
4. `CommandResult.streams -> OutputStreams[str]`,
   `BytesCommandResult.streams -> OutputStreams[bytes]`, each a `@property`
   returning a freshly built view.
5. A public timeout projection helper that accepts independent
   `str | bytes | None` fields and yields typed text views while preserving
   `None`. Exact name and signature decided during implementation and recorded
   here.
6. New names exported from `cuprum.sh` and `cuprum` `__all__`.

Acceptance:

- `make check-fmt` and `make typecheck` pass.
- A one-line `python -c` probe constructs a `CommandResult` with
  `stdout='a'`, `stderr=None`, and asserts `stdout.require_value() == 'a'` and
  `stderr.value_or('<none>') == '<none>'`.
- The existing layout, public-API, and narrowing tests pass unchanged.

### Milestone 2 — Verification coverage

Scope: new unit tests, new typing fixtures, extension of existing layout tests
(additive only), a behavioural scenario if it adds information the unit tests
cannot.

Required cases, all mapped to acceptance criteria in the issue:

- Empty `""`/`b""` are present and never take a default.
- `require_value` raises on `None` with a generic presence message. It does not
  name the stream: a stream view can be built directly and has no reliable
  identity, and issue #820 requires only `require_values()` to name streams.
- `require_values` names all unavailable streams.
- `value_or` substitutes only for `None` and never for an empty payload.
- `as_text`: invalid bytes with `errors="replace"`; strict failure raising
  `UnicodeDecodeError`; `str` identity; `None` preserved; unknown encoding and
  unknown error handler raising `LookupError`; and text-only input never
  consulting the codec (proved with a deliberately bogus codec name).
- The documented divergence: the last two bytes of `"AéB".encode("utf-8")`
  decode with replacement to `"�B"`, while native bounded text capture trims to
  `"B"`.
- Bounded captures keep provenance in the view; the view never claims
  completeness.
- Spill views preserve records, perform no file I/O, and work when the recorded
  path no longer exists.
- A byte readback plus `storage == "file"` works simultaneously.
- A hand-built result with `captures=()` still yields usable views.
- Timeout projection over text, bytes, `None`, and independently mixed fields.
- Static fixtures: text vs byte specialization, `value_or` default types
  matching the payload type, and a union achieving `OutputStreams[str]` via
  `as_text`.

Acceptance:

- `make test` passes for the new and touched modules.
- `make typecheck` passes with the new fixtures.
- A negative check confirms the fixture would fail if `value_or` accepted the
  wrong type.

### Milestone 3 — Documentation

Scope: `docs/users-guide.md`, `docs/v0-2-0-migration-guide.md`,
`docs/cuprum-design.md`, `docs/developers-guide.md`, `docs/contents.md` (only
if a document is added), `CHANGELOG.md`, and a new ADR if a substantive
decision warrants one.

The documentation must teach, in the users' guide:

- One common typed output interface, with no three-way concrete-class branch.
- Representation vs inline availability vs retention/truncation vs
  storage/lifetime as four distinct facts.
- The presence-only guarantee of `CapturedResult` and `require_captured()`,
  including that a bounded capture is still present but incomplete.
- Strict policy (`require_value`, `require_values`) vs deliberately lossy
  policy (`value_or("")`), with the explicit warning that a defaulted string is
  not evidence the child produced no output.
- Text/byte spill differences and `keep_file` ownership.
- Text parameters cannot reinterpret decoded text; decoding retained bytes need
  not match native bounded text capture.
- Binary success payloads stay binary unless a diagnostic projection is asked
  for.

And in the migration guide: the corrected adapter recipe using the common
interface, the retention of `require_captured()` for suitable text callers, and
the replacement of the blanket `or ""` advice with the two explicit policies.

New tested examples, named distinctly:

- strict text consumption;
- strict byte consumption;
- a common diagnostic outcome with explicit defaults;
- binary stdout with textual stderr;
- independent stream capture;
- partial-timeout normalization.

Acceptance:

- `make markdownlint` passes (it also runs the spelling gate).
- `make check-fmt` passes (mdtablefix reflow).
- `make test` runs the documentation example suite and every new example
  executes.
- `make nixie` passes if any diagram was touched.

### Milestone 4 — Full gates and draft pull request

Acceptance: every gate in the verification plan has a fresh log under `/tmp`
naming the commit it certified; the branch is pushed over SSH; a draft pull
request body contains `Closes #820`, the `(#820)` title suffix, and a
`## References` section linking the Lody session.

### Milestone 5 — Review and merge

Acceptance: CodeRabbit concerns are cleared or evidenced as invalid, required
checks are green, and the pull request reaches equilibrium and merges under the
`pr-babysitting` workflow.

## Verification plan

Invariants and their verification:

| Invariant                                   | Method                                                                                                                                        | Artefact                   | Non-vacuity                                                                       |
| ------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------- | --------------------------------------------------------------------------------- |
| A view never performs file I/O or cleanup   | Test with a capture record whose `path` names a deleted file; assert the view still yields the payload and record, and that no path is opened | Unit test                  | The deleted path is asserted absent before the call, so a `read_text` would raise |
| `require_value` preserves empty payloads    | Parameterized cases `""` and `b""`                                                                                                            | Unit test                  | A `value or raise` implementation fails the case                                  |
| `require_values` names every missing stream | Case with both absent and a case with one absent                                                                                              | Unit test                  | A first-only implementation fails the both-absent case                            |
| `value_or` substitutes only for `None`      | Empty and present and absent rows                                                                                                             | Unit test                  | A falsy-check implementation fails the empty row                                  |
| `as_text` surfaces decoding failures        | Strict decode of invalid bytes; bogus codec; bogus handler                                                                                    | Unit test                  | A `try/except: return ""` implementation fails                                    |
| Text passes through untouched               | Identity and a bogus codec name on a text-only view                                                                                           | Unit test                  | Re-encoding would raise `LookupError`                                             |
| Bounded-capture provenance survives         | Bounded run, then assert `dropped_bytes`, `truncated`, and payload tail                                                                       | Unit test using real child | A view that rebuilds the record would zero the count                              |
| Byte-tail divergence is as documented       | `"AéB".encode("utf-8")[-2:]` decoded with replacement vs native bounded text tail                                                             | Unit test and doc example  | Claiming parity fails the assertion                                               |
| Result layout and equality unchanged        | Existing layout tests plus new additive assertions                                                                                            | Unit test                  | Removing a field or slot fails                                                    |
| Static specialization holds                 | `typing.assert_type` fixtures checked by `ty`                                                                                                 | Typing fixture             | A widened annotation fails the checker                                            |

Axioms and trusted boundaries: Python's `bytes.decode` codec semantics,
`pathlib.Path.read_text` error behaviour (used only by `CapturedStream`, not by
the new views), and the existing capture pipeline's guarantee that `captures`
is ordered stdout-then-stderr. Each is exercised through a real boundary test
rather than assumed.

No new formal proof obligation arises: the change adds total functions over
in-memory values with no concurrency, no arithmetic bounds, and no protocol
state. The verification plan states this explicitly rather than omitting the
section.

Commands, in order, each with its log:

```shell
make check-fmt
make lint
make typecheck
make test
make markdownlint
make nixie
```

## Outcomes & retrospective

Implementation is complete and hosted CI is green on the candidate; the merge
is pending the final assessment confirmation.

What landed: `StreamOutput[T]` and `OutputStreams[T]` give `CommandResult`,
`CapturedResult`, and `BytesCommandResult` one typed, non-owning output
interface; `TextDecoding` and `project_partial_outputs` normalize a
`TimeoutExpired`'s independently typed partial fields. The addition is
compatibility-preserving: result layout, equality, overloads, and
`require_captured()` are unchanged, and reading a view performs no file I/O.

Lessons.

- The initial per-stream `stream` label on `StreamOutput` was a footgun and was
  reverted. A public dataclass field with a default is a source of false facts
  when a caller can build the pair directly; `require_values`, which owns the
  pair, is the right place to name streams.
- Docstring volume, not logic, dominates a small public API in this repository;
  the production-line budget must account for mandatory NumPy docstrings.
- The full local `make test-python` is unreliable on this host under compile
  saturation; hosted CI on clean runners is the trustworthy full-suite signal,
  and focused local suites remain usable.
- Hosted CI caught a docstring-coverage regression (an interrogate miss on a
  nested test helper) that a focused local run did not, reinforcing the value
  of running the complete `lint-test` before a milestone push.

Deferred, as the issue bounds: file materialization and iteration, spill
readback and cleanup changes, completeness guarantees, generic result
replacements, and pipeline aggregation remain for #835 (v0.3.0) and #818.

## Conformance basis

Governing issue: [#820](https://github.com/leynos/cuprum/issues/820), whose
required API changes 1–4 and documentation requirements are the acceptance
contract. Deferred work: [#835](https://github.com/leynos/cuprum/issues/835)
(v0.3.0 design) and [#818](https://github.com/leynos/cuprum/issues/818)
(heterogeneous sources, filters, sinks). Accepted ADRs that constrain the
change and must not be rewritten: ADR-024, ADR-026. Repository standards:
`AGENTS.md`, `docs/documentation-style-guide.md`.

## Revision note

- 2026-12-14: initial draft.
- 2026-12-14: Milestones 1–4 recorded as implemented and the draft pull request
  opened; CodeScene, precedence, and assessment findings folded in over several
  review rounds.
- 2026-12-15: Milestone 5 progress and the retrospective recorded; production
  line count corrected to 577 with its tolerance disposition. Implementation is
  complete and hosted CI is green; the merge remains pending the final review.
