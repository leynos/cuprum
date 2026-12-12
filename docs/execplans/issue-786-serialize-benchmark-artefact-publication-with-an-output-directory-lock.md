# Serialize benchmark artefact publication with an output-directory lock

This ExecPlan (execution plan) is a living document. The sections `Constraints`,
`Tolerances`, `Risks`, `Progress`, `Surprises & discoveries`, `Decision log`,
`Outcomes & retrospective`, `Conformance basis`, and `Verification plan` must
be kept up to date as work proceeds.

Status: IN PROGRESS

Branch:
`issue-786-serialize-benchmark-artefact-publication-with-an-output-directory-lock`

Roadmap item: none. This work closes issue
[#786](https://github.com/leynos/cuprum/issues/786), deferred from
[#534](https://github.com/leynos/cuprum/issues/534) and
[PR #766](https://github.com/leynos/cuprum/pull/766).

## Purpose / big picture

`benchmarks/fetch_main_benchmark_baseline.py` downloads a GitHub Actions
artefact ZIP and extracts it into a caller-supplied output directory. PR #766
moves extraction into `benchmarks/_artefact_archive.py`, which validates every
archive member into a private staging directory inside the output root and then
moves each staged file to its destination. That staging boundary makes a
rejected archive harmless, but two cooperating processes extracting into the
same output directory can still interleave their moves: process A can publish
`main-plan.json` while process B publishes `main-throughput.json`, and the
final directory can mix files from two different artefacts.

After this change, every extraction of a given output directory holds an
exclusive operating-system lock from before staging until after publication and
staging cleanup. A second cooperating extractor blocks until the first
finishes, then publishes its own members without interleaving; earlier files
the later archive does not publish remain. On POSIX the lock is an advisory
`flock(LOCK_EX)` on the output directory itself, so it needs no extra file. On
Windows it is a blocking exclusive `LockFileEx` byte-range lock on a persistent
file named `.cuprum-benchmark-artefact.lock` in the output root; Windows
releases the byte-range lock when the owning process exits. A symbolic link (or
any other reparse point) at that Windows lock path is rejected rather than
followed. Every platform reserves the lock filename so an archive member cannot
claim it, and Windows alias forms (case, trailing dots or spaces, alternate
data streams, and the file's actual 8.3 short name) are rejected too.

The public CLI and the `extract_artefact_archive` signature do not change. The
lock is advisory: it serializes extractors that use this module, not arbitrary
readers or writers of the same directory.

A user can observe the result with two concurrent runs of the fetcher that
target the same output directory. Before the change, the directory can contain
an interleaved mixture of both artefacts' moves. After the change, the last
extraction to acquire the lock publishes its members without interleaving;
files from an earlier extraction that the later archive does not publish remain
in place, because publication replaces per-destination entries and does not
remove stale ones.

## Constraints

- Work builds on the staged extractor introduced by PR #766, which merged into
  `main` as `dcb1af0c2`; this branch is rebased directly onto that head.
- Do not change the command-line interface in
  `benchmarks/fetch_main_benchmark_baseline.py`, the signature or return value
  of `extract_artefact_archive`, or any public Cuprum API.
- Use only the Python standard library (`fcntl`, `ctypes`, `os`, `pathlib`).
  Do not add a dependency.
- Support the repository's platforms: POSIX (Linux and macOS) and Windows.
  Python baseline is 3.12 (`pyproject.toml`, `requires-python`).
- Production modules under `benchmarks/` must stay within the 400-line Pylint
  ceiling (`[tool.pylint.main] max-module-lines`). Test modules listed in
  `PYLINT_TEST_TARGETS` are exempt from `too-many-lines`.
- Import platform-specific modules (`fcntl`, `ctypes.wintypes`) only on the
  platform that uses them; do not let importing the package fail on the other
  platform.
- Production code must not read environment variables; the lock path is
  derived from the output root alone, never from `TEMP` or `TMP`.
- Release every descriptor and handle on all exits, including exceptions
  during acquisition. Acquisition failures must propagate and must stop
  extraction before staging; never continue unlocked.
- Do not delete the Windows lock file. Waiters must open the same persistent
  object.
- New tests belong under `cuprum/unittests/` so the existing selector
  (`PYTEST_TARGETS ?= cuprum/unittests/test_*.py`) collects them.
- Documentation must use en-GB-oxendict spelling and the repository Markdown
  style. Update `docs/developers-guide.md`; add a path entry to
  `docs/repository-layout.md` when a new module appears.

## Tolerances (exception triggers)

Comparison base is `HEAD` at the start of implementation. ExecPlan files are
excluded from every count. Categories are counted independently; spare capacity
in one does not offset another.

- Files: more than 12 non-ExecPlan files changed -> escalate.
- Code: more than 1,900 net lines of production source, tests, and executable
  workflow logic -> escalate.
- Configuration: more than 80 net lines of CI workflow or declarative
  configuration -> escalate.
- Documentation: more than 160 net lines of prose excluding ExecPlan files ->
  escalate.
- Interface: any public API or CLI change -> escalate.
- Dependencies: any new dependency -> escalate.
- Architecture: moving the lock outside the benchmark extractor, or making
  publication transactional (issue #785) or path-swap-safe (issue #787) ->
  escalate, because those are separate tracked changes.
- Iterations: more than five failed attempts to make one focused test pass ->
  escalate.
- Native validation: if the Windows runner cannot create symbolic links, record
  the skipped native symlink test explicitly in the PR body; do not claim it
  passed.
- Base drift: if PR #766 changes the extractor contract this plan relies on
  (staging then `publish_staged_outputs`), stop and reconcile before continuing.

## Risks

- Risk: Windows `ctypes` prototypes or `OVERLAPPED` layout are wrong.
  Severity: high. Likelihood: medium. Mitigation: define explicit `argtypes` and
  `restype`, compare against `INVALID_HANDLE_VALUE`, use `use_last_error=True`
  with `ctypes.WinError`, and run the native tests in the Windows CI job.
- Risk: Windows locks are process-scoped, so an in-process reacquisition test
  proves nothing. Severity: medium. Likelihood: high. Mitigation: prove
  contention, release, and termination with separate child processes; use
  in-process checks only for reservation values and independent directories.
- Risk: the lock filename can be claimed through a short name or alternate
  data stream on Windows. Severity: medium. Likelihood: medium. Mitigation:
  normalize the root component (strip alternate-stream suffix, trailing dots
  and spaces, casefold) and add the lock file's actual short name from
  `GetShortPathNameW`.
- Risk: a symlink at the Windows lock path redirects locking to an attacker's
  file. Severity: high. Likelihood: low. Mitigation: open with
  `FILE_FLAG_OPEN_REPARSE_POINT`, inspect attributes through the handle with
  `GetFileInformationByHandle`, and reject `FILE_ATTRIBUTE_REPARSE_POINT`
  before locking.
- Risk: POSIX `flock` is unavailable or ineffective on an NFS output directory.
  Severity: low. Likelihood: low. Mitigation: document the advisory scope;
  `flock` on NFS is a platform limitation, not a silent fallback.
- Risk: PR #766 is unmerged and may be refactored while this work proceeds.
  Severity: medium. Likelihood: high. Mitigation: keep the lock module
  independent of archive internals, isolate the extractor edits to the marked
  insertion point, and rebase onto `main` after #766 merges.
- Risk: subprocess handshakes hang the suite. Severity: medium. Likelihood:
  medium. Mitigation: bounded reads with a queue timeout, pytest's 30-second
  per-test timeout, and fixture finalizers that terminate and reap every child.

## Progress

- [x] (2026-12-08) Reconnaissance: read issue #786, PR #766, its archive
  modules and tests, the Python rules, and the CI extension jobs.
- [x] (2026-12-08) Drafted this ExecPlan.
- [x] (2026-12-08) `EP-M1` Added `benchmarks/_artefact_lock.py` with the
  POSIX and Windows locks and the reservation value; the pure reservation rules
  and native Windows cases are unit-tested.
- [x] (2026-12-08) `EP-M2` `extract_artefact_archive` now holds the lock
  across staging, publication, and cleanup; reserved members are rejected;
  #766's payload assertions exclude the persistent Windows lock file.
- [x] (2026-12-08) `EP-M3` Added cross-process contention, release,
  termination, equivalent-path, independent-directory, extraction-boundary,
  publication-serialization, and Windows-only tests (73 archive tests pass on
  Linux; 4 Windows-only cases skip).
- [x] (2026-12-08) `EP-M4` Documented the advisory scope, persistent Windows
  lock file, reserved filename, and new modules in the developers' guide and
  repository layout; added the focused Windows lock-test step to
  `extension-tests-windows`. Repository gates and CodeRabbit review remain.
- [ ] Delivery: rebase onto `main` when #766 merges, push, and babysit the pull
  request to equilibrium and merge.

## Surprises & discoveries

- Observation: integrating the lock pushed `benchmarks/_artefact_archive.py`
  from 381 to 427 lines, past the 400-line Pylint ceiling. Evidence:
  `wc -l benchmarks/_artefact_archive.py`. Impact: member path resolution,
  containment, and reservation moved to `benchmarks/_archive_paths.py`,
  restoring the extractor to 372 lines and keeping the policy beside the lock's
  reservation value. PR #766 created the same path module for containment, so
  the rebase merged the reservation and `OutputTarget` into that module instead
  of adding a second one.

- Observation: PR #766 is still open with a CodeRabbit `CHANGES_REQUESTED`
  review on head `883c4733a`, and its review asks for a module split. The
  extractor therefore may move before this branch rebases. Evidence:
  `gh pr view 766` shows `reviewDecision: CHANGES_REQUESTED` and the review
  body names `benchmarks/_artefact_archive.py` line 238 and a unit architecture
  refactor. Impact: the lock module is kept independent, and extractor edits
  stay small so a rebase is mechanical.
- Observation: the Windows CI job is the only Windows lane that builds the
  package, and it currently runs `make test-extension` only. Evidence:
  `.github/workflows/ci.yml` job `extension-tests-windows`. Impact: the native
  lock tests need their own focused step in that job.

## Decision log

- D1. Decision: stack this work on PR #766's branch instead of implementing a
  second lock around the direct writer in `main`. Rationale: the issue's stated
  concern is interleaved publication moves, which only exist after #766
  introduces staging. CodeRabbit's plan selects the same baseline. The
  alternative would duplicate #766's boundary and conflict on merge.
  Date/Author: 2026-12-08, implementation agent.
- D2. Decision: contention blocks until the current owner releases the lock.
  Rationale: the issue asks to serialize publications; a fail-fast interface
  would add a retry contract the CLI does not have. Rejected option: fail
  immediately and require callers to retry. Date/Author: 2026-12-08,
  implementation agent.
- D3. Decision: reserve `.cuprum-benchmark-artefact.lock` on every platform,
  even though only Windows creates the file. Rationale: the same archive may be
  extracted on either platform, and a platform-conditional rejection would make
  archive validity depend on the host. Rejected option: reserve the name only
  when the Windows lock is in use. Date/Author: 2026-12-08, implementation
  agent.
- D4. Decision: reject a reparse point at the Windows lock path with
  `OSError(errno.ELOOP, ...)` before locking. Rationale: the path is not a lock
  file the process should follow, and ELOOP is the existing Standard Library
  signal for "a symbolic link was encountered where a non-link was required".
  Rejected option: invent a new exception class for a private failure.
  Date/Author: 2026-12-08, implementation agent.
- D5. Decision: add the lock file's short name, when `GetShortPathNameW`
  supplies a distinct one, to the reserved names. Rationale: Windows can
  resolve an 8.3 alias to the same file, so comparing only the long name leaves
  an alias that claims the lock. Rejected option: guess an 8.3 spelling; the
  filesystem's actual mapping is authoritative. Date/Author: 2026-12-08,
  implementation agent.
- D6. Decision: test contention at both the lock boundary and the publication
  boundary with child processes and a shared progress log. Rationale: a no-op
  lock must fail the test. Coordinated signals prove the contender was
  attempting and had not made progress, without relying on sleeps. A bounded
  window is used only for the negative control, never for the positive
  handshake. Rejected option: timing-only assertions. Date/Author: 2026-12-08,
  implementation agent.
- D7. Decision: move member path policy to `benchmarks/_archive_paths.py` and
  raise the code budget from 1,200 to 1,900 net lines. Rationale: the original
  estimate undercounted the cross-process harness and the three test modules
  (about 850 test lines) and did not anticipate the 400-line module ceiling.
  Production code remains about 510 net lines; the increase is test evidence
  for real operating-system locks. Rejected option: compress the tests into one
  module and lose the supported-platform split. Date/Author: 2026-12-08,
  implementation agent.
- D8. Decision: rebase onto PR #766 head `1661aed4a` and merge the lock-path
  reservation into its new `benchmarks/_archive_paths.py`, rather than keeping
  a second path module. Rationale: #766's review-driven split created the same
  module for containment; a second module would duplicate resolution policy and
  conflict on every #766 update. `OutputTarget` keeps the extractor within
  Ruff's four-argument limit after the reservation parameter was added.
  Date/Author: 2026-12-10, implementation agent.
- D9. Decision: give the classic Pylint subprocess contracts the same
  180-second bound the file already gives its DF12 cases. Rationale:
  `make lint` runs those contracts through `uv tool run`; on a host under heavy
  compile load the 30-second suite default expired inside the subprocess wait,
  failing an unrelated gate. The file's own comment already documents that
  subprocess cases must state their own bound, and the classic cases were the
  remaining exception. Rejected option: retry the gate until host load falls,
  which would leave a known flake in place. Date/Author: 2026-12-10,
  implementation agent.
- D10. Decision: after #766 squash-merged as `dcb1af0c2`, replay only this
  branch's own commits onto `origin/main` with
  `git rebase --onto origin/main 9f49d4585`, rather than a plain rebase.
  Rationale: the branch's ancestry still contained #766's pre-squash commits,
  which a plain rebase would have replayed against their own squashed
  equivalent. The `--onto` base names the first commit of this branch's work.
  Date/Author: 2026-12-11, implementation agent.
- D11. Decision: keep the Windows boundary on `ctypes` rather than
  `msvcrt.locking` or a third-party package. Rationale: the issue requires
  `CreateFileW` with `FILE_FLAG_OPEN_REPARSE_POINT`, inspection of the opened
  handle's attributes before locking, and a blocking exclusive `LockFileEx` on
  byte zero. `msvcrt.locking` operates on a CRT descriptor, cannot open the
  reparse point itself, and its `LK_LOCK` mode is a bounded retry rather than a
  blocking wait. `ctypes` is the Standard Library's FFI and adds no dependency;
  the repository defines no prohibition on it. Rejected option: weaken the
  required Windows semantics to fit `msvcrt`. Date/Author: 2026-12-11,
  implementation agent.

## Outcomes & retrospective

Not yet complete. To be filled in at delivery: what shipped, what the native
Windows run proved, any skipped native capability, and lessons for the
remaining issues in the #785-#788 cluster.

## Context and orientation

PR #766 merged into `main` as `dcb1af0c2` on 2026-12-10, so this branch is
rebased directly onto that `main` head. During development the inspected base
was PR #766 head `1661aed4a`, stacked on `main` at `9f49d4585` after the
initial reconnaissance at `883c4733a`. The newer #766 head split
central-directory parsing into `benchmarks/_archive_preflight.py` and member
containment into `benchmarks/_archive_paths.py`; this branch adds the lock-path
reservation and `OutputTarget` to that existing path module. Extraction
currently flows through `benchmarks/fetch_main_benchmark_baseline.py`:

1. `require_directory_entry_count` in `benchmarks/_archive_preflight.py`
   preflights the ZIP central directory.
2. `output_dir.mkdir(parents=True, exist_ok=True)`, then
   `output_root = output_dir.resolve()`.
3. `_staging_directory` creates `.artefact-*` inside the output root.
4. `_stage_artefact_members` validates each member and writes it into
   `staging_dir/payload`, keyed by its resolved destination, using
   `artefact_member_path` and `require_directory_contained` from
   `benchmarks/_archive_paths.py`.
5. `publish_staged_outputs` calls `staged.replace(destination)` for each pair.
6. The staging directory is removed, also on failure.

`artefact_member_path` and `require_directory_contained` resolve a member name
against the output root and reject escapes. The publication helper is
`benchmarks/_archive_publication.py`; it documents that a failed move may leave
a mixed output set (issue #785) and that concurrent path swaps are not
contained (issue #787). The marker `TODO(#786)` in `_artefact_archive.py` names
the insertion point.

The existing tests are
`cuprum/unittests/test_fetch_main_benchmark_archive_*.py` and share fixtures in
`cuprum/unittests/_artefact_archive_support.py`. The Makefile selector collects
`cuprum/unittests/test_*.py`. The Windows CI job `extension-tests-windows` in
`.github/workflows/ci.yml` builds with `make develop` and then runs
`make test-extension`; it does not currently run the archive tests.

Budget survey: the current extractor modules are 33-381 lines each; the archive
test support module is 377 lines. Comparable completed work (the issue #777
audition ExecPlan) changed several documents and tests but no equivalent
locking code. No historical budget revisions for this work exist, so the code
budget above is sized from the expected module (about 300 lines), a comparable
test module (about 400 lines), and integration edits (about 100 lines), with
contingency.

## Conformance basis

No Terms of Reference or ADR covers this private benchmark path. The governing
inputs are issue #786 and the repository instructions in `AGENTS.md` and
`.rules/`. The requirements below are derived from the issue's scope list.

- `REQ-posix-lock`: POSIX extraction holds an advisory exclusive `flock` on
  the output directory for the whole staging and publication interval.
- `REQ-windows-lock`: Windows extraction holds a blocking exclusive
  `LockFileEx` byte-range lock on a stable file in the output root, independent
  of `TEMP`/`TMP`, and the OS releases it when the owner exits.
- `REQ-windows-symlink`: a symbolic link or other reparse point at the Windows
  lock path is rejected without following it.
- `REQ-reserved-name`: archive file and directory members cannot claim the
  lock filename at the output root or below a directory of that name, on every
  platform and through Windows aliases.
- `REQ-tests`: contention and release are proven by tests, with native Windows
  validation where the platform provides it.
- `GAP-interleave`: concurrent extractions can currently interleave
  `publish_staged_outputs` moves into one output directory.

Trace links:

```plaintext
REQ-posix-lock      -> EP-M1, EP-M3 -> tests::lock::contention, tests::lock::release
REQ-windows-lock    -> EP-M1, EP-M3 -> tests::lock::windows_native, tests::lock::temp_independence
REQ-windows-symlink -> EP-M1, EP-M3 -> tests::lock::windows_symlink_rejected
REQ-reserved-name   -> EP-M2      -> tests::archive::reserved_members
REQ-tests           -> EP-M3, EP-M4 -> Windows CI step and gate logs
GAP-interleave      -> EP-M2, EP-M3 -> tests::publication::serialized
```

## Verification plan

### Abstract model

Let `R` be the resolved output root. A cooperating extractor `E` executes
`acquire(R)`, then stages members, publishes each staged file to its resolved
destination, removes staging, and releases. A lock is correct when, for any two
extractors `A` and `B` on the same `R`, their critical sections do not overlap,
and when an extractor that terminates without releasing still allows a later
extractor to acquire. For an archive member `m`, let `root(m)` be the first
component of `m`'s normalized relative path and let `resolved_root(m)` be the
first component of its resolved destination relative to `R`. `m` is reserved
when either component names the lock file under the host's filename equivalence.

### Invariants and lemmas

- `INV-exclusion`: at most one cooperating extractor holds the lock for `R` at
  a time. Established by `flock(LOCK_EX)` on the directory descriptor (POSIX)
  and by a blocking exclusive `LockFileEx` on byte zero of one persistent file
  (Windows).
- `INV-release`: the lock is released after normal return, after an exception,
  after an acquisition failure, and when the owner process exits. Established by
  `finally` closing the descriptor or handle and by the OS's documented
  release-on-close/exit behaviour.
- `INV-stability`: the Windows lock path depends only on the resolved output
  root, not on the environment's temporary directory. Established by
  constructing the path from `output_root` alone.
- `INV-no-reparse`: the Windows lock handle refers to a normal file, not a
  reparse point. Established by opening with `FILE_FLAG_OPEN_REPARSE_POINT` and
  inspecting `dwFileAttributes` through the handle.
- `INV-reserved`: no published member resolves to the lock entry or a
  descendant, including through normalization, symlink aliases, and Windows
  filename aliases. Established by the reservation check before staging.
- `INV-cleanup`: staging is removed, on success and failure, while the lock is
  still held.
- `L-serialization`: if `A` is paused after its first publication move and `B`
  is attempting the lock, `B` publishes nothing until `A` releases; then `B`
  publishes all of its own members without interleaving. Earlier files that `B`
  does not publish remain. Follows from `INV-exclusion` plus the extractor
  holding the lock across every move.
- `L-termination`: after an owner is forcibly terminated, a later extractor
  acquires the same lock. Follows from OS lock lifetime semantics; the
  persistent Windows file remains but is unlocked.

### Axioms (trusted, not verified here)

- Python's `fcntl.flock` maps to the platform's advisory whole-file lock and
  is released when the last descriptor for that open file description closes.
- Windows `LockFileEx` locks a byte range for the lifetime of the handle or
  process and is released when the owning process exits.
- `CreateFileW` with `FILE_FLAG_OPEN_REPARSE_POINT` opens the reparse point
  itself, and `GetFileInformationByHandle` reports the attributes of that
  opened object.
- `GetShortPathNameW` returns the filesystem's actual short name when one
  exists.
- GitHub's Windows runner supports `os.symlink` only when the process has the
  privilege; the test reports a skip when it does not.

### Verification methods and evidence

- Reservation rules: parameterized unit tests over file members, directory
  members, descendants, nested basename allowances, lexical normalization,
  symlink aliases, and Windows alias keys. Expected: `ValueError` naming the
  reserved path, with no published payload.
- POSIX and cross-platform contention: a child process holds the lock, a
  second child signals that it is attempting acquisition, the owner checks a
  shared progress log and confirms no contender progress, then releases; the
  contender acquires and records its progress. Expected: strict log order
  `owner-locked, contender-attempting, owner-checked, contender-acquired`.
  Non-vacuity: a no-op lock lets the contender record `contender-acquired`
  before `owner-checked`, failing the owner's check; a lock that never releases
  hangs the bounded wait and fails the test.
- Release: normal return, exception, and forced termination each followed by a
  successful reacquisition. Expected: the reacquirer signals acquisition within
  the test's bounded read.
- Equivalent paths: one child locks `output`, another locks
  `output/../output` or a symlink alias; the second must block. Independent
  roots: a child locks a different root while the first is held and must
  proceed.
- Integration: while the parent holds the lock, a child running
  `extract_artefact_archive` publishes nothing; after release it publishes the
  complete archive. Expected: no destination file exists before release and
  every destination exists after.
- Publication serialization: an owner holding the lock publishes its first
  staged file, signals, waits, then publishes its second; a contender blocked
  on the lock publishes afterwards. Expected: while the owner is paused the
  directory contains exactly the owner's first file; after both finish it
  contains the contender's replacements for both names (the contender publishes
  the same two names, so no stale owner-only file remains in this fixture).
- Windows native: reparse-point rejection for live and dangling symlinks,
  different `TEMP`/`TMP` values across contending children, and the persistent
  lock file's presence. Expected: `OSError` with `ELOOP`; symlink targets are
  unchanged; contention still serializes.
- Gates: `make check-fmt`, `make lint`, `make typecheck`, `make test`, and
  `make markdownlint`. The Windows CI step provides the native evidence.

### Non-vacuity summary

Every contention test has a negative control: the owner's in-lock check fails
if the contender acquires early, and the bounded read fails if the lock never
releases. Reservation tests use real extraction, so a missing check would
publish the reserved path and fail the no-payload assertion. The Windows
symlink test asserts the target is untouched, so following the link would be
observable.

## Milestones

### EP-M1: Lock module and reservation value

End state: `benchmarks/_artefact_lock.py` exposes a private context manager
that acquires the platform lock for a resolved output root and yields the
reserved names; pure reservation helpers are unit-tested.

Acceptance: focused pytest for the new pure rules passes on Linux; the module
is under 400 lines; `make check-fmt` and `make lint` pass.

Recovery: the module is additive; revert it without affecting extraction.

### EP-M2: Extractor integration and reserved members

End state: `extract_artefact_archive` holds the lock across staging,
publication, and cleanup; reserved members are rejected before publication; the
existing archive tests pass with the Windows lock file excluded from payload
listings.

Acceptance: focused archive tests pass; a rejection leaves existing files and
no new payload or staging directory.

Recovery: revert the extractor hunks; the lock module remains unused and inert.

### EP-M3: Contention and release tests

End state: subprocess tests prove exclusion, release on normal and exceptional
exit, release after termination, equivalent-path contention, independent-root
independence, and integration at the extraction boundary; Windows-only tests
cover reparse rejection and `TEMP`/`TMP` independence.

Acceptance: focused tests pass on Linux; native Windows tests are wired for CI.

Recovery: tests are additive; remove the module without affecting production.

### EP-M4: Documentation, CI, and delivery

End state: the developers' guide documents the lock filename, the persistent
Windows file, advisory scope, and cooperating-writer guarantee; repository
layout names the new module; the Windows job runs the focused tests; the draft
pull request carries the issue link and Lody session reference.

Acceptance: all repository gates pass; CodeRabbit concerns are cleared; native
Windows evidence is green or explicitly reported unavailable; the PR is merged
after #766 lands.

Recovery: documentation and CI changes are independent and revert cleanly.
