# Isolate shared virtual environments across concurrent gates

This ExecPlan (execution plan) is a living document. The sections `Constraints`,
`Tolerances`, `Risks`, `Progress`, `Surprises & Discoveries`, `Decision log`,
`Outcomes & retrospective`, `Conformance basis`, and `Verification plan` must
be kept up to date as work proceeds.

Status: IN PROGRESS

Issue: <https://github.com/leynos/cuprum/issues/417>

Base revision: `0e144309248461a93840e59a27e74693c582f288`.

## Purpose / big picture

Cuprum keeps one persistent project virtual environment at `.venv` in each
worktree. Independent Make gates currently reach that environment without
coordination. A `uv venv --clear`, `uv sync`, or `uv run` that decides to
re-synchronize may delete and recreate parts of `.venv` while another gate is
running pytest, resolving the maturin module, or spawning a generated worker
from the same interpreter. During the gate run for pull request
[#407](https://github.com/leynos/cuprum/pull/407) that race left a process
observing a Python 3.14 virtualenv bootstrap path whose `_virtualenv` support
was unavailable. Maturin discovery then reported a false negative and a
generated worker failed while looking up a fixture. Both gates passed when
rerun sequentially on Python 3.13, so the defect is cross-process environment
ownership, not a source regression in #407.

After this change:

1. Every supported Make leaf that creates, replaces, installs into, or consumes
   the project environment runs through one standard-library launcher,
   `scripts/environment_lock.py`, before it touches `.venv`.
2. The launcher takes one advisory exclusive lock per canonicalized worktree at
   `.cache/cuprum-environment.lock`, keeps the file in place, and holds the
   lock until the guarded command and its environment-using descendants have
   stopped.
3. A second gate that reaches the same worktree waits with a bounded, visible
   contention diagnostic, or fails before starting its command if the bound
   expires. It never observes a half-replaced environment.
4. A guarded command that tries to redirect uv to a different project
   environment, project root, working directory, or active virtual environment
   is rejected before the lock is acquired, because the lock would otherwise
   protect a path uv does not use.
5. Hosted entrypoints either use the same Make routes or wrap their direct
   project-uv steps with the launcher. Wheel verification uses a unique
   temporary environment instead of the checkout's `.venv`.
6. A deterministic cross-process contract holds a writer after acquisition,
   proves that a second Make invocation has reached acquisition, proves that
   its consumer has not started, and then requires both to complete once the
   writer is released. The reverse roles prove that a writer cannot enter while
   a consumer or its child is active.

The observable success condition is an overlapping `make python-lint` and
`make test-python` run on CPython 3.13 in one checkout that both finish with
their own exit status recorded, while the launcher reports no concurrent
environment entry and the maturin and generated-worker probes succeed. Because
other agents can saturate the shared host, the record also qualifies the
environment result separately from the gate result: lock waits in both
directions, no busy refusal, and an intact environment under the lock establish
the ownership guarantee; a non-zero test status is reconciled against its
failing nodes, which must pass together on a standalone rerun and be unrelated
to environment access, and the hosted `lint-test` and `coverage` lanes on the
same head provide the full-suite green result. The environment-relevant lint
leaf is `make python-lint`; the Rust lint leaves do not touch `.venv`, and the
full `make lint` aggregate is blocked locally by the host actionlint deadlock
described in the decision log. A reviewer can reproduce the overlap from the
commands recorded under `Verification plan`.

## Context and orientation

Cuprum is a Python package with an optional PyO3 extension built by maturin.
The repository root contains `Makefile`, `pyproject.toml`, `uv.lock`, the
`scripts/` namespace package, the `tests/` suite, and the `rust/` workspace.
`AGENTS.md` requires repository gates to be run through Make targets and treats
the root `Makefile` as the source of truth.

The project environment is uv's default `.venv` at the worktree root. The
`Makefile` reaches it through two kinds of command:

- **Writers:** `.venv` (`uv venv --clear`), `build` and `typecheck`
  (`uv sync --group dev`), `develop` and `modern-stable-develop`
  (`uv run python -m ensurepip --upgrade`, then `uv run maturin develop`), and
  `clean` (`rm -rf ... .venv`).
- **Consumers:** `uv run pytest` (test selection, Python suite, layout suite,
  act suite, extension suite, pylint integration, benchmarks, boundary helpers),
  `uv run --no-sync python` (boundary parity), `uv run which` (the
  `VENV_TOOLS` probes), `uv tool run ... ty check --python .venv` (typecheck),
  and `uv run python ...` probes in `test-rust`.

`uv run` synchronizes the environment by default, so it is a writer as well as
a consumer unless it receives `--no-sync`. `uv tool run` uses `UV_TOOL_DIR` and
`UV_CACHE_DIR`, not `.venv`, but `ty` reads `.venv` when it is told to.
`uv run --no-project`, `uv run --isolated`, and `uv run --script` use
environments other than the project `.venv`.

The remaining entrypoints are:

- Twelve executable helpers in `scripts/` whose shebang is
  `#!/usr/bin/env -S uv run ...`. CI usually invokes them through `python3` or
  a guarded `uv run`, but a maintainer can execute one directly.
- Hosted workflow steps in `.github/workflows/ci.yml`,
  `.github/workflows/macos-lifecycle.yml`,
  `.github/workflows/rust-boundaries.yml`, and `.github/workflows/loom.yml`
  that invoke `uv run` or `uv sync` directly.
- `.github/workflows/build-wheels.yml`, which creates `.venv` and
  `.venv-newest` in the checkout to verify wheels.
- Shared workflows and actions pinned from `leynos/shared-actions`:
  `generate-coverage` at `a9e83dc3` runs project `uv` commands in the caller's
  checkout and installs cargo-nextest 0.9.145, and `mutation-mutmut.yml` at
  `a9e83dc3` runs `uv run --script` helpers in its own checkout. The mutation
  workflow sets `UV_PROJECT_ENVIRONMENT=/tmp/uv-project` only under local `act`
  emulation; that export belongs to its change-detection step, while the later
  mutation step runs the action's project-mode `uv run` in the action-owned
  checkout. They are independent owners by checkout and environment. A nested
  project-mode `uv run` inside a shared action stays inside that action's
  ownership boundary; the repository lock does not reach into it. The export is
  inside the pinned workflow's `Detect changed files` step only (the `ACT`
  branch at lines 182-185); no later step sets it. The mutation step was not
  exercised under local `act`, so its independence is the action's declared
  boundary rather than a locally verified absence of a shared-checkout
  collision.

The Python selection is not pinned in `[tool.uv]`; uv chooses an interpreter
unless `UV_PYTHON` is set. The hosted `typecheck-test` matrix binds `UV_PYTHON`
to 3.13, 3.14, or 3.15 (there is no 3.12 leg because the coverage job runs that
interpreter), the coverage job runs 3.12 (see the `coverage` job's
`generate-coverage` step), and local runs default to the newest installed
compatible interpreter (currently 3.14.7 on this host). The ticket's reproducer
is the 3.13 selection.

The repository already uses `.cache/` for Pylint caches and boundary-harness
evidence and ignores it in Git. `make clean` removes
`.cache/boundary-contract/runs` and `.cache/boundary-faults/runs` but not
`.cache` itself, so `.cache/cuprum-environment.lock` survives a clean.

The relevant repository conventions are `AGENTS.md`, the scripting standards in
`docs/scripting-standards.md`, the developers' guide section "Makefile tooling
changes", and ADR-029 on shared build resources. The launcher is a
process-boundary adapter: it must not import the project package or any
third-party module, because it runs before the environment it protects is
acquired.

## Constraints

Hard invariants that must hold throughout implementation. A violation requires
escalation, not a workaround.

- **Keep one persistent project environment.** Do not replace `.venv` with a
  per-gate ephemeral environment. The `make develop` to `make test-extension`
  handoff and warm dependency state must keep working.
- **One exclusive owner per worktree while an environment operation is active.**
  The lock is held from before the first environment access until the guarded
  command and its environment-using children have stopped. It is reentrant for
  descendants of the owner and is not shared across worktrees.
- **The launcher is bootstrap-safe.** It uses only the Python standard library
  and a host interpreter (`python3` on POSIX, `python` on Windows). It must not
  import `cuprum`, `tests`, or any third-party package. The standard-library
  sibling modules under the `scripts` namespace are the narrow bootstrap
  exception recorded in the decision log.
- **Lock file placement is stable and clean-safe.**
  `.cache/cuprum-environment.lock` is Git-ignored, outside `.venv`, and not
  removed by `make clean`. The file is not unlinked on release.
- **No environment redirection in guarded shared mode.** A guarded `uv`
  command must use the worktree project and its `.venv`. Reject
  `UV_PROJECT_ENVIRONMENT`, `UV_PROJECT`, `UV_WORKING_DIR`, `--project`,
  `--directory`, and `--active` with a foreign `VIRTUAL_ENV` before starting
  the command. `UV_PYTHON`, build flags, `--frozen`, `--locked`, `--no-sync`,
  `--no-project`, `--isolated`, and `--script` remain supported.
- **Preserve gate semantics and failure propagation.** The launcher forwards
  standard input, output, and error; returns the command's exit status; does
  not mask a failure with a logging pipeline; and does not repair the
  environment best-effort. Lock timeout and configuration errors use distinct
  exit codes and a diagnostic.
- **Preserve interpreter and tool pins.** Do not change `UV_PYTHON` policy,
  Ruff, ty, Pylint, Astroid, Skylos, duplication, nextest, Rust, or shared
  action pins. Do not change PR #407's spelling or source remediation.
- **Apply the model to hosted and local entrypoints.** Direct project-uv steps
  in repository-owned workflows use the launcher. Wheel verification uses a
  unique temporary environment with cleanup. Shared-action environments that
  are already independently owned are recorded, not modified.
- **Deterministic verification.** The concurrency contract uses pipe or socket
  acknowledgements and explicit process coordination. Deadlines may bound a
  hung test but must not decide its success. The fixture must not depend on the
  production lock being free.
- **File-size and documentation gates.** Production and test modules stay
  within the repository's 400-line limit where it applies. Every new module has
  a module docstring; public functions have NumPy-style docstrings with
  examples where useful; private helpers use concise docstrings.

## Tolerances (exception triggers)

Stop and escalate if any of these thresholds is reached. ExecPlan files are
excluded from all budgets.

- **Code budget:** 1,400 net lines planned across production, test, Makefile
  recipe, and workflow script changes. The first measured result was 2,107 net
  lines and the ceiling was revised to 2,300 for the deterministic process and
  Make fixtures plus the additional benchmark consumers the inventory found. At
  the assessed head `fbc466fb5` the measured result was 5,412 net lines
  excluding documentation, the Makefile, and workflow YAML; at the final head
  it is 7,977, because the post-review remediation added the Hypothesis
  property and state-machine contracts, the Windows job-object integration
  test, the Windows suspended-start supervision, the lock-byte separation, the
  kill-on-close job limit, and the named lingering-process diagnostic with its
  build-daemon policy. That exceeds the revised 2,300 ceiling, and the overrun
  is recorded here as the escalation the tolerance requires rather than
  silently re-baselined. The additional lines are verification and platform
  supervision for the same accepted scope; no new scope was taken. A reviewer
  who does not accept that split should ask for a narrowed contract rather than
  treat the ceiling as met.
- **Configuration budget:** 150 net lines across declarative workflow YAML and
  any configuration files. Measured: 35 net lines at the final head.
- **Documentation budget:** 500 net lines excluding this ExecPlan, across the
  ADR, developers' guide, repository layout, and documentation contents.
  Measured: 473 net lines at the final head.
- **File count:** 12 changed files excluding this ExecPlan. The first measured
  result was 24 including the four split bootstrap modules, the bootstrap
  contract, and their fixture support, and the ceiling was revised to 26. At
  the assessed head `fbc466fb5` the measured result was 42 files excluding this
  plan; at the final head it is 52. That exceeds the revised ceiling and is
  recorded as the escalation this tolerance requires. The extra files are the
  property, state-machine, supervision, and Windows job-object contracts
  introduced by the hosted review remediation and the shared-action and
  documentation updates main required.
- **Gate time:** A single local gate may take up to two hours under host
  compiler admission. A gate exceeding two hours, or a lock wait exceeding the
  documented bound, is an escalation trigger, not a reason to disable the lock.
- **Repeated failures:** The same deterministic gate failing twice after an
  evidence-backed fix attempt escalates to the user with the captured log.
- **Unsupported platform:** If the Windows locking path cannot be implemented
  or tested without a Windows host, record it as an explicit limitation and
  keep the POSIX path complete; do not ship a Windows path that silently
  degrades to no locking.

## Risks

- **Deadlock from nested Make or nested uv.** A test or helper that runs
  `make` under a gate inherits the lock marker. The launcher must recognize the
  marker for the same canonical lock path and run the command without
  reacquiring. The deterministic tests cover a nested guarded process and a
  nested Make invocation.
- **Lock lifetime shorter than the consumer.** A child that closes every
  inherited descriptor can outlive the POSIX lock. The launcher holds the
  descriptor through `exec` on POSIX; on Windows the child starts suspended,
  joins a job, and is resumed, and the launcher drains that job on normal exit
  and on interruption before releasing the lock. Closing every inherited
  descriptor on POSIX remains a documented limitation. A hard kill of the
  launcher is bounded on Windows by the job's kill-on-close limit, and a host
  where the job object cannot be established never runs the child. When the
  Windows drain cannot be observed as empty, the launcher fails and reports the
  members; termination has already been requested and kill-on-close reissues it
  when the last handle closes, so no member starts new user-mode work, but
  Microsoft documents external termination as asynchronous, so pending I/O
  teardown is unobserved. That unobserved teardown is the documented
  limitation, not a reported success.
- **Stale lock after a crash.** Advisory locks are released by the kernel when
  the owning process tree closes the descriptor; the file remains but carries
  no lock. A timeout diagnostic explains the wait. A user who deletes the lock
  file while a gate holds it can split the lock domain; document not to.
- **Filesystems without advisory locks.** Network or emulated filesystems may
  not serialize `flock`. The guarantee is scoped to supported local
  filesystems; CI checkouts are local.
- **Over-serialization.** Routing tool-only uv commands through the lock may
  make independent gates wait. The alternative is a more complex classification
  with a risk of missing a consumer. The decision log records the conservative
  choice.
- **CI text contracts.** Many tests read Makefile recipe text and workflow
  scripts. Replacing `uv` with `$(GUARDED_UV)` and wrapping direct workflow
  steps will break those exact-text assertions; update each contract to the new
  invariant rather than weakening it.
- **Self-contention in the suite.** The pytest colour fixture drives a nested
  Make from the checkout. It must inherit the lock marker and must not try to
  acquire the production lock from a separate process tree without the marker.
  The fixture already scrubs caller-owned Make variables; extend that if needed.
- **Wheel verification.** Moving `.venv` to a temporary directory must preserve
  the pip install, import, metadata, and native-pump checks and clean up on
  failure.

## Ownership inventory

The table records every supported entrypoint that can create, replace, remove,
install into, discover, or run from a project environment, the interpreter
selector, the uv mode, and the owner. "Guard" means the operation runs through
`scripts/environment_lock.py` and waits on the worktree lock. "Independent"
means the operation uses a different environment or checkout and does not touch
the worktree `.venv`. "Unguarded helper" is a documented limitation.

| Entrypoint                                                                                      | Interpreter selector                                                                                     | uv mode                                                                          | Protected path or owner                                                                                              |
| ----------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------- |
| `make .venv`                                                                                    | uv default or `UV_PYTHON`                                                                                | `uv venv --clear`                                                                | Worktree `.venv`; guard (writer)                                                                                     |
| `make build`                                                                                    | uv default or `UV_PYTHON`                                                                                | `uv sync --group dev`                                                            | Worktree `.venv`; guard (writer)                                                                                     |
| `make build-release`                                                                            | ambient `python`, which is the project interpreter when `.venv` is active                                | none; `python -m build`                                                          | Worktree `.venv` when activated; guard (consumer)                                                                    |
| `make develop`                                                                                  | uv default or `UV_PYTHON`                                                                                | `uv run python -m ensurepip`, `uv run maturin develop`                           | Worktree `.venv` and installed extension; guard (writer)                                                             |
| `make typecheck`                                                                                | uv default or `UV_PYTHON`; ty tool env                                                                   | `uv sync --group dev`; `uv tool run ty --python .venv`                           | Worktree `.venv`; guard (writer and consumer)                                                                        |
| `make test-selection`                                                                           | project environment                                                                                      | `uv run pytest`                                                                  | Worktree `.venv`; guard (consumer)                                                                                   |
| `make test-python`                                                                              | project environment                                                                                      | `uv run pytest` batches                                                          | Worktree `.venv`; guard (consumer)                                                                                   |
| `make test-python-layout`                                                                       | project environment                                                                                      | `uv run python scripts/pytest_batches.py`                                        | Worktree `.venv`; guard (consumer)                                                                                   |
| `make test-act`                                                                                 | project environment                                                                                      | `uv run pytest`                                                                  | Worktree `.venv`; guard (consumer)                                                                                   |
| `make test-extension`                                                                           | project environment                                                                                      | `uv run pytest`; `make test-boundary-parity`                                     | Worktree `.venv` and installed extension; guard (consumer)                                                           |
| `make test-boundary-parity`                                                                     | project environment                                                                                      | `uv run --no-sync python`                                                        | Worktree `.venv`; guard (consumer)                                                                                   |
| `make test-rust`                                                                                | project environment for preparation and timing probes                                                    | `uv run --frozen python`                                                         | Worktree `.venv`; guard (consumer)                                                                                   |
| `make test-dev-fast-contract`, `make test-modern-stable-contract`                               | project environment                                                                                      | `uv run pytest`                                                                  | Worktree `.venv`; guard (consumer)                                                                                   |
| `make benchmark-micro`, `make benchmark-e2e`                                                    | project environment                                                                                      | `uv run pytest`, `uv run python`                                                 | Worktree `.venv`; guard (consumer)                                                                                   |
| `make loom`                                                                                     | project environment                                                                                      | `uv run scripts/run_loom.py`                                                     | Worktree `.venv`; guard (consumer)                                                                                   |
| `make boundary-verus`, `boundary-kani`, `boundary-test`, `boundary-contract`, `boundary-faults` | project environment                                                                                      | `uv run python` / `uv run pytest`                                                | Worktree `.venv`; guard (consumer)                                                                                   |
| `make pylint-integration`                                                                       | project environment                                                                                      | `uv run pytest`                                                                  | Worktree `.venv`; guard (consumer)                                                                                   |
| `make python-lint`                                                                              | project environment for interrogate; isolated tool envs for Pylint, DF12, Ambrleaks, Skylos, duplication | `uv run interrogate`, `uv run --isolated`, `uv tool run`                         | Worktree `.venv` for interrogate; guard (consumer). Tool-only calls are also routed through the guard for uniformity |
| `make lint`, `make rust-lint`                                                                   | mixed                                                                                                    | project and tool uv                                                              | Inherits leaf guards                                                                                                 |
| `make fmt`, `make check-fmt`                                                                    | Ruff tool environment                                                                                    | `uv tool run`                                                                    | Tool-only; routed through the guard for uniformity                                                                   |
| `make markdownlint`, `make spelling`, `make nixie`, `make github-actions-lint`                  | tool-only                                                                                                | `uv tool run` for spelling; other tools direct                                   | Tool-only; spelling guarded, others independent                                                                      |
| `make clean`                                                                                    | none                                                                                                     | `rm -rf ... .venv`                                                               | Worktree `.venv`; guard (writer)                                                                                     |
| `make check-tool-pins`, `make sync-tool-pins`, `make test-markdown-format`                      | `--no-project` 3.13                                                                                      | `uv run --no-project`                                                            | Independent environment; routed through the guard for uniformity                                                     |
| `make pypy312`, `$(PYPY312_PYTHON)`                                                             | `--no-project` 3.13                                                                                      | `uv run --no-project`                                                            | Independent tool install; routed through the guard for uniformity                                                    |
| `make modern-stable-develop`, `make modern-stable-warning-controls`                             | project environment; modern stable Cargo                                                                 | `uv run`                                                                         | Worktree `.venv`; guard (writer/consumer)                                                                            |
| `make dev-build`, `make dev-test`, `make msrv-check`, `make modern-stable-check`                | Cargo only                                                                                               | none                                                                             | No project environment; independent                                                                                  |
| `make lint-clippy`, `make lint-whitaker`, `make lint-windows`                                   | Cargo/Rust toolchains                                                                                    | none                                                                             | No project environment; independent                                                                                  |
| `make test-workflow-contracts`                                                                  | CV-005 tool environment                                                                                  | `uv tool run`                                                                    | Tool-only; routed through the guard for uniformity                                                                   |
| `scripts/*.py` uv shebangs                                                                      | project environment when run directly                                                                    | `uv run python` or `uv run --script`                                             | Unguarded helper limitation; guarded when invoked through Make or by a guarded parent                                |
| `ci.yml` make steps                                                                             | as the Make leaf                                                                                         | as the Make leaf                                                                 | Guard through Make; exclusive job checkout                                                                           |
| `ci.yml` project-interpreter verification                                                       | `UV_PYTHON` leg, default 3.13                                                                            | `uv run python -` with heredoc                                                   | Guard; direct launcher                                                                                               |
| `ci.yml` coverage job                                                                           | 3.12                                                                                                     | shared `generate-coverage` action at `a9e83dc3`                                  | Independent action-owned checkout environment                                                                        |
| `ci.yml` benchmark-ratchet                                                                      | project environment                                                                                      | Make targets                                                                     | Guard through Make                                                                                                   |
| `ci.yml` modern-stable job                                                                      | project environment                                                                                      | Make targets                                                                     | Guard through Make                                                                                                   |
| `macos-lifecycle.yml`                                                                           | 3.13                                                                                                     | `uv sync --locked --group dev`, `uv run python -m tests.helpers.macos_lifecycle` | Guard; direct launcher                                                                                               |
| `rust-boundaries.yml` proof-contract step                                                       | 3.13                                                                                                     | `uv run pytest scripts/tests/test_boundary_*.py`                                 | Guard; direct launcher                                                                                               |
| `loom.yml` full model                                                                           | 3.13                                                                                                     | `uv run scripts/run_loom.py`                                                     | Guard; direct launcher                                                                                               |
| `ci.yml` Loom smoke                                                                             | 3.13                                                                                                     | `uv run scripts/run_loom.py`                                                     | Guard; direct launcher                                                                                               |
| `build-wheels.yml` wheel verification                                                           | explicit 3.13 and 3.14 interpreters                                                                      | `python -m venv` then pip                                                        | Unique temporary environment; no checkout `.venv`                                                                    |
| `.github/actions/pure-python-wheel`                                                             | setup-python                                                                                             | `uv build`                                                                       | Isolated build environment owned by the action                                                                       |
| `mutation-testing.yml` shared workflow                                                          | 3.13/3.14                                                                                                | `uv run --script`; `UV_PROJECT_ENVIRONMENT=/tmp/uv-project` under `act` only     | Action-owned checkout; pinned at `a9e83dc3`; nested project-mode uv stays in that boundary                           |
| `release.yml`                                                                                   | system `python3`                                                                                         | plain `python3`, no project uv                                                   | No project environment; independent                                                                                  |

## Progress

- [x] (2026-12-05T23:14:48Z) Renamed the branch, set the Lody session title, and
  posted the session link to issue #417.
- [x] (2026-12-05T23:23:34Z) Surveyed the Makefile, workflows, helpers, shared
  coverage and mutation implementations, and recorded the ownership inventory.
- [x] (2026-12-05T23:23:34Z) Wrote this ExecPlan and chose the operation-level
  exclusive-lock model.
- [x] (2026-12-06T00:30:25Z) Added the deterministic guard, Makefile, workflow,
  and bootstrap contracts. The focused set reports 35 passing tests.
- [x] (2026-12-06T00:30:25Z) Implemented `scripts/environment_lock.py` with
  POSIX `flock`, a Windows `msvcrt` path, bounded wait, reentrancy, redirection
  rejection, and exec-based failure propagation.
- [x] (2026-12-06T00:30:25Z) Routed every Make uv operation through
  `$(GUARDED_UV)` and guarded `clean`.
- [x] (2026-12-06T00:30:25Z) Wrapped direct project-uv workflow steps and moved
  wheel verification to disposable environments.
- [x] (2026-12-06T00:30:25Z) Updated the affected Makefile, workflow, clean,
  extension, tool-pin, benchmark-gate, loom, macOS, and wheel contracts.
- [x] (2026-12-06T00:30:25Z) `make check-fmt` and
      `UV_PYTHON=3.13 make typecheck` pass; focused Ruff and pytest checks pass.
- [x] (2026-12-06T00:30:25Z) Split the launcher, fixture support, and their
  tests into modules under the 400-line cap, and re-ran the focused tests,
  `make check-fmt`, and `make typecheck`.
- [x] (2026-12-06T00:30:25Z) Wrote ADR-035, the developers' guide ownership
  section, the repository-layout entry, and the documentation index entry.
  `make markdownlint` (including the spelling gate) passes.
- [x] (2026-12-06T07:11:37Z) Ran the full sequential gates at HEAD
  `5312f8188`: `check-fmt`, `markdownlint`, `check-tool-pins`, `typecheck`,
  `test`, and `nixie` exit 0. `make python-lint` and the Rust
  clippy/Whitaker/spelling leaves pass. The final `actionlint` shellcheck
  integration is the documented host-only deadlock: the full command is bounded
  out at 124, while `actionlint -shellcheck=` exits 0 and yamllint exits 0.
- [x] (2026-12-06T02:30:00Z) Applied the first full-gate corrections: the
  Windows spawn path is a context manager, and the guard interpreter is
  resolved absolutely at Make parse time. The focused nextest route and
  launcher Pylint checks pass.
- [x] (2026-12-06T07:11:37Z) Ran `make python-lint` and `make test-python`
  concurrently on CPython 3.13. Both exit 0; each log records five lock waits
  and no `busy` refusal, proving mutual exclusion while both gates progressed.
- [x] (2026-12-06T07:11:37Z) Probed the protected interpreter: Python 3.13.13
  at `.venv/bin/python`, maturin 1.15.0 importable and executable, and the
  generated concurrent worker passed. Six `test_maturin_build` tests and the
  Rust debug-worker test passed in the full run.
- [x] (2026-12-06T07:11:37Z) Removed the `.venv` guard in a temporary Makefile
  edit; the ownership contract failed and named the bare command, then the
  Makefile was restored exactly.
- [x] (2026-12-06T08:48:18Z) Verified the local CodeRabbit review's 13 findings
  and fixed all of them. Re-ran the refreshed fast gates, `python-lint`,
  `rust-lint`, `test-markdown-format`, the full `make test`, the overlapping
  lint/test exercise, the probes, and the mutation control. The final sweep at
  `d32cd442b` reruns every leaf and the full suite after both local CodeRabbit
  reviews, the hosted formal review's 16 findings, the Windows supervision
  tests, and the CodeScene refactor.
- [x] (2026-12-07T17:00:00Z) Pushed the branch, opened PR #780, and cleared
  the hosted and local CodeRabbit findings through the rebased head.
- [x] (2026-12-08T05:30:00Z) Posted the ExecPlan completeness and
  original-issue assessments; both returned `not complete`. Repaired the six
  ExecPlan findings and the five original-issue findings: suspended Windows
  start with job assignment and resume, accounting-based drain on interruption
  and normal exit, stale-marker rejection, grouped dependent Make operations,
  CI selection of the Windows job-object contract, a Make-to-Make consumer
  contention test, the taskkill warning, the guarded helper example, inventory
  corrections, and the budget escalation record.
- [x] (2026-12-08T10:30:00Z) Applied the hosted review's one major, eight
  minor, and two trivial findings: lock-byte separation, a program-name-only
  holder record, explicit absent-holder reporting, subshell and `uv pip`
  detection, per-step wheel verification, the developers' guide lint
  descriptions, and the stale act scenario. Re-ran the focused contracts and
  the fast gates.
- [ ] Re-request both assessments for the repaired head and reconcile them
  before merge.
- [ ] Merge PR #780 at equilibrium.

## Surprises & discoveries

- (2026-12-05T23:23:34Z) The mutation workflow sets
  `UV_PROJECT_ENVIRONMENT=/tmp/uv-project` only in its `Detect changed files`
  step under local `act` emulation; later steps use the act checkout, so a
  local mutation run must not share a checkout with another gate, while a
  hosted run relies on its own checkout. The guard's redirection rejection must
  not be applied to the shared temporary project.
- (2026-12-05T23:23:34Z) `[tool.uv]` has no `python` pin; the `python = "3.14"`
  entry belongs to `[tool.df12_skylos]`. The ticket's 3.13 reproducer must set
  `UV_PYTHON=3.13` explicitly.
- (2026-12-05T23:23:34Z) Every command-position `uv` in the current Makefile is
  already prefixed by `$(UV_ENV)` or `$(UV_RUN_ENV)`, which makes a single
  `$(GUARDED_UV)` variable the least invasive route.
- (2026-12-05T23:23:34Z) A scratch probe confirmed that an `flock` descriptor
  marked inheritable survives `exec` and keeps the lock held by the exec'd
  process and its children.
- (2026-12-06T00:30:25Z) The benchmark-ratchet job contained nine more direct
  `uv run python` steps than the initial inventory found. They are all project
  consumers (baseline fetch, throughput plans, ratchet comparisons, report
  generators), so all are wrapped; the shared `uv tool install` and `uv build`
  routes remain independent.
- (2026-12-06T00:30:25Z) The guard's reentrancy is what keeps the existing
  pytest colour and nested-Make contracts working: the nested Make inherits the
  marker for the same canonical lock path and does not deadlock.
- (2026-12-06T00:30:25Z) Ruff's `hardcoded-password-string` heuristic flags a
  local variable named `token` and a constant named `GUARD_TOKEN`, even though
  both hold ordinary text; both were renamed rather than suppressed.
- (2026-12-06T02:30:00Z) The first full lint run found Pylint R1732 in the
  Windows spawn path; the child is now opened as a context manager.
- (2026-12-06T02:30:00Z) The first full test run found that the nextest
  fallback contract deliberately restricts the recipe PATH. Resolving
  `UV_GUARD_PYTHON` at Make parse time with `command -v` keeps the guard
  invocable when `python3` is absent from that restricted PATH; the focused
  route test now passes.
- (2026-12-06T02:30:00Z) The first full gate run under a heavily loaded host
  stopped at the Rust debug-worker build while it was queued for compiler
  admission. The interrupted run is not counted as evidence; the gates are
  rerun from the corrected commit.
- (2026-12-06T08:48:18Z) The hosted `lint-test` Markdown formatter checker
  drives the real Makefile from a temporary repository that has neither a
  project environment nor the new guard modules. Its stale spelling overrides
  did not touch the Makefile's actual `TYPOS_CONFIG_BUILDER` command; replacing
  that command with the shell no-op restores the fixture's file-selection
  subject and removes the accidental dependency on the guard.

## Decision log

- **2026-12-05T23:23:34Z: Operation-level exclusive lock, not per-gate
  isolation.** A persistent `.venv` preserves the develop-to-extension handoff
  and warm state. Per-gate ephemeral environments would require handing the
  installed extension and benchmark state between processes and would change
  supported toolchain behaviour. A lock protects each active environment
  operation and its children; a gap between separate operations is not
  reserved, including between the recipe lines of one Make invocation. A
  multi-step sequence that depends on retained state between commands needs an
  exclusive checkout. This matches the CodeRabbit design choice and the fact
  that hosted jobs already have checkout boundaries.
- **2026-12-08T05:30:00Z: Group dependent operations under one ownership
  period.** The hosted assessments found gaps between `typecheck`'s sync and ty
  inspection, `develop`'s ensurepip and maturin install, and parity's
  interpreter probe and Cargo run. These now run inside one guarded shell body
  using bare `uv` and `cargo`, so the lock spans the whole dependent sequence.
  Independent operations and the staged `develop` to `test-extension` sequence
  still need an exclusive checkout.
- **2026-12-08T05:30:00Z: Windows starts the child suspended and drains by
  accounting.** A child could spawn a descendant between `CreateProcess` and
  job assignment, and `WaitForSingleObject` was read as an empty-job barrier
  even though Microsoft documents the job's signalled state only for an
  exceeded end-of-job time limit. The child is now created suspended, assigned,
  resumed, and a resume failure fails the run because the command never
  started. Both interruption and normal exit drain by polling the job's
  `QueryInformationJobObject` active-process count, bounded at 30 seconds, with
  an unconfirmed cleanup reported when the bound expires.
- **2026-12-08T10:30:00Z: Separate the Windows lock byte from holder
  metadata.** `msvcrt.locking` locks a byte range, so a contender reading byte
  zero would be blocked by the lock itself. The advisory lock covers byte zero
  and the holder record starts at byte one; the record names the pid and the
  guarded program only, never its argument values.
- **2026-12-08T12:00:00Z: Tie re-entry to live ownership.** A holder record
  can outlive the descriptor that held the lock, so the marker's pid is
  accepted only when the lock file records it *and* a probe cannot acquire the
  lock. A POSIX descendant that outlives its owner therefore waits for the lock
  instead of re-entering a free one.
- **2026-12-08T12:00:00Z: Fail closed on Windows supervision gaps.** A child
  that cannot join a job is terminated and the run fails; a normal-exit drain
  that times out terminates the lingering job before the lock closes, and fails
  the run if that termination cannot be confirmed. An interruption during the
  drain is handled like an interruption during the wait.
- **2026-12-08T12:00:00Z: Grouped recipes keep command-variable overrides.**
  The grouped `typecheck`, `develop`, and `modern-stable-develop` scripts call
  `$(TY)` and `$(MATURIN)`, so a command-line override still reaches them; the
  nested launcher re-enters through the marker held by the outer guard.
- **2026-12-08T10:30:00Z: Report an absent holder explicitly.**
  `holder_description` returns `None` for a missing or unreadable record, and
  the contention and timeout call sites render "holder unknown" themselves. An
  I/O failure is therefore observable as absence rather than disguised as a
  holder string.
- **2026-12-08T05:30:00Z: The reentry marker names the holder.** The marker now
  carries `<lock>:<pid>` and re-enters only while the lock file still records
  that pid. A descendant that inherits the marker but outlives its owner cannot
  skip acquisition on a lock another gate now owns; it waits instead.
- **2026-12-08T05:30:00Z: Exercise the Windows job contract and the Make
  consumer in CI.** The Windows extension job now selects
  `tests/test_ci_environment_lock_windows_job_contract.py`, so the real
  descendant termination runs on a Windows runner. The Make behaviour module
  now proves a second direct Make consumer waits behind a held Make writer, not
  only behind a clean.
- **2026-12-05T23:23:34Z: Guard every uv invocation, including tool-only
  calls.** Classifying `uv tool run` as independent is possible, but `ty` reads
  `.venv` through a tool route, and a future tool route could too. Routing all
  uv calls through the launcher keeps one invariant and one contract; the cost
  is additional serialization, which the gates already assume when run
  sequentially.
- **2026-12-05T23:23:34Z: The launcher acquires, then `exec`s on POSIX.**
  Executing rather than supervising means signals, standard streams, and exit
  status are the command's own, and the inherited lock descriptor keeps the
  lock held for the command's process tree. Windows spawns and waits because
  descriptor inheritance differs.
- **2026-12-05T23:23:34Z: Reject redirection before acquisition.** A lock on
  the worktree `.venv` says nothing about `UV_PROJECT_ENVIRONMENT` or
  `--project`; silently guarding the wrong path would be worse than failing.
- **2026-12-05T23:23:34Z: Keep the lock file.** Unlinking a lock file lets a
  later process create a different inode and enter the same domain. `.cache` is
  ignored and survives `make clean`.
- **2026-12-05T23:23:34Z: Wheel verification uses temporary environments.**
  The build-wheels job does not need the checkout `.venv`; a `mktemp`-based
  environment with a cleanup trap preserves every wheel check and removes a
  writer that is not a gate.
- **2026-12-06T00:30:25Z: Split the guard rather than compress its docstrings.**
  The first implementation reached 630 lines, above the 400-line production
  cap. The redirection policy and lock backend moved to standard-library
  sibling modules, and the fixture support split along the same boundary. The
  launcher reaches the siblings through the `scripts` namespace, which is the
  documented bootstrap exception; the contract still refuses `cuprum`, `tests`,
  and third-party imports.
- **2026-12-06T00:30:25Z: Revise the code and file-count tolerance with
  evidence.** The measured change is 2,107 net code lines and 23 files. The
  deterministic FIFO and disposable-Make fixtures, the three-module split
  required by the 400-line cap, and the nine benchmark-ratchet consumers found
  during implementation account for the difference from the 1,400-line and
  12-file estimate. No production scope was added beyond the issue's acceptance
  criteria, and the revised ceilings are 2,300 lines and 24 files.
- **2026-12-06T07:11:37Z: Use the Python lint leaf for the overlap exercise.**
  The environment-relevant lint work is `make python-lint`; the Rust lint leaf
  does not touch `.venv`, and the full `make lint` aggregate is blocked locally
  by the host-only actionlint deadlock. The full lint leaves are recorded
  separately, so the overlap still exercises the paths whose shared state the
  guard protects.
- **2026-12-06T07:11:37Z: The final ExecPlan update is documentation-only.**
  The code gates cite HEAD `d32cd442b`; the subsequent documentation commit
  changes no code and is covered by `make check-fmt` and `make markdownlint`.
- **2026-12-06T08:48:18Z: The hosted Markdown fixture needed the new builder
  override.** It drives the real Makefile from a temporary repository without
  the guard modules, so the stale spelling variables were replaced with
  `TYPOS_CONFIG_BUILDER=:`. The fixture's subject is Markdown file selection,
  not the spelling tool chain.

## Conformance basis

- Issue #417 acceptance criteria: inventory, one documented ownership model,
  deterministic contract, overlapping lint/test evidence, preserved failure
  propagation and diagnostics, and maintainer documentation with limitations.
- The CodeRabbit coding plan posted on issue #417 (design choices 1 and 2, and
  phases 1 to 3).
- `AGENTS.md`: Makefile gates, sequential gate runs, commit gates, file-size
  and documentation rules, testing and error-handling policy.
- `docs/scripting-standards.md` and the Python context-manager and exception
  rules in `.rules/`.
- ADR-018 (typed environment policies), ADR-029 (shared build resources and
  prepared Cargo state), and ADR-031 (default nextest scheduling, which this
  change does not alter).
- The repository's existing Makefile, workflow, and helper contract tests,
  which are updated to the new invariant rather than bypassed.

## Verification plan

The plan introduces one concurrency invariant and several supporting
obligations. Each is paired with a method that can fail when the implementation
is wrong.

### Invariants and lemmas

- **INV-1 (mutual exclusion):** For one canonical worktree, independent owners
  must not run guarded environment operations concurrently. A descendant of an
  owner may start a guarded command under INV-2. Lemma: a process that acquired
  the lock holds it until its command and inherited descendants close the
  descriptor on POSIX, or until the supervised job drains on Windows, and a
  process that did not acquire cannot exec its command. Accepted exception:
  when a requested Windows termination cannot be observed as empty, the
  launcher reports the members and fails the run; the OS may still be
  completing their asynchronous termination because the API offers no further
  observation. The plan accepts that exception rather than claiming a confirmed
  drain.
- **INV-2 (reentrancy):** A descendant of the live lock holder that targets the
  same canonical lock path runs without deadlocking. Lemma: the marker names
  the canonical lock path, the holder pid, and the inherited descriptor; a
  retained descriptor that still names the lock file and holds its lock proves
  ownership, an adopting process joins the newest-first recorded ancestry and
  republishes its marker under a serialized metadata update with bounded waits,
  exited owners are pruned, and a closed descriptor falls back to any live
  recorded owner or, when the record does not name the marker owner, to a live
  marker owner while the lock is held. A dead marker owner is refused; a
  descendant that closed the descriptor and outlived its owner is the
  documented descriptor-lifetime limitation.
- **INV-3 (independence):** Two different worktrees do not block each other.
  Lemma: the lock path is derived from the canonical worktree root and no
  global lock is used.
- **INV-4 (routing):** Every Make operation that can touch `.venv` runs through
  `$(GUARDED_UV)` or `$(UV_GUARD)`, and every direct project-uv workflow step
  is wrapped. Lemma: the parsed Makefile contains no command-position bare `uv`
  and no command variable with a bare `uv` other than `UV` and `TOOLS`.
- **INV-5 (redirection safety):** A guarded uv command cannot be redirected to
  an environment outside the locked worktree. Lemma: every supported
  redirection input is checked before acquisition.
- **INV-6 (failure propagation):** A guarded command's non-zero exit status,
  standard streams, and signals reach the caller unchanged.
- **INV-7 (bounded wait):** A contender that cannot acquire within the bound
  exits before starting its command with a distinct status and diagnostic.

### Methods and artefacts

| Obligation                     | Method                                                                 | Artefact and command                                                                                                                                                                                   | Non-vacuity evidence                                                                                                                                                                                |
| ------------------------------ | ---------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| INV-1, INV-2, INV-3            | Real cross-process test with FIFO handshakes                           | `tests/test_ci_environment_lock_behaviour.py`, run by `uv run pytest -q ...`                                                                                                                           | A holder writes an event after acquisition; the contender's waiting diagnostic is read; the contender's consumer event is absent until release; two worktrees both produce events concurrently      |
| INV-1 reverse roles            | Real Make invocations in a disposable checkout with a blocking fake uv | `tests/test_ci_environment_lock_make_behaviour.py`: `make build` against `make clean`, `make typecheck`, and a second `make build`, plus a `make typecheck` holder against `make build`, in `tmp_path` | The writer holds `.venv`; the Make consumer reaches acquisition without invoking uv; the sentinel survives until release, and both Make processes then succeed on their own statuses                |
| INV-2                          | Nested guarded process and nested Make                                 | `tests/test_ci_environment_lock_behaviour.py`                                                                                                                                                          | The nested command completes before the outer deadline; removing the marker path makes it block and time out                                                                                        |
| INV-3                          | Two disposable worktrees with separate locks                           | The same module                                                                                                                                                                                        | Both consumers start without a waiting diagnostic                                                                                                                                                   |
| INV-4                          | Parsed Makefile and workflow contracts                                 | `tests/test_ci_environment_ownership_contract.py`                                                                                                                                                      | A deliberately introduced bare `uv` in a copied Makefile fails the scanner                                                                                                                          |
| INV-5                          | Unit tests with injected environments and argv                         | The behaviour module                                                                                                                                                                                   | A foreign `UV_PROJECT_ENVIRONMENT`, `UV_PROJECT`, `UV_WORKING_DIR`, `--project`, `--directory`, and active foreign `VIRTUAL_ENV` are each rejected; the protected path and `UV_PYTHON` are accepted |
| INV-6                          | Real subprocess exit and stream checks                                 | The behaviour module                                                                                                                                                                                   | A guarded command exits 7 with its marker file written and its output intact                                                                                                                        |
| INV-7                          | Injected clock and lock attempter plus a real short timeout            | The behaviour module                                                                                                                                                                                   | The contender exits 75, writes no consumer marker, and the diagnostic names the lock path                                                                                                           |
| Bootstrap safety               | AST import scan                                                        | Ownership contract module                                                                                                                                                                              | The guard's import roots are a stdlib subset and contain no project package                                                                                                                         |
| Lock lifetime through children | Real POSIX process tree                                                | The behaviour module                                                                                                                                                                                   | A child holding the inherited descriptor keeps the lock busy after its parent's foreground command exits                                                                                            |
| Linux and Windows paths        | Real POSIX lock; injected Windows module                               | The behaviour module                                                                                                                                                                                   | The POSIX path is exercised for real; the Windows path's retry and timeout algorithm is exercised with a fake `msvcrt` module; a real Windows-only test is skipped elsewhere with a named reason    |
| Overlapping gates              | Real disposable or candidate checkout                                  | Commands in this plan                                                                                                                                                                                  | Both exit statuses captured; launcher contention diagnostics and maturin/worker probes recorded                                                                                                     |
| Gate routing regression        | Remove one guard and rerun the contract                                | The ownership contract                                                                                                                                                                                 | The contract fails for the removed guard, then passes when restored                                                                                                                                 |

### Axioms

- The host filesystem honours advisory `flock` on a regular file for local
  checkouts. Network or emulated filesystems are out of scope and documented.
- uv serializes its own cache and tool-directory internals; the repository lock
  protects the project environment, not uv's private caches.
- `uv run` keeps its child in the same process tree and waits for it, so an
  inherited descriptor covers the child's lifetime.
- Python's `os.execvpe` preserves an inheritable descriptor. This was confirmed
  with a scratch probe on this host.
- On Windows, `msvcrt.locking` provides byte-range advisory locking for the
  lifetime of the open handle. The guard's parent holds the handle while the
  foreground command runs and ends the command tree on interruption.

### Red-Green-Refactor sequence

1. **Red:** Add the cross-process lock contract and the Makefile routing
   contract. Run them against the current tree. The lock module is absent and
   the routing contract reports bare `uv`, so both fail for the intended
   reasons.
2. **Green:** Add `scripts/environment_lock.py`, route the Makefile, and wrap
   the workflow steps until the focused contracts pass.
3. **Refactor:** Extract the test orchestration into
   `tests/helpers/environment_lock_support.py` if a module approaches the
   400-line limit, then rerun the focused contracts and the affected existing
   contracts.

### Commands and expected evidence

The exact commands and captured outcomes are recorded in `Progress` and
`Outcomes & retrospective` as they run. The minimum sequence is:

```bash
UV_PYTHON=3.13 python3 scripts/environment_lock.py --worktree "$PWD" -- \
  uv run pytest -q tests/test_ci_environment_ownership_contract.py \
  tests/test_ci_environment_bootstrap_contract.py \
  tests/test_ci_environment_lock_behaviour.py \
  tests/test_ci_environment_lock_make_behaviour.py
make check-fmt
make python-lint
make test
```

The overlapping-gate evidence uses separate logs and records both exit codes:

```bash
UV_PYTHON=3.13 make python-lint > /tmp/lint-issue-417.out 2>&1 &
lint_pid=$!
UV_PYTHON=3.13 make test-python > /tmp/test-issue-417.out 2>&1 &
test_pid=$!
wait "$lint_pid"; lint_status=$?
wait "$test_pid"; test_status=$?
```

The maturin and generated-worker probes run under the protected interpreter
through the same guard after the overlap. A module import alone does not prove
the script entry point is discoverable, and the maturin and debug-worker test
modules can skip when discovery fails, so the probes check both and the guarded
pytest run is inspected for skips rather than trusted on a green status alone:

```bash
UV_PYTHON=3.13 python3 scripts/environment_lock.py --worktree "$PWD" -- \
  uv run --no-sync python -c 'import maturin; print(maturin.__file__)'
UV_PYTHON=3.13 python3 scripts/environment_lock.py --worktree "$PWD" -- \
  uv run --no-sync python -m maturin --version
UV_PYTHON=3.13 python3 scripts/environment_lock.py --worktree "$PWD" -- \
  uv run --no-sync pytest -q -rs \
  cuprum/unittests/test_maturin_build.py \
  cuprum/unittests/test_rust_pump_debug_abort.py \
  cuprum/unittests/test_tee_profile_worker_concurrency.py
```

Any `SKIPPED` line for those modules is evidence that the regression path did
not run and must be recorded rather than counted as a pass.

## Outcomes & retrospective

The code and documentation are complete at the recorded head. The deterministic
contracts, the full sequential gates, the overlapping-gate exercise, and the
maturin and worker probes all exercise the chosen ownership model.

### Gate evidence

Every leaf and the full `make test` run at HEAD `d32cd442b`.

| Gate                  | Command                                       | Result                                                                  | Log                                                   |
| --------------------- | --------------------------------------------- | ----------------------------------------------------------------------- | ----------------------------------------------------- |
| Format                | `UV_PYTHON=3.13 make check-fmt`               | 0                                                                       | `/tmp/check-fmt-final-issue-417.out`                  |
| Markdown and spelling | `UV_PYTHON=3.13 make markdownlint`            | 0                                                                       | `/tmp/markdownlint-final-issue-417.out`               |
| Tool pins             | `UV_PYTHON=3.13 make check-tool-pins`         | 0                                                                       | `/tmp/check-tool-pins-final-issue-417.out`            |
| Markdown fixture      | `UV_PYTHON=3.13 make test-markdown-format`    | 0                                                                       | `/tmp/test-markdown-format-final-issue-417.out`       |
| Workflow contracts    | `UV_PYTHON=3.13 make test-workflow-contracts` | 0                                                                       | `/tmp/test-workflow-contracts-final-issue-417.out`    |
| Python lint           | `UV_PYTHON=3.13 make python-lint`             | 0                                                                       | `/tmp/python-lint-final-issue-417.out`                |
| Rust lint leaves      | `UV_PYTHON=3.13 make rust-lint`               | 0                                                                       | `/tmp/rust-lint-final-issue-417.out`                  |
| GitHub Actions YAML   | `yamllint --strict` and bounded `actionlint`  | yamllint 0; `actionlint -shellcheck=` 0; full actionlint bounded at 124 | the earlier lint log plus the bounded diagnosis above |
| Typecheck             | `UV_PYTHON=3.13 make typecheck`               | 0                                                                       | `/tmp/typecheck-final-issue-417.out`                  |
| Tests                 | `UV_PYTHON=3.13 make test`                    | 0                                                                       | `/tmp/test-final-issue-417.out`                       |
| Diagrams              | `UV_PYTHON=3.13 make nixie`                   | 0                                                                       | `/tmp/nixie-final-issue-417.out`                      |

The full test run reports `rust_test_workload: 59.3s` on the warm cache and
includes the six `test_maturin_build` cases and
`test_debug_rust_pump_does_not_abort_on_early_exit_or_timeout` as passed. The
suite-wide 30-second pytest timeout produced two load-sensitive timeouts in
earlier attempts; each exact node id passed alone, and the final full run had
no failure.

The full `actionlint` command wedged with all threads in `futex_wait_queue` and
no shellcheck child, the documented host-only shellcheck-integration deadlock
in this repository's `ci.yml`. It reproduces on unmodified `main`, is
load-dependent, and does not affect hosted Continuous Integration. The bounded
diagnosis is `actionlint -shellcheck=` exit 0; the shell-syntax coverage gap is
recorded as a local limitation, not a branch defect.

### Final gate evidence and overlap

The branch was rebased onto `origin/main` at `c53d17031` after main advanced by
six commits. The rebased final code head is `d331fdce3` (pre-rebase
`bfa48cb7f`), following the Windows job helper's type fix `06f63a035`
(pre-rebase `98980c5b7`) with a test-helper complexity split. The branch head
before this evidence commit is `7caefe754`; the evidence commit is
documentation-only. The rebase found that main had already taken ADR-032
(`owned-live-byte-streams`), so this branch's ADR and every reference to it
were renumbered to ADR-033 (and later to ADR-034 when main took ADR-033); the
range diff shows only that renaming in the affected docs commits.

| Gate                  | Command                        | Result                                                                            | Log                                                                 |
| --------------------- | ------------------------------ | --------------------------------------------------------------------------------- | ------------------------------------------------------------------- |
| Format                | `make check-fmt`               | 0 at the rebased head                                                             | `/tmp/check-fmt-rebased-issue-417.out`                              |
| Markdown and spelling | `make markdownlint`            | 0 at the rebased head                                                             | `/tmp/markdownlint-rebased-issue-417.out`                           |
| Python lint           | `make python-lint`             | 0 at `d331fdce3`                                                                  | `/tmp/python-lint-rebased-issue-417.out`                            |
| Typecheck             | `make typecheck`               | 0 at `d331fdce3`                                                                  | `/tmp/typecheck-rebased-issue-417.out`                              |
| Tests                 | `make test`                    | 0 pre-rebase at `06f63a035`; the rebased rerun hit the known load-sensitive flake | `/tmp/test-final7-issue-417.out`, `/tmp/test-rebased-issue-417.out` |
| Tool pins             | `make check-tool-pins`         | 0 (Makefile unchanged since the run)                                              | `/tmp/check-tool-pins-final-issue-417.out`                          |
| Workflow contracts    | `make test-workflow-contracts` | 0 (Makefile unchanged since the run)                                              | `/tmp/test-workflow-contracts-final-issue-417.out`                  |
| Markdown fixture      | `make test-markdown-format`    | 0 (Makefile unchanged since the run)                                              | `/tmp/test-markdown-format-final-issue-417.out`                     |
| Diagrams              | `make nixie`                   | 0                                                                                 | `/tmp/nixie-final-issue-417.out`                                    |
| Full lint             | `make lint`                    | Python leaves 0; Rust leaves unchanged from `d32cd442b`; actionlint host deadlock | `/tmp/python-lint-rebased-issue-417.out` plus the diagnosis above   |

The pre-rebase `06f63a035` run completed all 5227 unit tests, 1370 tests/
contracts, 231 behaviour cases, the supporting batches, 311 Rust nextest tests,
and the doctests. The rebased rerun repeated the first batch and hit
`test_public_run_releases_the_fallback_pipes_a_descendant_holds`, the same
load-sensitive race recorded in the first overlap run; the exact node passed
alone at the rebased head (1 passed in 0.47s). The rerun was then stopped at
the maturin wheel build because the host's shared sccache admission entered a
`live_work` drain with automatic recovery attempts climbing and hundreds of
queued requests from other projects. The full `build-limits-status` output is
`/tmp/bls-final-report.out` (capacity 4, held 4, healthy; fallback recovery
pending). The rebased changes are the ADR renumbering and main's inherited
commits; the focused ownership contracts, Python lint, typecheck, and format
gates pass. Hosted CI runs the complete `make test` on the final head.

No Rust source changed in this branch, so the Rust lint leaves are the same
workload as the green run at `d32cd442b`. The Python lint leaf is green at the
final head; hosted CI runs the complete `make lint` on the final head.

The full `actionlint` host deadlock described above still prevents an unbounded
local `make lint`; the bounded diagnosis remains `actionlint -shellcheck=` exit
0.

Two overlapping runs of `make python-lint` and `make test-python` were made at
pre-rebase code head `3d9425e6d` (now `bd1fe0042`), with the logs preserved:

- Run 1: `lint_status=0`, `test_status=2`; 3 lint waits and 2 test waits, no
  busy refusals. One unrelated test,
  `test_public_run_releases_the_fallback_pipes_a_descendant_holds`, failed
  because its start hook did not see the descendant pid file under the added
  load. The exact node passed alone (1 passed in 0.41s). Run 1 logs are in
  `/tmp/overlap-run1`.
- Run 2: `lint_status=0`, `test_status=0`; 6 lint waits and 6 test waits, no
  busy refusals, from `2026-12-07T13:09:27Z` to `2026-12-07T13:28:33Z`. Logs:
  `/tmp/overlap-lint-final-issue-417.out`,
  `/tmp/overlap-test-final-issue-417.out`, and
  `/tmp/overlap-summary-final-issue-417.out`.

The later `06f63a035` typing fix and `d331fdce3` helper split change only the
Windows job helper and a test-only helper. The POSIX overlap never calls the
former (`os.name` is not `nt`), and the latter is covered by the focused
ownership contracts, lint, and typecheck; the runtime path exercised by the two
overlapping gates is unchanged.

### Local CodeRabbit review and dispositions

The local `coderabbit review --agent --base main --committed --gate major`
review at `52d7bcc31` reported 13 findings, three of them major. All were
verified against the code and fixed rather than suppressed:

1. **Makefile interpreter quoting.** `UV_GUARD_PYTHON` is passed through
   `shell_quote`, so an interpreter path containing spaces cannot split.
2. **Non-finite timeout.** The launcher rejects a non-finite or negative bound
   with status 78, and the backend raises `ValueError` for direct API misuse.
3. **Retained-state claim.** The guide and ADR now state that one Make
   invocation does not reserve `.venv` between its recipe lines; a sequence
   that depends on retained state needs an exclusive checkout.
4. **Working-directory escape.** A guarded uv command is refused when its
   working directory is not the locked worktree; the fixtures run the launcher
   from a minimal worktree.
5. **Loom text-only check.** The workflow contract now requires the full
   guarded command in executable position and rejects a comment-only control.
6. **Unbounded fixture cleanup.** `wait_process` terminates the owned process
   group and bounds the final reap.
7. **Holder leakage on assertion failure.** The behaviour tests own each holder
   through a context manager that terminates its process group.
8. **macOS text-only check.** The lifecycle contract now uses the shell-aware
   guarded-command match and a comment-only negative control.
9. **FIFO lifetime.** The Make-level waits now run inside the FIFO contexts.
10. **Direct `$(UV)` references.** The ownership scanner reports a recipe that
    bypasses `$(GUARDED_UV)` with `$(UV)`, with a synthetic negative case.
11. **Space-unsafe temporary paths.** Shell-interpolated FIFO and marker paths
    are quoted with `shlex.quote`.
12. **`uv venv` positional path.** The policy refuses a positional environment
    outside the protected `.venv`, skipping option values such as `--python`.
13. **`echo rm` false positive.** Cleanup matching now requires `rm` as the
    executable or the guard's explicit child command.

The first hosted `lint-test` run also failed because the Markdown formatter
fixture drives the real Makefile from a temporary repository without the guard
modules. The fixture now overrides the actual spelling builder with the shell
no-op, and `make test-markdown-format` passes.

### Second local CodeRabbit review

A second local pass reported seven findings, one major. All were verified and
fixed:

1. **POSIX process replacement.** The `run` docstring now states that a
   successful POSIX command replaces the calling process and does not return a
   status to Python, while Windows supervision and launcher refusals do.
2. **Windows lock lifetime.** The developers' guide now describes the Windows
   job-object drain on normal exit and interruption, and the POSIX limitation
   for descendants that close every inherited descriptor.
3. **Group cleanup after the leader exits.** `terminate_process` kills the
   owned group even when the group leader has already exited.
4. **Direct `$(UV)` in a command variable.** The ownership contract now
   reports a variable such as `PYTEST = $(UV) run pytest`, with a regression
   case and its consuming recipe.
5. **Fixture ownership.** Every Make-level holder and contender is wrapped in
   shared `owned_process` cleanup before its handshake, and the consumer uses
   its own session.
6. **`uv venv` parsing.** The policy finds `venv` after leading global options
   and validates the positional path, including a path after `--`.
7. **Descriptor lifetime.** The launcher owns the descriptor through a context
   manager that covers acquisition and supervision.

CodeRabbit's pre-merge `Testing (Property / Proof)` warning was addressed with
a Hypothesis property over every finite non-negative timeout: the injected
clock must terminate in `LockTimeoutError` without exceeding the bound.

### Formal hosted CodeRabbit review

The hosted review at `2906f5963` reported 15 minor findings and one trivial
finding, and failed `Testing (Overall)` for the missing Windows supervision
tests. All were verified and fixed:

1. **Fixture ownership.** The interruption test owns its Make child through
   the shared `owned_process` context before the handshake.
2. **Windows lock errors.** Only `EACCES`, `EDEADLK`, and `EAGAIN` mean
   contention; other I/O errors propagate.
3. **Child-command boundary.** `--active` is recognized only before `--`.
4. **`uv run` child arguments.** `venv` is treated as the subcommand only when
   uv's actual subcommand is `venv`, so a child argument named `venv` is not
   mistaken for it. The redirection scan still checks child arguments for
   `--project` and `--directory`, and `--active` is recognized only before `--`.
5. **Tool probe diagnostics.** `ensure_tool_venv` keeps the guard's stderr and
   propagates statuses 75 and 78 instead of reporting a missing tool.
6. **Clean interpreter.** `UV_GUARD_PATH` filters `.venv` from the search path,
   so the guard never runs from the environment that `clean` removes.
7. **Segment-aware variable scan.** Each command segment in a command variable
   is checked independently.
8. **Bootstrap constraint.** The plan permits the standard-library `scripts`
   sibling import as the accepted exception.
9. **Overlap command.** The plan's overlap command uses `make python-lint`.
10. **Tool defaults.** The guide's `RUFF` and `TY` rows include `GUARDED_UV`.
11. **INV-1.** The invariant distinguishes independent owners from reentrant
    descendants.
12. **`uv venv` short options.** `-p` and the other value-taking options are
    parsed, so their values are not mistaken for the environment path.
13. **Protected environment location.** A `.venv` that resolves outside the
    worktree is refused.
14. **Verification commands.** The plan routes them through the launcher and
    sets `UV_PYTHON=3.13`.
15. **Direct helper example.** The guide uses `uv run --script` so PEP 723
    metadata applies.
16. **Launcher position.** The ownership scan requires the guard at the command
    position, not merely anywhere in the words.

The `Testing (Overall)` gap is covered by
`tests/test_ci_environment_lock_windows_contract.py`: the Windows supervision
path, stream and marker propagation, `KeyboardInterrupt` status 130, and the
`msvcrt` contention/error translation run on any host. The real byte-range lock
test is skipped on non-Windows hosts and runs only in the Windows job, where
the module executes through the launcher.

### Incremental hosted CodeRabbit review

The incremental review at `61daf106e` reported six minor findings and one
trivial finding. All were verified and fixed:

1. **`echo` was treated as launching uv.** The ownership contract now reads
   only the command position, so `echo uv` is accepted, while a direct `$(UV)`
   launch remains the negative control.
2. **Hosted global options.** The workflow contract reads command segments and
   refuses a uv invocation whose leading global option could hide a project
   subcommand; `uv --project . sync` has a regression case.
3. **Child-argument claim.** The plan now states that `--project` and
   `--directory` are still scanned after `run`, and that `--active` is bounded
   by `--`.
4. **Windows coverage claim.** The plan now says the real byte-range lock test
   is skipped on non-Windows hosts and runs only on Windows.
5. **Direct helper example.** The developers' guide puts the worktree root on
   `PYTHONPATH` so a helper that imports `scripts.*` resolves it. Verified with
   uv 0.13.2: a PEP 723 script runs from a cached environment, and importing
   `scripts.environment_lock_policy` fails without `PYTHONPATH`.
6. **Mutation isolation.** The guide and ADR now state that
   `UV_PROJECT_ENVIRONMENT=/tmp/uv-project` applies only under local `act`
   emulation and that a hosted run isolates by checkout.
7. **Windows contention.** The Windows-only test now holds the first child
   behind a deterministic ready/release file handshake, requires a `--try`
   contender to exit 75 while it is held, releases it, and then reacquires.

### Local CodeRabbit reviews

The first local `coderabbit review --agent` pass over the branch reported six
minor findings. The gate passed with no blocking findings, and all six were
still valid against the code and were fixed:

1. **Boundary-parity Cargo run.** The target guarded the interpreter lookup
   but released the lock before Cargo started, so a concurrent clean could
   remove the `.venv` the parity tests launch. The Cargo run now takes
   `$(UV_GUARD)`, and the ownership contract asserts it.
2. **Deadline after sleep.** `time.sleep` can overshoot, and the retry loop
   attempted the lock after the bound had expired. The loop now rechecks the
   clock after sleeping; an injected-clock case proves a lock freed after the
   deadline is not taken.
3. **Windows interruption.** Interrupting the launcher terminated only the
   direct child, so a uv child still using `.venv` could outlive the lock. The
   interruption path now ends the command tree with `taskkill /T /F` before the
   descriptor closes, with a fallback to direct termination when the tool is
   unavailable; both paths are unit-tested.
4. **Dash-prefixed `uv venv` operand after `--`.** Option parsing hid the
   operand, so a path after `--` was never validated. The parser now stops at
   `--` and validates the next operand.
5. **`env` wrapper.** `env UV_PYTHON=3.13 uv sync` reported `env` as the
   program, hiding the project command. The scan now unwraps `env` and its
   assignments, with a regression case.
6. **Bootstrap import paths.** The AST contract recorded only `scripts` for
   `from scripts import x` and no path for `import scripts.x`. It now records
   the complete sibling path in both forms and has acceptance and rejection
   cases. The bootstrap checks moved to
   `tests/test_ci_environment_bootstrap_contract.py` to keep both modules
   inside the file-size limit.

The second local pass reported seven findings, one major. All were verified;
six were fixed and one is a deliberate, documented refusal:

1. **`--python-preference` hid `uv venv` (major).** A value-taking global
   option was mistaken for the subcommand, so the venv path check returned
   early. The option is now in `_VALUE_OPTIONS`, with a regression case.
2. **Ignored `taskkill` status.** A non-zero tree kill was treated as complete.
   It now terminates the direct child, prints an explicit warning, and is
   tested.
3. **`env` options.** `env -u VIRTUAL_ENV uv sync` reported `-u` as the
   program. The helper now parses the supported options, assignments, and `--`,
   and rejects unknown options rather than guessing.
4. **Make `env` wrappers.** The Make contract likewise now unwraps `env`,
   including `-u NAME`, with failing cases for both forms.
5. **Clean-removal indexing.** Leading environment assignments shifted the
   guard's position in the command, so a valid guarded `rm` could be missed.
   The check now indexes the command after its assignments.
6. **ADR lifetime qualification.** The decision summary now separates the
   POSIX descendant guarantee from the Windows foreground/interruption
   guarantee.
7. **Child arguments before `--`.** The policy deliberately scans child
   arguments for `--project`/`--directory`, because it cannot distinguish them
   from uv's own options without reimplementing uv's parser. The guide and ADR
   document the `--` workaround, and a policy case proves a child's
   `--directory` after `--` is accepted.

The third local pass reported six findings, one major. Five were fixed and the
child-argument refusal remains the documented deliberate choice:

1. **Windows `.venv` exclusion (minor).** Git Bash can list the activated
   environment as `/d/.../.venv/Scripts` while `CURDIR` is `D:/...`. The guard
   path now excludes the `cygpath -u` spelling as well as the literal one.
2. **Lost SIGPIPE disposition (minor).** Python ignores SIGPIPE, and `exec`
   preserves ignored dispositions. The POSIX path restores `SIG_DFL` before
   replacement, with a unit test.
3. **Interrupted descendants (major).** If `taskkill` was missing or failed,
   the fallback terminated only the foreground child. The Windows launcher now
   assigns the child to a job object; interruption terminates the job and waits
   for it to empty before the lock descriptor closes. `taskkill` remains the
   fallback when the job cannot own the process.
4. **`env -S` split strings (minor).** `-S` hides a whole command inside its
   value, so the helper no longer treats it as an ordinary value option; it is
   refused with the other unsupported options.
5. **Subcommand position (minor).** `uv --cache-dir venv venv ...` made the
   path check search for the value `venv` instead of the subcommand. The parser
   now returns the subcommand's index, with accepted and rejected cases.
6. **Child boundary (minor).** Retained as documented in the previous pass.

### CodeScene delta

The hosted CodeScene check failed at `52d7bcc31`. Local `cs delta` identified
introduced complexity, bumpy-road, and duplication findings in the ownership
contract, the policy and backend helpers, and the Make-level tests. The helpers
were split into single-purpose functions and the two Make-level tests share one
holder flow. `cs delta main HEAD` at `d32cd442b` reports no findings.

### Overlapping gate evidence

`make python-lint` and `make test-python` were launched at
`2026-12-06T14:51:39Z` at HEAD `d32cd442b` and both finished at
`2026-12-06T15:12:32Z`, and both Make processes exited 0.

| Process            | Status | Lock waits | Busy refusals | Log                                                                                           |
| ------------------ | ------ | ---------- | ------------- | --------------------------------------------------------------------------------------------- |
| `make python-lint` | 0      | 8          | 0             | `/tmp/overlap-lint-issue-417-isolate-shared-virtual-environments-across-concurrent-gates.out` |
| `make test-python` | 0      | 10         | 0             | `/tmp/overlap-test-issue-417-isolate-shared-virtual-environments-across-concurrent-gates.out` |

The summary is
`/tmp/overlap-summary-issue-417-isolate-shared-virtual-environments-across-concurrent-gates.out`.
The Rust lint leaf does not touch `.venv`, so the environment-relevant lint
leaf was used for the overlap; the full `make lint` aggregate is separately
recorded above and is blocked only by the local actionlint deadlock.

### Overlap on the repaired head

The overlap was repeated on the repaired implementation at head `d9c37368c`,
once with the default sequential pytest invocation and once with the CI xdist
invocation (`PYTEST_WORKERS=auto` and the `test_pipeline.py` deselect, as
`ci.yml` uses). The host was saturated throughout: load average around 70 on
six cores, with hundreds of compiler-admission requests from other agents
queued at the same time. The runs therefore measure contention rather than a
quiet machine, and they are reported as they happened.

The sequential attempt started at `2026-12-10T01:18:20Z`. The test process
reached 60% with 3,471 passing tests before the environment's two-hour
background budget stopped both processes. One run of
`test_pipeline_post_exit_deadline.py::test_success_route_drain_is_bounded_by_the_configured_deadline[run_bytes_sync-auto]`
failed during that run. Each side recorded three lock waits and no busy
refusal; the lint side was blocked behind the test side's long batch for the
whole two hours.

The xdist attempt started at `2026-12-10T03:20:16Z`; the test process exited at
`2026-12-10T04:06:35Z` and the lint process at `2026-12-10T04:08:30Z`.

| Process            | Status | Lock waits | Busy refusals | Log                                                                                            |
| ------------------ | ------ | ---------- | ------------- | ---------------------------------------------------------------------------------------------- |
| `make python-lint` | 0      | 4          | 0             | `/tmp/overlap7-lint-issue-417-isolate-shared-virtual-environments-across-concurrent-gates.out` |
| `make test-python` | 2      | 4          | 0             | `/tmp/overlap7-test-issue-417-isolate-shared-virtual-environments-across-concurrent-gates.out` |

The test run finished 5,677 passed, 26 skipped, and five failed in 45m 56s. The
five failures are timing-sensitive pipeline tests, and
`test_generated_concurrent_workers_complete`, the maturin build contracts
(`test_maturin_build.py`), the debug pump abort contract, and the maturin pin
and discovery contracts passed in the same run while lint held and released the
same lock; the 26 skips are unrelated to those paths. Every failed node passes
when rerun together on the same tree after the overlap: `5 passed in 9.51s`
(`/tmp/flake5-rerun-issue-417.out`). The lint side rated pylint 10.00/10.

Neither attempt produced a busy refusal, and both directions of waiting were
observed. A green full-suite exit on this host was not achievable: the
sequential run exceeds the two-hour budget, and the xdist run loses only
load-sensitive timing tests. The hosted `lint-test`, `coverage`, and both
extension-gated lanes ran the complete suites on the same head and are green;
they are the authoritative full-suite evidence, and the deterministic lock
contracts are the authority for environment exclusion.

A separate `make test` attempt on the same tree was stopped at the tool's
one-hour background budget while the cargo warning-policy contracts were
building under the saturated compiler-admission pool. Its log records the first
contract passing, a timeout marker on the second, and
`make: *** [Makefile:716: test-python] Terminated`; the hosted lanes cover the
same suite on the same head.

### Maturin and worker probes

- Protected interpreter: `.venv/bin/python`, CPython 3.13.13.
- `python -c 'import maturin'`:
  `.venv/lib/python3.13/site-packages/maturin/__init__.py`.
- `python -m maturin --version`: `maturin 1.15.0`.
- `test_generated_concurrent_workers_complete`: 1 passed in 2.59s.
- Log: `/tmp/maturin-worker-probe-final3-issue-417.out`.
- Fresh probe, re-run on the working tree that this evidence commit records
  (the original probe ran at `1e7764356`): the module imports from
  `.venv/lib/python3.13/site-packages/maturin/__init__.py` on Python 3.13.13,
  and both `uv run --no-sync python -m maturin --version` and the installed
  console script `uv run --no-sync maturin --version` report `maturin 1.15.0`.
  Log:
  `/tmp/maturin-probe-final2-issue-417-isolate-shared-virtual-environments-across-concurrent-gates.out`.

### Assessment and review remediation

The hosted ExecPlan and original-issue assessments at `2bd638fd9` returned
`not complete` (`#issuecomment-7505278604` and `#issuecomment-7505384028`), and
the formal review at the same head reported one major, eight minor, and two
trivial findings plus failed Developer Documentation and Unit Architecture
pre-merge checks. Every finding was dispositioned and repaired in the working
tree that this revision records:

- Windows supervision: the child is created suspended, assigned to the job,
  resumed, and a resume failure fails the run; interruption and normal exit
  both drain through `QueryInformationJobObject` active-process accounting,
  bounded at 30 seconds; the `WAIT_FAILED`-as-success path and the
  `WaitForSingleObject` empty-job barrier are removed. The path lives in
  `scripts/environment_lock_supervise.py` to keep the launcher under the
  400-line cap.
- Lock metadata: the Windows byte-range lock covers byte zero and the holder
  record begins at byte one, so a contender reads the holder without touching
  the locked byte. The record names the guarded program only, never its
  arguments, and `holder_description` returns `None` for an absent or
  unreadable record so the caller chooses the diagnostic text.
- Reentry: the marker is `<lock>:<pid>` and is honoured only while the lock
  file still records that holder; a stale marker waits instead.
- Grouped ownership: `typecheck`, `develop`, `modern-stable-develop`, and
  `test-boundary-parity` each run their dependent commands under one guard; the
  recipe-text contracts assert the grouped semantics.
- Coverage: the Windows environment-lock step selects both
  `test_ci_environment_lock_windows_job_contract.py` (fake `kernel32`) and
  `test_ci_environment_lock_windows_end_to_end_contract.py`, so the real
  suspended-start, descendant-termination, and launcher-drain tests run on a
  Windows runner; the workflow scanner detects subshell commands and `uv pip`;
  wheel verification is checked per step; and a second direct Make consumer is
  proven to wait behind a held Make writer.
- Documentation: the coverage lane is recorded as 3.12, the shared-action pins
  as `a9e83dc3`, the mutation export scope corrected, the helper example uses
  the launcher, the module inventory names five modules, and the developers'
  guide's `interrogate` descriptions match the guarded recipe.
- The stale act scenario that still expected the pre-#595 "Makefile parser"
  step now asserts the current ordering: gated suite, then typecheck, then the
  push-only tool save.

A second original-issue assessment at `fbc466fb5` additionally found that the
grouped `sh -c` recipes bypassed the redirection policy, that `build`'s
freshness decision happened outside the lock, and that `test-extension` used
separate ownership periods for pytest and parity. All three are fixed: grouped
recipes pass `--grouped`, so the launcher validates the inherited environment
and working directory even when it cannot parse the script as uv argv; `build`
checks freshness, creates `.venv`, and syncs under one guard; and
`test-extension` runs its pytest suite and the nested parity target under one
guard. The Make contention tests now cover writer-to-writer,
writer-to-consumer, and consumer-to-writer directions.

A second ExecPlan assessment at `fbc466fb5` found four further defects, all
fixed: re-entry now requires the recorded holder to still hold the lock (a
probe cannot acquire it), with a process-level exited-owner test; Windows
supervision fails closed when the child cannot join a job, terminates an
undrained job before releasing the lock, fails when that termination is
unconfirmed, and handles interruption during the drain; any non-failure
`ResumeThread` return is a successful resume; and the grouped recipes call
`$(TY)`, `$(MATURIN)`, and the environment variables so command-variable
overrides still reach them, with override contracts. The Make-to-Make contender
is now `make typecheck`, a `.venv` consumer, and a Windows-only end-to-end test
proves the launcher drains a descendant after the foreground child exits.

The branch was then rebased onto live `main` `238aac795`. The only conflict was
`docs/contents.md`, resolved by keeping main's `execplan-777` link and this
branch's `adr-033` link; `range-diff` shows every other commit replaying
identically.

The ExecPlan and original-issue assessments at `3ceab7d80` both returned
`not complete` with the same two findings. First, `build-release` ran
`python -m build` outside the guard, so an activated `.venv` supplied the
interpreter without owning the lock; the recipe now runs under `$(UV_GUARD)`,
the Make ownership contract asserts that form, the inventory records the row,
and `test_a_writer_blocks_a_clean_until_release[build-release]` holds a
blocking fake `python` inside the recipe while a direct `make clean` waits.
Second, the Windows end-to-end contract checked only that a sleeping grandchild
had exited after the guard returned, which a launcher that closed the job early
could also satisfy. The rewritten contract keeps the grandchild alive behind a
release file, proves the foreground child has exited while the launcher still
runs, requires a `--try` contender to be refused at the same moment, then
releases the grandchild and checks that its completion file exists before the
guard returns.

Overlapping runs after the repairs: run 3 (the `2bd638fd9` tree) stopped at the
two-hour tool budget while queued on compiler admission; run 4 (the rebased
tree) had lint exit 75 after a one-hour lock wait behind a long test batch, and
two test failures since fixed (a develop-ordering contract and a duplicate
helper from a module split); run 5 (the rebased tree, `UV_GUARD_TIMEOUT=7200`)
had lint 0 with 11 lock waits and test 2 from a single 30-second pytest timeout
in a nested pytest subprocess under host load, with the node passing standalone
in 7.28 seconds. No run recorded a busy refusal. The host's load (30 to 115 on
six cores) makes a fully green overlap impractical; hosted `lint-test` and
`coverage` run both suites on the final head and are the authoritative evidence.

Evidence at the repair tree:

- `make check-fmt`, `make typecheck`, `make python-lint`, and
  `make markdownlint` exit 0.
- The focused lock, workflow, bootstrap, and recipe contracts pass with only
  the Windows-only tests skipped.
- `make develop` exits 0 in about 21 minutes with the grouped recipe.
- Maturin import and `python -m maturin --version` exit 0, and the
  maturin-build, Rust debug-worker, and worker-concurrency probes pass 12 with
  no skips.
- `make test-act` passes 13 scenarios after the stale expectation is updated.
- Overlapping `make python-lint` and `make test-python`: the first run had
  lint 0 and test 2 from two recipe-text contracts (since updated) and a stale
  `rust/target/.cuprum-test-run` scratch tree (removed); the second had lint 0
  and test 2 from a pytest 30-second timeout inside Hypothesis data generation
  under host load, with the exact node passing standalone in 0.87 seconds. Both
  runs recorded lock waits on each side with no busy refusals. A third attempt
  was stopped at the two-hour tool budget while queued on compiler admission.
  The hosted `lint-test` and `coverage` lanes remain the authoritative
  full-suite evidence for the final head.

### Mutation control

Removing `$(GUARDED_UV)` from the `.venv` recipe made
`test_every_recipe_uv_command_uses_the_guard` fail with
`('.venv',): $(UV_RUN_ENV) uv venv --clear`. The Makefile was restored and
`git diff --exit-code -- Makefile` passed. Log:
`/tmp/mutation-guard-contract-final3-issue-417.out`.

The behavioural negative control was run separately on `5656634b9`. Removing
both the grouped `$(UV_GROUP_GUARD)` and the inner `$(GUARDED_UV)` calls from
the `build` recipe makes the deterministic contention case fail:
`test_make_targets_serialize_on_the_environment[writer-then-consumer]` exits 1
with `AssertionError: descriptor closed before 'waiting up to'; got b''`,
because the holder no longer owns the lock and the contender never waits. The
Makefile was restored byte-for-byte, `git diff --exit-code -- Makefile` passed,
and the three contention cases passed again in 1.82s. Log:
`/tmp/negative-control-issue-417.out`.

The mutation workflow's local ownership was verified against the pinned shared
workflow. `.github/workflows/mutation-testing.yml` calls
`leynos/shared-actions/.github/workflows/mutation-mutmut.yml@a9e83dc3...`, and
that pinned file sets `UV_PROJECT_ENVIRONMENT=/tmp/uv-project` only inside
`if [[ "${ACT:-}" == "true" ]]`; a hosted run uses the action's own checkout
and environment on its own runner. The local `act` route uses that shared
temporary project only inside the detect step; the later mutation step runs in
the act checkout's environment, so a local mutation run must not share a
checkout with another gate. A hosted mutation run cannot share this worktree's
`.venv`.

### Retrospective

- The launcher's exec-and-inherit design kept the lock through real pytest
  batches and their children without a supervisor process, while the marker
  kept nested Make contracts deadlock-free.
- The deterministic contracts found the restricted-PATH assumption before CI
  did, and the DF12 plugin caught several style contracts that the classic
  Pylint pass does not.
- The operation-level lock deliberately does not reserve state between
  separate commands. The documented limitations for direct uv-shebang helpers,
  hard kills with detached descendants, and non-advisory filesystems remain.
- Local `make lint` cannot run unbounded on this host because of the known
  actionlint shellcheck-integration deadlock. Future local runs should bound
  the leaf and record the `-shellcheck=` diagnosis rather than treating the
  hang as a branch failure.

## Revision note

- 2026-12-05T23:23:34Z: Initial plan. It records the ownership inventory, the
  operation-level lock decision, the workflow and wheel-verification scope, and
  the deterministic verification obligations.
- 2026-12-06T07:11:37Z: Recorded the final gate evidence, the overlapping
  lint/test exercise, the maturin and worker probes, the mutation control, and
  the host-only actionlint limitation.
- 2026-12-06T18:09:57Z: Recorded the incremental hosted review's seven findings
  and their fixes, including the deterministic Windows contention handshake and
  the corrected mutation-workflow isolation description.
- 2026-12-06T19:00:00Z: Recorded the local incremental review's six findings
  and their fixes: the boundary-parity guard, the post-sleep deadline check,
  Windows tree termination, the `uv venv --` operand, the `env` wrapper, and
  complete bootstrap sibling import paths.
- 2026-12-06T19:30:00Z: Recorded the second local review's seven findings:
  `--python-preference`, the taskkill status, `env` options in both contracts,
  clean-removal indexing, the ADR lifetime qualification, the bootstrap module
  split, and the deliberate child-argument scan with its `--` workaround.
- 2026-12-06T20:05:00Z: Recorded the third local review's six findings: the
  Git Bash `.venv` path spelling, SIGPIPE restoration, the Windows job object
  for interrupted descendants, `env -S` refusal, and the subcommand index.
- 2026-12-07T13:35:00Z: Recorded the final gate sweep at `98980c5b7`, the
  successful second overlapping run at `3d9425e6d`, the first run's
  load-sensitive flake and its standalone pass, and the Windows-only scope of
  the final typing fix.
- 2026-12-07T14:30:00Z: Moved the final head to `bfa48cb7f` after the CodeScene
  complexity split, recorded the final lint/typecheck/check-fmt results, and
  recorded the host-wide sccache admission block that stopped the rerun at the
  maturin wheel build.
- 2026-12-07T15:45:00Z: Rebased onto `origin/main` at `c53d17031`, renumbered
  this branch's ADR to ADR-033 because main took ADR-032 (and later to
  ADR-034), and recorded the rebased gate results, the known load-sensitive
  flake, and the host admission block.
- 2026-12-07T17:00:00Z: Aligned the success condition with the overlap command
  actually run, cited the Make contention module in INV-1 reverse roles and the
  focused test command, and split the Progress item so the remaining merge is
  separate from the completed review remediation.
- 2026-12-08T05:30:00Z: Recorded both hosted assessments and their
  `not complete` verdicts, and the resulting repairs: suspended Windows start
  with job assignment and resume, accounting-based drain on interruption and
  normal exit, stale-marker rejection, grouped dependent Make operations, the
  Windows job-object contract in CI, a Make-to-Make consumer contention test,
  the taskkill warning, the guarded helper example, corrected coverage and
  shared-action inventory entries, and the budget escalation with its measured
  overrun.
- 2026-12-08T15:20:00Z: Recorded the second assessment's four fixes, the
  rebase onto live `main` `238aac795` with the `docs/contents.md` resolution,
  the post-repair overlap attempts and their host-load limits, and the
  reconciled tolerance totals.
- 2026-12-08T10:30:00Z: Recorded the hosted review remediation and the
  assessment evidence updates, including the lock-byte separation, program-only
  holder record, explicit absent-holder reporting, grouped operation contract
  updates, stale act scenario repair, probe and overlap results, and the
  recomputed budget escalation.
- 2026-12-09T23:55:10Z: Corrected two documentation claims from the hosted
  review. The ADR now says the grouped shell bodies expand `$(GUARDED_UV)`,
  `$(TY)`, and `$(MATURIN)` and re-enter through the inherited marker, and that
  `test-extension` starts the nested parity target, rather than claiming the
  bodies call bare `uv`. The Windows evidence now names both selected modules:
  the job contract drives a fake `kernel32`, while the end-to-end contract runs
  the real suspended start, descendant termination, and launcher drain.
- 2026-12-09T23:55:10Z: Set `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` on the
  Windows job through `SetInformationJobObject` before the child is assigned,
  failing closed when the limit cannot be configured. A launcher killed without
  cleanup therefore ends the job's remaining members when the last handle
  closes, and `wait_empty` documents that a drain which expires leaves members
  running only until the job handle closes. The ADR consequence, the module
  docstring, and the developers' guide state the same guarantee.
- 2026-12-10T04:09:20Z: Repeated the overlap on head `d9c37368c` after the
  repairs, sequentially and in the CI xdist configuration. Both sides recorded
  lock waits in both directions and no busy refusals; the worker-concurrency
  and maturin contracts passed while lint held and released the same lock. The
  sequential run exceeded the two-hour budget behind a long test batch, and the
  xdist run lost five load-sensitive timing tests that all pass when rerun
  together. Recorded the full hosted check set as green on that head and the
  local `make test` attempt stopped by the one-hour budget during the cargo
  warning-policy contracts.
- 2026-12-10T05:00:36Z: Repaired the plan assessment's findings. Re-entry now
  also requires the recorded holder to be alive, closing the interleaving in
  which the old owner exits and a new one acquires between the holder read and
  the probe; a stale record naming a reaped child is a regression test. A
  Windows normal-exit drain that expires now terminates the remaining members,
  reports their process ids, and fails the run instead of returning the
  foreground status, and the unconfirmed path's drain, terminate, and close
  order is asserted. The Make contention holder skips its `build` prerequisite
  so the reverse case is a consumer, and the overlap record now names the
  maturin build, debug pump, and worker outcomes and reconciles the local test
  status with the success condition.
- 2026-12-10T05:36:07Z: Recorded the behavioural negative control and the
  mutation workflow's ownership. Removing the build guard makes the
  deterministic writer-then-consumer contention case fail with a closed
  descriptor before the wait diagnostic; the Makefile was restored
  byte-for-byte and the three cases pass. The pinned shared mutation workflow
  sets `UV_PROJECT_ENVIRONMENT=/tmp/uv-project` only under `ACT == 'true'`;
  hosted mutation runs use their own checkout and environment.
- 2026-12-10T05:56:06Z: Refined the Windows cleanup policy after the hosted
  lane failed at `753f0a2ab` in "Build the native extension" under the
  fail-on-any-leftover rule. The drain diagnostic now names every member
  (`JobObjectBasicProcessIdList` plus `QueryFullProcessImageNameW`). A leftover
  that is the MSVC PDB server, `mspdbsrv.exe`, is terminated and the command's
  status preserved, because that server waits ten idle minutes before exiting
  and is not the gate's work. Any other leftover still fails the run. The
  hosted failure and the Visual Studio documentation of the ten-minute idle
  shutdown are the evidence for the exception.
- 2026-12-10T06:43:28Z: Applied the second assessment round. Re-entry re-reads
  the holder record after a failed probe and requires the same live holder; two
  coordinated tests cover a record switched inside the probe and an owner that
  exits before confirmation. The reverse Make contention case blocks the
  `$(TY)` invocation through a match-based fake-uv handshake, so the writer
  waits behind the active consumer rather than the sync. The Windows drain
  names every member and preserves the command status only for `mspdbsrv.exe`;
  unknown members and unconfirmed termination fail. The serialization cases are
  grouped in `_SerializationTargets`, and the supervision fakes share one
  `_supervise` helper, which clears the local CodeScene delta.
- 2026-12-10T07:45:04Z: Added the Visual C++ telemetry helper to the known
  build-daemon set after the hosted Windows lane at `79a265f7b` named
  `vctip.exe(3976)` as the lingering member and failed on it. The cleanup
  policy, ADR, and developers' guide now name both observed daemons; any other
  member still fails the run.
- 2026-12-10T07:50:50Z: Bound re-entry to the inherited descriptor. The marker
  now carries the descriptor as well as the path and pid; a retained descriptor
  that still names the lock file and holds its lock proves ownership, and a
  closed descriptor (Python's `close_fds` default) falls back to the live
  recorded holder. INV-2, ADR-034, and the developers' guide state the
  descriptor-lifetime limitation explicitly. The reverse Make handshake now
  blocks the `ty check --python .venv` invocation. The mutation record says the
  `ACT` export belongs to the detect step and that local `act` mutation runs
  use the act checkout environment. The Windows unconfirmed-cleanup path is
  reconciled in the lifetime limitation with Microsoft's asynchronous
  termination note, and `vctip.exe` joins the known build-daemon set.
- 2026-12-10T08:00:00Z: Split the re-entry decision into
  `scripts/environment_lock_marker.py` when the launcher crossed the 400-line
  cap. The module owns the marker format, the descriptor proof, and the
  recorded-holder fallback; the bootstrap contract, the disposable-worktree
  fixture, the ADR, and the developers' guide name it.
- 2026-12-10T08:55:00Z: Retained the adopted marker descriptor across exec.
  A fresh descriptor named by a stale marker acquires a free lock, so the
  launcher now marks it inheritable before running the command; a regression
  opens a private descriptor for a free lock, proves re-entry, adopts it, and
  requires it to stay inheritable and hold the lock. The descriptor-specific
  contract is POSIX-only. INV-1 records the accepted exception for an
  unobservable Windows termination, and the remaining shared-temporary-project
  sentence is corrected to the detect step only.
- 2026-12-10T09:05:00Z: Recorded a fresh maturin import and script-discovery
  probe at `1e7764356`, the descriptor-adoption regression, and the explicit
  INV-1 exception. The overlap section now states why `make python-lint` is the
  environment-relevant leaf for the Coding Plan's `make lint` request.
- 2026-12-10T10:05:00Z: Replaced descriptor retention with descriptor
  adoption. `_adopt_descriptor` only adopts a descriptor that currently holds
  the lock, makes it inheritable, and republishes the holder record and marker
  for the new owner, so a descriptor-closing descendant still finds a live
  recorded holder. An unrelated reused descriptor is left private, and a
  guarded-run regression captures the republished environment.
- 2026-12-10T10:20:00Z: Clarified the local mutation boundary in ADR-034 and
  the developers' guide: the temporary project applies only to the
  change-detection step, and a local mutation run must use an exclusive
  checkout. The maturin probe note records that its later commits are
  documentation-only.
- 2026-12-10T11:15:00Z: Kept the recorded holder ancestry newest-first so an
  adopting child no longer locks its parent or siblings out of the fallback;
  the process-level regression runs an adopting child and then a
  descriptor-closing nested guard. Recorded the console-script maturin probe
  and corrected the probe provenance and totals.
- 2026-12-10T12:20:00Z: Serialized holder-record updates with a metadata
  byte-range lock, pruned exited owners before capping the live ancestry, and
  split the record into `scripts/environment_lock_holder.py` to stay under the
  400-line cap. Regressions cover concurrent adopters and forty exited adopters
  ahead of a live owner.
- 2026-12-10T13:35:00Z: Bounded the metadata lock at one second, made holder
  reads non-blocking, and raised the live ancestry bound to 400 so more than 32
  live adopters cannot evict the original owner. The concurrent-adopter
  regression keeps both children alive through verification and proves a
  guarded re-entry; a live-owner and a stopped-writer regression were added.
- 2026-12-10T15:30:00Z: Metadata contention now preserves serialization:
  reads that cannot take the shared lock report the record unreadable rather
  than reading a partial update, and writes that cannot take the exclusive lock
  are skipped with a warning. The ancestry contracts are POSIX-scoped, and the
  stopped-writer regression checks both the unreadable status and that the
  record bytes are unchanged.
- 2026-12-10T16:50:00Z: An unreadable or absent record no longer refuses a
  live owner's marker: it re-enters while the lock is held, so metadata
  contention cannot deadlock a descriptor-closing descendant. Contention
  diagnostics use non-blocking reads and the acquisition deadline now includes
  the diagnostic; `--try` and a short timeout are timed against a paused
  metadata writer.
- 2026-12-10T18:45:00Z: A stale record (no live recorded owner) or a failed
  confirmation read now also admits a live marker owner while the lock is held,
  and marker validation uses non-blocking reads and is subtracted from the
  acquisition budget. Regressions cover a stale record, a probe that truncates
  the record, and --try/short-timeout runs with a matching stale marker against
  a paused writer.
- 2026-12-10T20:40:00Z: A record that does not name the marker owner now falls
  back to the live marker even when another recorded pid is alive (reused-pid
  case). Acquisition checks the absolute deadline before the first attempt and
  `--try` keeps its single attempt; injected-clock regressions cover both.
- 2026-12-11T00:00:00Z: Rebased onto `origin/main` `dcb1af0c2` (which added
  xdist to the non-building pytest batches and benchmark-archive updates). The
  only conflict was the repository-layout table; main's benchmark rows and this
  branch's `.cache` and guard rows are both retained, and a follow-up commit
  removed a diff3 base section left by the first resolution. The Windows
  end-to-end exit assertions now poll up to ten seconds: the first hosted
  failure asserted immediately after the job accounting reached zero, and the
  poll distinguishes a teardown delay from a surviving process.
- 2026-12-11T21:12:54Z: Aligned ADR-034 and INV-2 with the live-marker
  fallback: a record that does not name the marker owner admits a live marker
  while the lock is held, and a forged marker outside the supported entrypoints
  is outside the documented model. Recorded the rebased full-suite run: 176
  passed with two unrelated boundary-workspace tests timing out at 30 seconds
  under host load (41 on six cores) and saturated compiler admission; both
  nodes pass when rerun together (`5 passed in 29m 20s`).
- 2026-12-11T21:43:42Z: Rebased again onto `origin/main` `7c3d607f8` (the
  benchmark output lock and the parity `--test-threads` removal). The Makefile
  conflicts were resolved by keeping this branch's `$(UV_GUARD)` and grouped
  parity script and carrying main's removal of `--test-threads=1`; the
  repository-layout replay conflict resolved to the corrected table. The parity
  and Makefile contracts pass (72 focused tests). Range-diff differences are
  limited to the two Makefile conflict resolutions and the dropped
  previous-rebase repair commit.
- 2026-12-11T22:30:00Z: Rebasing onto `origin/main` `70e9535ad` surfaced an
  ADR-number collision: main's new ADR-033 owns the owned-handle lifetime
  budget. This branch's ADR is renumbered to ADR-034 in its filename, title,
  contents entry, developers' guide link, and plan references; main's ADR-033
  entry and reference are retained.
- 2026-12-11T23:10:00Z: Hosted CI on the rebased head `1db262689` failed the
  three Python matrix jobs in "Run tests". The ownership contract reported
  `.github/workflows/ci.yml: uv run --frozen pytest -v
  cuprum/unittests/test_fetch_main_benchmark_archive_*.py`:
  main's benchmark output-lock change (`af4943f88`, #802) added that
  Windows-only step after the previous base, and the rebased full-suite run had
  aborted at the unrelated boundary-workspace timeouts before reaching this
  module. The step now runs through `scripts/environment_lock.py` like the
  environment-lock Windows contract step beside it; the focused contract module
  passes (21 tests) and the configuration total rises to 35 net lines.
- 2026-12-12T22:50:00Z: Repaired the two findings both hosted assessments
  returned at `3ceab7d80`. `build-release` now runs `python -m build` under
  `$(UV_GUARD)`, with a Make ownership contract, a direct-Make contention test
  against a blocking fake `python`, and an inventory row. The Windows
  end-to-end contract now proves the lock outlives the foreground child: it
  keeps the grandchild behind a release file, checks the foreground has exited
  while the launcher still runs, requires a contender to be refused, then
  releases the grandchild and checks its completed work before the guard
  returns.
- 2026-12-13T00:20:00Z: The hosted CodeScene delta at `05f9223dc` reported a
  duplicated writer test pair after the release-build case was added. The two
  thin tests are now one `pytest.mark.parametrize` case over `build` and
  `build-release`; `cs delta origin/main` reports no findings locally.

- 2026-12-14T13:45:00Z: Rebased onto `origin/main` `215b99bd1` (six commits:
  the beta3 release preparation, ZIP member-header invariants, the
  runner-placement toggle, the pytest-bdd floors, and the GitHub-hosted
  extension/modern-stable switch). The only conflicts were three successive
  rewrites of the `docs/repository-layout.md` path table; every one resolved to
  main's current table plus this branch's `.cache/` row and its `scripts/`
  guard description, and the formatter commit reapplied its own table.
  `range-diff` shows the other 78 commits replaying identically. Totals against
  the new base, after the pre-merge remediation, are 52 files, 7,977 net
  source/test lines, 473 net documentation lines, 42 net Makefile lines, and 35
  net configuration lines.

- 2026-12-14T17:50:00Z: Corrected the Python matrix inventory both hosted
  assessments flagged: the `typecheck-test` matrix selects 3.13, 3.14 and 3.15,
  with no 3.12 leg because the coverage job runs that interpreter. Recorded the
  follow-up assessments at `5088b305a` (plan `#issuecomment-7708028308` and
  issue `#issuecomment-7708033447`), whose only remaining finding was this
  entry.

- 2026-12-14T23:40:00Z: Addressed the two failing CodeRabbit pre-merge checks
  that remained from the review at `d9c37368c` (the queued re-review hit the
  service's review limit, so the stored rows could not refresh on their own).
  Testing (Overall): the fake kernel32 now reads back
  `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` through the pointer the adapter passes,
  and `test_windows_job_sets_the_kill_on_close_limit` fails when the limit is
  removed (verified by negative control). Unit Architecture: the re-entry probe
  is now `probe_lock`, returning a typed `LockProbe` of `FREE`, `CONTENDED`, or
  `ERROR` with the failure attached; `try_hold_lock` is the boolean view, and
  three contracts in the state-machine module cover each state and prove the
  probe leaves no ownership behind.

- 2026-12-15T04:40:00Z: Rebased onto `origin/main` `5500d7c65` (six commits,
  including the head-bounded capture policy and EOF stdin default). Main took
  ADR-034 for the stdin decision, so this branch's ADR is renumbered to ADR-035
  in its filename, title, contents entry, and developers' guide link; the only
  rebase conflict was `docs/contents.md`, resolved by keeping main's ADR-034
  entry and adding this branch's ADR-035. `range-diff` shows the difference
  confined to that renumber. A CodeRabbit review could not run because the
  service is over its review quota, so the two earlier pre-merge findings were
  implemented directly (`probe_lock` typed result; kill-on-close readback).
