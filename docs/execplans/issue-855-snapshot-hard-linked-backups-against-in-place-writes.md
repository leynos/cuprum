# Snapshot hard-linked backups against in-place writes

This ExecPlan (execution plan) is a living document. The sections `Constraints`,
`Tolerances`, `Risks`, `Progress`, `Surprises & discoveries`, `Decision log`,
`Outcomes & retrospective`, `Conformance basis`, and `Verification plan` must
be kept up to date as work proceeds.

Status: IN PROGRESS

Branch: `issue-855-snapshot-hard-linked-backups-against-in-place-writes`

Roadmap item: none. This work closes issue
[#855](https://github.com/leynos/cuprum/issues/855), deferred from
[#785](https://github.com/leynos/cuprum/issues/785) and
[PR #797](https://github.com/leynos/cuprum/pull/797).

## Purpose / big picture

Benchmark artefact publication preserves each existing destination with a
backup before replacing it. Before this change, the transaction hard-linked the
destination, so a writer that opened the destination before publication can
mutate the backup through that old descriptor. Rollback would then install
those mutated bytes and report the restore as complete.

After this change, each pre-existing destination is copied into an independent
snapshot bounded by the configured `ArchiveLimits`, and the snapshot digest and
metadata are recorded. Rollback copies the snapshot into a restore temporary
while checking its length and SHA-256 digest against the recorded evidence
before installing it. A missing, unreadable, or altered snapshot leaves the
destination unresolved and retained for the operator instead of installing
unverified bytes.

## Constraints

- Keep `extract_artefact_archive`, CLI flags, and manifest formats compatible.
- Use the Python standard library only; no new dependency.
- Keep production modules under `benchmarks/` within 400 lines.
- Preserve the original publication error, best-effort manifest behaviour, and
  the output-directory lock scope.
- Verification happens on the bytes written into the restore temporary; do not
  hash one read and install a second read.
- Use en-GB-oxendict spelling and the repository documentation style.
- Leave completed ExecPlans unchanged.

## Tolerances (exception triggers)

Comparison base is the implementation start commit on this branch; ExecPlan
files are excluded from every count.

- Files: more than 20 non-ExecPlan files changed -> escalate.
- Code: more than 1,500 net lines of code (production and tests) -> escalate.
- Documentation: more than 250 net lines excluding ExecPlans -> escalate.
- Interface: any public API or CLI change -> escalate.
- Dependencies: any new dependency -> escalate.
- Iterations: more than five failed attempts to make one focused test pass ->
  escalate.

## Risks

- Risk: snapshot copies increase disk use and I/O compared with hard links.
  Severity: medium. Likelihood: high. Mitigation: charge expected logical size
  against `ArchiveLimits.max_member_bytes` and `max_total_bytes` before
  creating a snapshot; document the trade-off.
- Risk: a concurrent writer changes the source while it is copied.
  Severity: medium. Likelihood: medium. Mitigation: validate the opened
  descriptor against the recorded signature, stream exactly the expected
  length, probe for growth, and compare identity, size, mtime, mode, and ctime
  after capture; document that capture is not atomic.
- Risk: a corrupted snapshot is installed during rollback. Severity: high.
  Likelihood: low. Mitigation: hash the exact bytes copied into the restore
  temporary and reject length or digest mismatches before replacement.
- Risk: moving `_RollbackPass` to keep `_archive_rollback.py` under 400 lines
  breaks test imports. Severity: low. Likelihood: low. Mitigation: re-export
  the name from `_archive_rollback` by importing it from `_archive_state`.

## Progress

- [x] (2026-12-22 23:00Z) Reconnaissance and initial plan.
- [x] (2026-12-23 00:20Z) `EP-M1` Add regression tests for old-descriptor
  mutation, unverifiable backups, and snapshot storage limits.
- [x] (2026-12-23 00:20Z) `EP-M2` Replace hard-link backups with bounded
  snapshots and evidence.
- [x] (2026-12-23 00:25Z) `EP-M3` Verify snapshot evidence during restore and
  mark unverifiable restores unresolved.
- [x] (2026-12-23 01:35Z) `EP-M4` Update documentation, ExecPlan, and run
  repository gates: `make check-fmt`, `make markdownlint`, `make lint`,
  `make typecheck`, `make nixie`, and `make test` all passed.
- [ ] `EP-M5` Push, open draft PR, review loop, and merge.
- [x] (2026-12-23 01:25Z) CodeRabbit assessments identified snapshot read
  failure classification, recorded-metadata restoration, rollback-order test
  coverage, capture-growth/interruption tests, and the file-count tolerance;
  repairs implemented and focused tests passed. Local CodeScene flagged Low
  Cohesion in the expanded snapshot test module, repaired by extracting shared
  fixture helpers; `cs delta origin/main` is clean. A follow-up assessment
  found that stream construction failures and the missing-snapshot manifest
  evidence were incomplete; both are repaired (see D7).
- [x] (2026-12-23 04:14Z) Formal CodeRabbit review on `46cbcca77` raised one
  minor finding (stale implementation description in this plan); repaired and
  recorded in D10.

## Surprises & discoveries

- Observation: the publication transaction from #785 is already merged on this
  branch (`70a17c467`), so no backport is needed. Evidence:
  `git merge-base --is-ancestor 70a17c467 HEAD` succeeds. Impact: work proceeds
  directly on the existing transaction.
- Observation: reading a file on this host updates `atime` but not `ctime`.
  Evidence: a local `os.stat` probe around a buffered read. Impact: ctime can
  be compared across a snapshot copy without self-triggering.

## Decision log

- D1. Decision: implement independent snapshot copies with SHA-256 evidence
  and verify the digest of the bytes written into the restore temporary.
  Rationale: the issue plan chooses independent copies over digest checks on
  hard links because independent copies preserve the original when a writer
  holds an old descriptor open. Rejected option: keep hard links and only check
  a digest before restore, which would reject the restore but still leave no
  recoverable original. Date/Author: 2026-12-22, implementation agent.
- D2. Decision: bound snapshot storage using the existing `ArchiveLimits`
  per-file and aggregate byte limits, threaded through the private
  `Publication` context with a separate snapshot counter. Rationale: reuses the
  configured ceilings and allows deterministic boundary tests without adding a
  public option. Date/Author: 2026-12-22, implementation agent.
- D3. Decision: move `_RollbackPass` to `benchmarks/_archive_state.py` and
  import it back into `benchmarks/_archive_rollback.py`. Rationale: keep the
  rollback module within the 400-line ceiling while preserving test imports.
  Date/Author: 2026-12-22, implementation agent.
- D4. Decision: apply the recorded snapshot mode, access time, and modification
  time to the restore temporary, and classify snapshot read failures as
  `_SnapshotVerificationError` so they enter failed and unknown state.
  Rationale: CodeRabbit's ExecPlan and issue assessments found that a later
  read of the retained snapshot could change the restored atime and that a read
  `OSError` bypassed the unknown classification. Date/Author: 2026-12-23,
  implementation agent.
- D5. Decision: accept the file-count tolerance breach (28 non-ExecPlan files
  versus the plan's limit of 20). Rationale: the change replaces the backup
  implementation across its private preparation, state, restoration, cleanup,
  and test modules; each touched file supports the issue's accepted scope, and
  no new public interface or dependency was added. This is recorded here as the
  required escalation for review. Date/Author: 2026-12-23, implementation agent.
- D6. Decision: record the Windows extension lane as a known limitation rather
  than adding these anchored extraction tests to its module list. Rationale:
  extraction requires POSIX descriptor-relative operations and fails closed on
  Windows, so the Windows lane's existing job only asserts that refusal; the
  snapshot tests remain on the Linux extension lane and the ordinary POSIX
  suite. Date/Author: 2026-12-23, implementation agent.

- D7. Decision: convert `open_file_descriptor` `OSError` during restore into
  `_SnapshotVerificationError` and extend the missing-snapshot and
  unreadable-snapshot tests with manifest and continued-rollback assertions.
  Rationale: CodeRabbit's follow-up assessment of `execplan-855-a092-1` found
  that stream construction bypassed unknown classification and that
  missing-snapshot evidence did not check `unresolved.json` or another
  destination. Date/Author: 2026-12-23, implementation agent.

- D10. Decision: update the Context and orientation section of this in-progress
  plan to describe the snapshot implementation and label the hard-link
  behaviour as former. Rationale: CodeRabbit's formal review found the section
  still presented `os.link` and signature-only restore as current behaviour.
  Date/Author: 2026-12-23, implementation agent.

## Outcomes & retrospective

Base regression evidence: the old-descriptor test fails on the hard-link base
with restored bytes `b'mutated-bytes!'` instead of `b'original-bytes'`; it
passes on the snapshot implementation.

Bounded independent snapshots replace hard links, restore verification hashes
the exact bytes written into the temporary, and unverifiable restores are
recorded in failed and unknown state. CodeRabbit's ExecPlan and issue
assessments were repaired: snapshot read failures are classified as failed and
unknown, restored metadata comes from recorded evidence, and regressions cover
capture growth, interrupted copies, unreadable snapshots, recorded metadata,
and rollback continuation after an unverifiable destination. Follow-up
assessment findings on stream construction, missing-snapshot manifest evidence,
and unreadable-snapshot continued rollback were also repaired. Delivery remains
for EP-M5.

## Context and orientation

Former behaviour used hard links: `benchmarks/_archive_backup_copy.py` created
destination-local backups via `os.link` with a copy fallback, and
`benchmarks/_archive_restore.py` checked only the backup signature, not its
bytes. The current implementation creates bounded independent snapshots through
`benchmarks/_archive_snapshot.py`, records their length, SHA-256 digest, and
metadata as evidence, and restores through `benchmarks/_archive_restore.py`
after verifying the exact bytes copied into the restore temporary.
`benchmarks/_archive_preparation.py` drives snapshot preparation and validation.
`benchmarks/_archive_commit.py` records destination signatures and snapshots
before `_publish_all`. On failure, `benchmarks/_archive_rollback.py` restores
snapshots through `benchmarks/_archive_restore.py` and leaves unverifiable
destinations unresolved. `benchmarks/_archive_state.py` holds the publication
record and rollback state. Tests live in `cuprum/unittests/` under
`test_fetch_main_benchmark_publication*.py`, `test_benchmark_*.py`,
`test_fetch_main_benchmark_backup_inspection_*.py`, and
`test_fetch_main_benchmark_snapshot_backups.py`.

## Conformance basis

Upstream artefact: issue #855 body, scope, and acceptance criteria, and the
Coding Plan comment on #855 (inspected 2026-12-22). Requirements:

- REQ-SNAPSHOT: each pre-existing destination is preserved by an independent
  snapshot, not a hard link.
- REQ-BUDGET: snapshot storage is bounded and documented.
- REQ-VERIFY: restore verifies the backup holds the recorded version before
  installing it; unverifiable restores leave the destination unresolved.
- REQ-REGRESSION: a test mutates a destination through a descriptor opened
  before publication, forces a later member to fail, and asserts the
  destination is restored to original bytes or reported unresolved.
- REQ-DOCS: the developers' guide states the guarantee and trade-off.

## Verification plan

### Invariants and lemmas

- INV-INDEPENDENT: every backup file is a distinct inode from its destination
  and the original source bytes remain captured after snapshot completion.
- INV-EVIDENCE: snapshot evidence (length, SHA-256, metadata) is recorded only
  after the complete snapshot is written, fsynced, and validated.
- INV-RESTORE: a restore temporary is installed only after its copied bytes
  match the recorded length and digest and the source snapshot did not change.
- INV-UNRESOLVED: any restore that cannot verify its snapshot adds the
  destination to failed and unknown state; the destination remains untouched
  and the backup is retained.
- INV-BUDGET: logical snapshot bytes never exceed the per-file or aggregate
  `ArchiveLimits` ceilings.

### Axioms

- The filesystem reports identity, size, mtime, mode, and ctime faithfully.
- `hashlib.sha256` and `os.fsync` behave as documented by the standard library.
- Concurrent writes are not serialized by the filesystem; detected changes are
  rejected, and capture is not presented as a point-in-time snapshot.

### Verification methods and evidence

- Exact regression tests through `extract_artefact_archive` with the install
  seam and a descriptor opened before publication.
- Corrupt, missing, and unreadable snapshot tests asserting on-disk manifest,
  destination bytes, and continued rollback of another owned path.
- Boundary tests using small `ArchiveLimits` values.
- Property tests in
  `test_fetch_main_benchmark_publication_transaction_properties.py` continue to
  cover commit and rollback failure injection.
- Commands: focused pytest modules, then `make check-fmt`, `make lint`,
  `make typecheck`, `make markdownlint`, `make nixie`, and the relevant test
  suite.

## Milestones

### EP-M1: Regression tests

Add failing tests for old-descriptor mutation, unverifiable snapshot restore,
and snapshot limits; update tests that require hard-link creation.

### EP-M2: Bounded independent snapshots

Remove hard-link creation, add `benchmarks/_archive_snapshot.py` with exact
length hashing copy and budget, and record evidence in `_PublishRecord`.

### EP-M3: Verified restore

Verify evidence while copying into the restore temporary and mark failed
verification unknown/unresolved.

### EP-M4: Documentation and gates

Update developers' guide, design document, repository layout, changelog, and
this plan; run all gates.

### EP-M5: Delivery

Commit with checkpoint marker, push, open draft PR, run CodeRabbit reviews and
PR babysitting to merge.

Revision note (2026-12-22): initial plan created.
