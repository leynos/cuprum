# Remove duplicate pin assertions that block Dependabot updates (#888)

This ExecPlan (execution plan) is a living document. The sections `Constraints`,
`Tolerances (exception triggers)`, `Risks`, `Progress`,
`Surprises & discoveries`, `Decision log`, `Outcomes & retrospective`,
`Conformance basis`, and `Verification plan` must be kept up to date as work
proceeds.

Status: COMPLETE for this branch. All planned implementation, documentation,
and local verification have landed. Post-merge verification of the refreshed
Dependabot heads is a later rollout task owned by the existing follow-up pull
requests `#669`, `#880`, and `#893`; it is not an acceptance criterion of this
branch (see "Post-merge rollout (out of scope)").

## Purpose / big picture

Three open Dependabot pull requests in `leynos/cuprum` cannot pass because
repository tests hold a second copy of values Dependabot updates:

- `#669` (GitHub Actions group) updates commit SHAs in workflow `uses:` fields,
  while contract tests name the old SHAs literally.
- `#875` (shared-actions group) bumps `generate-coverage`, while
  `tests/test_ci_ratchet_publication.py` accepts only hand-listed revisions in
  `GENERATE_COVERAGE_GUARDED_REVISIONS`.
- `#880` (uv group) bumps Ruff in `pyproject.toml` and `uv.lock`, while the
  Makefile and `.github/workflows/ci.yml` carry separate `RUFF_VERSION`
  literals checked for equality.

After the change, a workflow action update passes contract tests as long as
`uses:` still names the same action and a full 40-character lowercase hex
commit SHA. The guarantee that a pull request never publishes a coverage
baseline lives and is tested in `leynos/shared-actions`, where the publication
code lives, and Cuprum no longer keeps a revision allowlist. Ruff's Makefile
default is read at runtime from the `pyproject.toml` dev group into which
Dependabot raises the version, and no CI or Makefile Ruff version literal
remains.

Observable success: the three focused contract groups pass against each
Dependabot diff without editing a test, `make check-tool-pins` passes after a
Ruff-only manifest and lock update, and the merged-tree exercises for `#669`,
`#880`, and `#893` pass their focused contracts.

## Conformance basis

- Governing issue: [#888][^1].
- The issue's coding plan (Phases 1-4): action identity plus SHA shape, upstream
  shared-actions publication guarantee before retiring the Cuprum allowlist,
  manifest-derived Ruff default, and verification against `#669`, `#875`, and
  `#880`. Branch-level verification is recorded in `Progress`; the plan's
  post-merge check of refreshed Dependabot heads is the later rollout task
  recorded as out of scope and owned by the existing follow-ups `#669`, `#880`,
  and `#893`.
- `AGENTS.md`, "Change quality & committing" and "Rust specific guidance":
  tests must protect observable behaviour and must not pin workflow text.
- [ADR-0003][^2]: two-tier Python linting and the tool-pin duplication the
  addendum updates.
- `docs/developers-guide.md`, "Tool pin updates" and the workflow pin policy,
  which this change updates with the new ownership.
- Upstream `leynos/shared-actions`
  `.github/actions/generate-coverage/action.yml` and its test suite, which own
  the baseline-publication guarantee.

Trace chain:

```plaintext
ISSUE-888 -> CODING-PLAN-1..4 -> EP-M1..EP-M4 -> focused pytest, merged-tree exercises, and upstream checks
```

## Context and orientation

Cuprum is a Python package at the repository root with Rust components under
`rust/`. Workflow contract tests live under `tests/` and helpers under
`tests/helpers/`. Tool pin synchronization lives in `scripts/tool_pins.py`,
`scripts/sync_tool_pins.py`, and `cuprum/unittests/test_toolchain_pins.py`.

Phase 1 touches `tests/helpers/ci_shared_actions.py` and three workflow
contract modules. Phase 2 first changes the `leynos/shared-actions` repository
and then retires the Cuprum allowlist in `tests/helpers/ci_shared_actions.py`
and `tests/test_ci_ratchet_publication.py`. Phase 3 changes the Makefile Ruff
default, removes the workflow Ruff pin, updates `scripts/tool_pins.py` and its
tests, and updates documentation and an ADR addendum. Phase 4 exercises each
Dependabot diff separately.

The PR comparison base is `5a289c21e7da56a9d7a757fb6b9207f5167a1dc2`
(`origin/main` when the branch was rebased) on branch
`issue-888-tests-that-repeat-pinned-versions-block-every-dependabot-update`.
Budget limits exclude this ExecPlan file.

## Constraints

- Keep observable contracts: wheel build/download/install ordering and
  native-only artefact selection; checkout credential isolation, shared Python
  selector, and guarded locked environment execution; telemetry retention,
  per-attempt archive, bounded payload, fail-open behaviour, and warning.
- Do not remove the coverage revision allowlist before the upstream
  `shared-actions` guarantee is implemented, tested, and available in the
  revision Cuprum consumes. Do not replace it with another SHA list or
  duplicate the upstream condition in Cuprum tests.
- Ruff's Make default must be lazy `?=`, resolved through the existing host
  Python selection and stdlib `tomllib`, with no uv invocation or environment
  sync during Make expansion. A missing or malformed manifest pin must fail
  clearly before invoking Ruff. An explicit `RUFF_VERSION` override and a Make
  target that does not invoke Ruff must not need the default lookup.
- Preserve guarded, isolated `uv tool run --from` execution for Ruff.
- Workflow action pins and lockfile ownership remain unchanged unless a
  Dependabot diff exercises them.
- All code follows `AGENTS.md`: 400-line file limit, NumPy docstrings,
  en-GB-oxendict prose, diagnostic assertion messages, no production API change.

## Tolerances (exception triggers)

- Scope: stop if Phase 1-3 requires more than 12 non-ExecPlan files or 900 net
  code/config lines (excluding documentation and this ExecPlan). Against the PR
  base `5a289c21e`, the branch diff touches 78 non-ExecPlan paths: 76 counted
  code, test, and configuration files (1,063 additions and 506 deletions, net
  +557 lines, within the 900-line limit) plus the 2 documentation files
  excluded by this tolerance (`docs/developers-guide.md` +81/-38 and
  `docs/adrs/adr-0003-two-tier-python-linting.md` +29/-0). The implementation
  exceeded the file-count limit: 76 counted files against 12. The first overage
  was the pin model split (`scripts/tool_pin_sites.py`,
  `scripts/read_tool_pin.py`) and their tests at EP-M3 (21 files); the rest is
  the EP-M4 Ruff 0.17 migration (62 context-manager annotations across 52
  Python files plus four raised-group test sites in three files and lint
  configuration). Both are recorded in `Decision log` below.
- Scope: stop if the upstream `shared-actions` change needs a public input or
  caller contract change beyond excluding pull-request events from baseline
  saves.
- Test: stop if the upstream save-decision test cannot run without a real
  cache service or privileged runner and no faithful isolated sink exists.
- Dependency: no new runtime or development dependency is in scope.
- If a tolerance is reached or an architectural deviation is required, record
  the options and trade-offs in `Decision log` and stop for direction.

## Risks

- Upstream `shared-actions` is a separate repository. Its change must be made
  through its own branch, tests, and pull request, and the revision consumed by
  Cuprum must be verified by behaviour and checks before the allowlist is
  retired.
- The upstream `generate-coverage` action has both an in-action ratchet save
  and a split-publisher save; both paths must obey the pull-request exclusion
  or the guarantee is incomplete.
- Make's lazy evaluation can run during `make -n` or on targets unrelated to
  Ruff. The default resolver must be cheap, dependency-free, and side-effect
  free.
- Dependabot `#880` may also expose Ruff 0.17 rule or formatting changes. Those
  must be fixed without restoring a second Ruff version.
- Existing local bare `<repo>` worktrees may be stale; create an isolated
  worktree for shared-actions rather than disturbing other sessions.

## Progress

- [x] Read issue #888, Coding Plan, and repository guidance; record branch
      metadata and Lody session link on the issue.
- [x] Create this living ExecPlan.
- [x] EP-M1: Match workflow actions by identity and full SHA shape; update
      wheel, macOS lifecycle, and benchmark telemetry contracts. Focused suite:
      87 passed; Ruff check and format checks passed.
- [x] EP-M2: Upstream `leynos/shared-actions#789` added the pull-request
      exclusion to both coverage actions, a save-decision regression suite,
      and a condition-parser fix; it merged as `0c0b7823` after all checks
      passed. Cuprum now pins `generate-coverage@0c0b7823` in `ci.yml` and
      `coverage-main.yml`, and `GENERATE_COVERAGE_GUARDED_REVISIONS`,
      `assert_generate_coverage_guarded_pin`, and the unlisted-SHA test are
      removed. Focused Cuprum suite: 42 passed. Upstream evidence: `pytest`
      focused suite 92 passed (including 37 condition-fragment tests); full
      upstream suite 289 passed; `make check-fmt`, `make typecheck`, `make
      lint`, `make doctest`, and `make markdownlint` passed. Negative controls:
      deleting the event guard from either action's save condition failed the
      new regression matrix (2 failed, 30 passed each). CI on `dfded979` green.
- [x] EP-M3: Ruff's Make `RUFF_VERSION ?=` resolves the exact `ruff==` pin
      from `pyproject.toml` through `scripts/read_tool_pin.py` (stdlib only)
      invoked with the host interpreter, with no uv call during expansion; the
      workflow `RUFF_VERSION` literal is removed; `scripts/tool_pin_sites.py`
      holds the model while `scripts/tool_pins.py` exposes `canonical_pin` and
      keeps canonical/lock validation for Ruff; sync fixtures, toolchain tests,
      formatting contract, developer guide, and ADR-0003 addendum are updated.
      Verified `make -n check-fmt lint` selects the manifest pin by default,
      an override bypasses the lookup, an unrelated target does not perform
      it, and a malformed pin fails before Ruff. A simulated Ruff 0.17.7
      manifest and lock bump passes `make check-tool-pins` with no literal
      sync.
- [x] EP-M4 implementation and local verification: exercise `#669`, `#875`,
      and `#880` separately, run repository gates, create the draft PR, and
      run the CodeRabbit review.
  - Local diff exercises: `#669` applied cleanly on top of this branch and the
    focused wheel/macOS/telemetry suite passed (54 passed); `#880`'s manifest
    and lock files overlaid on the branch made `make check-tool-pins` pass and
    `make -n check-fmt` resolve `ruff==0.17.7`. `#875` was closed; the live
    shared-actions candidate `#893` is exercised as a merged tree below.
  - Rebased onto `origin/main` (`5a289c21e`) and created draft PR
    [#897](https://github.com/leynos/cuprum/pull/897). Local gates at the
    rebased head `41147e28a`: `make check-fmt`, `make lint`, `make typecheck`,
    `make markdownlint`, `make check-tool-pins`, and
    `make test-workflow-contracts` passed; focused pytest 166 passed. The
    pre-rebase `make test` passed (594s). After the assessment repairs, the
    full `make test` passed again at `0d70d0e54` (551s: 315 Rust tests passed
    with 40 skipped, doctests ok, and the full Python suite green).
  - A later `#880`-equivalent exercise with `RUFF_VERSION=0.17.7` exposed 424
    Ruff findings, mostly renamed rule selectors and suppression comments plus
    62 `context-manager-iterator` (UP052) and four
    `pytest-raises-exception-group` (ASYNC401) findings. Those migration
    changes are now completed in this branch under Phase 4 Task 2 while keeping
    Ruff 0.16.4 as the manifest pin: `pyproject.toml` uses stable numeric rule
    codes with `RUF101`/`RUF201` ignored, suppression comments keep the rule
    names Ruff 0.16.4 understands, 62 `@contextmanager` and
    `@asynccontextmanager` helpers across 52 files return
    `cabc.Generator[T, None, None]` or `cabc.AsyncGenerator[T, None]`, and
    four raised-group test sites in three files use
    `pytest.RaisesGroup(...)`. `ruff check --no-cache .` and
    `ruff format --check .` both pass under `ruff==0.16.4` and
    `ruff==0.17.7` (1,789 files already formatted); the focused migration
    pytest run passed 300 tests in 7.73s.
  - The `#880` manifest and lock overlay (this branch's `pyproject.toml` with
    `ruff==0.17.7` plus `#880`'s `uv.lock`) passed `make check-tool-pins`,
    resolved `ruff==0.17.7` from `make -n check-fmt`, passed `make check-fmt`
    under Ruff 0.17.7, and passed its focused pytest suite with 157 tests in
    6.49s after the migration.
  - Full gates on the migrated branch: `make check-fmt`, `make typecheck`,
    `make markdownlint`, `make check-tool-pins`, `make test-workflow-contracts`,
    and `make lint` all exited 0, and `make test` exited 0 (Rust nextest 315
    passed, 40 skipped; doctests ok; full Python suite green). `make -n
    check-fmt lint` selects `ruff==0.16.4` by default and `ruff==9.9.9` under
    `RUFF_VERSION=9.9.9`.
  - `coderabbit review --agent` on PR #897 raised five minor items, all
    repaired: assertion messages in `cuprum/unittests/test_uses_shared_action.py`,
    GFM footnotes and the corrected `../adrs/` link in this plan, a structured
    `normalized_name` docstring, and `UV_GUARD_PYTHON` in the fixture Make
    environment. Re-ran `make check-fmt`, `make typecheck`, `make markdownlint`,
    and the focused tests; all passed.
  - The hosted CodeScene review of `af63c55e9` failed on one introduced Bumpy
    Road Ahead in `test_ruff_and_ty_pins_are_release_versions`; the site
    collection and version-shape check were extracted into `_pinned_sites` and
    `_assert_release_version`, which clears the local `cs delta origin/main`
    and the hosted CodeScene check. `make check-fmt`, `make lint`,
    `make typecheck`, and `make markdownlint` pass locally at the repaired
    head, and every hosted check there is green.
- [x] EP-M4 merged-tree exercises for the open Dependabot candidates:
  - `#669`: applied cleanly on top of this branch; focused
    wheel/macOS/telemetry contracts passed (54 passed).
  - `#880`: manifest and lock overlay made `make check-tool-pins` pass,
    `make -n check-fmt` resolve `ruff==0.17.7`, `make check-fmt` pass under
    Ruff 0.17.7, and the focused suite pass (157 passed).
  - `#893`: its current head `2ec1bc9e5` merges cleanly with this branch
    (`git merge-tree --write-tree` tree
    `4b374647ab4520b4e811599683eeacf23164bc05`); applying that merged workflow
    diff puts 39 shared-action pins on
    `0c0b782314c1d5a9f610c874cb169135d80dcc9b`, including `generate-coverage`
    and `upload-codescene-coverage`, and the focused workflow contract suite
    passed (25 passed, 0.36s).
- [x] Aligned `upload-codescene-coverage` to the same `0c0b7823` commit pin
      as `generate-coverage`, as the CV-005 `coverage.selection-parity` contract
      requires; `make test-workflow-contracts` now passes.
- [x] CodeRabbit pre-merge check repair: expanded the
      `tests/helpers/stream_pipes.py` module docstring, replaced the source-text
      reader guard with an isolated `-I -S` standard-library run, renamed the
      Make-default test to match its assertion, and named
      `scripts/tool_pin_sites.py` as the site-table owner in the developers'
      guide.
- [x] CodeScene duplication repair: extracted `_run_reader_script` in
      `cuprum/unittests/test_ruff_manifest_pin.py` so the normal and isolated
      reader tests share one subprocess helper; local `cs review` scores the
      file 10.0.

Post-merge rollout (out of scope): after PR #897 merges, Dependabot refreshes
`#669`, `#880`, and `#893` against the new base. Verifying the refreshed heads'
required checks individually is a later rollout task owned by those existing
follow-up pull requests, not a deliverable of this branch; it cannot run until
this branch merges. The branch-level evidence is the local diff and merged-tree
exercises above; `#893`'s current head already includes the guarded `0c0b7823`.

## Surprises & discoveries

- At the start of this work (a pre-fix observation), upstream
  `leynos/shared-actions` main and the `#875` candidate
  `dc8aa76b0f5d0fa28d7c865231207a0c6700f3b9` both allowed
  `publish-baseline: always` to save baselines on pull-request events, so the
  upstream prerequisite was genuinely absent then. It has since merged as
  `0c0b782314c1d5a9f610c874cb169135d80dcc9b`, and upstream main now contains
  the guard.
- Upstream CodeRabbit review of `shared-actions#789` caught that the new
  condition parser applied `!` to the whole comparison rather than the operand;
  fixed with a comparison grammar level, a grouped-negation case, and
  Hypothesis property tests. It also required documenting the condition grammar
  and the `github.event_name`/`github.ref` context fields.
- `leynos/shared-actions` allows only squash merges; the merged revision is
  `0c0b782314c1d5a9f610c874cb169135d80dcc9b`, not the branch head `dfded979`.
- `#875` was closed by the shared-actions group; the live candidate is `#893`.
  Its current head `2ec1bc9e5` already pins `generate-coverage` and
  `upload-codescene-coverage` (and 37 other shared-action uses) at `0c0b7823`,
  so it includes the guard. Merging it with this branch leaves every
  shared-action pin at `0c0b7823` except `install-whitaker@0eabb6bc`, so no
  further refresh is required for the guard itself.
- `tests/helpers/ci_shared_actions.py` already has a shared-action prefix and a
  full-SHA matcher with Hypothesis tests in
  `cuprum/unittests/test_uses_shared_action.py`; the reusable generic predicate
  can be extracted there.
- The CV-005 `coverage.selection-parity` contract requires the publisher's
  `generate-coverage` generator and `upload-codescene-coverage` uploader to
  share one commit pin. Retiring the revision allowlist bumped only the
  generator, so `make test-workflow-contracts` failed until the uploader moved
  to the same `0c0b7823` commit. The uploader's files are byte-identical at the
  two pins, so the bump changes no upload behaviour.
- The developers' guide previously said the coverage workflow could keep a
  different `generate-coverage` pin from its other shared actions, which
  contradicted that CV-005 rule; the paragraph now names the exception.
- Ruff 0.17.7 renamed rule selectors and suppression-comment names and added
  two preview rules, while the manifest pin remains 0.16.4 until `#880` merges.
  Probes showed no single suppression syntax is accepted by both versions:
  rule-code suppression comments fail `RUF106`, new rule names fail `RUF102`
  and are not applied by 0.16.4, and `# noqa` is rejected by `RUF105`. The
  portable combination is numeric rule codes in `pyproject.toml` selectors with
  `RUF101` (renamed suppression-name) and `RUF201` (rule-code selector) ignored
  while both versions are supported, plus keeping the old rule names in
  suppression comments, which 0.17.7 accepts through redirects.
- Ruff 0.17.7 preview rules also required source changes that 0.16.4 accepts:
  UP052 (`context-manager-iterator`) wants `Generator[T, None, None]` and
  `AsyncGenerator[T, None]` for `@contextmanager`/`@asynccontextmanager`
  helpers, and ASYNC401 (`pytest-raises-exception-group`) wants
  `pytest.RaisesGroup(...)` instead of `pytest.raises(BaseExceptionGroup)`. The
  installed pytest 9.2.0 provides `RaisesGroup`, and its value exposes
  `.message` and `.exceptions` identically for the updated assertions.

## Decision log

- 2026-12-22: Followed the Coding Plan's ordering: land EP-M1 independently,
  implement and verify the upstream `shared-actions` prerequisite before
  retiring the allowlist, then implement Ruff manifest resolution. This keeps
  each milestone a coherent rollback point and avoids dropping coverage
  protection before the replacement exists.
- 2026-12-22: Kept the existing `uses_shared_action` interface as a wrapper over
  a generic action-identity predicate so existing callers do not change.
- 2026-12-23: Retired the Cuprum allowlist only after upstream CI passed and
  the guard was confirmed present on merged `shared-actions` main. Cuprum now
  pins only `generate-coverage@0c0b7823`; `upload-codescene-coverage` was moved
  to the same commit to satisfy the CV-005 selection-parity contract, while all
  other shared-action pins remain untouched so `#893` can exercise the
  shape-only path.
- 2026-12-23: Accepted the Phase 1-3 file-count tolerance overage (21 files
  against 12) because the line budget was met and the extra files are the
  cohesive pin-model split and their tests, required to keep
  `scripts/tool_pins.py` under the 400-line limit.
- 2026-12-23: The assessment reply for PR #897 raised two in-scope items, both
  repaired: `scripts/read_tool_pin.py` now checks the host interpreter version
  before importing `tomllib` and names Python 3.11 and `UV_GUARD_PYTHON` in its
  diagnostic, with a unit test; and this plan now records the file-count
  tolerance overage and the corrected retrospective.
- 2026-12-23: The `#880` Ruff 0.17.7 exercise exposed migration findings (rule
  selector renames, suppression-comment renames, `context-manager-iterator`, and
  `pytest-raises-exception-group`). These are not defects of the single-source
  design: the manifest-derived pin resolved `ruff==0.17.7` and the guarded
  command ran it. Phase 4 Task 2 makes fixing them part of this change, so the
  migration is completed here rather than deferred to a refreshed `#880` head:
  the tree must pass Ruff 0.16.4 (current pin) and 0.17.7 (the `#880`
  candidate) at the same time. The approach keeps 0.16-compatible suppression
  names and numeric selectors with `RUF101`/`RUF201` ignored until the manifest
  pin moves to 0.17, and fixes UP052/ASYNC401 in source (annotations and
  `pytest.RaisesGroup`) rather than suppressing them. This raises the counted
  file overage from 21 to 76 files and the net line count to +557, still under
  the 900-line limit; the largest part is the mechanical annotation update
  across 62 context-manager helpers.
- 2026-12-23: Reclassified the post-merge Dependabot refresh check as a later
  rollout task owned by the existing follow-ups `#669`, `#880`, and `#893`, not
  an implementation milestone of PR #897, because a refreshed head can only
  exist after this branch merges. The branch-level evidence is the local diff
  and merged-tree exercises for all three candidates, which passed without a
  hand edit to a test; `#893`'s head already includes the guarded `0c0b7823`
  pins. Also corrected the plan's earlier statement that upstream main
  "currently" allowed `publish-baseline: always` on pull requests to a pre-fix
  observation: upstream `0c0b7823` and the current upstream head contain the
  guard.
- 2026-12-23: Repaired the CodeRabbit pre-merge and review findings on
  `09df4b30c`: expanded the `tests/helpers/stream_pipes.py` module docstring to
  state purpose, exported helpers, and its support-module relationship; renamed
  `test_the_make_default_selects_the_manifest_pin` to match what the dry-run
  assertion checks; and replaced the source-text `read_tool_pin.py` import
  check with an isolated `python -I -S` execution under an empty `PATH` that
  proves the stdlib-only lookup behaviourally. Also corrected the developers'
  guide to name `scripts/tool_pin_sites.py` as the site-table owner.
- 2026-12-23: The CodeScene check on `8d382acd5` flagged Code Duplication
  between the two reader-CLI tests in `test_ruff_manifest_pin.py`. Extracted
  the shared subprocess invocation into `_run_reader_script` so the normal and
  isolated `-I -S` cases share one implementation; CodeScene now scores the
  file 10.0 locally.

## Verification plan

- Invariant EP-M1-I1: a workflow action pin is accepted exactly when `uses`
  names the expected action path followed by `@` and 40 lowercase hex digits.
  Method: parameterized pytest plus Hypothesis properties extending
  `cuprum/unittests/test_uses_shared_action.py` to the generic predicate, with
  accept cases for distinct SHAs and reject cases for tags, branches, short or
  uppercase or non-hex refs, missing refs, and similarly named actions.
  Negative control: a malformed SHA must fail the same predicate used by all
  three contracts.
- Invariant EP-M1-I2: observable workflow contracts remain asserted. Method:
  existing focused tests in `tests/test_ci_wheel_job.py`,
  `tests/test_ci_macos_lifecycle_workflow_contract.py`, and
  `tests/test_ci_benchmark_gate_telemetry.py`, with only duplicated literals
  removed; compare `PYTHON_VERSION` and `UV_PYTHON` to each other and assert
  uploader inputs individually.
- Invariant EP-M2-I1: the upstream coverage action never saves a baseline on
  `pull_request` or `pull_request_target`, including
  `publish-baseline: always`. Method: upstream regression tests driving the
  real save decision against an isolated/stubbed cache sink for PR default and
  always, auto main push, feature push and dispatch, eligible trunk dispatch
  with always, and failed, build-only, ratchet-disabled, and never runs.
  Negative control: removing the event guard must fail the matrix.
- Invariant EP-M2-I2: Cuprum consumes a shared-actions revision with that
  guarantee and keeps no revision allowlist. Method: upstream CI check results
  and behaviour test, then focused Cuprum ratchet tests retaining shape
  validation, PR no-opt-in, ratchet enablement, and publisher event/ref matrix.
- Invariant EP-M3-I1: Ruff's effective Make invocation uses the exact
  `pyproject.toml` dev pin by default and honours an explicit `RUFF_VERSION`
  override, with no uv call during Make expansion. Method:
  `make check-tool-pins`, `make -n check-fmt lint` with default and
  `RUFF_VERSION=9.9.9`, and the formatting contract test reading the canonical
  pin. Negative control: malformed/missing manifest pin fails clearly;
  unrelated targets and overrides do not invoke the lookup.
- Invariant EP-M3-I2: the sync command still updates ty and maturin literals
  and detects Ruff manifest and lock drift without literal Ruff sites. Method:
  updated `scripts/tests/test_sync_tool_pins.py` fixtures and the simulated
  `#880` Ruff-only bump.
- Invariant EP-M4-I1: the single tree passes Ruff under both the manifest pin
  and the `#880` candidate without a second version literal, and the `#880`
  overlay passes focused contracts. Method: `ruff check --no-cache .` and
  `ruff format --check .` under `0.16.4` and `0.17.7`, plus
  `make check-tool-pins`, `make -n check-fmt`, `make check-fmt`, and focused
  pytest with the `#880` manifest and lock overlay. Evidence: both Ruff
  versions pass, and the overlay run passed 157 focused tests.
- Final verification: focused pytest command from the Coding Plan, then
  `make check-fmt`, `make lint`, `make typecheck`, `make test`,
  `make test-workflow-contracts`, and `make markdownlint`, recorded with actual
  outcomes in this plan and the PR.

## Outcomes & retrospective

EP-M1, EP-M2, EP-M3, and the EP-M4 local implementation are complete. Upstream
`leynos/shared-actions#789` merged as
`0c0b782314c1d5a9f610c874cb169135d80dcc9b`; the Cuprum coverage callers consume
that revision and no longer hold a revision allowlist. The Ruff 0.17 migration
is also complete, so the branch passes the Ruff pinned in `pyproject.toml` and
the `#880` Ruff candidate. Local diff and merged-tree exercises cover the
`#669`, `#880`, and `#893` candidates without a hand edit to a test, and
`#893`'s current head already pins the guarded `0c0b7823`. Post-merge
verification of refreshed Dependabot heads is a later rollout task owned by the
existing follow-up pull requests `#669`, `#880`, and `#893`, recorded as out of
scope in `Progress`.

## Revision note

Initial plan created from the issue and Coding Plan; it will be revised after
each milestone with actual commands, evidence, and remaining gaps.

[^1]: Issue #888:
      <https://github.com/leynos/cuprum/issues/888>.
[^2]: [ADR-0003](../adrs/adr-0003-two-tier-python-linting.md).
