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
lock backend, and Windows job helper are the standard-library sibling modules
`scripts/environment_lock_policy.py`, `scripts/environment_lock_backend.py`, and
`scripts/environment_lock_windows.py`, so the launcher can load before the
environment it protects is acquired. The lock lives at
`.cache/cuprum-environment.lock`, which is Git-ignored, outside `.venv`, and
untouched by `make clean`. The file is created if absent and never unlinked:
unlinking a lock file lets a later process create a different inode and enter
the same domain.

The launcher canonicalizes the worktree, refuses one without `pyproject.toml`,
and accepts an explicit lock file only for tests and diagnosis. On POSIX it
acquires the lock and then `exec`s the command, marking the descriptor
inheritable so the lock lives until the command and every descendant that
inherited it have stopped. On Windows it holds the lock in the parent while the
foreground command runs; an interruption terminates the job object and waits up
to 30 seconds for it to empty, falling back to tree or direct termination and
reporting an unconfirmed cleanup if the bound expires. If the job object cannot
be created or the process cannot be assigned to it, the same fallback runs: a
`taskkill /T` tree termination, then termination of the direct child if
`taskkill` is unavailable or fails. A host where both the job object and
`taskkill` are unavailable can therefore leave a descendant running after the
lock is released; that case is reported, and it is outside the interruption
guarantee. Standard input, output, error, and exit status are the command's own.

### Bounded wait and diagnostics

The default wait is 3,600 seconds. The holder records its process identifier
and a bounded command label in the lock file after acquisition, so a
contender's diagnostic can name the holder. Contention prints one diagnostic
naming the lock, the holder, and the bound, and keeps waiting; an exhausted
bound reports the elapsed wait and exits with status 75 before the guarded
command starts. The deadline is rechecked after each sleep, so a descheduled
contender that resumes late does not start the command. `--try` performs one
attempt and exits 75 rather than waiting. A configuration refusal exits with
status 78. A guard that would redirect uv to another project environment fails
closed rather than locking the wrong path.

Metrics and tracing are out of scope for this launcher: it loads before the
protected environment and must not install a global metrics recorder or tracing
subscriber. Its observation channel is plain stderr plus the lock-file holder
record.

### Reentrancy

The launcher exports `CUPRUM_ENVIRONMENT_LOCK_HELD` with the canonical lock
identity. A descendant that targets the same lock path runs without
reacquiring. The marker is set only after acquisition and is inherited by the
process tree, so a nested Make invocation driven by a test does not deadlock. A
different worktree or explicit lock file still takes its own lock.

### Routing

Every command-position `uv` in the `Makefile` now expands through
`GUARDED_UV = $(UV_GUARD) $(UV)`. That includes the `.venv` creation, `build`,
`typecheck`, `develop`, the Python and Rust test routes, every tool route,
`clean`'s environment removal, and the `VENV_TOOLS` probes. The `uv` tool check
remains unguarded because it does not touch `.venv`. The boundary-parity Cargo
run consumes the project interpreter, so it takes `UV_GUARD` directly rather
than through `GUARDED_UV`.

Repository-owned direct project-uv steps in `ci.yml`, `macos-lifecycle.yml`,
`rust-boundaries.yml`, and `loom.yml` call the launcher explicitly.
`build-wheels.yml` verifies wheels in a `mktemp` directory with a cleanup trap
instead of creating the checkout's `.venv` or `.venv-newest`. Shared coverage
and mutation workflows own their checkouts and environments; the mutation
workflow points `UV_PROJECT_ENVIRONMENT` at `/tmp/uv-project` only under local
`act` emulation, and a hosted run isolates by checkout.

### Supported inputs and refused redirection

`UV_PYTHON`, `--python`, `--frozen`, `--locked`, `--no-sync`, `--no-project`,
`--isolated`, and `--script` remain supported. A guarded uv command is refused
if it selects another project or working directory through
`UV_PROJECT_ENVIRONMENT`, `UV_PROJECT`, `UV_WORKING_DIR`, `--project`, or
`--directory`, or if `--active`/`UV_ACTIVE` names a foreign `VIRTUAL_ENV`. The
scan deliberately covers uv's child arguments too, because the guard cannot
distinguish a child's option from uv's without reimplementing uv's parser; pass
a child's own `--project` or `--directory` after the `--` separator.

## Consequences

- Independent Make gates can still interleave between environment operations,
  but no two operations mutate or consume the same `.venv` concurrently. The
  guard wraps each operation, not the whole Make process, so a gap between
  recipe lines is not reserved. A multi-step sequence that depends on retained
  state between commands therefore needs an exclusive checkout.
- Routing tool-only uv commands through the same lock serializes more work than
  strictly necessary. The conservative choice gives one invariant and one
  contract; a finer classification can be measured later.
- A hard kill of the owning process tree releases the advisory lock when the
  descriptor closes. A descendant that closes every inherited descriptor and
  outlives the owner is outside the guarantee.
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
`tests/test_ci_environment_lock_make_behaviour.py` drives direct `make build`
and `make clean` invocations in a disposable worktree with a blocking fake
`uv`. The overlapping lint and test evidence and the maturin and
generated-worker probes are recorded in
`docs/execplans/issue-417-isolate-shared-virtual-environments-across-concurrent-gates.md`.

## References

- [Issue #417: Isolate shared virtual environments across concurrent gates][#417]
- [PR #407: Pin shared spelling baseline][PR #407]
- [ADR-018: Typed environment policies](adr-0018-typed-environment-policies.md)
- [ADR-029: Shared build resources and prepared Cargo state](adr-0029-shared-build-resources-and-prepared-cargo-state.md)

[#417]: https://github.com/leynos/cuprum/issues/417
[PR #407]: https://github.com/leynos/cuprum/pull/407
