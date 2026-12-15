# Architectural decision record (ADR) 035: Serialize worktree project-environment access

## Status

Accepted on 2026-12-06. Every supported operation that creates, replaces,
installs into, or consumes the worktree `.venv` takes one exclusive advisory
lock per canonical worktree before it starts. On POSIX the lock is held for the
guarded command and every descendant that inherited it; on Windows it is held
until the foreground command exits and, on interruption, until the command tree
has been ended. Direct Make gates and the repository's direct project-uv
workflow steps use the same launcher.

## Date

2026-12-06.

## Context and problem statement

Cuprum keeps one persistent uv project environment at `.venv` in each worktree.
Several Make leaves can mutate it: `.venv` runs `uv venv --clear`, `build` and
`typecheck` run `uv sync`, `develop` installs the native extension with
`maturin develop`, and `clean` removes the directory. Other leaves consume it:
`uv run pytest` and its batches, `ty check --python .venv`, the `VENV_TOOLS`
probes, boundary parity, and the interpreter probes in `test-rust`. `uv run`
also synchronizes the environment by default, so a consumer can silently become
a writer.

`.NOTPARALLEL` orders requirements inside one Make process. It says nothing
about two independent Make processes that share a checkout. During the gate run
for [PR #407], a lint invocation provisioned tooling through `uv run` while
another gate was discovering and running the test environment. The race left
the second process observing a Python 3.14 virtualenv bootstrap path without its
`_virtualenv` support, which made maturin discovery report a false negative
and caused a generated worker to fail while looking up a fixture. Both gates
passed when rerun sequentially on Python 3.13. The defect is cross-process
environment ownership, not the spelling or source work in [PR #407].

Issue [#417] asks for one supported ownership model, a deterministic contract,
overlapping lint and test evidence, preserved failure propagation, and
documented limitations. Hosted jobs normally have exclusive checkouts, but
repository-owned direct `uv run` and `uv sync` steps can still share a checkout
with another gate when a maintainer runs them locally, and the same model must
apply to both entrypoints.

## Decision drivers

- Keep the persistent project environment. The `make develop` to
  `make test-extension` handoff and warm dependency state must survive.
- Prevent concurrent mutation and consumption of `.venv` across independent
  Make processes, not merely within one process.
- Preserve the supported Python selection (`UV_PYTHON`) and every existing
  build flag.
- Reject a guarded command that would redirect uv to a different environment,
  because a lock on one path cannot protect another.
- Keep the guard usable before the protected environment exists, so it may
  import only the standard library.
- Preserve signals, standard streams, exit status, and diagnostics.
- Make the failure mode visible and bounded rather than hanging forever.

## Options considered

1. **Leave coordination to `.NOTPARALLEL` and sequential advice.** Rejected.
   The observed failure was caused by two independent Make processes; no
   within-process ordering rule can prevent it.
2. **Give every gate a fresh ephemeral environment.** Rejected. It would
   discard the warm environment and require a new handoff for the installed
   native extension and benchmark state. It also changes the supported
   interpreter and toolchain behaviour more than the defect justifies.
3. **Take one exclusive lock per worktree for each active environment
   operation.** Chosen. It preserves the persistent environment, protects both
   writers and long-running consumers, and is reentrant for descendants so a
   nested Make or uv call cannot deadlock.

| Option                  | Preserves warm env | Covers two Make processes | Native handoff intact |
| ----------------------- | ------------------ | ------------------------- | --------------------- |
| Within-process ordering | Yes                | No                        | Yes                   |
| Per-gate ephemeral envs | No                 | Yes                       | No                    |
| One worktree lock       | Yes                | Yes                       | Yes                   |

_Table 1: The rejected and chosen ownership models._

## Decision outcome

### One launcher and one lock file

`scripts/environment_lock.py` is the single supported launcher. Its policy,
request value objects, lock backend, execution seams, Windows job binding, and
Windows supervision path are the standard-library sibling modules
`scripts/environment_lock_policy.py`, `scripts/environment_lock_request.py`,
`scripts/environment_lock_backend.py`, `scripts/environment_lock_execution.py`,
`scripts/environment_lock_marker.py`, `scripts/environment_lock_windows.py`, and
`scripts/environment_lock_supervise.py`, so the launcher can load before the
environment it protects is acquired. The launcher and the policy module
re-export the names their contracts import so each definition has one owning
module. The lock lives at `.cache/cuprum-environment.lock`, which is
Git-ignored, outside `.venv`, and untouched by `make clean`. The file is
created if absent and never unlinked: unlinking a lock file lets a later
process create a different inode and enter the same domain.

The launcher canonicalizes the worktree, refuses one without `pyproject.toml`,
and accepts an explicit lock file only for tests and diagnosis. On POSIX it
acquires the lock and then `exec`s the command, marking the descriptor
inheritable so the lock lives until the command and every descendant that
inherited it have stopped. On Windows it creates the child suspended, assigns
it to a job object that carries `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, resumes
it, and holds the lock in the parent while the foreground command runs. A
normal exit drains the job before releasing the lock, and an interruption
terminates the job and drains it, both bounded at 120 seconds. A normal exit
whose drain expires terminates the remaining members before the lock is
released. If every member is a known build daemon, the command's status is
preserved, because the MSVC PDB server waits ten idle minutes before it exits
and the Visual C++ telemetry helper likewise outlives the compiler; neither is
the gate's work; any other member fails the run because its work may have been
required. The diagnostic names each member. If termination cannot be confirmed,
the launcher fails the run and reports the members: the job has already been
asked to terminate them, and the kill-on-close limit reissues termination when
the last handle closes, so a member cannot continue user-mode work after
release; the failed emptiness observation is reported, not hidden. The liveness
of the recorded holder, not only its pid match, is required for re-entry. The
drain reads the job's documented active-process accounting because a job handle
does not signal merely when its processes exit. If the job object cannot be
created or the process cannot be assigned to it, the launcher terminates the
suspended child and exits with status 1; it does not run the command under a
fallback supervisor. The `taskkill /T` and direct-child fallback applies when
an interruption cannot terminate an owned job. A child that cannot be resumed
after its suspended start is terminated the same way, and the launcher exits
non-zero because the command did not run. A descendant that survives a failed
`taskkill` fallback is still ended when the launcher closes its job handle,
because the job carries the kill-on-close limit. If the job object cannot be
established, the suspended child never runs, so no descendant can exist.
Standard input, output, error, and exit status are the command's own.

### Bounded wait and diagnostics

The default wait is 3,600 seconds. The holder records its process identifier
and the guarded program's name in the lock file after acquisition, so a
contender's diagnostic can name the holder without exposing argument values. On
Windows the advisory lock covers byte zero and the record starts at byte one,
so a contender reads the holder without touching the locked range. Contention
prints one diagnostic naming the lock, the holder, and the bound, and keeps
waiting; an exhausted bound reports the elapsed wait and exits with status 75
before the guarded command starts. The deadline is rechecked after each sleep,
so a descheduled contender that resumes late does not start the command.
`--try` performs one attempt and exits 75 rather than waiting. A configuration
refusal exits with status 78. A guard that would redirect uv to another project
environment fails closed rather than locking the wrong path.

Metrics and tracing are out of scope for this launcher: it loads before the
protected environment and must not install a global metrics recorder or tracing
subscriber. Its observation channel is plain stderr plus the lock-file holder
record.

### Reentrancy

The launcher exports `CUPRUM_ENVIRONMENT_LOCK_HELD` with the canonical lock
identity, the acquiring process identifier, and the inherited lock descriptor.
A descendant that kept the descriptor re-enters only when the descriptor still
names the lock file and already holds its lock, which proves it belongs to the
owning process tree. The holder record keeps the adopting ancestry, newest
first, and the adopting descendant republishes its marker: a parent or sibling
marker still matches through any live recorded owner, and the new owner's
descriptor-closing descendants match through the newest owner. Record updates
are serialized with a metadata byte-range lock beyond the primary lock byte;
exited owners are pruned, and the live ancestry is capped at 400 owners, which
fits the 4 KiB record bound. Metadata readers and writers each wait at most one
second; a read that cannot take the shared lock reports the record as
unreadable, and a write that cannot take the exclusive lock is skipped with a
warning, so a stopped writer can neither block a contender indefinitely nor
expose a partial or unserialized record. When the record does not name the
marker's owner, whether it is unreadable, absent, stale, skipped, or names a
pid reused by another live process, a marker whose owner is alive still
re-enters while the lock is held, so metadata contention cannot deadlock a live
owner's descriptor-closing descendant; the marker is internal inherited state,
so this does not trust an external input, and a forged marker by a process
outside the supported entrypoints is outside the model. Marker validation uses
non-blocking reads and is counted inside the acquisition deadline. A skipped
update can leave that adopter outside the record; its descriptor-retaining
descendants are unaffected, and a descriptor-closing descendant of the skipped
adopter is outside the guarantee for that pathological case. A descendant that
closed the descriptor, as Python's `close_fds` default does, falls back to the
recorded-holder check: the record must name the live holder, the probe must
fail, and the confirmation read must still admit it, with the mismatched-record
rule above applying. That fallback is the descriptor-lifetime limitation: a
process that closes every inherited descriptor and outlives its owner is
outside the guarantee. A descendant that inherits the marker after its owner
exits and kept the descriptor cannot re-enter a lock another gate now owns; it
waits instead. A different worktree or explicit lock file still takes its own
lock.

### Routing

Every command-position `uv` in the `Makefile` now expands through
`GUARDED_UV = $(UV_GUARD) $(UV)`. That includes the `.venv` creation, `build`,
`typecheck`, `develop`, the Python and Rust test routes, every tool route,
`clean`'s environment removal, and the `VENV_TOOLS` probes. The `uv` tool check
remains unguarded because it does not touch `.venv`. The release build is not a
uv command, but `python -m build` resolves to the project interpreter when
`.venv` is active, so `build-release` runs that command under `$(UV_GUARD)` as
well.

Operations that must agree share one ownership period rather than taking the
lock separately. `typecheck` runs its sync, the ty version probe, and the ty
inspection under one guard; `develop` and `modern-stable-develop` run ensurepip
and the maturin install together; `test-boundary-parity` resolves the
interpreter and runs the parity Cargo test together. The grouped shell bodies
still expand `$(GUARDED_UV)`, `$(TY)`, and `$(MATURIN)`, and `test-extension`
starts the nested `test-boundary-parity` target, so those commands re-enter
through the inherited marker and validate redirection instead of taking a
second lock on the same root.

Repository-owned direct project-uv steps in `ci.yml`, `macos-lifecycle.yml`,
`rust-boundaries.yml`, and `loom.yml` call the launcher explicitly.
`build-wheels.yml` verifies wheels in a `mktemp` directory with a cleanup trap
instead of creating the checkout's `.venv` or `.venv-newest`. Shared coverage
and mutation workflows own their checkouts and environments. The mutation
workflow sets `UV_PROJECT_ENVIRONMENT=/tmp/uv-project` only inside its
change-detection step under local `act` emulation; its later mutation step uses
the act checkout, so a local mutation run must use an exclusive checkout. A
hosted run isolates by its own checkout.

### Supported inputs and refused redirection

`UV_PYTHON`, `--python`, `--frozen`, `--locked`, `--no-sync`, `--no-project`,
`--isolated`, and `--script` remain supported. A guarded uv command is refused
if it selects another project or working directory through
`UV_PROJECT_ENVIRONMENT`, `UV_PROJECT`, `UV_WORKING_DIR`, `--project`, or
`--directory`, or if `--active`/`UV_ACTIVE` names a foreign `VIRTUAL_ENV`. The
scan deliberately covers uv's child arguments too, because the guard cannot
distinguish a child's option from uv's without reimplementing uv's parser; pass
a child's own `--project` or `--directory` after the `--` separator. Grouped
recipes pass `--grouped` because their program is a shell script that invokes
uv itself: the environment and working-directory checks still apply, while the
script text is not scanned as uv argv.

## Consequences

- Independent Make gates can still interleave between environment operations,
  but no two operations mutate or consume the same `.venv` concurrently.
  Dependent commands that must agree share one ownership period, but a gap
  between separate operations, or between a `develop` and a later
  `test-extension` invocation, is not reserved. That multi-step sequence needs
  an exclusive checkout.
- Routing tool-only uv commands through the same lock serializes more work than
  strictly necessary. The conservative choice gives one invariant and one
  contract; a finer classification can be measured later.
- A hard kill of the owning process tree releases the advisory lock when the
  descriptor closes. On Windows, the job's kill-on-close limit ends its
  remaining members when the launcher's last job handle closes, so a killed
  launcher does not strand them. A descendant that closes every inherited
  descriptor and outlives the owner on POSIX is outside the guarantee.
- Advisory locks are assumed to work on the checkout's filesystem. Network or
  emulated filesystems that do not implement them are outside the guarantee.
- A maintainer who invokes one of the uv-shebang helpers in `scripts/` directly,
  outside Make or the launcher, bypasses the lock. That limitation is recorded
  in the developers' guide.
- The lock file persists after release. Deleting it while a gate owns it splits
  the lock domain and must not be done.

## Verification

`tests/test_ci_environment_ownership_contract.py` holds the Makefile, workflow,
bootstrap-import, and wheel-environment contracts.
`tests/test_ci_environment_lock_behaviour.py` drives real processes with FIFO
handshakes for exclusion, reentrancy, independent worktrees, redirection
rejection, bounded wait, failure propagation, and child lifetime.
`tests/test_ci_environment_lock_make_behaviour.py` drives direct `make build`,
`make build-release`, and `make clean` invocations in a disposable worktree
with blocking `uv` and `python` doubles. The Windows end-to-end contract keeps
a grandchild active after the foreground exits and requires a contender to be
refused before the launcher drains it. The overlapping lint and test evidence
and the maturin and generated-worker probes are recorded in
`docs/execplans/issue-417-isolate-shared-virtual-environments-across-concurrent-gates.md`.

## References

- [Issue #417: Isolate shared virtual environments across concurrent gates][#417]
- [PR #407: Pin shared spelling baseline][PR #407]
- [ADR-018: Typed environment policies](adr-0018-typed-environment-policies.md)
- [ADR-029: Shared build resources and prepared Cargo state](adr-0029-shared-build-resources-and-prepared-cargo-state.md)

[#417]: https://github.com/leynos/cuprum/issues/417
[PR #407]: https://github.com/leynos/cuprum/pull/407
