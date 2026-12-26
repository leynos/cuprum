# Add tested Plumbum-to-Cuprum migration recipes (#890)

This ExecPlan (execution plan) is a living document. The sections `Constraints`,
`Tolerances`, `Risks`, `Progress`, `Surprises & Discoveries`, `Decision log`,
`Outcomes & retrospective`, `Conformance basis`, and `Verification plan` must
be kept up to date as work proceeds.

Status: IN PROGRESS

## Purpose / big picture

Cuprum's users' guide currently teaches callers how to move `subprocess` calls
to native Cuprum patterns. Shared Actions, a prospective beta4 adopter, uses
Plumbum extensively and needs a migration path that preserves its application
contracts without rebuilding a Plumbum compatibility facade.

After this change, a reader arriving from Plumbum can follow
`### Migrate from Plumbum` under `## Migrate a caller`. The path provides six
executed recipes covering environment and working directory, foreground stdio,
catalogue and executable binding, non-zero exits and failures, complete versus
bounded capture, and CmdMox command doubles. Each recipe links to the existing
reference rather than duplicating it, and each has an assertion that rejects an
incorrect implementation.

Observable success: `make test` executes the six new `tested-example` blocks
through `tests/behaviour/test_documentation_examples_behaviour.py`, and the
CmdMox recipe runs a real public Cuprum command through a CmdMox PATH shim.
Documentation gates format, lint, check spelling, and validate every marked
example. The guide and the ExecPlan record the beta4 candidate SHA and the
outstanding published-artefact qualification until beta4 is released.

## Conformance basis

- Governing issue: [#890](https://github.com/leynos/cuprum/issues/890), whose
  Required recipes 1–6, Verification and adoption-gap policy, and Acceptance
  criteria are the primary requirements.
- Release target: [#873](https://github.com/leynos/cuprum/issues/873) for
  `v0.2.0-beta4`.
- Related contracts: #819 (default stdin EOF), #820 (typed output access),
  #821/#836 (one execution deadline and cleanup settlement), #826 (bounded
  presentation delivery by default), #830 (concurrent byte drain), #831
  (fail-closed explicit executable paths), #853 (inherited stdio), and #854
  (`FileBackedCapture.keep_file` qualification in the guide).
- `AGENTS.md` documentation maintenance, Markdown guidance, spelling rules, and
  Rust/Python verification policy.
- `docs/documentation-style-guide.md` and the documentation-example parser in
  `tests/behaviour/_documentation_examples_support.py`.

Trace chain:

```plaintext
ISSUE-890-R1..R6 -> EP-M1..EP-M4 -> test_documentation_examples_behaviour
```

## Context and orientation

The work starts from commit `db0397d02` on the branch
`issue-890-add-tested-plumbum-to-cuprum-migration-recipes-using-native-cuprum-patterns`.
Local `main` is stale; `origin/main` is the base.

`docs/users-guide.md` is the primary deliverable. Its `## Migrate a caller`
section starts near line 1710 and currently contains a `subprocess` comparison
and Table 5. The new `### Migrate from Plumbum` subsection belongs there, with
a navigation bullet under `## Choose a path`. `docs/contents.md` indexes living
execution plans.

The documentation-example gate parses `README.md`, `docs/users-guide.md`,
`docs/v0-2-0-migration-guide.md`, and `docs/scripting-standards.md`. Every
fenced block requires one of `tested-example`, `illustrative-example`, or
`shell-example`; tested examples must be `python`, contain an executable
`assert`, and run through `sys.executable`; illustrative examples need a prose
bullet justifying exclusion; shell examples are not executed. Duplicate names
are rejected across documents.

`pyproject.toml` has a `[dependency-groups] dev` list and an empty runtime
`dependencies` list. CmdMox is a development-only dependency. The published
`cmd-mox==0.3.0b1` wheel declares Python >= 3.12 and only `pywin32` on Windows;
it has no transitive Cuprum pin. CmdMox's `main` branch currently pins
`cuprum==0.2.0b3`, so adopters must state versions explicitly until a beta4 pin
exists.

Prerequisite PRs #881 (#826) and #874 (#830) were open at survey time. The
current tree has opt-in `BoundedDelivery` and inline default presentation. The
issue 826 change makes the omitted default bounded delivery and makes explicit
`delivery=None` the inline compatibility choice. Recipes use explicit options
that behave as documented on both the current tree and the integrated beta4
candidate, and the guide states the beta4 default in prose.

## Constraints

- Implement native Cuprum application patterns only. Do not add a `local`, `FG`,
  `run_cmd`, or `subprocess.run` compatibility facade, shell-string
  translation, private Cuprum testing hook, or v0.3.0 typed-output API.
- Keep CmdMox in the development dependency group only; do not add a runtime
  dependency to Cuprum.
- Use unique `tested-example: plumbum-...` identifiers and meaningful
  assertions. Examples must use `sys.executable`, temporary directories,
  controlled PATH and synthetic values, with no container engine or external
  service.
- Keep existing public API references linked, not duplicated.
- Reflect integrated beta4 contracts: stdin EOF default (#819), bounded
  presentation default (#826), typed result views (#820), one execution
  deadline and settlement allowances (#821/#836), explicit-path fail-closed
  semantics (#831), inherited stdio distinction (#853), and spill `keep_file`
  ownership (#854).
- Prose uses en-GB-oxendict spelling. Wrap Markdown paragraphs and bullets at
  80 columns, code blocks at 120 columns, do not wrap tables or headings, and
  use `-` bullets.
- ExecPlan files are excluded from source-size budgets. The guide has no code
  line budget; keep each example self-contained and focused.

## Tolerances (exception triggers)

- Stop and record an escalation if the documentation-example gate cannot import
  or execute CmdMox in the project's development environment without a runtime
  dependency change.
- Stop and record a deviation if a recipe requires a private Cuprum hook, a
  compatibility facade, or weakening executable validation to make a mock work.
- Stop and record a deviation if a native recipe exposes a genuine Cuprum
  deficiency: search for an existing issue or file a focused upstream issue
  with adopter, reproducer, expected/actual behaviour, impact, acceptance
  evidence, and beta4-blocking disposition before adding a workaround.
- Stop and record a deviation if beta4 prerequisites are not integrated by
  milestone completion and the guide would claim unpublished behaviour as
  shipped; qualify the guide and record outstanding qualification instead.

## Risks

- **CmdMox cwd observation gap.** CmdMox `Invocation` has no `cwd` field and its
  handler runs in the test process, so CmdMox cannot itself assert the child
  working directory. Mitigation: search for an existing issue; otherwise file a
  focused upstream issue in `leynos/cmd-mox`, keep mocked assertions on argv,
  environment, exit status, and order, and prove cwd propagation through a
  CmdMox passthrough/real child witness while clearly separating it from mocked
  assertions. Do not fake cwd in the handler.
- **Unmerged prerelease branches.** #826/#830 may merge while this branch is in
  progress. Mitigation: use explicit options compatible with both states,
  re-fetch/rebase before final integration, and rerun the example gate.
- **Platform and process races.** Shell-script fixtures and inherited
  descriptors are POSIX-oriented while Cuprum also supports Windows.
  Mitigation: select portable Python child commands for core semantics where
  possible; state platform limitations in prose; use real children for
  executable-selection and lifecycle claims and deterministic fixtures for
  environment and PATH.
- **Spell-checker noise from upstream names.** `Plumbum`, `CmdMox`, and
  `cmd_mox` may be flagged. Mitigation: keep upstream identifiers in code spans
  or fenced blocks rather than adding `typos.local.toml` exceptions.
- **Timeout partial-output timing.** A short deadline may expire before a child
  flushes its first line. Mitigation: give the child a five-second deadline to
  start and flush its diagnostic line, then sleep past the deadline, and assert
  the exact partial stdout, empty stderr, and timeout value.

## Progress

- [x] Survey current guide structure, public APIs, docs example gate, CmdMox
  wheel/API, and prerequisite PR status.
- [x] Create this ExecPlan and index it in `docs/contents.md` (`70138451d`).
- [x] Add `cmd-mox==0.3.0b1` to `[dependency-groups] dev` and refresh
  `uv.lock` (`d02ffedc6`); no runtime dependency or transitive Cuprum pin was
  added.
- [x] Fix the #854 spill `keep_file` wording in `docs/users-guide.md`
  (`74784eb97`); after main's #908 supplied the fuller wording, that commit
  became empty on rebase and was dropped.
- [x] Resolve CmdMox cwd evidence by filing
  [`leynos/cmd-mox#544`](https://github.com/leynos/cmd-mox/issues/544); the
  issue records the adopter, minimal reproducer, expected and actual behaviour,
  impact, proposed acceptance evidence, and that it is not beta4-blocking for
  Cuprum.
- [x] Add `### Migrate from Plumbum` navigation and six tested recipes in
  `docs/users-guide.md`; the focused documentation-example run passes all six
  `plumbum-*` examples.
- [x] Run focused documentation, lint, spelling, type, and example gates. The
  focused Plumbum run passed `6 passed, 119 deselected`; `make check-fmt`,
  `make markdownlint` (including spelling), `make nixie`, `make typecheck`,
  `make lint`, and `make test` passed on the candidate worktree. See
  `Outcomes & retrospective` for the gate log paths.
- [x] Run full local commit gates through `scrutineer`, commit, push, and open
  draft PR [#896](https://github.com/leynos/cuprum/pull/896).
- [x] Repair the CI-only CPython 3.12 CmdMox shim failure in the recipe and
  illustrative script with `PYTHONSAFEPATH=1`, documented against
  [`leynos/cmd-mox#425`](https://github.com/leynos/cmd-mox/issues/425); rerun
  focused examples under CPython 3.15 and system CPython 3.12.
- [x] Document the CmdMox development dependency, development-interpreter
  requirement, `PYTHONSAFEPATH=1` removal gate, cwd limitation, and post-beta4
  requalification step in `docs/developers-guide.md` for the CodeRabbit
  developer-documentation pre-merge finding.
- [x] Strengthen the executed recipes against invariant V2 and V4: run the
  `EnvMode.REPLACE` invocation inside the scoped overlay so it proves an outer
  overlay is discarded, and assert `ForbiddenProgramError` when a scoped
  allowlist omits a programme that still has a binding.
- [x] Repair the CodeRabbit ExecPlan assessment
  `execplan-890-7da7b72-20261223-assess01`: qualify capture-retention metadata
  as retention rather than EOF completion, add complete bounded and
  valid-looking truncated byte-mode parser cases, and distinguish tested from
  illustrative examples in the guide introduction.
- [x] Close the remaining coding-plan recipe details before the repair push:
  state that inline sinks can block and echo has line limits, assert an
  absolute resolved binding across `cwd` with platform/cwd PATH wording, add
  the capability-probe status classifier and the direct-run start boundary and
  inline/shielded write limitation, and run full JSON stdout with an
  independent bounded stderr tail diagnostic.
- [x] Repair the follow-up CodeRabbit ExecPlan assessment
  `execplan-890-70997cddf-20261223-assess02`: distinguish static bare-name
  anchoring under `cwd` from verbatim resolver results and unbound catalogued
  names, so `cwd` is not read as a `PATH` trust boundary, and state the actual
  standalone PEP 723 dependency-qualification reason for excluding the
  illustrative script.
- [x] Rebase the branch onto current main `352d022ce` before review repairs;
  all 17 commits replayed without conflicts and the range patch set was
  unchanged.
- [x] Repair CodeRabbit formal review findings: resolve temporary paths before
  comparing child-reported cwd, describe the `#830` drain helper as planned
  rather than present, clarify the beta4 bounded-delivery default against the
  current inline tree, and make the timeout partial-output assertion exact with
  a five-second deadline.
- [x] Correct the ExecPlan Outcomes base wording identified by the candidate
  assessments: the PR is open on base `352d022ce`, with `ce2efae2f` recorded as
  the historical base whose CI evidence is retained.
- [x] Repair the 2026-12-24 formal-review findings (`6496418143`) on
  `352d022ce..c49dc047c`: remove the spelling-exception recommendation from the
  ExecPlan risk, make the PEP 723 script a `tested-example` with outcome
  assertions, and launch the cwd witness through a quoted `/bin/sh` wrapper.
- [x] Rebase onto main `ca71c3b8f` (#902–#912) on 2026-12-25 after the pull
  request became conflicting; all 19 non-empty commits replayed and the #854
  spill-clarification commit became empty because main #908 supplied the fuller
  wording, so it was dropped and its progress item recorded accordingly.
- [x] Repair the 2026-12-25 formal-review findings (`6503783004`) on
  `ce7fdb5c1`: update the stale ExecPlan exclusion passage to say the gate
  executes the PEP 723 body without resolving its standalone pins, and qualify
  the guide's example-execution claim with platform prerequisites.
- [x] Repair the ExecPlan assessment `execplan-890-8873dba7c-20261225-assess09`
  finding: qualify invariant V6 so it no longer says spill files are readable
  only under `keep_file=True`; default cleanup is best-effort and can leave a
  readable file without a diagnostic.
- [x] Repair the 2026-12-26 formal-review finding (`6513101336`) on
  `b4b3bc393`: the capture recipe summary now says malformed complete bytes
  fail JSON parsing rather than failing decoding.
- [ ] Finish PR CI, review, and merge.
- [ ] Qualify the guide and CmdMox dependency pins against published beta4
  artefacts after the release; record the outstanding qualification until then.

## Plan of work

1. Create this ExecPlan and index it in `docs/contents.md`.
2. Add `cmd-mox==0.3.0b1` to `[dependency-groups] dev` in `pyproject.toml`,
   refresh `uv.lock`, verify no runtime dependency and no transitive Cuprum
   pin, then commit the checkpoint.
3. Correct the #854 wording near `docs/users-guide.md:639`.
4. Add the discoverable navigation under `## Choose a path` and the new
   `### Migrate from Plumbum` subsection after the `subprocess` migration
   content, with six independently tested examples:
   - `plumbum-environment-and-cwd`: overlay versus `EnvMode.REPLACE`, scoped
     policy, live parent environment, deliberate PATH, independent invocations,
     no process-global mutation and no credential inheritance.
   - `plumbum-foreground-stdio`: inherited descriptors versus capture plus
     echo, explicit input/default EOF, bounded presentation default versus
     explicit inline `delivery=None`, process-group terminal implications.
   - `plumbum-catalogue-and-binding`: narrow catalogue, scoped bindings,
     logical authorization versus resolution, fail-closed explicit path,
     intentional PATH lookup, and classified registration/resolution/launch
     failures.
   - `plumbum-nonzero-and-failures`: results-as-data, caller-defined success,
     expected non-zero exit, missing/unusable binary, timeout partial
     diagnostics, parse failure, one deadline and settlement limits.
   - `plumbum-complete-vs-truncated`: full capture for machine-readable data,
     tail/head bounds for diagnostics, parser guard rejecting absent/truncated/
     failed retention, complete empty versus missing output, presence versus
     completeness, and spill ownership/read-back.
   - `plumbum-cmdmox`: real public Cuprum command through a CmdMox PATH shim,
     mocked argv/environment/exit/order assertions, configured `cwd` through
     public `ExecEvent` `plan` events, actual cwd through a separate real-child
     passthrough, documented CmdMox limitation, explicit-bound bypass and
     intended-shim binding, compatible versions, and a tested PEP 723/uv
     example aligned with the test interpreter.
5. Use `make fmt`, `make markdownlint`, `make spelling`, `make nixie`,
   `make check-fmt`, `make typecheck`, and the focused behavioural example
   test; then run the full local gates through `scrutineer` before the
   milestone commit and PR CI.
6. Commit atomic increments. Treat checkpoint commits as `[skip ci]`; omit the
   marker on the milestone completion commit. Push over SSH, refresh the
   tracking ref, create the PR with `Closes #890` and the required references,
   request CodeRabbit review, clear findings, and merge once required checks
   are green.

## Concrete steps

Create and index the plan:

```plaintext
git status --short
make markdownlint
```

Add the development dependency:

```plaintext
uv lock
uv run python -c "import cmd_mox; print(cmd_mox.__file__)"
```

Run the focused example gate after adding recipes:

```plaintext
uv run pytest tests/behaviour/test_documentation_examples_behaviour.py -q
```

Run documentation gates:

```plaintext
make fmt
make check-fmt
make markdownlint
make nixie
```

## Validation and acceptance

Acceptance requires all of the following:

- A reader can find `### Migrate from Plumbum` from `## Choose a path` and from
  `## Migrate a caller`.
- All six recipe identifiers execute through the documentation-example gate and
  fail when the asserted behaviour is wrong.
- The CmdMox recipe runs a public `sh.make` command through a PATH shim and
  records argv, environment, exit status, and order; cwd propagation is proven
  without a fake handler assertion, and the CmdMox limitation has an upstream
  issue link or documented disposition.
- No recipe uses legacy facade calls, private hooks, shell-string translation,
  or v0.3.0 output APIs.
- `make check-fmt`, `make markdownlint`, `make spelling`, `make nixie`, the
  focused example test, and the full commit gates pass; the PR's required CI
  checks are green.

## Verification plan

- **Invariant V1 — recipe execution.** Every `tested-example: plumbum-*` block
  parses, contains an `assert`, and runs in `ROOT` through
  `test_documentation_examples_behaviour.py`. Evidence: focused pytest output
  and gate logs. Non-vacuity: deliberately broken assertions or an
  intentionally wrong expected value fail the gate; the existing parser tests
  already reject missing assertions.
- **Invariant V2 — environment/cwd isolation.** Child output observes the
  requested cwd and environment, while the parent `os.getcwd()` and
  `os.environ` are unchanged and a synthetic credential variable is absent under
  `REPLACE`. Evidence: child output plus parent-state assertions in the
  recipe. Non-vacuity: using `OVERLAY` where `REPLACE` is asserted, or omitting
  the cwd, changes the observed values.
- **Invariant V3 — stdout/stdin and delivery.** Inherited descriptors are
  distinguished from echo; supplied input is delivered; no-input sees EOF; an
  explicit `delivery=None` keeps inline presentation, and the prose explains
  that inline sinks can block on the run loop and that echo truncates mirrored
  lines at `max_echo_line_bytes` while inherited descriptors do not. Evidence:
  child marker output and captured/echo assertions. Non-vacuity: asserting
  captured text for an inherited stream fails because it is `None`.
- **Invariant V4 — authorization and executable selection.** A narrow catalogue
  permits only its program; a scope can forbid it; an explicit bound path fails
  closed when absent even if PATH holds a decoy; an absolute resolved binding
  runs the same file from a different `cwd`; bare-name lookup is intentional;
  registration, resolution, and launch failures are classified; platform and
  `cwd` differences in bare-name lookup are stated. Evidence: real child
  outputs, `resolved_path`, recorded exception classes. Non-vacuity: a PATH
  decoy makes a fallback visible as the wrong marker.
- **Invariant V5 — result and failure semantics.** Non-zero exits return data;
  a small capability probe maps `0`, declared `1`, and other statuses to domain
  outcomes before payload interpretation; missing/unusable binaries, timeout
  with exact flushed partial output after a five-second deadline, and parse
  failures remain distinct; `TimeoutExpired` carries only what arrived, the
  direct-run start boundary and cleanup allowances apply, and inline or
  shielded writes are noted as outside the deadline. Evidence: assertions over
  exit status, exception classes, partial payload, probe outcomes, and
  `json.loads` failure. Non-vacuity: a wrong exit-code or parse expectation
  fails.
- **Invariant V6 — complete versus bounded capture.** Full and complete bounded
  captures parse; bounded head/tail stdout records report truncation;
  valid-looking truncated JSON prefixes and suffixes are rejected by
  `truncated`; absent metadata or payload, complete empty `""`/`b""` versus
  `None`, malformed complete data, and failed retention remain distinct;
  `require_value()` is presence only; metadata checks are qualified as
  retention rather than EOF, with the public lifecycle diagnostics linked; an
  independent bounded stderr tail accompanies full stdout JSON for diagnostics;
  spill files are retained for the caller only under `keep_file=True`, with
  ownership and byte-mode read-back checked; default cleanup is best-effort, so
  a failed removal can leave a readable file at `record.path` without a
  diagnostic, and `CapturedStream.read_text()` does not reject a file by
  ownership. Evidence: capture records, `read_text`, union payloads,
  parser-negative assertions, and cleanup assertions. Non-vacuity: a
  valid-looking truncated head/suffix would parse under `json.loads` if the
  metadata guard were removed.
- **Invariant V7 — CmdMox integration.** A real public command resolves the
  CmdMox PATH shim; the journal records expected argv, env, exit status, and
  ordered calls; public `ExecEvent` `plan` events carry the configured `cwd`
  for mocked and real-child runs; explicit binding bypasses the shim; binding
  the shim path intentionally routes to it. Evidence: CmdMox journal, command
  result, `mox.verify()`, `ExecEvent.plan.cwd`, and a real passthrough child.
  Non-vacuity: removing the mock registration or passing the wrong argv makes
  verification fail.
- **Axiom A1 — external tools.** CmdMox's shim, IPC, and passthrough behaviour
  are treated as documented third-party interfaces; the recipe verifies
  repository-owned Cuprum-to-CmdMox wiring through the real installed package.
- **Axiom A2 — platform.** Full shell fixtures are POSIX-oriented; portable
  Python children carry core semantics, and platform limitations are stated.
  The documentation-example gate was executed on Linux/POSIX; Windows CI jobs
  (native extension boundary and wheel checks) do not execute these examples.
  **Release disposition for beta4:** Windows execution of the
  documentation-example gate is a documented non-blocking platform limitation,
  not a verified route. The guide gives portable Python replacements and does
  not claim POSIX-only terminal guarantees on Windows; revisit when a Windows
  example-gate route is provisioned.

Residual gap: published beta4 artefacts are not yet available, so published pin
updates and artefact qualification remain outstanding until release and belong
to release tracker [#873](https://github.com/leynos/cuprum/issues/873).
Candidate wheels were qualified in clean pure-Python and native-backed installs
(see `Outcomes & retrospective`). Record the candidate SHA and prerequisite
state in `Outcomes & retrospective` and the PR.

## Surprises & Discoveries

- CmdMox `Invocation` (0.3.0b1 and `main`) has no `cwd` field, and its shim
  handler runs in the test process. This directly affects the #890 requirement
  for cwd assertions. Upstream issue:
  [`leynos/cmd-mox#544`](https://github.com/leynos/cmd-mox/issues/544). The
  recipe asserts mocked argv, environment, exit status, and call order, and
  proves cwd propagation separately through a CmdMox passthrough child whose
  output reports its working directory.
- `cmd-mox==0.3.0b1` has no transitive Cuprum dependency; CmdMox `main` pins
  `cuprum==0.2.0b3`.
- #854 was open at survey time; the guide's narrowed-results paragraph said
  spilled text was in the record's file without qualifying `keep_file=True`.
  That wording was corrected in `74784eb97`, and main's #908 later supplied the
  fuller retained-or-discarded wording, which replaces it on the rebased base.
- #826 and #830 are open at survey time; main still has inline delivery default
  and no concurrent byte-drain helper. PR #881 exposes explicit `delivery=None`
  as the inline compatibility choice and makes omitted delivery bounded by
  default with a 256 KiB queue and 50 ms settlement.
- The development interpreter is CPython 3.15.2 at this host. CmdMox's POSIX
  shim starts with `#!/usr/bin/env python3`, so its shim resolves `python3` from
  `PATH`; under `uv run` the development environment's `bin` directory is
  first. Running `.venv/bin/python` directly without `.venv/bin` on `PATH`
  selected the system Python 3.12 instead. The recipe documents the
  development-interpreter requirement for CmdMox shim tests.
- The first PR CI run's `coverage` job ran under CPython 3.12.16 in
  `.venv-coverage`, where the `#!/usr/bin/env python3` shim resolved a Python
  3.12 launcher. CPython 3.12 puts the resolved symlink directory (`cmd_mox/`)
  on `sys.path`, and `cmd_mox/shim.py` imports `uuid` before its bootstrap runs;
  `uuid` imported `cmd_mox/platform.py` instead of the standard library and
  failed with `AttributeError: module 'platform' has no attribute 'system'`.
  The mocks therefore observed no invocations. This is the existing upstream
  report [`leynos/cmd-mox#425`](https://github.com/leynos/cmd-mox/issues/425).
  Passing `PYTHONSAFEPATH=1` in the Cuprum invocation environments avoids the
  shadowing without changing CmdMox or weakening validation; the recipe and the
  PEP 723 script now do so.
- The CodeRabbit ExecPlan assessment
  (`execplan-890-7da7b72-20261223-assess01`) found three in-scope omissions:
  capture metadata was described as proving completeness without qualifying
  EOF/early drain, the parser guard rejected complete bounded policies and its
  invalid-JSON head/tail did not prove metadata rejection, and the guide
  introduction claimed every Python example executes despite the illustrative
  PEP 723 script. `CapturedStream` has no EOF flag; an early-stopped drain can
  preserve a prefix with `truncated=False` and `storage_failed=False`, while
  the public `capture_eof_grace_expired` and `teardown_error` lifecycle events
  (and `StreamOperationEvent.outcome`) report early drain termination. The
  recipe now checks retention metadata while confining complete-data claims to
  controlled producers that close stdout, and the byte-mode cases cover
  complete, malformed, empty, valid-looking truncated, and failed-retention
  data.
- The follow-up CodeRabbit ExecPlan assessment
  (`execplan-890-70997cddf-20261223-assess02`) confirmed those three repairs
  and found two documentation points: the bare-name/`cwd` wording could be read
  as anchoring every bare name, when only a static binding is anchored (a
  resolver result is used verbatim and an unbound catalogued name keeps its
  platform lookup, as the CmdMox recipe relies on), and the then-illustrative
  PEP 723 bullet named an application script to import when the displayed
  script is standalone. The bare-name wording is now explicit. The PEP 723
  script is now a `tested-example` (`plumbum-cmdmox-pep723`): the example gate
  executes its Python body against the checkout candidate, while the script's
  standalone `uv run --script` dependency pins remain outside what the gate
  resolves and are qualified separately after release.
- On the repaired tree commit `72ad5335c`, two `test_msrv_check_behaviour.py`
  cases hit the suite's 30 s `pytest-timeout` while their `make msrv-check`
  subprocess waited behind the shared compile-admission queue; no assertion
  failed, and the focused rerun passed in 12.28 s. This is host queue pressure,
  not a code or fixture regression.
- CodeRabbit's formal review on `362242692` raised three inline findings and one
  pre-merge `Testing (Overall)` error: the `#830` helper availability wording,
  symlinked temporary-directory cwd comparisons, the delivery-default wording,
  and a timeout assertion that accepted empty partial output. PR #881 (#826)
  implements the beta4 bounded-delivery default
  (`BoundedDelivery(max_queued_bytes=256 * 1024, drain_grace_s=0.05)` from
  `_DEFAULT_DELIVERY`, supplied by `default_factory=_default_delivery`), while
  the current tree before #826 defaults to inline; the guide now states both.
  PR #874 (#830) remains open, so the guide does not claim its helper is
  available. Child-reported cwd comparisons now resolve both paths, and the
  timeout example uses a five-second deadline with exact flushed partial output.
- CodeRabbit's formal review `6496418143` on `c49dc047c` (CHANGES_REQUESTED)
  raised three minor findings: (1) the ExecPlan spelling risk recommended adding
  `typos.local.toml` exceptions instead of keeping upstream identifiers in
  code spans; (2) the PEP 723 script was an `illustrative-example`, which the
  style guide's tested-correctness rule does not sanction — the fence is now
  `tested-example` `plumbum-cmdmox-pep723`, its Python body runs in the gate
  against the checkout candidate with outcome assertions, and the PEP 723
  header retains the standalone `uv run --script` pins (verified standalone with
  `uv run --no-project --script` on the published `0.2.0b3` pins); (3) the
  cwd-tool witness wrote `sys.executable` into a shebang, which breaks when the
  interpreter path contains a space — it now writes a small Python script and a
  `/bin/sh` launcher that `exec`s the `shlex.quote`d interpreter with the
  quoted script path. The guide introduction no longer claims an illustrative
  fence exists in the users' guide. Pre-existing `report-failure` contract-test
  coverage from main #900 is tracked in follow-up issue #901.
- CodeRabbit's formal review `6503783004` on `ce7fdb5c1` (CHANGES_REQUESTED,
  Merge Risk Low, 14/14 pre-merge checks passed) raised two minor findings: (1)
  the ExecPlan still described the PEP 723 script as excluded, whereas it is
  now a `tested-example`; the passage now says the gate executes its Python
  body against the checkout candidate without resolving its standalone
  `uv run --script` pins; (2) the guide introduction's claim that every Python
  example runs as printed did not mention platform prerequisites, and the
  file-redirection example uses `StdioTarget.path()`, and running it raises
  `ValueError` on Windows; the introduction now states the Linux execution and
  the Windows prerequisite explicitly. A follow-up wording check in reply
  `8055233758` clarified that `StdioTarget.path()` itself constructs a target
  and the platform check rejects it during run preparation. Between the review
  and the repair push, main advanced to `ca71c3b8f` (#902–#912), including
  #901's contract tests, #853's inherited-stdio guidance and #908's #854 spill
  wording, so the branch was rebased and the empty #854 commit was dropped.
- The ExecPlan assessment `execplan-890-a1eb86512-20261225-assess08` (reply
  `8055604183`) found one in-scope documentation defect after the rebase: the
  Plumbum capture recipe's spill paragraph and conclusion still promised
  unconditional cleanup under `keep_file=False`, while the rebased reference
  says a failed removal is absorbed silently and leaves the file behind. Both
  passages now say the default attempts removal, qualify the metadata-only
  result to successful removal, note that a failed removal can leave the file
  without a diagnostic, and advise treating default cleanup as best-effort for
  sensitive output.
- The ExecPlan assessment `execplan-890-8873dba7c-20261225-assess09` (reply
  `8055888829`) found that invariant V6 still said spill files are readable
  only under `keep_file=True`. `CapturedStream.read_text()` does not reject a
  file by ownership, so a failed default cleanup could leave a readable file.
  V6 now says `keep_file=True` retains the spill for the caller and that
  default cleanup is best-effort and can leave a readable file without a
  diagnostic.
- CodeRabbit's formal review `6513101336` on `b4b3bc393` (CHANGES_REQUESTED,
  one minor inline finding) noted the capture recipe summary said malformed
  complete bytes "fail decoding", though `b'not-json'` decodes as UTF-8 and the
  subsequent JSON parse fails. The summary now says malformed complete bytes
  fail JSON parsing.

## Decision log

- Use the published `cmd-mox==0.3.0b1` in the dev group rather than CmdMox
  `main`, because the wheel has no transitive Cuprum beta3 pin and is an
  explicit prerelease. Record the absence of a beta4 pin as an adoption note.
- Make recipes self-contained and executable under both current main and the
  integrated beta4 candidate where possible, using explicit `delivery=None` for
  inline compatibility and prose for the beta4 bounded default.
- Do not hide the CmdMox cwd gap. File upstream
  [`leynos/cmd-mox#544`](https://github.com/leynos/cmd-mox/issues/544) and use
  a clearly separated real passthrough child witness for cwd propagation,
  because the public CmdMox API cannot record the invoked cwd.
- Use `cuprum==0.2.0b3` as the currently published pin in the standalone PEP
  723 header, paired with explicit `cmd-mox==0.3.0b1`. The wheel declares no
  transitive Cuprum pin, while CmdMox `main` pins `0.2.0b3`. The fence is a
  `tested-example` whose body runs in the gate against the checkout candidate;
  its standalone `uv run --script` pins were verified on a scratch copy and the
  beta4 release qualification remains outstanding until the artefacts are
  published.
- Run CmdMox documentation examples under the development interpreter (as
  `uv run` does) so the POSIX shim's `python3` resolves where `cmd_mox` is
  installed. State this in the recipe rather than weakening executable
  validation or writing an absolute shebang.
- Pass `PYTHONSAFEPATH=1` in the `ExecutionContext.env` of every recipe
  invocation that resolves a CmdMox shim. CPython 3.12's symlinked shim path
  exposes `cmd_mox/platform.py` on `sys.path` before CmdMox's bootstrap; the
  setting is a documented, temporary mitigation for
  [`leynos/cmd-mox#425`](https://github.com/leynos/cmd-mox/issues/425), not a
  change to CmdMox or executable validation.
- Record the CmdMox development-only dependency, development-interpreter
  requirement, `PYTHONSAFEPATH=1` removal gate, cwd limitation, and post-beta4
  requalification step in `docs/developers-guide.md`, so the maintainer-facing
  tooling contract matches the users' guide and the CodeRabbit
  developer-documentation pre-merge check.
- Place the `REPLACE` run inside the scoped overlay and add a
  `ForbiddenProgramError` assertion under a scope with an empty allowlist, so
  the recipe's claims about discarding outer overlays and binding never
  widening the allowlist are proved rather than asserted vacuously.
- Treat `CapturedStream` metadata as retention evidence rather than EOF proof:
  accept any inline capture whose record reports no truncation or storage
  failure (including complete bounded captures), reject valid-looking truncated
  head/tail slices before parsing, and limit the complete-data claim to
  controlled children that close stdout. Point arbitrary descendants at the
  public lifecycle diagnostics (`capture_eof_grace_expired`, drain
  `teardown_error`, and aggregate stream-operation outcomes).
- Keep every Python fence in the users' guide an executed `tested-example`, so
  the style guide's tested-correctness rule has no exception there; the PEP 723
  script is tested rather than illustrative. The repository's
  `illustrative-example` marker remains available to other declared documents.
- Keep the bounded diagnostic example independent of the machine-readable
  stream: full-capture stdout stays complete for JSON parsing, while stderr
  alone uses a bounded tail and reports truncation. Add the absolute binding
  run and capability-probe classification so the coding-plan details are
  exercised, not only described in linked reference sections.
- Distinguish the three executable-selection cases explicitly rather than
  saying `cwd` anchors every bare name: a static bare-name binding is anchored
  under `ExecutionContext.cwd`, a resolver result is used verbatim, and an
  unbound program keeps its catalogued name for platform lookup. State that
  `cwd` is not a `PATH` trust boundary and name the CmdMox recipe as the
  unbound case. Keep the PEP 723 script's standalone `uv run --script` header
  and pins while executing its body through the documentation-example gate with
  the checkout candidate; update the pins to released beta4 artefacts and
  requalify the standalone launch after release.
- Record an explicit beta4 release disposition for Windows: the
  documentation-example gate and its POSIX shell fixtures are exercised on
  Linux/POSIX CI, Windows jobs cover native extension boundaries and wheels,
  and the guide documents portable Python replacements without claiming
  POSIX-only terminal guarantees there. Defer Windows example-gate execution as
  a documented, non-blocking platform limitation for beta4 and revisit it when
  a Windows example-gate route is provisioned.
- Qualify the candidate artefacts in clean installs before release: on
  2026-12-23, all six extracted Plumbum examples exited 0 under CPython 3.12 in
  fresh virtual environments installed from the CI-built pure wheel
  (`cuprum.is_rust_available() is False`) and native wheel
  (`is_rust_available() is True`) with `cmd-mox==0.3.0b1`. Published beta4 pin
  updates and published-artefact qualification remain post-release work owned
  by release tracker [#873](https://github.com/leynos/cuprum/issues/873).
- Recheck the integrated beta4 prerequisites on 2026-12-23: main was still
  `ce2efae2f`, PRs #881 (#826) and #874 (#830) remained open (#874
  conflicting), and the tested recipes use only APIs available on main while
  the prose distinguishes current beta3 behaviour from the beta4 bounded
  presentation contract. Integrated-candidate and published-artefact recheck
  remains with release tracker #873 once the prerequisites land and beta4 is
  published.
- Rebase onto main `352d022ce` (#897/#900) before the formal-review repairs so
  the candidate is founded on current main and the shared `pyproject.toml` and
  developer-guide context is revalidated; all 17 commits replayed with no
  conflicts and unchanged patches.
- Rebase onto main `ca71c3b8f` (#902–#912) on 2026-12-25 because the pull
  request was conflicting. The two conflicts in `docs/users-guide.md` were both
  the narrowed-results spill paragraph: main's #908 wording is kept (it adds
  the discarded-text and silent-removal-failure cases) while the branch's link
  to the file-backed-capture section is retained. Main also merged #853
  inherited stdio guidance and #901 `report-failure` contract tests; those
  changes are kept on top of the branch's disjoint Plumbum section.
- Describe bounded presentation as the beta4 change required by #826, while
  explicitly stating that beta3 and a pre-#826 tree keep inline echo and that
  explicit `delivery=None` is the compatibility path; #881 (`640db6ea7`)
  implements the bounded default. Treat the #830 concurrent drain helper as
  planned for this candidate and point readers to the existing concurrent
  observation guidance. Compare child-reported `os.getcwd()` values after
  `.resolve()`, and use a five-second deadline with exact flushed partial
  output so the timeout example rejects an implementation that drops partial
  output.

## Outcomes & retrospective

The six Plumbum migration recipes are implemented in `docs/users-guide.md`. The
focused documentation-example gate passes seven executed `plumbum-*` examples
(`7 passed, 119 deselected`): the six recipes plus the CmdMox recipe's tested
PEP 723 script, and the extracted fences pass `ty check --python .venv`. The
CmdMox recipe asserts configured `cwd` through public `ExecEvent` `plan`
events, and its passthrough witness injects the shim path through
`ExecutionContext` instead of mutating the parent process environment. The
helpers that accept command results use the public `CommandResult` annotation
and observed events use `ExecEvent`.

PR [#896](https://github.com/leynos/cuprum/pull/896) is open on rebased base
`ca71c3b8f` (previous bases `352d022ce` and `ce2efae2f` are historical). On the
historical `ce2efae2f` base, content commit `72ad5335c` / empty CI-trigger head
`79e91ac46` hosted CI completed with all 25 checks terminal: 24 successes, one
skip (`extended`), including `coverage`, `lint-test`, Python 3.13/3.14/3.15
suites, native-wheel legs, and wheel-install verification. Local gates on
`72ad5335c` passed for `make check-fmt`, `make markdownlint` (0 issues
including spelling), `make nixie`, `make typecheck`, `make lint`,
`make test-selection`, and `make test-rust`; the full `make test-python` run
hit two queue-induced `pytest-timeout` failures in
`test_msrv_check_behaviour.py`, and the focused rerun passed (see
`Surprises & Discoveries`). Logs are under `/tmp/*-72ad5335c.out`.

On the rebased formal-review repair tree (content commit `6ce81449a`, published
with identical tree at `91e917bea`; base `352d022ce`), all eight local gates
passed sequentially: `make check-fmt` (3s), `make markdownlint` (37s; 0 issues
including spelling), `make nixie` (1s), `make typecheck` (`ty 0.0.74`, 3s),
`make lint` (353s), `make test-selection` (132 passed), `make test-python`
(467s; 43 sessions, 9,273 passed, 365 skipped, 0 failed), and `make test-rust`
(178s; nextest 315 passed/40 skipped and doctests green). Logs are under
`/tmp/*-6ce81449a.out`. CodeRabbit's formal-review reconciliation reply
`8014007494` confirmed the three inline fixes and recorded Testing (Overall) as
passed on `91e917bea`.

Clean candidate-install qualification on 2026-12-23 installed the CI-built pure
wheel (`cuprum-0.2.0b3-py3-none-any.whl`) and native wheel
(`cuprum-0.2.0b3-cp312-abi3-manylinux_2_28_x86_64.whl`) into fresh CPython 3.12
virtual environments with `cmd-mox==0.3.0b1`. All six extracted Plumbum
examples exited 0 in both installs; the pure install reported
`cuprum.is_rust_available() is False`, and the native install reported `True`.

Windows execution of the documentation-example gate is a documented,
non-blocking platform limitation for beta4: the gate and POSIX shell fixtures
run on Linux/POSIX CI, Windows jobs exercise extension boundaries and wheels,
and the guide gives portable Python replacements without claiming POSIX-only
terminal guarantees on Windows. The documentation-example gate was not run on
Windows, and no Windows recipe coverage is claimed. Published beta4 artefact
qualification remains outstanding until beta4 is released and release tracker
[#873](https://github.com/leynos/cuprum/issues/873) completes. PRs #881 (#826)
and #874 (#830) were still open on 2026-12-25; the branch is rebased onto main
`ca71c3b8f` and carries the formal-review repairs for the current candidate.
Integrated-candidate recheck belongs to that release workflow.

## Verification commands and expected output

Success is a clean tree after each commit, `100%` on the new examples in the
focused pytest run, and no output from `make check-fmt`, `make markdownlint`,
`make spelling`, and `make nixie` beyond tool progress. Full gate logs belong in
`/tmp` and are cited from the final report.
