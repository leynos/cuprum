# Fix executable binding normalization that silently substitutes PATH executables

This ExecPlan is a living document. The sections `Progress`,
`Surprises & Discoveries`, `Decision Log`, and `Outcomes & Retrospective` must
be kept up to date as work proceeds.

This document must be maintained in accordance with the repository AGENTS.md
and the `execplans` skill guidance. It is self-contained: a reader needs only
this file and the current working tree.

## Purpose / Big Picture

`cuprum.bind_executable(PROG, "./tool", allow_relative=True)` is documented as
selecting the file `./tool` in the run's working directory. In fact it can
select a *different*, PATH-installed executable. This is a correctness defect
with security implications in a library whose purpose includes explicit, safe
command construction and deliberate executable substitution.

After this change, an explicit relative executable path either selects the file
at that path or fails; it never silently becomes a bare command name and
selects a different executable from `PATH`. The distinction between an
**explicit filesystem path** and an **intentional bare-name lookup** is
preserved across every boundary: validation, storage, binding resolution,
advisory checking, spawn, diagnostics and docs. The public validation exception
is also available from the package root, and the users' guide, design text and
migration guide teach the corrected semantics.

Observable proof: a controlled working directory and a controlled `PATH` both
contain an executable named `toolprobe`, each printing a distinct marker.
`bind_executable(PROG, "./toolprobe", allow_relative=True)` with no `cwd` then
runs the **local** file and reports its path as `resolved_path`; if the local
file is removed, the run fails and the PATH executable never starts.

## Conformance basis

- Issue [#831](https://github.com/leynos/cuprum/issues/831): "Fix executable
  binding normalization that silently substitutes PATH executables". Its
  "Required behaviour" table and "Implementation constraints" are the primary
  upstream requirements.
- `docs/cuprum-design.md` §5.1.2 "Executable bindings" (the binding design and
  the advisory-validation limits this change must preserve).
- `docs/users-guide.md` §"Bind a catalogued program to a specific executable".
- `docs/v0-2-0-migration-guide.md` §"Upgrading from 0.2.0-beta3".
- ADR-006 (module-size ceiling; the 400-line per-module cap is enforced by
  Pylint) and ADR-0027 (compile contracts) are background constraints, not
  changed by this work.

Trace: `#831-REQ-table` through EP-M1 and EP-M2 to
`test_executable_binding_substitution`; and `#831-REQ-export` through EP-M3 to
the public-API export test.

## Context and orientation

The current release under development is `0.2.0-beta4`. The feature was
introduced by issue #440 and lives in two pure modules:

- `cuprum/executable_paths.py` — `ExecutablePath` (a `NewType` over `str`), the
  rejection enum `PathBindingRejection`, the classifier
  `classify_executable_path`, the validating constructor `executable_path`, the
  coercion `coerce_path_string`, and the advisory probe
  `advisory_path_rejection`.
- `cuprum/executable_binding.py` — the `ExecutableBinding` frozen dataclass,
  the `executable_binding` factory, `ExecutableResolutionError`, and the pure
  resolver `resolve_binding(binding, cwd=...)`. It re-exports the
  `executable_paths` vocabulary.

The context layer bridges them: `cuprum/context/_executable.py`
(`resolve_executable`, which wraps resolver failures), and
`cuprum/context/registration.py` (`bind_executable`, the scoped registration).

The spawn boundary is reached through `cuprum/_observability.py`:
`_resolve_executable_for(cmd, cwd=...)` calls
`current_context().resolve_executable(...)`;
`_bound_executable(program, resolved_path)` supplies the catalogued-name
fallback for an unbound program. `_StageObservation.argv0`
(`cuprum/_pipeline_types.py`) is what every asyncio spawn reads:
`cuprum/_subprocess_spawn.py`, `cuprum/_pipeline_spawn.py`, and the line-stream
path via the same observation. The detached launch
(`cuprum/_detached_launch.py`) calls `_bound_executable` directly. All spawn
sites already read either `argv0` or `_bound_executable`, so the single fix
point upstream of all of them is `resolve_binding` / `_resolve_executable_for`.

The defect has **two** independent lossy transformations, both of which must be
fixed:

1. `executable_path()` returns `ExecutablePath(PurePath(raw_value).as_posix())`,
   so `"./tool"` becomes `"tool"`. This erases the explicit current-directory
   component *and* reuses of the returned value lose it again.
2. `resolve_binding()` reconstructs `Path(str(binding.path))`; with no `cwd`
   it returns `str(resolved)`, so even a preserved `"./tool"` would be at the
   mercy of how `Path` re-renders it, and a bare `"tool"` is indistinguishable
   from an intentional PATH lookup.

A binding is an intentional mapping from a logical catalogue identity to an
executable. Normalization may simplify spelling; it must not change the
**namespace** (path vs PATH) in which the executable is selected.

## Required executable-selection semantics

POSIX spelling; host-native Windows equivalents apply.

| Binding supplied                | Execution cwd              | Required behaviour                                                                              |
| ------------------------------- | -------------------------- | ----------------------------------------------------------------------------------------------- |
| `"./tool"`, relative opt-in     | None                       | Run `tool` in the inherited directory; never search PATH.                                       |
| `"./tool"`, relative opt-in     | absolute or relative `cwd` | Run `tool` in the effective execution directory; anchor once.                                   |
| `"bin/./tool"`, relative opt-in | None                       | Run that explicit relative file under the inherited directory.                                  |
| `"bin/tool"`, relative opt-in   | absolute or relative `cwd` | Run that explicit file under the effective execution directory.                                 |
| `"tool"`, relative opt-in       | None                       | Preserve intentional bare-name / platform lookup.                                               |
| `"tool"`, relative opt-in       | explicit `cwd`             | Anchor the static relative binding under the effective directory (existing contract), not PATH. |
| absolute path                   | any                        | Preserve the absolute target; `cwd` never displaces it.                                         |
| relative path, no opt-in        | any                        | Refuse with `InvalidExecutableBindingError`.                                                    |

For an explicitly named path, a missing target, a directory, or a
non-executable target must fail through the existing validation/execution error
contract, with **no** fallback to the catalogued name or a same-named
executable elsewhere. The syntactic constructor must stay usable before the
intended file exists (no filesystem probe at registration).

## Proposed representation (minimal, compatible)

Preserve explicit path intent by keeping the spelling that carries it, rather
than inventing public type machinery:

- `executable_path()` classifies intent from the **raw string** (already
  available via `coerce_path_string`, before any pathlib normalization), then
  normalizes the path body while preserving an explicit directory marker.
  Concretely: normalize with `PurePath(raw).as_posix()`, and when the raw
  string names an explicit location — an absolute path, or a relative path with
  a directory component (including a leading `.`) — ensure the result keeps a
  directory component. `"./tool"` normalizes to `"./tool"` (not `"tool"`), and
  `"bin/./tool"` to `"bin/tool"`. A bare `"tool"` stays `"tool"`. The returned
  `ExecutablePath` therefore *itself* retains explicit-path semantics when
  reused to construct another binding.
- `resolve_binding()` treats a stored path as explicit when it carries a
  directory component (`os.sep` or `os.altsep` present, or it is absolute). For
  an explicit **relative** path it anchors at `cwd` when supplied, and at the
  process directory (`Path.cwd()`) when not — producing an **absolute**
  `argv[0]`, so the OS never consults PATH for it and there is no double
  anchoring. An absolute path is returned unchanged. A bare name with no `cwd`
  is returned unchanged (intentional PATH lookup); a bare name with a `cwd` is
  anchored as today.
  - `Path.cwd()` is the inherited working directory at resolve time. The
    execution helpers already pass an absolute `_execution_cwd` when the caller
    names a directory; when the caller names none, anchoring the relative
    explicit path against `Path.cwd()` yields exactly the file the child would
    see, and an absolute argument removes PATH from the decision entirely.

## Other normalization cases to audit

- Trailing separators: `"tool/"` normalizes to `"tool"` and would become a
  bare-name lookup. It names a directory, not an executable, so it must be
  rejected rather than reinterpreted as `tool`. Add a classified rejection.
- Dot-only spellings: `"."`, `"./"`, `"./."` name a directory, not an
  executable; reject them with a classified reason rather than collapsing to
  `"."` (which is not a name).
- Foreign Windows drive-letter spellings on POSIX (`r"C:\tools\tool.exe"`): the
  classifier accepts them as absolute today. Review this **separately from
  native execution**. The safe resolution: keep accepting the spelling as
  syntactically valid (compatibility), but never let it silently become a
  searchable bare command — preserve it verbatim as an explicit path so the OS
  attempts the named file and fails, rather than searching PATH. Document the
  tightening where behaviour changes.
- Path-like inputs: `Path("./tool")` already exposes `"tool"` through
  `os.fspath()`, so the contract is defined on the representation actually
  received. That remains an intentional bare name; the guide documents how to
  request local-path intent (`"./tool"` as a `str`, or an absolute path).

## Plan of work

Milestones are coherent, independently valid plateaus. Each ends with the
focused test green and the relevant gates run.

### EP-M0 — ExecPlan, issue comment, branch (this document)

Rename the branch, set the Lody session title, post the session link on the
issue. Acceptance: the document exists, the issue comment carries the link.

### EP-M1 — Representation: retain explicit-path intent (Red first)

1. Write failing tests in `cuprum/unittests/test_executable_paths.py` and
   `cuprum/unittests/test_executable_binding.py` asserting:
   - `executable_path("./tool", allow_relative=True) == "./tool"`.
   - `executable_path("bin/./tool", allow_relative=True) == "bin/tool"`.
   - `executable_path("tool", allow_relative=True) == "tool"`.
   - reusing the value `executable_path("./tool", ...)` returns keeps `"./tool"`
     when it builds another binding, and the binding resolves to a spelling
     that names the local file.
   - `"tool/"`, `"."`, `"./"` are refused with a classified reason.
   Confirm they fail for the intended reason.
2. Extend `PathBindingRejection` with the new categories
   (`TRAILING_SEPARATOR`, `DIRECTORY_ONLY`) and add them before the
   `NOT_ABSOLUTE` check where ordering demands.
3. Change `executable_path` to preserve explicit path intent: normalize the
   body with `PurePath(...).as_posix()`, then re-attach a `./`-prefixed or
   otherwise directory-bearing spelling when the raw value named an explicit
   relative location. Keep absolute normalization as-is.
4. Green the EP-M1 tests. Run `make fmt`, the focused pytest modules, and
   `make lint`.

### EP-M2 — Resolution and spawn: anchor explicit paths, never PATH (Red first)

1. Add the mandatory end-to-end substitution regression in the shared
   execution suite (`cuprum/unittests/test_executable_binding_execution.py` or
   a new `test_executable_binding_substitution.py`, whichever keeps files under
   the 400-line cap): two `toolprobe` executables, one in a controlled working
   directory, one earlier on a controlled `PATH`, each emitting a unique
   marker. Bind `"./toolprobe"`, `allow_relative=True`, no `cwd`; assert only
   the local marker appears and `resolved_path` denotes the local file. Confirm
   it fails before the fix.
2. Add the mandatory negative regression: with the same controlled PATH,
   remove the local file (and, where supported, substitute a non-executable
   file or a directory); assert an appropriate failure and prove the PATH
   executable never starts. Repeat for a missing absolute target and a missing
   target under an explicit `cwd`.
3. Implement `resolve_binding` per the table: explicit relative → anchor
   against `cwd` or `Path.cwd()` and return absolute; absolute → unchanged;
   bare name → unchanged without `cwd`, anchored with `cwd`.
4. Keep `_execution_cwd` semantics; the relative-`cwd` double-anchoring
   regression (`test_a_relative_execution_cwd_anchors_a_relative_binding_once`)
   must stay green.
5. Add table-driven tests for every row, Windows-native lexical cases (with
   clear separation from host-execution cases), `cwd="."`, nested/redundant dot
   components, `ExecutablePath` reuse, path-like inputs, repeated binding, and
   the shared execution machinery: `run()`/`run_sync()`, byte results,
   `lines()`, `start()`, `start_bytes()`, detached launch and pipelines.
6. Green and run `make check-fmt`, `make lint`, `make typecheck`, focused
   `make test`.

### EP-M3 — Package-root exception re-export (Red first)

1. Fail a test in `cuprum/unittests/test_public_api.py` asserting that the
   package-root `InvalidExecutableBindingError` is the same object as the one in
   `cuprum.executable_paths`, catchable as `ValueError`, with the structured
   `program`, `path`, and `reason` attributes and verbatim spelling preserved,
   and present in `cuprum.__all__`.
2. Add the import and `__all__` entry in `cuprum/__init__.py`. No second class,
   no change to the feature-module import or its `ValueError` base.
3. Green; run `make test-public`/the public-API module and `make lint`.

### EP-M4 — Property tests strengthened

1. Add Hypothesis properties: for accepted inputs whose explicit-path intent
   is known, normalization and reconstruction preserve that intent (including
   when a single basename remains); absolute paths stay anchored; for an
   explicit relative file, changing PATH must not change the selected file.
   Include generated single-component paths prefixed by `./` (or native
   equivalent); ensure the existing relative generators reach the boundary.
2. Preserve validation consistency properties and the relative-cwd
   double-anchoring regression.
3. Green; run the property module under the repo's Hypothesis settings.

### EP-M5 — Documentation and migration

1. Update `docs/users-guide.md` §"Bind a catalogued program to a specific
   executable": corrected semantics with tested examples for an explicit
   relative path, an intentional bare name, and an explicit `cwd`; state that
   an explicit path never falls back to PATH and why preserving directory
   intent matters; warn users relying on the buggy behaviour to opt into
   bare-name lookup. State binding-selection timing plainly (build now, bind at
   execution). Name the package-level exception import, the preserved import,
   the `ValueError` base and the actual validation timing; distinguish
   construction failures, lazy resolver failures and OS-level launch failures.
   Add an example catching registration failure before starting a
   publisher/consumer pair. Explain path-like spelling loss and the advisory
   validation and filesystem-identity limits.
2. Update `docs/cuprum-design.md` §5.1.2 with the corrected namespace rule.
3. Add a `### Fixed` entry to the `[0.2.0-beta4]` CHANGELOG section and an
   "Upgrading from 0.2.0-beta3" subsection to `docs/v0-2-0-migration-guide.md`
   with the migration guidance.
4. Update docstrings in `cuprum/executable_paths.py` and
   `cuprum/executable_binding.py`.
5. Run `make fmt`, `make markdownlint`, `make nixie` (if diagrams touched), and
   the documentation-example behaviour suite (the guide's examples are gated).

### EP-M6 — Full gates, CodeRabbit, draft PR, merge

Run the full local gates in order (`make check-fmt`, `make lint`,
`make typecheck`, `make test`, and the docs gates), then
`coderabbit review --agent`, address every concern, push, open a draft PR
titled with `(#831)` and `Closes #831`, and shepherd it to equilibrium and
merge under `pr-babysitting`.

## Verification plan

Obligations and their methods:

- **O1 — Namespace preservation.** For every accepted input, a stored
  `ExecutablePath` retains explicit-path intent iff the supplied spelling named
  an explicit location. Method: property test over generated paths plus the
  named examples in the table. Non-vacuity: the generator must produce
  `./`-prefixed single components and bare names, and the property must fail on
  a deliberately reverted `as_posix()`-only normalization (negative control:
  EP-M1 red step).
- **O2 — Spawn selects the intended file.** An explicit relative binding with
  no `cwd` runs the local file, not the PATH one. Method: mandatory end-to-end
  regression with two real executables and distinct markers; asserts stdout and
  `resolved_path`. Non-vacuity: the PATH executable *would* win under the
  defect, so the pre-fix red run is the negative control.
- **O3 — Fail closed.** A missing/unusable explicit target fails and the PATH
  executable never starts. Method: mandatory negative regression, including a
  decoy that records if it ever starts.
- **O4 — Preserved contracts.** Bare-name, absolute, scoped, resolver,
  relative-cwd-single-anchor, allowlist-before-resolution, once-per-execution
  resolver behaviour all unchanged. Method: existing named tests plus the
  relative-cwd regression, kept green.
- **O5 — Exception API.** `cuprum.InvalidExecutableBindingError` is the
  identical object, catchable as `ValueError`, structured attributes intact.
  Method: named public-API test.
- **O6 — Foreign spellings.** A Windows drive-letter spelling on POSIX is
  never a searchable bare command. Method: lexical test asserting the stored
  value keeps explicit path form; documented as a tightening if behaviour
  changes.

Axioms (treated as given, not verified here): CPython's `exec` resolves an
`argv[0]` containing a separator against the current directory and searches
PATH only for a bare name; `Path.cwd()` is the inherited working directory at
resolve time. These are the platform contracts the fix relies on and are
exercised by O2/O3's real-child tests.

No new non-trivial invariant beyond O1/O2 is introduced; no formal proof tool
is warranted. The advisory checks remain non-atomic; this fix establishes
path-selection semantics, not inode pinning or a sandbox.

## Constraints

- No new mandatory dependency, path DSL, or separate process-launch
  implementation. Use the existing validation, resolution and spawn boundaries
  and the standard library.
- Do not mutate process-global cwd, resolve at construction/registration, or
  add a check-then-search fallback.
- Do not overwrite logical `Program` identity or invent filesystem identity
  guarantees in telemetry.
- Preserve rejection of NUL, parent traversal and non-absolute without opt-in,
  classified errors and rejection precedence, catalogue/allowlist enforcement
  before resolution, scoped overlay behaviour, and exactly-once resolver
  invocation per permitted execution.
- Keep every code module at or under 400 lines (Pylint). New test material may
  need its own module.

## Tolerances (exception triggers)

- If the fix requires a new public type or a dependency, stop and escalate.
- If any milestone's code change exceeds ~400 net lines outside ExecPlan docs,
  stop and re-decompose before continuing.
- If a documented behaviour change cannot be made without changing an
  unrelated published contract, stop and record a deviation for approval.
- If the full test suite cannot reach a green state for reasons unrelated to
  this change (host infrastructure), record it and continue only the unaffected
  milestones.

## Risks

- **Path.cwd() at resolve time vs child cwd.** When the caller names no
  directory the child inherits the process directory, so anchoring the explicit
  relative path against `Path.cwd()` matches what the child would see. If a
  caller changes directory between resolution and spawn (they cannot, within
  one synchronous resolve+spawn), the anchor could differ; the spawn reads
  `argv0` computed immediately before, so this is not reachable in the code.
- **Windows semantics.** Backslash is a literal filename character on POSIX but
  a separator on Windows. The implementation must not blindly replace
  separators; the classifier and normalization stay host-native, with foreign
  drive-letter spellings handled as documented.
- **Test isolation.** End-to-end tests must control PATH through
  `Command`/`ExecutionContext` environment injection and restore any global
  state; no test may depend on the ambient PATH.

## Progress

- [x] EP-M0: branch renamed, session titled, issue comment posted
- [x] EP-M1: representation retains explicit-path intent (`executable_path`
      keeps `./`; new `DIRECTORY_ONLY` / `TRAILING_SEPARATOR` rejections)
- [x] EP-M2: resolution anchors explicit paths (`resolve_binding` returns the
      explicit spelling verbatim without `cwd`; anchors with `cwd`); mandatory
      substitution and negative regressions plus all seven execution routes
      proven Red before the fix and Green after
- [x] EP-M3: package-root `InvalidExecutableBindingError` re-export
- [x] EP-M4: property tests strengthened (dot-prefixed generator plus intent
      properties, proven Red against the old normalization)
- [x] EP-M5: docs and migration updated (users' guide, design §5.1.2,
      CHANGELOG, beta3 migration notes; all new examples gated and passing)
- [ ] EP-M6: full gates, CodeRabbit, draft PR, merge (in progress)

Draft pull request: <https://github.com/leynos/cuprum/pull/870>. Pull-request
CI on the final HEAD is the authoritative run; the empty commits carry no
`[skip ci]` marker so each starts it.

Gate status at `673bb1e68`:

- `make check-fmt` — pass (re-verified after the mdtablefix fix).
- `make typecheck` — pass (`All checks passed!`).
- `make lint` — **pass (exit 0)**: `python-lint` (ruff, `interrogate` 100%,
  Pylint 10/10, Skylos, duplication), `rust-lint` (Rustdoc, Clippy, Whitaker,
  spelling) and `github-actions-lint` all green. Earlier partial runs were
  blocked only by host-disk and build-lock contention, since resolved.
- `make test` — **pass**: every Python session (including the building-unit
  session), the full Rust suite (312 tests) and doctests all green, zero `make`
  errors. An earlier scrutineer run reported one failure in
  `test_rust_formatter_toolchain`; that was a concurrency artefact — it globbed
  another agent's live `rust/target/.cuprum-test-run.*` scratch tree, not
  repository source — and it did not reproduce.
- `make markdownlint`, `make nixie` — pass.
- Pull-request CI on `673bb1e68`: **all 19 checks green**, including
  `lint-test`, all five wheel builds plus `verify-wheel-install`, both
  extension-gated suites, `Modern stable Rust validation`,
  `POSIX process lifecycle`, `coverage`, `benchmark-ratchet`, and the Python
  3.13/3.14/3.15 test jobs.
- Earlier runs surfaced and fixed three test-only findings (`765949d14`), the
  wheel-snapshot entry, one mdtablefix drift in this ExecPlan (`957c2abff`),
  and the three CodeScene findings (`5b2d74331`, `386418c3f`).

Remaining: obtain a CodeRabbit review or record its state, mark the PR ready
and merge.

## Surprises & discoveries

- The pure `resolve_binding` contract (a relative `cwd` is *joined*, not made
  absolute) is relied on by four existing tests and by the execution path's
  `_execution_cwd`. The least disruptive fix therefore does not make the pure
  helper absolute: it returns an explicit relative spelling **verbatim** when no
  `cwd` is supplied. That spelling already carries a separator, so the OS
  resolves it against the inherited directory and never consults `PATH`. This
  keeps every existing contract while removing the PATH hazard.
- A single-component path prefixed by `./` is the exact boundary the defect
  lives on. The existing relative-path generator always draws at least one `/`,
  so it could never reach it; a dedicated `./`-prefixed generator was required.
- Route-level witnesses with an explicit `cwd` pass even under the defect,
  because a supplied directory already anchored correctly. The no-`cwd` shape
  is the only one that exposes the substitution at every route.
- CodeScene's delta flagged three issues this change introduced: `Bumpy Road`
  in `resolve_binding` (nested conditionals), a Low Cohesion regression on
  `test_public_api.py`, and Code Duplication across the route witnesses. Each
  is fixed rather than suppressed — the resolver's branches became two focused
  helpers, the public-API export test moved to its own
  `test_public_api_executable_binding` module (following the existing
  `test_public_api_*` split), and the four routes now share one bytes-based
  assertion and two start helpers. CodeScene is not a required check, but the
  findings were real.
- CodeRabbit's review found seven minor issues (`11f7dbec5`). One was a real
  production bug the earlier work missed: a drive-letter spelling with
  `cwd="."` still composed to the bare `C:\tools\tool.exe`, which POSIX would
  search for on `PATH`. `_anchor_at_cwd` now delegates to the fail-closed
  anchoring and a regression test covers it. The rest were platform-correctness
  fixes in the tests (compare anchored results as native paths; accept either
  separator) and two documentation corrections. CI's `lint-test` then caught
  `"artifact"` in this plan, which the spelling gate wants as `"artefact"`
  (`6647b8724`).
- The first full gate run surfaced three findings, all in the new tests rather
  than the production change: the wheel-layout snapshot had to list the new
  `cuprum/executable_intent.py` module (a wheel ships every imported module);
  `interrogate` requires a docstring on each nested async helper; and `ty`
  wanted `BytesCommandResult` for the byte-handle route plus `None`-guarded
  `stdout` accesses. Each was fixed in `765949d14`.
- The host volume reached 0 bytes free during the first gate run, which
  halted it and left the wheel-snapshot failure's cause ambiguous until a
  re-run on recovered space proved it was the missing module and not an
  out-of-disk artefact.

## Decision log

- Keep one exception class (`InvalidExecutableBindingError`) and add only a
  package-root re-export, because the issue requires compatibility with the
  feature-module import and its `ValueError` base.
- Represent explicit intent by preserving directory syntax in the normalized
  string rather than adding a new public type, per the issue's stated
  preference for "a minimal compatible representation".
- Do **not** make the pure `resolve_binding` absolute for a relative `cwd`.
  Its documented contract is a verbatim join, and the execution path already
  supplies an absolute `_execution_cwd`; changing it would break four tests and
  the split of responsibilities. Instead, an explicit relative path with no
  `cwd` is returned verbatim (it keeps its separator, so PATH is not
  consulted), and a `cwd` anchors it as before. This satisfies the issue's
  "preserve the pure resolution helper's contract where possible by supplying
  an appropriate execution anchor at the execution boundary".
- Reject trailing separators and dot-only spellings with new classified
  rejections rather than letting them collapse to a bare name. `"tool/"`
  normalizing to `"tool"` would otherwise be the same substitution by a
  different spelling.

## Outcomes & retrospective

(To be filled on completion.)

## Revision note

Initial draft. Fix design chosen: preserve directory syntax in the normalized
`ExecutablePath` and anchor explicit relative paths to an absolute `argv[0]` at
resolution, which removes PATH from the decision without a second anchoring.
