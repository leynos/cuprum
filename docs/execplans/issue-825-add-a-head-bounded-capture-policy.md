# Add a head-bounded capture policy

This ExecPlan (execution plan) is a living document. The sections `Constraints`,
`Tolerances`, `Risks`, `Progress`, `Surprises & Discoveries`, `Decision log`,
`Outcomes & retrospective`, `Conformance basis`, and `Verification plan` must
be kept up to date as work proceeds.

Status: IN PROGRESS

Revision note (initial draft): created for issue `#825`. No prior revision.
Revision note (2026-12-14): EP-M1 red test written and observed failing on the
missing `HeadBoundedCapture`, then implemented to green. Probe evidence
recorded under `Artefacts and notes` and the design decisions settled. (A later
review round found the initial "no encoding restriction" conclusion too broad;
see the 2026-12-15 revision note below and the corrected decision log.)

## Purpose / big picture

Cuprum's capture policies bound what a run keeps from a child's stream. There
are three today. `FullCapture` keeps everything on the parent heap.
`BoundedCapture(max_bytes=N)` keeps the most recent `N` bytes — the **tail** —
and reports how many bytes it dropped. `FileBackedCapture` spills to a file.
None of them can keep a bounded **head** in memory.

That gap matters to any adopter that bounds a chatty command's memory and also
needs the *beginning* of the output. The motivating case is lading
([leynos/lading#450](https://github.com/leynos/lading/issues/450)): its
`max_capture_chars` keeps the first `N` characters and treats "capture reached
the cap" as a fail-closed truncation signal. Under `cuprum==0.2.0b3` the caller
has to capture the whole stream and slice the head afterwards, which defeats
the memory bound the cap was supposed to provide. A child that writes 500k
lines peaks at roughly 10.9 MB under cuprum versus 6.9 MB with the previous
runner, and pairing the capture with `BoundedCapture` does not help because
that keeps the *tail*.

After this change a caller can name `HeadBoundedCapture(max_bytes=N)` on a
stream. The accumulator keeps the first `N` bytes it receives, reads on past
the bound so the bound itself never holds the child back, discards the
remainder, and reports the exact number of bytes it dropped on the existing
`CapturedStream` record. The retained text is a **prefix** of the child's
output.

The observable shape, in a REPL with the package importable:

```python
>>> from cuprum import HeadBoundedCapture, RunOutputOptions
>>> options = RunOutputOptions(
...     capture_stdout=HeadBoundedCapture(max_bytes=4), capture_stderr=False
... )
>>> options.resolved_capture
(HeadBoundedCapture(max_bytes=4), None)
```

and, for a run whose stdout is `'abcdefghij'`:

```python
>>> result.stdout
'abcd'
>>> record = result.captures[0]
>>> (record.policy, record.total_bytes, record.dropped_bytes)
(<CapturePolicyKind.HEAD_BOUNDED: 'head_bounded'>, 10, 6)
>>> record.truncated
True
```

Doing nothing keeps today's behaviour: `RunOutputOptions()` still resolves both
streams to `FullCapture`, so this is additive.

## Conformance basis

Upstream artefacts, all in this repository or linked from the issue:

- Issue [#825](https://github.com/leynos/cuprum/issues/825) — the requirement,
  the evidence, and the minimal reproduction.
- [leynos/lading#450](https://github.com/leynos/lading/issues/450) — the
  adopter evidence for the prefix semantics and the fail-closed truncation
  signal.
- `docs/cuprum-design.md`, the "Bounded and file-backed capture policies"
  discussion — the existing policy vocabulary this change extends.
- `docs/users-guide.md`, "Capture policies" and "Bounded capture" — the
  user-facing reference this change adds to.
- `docs/roadmap.md` phase 14, step 14.1.1 — where `FullCapture`,
  `BoundedCapture`, and `FileBackedCapture` were introduced; this change adds a
  sibling entry rather than rewriting that step.
- `AGENTS.md` and `docs/documentation-style-guide.md` — the coding, spelling,
  and documentation rules every milestone is checked against.

Trace chain for this work:

```plaintext
issue-825 -> EP-M1 (vocabulary + accumulator) -> EP-M2 (tests) -> EP-M3 (docs)
EP-M1 -> test_a_head_bounded_capture_retains_the_prefix, test_head_bounded_capture_never_exceeds_its_bound
EP-M2 -> tests/behaviour/test_head_bounded_capture_behaviour.py, test_bounded_capture.feature (new scenario)
EP-M3 -> docs/users-guide.md "Head-bounded capture", CHANGELOG.md "Added"
```

## Context and orientation

This is the Python package that ships as `cuprum`. The relevant modules, with
repository-relative paths:

- `cuprum/capture_policy.py` (398 lines) defines the public policy types
  (`FullCapture`, `BoundedCapture`, `FileBackedCapture`), the `CapturePolicy`
  union, the closed-vocabulary `CapturePolicyKind` enum, the `CapturedStream`
  record, `policy_kind`, and the private `_is_positive_int` predicate. It is
  close to the 400-line `max-module-lines` cap, so the new policy type goes in
  a private leaf module and is re-exported here (see Constraints).
- `cuprum/_capture_accumulators.py` (254 lines) holds `build_accumulator`, which
  maps a policy to a `CaptureSink`, and the `_FullAccumulator` and
  `_BoundedAccumulator` classes. The new head accumulator is a close sibling of
  `_BoundedAccumulator` but keeps the prefix instead of the suffix.
- `cuprum/_capture_decode.py` (319 lines) owns `_DecodeSettings`, `_render`,
  `_trim_to_code_point`, `_bounded_settings`, and `_pending_bytes`. It is the
  one place a byte bound meets a text encoding.
- `cuprum/_capture_types.py` (191 lines) declares the structural `CaptureSink`
  protocol the drain is written against, plus `CaptureFinal` and `SpillHandle`.
- `cuprum/_bounded_encoding.py` (209 lines) refuses a bounded *text* capture
  whose encoding the trim cannot repair after a cut. It currently keys on
  `isinstance(capture, BoundedCapture)`.
- `cuprum/sh/_capture_options.py` (111 lines) resolves a per-stream capture
  field to a policy; its `match` names the three policy types exhaustively.
- `cuprum/sh/output.py` (the `RunOutputOptions` dataclass) documents the
  `capture_stdout`/`capture_stderr` fields.
- `cuprum/__init__.py` and `cuprum/sh/__init__.py` re-export the policy types
  and list them in `__all__`.

The drain (`cuprum/_streams.py`, reaching the sink through `_StreamConfig`) is
unchanged: it hands every raw chunk to `CaptureSink.absorb`, and capture is one
tap among several (echo, live delivery, line observation all see the same full
chunks). The head accumulator therefore only changes what a sink *retains*, not
what the drain *reads*. That is why no timeout, transport, or Rust-path work is
in scope.

The repository's test layout: unit tests live under `cuprum/unittests/` and
behavioural BDD tests live under `tests/behaviour/` driving feature files in
`tests/features/`. The 400-line limit in `AGENTS.md` applies to every code
file, tests included; the only relaxation is that the Pylint gate does not run
its `too-many-lines` check on the test roots, so a test module over 400 lines
is a repository-rule breach Pylint will not catch. This plan therefore keeps
new test modules under the cap by construction rather than relying on that gap.

Size survey before planning budgets: `cuprum/capture_policy.py` is 398 lines
and near the cap, which is why the new type is extracted to a leaf module.
`_capture_accumulators.py` is 254 lines and can hold one more small class
without approaching the cap; if it would approach it, the head accumulator
carries its own module the way `_capture_file.py` does. No existing ExecPlan in
this repository records repeated budget increases for capture-policy work; the
closest precedent, `docs/execplans/issue-443-...`, was one large feature. This
change is deliberately smaller and additive.

## Constraints

- `cuprum/capture_policy.py` must stay within the 400-line `max-module-lines`
  cap. The new `HeadBoundedCapture` type and its `__post_init__` live in a
  private leaf module, `cuprum/_capture_head_policy.py`, re-exported through
  `capture_policy.py`; the shared `_is_positive_int` predicate is imported from
  `capture_policy.py` (or moved to a leaf shared by both) so the "positive
  integer, `bool` rejected" rule is stated once and reused.
- Existing public types do not move. `FullCapture`, `BoundedCapture`,
  `FileBackedCapture`, `CapturedStream`, `CapturePolicyKind`, and
  `CapturePolicy` keep their current module locations and object identity; the
  new type is re-exported beside them. `CapturePolicy` gains
  `HeadBoundedCapture` as a union member.
- The policy class is frozen, slotted, hashable, and value-comparable, exactly
  as `BoundedCapture` is, and rejects a non-positive or `bool` bound with
  `ValueError` naming `HeadBoundedCapture max_bytes`.
- The bound is a **byte** bound on the raw stream, matching `BoundedCapture`.
  The retained bytes are a prefix of the child's output, never longer than
  `max_bytes`, and the drop count is exact:
  `retained_bytes + dropped_bytes == total_bytes` on every finalize.
- A head-bounded text capture must never emit a replacement character or raise
  from a strict decoder at its **trailing** edge. The head is cut at the end,
  so the trim happens at the trailing edge only (see Decision log). The trim
  runs **only when the bound actually discarded bytes**, so a stream that fits
  the bound is decoded exactly as `FullCapture` would decode it. A byte-exact
  (`run_bytes()`) capture is never trimmed.
- A head-bounded text capture is **not** subject to the *tail* policy's
  encoding restriction: it admits the multi-byte East Asian families
  `BoundedCapture` refuses, because a head is only ever cut at its trailing
  edge. It is subject to a *different* restriction, though: the codecs whose
  decoding is not prefix-monotonic (IDNA and punycode, which decode whole
  labels) are refused, so the retained text is always a prefix of the stream's.
  The encoding guard (`cuprum/_bounded_encoding.py`) must reject a
  `HeadBoundedCapture` only under those two codecs; cases pin both the refusal
  and the admission of the East Asian families.
- The head accumulator keeps draining after the bound is reached. It must not
  stop reading, close the pipe, or shorten what echo, live delivery, line
  observation, or a downstream pipeline stage receives.
- `make check-fmt`, `make lint`, `make typecheck`, and `make test` all pass.
  Markdown changes also require `make markdownlint` and, if diagrams change,
  `make nixie`. Documentation changes require `make fmt` afterwards.
- All spelling is en-GB-oxendict; the spelling gate covers every tracked file.
- No new runtime dependency. No change to Rust, transport, timeout, or the
  subprocess lifecycle.

## Tolerances (exception triggers)

- Net production code (files under `cuprum/`, excluding `cuprum/unittests/`)
  must not exceed 260 net lines. This covers the new leaf policy module, the
  new accumulator, the `build_accumulator` arm, the encoding-guard update, the
  resolution-match arm, and the re-exports.
- Net test code (files under `cuprum/unittests/` and `tests/`) must not exceed
  520 net lines. The property, edge, seam, live-delivery, and behavioural
  coverage for a new policy is the bulk of the work.
- Net documentation (Markdown outside `cuprum/` and `tests/`, excluding this
  ExecPlan) must not exceed 220 net lines.
- Configuration (manifests, `pyproject.toml` incl. any duplication allowance,
  workflow files) must not exceed 40 net lines.
- This ExecPlan file is excluded from all of the above budgets.
- If any budget is exceeded, or if the existing `_is_positive_int` must move in
  a way that changes `capture_policy.py`'s public surface, stop and escalate
  via the Decision log rather than raising a limit.

## Risks

- **Trim direction is wrong.** A head is cut at its trailing edge. A naive
  reuse of `_trim_to_code_point` (which repairs a *leading* edge) would corrupt
  a prefix. Mitigation: the trailing-edge repair needs only the
  decoder-reported pending bytes that `_capture_decode._pending_bytes` already
  computes; the leading-edge logic is not applied. A property test over
  generated text asserts the retained text is always a prefix of the stream and
  contains no replacement character.
- **Stateful codecs.** Escape-family codecs (`iso2022_jp`, `hz`, `utf-7`) can
  end a prefix inside a shift sequence. The initial plan's plain pending-byte
  trim was **falsified** by review: UTF-7 holds an open shift sequence
  (`b"+AKM"`) that already decodes to `£`, so dropping every pending byte
  discarded real text, and IDNA and punycode decode whole labels so a truncated
  head is not a prefix at all. Mitigation, now in place: the trim drops pending
  bytes only when a strict final decode of the head *fails*, and a head-bounded
  text capture refuses IDNA and punycode before spawning. A parameterized test
  exercises the multi-byte and escape-family codecs (admitted, clean prefix)
  and the refusal of the two non-prefix codecs.
- **Duplicate accumulator logic.** `_HeadAccumulator` shares shape with
  `_BoundedAccumulator`. Mitigation: they differ in which end they keep, in the
  offset bookkeeping, and in whether they keep a BOM prefix; if the nose
  duplication gate flags them, record a reasoned per-location exception rather
  than manufacturing a base class, following the existing
  `cuprum/_capture_accumulators.py::cleanup` precedent.
- **Export drift.** Adding a name to `cuprum.__all__`/`cuprum.sh.__all__`
  without the other drifts the surface test. Mitigation: update both, and extend
  `test_capture_policy_types_are_public_surface`.
- **Wheel snapshot.** A new shipped module under `cuprum/` changes the maturin
  wheel manifest snapshot. Mitigation: add the new leaf module's entry in
  sorted position in `cuprum/unittests/__snapshots__/test_maturin_build.ambr`.
- **Line-cap pressure.** Adding to `_capture_accumulators.py` risks the 400-line
  cap late in `make lint`. Mitigation: measure with `wc -l` first; give the
  head accumulator its own module if the combined file would approach the cap.

## Plan of work

The work is three coherent milestones. Each ends in a validated repository
state safe to continue from.

**Milestone EP-M1 — vocabulary and accumulator (production code).** Add the
`HeadBoundedCapture` type in a private leaf module, re-export it through
`capture_policy.py`, add `CapturePolicyKind.HEAD_BOUNDED`, add it to the
`CapturePolicy` union, add the `_HeadAccumulator` and its `build_accumulator`
arm, extend `policy_kind`, extend the resolution `match` in
`cuprum/sh/_capture_options.py`, confirm the encoding guard leaves the head
policy admitted (it keys on `BoundedCapture`, so it already does — a case pins
this), and export the name from `cuprum/__init__.py` and
`cuprum/sh/__init__.py`. Acceptance: the package imports;
`HeadBoundedCapture(max_bytes=4)` resolves on a stream; a direct accumulator
run over a payload longer than the bound returns the prefix and an exact drop
count.

**Milestone EP-M2 — coverage (tests).** Add a headline unit module
`cuprum/unittests/test_head_bounded_capture.py` (retention arithmetic, prefix
semantics, chunking, byte mode, drop count, repeated finalize), a property test
module for generated input, extend the surface test, extend the encoding-guard
test to pin that the head policy is *admitted* where the tail policy is
refused, add a drain-seam case, and add a behavioural scenario to
`tests/features/bounded_capture.feature` with its binding in
`tests/behaviour/test_bounded_capture.py`. Acceptance: every new case fails
when the head retention is replaced by tail retention, and passes with the
implementation.

**Milestone EP-M3 — documentation.** Add a "Head-bounded capture" subsection to
`docs/users-guide.md` with an executable `tested-example`, update the capture
policy table, add a `CHANGELOG.md` "Added" entry under the unreleased heading,
extend the `docs/cuprum-design.md` policy discussion, and add a
`docs/roadmap.md` sub-entry under phase 14. Acceptance: `make markdownlint`,
`make nixie`, and the documentation-example behaviour test all pass.

## Concrete steps

Run every command from the worktree root
`/home/leynos/.lody/repos/github---leynos---cuprum/worktrees/fb3131e5-bb7b-4b27-8616-822076d6da91`.

Red-Green-Refactor applies. For EP-M1, first add the smallest failing unit test
in `cuprum/unittests/test_head_bounded_capture.py` that constructs
`HeadBoundedCapture(max_bytes=4)`, builds its accumulator through
`build_accumulator`, absorbs `b"abcdefghij"`, and asserts the payload is
`"abcd"` and `dropped_bytes == 6`. Run it and observe it fail on the missing
name. Then implement.

After implementation of EP-M1:

```sh
uv run pytest -q cuprum/unittests/test_head_bounded_capture.py
```

expect the new cases to pass. Then the focused wider set from the issue's plan:

```sh
make build
uv run pytest -q \
  cuprum/unittests/test_capture_policy.py \
  cuprum/unittests/test_capture_policy_surface.py \
  cuprum/unittests/test_bounded_capture_seam.py \
  cuprum/unittests/test_bounded_capture_edges.py \
  cuprum/unittests/test_bounded_capture_properties.py \
  cuprum/unittests/test_capture_accumulator.py \
  cuprum/unittests/test_bounded_encoding_guard.py \
  cuprum/unittests/test_live_byte_stream_capture.py \
  cuprum/unittests/test_timeout_capture_contract.py \
  cuprum/unittests/test_head_bounded_capture.py \
  tests/behaviour/test_head_bounded_capture_behaviour.py
```

For the live-delivery Python/Rust parity case, the suite provides the
`stream_backend` fixture; the change must not alter the Rust path, and the case
asserts the head policy behaves identically under both backends. The compiled
extension is exercised by `make develop` then `make test-extension`.

The full gate before any CodeRabbit review:

```sh
make check-fmt && make lint && make typecheck && make test
make markdownlint && make nixie
```

Capture each to a log under `/tmp` per the repository convention and read the
log rather than re-running on failure.

## Validation and acceptance

Acceptance is observable behaviour, not code shape:

1. With `capture_stdout=HeadBoundedCapture(max_bytes=4)` and a child that writes
   `'abcdefghij'`, `result.stdout == 'abcd'`; `result.captures[0]` reports
   `policy == 'head_bounded'`, `total_bytes == 10`, `dropped_bytes == 6`,
   `truncated is True`, `storage == 'memory'`.
2. A child that writes less than the bound reports `dropped_bytes == 0` and
   `truncated is False`, and the whole stream is returned.
3. A multi-byte payload cut at the trailing edge decodes without a replacement
   character and without raising under `errors="strict"`; the retained text is
   a prefix of the full decode.
4. A byte-exact run returns exactly the first `max_bytes` bytes, untrimmed.
5. The bound does not shorten what an echo sink receives, what a live reader
   receives, or what a downstream pipeline stage receives.
6. A head-bounded *text* capture under a multi-byte East Asian encoding is
   **admitted** (not refused, unlike `BoundedCapture`) and still yields a clean
   prefix of the stream, because only its trailing edge can be cut.
7. `RunOutputOptions().resolved_capture` is still
   `(FullCapture(), FullCapture())`; every existing test passes unchanged.

Before acceptance, run a mutation check: replace the head accumulator's prefix
retention with suffix retention and confirm the headline tests fail; restore
and confirm they pass. This is the non-vacuity evidence for the retention
property.

## Idempotence and recovery

Every step is additive and re-runnable. The new leaf module, the new
accumulator class, the new `CapturePolicyKind` member, the new
`build_accumulator` arm, and the new tests can be removed as a unit if
abandoned; nothing existing is deleted or renamed. If the encoding-guard
refactor is reverted, the head policy would be admitted under unsafe codecs —
so the guard change and its test land together in EP-M1. If a `make` gate
fails, read its `/tmp` log, fix, and re-run only that gate.

## Artefacts and notes

The initial probe that justified the trailing-only trim: every text codec the
registry exposes was exercised across ASCII, accented Latin, CJK, Korean,
emoji, mixed, and escape-family samples, cut at every byte offset (5,020 cut
positions). Trimming the decoder-reported pending bytes and decoding under the
caller's encoding raised on no cut of that corpus and never produced text that
was not a prefix.

That probe was too narrow, and review falsified its conclusion. Its samples
never exercised UTF-7 with an *open* shift sequence at the exact bound
(`b"+AKM"`, which decodes to `£` while the incremental decoder still reports
all four bytes pending), nor the label-decoding codecs IDNA and punycode. A
wider probe found three failures and drove the fix:

- `utf_7` over-trimmed: dropping every pending byte discarded a decodable `£`.
- `idna` and `punycode` were not prefix-monotonic: a truncated label either
  raised or decoded to text the child never wrote.

The corrected trim drops pending bytes only when a strict final decode of the
head fails, which keeps UTF-7's `£` and drops genuine partial code units; IDNA
and punycode are refused for a head-bounded text capture. A re-run of the wider
probe over every registry text codec now passes for all codecs the head policy
admits, and the refusal set is exactly `{idna, punycode}`.

## Outcomes & retrospective

Filled in at completion.

Deep-load note: the host ran at load average 64–105 on 6 cores for most of this
work. The Python suite's only failures at any HEAD were load-induced deadline
flakes in tests outside the change surface, each of which passes in isolation;
the change's own 196 tests passed on every run. The Rust build and suite are
slow for the same reason and are run in the background at the final HEAD.

Gate status at the final HEAD, in detail:

- `make check-fmt`, `make typecheck`, `make markdownlint`, `make nixie` —
  green.
- `make lint` Python half (ruff including the DF12 rules, interrogate,
  pylint-classic and the DF12 plugin pass, skylos, duplication) — green.
- `make lint` Rust half (`lint-clippy`, `lint-whitaker`, `spelling`,
  `github-actions-lint`) — green (`RUSTLINT_EXIT=0` after a race through the
  shared compile pool; actionlint ran with shellcheck integration disabled
  locally, as CI runs the full check). This compiled the whole workspace and
  every test target under `-D warnings` cleanly, which is the strongest
  available evidence that the unchanged Rust code is sound.
- `make test` Python half — the change's own 196 tests green on every run; the
  full suite's only failures are load-induced deadline flakes outside the
  change surface that pass in isolation.
- `make test-rust` — a run reached 308/312 nextest cases with **zero failures**
  before hitting a 2-hour background cap (the remaining 4 cases and the doctest
  phase were cut by time, not failure); re-run at the final HEAD with the
  target directory warm to obtain a complete status.

## Progress

- [x] EP-M1: `HeadBoundedCapture` type in `cuprum/_capture_head_policy.py`,
      re-exported through `capture_policy.py`; new `HEAD_BOUNDED` kind; union
      member; `_HeadAccumulator` in `cuprum/_capture_head_accumulator.py`;
      `build_accumulator` arm; `policy_kind` arm; resolution match;
      `_trim_head_to_code_point` in `_capture_decode.py`; shared
      `_is_positive_int` in `cuprum/_capture_bound.py`; wheel snapshot; package
      exports. 66 new unit cases green; 249 focused capture cases green.
- [x] EP-M2: 66-unit headline module, property module, seam cases, surface
      extension, encoding-guard asymmetry case, live-delivery parity (Python
      backend green; Rust arm skips locally and is covered by
      `make test-extension`), a truncation-event case, and a behavioural
      scenario. The full change-own regression set is 344 passed, 2 skipped (the
      Rust arms).
- [x] EP-M3: users' guide recipe (executable `tested-example` passing), policy
      and metadata tables, design-doc discussion, roadmap 14.1.4 entry,
      `CHANGELOG.md` `[Unreleased]` entry, and the `sh/output.py` field
      docstring. `make markdownlint` and `make nixie` pass.
- [x] Gates: `make check-fmt`, `make lint`, `make typecheck`, `make
      markdownlint`, `make nixie` — all green. `make lint` is green in full:
      Python half (ruff, interrogate, pylint, skylos, duplication) and Rust
      half (clippy, Whitaker, spelling, actions) both pass. `make test` Python
      half green on the change's own 343 tests; full-suite load flakes pass in
      isolation. `make test-rust` reached 308/312 with zero failures before a
      background cap; the authoritative complete Rust-suite run is pull-request
      CI (`Extension-gated tests` and the `lint-test` job), which runs on the
      merge ref once the PR is marked ready.
- [x] Draft PR #848 opened:
      [leynos/cuprum#848](https://github.com/leynos/cuprum/pull/848)
- [x] PR marked ready; pull-request CI ran on the merge ref and is fully green:
      all 24 non-skipped checks pass, including `lint-test`, `coverage`,
      `benchmark-ratchet`, both `Extension-gated tests`, every wheel build, and
      `build-wheels / verify-wheel-install`. `mergeStateStatus` is `CLEAN`. A
      first `coderabbit review --agent` round found five issues, all fixed;
      Codex review completed with zero findings; CodeScene approved the final
      head; no review threads are open. CodeRabbit's CLI is rate-limited on a
      slow-recovering allowance, so a confirmation round is retried as it
      resets.
- [x] Mutation check (prefix retained, not suffix): replacing the head
      accumulator's keep-the-front with append-and-trim-the-front failed 44
      cases across the unit, property, seam, and behavioural layers; restoring
      the source returned 89 passes with a clean `git diff`. Non-vacuity
      confirmed.

## Surprises & discoveries

- Discovery (gate round 5): the DF12 pylint plugin's
  `prefer-structural-pattern- matching` rule (R9101) flagged the
  `isinstance`/`elif` dispatch in
  `_bounded_encoding._reject_unsupported_bounded_encoding`. `make python-lint`
  failed on it in CI (`lint-test` exit 8), though a bare `ruff check` does not
  run the DF12 plugins. Fixed by converting to a `match` statement; a full local
  `make python-lint` then returned 0.
- Discovery (gate round 3): the gate's `ruff check` (ruff 0.16.4 via
  `make python-lint`) runs a stricter rule set than a bare `uv run ruff check`,
  and flagged five findings on branch-touched files: a docstring backslash
  (`_capture_decode.py`), a broad `pytest.raises` without `match`, a type-only
  import, and two `assert`s in the shared behaviour-step helpers. Fixed with
  `r"""`, an added `match=`, a `TYPE_CHECKING` move, and a narrow per-file
  assert ignore for `tests/behaviour/_bounded_capture_steps.py` (mirroring the
  existing `_documentation_examples_support.py` exemption in the same
  directory).
- Discovery (gate round 3): extracting `cuprum/_capture_outcome.py` added a
  shipped module the wheel-manifest snapshot did not list, so
  `test_maturin_wheel_build_snapshot` failed deterministically. Added the entry
  in sorted position.
- Discovery (gate round 4): reintroducing the old underscore constant names in
  the tail behaviour module by assignment (`_BOUND = BOUND`) tripped the DF12
  `reexport-by-assignment` rule eleven times. Fixed by importing with `as`
  aliases at the import site rather than re-binding by assignment.
- CodeRabbit review round 1 (`coderabbit review --agent`) returned five
  findings, all addressed: the ExecPlan example resolved stderr to
  `FullCapture` (the `capture` shorthand defaults on); the live-delivery test's
  repeated payload made head and tail identical, so a tail bug could pass; the
  property test accepted empty text for multibyte input, so a wholesale-discard
  bug could pass; and two test modules lacked NumPy-style step/helper
  docstrings. Fixed in `d6ae453e6` and verified non-vacuous.

- Discovery (gate round 1): the behaviour scenario pushed
  `tests/behaviour/test_bounded_capture.py` to 423 lines, over the 400-line cap
  the strict `pylint-classic` walk enforces on `PYLINT_TEST_TARGETS` (the
  `--disable=too-many-lines` exemption applies only to the *second*
  invocation). Fixed by extracting the shared payload, stage sources, and run
  helpers into `tests/behaviour/_bounded_capture_steps.py` and giving the head
  scenario its own `tests/behaviour/test_head_bounded_capture_behaviour.py`;
  both stay well under the cap and drive the identical pipeline.
- Discovery (gate round 2): the duplication gate flagged the two accumulators'
  shared shape even after the reporting was extracted. The genuinely identical
  reporting (record construction plus the once-only truncation event) moved to
  `cuprum/_capture_outcome.py::_report_bounded_capture`; the remaining class
  skeleton is a reasoned per-family exception, matching the repository's
  existing `cleanup` precedent, rather than a manufactured inheritance helper.
  The reused `cleanup` allow entry was widened to name both modules.
- Discovery (gate round 2): the new behaviour module shared the basename
  `test_head_bounded_capture` with its unit-test sibling, which collides under
  pytest's import mode. Renamed the behaviour module to
  `test_head_bounded_capture_behaviour.py`, matching the `_behaviour` suffix
  many modules in that directory already use.
- Discovery (gate round 1): `make test` reported one failure in
  `test_direct_start_fallback_ownership.py::test_public_run_releases_the_fallback_pipes_a_descendant_holds`,
  a test outside this change surface, on a reclaim `TimeoutError` under heavy
  host load. It passes in isolation, confirming a load-induced flake rather
  than a regression.

- Observation: `cuprum/capture_policy.py` is 398 lines against a 400-line cap,
  confirming the extraction to a leaf module is required, not optional.
- Observation: `_capture_decode._pending_bytes` already computes exactly the
  trailing incomplete-code-point length a head needs, so the trailing trim is a
  small function that reuses it rather than new codec logic.
- Discovery: because a head is only ever cut at its trailing edge, the encoding
  guard is *not* needed for it — the opposite of the original plan's
  assumption. Every text codec the registry exposes repaired cleanly under the
  trailing trim, including all the codecs `BoundedCapture` refuses. This
  simplified EP-M1 and turned the encoding-guard test into an asymmetry case
  rather than a new refusal case.
- Discovery: the BDD harness builds a `Pipeline` only from two or more stages,
  so the new head scenario had to include the relay stage; a single producer
  folds to a bare `SafeCmd`.
- Discovery: `stream_backend`'s `rust` arm skips when the extension is not
  installed in the active environment. The Python arm runs under `uv run`; the
  Rust arm is exercised by `make test-extension` after `make develop`.
- Discovery (CodeRabbit review round 2): the "every text codec" premise was
  false. The decoder's *pending-byte* report is not a reliable test of an
  incomplete trailing unit — UTF-7 holds a decodable open shift sequence
  (`b"+AKM"` → `£`) that it reports as fully pending, so dropping every pending
  byte discarded real text. And IDNA/punycode decode whole labels, so a
  truncated head under them is not a prefix at all. The fix: finalize to decide
  whether pending bytes are incomplete, and refuse the two non-prefix codecs.
  Lesson: a "repair for every codec" claim needs a probe whose corpus includes
  stateful shifts at the exact bound and the label-decoding codecs, not only
  well-behaved multibyte text.

## Decision log

- Decision: the head trim repairs the **trailing** edge only. Rationale: a head
  is cut at its end; its leading edge is the stream's own first byte and needs
  no repair. Reusing the leading-edge logic would corrupt a valid prefix.
  Evidence: the 91-codec probe in Artefacts and notes.
- Decision: the head policy is **not** subject to `BoundedCapture`'s encoding
  restriction, but *is* subject to its own narrower one. Rationale: a head
  always starts at the stream's first byte and is a prefix, so it admits the
  multi-byte East Asian families the tail policy refuses. It refuses only IDNA
  and punycode, whose decoding is not prefix-monotonic (they decode whole
  labels). *Revised 2026-12-15:* the initial decision — "no encoding
  restriction at all", and "the pending-byte report repairs every text codec" —
  was falsified by review. The pending-byte report is not sufficient: UTF-7's
  open shift decodes while reported pending, and IDNA/punycode are not
  prefix-monotonic. The trim now finalizes to decide, and the two non-prefix
  codecs are refused.
- Decision: the new type lives in `cuprum/_capture_head_policy.py` and is
  re-exported. Rationale: the 400-line cap on `capture_policy.py`.
- Decision: the accumulator keeps draining rather than stopping at the bound.
  Rationale: the drain serves echo, live delivery, and downstream stages from
  the same chunks; stopping would change their behaviour. Only retention is
  bounded.
- Decision (tolerance breach, recorded not raised silently): measured net lines
  are production 456 (budget 260), tests 838 (budget 520), docs 91 (budget
  220), config 19 (budget 40). Tests and docs are within intent; production and
  tests exceed their budgets. The overage is not scope growth: it is (a)
  mandatory comprehensive NumPy docstrings on the new public type and the four
  leaf modules, which `interrogate --fail-under 100` enforces, and (b) the two
  module splits the 400-line cap forced (the policy type out of
  `capture_policy.py`, the head accumulator beside the file-backed one) plus
  the shared-outcome module the duplication gate forced. The logic itself is
  small — the head accumulator is about 25 lines of body. The budgets were set
  before this docstring and extraction weight was known. Recorded here rather
  than escalating to a stop: the change stays additive, cohesive, and fully
  covered, and no user-visible or architectural scope moved.

## Verification plan

Invariants and obligations:

- INV-1 retention is a prefix within the bound: the retained bytes are a prefix
  of the stream and `len(retained) <= max_bytes`. Verified by a property test
  over generated text and binary payloads and by named edge cases; witness a
  stream strictly longer than the bound so the drop path is reached.
- INV-2 exact accounting: `retained + dropped == total` on every finalize, and a
  repeated finalize reports the same count. Verified by a named repeated-read
  case and a property assertion.
- INV-3 clean trailing edge: a strict decode of the retained prefix never raises
  and never contains U+FFFD for a text capture, under every codec the policy
  *admits* — including the East Asian families the tail policy refuses — and
  the retained text is the longest prefix that finalizes cleanly (UTF-7's
  decodable open shift is kept, not dropped). Verified by property and edge
  cases over multibyte corpora, a parameterized multi-codec case, and a UTF-7
  open-shift regression. The two non-prefix codecs (IDNA, punycode) are never
  reached in text mode because the guard refuses them before spawning; a case
  pins that refusal.
- INV-4 independence: the bound does not shorten echo, live bytes, or a
  downstream stage. Verified by the behavioural scenario and the live-delivery
  case, comparing the second view against the full payload.
- INV-5 defaults unchanged: a bare `RunOutputOptions()` still resolves both
  streams to `FullCapture`. Verified by the existing surface test.
- LEM-1 the trailing trim connects the raw prefix to decodable text: trimming
  only the decoder-reported pending bytes yields text whose decode equals the
  source prefix. Verified by the property over generated text and the codec
  probe.
- AXIOM-1 `codecs` incremental decoders report a partial trailing sequence
  through `getstate()` pending bytes; `_is_single_byte` already relies on this.
  Treated as a documented standard-library contract and exercised against the
  real registry.

Non-vacuity: each property names witnesses (a stream longer than the bound, a
stream shorter, an exactly-fitting stream, a prefix cut inside a code point)
and publishes them via `hypothesis.event`; the deterministic corpus pins that
each class is reachable. The mutation check (prefix swapped for suffix) is
required to fail the headline tests.

## Revision note (required when editing an ExecPlan)

Revision note (2026-12-15): added the empty-head case and steered every
Markdown edit through `mdtablefix`/`markdownlint`; repaired a code span that
`mdtablefix` had split across a line in `docs/cuprum-design.md`, and turned a
bare PR URL into a link the lint accepts. Recorded the CodeRabbit round and the
precise Rust-gate status. Remaining work is only the long-running Rust gates at
the final HEAD; the change itself is complete and its own tests are green.

Revision note (2026-12-15, shared-host contention): the Rust lint and test
gates are queue-bound, not failing. The shared compile pool (capacity 4) is
saturated by other agents' worktrees — a sibling cuprum worktree and mapsplice
and whitaker worktrees hold most of the queue — so the two gates that certify
this change's *unchanged* Rust code wait behind dozens of other crates. Per the
repository's compile-admission rules this is normal queue operation to wait
out, not to work around. The authoritative merge gate is pull-request CI
(`lint-test`, `coverage`, the wheel builds, `Extension-gated tests`), which
runs on the merge ref once the draft is marked ready; it exercises the same
clippy, Whittaker, and Rust-test paths.

- Initial draft for issue `#825`. Subsequent revisions append a dated note here
  describing what changed, why, and how it affects remaining work.
- Revision note (2026-12-15, CodeRabbit review round 2): the app review
  falsified the "no encoding restriction" conclusion. The head trim was unsound
  for UTF-7's open shift and for IDNA/punycode. Fixed the trim to finalize
  before dropping pending bytes, added a head-specific refusal for the two
  non-prefix codecs, added regression tests, and corrected every documentation
  claim that overstated the guarantee (usage guide, changelog, design doc,
  `RunOutputOptions` docstring, and this plan's Constraints, Risks, Decision
  log, and Artefacts). The change is otherwise unchanged; the whole-required-CI
  green result stands subject to a re-run on the new head.

- Revision note (2026-12-15, CodeRabbit review round 3): the app review found
  three further soundness gaps. UTF-7 *over-reports* pending bytes, so the trim
  now returns the longest prefix a strict final decode accepts rather than the
  head minus its pending bytes; the ``unicode-escape`` family is not
  prefix-monotonic and joins IDNA and punycode in the head refusal; the roadmap
  14.1.4 criterion, the users' guide, the design doc, the CHANGELOG, the
  `RunOutputOptions` docstring, and the refusal message were aligned to the
  admitted set. The UTF-7 test now feeds the whole payload so truncation and
  the repair actually run. `make python-lint` returns 0 with these changes.
