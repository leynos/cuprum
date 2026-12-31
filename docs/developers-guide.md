# Developers' guide

This guide is for maintainers. It captures the operational scope for build,
test, lint, release, debugging, and extension workflows and acts as the source
of truth for day-to-day contributor expectations. For the system design, see the
[design document](cuprum-design.md); for where code lives, see the
[repository layout](repository-layout.md). Accepted architectural decisions are:

- [ADR-002: Additional Rust components](adrs/adr-0002-additional-rust-components.md)
- [ADR-003: Two-tier Python linting](adrs/adr-0003-two-tier-python-linting.md)
- [ADR-004: Interrogate docstring-coverage gate](adrs/adr-0004-interrogate-docstring-gate.md)
- [ADR-005: Unify Rust availability probe](adrs/adr-0005-unified-rust-availability-probe.md)
- [ADR-006: Split cuprum/context.py into a context package](adrs/adr-0006-context-package-split.md)
- [ADR-007: Subprocess execution module boundaries](adrs/adr-0007-subprocess-execution-module-boundaries.md)
- [ADR-009: Enforce Oxford spelling in source](adrs/adr-0009-enforce-oxford-spelling-in-source.md)
- [ADR-010: Rust-pump executor-hop spans](adrs/adr-0010-rust-pump-hop-span.md)
- [ADR-011: Audited Rust safety boundaries](adrs/adr-0011-audited-rust-boundaries.md)
- [ADR-013: Opt-in GitHub Actions presentation sink](adrs/adr-0013-opt-in-github-actions-presentation-sink.md)
- [ADR-014: Durable benchmark-gate telemetry](adrs/adr-0014-benchmark-gate-telemetry-sink.md)
- [ADR-015: Actions-runner integration harness](adrs/adr-0015-actions-runner-integration-harness.md)
- [ADR-016: Stable-ABI native wheels](adrs/adr-0016-stable-abi-native-wheels.md)
- [ADR-022: Adopt a nose code-duplication gate](adrs/adr-0022-adopt-nose-duplication-gate.md)
- [ADR-023: Opt-in telemetry redaction](adrs/adr-0023-opt-in-telemetry-redaction.md)
- [ADR-024: Type captured command output](adrs/adr-0024-captured-command-output-types.md)
- [ADR-026: Narrow captured results only for complete text](adrs/adr-0026-narrowed-results-only-for-complete-text-capture.md)

The
[Rust boundary verification and unsafe inventory](rust-boundary-verification.md)
is the source of truth for native safety contracts, verifier bounds, trusted
assumptions, and current proof status.

## Captured single-command result assembly

`cuprum._subprocess_outcome._build_command_result` selects the result class for
a settled single command: a text run builds `CapturedResult` when both settled
payloads are decoded text, and `CommandResult` otherwise. The orchestration
module, `cuprum._subprocess_execution`, re-exports this builder.
`_is_captured_text_pair` in `cuprum._result_assembly` makes that decision from
the payloads rather than from the capture configuration, so a run that captured
one stream alone, or spilled one to a file, is not narrowed into a class whose
streams are both `str`. The capture records are passed to both constructions.
`_require_captured_text` checks each decoded stream before the narrowed result
is constructed. A missing stream on this path logs the operation, text mode,
stream, program, and execution ID without rendering command output, then raises
the existing execution-invariant error.
[ADR-026](adrs/adr-0026-narrowed-results-only-for-complete-text-capture.md)
records why the narrowed class is restricted this way.

`SafeCmd.run` and `run_sync` mirror that runtime boundary in their overloads:
omitted `output` and `output=None` return `CapturedResult`; an explicit
`RunOutputOptions` argument returns `CommandResult` to static checkers, even
when the value enables capture. The implementation annotations remain
`CommandResult`. Call `require_captured()` before consuming text from an
explicit-options result.

Pipeline result construction remains in the pipeline path. Captured final-stage
stdout and each stage's stderr are strings, while interior-stage stdout remains
`None` because it is forwarded to the next process. `TimeoutExpired.output` and
`.stderr` remain `str | bytes | None` and may be partial; timeout construction
does not use `CapturedResult`.

## Typed output views

`cuprum.sh.output_views` owns `StreamOutput[T]` and `OutputStreams[T]`, the
shared view over a result's payloads and capture records.
`CommandResult.streams` and `BytesCommandResult.streams` are thin properties
that build one with the module-private `stream_outputs` factory, which pairs
each record with its stream by `record.stream`. The module deliberately imports
only `cuprum.capture_policy`; it must not reach into result, pipeline,
execution, or file-lifecycle code, so the views stay a pure, non-owning
projection and never touch a spill file.

Because a stream record is matched by name rather than by position, a helper
that builds or consumes `captures` must keep the stdout-then-stderr ordering
and the one-record-per-captured-stream rule: `_recorded_captures` in
`cuprum._result_assembly` already owns that flattening. The views assume a
record's absence means "no record reported", never "capture disabled", so do
not teach them to infer a reason the result does not carry.

`cuprum.sh.partial_output_views.project_partial_outputs` is the one consumer
outside the result classes. It reuses `stream_outputs(...).as_text(...)` rather
than reimplementing the decode, so a change to projection policy is made once.
The generic parameter is invariant because `value_or(default: T)` consumes `T`;
a static fixture in `cuprum/unittests/typing_fixtures/output_views_valid.py`
pins that a union of the two result families reaches `OutputStreams[str]` only
through `as_text`, and the negative half in `test_sh_typing_contract.py` pins
the diagnostics a wrong default or a union without projection must produce.

## Published documentation examples

`tests/behaviour/test_documentation_examples_behaviour.py` checks every fenced
code block in `README.md`, `docs/users-guide.md`, the 0.2.0 migration guide, and
`docs/scripting-standards.md`. An HTML comment on the line before each fence,
separated from it by at most blank lines, declares what kind of block it is:

- `<!-- tested-example: name -->` must precede a `python` fence. The suite
  executes that code, and the code must contain at least one `assert` that
  checks the documented outcome.
- `<!-- shell-example: name -->` must precede a `shell` fence. It is for
  commands that readers copy, such as installation, and the suite never runs it.
- `<!-- illustrative-example: name -->` may precede a fence in any declared
  language. It is for an example whose project-specific imports, external
  executables, or side effects make execution unsuitable for the documentation
  gate. The document must state why each illustrative example is excluded in a
  bullet that names the example and gives a reason; the suite rejects an
  illustrative marker that no such bullet covers.

A fence with no marker, or with a marker for the wrong kind of block, fails the
suite. That way a Python example cannot be marked as a shell example to avoid
being run, and an illustrative example has to justify its exclusion in the
document itself.

Separately, the contract tests that assert on documentation prose read whole
sections through `tests/helpers/markdown.py::extract_markdown_subsection`,
which returns a section body up to the next heading of the same or a higher
level. That boundary is fence-aware: a `#` line inside a fenced code block is
comment or shell syntax, not a heading, and does not close the section. Before
that, such a line truncated the section silently, and the contract failed as a
*missing clause* — pointing whoever read the failure at the prose rather than
at the extractor. A section whose extracted length looks wrong is worth
checking against that helper first.

### CmdMox-backed documentation examples

The Plumbum CmdMox recipe under `### Migrate from Plumbum` in
`docs/users-guide.md` runs real Cuprum commands through CmdMox's `PATH` shims.
See [Published documentation examples](#published-documentation-examples) for
the example marker contract. The recipe's `cmd-mox==0.3.0b1` dependency is
declared only in `[dependency-groups] dev` in `pyproject.toml`; it is not a
Cuprum runtime dependency and has no transitive Cuprum pin. Run the
CmdMox-backed examples with the uv-managed development interpreter on `PATH` (as
`uv run` does), for example
`uv run pytest tests/behaviour/test_documentation_examples_behaviour.py -k plumbum`.

On CPython 3.12, CmdMox's symlinked POSIX shim puts its `cmd_mox` directory on
`sys.path` before its bootstrap runs, so a standard-library import can resolve
`platform` to `cmd_mox/platform.py`. The recipe passes `PYTHONSAFEPATH=1` in
`ExecutionContext.env` as a temporary mitigation for
[`leynos/cmd-mox#425`](https://github.com/leynos/cmd-mox/issues/425); remove it
once the upstream fix is released and the example passes under CPython 3.12
without the variable. CmdMox's `Invocation` does not record `cwd`, so the
recipe proves configured `cwd` through a public `ExecEvent` `plan` event and
actual `cwd` through a separate real-child passthrough witness; the limitation
is tracked as
[`leynos/cmd-mox#544`](https://github.com/leynos/cmd-mox/issues/544). After
beta4 is published, move the `cuprum` and `cmd-mox` pins in the tested PEP 723
script and any CmdMox dependency pin to released artefacts, then rerun and
requalify the examples.

## Scope manager lifecycle

`scoped()` validates and stores its configuration when constructed. Each `with`
entry reads the active context and derives fresh allowlist, hooks, environment,
catalogue, bindings, and timeout policy from it. A manager may be reused
sequentially, nested, or across async tasks without carrying a prior entry's
policy into the next one.

`context/state.py` owns the context-local immutable stack of `(manager, token)`
entries and their token operations. Entries must exit in last-in, first-out
(LIFO) order in the context where they were entered. An out-of-order or
foreign-context exit raises `RuntimeError` without changing the active state.
Nested `with` blocks using the same manager exit in Python's normal LIFO order;
callers should not invoke `__enter__()` or `__exit__()` manually. Python does
not pass an entry handle to `__exit__()`, so a direct call cannot identify one
of several nested entries of the same manager. `scoped()` emits structured
debug records for entry and successful exit, and a warning record for a
rejected exit. These records include the transition, outcome, restriction state
and allowlist cardinality, but never the manager or restoration token.
`allow()` remains the explicit way to widen an allowlist.

Registration handles have a different lifecycle. Factories such as `allow()` and
`before()` install their derived context when the handle is constructed;
`detach()` restores the captured context once. A `scoped()` manager stores only
configuration at construction and applies it when entered.

## Boundary compilation selections

[`scripts/boundary_compile.py`](../scripts/boundary_compile.py) defines named
test selection only for the disposable copied-workspace regression fixture.
Production boundary verification calls `_compile` without `CompileTargets`,
retaining full target and feature coverage. The fixture may select named
integration-test targets after validation; a target name cannot be empty or
select Cargo flags. Do not use named selection to narrow production
verification or other safety evidence.

## GitHub Actions runners

Repository-owned Linux build and test jobs run on Ubicloud managed runners.
Everything else runs on GitHub-hosted runners. Ubicloud offers Linux only, and
a job that sleeps, calls an API, or publishes an artefact somebody else built
gains nothing from a metered build slot.

The `UBICLOUD_RUNNERS` repository Actions variable switches the Ubicloud lanes.
Unset or `on` changes nothing. `off` sends every lane in Table 1 to its
GitHub-hosted arm. The toggle is the first term of the lane's guard
(`vars.UBICLOUD_RUNNERS == 'off' || <fork or Dependabot test>`), so the fork
and Dependabot terms still decide those pull requests. `coverage` takes the
same term in its sccache backend and its credentials step, so a lane that lands
hosted does not demand a proxy it does not have.
`tests/helpers/ci_placement.py` reads the toggle through, so the placement
contracts describe the owned arm. This repository's PR CI does not exercise
`off`.

Table 1: GitHub Actions jobs, workflows, and runners

| Job                       | Workflow                     | Owned arm                                       | Fork arm        | Ceiling |
| ------------------------- | ---------------------------- | ----------------------------------------------- | --------------- | ------- |
| `lint-test`               | `ci.yml`                     | `ubicloud-standard-2`                           | `ubuntu-latest` | 45      |
| `typecheck-test`          | `ci.yml`                     | `ubuntu-latest`                                 | `ubuntu-latest` | 45      |
| `extension-tests`         | `ci.yml`                     | `ubicloud-standard-2`                           | `ubuntu-latest` | 45      |
| `coverage`                | `ci.yml`                     | `ubicloud-standard-2`                           | `ubuntu-latest` | 65      |
| `benchmark-ratchet`       | `ci.yml`                     | `ubicloud-standard-2`                           | `ubuntu-latest` | 60      |
| `verify-wheel-install`    | `build-wheels.yml`           | `ubicloud-standard-2` (not on a push to `main`) | `ubuntu-latest` | 20      |
| `changes`                 | `ci.yml`                     | `ubicloud-standard-2`                           | `ubuntu-latest` | 10      |
| `coverage-upload`         | `coverage-main.yml`          | `ubicloud-standard-2`                           | none            | 65      |
| `loom-smoke`              | `ci.yml`                     | `ubuntu-latest`                                 | none            | 10      |
| `workflow-harness`        | `benchmark-gate-harness.yml` | `ubuntu-latest`                                 | none            | 30      |
| `loom`                    | `loom.yml`                   | `ubuntu-latest`                                 | none            | 30      |
| `verus`                   | `rust-boundaries.yml`        | `ubuntu-latest`                                 | none            | 20      |
| `extended`                | `rust-boundaries.yml`        | `ubuntu-latest`                                 | none            | 45      |
| `extension-tests-windows` | `ci.yml`                     | `windows-2022`                                  | none            | 20      |
| `check-version`           | `release.yml`                | `ubuntu-latest`                                 | none            | 10      |
| `attest`                  | `release.yml`                | `ubuntu-latest`                                 | none            | 10      |
| `publish-pypi`            | `release.yml`                | `ubuntu-latest`                                 | none            | 20      |
| `draft-release`           | `release.yml`                | `ubuntu-latest`                                 | none            | 10      |
| `publish-release`         | `release.yml`                | `ubuntu-latest`                                 | none            | 10      |
| `build-native-wheels`     | `build-wheels.yml`           | `${{ matrix.os }}`                              | none            | 45      |
| `native`                  | `rust-boundaries.yml`        | `${{ matrix.os }}`                              | none            | 20      |
| `lifecycle`               | `macos-lifecycle.yml`        | `macos-latest`                                  | none            | 20      |

`typecheck-test` runs Python 3.13, 3.14 and 3.15, none a required context, and
every leg takes `ubuntu-latest` on every event, a push to `main` included. The
required interpreter, 3.12, runs in the `coverage` job, which also runs
`make typecheck`. `verify-wheel-install` writes no cache, so a push to `main`
sends it to `ubuntu-latest` too; a release tag push is not a push to `main` and
keeps the Ubicloud arm.

The hosted rows are hosted for a reason, not by omission. `loom-smoke` is a
cheap gate job that gates no required check; `workflow-harness`, `loom`, and
`extended` run only on a schedule or a dispatch; `lifecycle` is the advisory
macOS leg described [below](#the-macos-process-lifecycle-leg); and
`rust-boundaries.yml`'s verifier lanes stay on GitHub-hosted Linux by this
repository's own decision. Placing `verus` or `loom-smoke` on the paid lane is
a separate question needing its own measurements.

A job that a paid lane waits on runs on the paid lane too, however trivial its
work. `changes` is a five-second paths filter, but `benchmark-ratchet`, a
required check, needs it. On the GitHub-hosted lane it sat queued for 46
minutes on 2026-09-23 (run 35904789287) while later runs' Ubicloud jobs
started, and the pull request waited with it. `tests/test_ci_gate_placement.py`
holds the rule: no Ubicloud job may need a GitHub-hosted one.

`ubicloud-standard-2` (2 vCPU, 8 GB, Ubuntu 24.04 amd64) is the default shape
and the only self-hosted label registered in `.github/actionlint.yaml`.
Escalating a job to `ubicloud-standard-4` requires recorded evidence from at
least three warm runs: peak memory above roughly 6 GB, or the larger shape
reducing billed minutes, or removing the job from the critical path. Because
Ubicloud bills per runner-minute at a rate proportional to vCPU count, a
perfectly parallel job costs the same on either shape and a partly serial job
costs more on the larger one.

`benchmark-ratchet` moved down from `ubicloud-standard-4`. It compares each
scenario's within-run `rust_mean / python_mean` ratio between the baseline and
the candidate, so runner speed cancels out of the comparison and the job needs
neither a fixed nor a larger shape.

`lint-test` moved onto the paid lane. It is a developer-blocking gate that
compiles real work: Whitaker, clippy under two toolchains, a Windows
cross-target check, and Nixie. Six runs measured it at 198 to 292 seconds on
four GitHub-hosted vCPU, with a queue that was two to three seconds five times
and 154 seconds once; the same run queued every hosted lane 77 to 164 seconds
while its Ubicloud neighbours queued 18 to 37. The case is that tail. Ubicloud
vCPU are not GitHub vCPU, so the Ubicloud figure is expected to be higher than
the hosted range, and the arm is judged on its third warm run rather than its
first. Its required check context is the bare job id, which no runner label
spells, so the move renames nothing.

The native-wheel matrix keeps its platform runners. Ubicloud has no Windows or
macOS capacity, and its Linux legs build inside manylinux containers and under
QEMU emulation. The two Linux legs are also the one place a placement change
would cost more than it looks: GitHub spells matrix values into the check name,
so `build-wheels / build-native-wheels (ubuntu-latest, …)` appears verbatim
twice in the `main-required-checks` ruleset, and nine steps in that job are
guarded on `startsWith(matrix.os, 'ubuntu')`, which an expression would switch
off. Moving either leg is a ruleset edit and a guard rewrite, not a label
change.

### The fork arm

A pull request from a fork cannot obtain an Ubicloud runner, so every
fork-reachable lane selects its runner by event. A pull request Dependabot
opened takes the same hosted arm: hosted minutes cost nothing on a public
repository, and Dependabot opens many pull requests, which therefore build
cold. The expression tests the pull request's author, not `github.actor`,
because the actor is whoever triggered the run, so a person pushing to a
Dependabot branch would flip the runner:

```yaml
runs-on: >-
  ${{ (github.event.pull_request.head.repo.fork
  || github.event.pull_request.user.login == 'dependabot[bot]')
  && 'ubuntu-latest' || 'ubicloud-standard-2' }}
```

The `coverage` lane's credentials-step guard and its sccache `backend` use the
same condition, so a Dependabot pull request on the hosted arm skips the
credentials action (which fails closed without a proxy) and compiles cold into
a directory nothing saves.

Keep the continuation at the same indent. A continuation indented one level
deeper keeps its line break inside the folded scalar and puts a newline in the
middle of the expression; GitHub evaluates the broken value anyway, so a green
run proves nothing and `test_placement_expressions_parse_to_one_line` is what
catches it.

Reachability is a property of the triggers, not of the file. `build-wheels.yml`
declares only `workflow_call`, and its Ubicloud job, `verify-wheel-install`, is
as exposed as the rest because `ci.yml` calls it on every pull request. A
called workflow inherits its caller's `github` context, so the expression above
works unchanged there: on the tag-push caller `github.event.pull_request` is
null and the Ubicloud arm is selected. `coverage-upload` carries no fallback
because `coverage-main.yml` triggers only on a push to `main` and a dispatch,
neither of which a fork can cause.

The fork arm runs cold, and that is the accepted price. Every cache key carries
`runner.environment`, which renders `github-hosted` on the fork arm and
`self-hosted` on the owned one, so the two arms read different scopes. No
writer changes: every key-family save step is guarded on a push to
`refs/heads/main`, which is never a fork, so the fork arm restores and never
publishes. Since `lint-test` moved, the one `github-hosted` family still
written is the Loom model family, which `loom.yml` saves only on its scheduled
runs on `main`; `loom-smoke` restores it on a pull request, a fork's included,
and never saves it.

`lint-test` therefore no longer saves the Cargo registry. On its owned arm it
renders the same `self-hosted` family `extension-tests` writes, and one writer
per family is the invariant `test_each_cache_family_has_exactly_one_writer`
holds. It still restores that archive; the registry holds the resolved
dependency graph, which is the same content either job would have published.

### Ceilings

Every job that declares `steps` declares `timeout-minutes`, so a wedged runner
cannot bill for GitHub's six-hour default. The rule is keyed on declaring steps
rather than on carrying an Ubicloud label, because once a label is an
expression "an Ubicloud lane" is a property of the event, and a rule keyed on
the label would stop applying on exactly the arm that hangs.

Jobs that declare `uses:` are exempt and must declare no ceiling: GitHub rejects
`timeout-minutes` on a reusable-workflow caller, so placing a job and bounding
it are separate ideas and the bound lives in the callee. Cuprum's four callers
all call workflows whose own jobs are bounded by the rule above.

### The actionlint registry

`.github/actionlint.yaml` registers the labels in use that are neither
GitHub-hosted nor already registered, asserted in both directions: every such
label must be covered by an entry, and every entry must cover at least one
label in use. An entry is an exact label or ends in `*`, as the estate's
`ubicloud-*` does; a wildcard stays in use while any label matches it. "In use"
is derived from every job in the estate, reading both arms of a conditional and
every matrix runner entry, minus the named frozen set of GitHub-hosted labels in
`tests/helpers/ci_placement.py`.

The frozen set is named rather than derived from a vendor prefix on purpose. A
`ubicloud-` prefix filter agrees with the named set over today's workflows and
differs on the case that matters: it would silently exempt a second paid
provider's labels from the registry question altogether. A subset assertion
would miss a stale registration, which is the other half of the equality.

### The placement reader

`tests/helpers/ci_placement.py` is the one reader of `runs-on` in the test
suite. Its scope is deliberately narrow: it models the three shapes this
repository declares, a literal label, the fork fallback, and a matrix key
resolved through its `include` entries, and refuses everything else by name.
Every contract that asks where a job runs, whether it runs, or what label it
resolves to goes through it, including the cache-family resolver in
`tests/helpers/ci_cache_families.py`, so there is one definition of a lane
rather than two that drift.

Refusal is the design, not a gap. An expression recorded as one opaque label
carries no vendor prefix, so an Ubicloud classifier drops the lane and it sits
exempt from every placement, ceiling, and registry rule while still asking for
a paid runner. `tests/test_ci_placement_reader.py` drives the reader with
synthetic declarations, because a rule parametrized over this repository's own
correct workflows passes whether or not it discriminates.

Reading is fallible, and the failure has one boundary. Every query reaches the
filesystem through `read_source` and `read_workflow` in
`tests/helpers/ci_workflows.py`, which translate an I/O error, invalid YAML, or
a document that is not a mapping into an `AssertionError` naming the file.
`tests/test_ci_workflow_loader.py` drives both against real files in a
temporary directory. The queries take workflow and job names rather than an
injected reader: their only input is this repository's committed workflows, and
the reader tests already substitute a synthetic declaration at the module seam,
so the placement logic is exercised over plain mappings without a reader
threaded through every contract.

Three layers sit above it, each answering a question the layer below cannot:

- `tests/test_ci_placement_guards.py` covers whether a job runs and which
  context properties a declaration reads.
- `tests/test_ci_placement_properties.py` generates the input space rather than
  enumerating it. Every reader defect found in review was an input nobody had
  written down, and the properties have since found one more of their own: a
  condition carrying a hyphen, such as `matrix.python-version`, was refused as
  unmodellable.
- Runner selection per event is not exercised by a test: the placement
  reader checks the declared expression's shape, and `act` cannot stand in for
  an event-level run, because it skips a job whose label it cannot map and
  exits zero.

### Cache ownership

Caching goes through `actions/cache` pinned to
`55cc8345863c7cc4c66a329aec7e433d2d1c52a9` (v6.1.0), split into its `restore`
and `save` sub-actions. Ubicloud's transparent cache intercepts that version,
so a Linux archive written on an Ubicloud runner lands in Ubicloud's store
rather than GitHub's; v4.3.0 left nothing there. Verified against the Ubicloud
console listings on 2026-09-03. The deprecated `ubicloud/cache` fork is
therefore unnecessary, and one cache action serves both lanes.

Every key is rendered once by `.github/actions/cache-keys`, which exports the
key and its restore-key prefix as environment values. A restore and its save
cannot disagree, and the rendered key is printed into the run summary so any
miss can be explained from the run alone.

| Key family | Paths                                                                                        | Key inputs                                                                                                                          | Writer                                                                                    |
| ---------- | -------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------- |
| `cargo-`   | `~/.cargo/registry`, `~/.cargo/git`                                                          | generation, OS, arch, runner environment, hash of `rust/Cargo.lock` and `rust/rust-toolchain.toml`                                  | `extension-tests`                                                                         |
| `tool-`    | `~/.cargo/bin`, `~/.local/bin`, `~/.cache/uv`, `~/.local/share/uv`, `.uv-cache`, `.uv-tools` | the above plus Ubuntu release, Python version, nextest pin, hash of `uv.lock`, `pyproject.toml`, `Makefile`, and the sccache action | `typecheck-test` (3.13, 3.14, 3.15), `coverage-main.yml` (3.12), `extension-tests` (3.13) |
| `sccache-` | `~/.cache/sccache`                                                                           | generation, OS, arch, runner environment, Ubuntu release, run identifier                                                            | `typecheck-test`, `lint-test`, and the other compiling jobs                               |

Compiler-cache writers remove the unused preinstalled Android SDK and .NET
installation before their first cache operation. The cleanup step in
`.github/workflows/ci.yml` and `.github/workflows/loom.yml` is guarded by
`runner.os == 'Linux'` and removes `/usr/local/lib/android` and
`/usr/share/dotnet`. It runs in `lint-test`, `typecheck-test`,
`extension-tests`, `benchmark-ratchet`, and `loom`, without changing runner
selection. `tests/test_ci_free_disk.py` enforces one cleanup step per writer,
both removal paths, the Linux guard, and placement before the first cache
operation.

Four rules hold that table together, each with a contract test:

- **One owner per path.** No two cache steps in a job list the same path.
- **One writer per key per lane.** Saves are guarded by
  `github.event_name == 'push' && github.ref == 'refs/heads/main'`. Pull
  requests restore and never save, so they cannot race for a key they are not
  trusted to publish. Every key carries `runner.environment`, so the two lanes
  render different values and a key named in both has one writer on each side.
- **Restore before work.** Every restore precedes the first install, build, or
  test step in its job.
- **No `target` archive.** See below.

`coverage-upload` runs on the same push to `main` as `typecheck-test` and
restores the tool archive without saving it, which is why `coverage-main.yml`
repeats ci.yml's `NEXTEST_VERSION`, `CACHE_GENERATION`, and `UBUNTU_RELEASE`; a
contract test pins the equality.

Compiled tools carry the runner environment and the Ubuntu release in their
key. A binary built against Ubuntu 24.04's glibc 2.39 fails on the 22.04 image.

`verify-wheel-install` builds the pure wheel and then verifies both wheels in
one job, because as two jobs they did 0.2 and 0.3 minutes of work and billed a
minute each. It caches nothing on purpose. The pure-wheel action checks the
repository out before it runs `uv build`, and that checkout would delete any
workspace-scoped restore before the build read it, and caching the uv store
there would give `~/.cache/uv` a second writer. The verification installs both
wheels into a fresh virtual environment. The pure-wheel action builds straight
into `dist/wheels-pure`, which is where the verification reads it, and the
upload exists for `release.yml`'s publish. The download step fetches only
`wheels-native-*`: asking the artefact API for this job's own upload raced the
listing and intermittently produced no pure wheel at all, so the local build
output is read instead of a round trip. After each wheel is installed, the job
runs `scripts/verify_supervised_coverage_contract.py` and
`scripts/verify_supervised_bash_contract.py` from a temporary directory, so the
installed package rather than the checkout executes supervised coverage-shaped
commands: the Python fixture covers inherited output, report formats,
staleness, missing and empty rejection, exit mapping, and timeout cleanup; the
bash fixture covers the refined issue's allowlisted shell command with
inherited streams on ordinary exit and timeout. Separate temporary files
capture the caller's two descriptors so a misplaced stderr marker fails the
probe. The Bash timeout case requires a fresh report and a sessioned worker
that has already stopped when the call returns. Neither probe needs a
caller-side sweeper.

Installed tools use the parent `~/.local/bin` cache path. Do not cache the
terminal `~/.local/bin/sccache` file: a restore creates an empty directory at a
missing mount point, and the installer then cannot replace it with an
executable.

Jobs that install dependencies through Make also cache the workspace's
`.uv-cache` and `.uv-tools` directories. The `Makefile` pins `UV_CACHE_DIR` and
`UV_TOOL_DIR` to that worktree-local pair, so uv's standard `~/.cache/uv` and
`~/.local/share/uv` directories stay empty for those commands. Both are cached
anyway, because the shared coverage action and `uv build` do use uv's defaults.

### `target` is deliberately never cached

No job in this repository archives `target`, `rust/target`, or
`target/${BUILD_PROFILE}`. That is a deliberate estate-wide rule, not an
oversight, and a contract test enforces it.

sccache is the single owner of compiler output for every build shape. The
repository produces six: the objects the lint gate's Clippy step builds through
the dev-fast route's linker and parallel frontend, the ordinary debug objects
the test gates build, the release objects the benchmark gate builds, the
`-C instrument-coverage` objects the coverage gate builds, the `--cfg loom`
objects the model checks build, and the modern-stable objects built with Rust
1.99.1. sccache hashes the compiler flags into its cache key, so the shapes do
not collide. They do not share one store, though: the coverage lanes use the
`gha` backend and the other Rust lanes keep the directory backend. Run
33677926269, from before Cranelift was disabled on 14 November 2026, recorded
zero non-cacheable compilations with the cranelift-built Whitaker lints, and
Whitaker's instrumented coverage build reports the same.

A `target` tree, by contrast, is invalidated by any source change, so its
archive is rewritten far more often than the registry it would sit beside and
carries stale intermediates the next run discards. Two shapes would also need
two trees, and a tree built under one set of flags poisons a run using another.

Concretely, this means:

- both shared actions are pinned to a revision that archives no `target` tree
  of its own, so the rule holds even if a caller ever switches back to
  `cache-provider: github`; they still run with `cache-provider: external` in
  every job, which leaves the registry archive to the caller as well;
- the native and manylinux wheel builds cache pip and the Cargo registry but
  not `rust/target`.

The wheel legs are a **documented exception** to the rule that every expensive
build has a compiler cache. sccache does not reach inside the manylinux
container that `maturin-action` builds in, and the Windows and macOS legs run
on GitHub-hosted runners with their own cache service, so dropping
`rust/target` leaves those five legs with no compiler cache at all. That is
accepted rather than fixed: their cold duration in run 33752095108 was 47 to
110 seconds each, which bounds the cost, and re-introducing a `target` archive
to save part of it would reintroduce the ownership problem the rule exists to
prevent. Revisit only if a wheel leg becomes a critical-path gate.

### The compiler cache

Cuprum runs the local-directory backend as a deliberate A/B against Whitaker,
rstest-bdd, and Netsuke, which use the GitHub Actions backend with the
credential re-export; the warm-run comparison of hit rate, restore and save
seconds, and write errors decides the estate default.

`.github/actions/setup-sccache` pins the release version, the archive SHA-256,
and the SHA-256 of the executable inside it. A restored `~/.local/bin/sccache`
is reused only when its digest equals that pin; anything else is replaced from
the verified archive. The tool archive is writable by any job that saves it and
the binary becomes `RUSTC_WRAPPER`, so being executable is not evidence of
provenance. Bumping the version or digest inputs therefore also replaces a
stale cached binary, and changes the tool cache key.

The action binds exactly one store, chosen by its `backend` input, and the two
are never combined, because sccache prefers whichever it finds configured first
and reports a plausible hit rate either way:

- `local`, the default, exports `SCCACHE_DIR=~/.cache/sccache` and a 4 GB
  `SCCACHE_CACHE_SIZE`, sized to hold two build shapes. The caller archives the
  directory through `actions/cache`. Every lane uses it except the two coverage
  lanes. For the GitHub-hosted `loom`, and for every fork arm, the Actions
  cache service really is GitHub's and would compete with the Windows and macOS
  lanes for the per-repository quota.
- `gha` exports `SCCACHE_GHA_ENABLED=true`, plus `SCCACHE_GHA_VERSION` when
  the optional `namespace` input names one, and its install step publishes the
  selected store as the `backend` output that the evidence record compares with
  the store the server reports. The namespace is a fixed identifier, so two
  build shapes sharing the repository's store cannot collide, and the action
  refuses one with the `local` backend. The store is for an Ubicloud lane that
  has already run `export-ubicloud-cache-credentials`, which republishes the
  runner's cache-proxy address and token through `GITHUB_ENV` and clears
  `ACTIONS_CACHE_SERVICE_V2`, so sccache reaches Ubicloud's proxy instead of
  GitHub's v2 results service. The step fails closed when `ACTIONS_CACHE_URL` or
  `ACTIONS_RUNTIME_TOKEN` is empty: a server started without them caches the
  whole build to a directory that dies with the runner and stays green. Only
  `ci.yml`'s `coverage` and `coverage-main.yml`'s `coverage-upload` use it, and
  a contract requires the credentials step ahead of the setup step in both.
  `coverage` is fork-reachable, so it passes
  `${{ github.event.pull_request.head.repo.fork && 'local' || 'gha' }}` and
  guards the credentials step with `!github.event.pull_request.head.repo.fork`:
  the fork arm runs GitHub-hosted, where there is no proxy and the credentials
  action fails closed.

An unknown backend fails the step before anything is exported.
`tests/test_ci_setup_sccache_action.py` runs the step's own shell for each case
and asserts the exit status and the exported variables.

The action also starts the server, as its last step, and that start is
fail-open. The server's first act is to probe its cache backend, and on
Ubicloud that probe intermittently outlasts sccache's fixed 10 s startup
timeout, which used to fail the whole job at a bare `sccache --zero-stats`. The
timeout is settable only through the config file `SCCACHE_CONF` names, so the
step writes one with `server_startup_timeout_ms = 60000` and exports it. If the
server still does not start, the job compiles with plain rustc: the step
succeeds, clears `RUSTC_WRAPPER` (an empty value counts as unset for Cargo),
and leaves four stable signals. They are the annotation
`::warning title=sccache-fallback::`, the run-page line
`sccache: FALLBACK (cache disabled for this job)`, the `status` output set to
`fallback` (`started` otherwise), and the empty wrapper. The annotation title
and the summary line are what `~/docs/bin/sccache-fallbacks.py` searches for,
so renaming either is a contract change.

Workflows therefore carry no separate step that starts or zeroes the server.
Every call gives the setup step `id: sccache`, and every
`Record compiler-cache effectiveness` step is guarded on
`steps.sccache.outputs.status != 'fallback'`. With no server,
`sccache --show-stats` prints empty default statistics instead of starting one,
so the guard keeps the report from describing a job that never used the cache.
The command that does start a server when none is running is
`sccache --zero-stats`, so the start step treats a failing `--zero-stats` as
the same loss and falls back rather than failing the job.
`tests/test_ci_setup_sccache_server_start.py` runs the start step against a
fake binary and asserts each signal, and that the server process itself sees
the 60 s `SCCACHE_CONF` rather than only `GITHUB_ENV`.
`tests/test_ci_setup_sccache_lifecycle.py` holds the order (the start is the
last step, after the install) and that the server process sees what the install
exported. `tests/test_ci_compiler_cache.py` asserts the setup-step id, the
absence of a workflow-level start or zeroing step, and the per-job report guard.
`tests/test_ci_statistics_guard.py` finds every step that runs `--show-stats`
in any workflow, by the command rather than a step name, and requires the guard
as one `&&` term of a condition with no `||`.

Each start also logs one bounded line: `metric setup-sccache.server=started`,
or one of three failures. A server left from an earlier step is stopped first,
because it holds the backend it bound then. On a fresh runner there is none and
`sccache --stop-server` exits 1 with "couldn't connect to server", the expected
case, so the start carries on. Any other stop failure means a server may still
be running with the old configuration, which would silently defeat the 60 s
timeout and the chosen backend, so it logs
`metric setup-sccache.server=stop-failed`, prints what sccache said, and takes
the fallback without attempting a start. The stop is bounded at 30 s
(`SETUP_SCCACHE_STOP_TIMEOUT` overrides it, which the tests use) when a GNU
`timeout` exists, because sccache's shutdown client has no read timeout and a
server that never answers would otherwise block the job; a timeout is a failed
stop. `start-failed` is a server that would not start, and `zero-stats-failed`
is one that started but whose `--zero-stats` then failed. The three failures
share the `sccache-fallback` title and the run-page line, so one detector
counts all of them, and differ in warning text and metric value so a maintainer
can tell which operation failed. A count can be taken from the logs with the
same estate convention as `setup-rust`'s `metric setup-rust.sccache.server=`
line. `test_ci_setup_sccache_server_start.py` snapshots the log, run-page line,
outputs and wrapper for all four outcomes, and tests the expected no-server
stop, a stop that succeeds and an unexpected stop error, so a wording change to
a search key is a reviewed diff.

The `sccache-` key names the run rather than the content it holds. A compiler
cache depends on the source that was compiled, which no lockfile hash captures,
so a content-addressed key would hit forever and absorb nothing new. Each
writing run publishes a fresh entry seeded from the newest entry its prefix
matches, and the save therefore carries no cache-hit guard.

The key also names the interpreter and the build shape, so there is one family
per compile shape and one writer for each:
[CI cache ownership](ci-cache-ownership.md) lists them and records the
measurement that forced the split, and
[CI compiler-cache evidence](ci-compiler-cache-evidence.md) records the bounded
per-job observations that the backend experiment reads. In outline,
`extension-tests` writes the 3.13 unoptimized family, each `typecheck-test` leg
that runs a suite writes its own interpreter's, `benchmark-ratchet` writes the
3.13 release family, and `lint-test` writes the dev-fast lint family, which
moves to the Ubicloud lane with it. The instrumented coverage shape has no
family: both coverage lanes use the `gha` backend described above, so there is
no archive for a job to publish. The scheduled `loom.yml` job writes its
separate model family only on `refs/heads/main`, and stays on the GitHub-hosted
lane because its writer does, while manual dispatches and `loom-smoke` restore
it without saving. Apart from that Loom family, a fork's pull request reads a
`github-hosted` scope that nothing writes, so it compiles cold.

The writer has to be a job that actually compiles, or the rolling generation
freezes: it would restore the previous entry and republish it unchanged
forever, never absorbing a new object while still reporting hits. That is not
hypothetical. The writer was briefly the 3.13 interpreter leg, which the
deduplication had just reduced to a typechecker.

Every job that compiles Rust installs the wrapper and reports its counters:
`lint-test`, `extension-tests`, `coverage`, `benchmark-ratchet`,
`coverage-upload`, and every `typecheck-test` leg. The matrix runs 3.13, 3.14
and 3.15 on hosted runners; the 3.12 suite runs in the `coverage` job and
`extension-tests` runs the native boundary on 3.13, so no leg is gated by
`python-suite`, and every leg compiles on every event. A job that installs
sccache and then reports zero compile requests looks exactly like one whose
`RUSTC_WRAPPER` never reached the compiler, which is a failure this repository
has already had, and a leftover `matrix.python-suite` guard would now skip its
step outright, because no leg declares the key. Each job zeroes the counters
before its build and writes `sccache --show-stats`, plus the JSON form, into
the step summary afterwards. The probe is not masked with `|| true`: a compiler
cache that cannot report is a broken compiler cache, and a job reporting zero
compile requests is a failed integration rather than a cold cache. Run
33748907011 recorded exactly that for `lint-test`, whose wrapper never reached
the clippy and Whitaker builds; it now uses the same checksum-verified
installer as the rest.

Cuprum's Ubicloud cache listing was empty before this migration, because
`benchmark-ratchet` was its only Ubicloud job. Check the first `main` run's
entries with `ubi gh leynos/cuprum list-cache-entries` to confirm the archives
land in Ubicloud's store rather than GitHub's.

#### Compiler-cache evidence tooling

The backend experiment records what each bracketed compile step measured rather
than trusting a green job. The tooling lives in small responsibility-split
modules: `scripts/compiler_cache_schema.py` owns the closed vocabularies, the
pure classifiers, and the ok/degraded/noncompliant record state,
`compiler_cache_probe.py` is the only code that runs `sccache` and `rustc` (its
reads return typed results and take an injected process runner),
`compiler_cache_record.py` assembles one record from an already-read
observation bundle, `compiler_cache_evidence.py` is the checked-in script entry
and import facade, `compiler_cache_commands.py` is the command edge (snapshot,
mark, record, `CommandResult` outcomes, and the `WriterEdge` seams),
`compiler_cache_snapshots.py` captures and reads snapshots,
`compiler_cache_observations.py` classifies and groups observations,
`compiler_cache_pairs.py` pairs control and candidate observations and decides
provenance comparability, `compiler_cache_families.py` computes each family's
statistics, `compiler_cache_records.py` owns the filesystem and JSON boundaries,
`compiler_cache_validation.py` validates each record against the versioned
schema (exact keys, closed vocabularies, finite numbers) and raises
`InvalidEvidenceError` on a violation, `compiler_cache_jobs.py` parses GitHub
job timestamps and joins records to jobs API entries through the declared name
template, returning `unknown` for a missing or ambiguous match,
`compiler_cache_cost.py` turns whole-job seconds into the family-scoped cost
view, `compiler_cache_summary.py` evaluates the predeclared gate, and
`compiler_cache_report.py` owns the command line and Markdown view.
`docs/ci-compiler-cache-evidence.md` is the contract.

The composite action runs the writer by file path, so it sets `PYTHONPATH` to
the workspace root; without it Python puts `scripts/` on `sys.path` and the
`scripts.compiler_cache_*` imports fail while `continue-on-error` keeps the job
green. `tests/test_ci_compiler_cache_execution.py` runs the writer that way
from another directory as a regression guard. The record carries the runner
class (`runner.environment`), so the Ubicloud lane and the fork fallback can
never be paired as if one cache backend explained their difference.

The workflow-contract helpers that keep this wiring honest are also shared test
support: `tests/helpers/ci_expressions.py` tokenizes and evaluates the workflow
expression subset, `ci_expression_arms.py` reads a two-arm
`condition && 'a' || 'b'` value, `ci_cache_wiring.py` holds the
wrapper/namespace/privileged-workflow rules, and `ci_compiler_gate.py` scripts
observations for the gate arithmetic. Keep workflow facts in those helpers
rather than adding another parser to a test module.
`tests/helpers/ci_compiler_evidence.py` holds the sccache documents, the fake
probe and the valid record fixture those contracts share, and `reader_families`
in `tests/helpers/ci_cache_families.py` resolves the family a restore step
reads so it can be joined to a writer.

### Test selection

`PYTEST_TARGETS` in the `Makefile` is what `make test` and CI's
`typecheck-test` job collect. It is a list of glob patterns, not a directory
sweep, so a test module that matches no pattern is simply never named. The
`test-python` recipe loops over the patterns in `PYTEST_INDIVIDUAL_TARGETS`, and
`[ -e "$1" ] || continue` skips any whose first expansion does not exist.
`PYTEST_GROUPED_DESELECT` excludes grouped modules from those individual runs.
Nothing reports a missing expansion: the loop exits zero having run only the
modules its patterns named, and the contracts inside the module can regress
unnoticed.

After the per-pattern runs, one grouped pytest invocation runs the existing
paths from `PYTEST_GROUPED_TARGETS`, selected through
`PYTEST_SELECTED_TARGETS`. This lets grouped modules share session-scoped
builds without also running in each per-pattern invocation.

Absent from this suite is not the same as absent from CI. The `coverage` job
runs a bare `pytest` from the repository root through an out-of-repo composite
action, with no path arguments, so it collects essentially the whole tree —
including modules this selector omits. A module missing from `PYTEST_TARGETS`
therefore still executes there and still gates the merge. What it loses is the
fast local loop and the default pull-request suite.

Issue #499 found seven such modules under `tests/` — they matched neither
`tests/test_ci_*.py` nor the explicitly named `tests/test_native_sdist.py` —
and pull request #488 hit the same problem with four more. The rule that keeps
it from recurring is:

**Every root-level `tests/test_*.py` module is named by `PYTEST_TARGETS` or by
`ACT_SCENARIO_TARGETS`, or is recorded in the exception table of
`tests/helpers/suite_selection.py` with the target that collects it and the
reason the exclusion is intended.**

The two fixes, in the order to try them:

1. Rename the module into the `tests/test_ci_*.py` selector. This is what
   #499 and #488 did, and what the selector's name already promises: it is the
   CI contract suite.
2. Add the module to `PYTEST_TARGETS`. Use this when the module is not a CI
   contract — a module about the Rust build, say — so the `test_ci_` name would
   misdescribe it.

The exception table starts empty; an entry there is a deliberate decision that
a module is collected elsewhere, never a way to silence the guard. If a module
is genuinely collected by another target, name that target and the workflow
that runs it.

`tests/test_ci_test_selection_contract.py` enforces the rule, and it fails with
a message naming each uncovered module and both fixes rather than reporting
only that something is wrong. Whether the machinery *can* fail is a separate
claim, and it is driven against seeded faults in
`tests/test_ci_selection_guard_controls.py` — a guard whose assertions all pass
on a healthy tree is not shown to refuse anything until something is fed to it
that it should refuse. The two modules were one until the pair crossed the
400-line limit; the seam is the kind of claim, not the helper being read. The
enumeration and the exception table live in `tests/helpers/suite_selection.py`,
which sits beside the code that validates each exemption's claim. Other
contracts read the Makefile through `tests/helpers/makefile.py`, which parses
it with the pinned `makeutil` binary: a regex over the source can miss a
continuation or read a comment as an assignment, and either mistake shrinks the
selector to a set that makes every coverage assertion pass for the wrong
reason. That reader is split on the family's usual seam.
`tests/helpers/makeutil.py` owns the process — running the parser, and
reporting the ways a process fails — while `tests/helpers/recipe_read.py` owns
how a target's recipe text is read, and `makefile.py` owns `make`'s own
semantics for the document the parser returns: which assignment wins, how
continuations collapse, and how `$(VAR)` references resolve. `makefile.py`
re-exports `recipe_of` and `recipe_tokens` from `recipe_read.py`, so a caller
keeps one import for the whole reader.

That reader exposes its process boundary rather than reaching for the ambient
tool. `makeutil_document` takes a `root` and a `runner`, so a test supplies the
working directory and the parsed document instead of shelling out, and
`variable_expansion` and `recipe_of` take the same two arguments and pass them
through. A `FileNotFoundError` or a timeout at the process boundary becomes the
`AssertionError` the read API documents, because the alternative — leaking the
raw exception — reports a broken toolchain as if the Makefile were at fault.
`recipe_of` joins a target's recipe entries with newlines, collapsing backslash
continuations *within* an entry to one space. For a recipe entry that collapse
is the reader's own rather than `make`'s: `make` hands the backslash-newline to
the shell verbatim and lets the shell join it, so `make -n` still prints it.
The normalization is nonetheless load-bearing — `shlex` implements no line
continuation, so an uncollapsed backslash-newline would arrive as a word
containing the newline, which the shell never sees. A *variable* value is the
one case where the collapse is `make`'s own rule, so both readers apply the
same transformation and a recipe and a variable value read the same way. A
shell comment therefore ends at an uncontinued newline, so a `#` disables the
remainder of its own entry rather than every command after it, even though the
words stay in the string. That is why the text is read back with
`recipe_tokens`, which honours comment markers and quoting: commented-out text
contributes no tokens and cannot satisfy a check, and a substring test cannot
tell a live recipe from a commented-out one.

The rest of the reader family is split the way the questions are.
`tests/helpers/ci_documents.py` operates on text and on parsed documents —
`parse_document` for YAML that must be a mapping, `document_jobs` and
`narrow_steps` for the shapes beneath it, `step_inputs` and `cache_paths` for a
step's `with:` — and validates each shape it narrows, so a malformed document
fails with a named diagnostic rather than an opaque `TypeError` deep in a test.
The load-bearing distinction is `narrow_steps`: a reusable-workflow call
declares `uses:` where a step list would go and legitimately yields no steps,
while `steps:` of the wrong shape is a malformed job, and reporting the second
as "no steps" would let every "no step does X" contract over it pass having
read nothing. `tests/helpers/ci_run_scripts.py` sweeps workflows, jobs, and
steps for `run:` scripts, returning each script with the location that holds
it, and reports its own emptiness for the same reason.
`tests/helpers/ci_env_precedence.py` reads the environment a step's expressions
inherit — job values over workflow values — and reports a same-step declaration
of a variable those expressions derive from, which GitHub merges too late to
affect them.

These boundaries have their own contracts, driven with synthetic input:
`tests/test_ci_makefile_boundaries.py` for the Makefile readers and
`tests/test_ci_helper_boundaries.py` for the workflow ones. The repository-wide
contracts above read this repository's real Makefile and workflows, which is
the right way to assert what the repository does and the wrong way to test a
*reader*: every case they can express is a case the estate already satisfies,
so malformed input, refusals, and empty-input behaviour are never exercised. A
reader could stop refusing anything and every contract above it would keep
passing on a healthy tree.

The companion question — whether anything *runs* that selector — is
`tests/test_ci_suite_wiring_contract.py`. It asserts that a workflow step
actually invokes `make test-python` and that the target's recipe expands
`$(PYTEST_TARGETS)`, so a correct selector that CI never evaluates, or one
consumed by a recipe that runs a bare directory, is caught too. The first of
those resolves the step's guard against the job's matrix legs rather than
grepping the command text: a step gated on any key a pull-request leg does not
set contains the command and still runs nothing on the branch that merges. The
legs come from `tests/helpers/ci_leg_matrix.py`, and `pull_request_legs` in
`tests/helpers/ci_leg_gate.py` composes them with each step's own guard. The
two halves are separate modules because they fail differently: a module outside
the selector is a missing test reported by name against the tree, while broken
wiring leaves the tree correctly covered and CI collecting something else.

The exceptions that prove the shape are elsewhere: `ACT_SCENARIO_TARGETS` stays
out of `PYTEST_TARGETS` because the scenarios need a container runtime, and
`EXTENSION_TEST_TARGETS` stays out because the compiled extension must be built
first. Both have their own targets, `make test-act` and `make test-extension`,
and their own contracts.

The guard has a bootstrap, and it needs one because every assertion about the
selector lives in a module the selector collects. A `PYTEST_TARGETS` that had
lost `tests/test_ci_*.py` would therefore silence the guard instead of failing
it: the suite would run, the contract modules would not, and nothing would
report the difference. `make test-selection` names
`tests/test_ci_test_selection_contract.py` directly, and `make test` and
`make test-python` both depend on it, so the selector's agreement with the
module population is settled before the loop that reads it. The dependency is
also ordered rather than incidental — the bootstrap is a prerequisite, so it
completes before the selector-driven loop starts.

### Colour environment for the test gate

`make test` stops at the first failing pytest session, so one colour-sensitive
assertion hides every later session and the whole Rust suite. CPython 3.14 and
later colour `argparse` help when the environment asks for it, and an agent
harness, terminal, or CI wrapper that exports `FORCE_COLOR=1` is enough to turn
a captured help transcript into ANSI escape sequences. The coloured renderer
also consumes the backticks in a description as markup, so stripping the
escapes afterwards would not recover the plain text either.

The `PYTEST_COLOUR_ENV` prefix therefore starts all three sessions
[Test selection](#test-selection) describes — the `test-selection` bootstrap,
the individual loop, and the grouped `--dist loadgroup` run. It removes
`FORCE_COLOR`, `CLICOLOR_FORCE` and `PY_COLORS`, and exports `NO_COLOR=1` and
`PYTHON_COLORS=0`.

The two exports are not redundant. CPython reads `PYTHON_COLORS` first and it
outranks every other colour control, but an interpreter started with `-E` or
`-I` ignores it along with the rest of the `PYTHON*` family; `NO_COLOR=1`
covers those interpreters and any other tool that follows the convention.
pytest gives `PY_COLORS` the highest precedence of its own controls, so it is
unset rather than set to `0`. `CLICOLOR_FORCE` is not read by CPython or
pytest, but it is the older force-colour spelling that other tools still
honour, and removing it costs nothing.

The prefix sits outside `$(PYTEST)`, so `make test PYTEST=…` still applies it;
`make test PYTEST_COLOUR_ENV=` is the deliberate opt-out. The policy belongs to
the gate, not to the Cuprum CLI or the benchmark scripts, which keep honouring
the caller's environment for real users. `pylint-integration`, `test-act` and
`test-extension` are not prefixed: they run outside `make test`, and the
contract below pins the three sessions the gate owns. A test that replaces a
child's environment rather than inheriting it is outside the policy's reach, as
is a tool with a colour flag of its own; pin colour inside such a test with
`monkeypatch`, which also makes a direct `pytest` run independent of the
caller's environment.

`tests/test_ci_pytest_colour_contract.py` drives the real `test-python` recipe
with a stubbed `uv` and asserts the exact session sequence, the policy in each
session's environment and in a child spawned without an `env=` mapping, and the
same result when `PYTEST` is overridden on the command line.

### One execution per suite

Each suite runs once per event. The coverage job is the only place the Rust
suite executes, and no interpreter runs the Python suite both there and in the
matrix. A suite that runs twice costs runner minutes twice and gates nothing
extra.

Table 2: CI suite execution by job and interpreter

| Job                               | Python | Rust suite                     | Python suite                             | Extension |
| --------------------------------- | ------ | ------------------------------ | ---------------------------------------- | --------- |
| `coverage` (pull requests)        | 3.12   | **the only run**, instrumented | full collection                          | absent    |
| `coverage-upload` (`main`)        | 3.12   | **the only run**, instrumented | full collection                          | absent    |
| `typecheck-test` 3.13, 3.14, 3.15 | each   | none                           | `make develop`, then xdist `test-python` | **built** |
| `extension-tests`                 | 3.13   | none                           | 16 gated modules, then `make typecheck`  | **built** |
| `extension-tests-windows`         | 3.13   | none                           | 16 gated modules                         | **built** |

No matrix leg runs on Ubicloud, and none is a required context. The 3.13, 3.14
and 3.15 legs run on `ubuntu-latest`, which is free on a public repository, on
every event including a push to `main`, so each hosted leg's cache writer is
hosted too and the lane it reads on a pull request is the lane it writes. They
are not required contexts. Python 3.15 is generally available, so its leg is an
ordinary one: it asks for the minor version, enables no prereleases, tolerates
no failure and does its work on every event. The matrix builds the extension
once with `make develop` and then runs pytest under `-n auto`
(`PYTEST_WORKERS=auto`), so the workers import a finished build instead of
contending on one Cargo lock; pylint runs with `--jobs=0`.

`Run typechecker`, `Verify project interpreter` and `Run tests` all set
`UV_PYTHON` to the leg's `python-version`. The interpreter and tool caches are
shared across legs, so uv's own discovery could otherwise select a different
patch than the one the leg requested. `Verify project interpreter` then reads
`sys.version_info` from `uv run python` after `make typecheck` has built
`.venv`, and fails the leg when the environment is not the interpreter it asked
for: each leg accepts any patch of the minor version it requested.

The coverage jobs run
`cargo llvm-cov nextest --workspace --all-targets --all-features` under
`RUSTFLAGS=-D warnings`, followed by the doctest pass that `llvm-cov nextest`
skips. Three details are load-bearing:

- **Detection has to be overridden.** Cuprum's workspace lives under `rust/`,
  so the repository root has no `Cargo.toml` and the shared action would
  classify the project as Python-only and skip the Rust suite entirely. The
  jobs therefore pass `language: mixed` and `cargo-manifest: rust/Cargo.toml`.
  This is the single most fragile part of the arrangement: get it wrong and CI
  stays green while running no Rust tests at all, which is why a contract test
  pins both inputs.
- **The flags must match what they replaced.** `all-targets`, `all-features`,
  and `RUSTFLAGS=-D warnings` reproduce the uninstrumented run, so nothing
  drops out of the gate as a side effect of moving it. `doctests` covers what
  `cargo llvm-cov nextest` does not.
- **`main` runs it too.** `coverage-upload` carries the same inputs, not for
  redundancy but because it writes the ratchet baseline that pull-request runs
  compare against. A Python-only baseline would be compared against a
  Python-and-Rust candidate, and the ratchet would measure unlike quantities.

`make test` still runs both suites, which is what a contributor wants locally.
CI calls the halves separately: `make test-python` in the matrix, and the Rust
suite only through the coverage action. `make test-rust` exists for running the
Rust half alone. That half prepares Cargo state before it starts; see
[Cargo cache snapshots](#cargo-cache-snapshots) and
[ADR-0029](adrs/adr-0029-shared-build-resources-and-prepared-cargo-state.md).

Two jobs survive that look like duplicates and are not:

- **`extension-tests`** runs Python 3.13 with the compiled extension present,
  exercising the native boundary. The coverage job runs 3.12 without it, so the
  gated modules skip there; run 33752095108 logged its `rust-backend` cases as
  `SKIPPED`. The two runs execute different code. Its Windows counterpart,
  `extension-tests-windows`, runs the same gated modules against the native
  Windows boundary rather than duplicating the Linux run.
- **The 3.12 typecheck** runs in the `coverage` job, after the install, rather
  than in a matrix leg of its own. The coverage job runs the 3.12 suite, so a
  3.12 leg would only start a runner to repeat it. The move is safe because the
  typechecker stands alone: `make typecheck` depends on `build`, the dependency
  sync, and on nothing the test run produces. The `typecheck-test` legs, 3.13,
  3.14 and 3.15, keep their Python run because coverage does not run those
  interpreters.

The nextest installer is gone from this repository. Nothing here runs nextest
directly any more; the coverage action installs its own.

### The macOS process-lifecycle leg

`macos-lifecycle.yml` runs the POSIX process-lifecycle subset on
`macos-latest`. Every other Python suite runs on Linux, where procfs answers
the process-state questions macOS answers with `ps`, so behaviour that only a
POSIX host without procfs can exercise had no execution on the platform it was
written for. The immediate case was the `ps` route of
`tests/helpers/process_exit.py`; the same silence covered the process-group,
cancellation, deadline, and detached-launch promises.

The leg is advisory. Its check context is absent from the live
`main-required-checks` ruleset, because macOS arm64 runners queue for a long
time in this repository and a required leg would put that queue on every pull
request. It runs on a path-filtered pull request, a weekly schedule at
`41 5 * * 3`, and an input-free dispatch. The schedule is deliberately not the
Monday `23 4 * * 1` slot that `rust-boundaries.yml` uses, so the two
long-queueing lanes do not start together.

The job runs Python 3.13, the interpreter the coverage lane uses, and binds
`UV_PYTHON` to the same version so uv cannot select a different patch. It
installs the locked development environment with
`uv sync --locked --group dev`, then runs
`uv run python -m tests.helpers.macos_lifecycle`. It builds no Rust extension:
the leg exercises the Python backend, so the manifest fixes
`CUPRUM_STREAM_BACKEND=python` and removes any ambient
`CUPRUM_REQUIRE_RUST_EXTENSION` before pytest imports the repository conftest.
The hosted image provides `os.waitid` with `WNOWAIT`, which the zombie fixture
requires; a host without it would skip those cases, which the guard below
reports as a failure rather than a pass.

#### The selection and its guard

`tests/helpers/macos_lifecycle.py` is the single declaration. `TARGETS` names
the modules: the probe and the #720 descendant regression, then the
process-group ownership, signal, cancellation, deadline, detached-launch, and
supervised-descendant contract families. `REQUIRED_PASSING` names the seven
cases whose passing is the acceptance evidence: the three `[ps]` probe cases
and the four cancellation cases. `DESELECTED` records every case the leg does
not run, with a reason:

- The `[procfs]` parameter of each probe case skips on Darwin because there is
  no procfs to read. The `[ps]` parameter of the same case runs and is required.
- `test_the_launch_leaves_no_descriptor_behind` counts `/proc/self/fd`, which
  Darwin does not provide. A portable readiness helper is tracked in #738.
- Six supervised-descendant cases require Linux-only host facilities and are
  deselected on Darwin with that reason.
- Eighteen Rust-backend arms of `test_direct_start_ownership.py` and
  `test_pipeline_post_exit_deadline.py` need the compiled extension this leg
  deliberately does not build. The Python-backend arm of each case runs and is
  guarded.

`tests/helpers/required_outcomes.py` is an opt-in pytest plugin, loaded only by
this leg and by its controls. It fails the run for an empty selection, a
collection error, a skipped or failed phase, an xfail or xpass, a selected case
with no passing call, an unexpected or stale deselection, and a required node
ID that was not selected or did not pass. The terminal summary names each
category and the node IDs that broke it. A predicted removal that no longer
matches fails as a stale deselection, so a renamed case cannot silently shrink
the leg. The plugin refuses an xdist-distributed run, because it cannot observe
a skip in another worker; the manifest passes `-p no:xdist`.

`tests/test_required_outcomes_guard.py` drives every category with synthetic
suites and pins the difference against plain pytest.
`tests/test_macos_lifecycle_manifest.py` checks every target, deselection, and
required ID against the collection pytest produces, and that both new
root-level modules are routed by `PYTEST_TARGETS`.
`tests/test_ci_macos_lifecycle_workflow_contract.py` pins the workflow's
triggers, path coverage, runner, interpreter, locked sync, command,
permissions, and the absence of `continue-on-error`.

The first hosted run executed 141 of the 163 collected cases, with all 22
predicted deselections matching. The three `[ps]` probe cases and all four
cancellation cases passed, so the route macOS depends on ran rather than
skipped. The run exposed one test defect: an owned-group liveness assertion used
`kill(pid, 0)`, which counts an unreaped zombie as running, while Darwin
refuses a group signal whose only member is a zombie and treats the group as
settled before the host reaper collects it. The owned-group tests now use
`observe_exit` for descendant liveness and exit waits, which is what made the
second run green. That run passed all 141 selected cases in 78 seconds of test
time, in a job that took 1 minute 35 seconds once the macOS queue released it,
so the 20-minute ceiling leaves ample headroom.

The leg does not run every POSIX-gated lifecycle module. Outside its first
subset are the adjacent cancellation, transport-release, reaping, and
startup-abandonment cases: `test_pipeline_teardown_cancellation.py`,
`test_post_exit_timeout_telemetry.py`,
`test_run_no_stream_writer_settlement.py`, `test_stdin_settle_cancellation.py`,
`test_stream_exit_transport_release.py`,
`test_stream_run_owned_group_post_exit.py`, `test_wait4_process_reaping.py`,
`test_startup_abandon.py`, and `test_startup_abandon_read_failure.py`. They
exercise the same POSIX boundary, but each adds runtime and a surface that
needs its own Darwin triage. Widening the subset, and replacing the procfs-only
readiness helper, are tracked in #738.

The local command is the two commands above, run from the repository root on a
Mac. The workflow's summary step repeats the outcome and, on failure, points at
the `required outcomes guard` section of the log.

### Coverage ownership

The two coverage jobs split the work by event. `ci.yml`'s `coverage` job is the
continuous integration (CI) comparison lane: it runs on pull requests only
(`github.event_name == 'pull_request'`), compares its report against the
trusted baseline with `with-ratchet: 'true'`, and publishes nothing. It
declares no `publish-baseline` input. Its checkout sets only
`persist-credentials: false`, with no `fetch-depth`: nothing in this lane reads
Git history, and the merge-base walk that once justified full history belonged
to the CodeScene changed-line gate, which no longer runs in this lane.

`coverage-main.yml`'s `coverage-upload` job owns both things the CI lane leaves
out — the ratchet baseline publication and the only CodeScene upload — and it
runs on `push` to `main` and on `workflow_dispatch`. The dispatch is needed
because Dependabot's automerge fires no push: a merge made with the automerge
workflow's `GITHUB_TOKEN` starts no `push` workflow, so an automerged change
reaches this job only when someone dispatches it. Runs share the concurrency
group `coverage-main-${{ github.ref }}` with `cancel-in-progress: false`,
because a cancelled publisher abandons both its upload and its baseline write.
For triggered runs, push and dispatch, that means one publisher at a time and
the latest trigger winning the pending slot. GitHub keeps one pending run per
group, though, so a dispatch that replaces a pending push leaves the baseline
one commit behind until the next push to `main` publishes. A manual "Re-run
jobs" on an older run is outside that ordering: it is an operator action that
republishes that older commit's coverage and baseline until the next push
supersedes it. The properties worth pinning are these:

- **Publication has two guards.** The `publish-baseline` dispatch input is a
  boolean defaulting to publishing, so a dispatch carrying an automerged change
  advances the baseline, and the expression additionally requires
  `github.ref == 'refs/heads/main'`. That ref check exists because the `push`
  trigger is restricted to `main` but `workflow_dispatch` is not:
  `gh workflow run coverage-main.yml --ref some-branch` would otherwise publish
  that branch's coverage as the authoritative baseline.
- **The upload is guarded to `main` too.** A step with the id
  `codescene-token` runs only
  `echo "available=${{ secrets.CS_ACCESS_TOKEN != '' }}" >> "$GITHUB_OUTPUT"`,
  and the upload's guard is
  `steps.codescene-token.outputs.available == 'true' && github.ref == 'refs/heads/main'`,
  for the same reason: a dispatch from another branch would otherwise upload
  that branch's coverage to a project that analyses only `main`.
- **The token is named in two places only.** The upload takes it directly as
  `access-token: ${{ secrets.CS_ACCESS_TOKEN }}`. The composite upload action
  passes a step's `env` on to every step nested inside it, so a token held in
  `env` at any scope reaches code this workflow never reads. A `run` body that
  writes the token to `$GITHUB_ENV` does the same with no `env` naming it, so
  the check's command and that input are the only places the workflow may name
  the token at all.
- **The upload mode is explicit.** The CodeScene step declares `mode: upload`.
  The shared action already defaults to `upload`, so that input is not
  load-bearing today, but the sibling `check` mode is the pull-request
  comparison, and switching to it would silently retire main-branch publication.
- **The publication expression and the rest are pinned.**
  `tests/test_ci_ratchet_publication.py` evaluates the publication expression
  per event rather than matching its text. The shared CV-005 contract
  (`cv005-contracts`, run by `make test-workflow-contracts` from a full commit
  named by `CV005_CONTRACTS_REF` in the Makefile) holds the upload mode, the
  token check, the direct input, the absence of the token from anywhere else in
  the workflow, and the exact concurrency. It splits the upload guard on `&&`
  and refuses any unquoted `||`: an alternative hidden in an extra narrowing
  conjunct, as in
  `<guard> && github.actor != 'x' || github.event_name == 'workflow_dispatch'`,
  leaves both required conjuncts whole while making them optional.

Nothing a pull request can run may contact CodeScene or reach its token, and
"can run" is a closure rather than a trigger list. The shared contract starts
from every workflow triggered by `pull_request` or `pull_request_target` and
follows same-repository reusable-workflow calls transitively, because a
`workflow_call` workflow runs on its caller's pull request and
`secrets: inherit` hands it the token. A local call it cannot resolve fails the
contract rather than shrinking the set, and so does a call to
`leynos/cuprum/.github/workflows/...@ref`, which names this repository at a
revision the contract cannot read. A workflow triggered by `workflow_run` on a
reached workflow's `name:` joins the closure too: it runs downstream with the
repository's secrets. Every key and string value of each reached document is
read, so a `run` body, an action input, an `env` value at any scope and a
`secrets:` forwarding are all seen, along with `secrets: inherit` and
`toJSON(secrets)`. The library's own suite proves each reader against
constructed workflows, so this repository keeps no copy of them. The target
needs `uv`, which fetches the Python 3.13 the library runs under; the
repository's one parameter is its `repository` name in `.github/cv005.toml`,
and CI runs the target as its own step in `lint-test`.

Every workflow and composite-action reader in the suite parses through
`tests/helpers/strict_yaml.py`, a `SafeLoader` that refuses a mapping declaring
the same key twice. PyYAML otherwise keeps the last value silently, so a job
declaring `runs-on` twice could carry a paid label in the discarded half while
every placement contract read the other. New workflow readers use it too.

The coverage lanes also carry four nested timeout tiers, and the whole suite
runs under the outermost of them.
[Coverage timeout tiers](coverage-timeout-tiers.md) records each tier, the
value it holds, and why no Rust test is bounded by a nested build
([ADR-027](adrs/adr-0027-compile-contracts-in-the-build-graph.md)).

### Concurrency

`ci.yml` declares one constant, `LINUX_RUNNER_VCPUS`, equal to the vCPU count of
`ubicloud-standard-2`. The Makefile pins no Cargo job count, so Cargo uses its
default (every core) or the caller's `CARGO_BUILD_JOBS`, and the jobs that
compile on the 2-vCPU runner set `CARGO_BUILD_JOBS` from the constant. No
workflow carries a literal count, and `tests/test_ci_worker_bounds.py` refuses
one, along with any `--jobs 1` or `CARGO_BUILD_JOBS` assignment in the Makefile.
`TEST_JOBS` stays: it is nextest's test-thread count, not a Cargo build limit.
Raising the label means raising the constant in the same change.

Both coverage jobs declare `LINUX_RUNNER_VCPUS` once, at workflow level, and
derive `CARGO_BUILD_JOBS` and `NEXTEST_TEST_THREADS` from it through
`${{ env.LINUX_RUNNER_VCPUS }}`. GitHub evaluates a step's `env` expressions
against the inherited workflow and job environment, before merging that same
step's own entries. A step-level declaration is therefore invisible to the
expressions it would be meant to size, so declare the constant in the workflow
or at job level; a step-level declaration is refused.
`tests/helpers/ci_env_precedence.py` reads the inherited value (job over
workflow) and reports each defect, and
`tests/test_ci_test_coverage_overlap.py::test_the_coverage_thread_budget_is_the_billed_vcpu_count`
enforces the rule for both workflows.

The coverage gate's pytest runs on two xdist workers, one per billed vCPU.
`PYTEST_WORKERS` still defaults to `0` for `make test-python`, and the coverage
action runs with `pytest-workers: '2'` and `PYTEST_ADDOPTS=--dist loadgroup`.
The extension is not built before that run, because `test_pipeline.py` aborts
with it installed, so the modules that compile it carry the
`distribution-artefacts` `xdist_group` marker and share one worker rather than
contending on one build lock, or racing over `rust/target/maturin/` (#799).
`PYTEST_PURE_WORKERS` does not reach the coverage action. Three batches that
build nothing are the exception, and only on the `make test-python` path: the
`cuprum/unittests` batch (waiting on timeouts and child processes), the
`tests/test_ci_*` workflow contracts and the `tests/behaviour` modules run
there with `PYTEST_PURE_WORKERS` (default `4`) and `--dist $(PYTEST_PURE_DIST)`
(default `loadfile`, which keeps each module's fixtures on one worker).
Measured on the same two cores: the unit batch took 561 s serial, 268 s under
`-n 2 loadfile` (`load` 281 s, `worksteal` 261 s with one timing-sensitive
failure) and 148 s under `-n 4 loadfile` (the one timing-sensitive `rusage`
assertion it exposed now spins the child past a scheduler tick); the workflow
contracts took 123 s serial, 66 s at two workers and 72 s at four; the first
behaviour batch 58 s and 32 s at two. Four workers win on the unit batch
because it waits on timeouts and children rather than the CPU, and the
contracts gain nothing past two, so four is a compromise that never loses by
more than about ten percent. The `scripts/tests` batches gained nothing and
stay serial. `-n auto` is rejected for the coverage configuration: it reads the
host's core count, not the two cores that job is billed for. The hosted matrix
is the exception: `.github/workflows/ci.yml` sets `PYTEST_WORKERS=auto` for the
supported non-pure batches and grouped modules, after `make develop` has built
once. The pure batches keep their own worker count there.
`tests/test_ci_pure_batch_routing_contract.py` drives the `test-python` recipe
with a stubbed `uv` and asserts the recorded worker count and `--dist` option
for each batch, including the `PYTEST_PURE_WORKERS=0` opt-out.

Three of the `cuprum/unittests` modules build when the Rust toolchain is
present, and they are the exception to that exception: they run in one serial
session of their own, at `-n 0`, and every other loop session deselects them.
`loadfile` keeps a module's tests together but does not keep a module to
itself, so two of them can compile at once and race on the cdylib both stage at
`rust/target/maturin/`. Issue #799 measured it: six of six serial runs passed
and three of six four-worker runs failed with
`failed to open file …/rust/target/maturin/lib_rust_backend_native.so`. They
are named by `PYTEST_BUILDING_UNIT_TARGETS`, and `PYTEST_BUILDING_UNIT_WORKERS`
is pinned to `0` rather than following `PYTEST_WORKERS`, because CI passes
`auto` and inheriting it would fan them out again. Do not add a building module
to the xdist batches without the same treatment; the session is the fresh build
the ADR's decision driver requires.

The opt-in session-evidence plugin records what a run collected and how it
ended, and it is faithful under xdist. Under `--dist loadfile` every worker
collects the whole suite, so the controller records a *set* of nodes rather
than appending each worker's collection; one invocation writes one record. Only
the controller writes, and a pytest that a test starts — a Make-recipe
contract, for instance — does not write at all, because it inherits the
evidence directory and would otherwise mix its own suite into the parent lane.
Comparing the serial and xdist lanes of the three pure batches with
`scripts/pytest_layout_evidence_cli.py fidelity` reports `identical: true` for
the `tests/test_ci_*` and `tests/behaviour` batches, with equal collected
multisets, outcomes, skips and xfails. The record and its limits are in
[pytest layout fidelity evidence](pytest-layout-fidelity-evidence.md).

Codegen selection stays per job. Every gate uses the LLVM backend unless an
invocation opts in to Cranelift. The coverage gate cannot use Cranelift,
because Cranelift has no `-C instrument-coverage`.

### Tool installation

The lint job installs Nixie and Whitaker through the pinned
`leynos/shared-actions` installers. Nixie's installer also provisions Merman;
the action installs a prebuilt Merman CLI, under a Rust `1.95.0` toolchain kept
for that step. The job then restores Rust `1.88.0`, the project's supported
toolchain, before installing Whitaker and running the project gates. On Linux,
standard debug Rust build, test, Rustdoc, and Clippy commands select
`nightly-2026-08-23` with the explicit `tools/dev-fast/config.toml` fragment.
The current `typecheck` target is Python-only and selects no Cargo fragment.
`fmt` and `check-fmt` alone select `nightly-2026-05-28` through `RUSTFMT_CARGO`
in the Makefile. `rust/.rustfmt.toml` configures formatter behaviour only;
change the Makefile when changing the formatter toolchain. Coverage, release,
verification, MSRV, and Whitaker commands, together with macOS and Windows,
retain their prescribed fragment-free or separately pinned toolchains. The
stable pin declares `rustfmt`, `clippy`, and `rust-analyzer` for local
maintenance. The Whitaker action takes no installer-version input: it pins its
own installer version (0.2.9 or later), and refuses a caller-supplied one below
that. The Makefile runs `lint-clippy`, `lint-whitaker`, and spelling
sequentially; `lint-whitaker` passes Cargo `--package` arguments for
`cuprum-rust`, `cuprum-streams`, and `cuprum-native-io` after Whitaker's `--`
separator. Whitaker's `--all` chooses lint libraries, not workspace packages.

Whitaker's lint suite is a rolling release, and that is the distribution model
rather than a defect. Its `rolling-release.yml` runs on every push to `main`
and publishes prebuilt lint libraries for that commit as
`whitaker-lints-<sha>-<toolchain>-<target>.tar.zst`, together with a per-target
manifest naming the same `git_sha`. The source revision is therefore part of
the artefact identity: a suite is addressed by commit SHA, not by version
number. The installer verifies each downloaded archive's SHA-256 against that
manifest before extraction, because `VerificationPolicy::default()` requires a
checksum.

Retention is the limit, and it is narrower than the tag name suggests. All
assets live under one `rolling` tag that is *moved* to the newest commit rather
than recreated: `scripts/publish-rolling-release.sh` uploads the new archives,
replaces the manifests, repoints the tag, and only then deletes the superseded
`whitaker-lints-*` assets. That ordering is deliberate — an earlier
delete-then-recreate pair left the tag and every asset absent for six to seven
seconds per publish, and a downstream consumer resolved `rolling` inside that
gap and silently fell back to a source build
([Whitaker PR 413](https://github.com/leynos/whitaker/pull/413)). By the end
of each publish only the newest commit's lint archives remain, so a `<sha>`
names an immutable artefact but not a permanently addressable one.

The local binding is fragment-free, and it is fail-closed about scope. The
package list, the `--package` flags derived from it, and the final
`WHITAKER_CARGO_FLAGS` the recipe expands are all `override`n, so no
caller-supplied variable can narrow the audited package set or replace the flag
list wholesale. The Makefile's list is checked against the workspace itself:
`cuprum/unittests/test_whitaker_make_contract.py` reads the members from
`rust/Cargo.toml` rather than repeating their names, so adding a member without
extending the list fails the contract instead of silently skipping it. The
binding cannot by itself guarantee, however, that the gate consumed a prebuilt,
commit-addressed suite. Three upstream contracts are outstanding, and none
argues against the rolling model.
[Whitaker issue 403](https://github.com/leynos/whitaker/issues/403) covers the
cost of pinning: `--suite-version` (added in installer 0.2.8, and so absent
from the 0.2.7 this repository pins) lets a consumer select a commit
(`SuiteRef`), but prebuilt lint archives are published only for the branch tip,
so a pin forces a source build — the CLI documents the trade as install time
against reproducibility.
[shared-actions issue 499](https://github.com/leynos/shared-actions/issues/499)
covers fail-closed installation: the installer maps prebuilt-suite failures to
`Fallback`, and its dependency install falls back to `cargo binstall` and then
`cargo install --locked`, so a job can silently compile rather than fail. The
switch that would forbid this, `--no-source-fallback`, is on Whitaker's `main`
and is in no release yet.
[Whitaker issue 425](https://github.com/leynos/whitaker/issues/425) asks for a
retained provenance record binding the installed library bytes to the source
revision and archive. Until those contracts land, this gate must remain a draft
integration layer rather than a claim of reproducible binary-only CI.

cargo-nextest is no longer installed here at all. The coverage job is the only
place it runs, and the shared action installs it from checksummed official
release archives with no source-build fallback of its own. A contract test
rejects a nextest installer reappearing in these workflows, because it would be
an unused download whose failure mode nothing here exercises.

## Rust availability probing

Stream backend availability is resolved through one cached entry point:
`cuprum._backend._check_rust_available()`.

`_check_rust_available()` first checks the testing override
(`set_rust_availability_for_testing`). While active, that override
short-circuits availability resolution before the raw import probe runs, and
`set_rust_availability_for_testing()` clears both
`_check_rust_available.cache_clear()` and `get_stream_backend.cache_clear()`;
otherwise the resolver falls back to that raw import probe. Cached answers only
drift if a long-lived interpreter survives a wheel swap or another out-of-band
import-path or installation-state change.

User callers should use `cuprum.is_rust_available()`, which delegates to
`_check_rust_available()`, so the public answer and dispatch resolver cannot
diverge within a process.

Issue `#128` is resolved in this path: the public helper and backend dispatch
now share the same cached resolver.

## Rust dependency management

When editing `Cargo.toml`, dependencies must use explicit semver-compatible
caret requirements only (for example `"1.2.3"`). Do not use wildcards such as
`*` or open-ended ranges such as `>=` or `~`.

When updating Rust dependencies, keep the requested version aligned to the
patch baseline already present in `Cargo.lock`. This keeps lockfile updates
focused, small, and easy to review.

## Dependabot update policy

`.github/dependabot.yml` declares one stanza per package ecosystem
(`github-actions`, `uv` and `cargo`). Each stanza checks for updates daily.
Each has one catch-all group matching `*`, limited to `minor` and `patch`
updates, with no `exclude-patterns` and no `applies-to` other than
`version-updates`. Routine bumps therefore arrive as one pull request per
ecosystem, and every major update arrives in its own pull request, where it can
be reviewed and built on its own.

The `github-actions` stanza also lists a `shared-actions` group
(`leynos/shared-actions*`, no `update-types`) ahead of the catch-all. A bump of
a shared-actions pin moves one commit SHA to another and has no semver level,
so the typed catch-all never takes it; the group puts those bumps in one pull
request instead of one per pinned action.

The `uv` stanza lists a `pylint-astroid` group (`pylint` and `astroid`, no
`update-types`) ahead of the catch-all. Pylint declares the Astroid range it
supports, and `pyproject.toml` pins the two as one compatible pair, so a bump
of either alone would break the other; the group moves them in one pull request.

The `uv` and `cargo` ecosystems each have two entries, because of how
Dependabot reads a multi-ecosystem group. maturin and PyO3 are versioned
independently yet build one extension, so a bump of either alone cannot be
built against the other. A group entry (`multi-ecosystem-group: maturin-pyo3`,
with `patterns` listing `maturin` for `uv` and `pyo3` for `cargo`) puts the
available updates for the pair into one pull request, so when both have one a
single CI run builds them together. It does not hold back a bump when only one
of the two has an update, and a group cannot choose compatible versions, so it
coordinates the update without proving it. The group is defined at the top of
the file with its own daily schedule and `open-pull-requests-limit`; Dependabot
rejects that key on an entry that joins a group.

An entry that joins a group runs only that group, over the dependencies its
`patterns` take: its own `groups`, `ignore` rules and every other dependency
are not processed. Cuprum's first run of the arrangement showed it (the job
definitions carried the group alone), so the plain `uv` and `cargo` stanzas
described above stay as they were, with one addition each: an `ignore` of the
pair, so the group entry handles it once. Concordat's
`dependency-family-contracts` rule (DF-002) accepts a shared multi-ecosystem
group as one way to protect an independently versioned pair, beside an upper
bound or an `ignore` rule (<https://github.com/leynos/concordat/pull/334>), and
reads the first entry that processes each package
(<https://github.com/leynos/concordat/pull/338>); it reads PyO3, which only the
`cuprum-rust` workspace member declares, through the governed `rust/Cargo.toml`
workspace root.

The `github-actions` stanza lists `/.github/actions/*` beside `/`, because
Dependabot does not descend from `/` into `.github/actions`, and the composite
actions there would otherwise keep stale pins.

`tests/test_ci_dependabot_config.py` enforces this, including a check that
every composite action under `.github/actions`, at any depth, is reached by one
of the stanza's directory globs. It also checks that each stanza lists exactly
its expected directories, whether under `directory` or `directories`, that the
primary directory holds the stanza's manifest, that each stanza carries its
labels, and that each stanza bounds its open pull requests. A new ecosystem
needs a new entry in `EXPECTED_STANZAS` as well as a stanza.
`tests/test_ci_dependabot_multi_ecosystem.py` holds the multi-ecosystem
arrangement: the `maturin-pyo3` group is defined with a daily schedule and its
own bound (the group entries carry none), each of `uv` and `cargo` has exactly
one group entry offering exactly its member and carrying no `groups`, the plain
entries ignore the pair, and no other ecosystem joins a group. The pull-request
bound test for every plain stanza lives there too, and
`tests/test_ci_dependabot_config.py` leaves the group entries to it.

## Tool pin updates

Ruff, ty and maturin are each declared once. The `[dependency-groups] dev`
entry in `pyproject.toml` (`ruff==X.Y.Z`, and so on) is that declaration and
the only one a contributor edits by hand. Several executable inputs cannot read
it — the Makefile defaults, the workflow-level `env` selectors, and the
composite action's `maturin-version` default are plain Make or YAML text — so
each of them that needs a literal repeats it:

- `Makefile`: the `RUFF_VERSION` default is resolved from the manifest at
  runtime (see below), and the `TY_VERSION` default is a literal.
- `.github/workflows/ci.yml`: the `TY_VERSION` `env` selector. Ruff has no
  workflow literal.
- `.github/workflows/build-wheels.yml`: `MATURIN_VERSION`.
- `.github/actions/build-wheels/action.yml`: the `maturin-version` input
  default.

Dependabot cannot rewrite any of those literals; it updates the manifest and
the lock. Two Make targets keep them in step; `scripts/tool_pins.py` exposes
the canonical pin readers and validation, while `scripts/tool_pin_sites.py`
owns the site table and the structural rules:

- `make check-tool-pins` reads every site, writes nothing, and exits non-zero
  with the file and value named for each drifted site. Continuous Integration
  runs it before lint, so a stale literal fails the pull request with a
  deterministic diagnosis rather than a lint failure at a different version.
- `make sync-tool-pins` rewrites only the literal values, preserving quoting,
  comments, and surrounding formatting. It is idempotent: a second run changes
  no bytes.

A pin declaration must appear exactly once and be an exact `name==X.Y.Z`
requirement. A range, an environment marker, a duplicate, an absent
declaration, or a second `NAME ?=` default raises a named error rather than
being interpreted. An empty Make default counts as a declaration, because Make
defines the variable on such a line and a later `?=` never takes effect; `sync`
repairs a lone empty default, and both readers refuse a multi-token one. The
readers capture the whole right-hand side before validating, so a malformed
earlier default cannot let a later line pass as the pin.

`uv.lock` is uv-owned. `check` reports a lock entry that disagrees with the
canonical pin, and `sync` leaves the file untouched and prints the `uv lock`
command instead; resolving the lock can also move unrelated transitive
packages, which belongs in uv's diff and a reviewer's attention, not in a
literal rewrite.

The built wheel's `Generator` header is asserted against the workflow's
`MATURIN_VERSION` by the `verify-wheel-install` job before any wheel is
installed, so a wheel built by a different maturin fails there. The local wheel
snapshot keeps its own `Generator` assertion too, so neither check normalizes
the header away: a pin bump that changes which maturin builds the wheel still
fails a test rather than silently rewriting a snapshot.

The composite action accepts an explicit `maturin-version` override. The
override is validated against the same exact `X.Y.Z` form before it reaches
`pip`, and the step reads the installed release back, so an override is
supported without accepting arbitrary requirement text as shell input. Only the
default must mirror the canonical pin.

### maturin and PyO3 advance independently

maturin and PyO3 are versioned independently and do not move in lockstep. Pull
request #593 (<https://github.com/leynos/cuprum/pull/593>) advanced the
resolved PyO3 family to 0.29.3 with maturin unchanged at 1.15.0, built the
cp312-abi3 manylinux wheel, ran the required-extension suites on Linux and
Windows, and loaded the built wheel in a fresh CPython 3.14 environment. A
maturin bump therefore needs no PyO3 change by itself, and a PyO3 bump needs no
maturin change; what either bump does need is the native tests actually
executing, so the extension suites set `CUPRUM_REQUIRE_RUST_EXTENSION=1` rather
than being satisfied by the Python fallback.

maturin 1.15.0 declares Rust 1.89 for a source build, above the workspace's
1.88.0 MSRV. The wheel builder and the extension jobs install their own Rust
toolchain, so that requirement applies to the builder, not to the library's
consumers. Do not raise the workspace MSRV to satisfy the builder's toolchain.

### Ruff and ty updates

The parity check proves which version is selected, not that the selected tool
behaves like the old one. The formatting and typecheck routes also probe the
pinned binaries, so a stale `uv tool` environment cannot satisfy a green run.
When a bump passes parity but the new release changes rules, formatter output,
or type behaviour, treat that as a tool migration with its own review; it is
not pin drift, and the fix is not to widen the parity check.

## Linux debug-build acceleration

[ADR-012](adrs/adr-0012-linux-dev-fast-routing.md) records the routing boundary
and its compatibility rationale.

Cuprum's Rust `1.88.0` pin remains the compatibility, release, coverage,
verification, and Whitaker toolchain. The floor was 1.85.0 until
`std::io::pipe` required 1.87.0, and it is now 1.88.0 because `encoding_rs`
0.8.44 declares that compiler for incremental UTF-8 replacement decoding; see
[Rust boundary verification](rust-boundary-verification.md). On Linux only,
ordinary debug Rust work uses the separately pinned `nightly-2026-08-23` through
`tools/dev-fast/config.toml`; the Clippy portion of `make rust-lint` requires
the `clippy` component on that nightly. LLVM is the default backend. Cranelift
is an opt-in, not part of the estate build standard
([concordat ADR-0004](https://github.com/leynos/concordat/blob/main/docs/adrs/adr-0004-cranelift-is-not-part-of-the-rust-build-standard.md),
review 14 May 2027). To opt in for one invocation without changing the
approved fragment, install `rustc-codegen-cranelift` and run, for example:

```bash
CARGO_PROFILE_DEV_CODEGEN_BACKEND=cranelift \
  make dev-build DEV_FAST_REQUIRED_COMPONENTS="rustc-codegen-cranelift clippy"
```

Cranelift builds do not unwind, so panicking tests abort, and an inherited
`CARGO_PROFILE_*_CODEGEN_BACKEND` selects it the same way. The fragment is an
approved local extension that began as a byte-for-byte copy from
`leynos/netsuke@924cb215d3841048dbf6649767a510d2a5dfb1b7`, recorded by
Concordat issue 157, and now adds the parallel frontend (`-Zthreads=8`) beside
the linker (see "Build standard exception" below); its SHA-256 is
`294eb72597a3b97984cedfb14a14ee974b4af5aacedacc1771bd5f6f8f1cd989`.

Run `make dev-fast-check` before the first Linux accelerated build. It requires
the `clippy` component on the dev-fast nightly (and `rustc-codegen-cranelift`
only when opting in to Cranelift, by setting `DEV_FAST_REQUIRED_COMPONENTS`),
plus the pinned `mold` 2.41.0 linker. The approved binary route is the
checksum-verified upstream release archive; it never permits a source-build
fallback. `make develop`, `make test-rust`, and the Cargo doc and Clippy
portion of `make rust-lint` select the fragment on a compatible Linux host.
`make dev-build` and `make dev-test` expose the same route explicitly. Direct
Cargo invocations leave toolchain selection to the caller; supplying the
fragment does not select a toolchain.

The routed path is fixed, not configurable. The Makefile resolves the fragment
from one internal constant that no make variable or environment variable can
replace, so `make test-rust DEV_FAST_RUST_CONFIG=/tmp/other.toml` cannot
substitute a different configuration and still report success. Anything needing
a different Cargo configuration is outside this route and does not use it.

Changing the fragment means changing the bytes that digest authorizes. Update
`FRAGMENT_SHA256` in `cuprum/unittests/test_dev_fast_contract.py` and the
digest quoted above in the same commit, or the contract test fails.

Every workspace package inherits `rust-version = "1.88.0"` from the root
manifest. Cargo treats that as the publication and compatibility contract, and
MSRV-aware Clippy lints use it while the Linux debug lint route runs on the
dev-fast nightly. `make msrv-check` separately compiles every workspace target
on Rust `1.88.0` without the fragment, so the accelerated lint compiler cannot
replace compatibility verification. It checks the committed `rust/Cargo.lock`,
development dependencies included, and fails if the lockfile is out of date. CI
runs it before `make lint`, so a dependency that needs a newer compiler is
reported early. When that happens, keep the last compatible version of the
dependency; do not pass `--ignore-rust-version`. `cargo metadata --locked`
reports `encoding_rs` 0.8.44 at `rust_version` `1.88`, the highest
non-workspace declaration; `wasip2` at `1.87.0` is reachable only under the
unsupported `wasm32-wasip2` target. No host target raises the floor above the
workspace pin.

Maturin accepts a Cargo executable but cannot pass Cargo's configuration-file
flag itself. The Linux-only `tools/dev-fast/cargo` adapter receives the injected
`CARGO` executable, adds exactly one approved `--config` path, and then
replaces itself with Cargo. It rejects a second configuration argument. This
small POSIX adapter is intentionally outside the normal Python scripting
standard because it must preserve Cargo's exact argv and exit status.

macOS and Windows use the stable backend as the approved alternative. The
Windows cross-target lint, wheel builds, benchmark release builds, coverage,
verification, and Whitaker never select the fragment. The fragment documents
Cuprum's ownership boundary: Makefile pins the dev-fast nightly, while
`tools/mold/VERSION` pins the linker release. The stable support promise
remains independently verified.

### Build standard exception

The Concordat `rust-build-defaults` rule expects the parallel frontend and the
`mold` linker as defaults in Cargo's auto-discovered configuration. Cuprum has
no such file on purpose, because wheels build in manylinux containers without
`mold` and the stable MSRV pin cannot read a Cranelift profile. The exception
is declared in `.concordat` under `language.rust.build_defaults.exceptions`
(clauses BD-002, BD-004 and BD-008, the decision record ADR-012, the rationale
and a review trigger). It holds only while the explicit route still meets the
standard: `tools/dev-fast/config.toml` carries `-Zthreads=8` and the Linux
`mold` flag in its Linux `rustflags`, and the dev-fast routes that assign
`RUSTFLAGS` restate both (`DEV_FAST_TEST_RUSTFLAGS`).
`cuprum/unittests/test_dev_fast_contract.py` holds those conditions. Changing
the fragment changes its reviewed digest, which the same file and this guide
pin.

## Rust dev build footprint

`rust/Cargo.toml` sets `[profile.dev] incremental = false` and `debug = 0`.
Cargo ignores profile tables in member manifests, so `cuprum-rust`,
`cuprum-streams`, and `cuprum-native-io` inherit both settings from the
workspace. The release profile is untouched, so release builds are unaffected.
Non-incremental builds without debug information keep `target` small, which
matters because compiler caches left behind by a toolchain bump filled the disk
during `lint-test` on 17 October.

The `.concordat` file declares the Rust surface once, as `rust/Cargo.toml`,
rather than as the three member manifests. The concordat rule
`rust-dev-build-footprint` expects the governing workspace to be declared, not
its members, and `cuprum/unittests/test_rust_dev_build_footprint.py` asserts
both the profile settings and that declaration. The root toolchain pin is stable
`1.88.0`, which is exempt from the unstable Cargo metadata key, so no such key
is set. The Linux accelerated route, selected by `tools/dev-fast/config.toml`
with `nightly-2026-08-23`, already receives `-Z embed-metadata=no` from Cargo,
as measured on this branch.

Local debug backtraces and debugger sessions of the Rust extension therefore
lack source-level debug information. To debug, override the profile for a
single invocation rather than editing the committed profile. Pass
`--config 'profile.dev.debug=2'` to Cargo, optionally with
`--config 'profile.dev.incremental=true'`, or set `CARGO_PROFILE_DEV_DEBUG=2`
in the environment.

## Modern-stable Rust validation

Modern-stable validation is pinned to Rust/Cargo `1.99.1`. The Makefile owns
this selection independently of `rust/rust-toolchain.toml`, which continues to
pin Rust `1.88.0`. CI installs the modern toolchain with the minimal profile
and Clippy without changing the default toolchain. A modern-stable pass does
not prove the MSRV, and `--locked` does not change that.

`make modern-stable-check` verifies the pin, then runs workspace check, Clippy,
tests, documentation, and doctests in that order.
`make modern-stable-extension` verifies the pin, rebuilds the PyO3 extension
through Maturin, and runs the existing extension-gated suite.
`make modern-stable` runs those two aggregates sequentially. Cargo work uses
the dedicated `rust/target/modern-stable` directory and `--locked`; the route
retains `-C codegen-units=1` as its only Rust compiler flag. Each command
starts from an environment with `RUSTC`, `CARGO_ENCODED_RUSTFLAGS`,
`CARGO_ENCODED_RUSTDOCFLAGS`, and `CARGO_BUILD_WARNINGS` removed, so ambient
caller settings cannot replace the route's compiler, rustdoc flags, or warning
policy. The toolchain guard selects Cargo through `RUSTUP_TOOLCHAIN` alone,
which is the same mechanism the recipes use.

The check, Clippy, test, and Maturin routes use `CARGO_BUILD_WARNINGS=deny` on
Cargo 1.97 or later. Cargo applies that setting to warnings from local
packages; the rustdoc probe also found that it makes a warn-level Rustdoc lint
on a local package fatal. This observation does not broaden the migration:
modern documentation and doctest commands keep `RUSTDOC_FLAGS`, including
`-D warnings`, which denies rustdoc lints on both runs, and omit Cargo's
warning variable. The nightly doctest route retains its separate nightly-only
flags. Existing dev-fast, MSRV, Whitaker, release, coverage, verification, and
wheel routes keep their current toolchain and warning policy. The Linux
dev-fast warning policy is unchanged.

The observed negative controls and the route inventory live in
[`modern-stable-validation.md`](modern-stable-validation.md). A toolchain bump
must update the Makefile pin, the `modern-stable` CI job, this guide, and the
toolchain-pin contract. Also update each hard-coded pin in:

- `tests/helpers/ci_runners.py`, which lists the expected cache family.
- `tests/test_ci_modern_stable_contract.py`.
- `tests/helpers/cargo_warning_fixture.py`, which owns the fixture pin.
- `cuprum/unittests/test_modern_stable_make_contract.py`.
- `docs/ci-cache-ownership.md`, which records the writer table.
- `docs/modern-stable-validation.md`, which records the pin and its evidence.
- `docs/adr-012-linux-dev-fast-routing.md`, which names the pin.
- `AGENTS.md`, which names the pin in the `make modern-stable` guidance.

The shared cache-key renderer reads `compiler-version` from the CI job; it does
not hold the toolchain pin, so a pin-only change does not require editing the
renderer. Change it only if the cache-key shape changes. The Cargo registry key
remains unchanged. The evidence document must record the new compiler and Cargo
versions and rerun the warning, cache-freshness, extension, and lockfile
controls. This Linux route is POSIX-oriented; it does not add Windows or macOS
runtime evidence.

The warning fixture's availability query takes its toolchain, its probe, and
its executable locator as parameters; it never reads a selection from `PATH` or
the ambient environment itself. It probes Cargo through an injected
`RUSTUP_TOOLCHAIN` entry rather than a `+toolchain` argument, because the `+`
form is a rustup proxy feature that a direct Cargo binary ignores. Unit tests
inject a probe and a locator, so they can settle a complete toolchain, a
mismatched compiler, a missing Clippy, a non-zero probe, a timed-out probe, and
an unstartable probe without that toolchain being installed. The query answers
in two kinds of result: a missing executable or a failed query is an
unavailable toolchain, while a probe fault raises `ToolchainProbeError`, or
`ToolchainProbeTimeoutError` for one that outlived its bound, so a scheduling
failure cannot masquerade as absence. `require_toolchain()` holds the skipping
policy: a missing toolchain and a timed-out probe both skip locally and fail
under `CUPRUM_REQUIRE_MODERN_STABLE=1`, because a loaded host must not fail a
local run while CI still reports the toolchain it could not use. A probe that
cannot be started propagates instead, because a located executable that will
not run is a broken environment rather than a missing toolchain.

## Tar and rsync builder helpers

`TarCreateOptions.compression` in `cuprum/builders/tar.py` selects one member
of the `Compression` enum: `NONE`, `GZIP`, `BZIP2`, or `XZ`. This makes the
compression choice mutually exclusive while keeping `TarCreateOptions`
immutable.

The private `_tar_create_argv` and `_tar_extract_argv` helpers in
`cuprum/builders/tar.py`, together with `_rsync_argv` in
`cuprum/builders/rsync.py`, construct immutable argument vectors independently
of `sh.make` wrapping. They exist, so the command construction contract can be
tested directly for issue #71, while the public builders remain responsible for
attaching their curated program.

`_FLAG_ORDER` in `cuprum/builders/rsync.py` defines the fixed rsync flag
emission order: `archive`, `delete`, `dry_run`, `verbose`, then `compress`.
This is a documented contract covered by the property tests in
`cuprum/unittests/test_builder_property_based.py`.

Both `TarCreateOptions` and `RsyncOptions` provide `allow_relative`. It
defaults to `False`, so `safe_path` rejects relative paths unless a caller
explicitly opts in.

`RsyncOptions.allow_relative` permits *local* relative operands only. It does
not relax the rsync-specific operand policy described below.

### Rsync local-only operand policy

`safe_path` validates generic filesystem properties and decides absoluteness
with `PurePath(...).is_absolute()`, which is host-native. A Windows drive
prefix is therefore relative on POSIX and is rejected by default, even though
rsync would read it as a remote specification.

`_local_rsync_operand()` in `cuprum/builders/rsync.py` runs after `safe_path()`
for each operand and enforces rsync's local-only grammar. It returns the
normalized `SafePath`, or raises `ValueError` naming the operand role (`source`
or `destination`) when it is the layer that rejects the operand. That
role-specific message is only reachable once `safe_path()` has accepted the
value; under default options a relative remote spelling may instead fail
earlier as `PathRejection.NOT_ABSOLUTE`. The private predicate
`_is_remote_rsync_operand()` reports remote spelling when the value starts with
`rsync://` (case-insensitive) or contains `:` before the first `/`. A colon at
or after the first separator, as in `dir/host:path`, stays local.

The helper applies the predicate to both the raw value and the normalized
`SafePath` string, so normalization cannot hide a remote endpoint.
`_rsync_argv` calls it for the source and then the destination before
`sh.make(RSYNC)` runs, and neither helper is exported. Remote transfers are
intentionally unsupported by the core builder and need a custom builder;
`safe_path` provides no remote-endpoint grammar.

Because the generic policy runs first, the role-specific message is only
reachable once `safe_path()` has accepted the value. Under default options a
relative remote spelling such as `host:path` may instead fail earlier as
`PathRejection.NOT_ABSOLUTE`; the role-specific message is what an
`allow_relative=True` caller sees.

The policy is covered in three layers.
`cuprum/unittests/test_rsync_operand_policy.py` holds the parameterized
examples, the direct helper test, and the Hypothesis properties. The properties
generate `host:path` and `host::module/path` operands for both roles, and
include a non-vacuity property asserting each generated example first passes
`safe_path(allow_relative=True)`. A separate property generates option-shaped
names with `./` prefixes and redundant separators, such as `.//--rsh=x`, and
asserts the normalized operand appears after the separator. That module also
pins the construction order: a test records calls to `sh.make` and asserts none
happen for a rejected operand, because a builder that constructs a command and
then raises would still satisfy an assertion that merely checks no command was
returned. The `Rsync builder rejects remote operands` scenario in
`tests/features/builder_library.feature` asserts that no command is built.

That module is kept separate from `test_builder_library.py` so the per-module
line budget is not spent on one feature. Its acceptance fixtures are neutral
counterparts that stay local on both hosts: a native absolute path from
`tmp_path` on POSIX, and the MSYS mount spelling `/cygdrive/c/data` under
`allow_relative=True`. A Windows drive prefix is remote-ending syntax for rsync
even where `PurePath` calls it absolute, so it can never serve as the neutral
operand. For the same reason, fixtures that must be local on *both* hosts use
the fixed UNC anchor described below rather than `tmp_path`;
`test_rsync_builder_outputs_args` in `test_builder_library.py` is one of them.

The behaviour steps cannot use `tmp_path` for rsync at all, because a Windows
`tmp_path` *is* a drive prefix. `given_valid_rsync_paths` therefore builds both
operands on a fixed UNC anchor, `//rsync-scenario/share/...`, which `PurePath`
calls absolute on POSIX and Windows alike and whose first character is a
separator, so rsync reads it as local. The anchor has three components on
purpose: `PureWindowsPath` treats a two-component UNC path as a bare share and
normalizes it with a trailing separator, so the shorter spelling would give a
different argv on Windows. The steps only build argv, never touch the
filesystem, so the names need not exist. The scenario also asserts that the
operand *opposite* the remote one is a local path: the builder validates the
source first, so without that check a fixture whose non-remote operand was
itself unacceptable would report the wrong role and the scenario would pass for
the wrong reason. That check calls `_local_rsync_operand` for the counterpart's
own role rather than `safe_path`, since `safe_path` alone also accepts
`host:path` and drive prefixes and so cannot establish rsync locality.

### End-of-options separators for positional operands

`safe_path` accepts names beginning with `-`, so argv construction must stop
those names from reaching the tool as options. `tar_create` and `rsync_sync`
emit `--` before their positional path operands:

```plaintext
tar_create:  -c [compression] -f ARCHIVE -- SOURCE...
tar_extract: -x -f ARCHIVE [-C DESTINATION]
rsync_sync:  [flags] -- SOURCE DESTINATION
```

`tar_extract` is deliberately unchanged. Its paths are the values of `-f` and
`-C`, and an option's value is never reparsed as an option. A bare `-` remains
special: `tar_extract()` reads the archive from standard input, and
`tar_create()` writes it to standard output when its archive value is `-`.
Inserting `--` before a value would instead make tar read that value as a file
operand.

The rule for future builders is therefore: every positional, user-supplied
operand must follow `--`, or the builder must reject leading dashes at
validation time, as `git_ref` does. A builder whose only user input is an
option value needs neither.

For rsync the two safeguards are complementary, and both are required. `--`
stops option parsing, so a local name such as `--rsh=cmd` is an operand, but it
does not disable rsync's endpoint grammar: `host:path` still names a remote
endpoint in the operand position. The local-only validation in
`_local_rsync_operand()` is therefore what keeps a remote transfer out of the
builder, and the separator is what keeps a local name out of the option
position. Finding `csf_5b717d727342c9cac60e3bfc` recorded the option-shaped
case. The regression tests in `cuprum/unittests/test_rsync_operand_policy.py`
pin the operand position and the endpoint rejection, and
`test_rsync_spawn_vector_carries_the_separator` in
`cuprum/unittests/test_builder_operand_separation.py` pins the vector handed to
the spawn seam.

The separator is honoured by the implementations the builders target, but the
evidence differs by tool. GNU tar's support is exercised directly: the
real-tool regressions in `cuprum/unittests/test_builder_operand_separation.py`
run the tar on `PATH`, and the checkpoint-action test skips unless
`tar --version` reports GNU tar. libarchive `bsdtar` handles the bare `--`
explicitly in its own option parser (`tar/cmdline.c` consumes it and returns
end-of-options). BusyBox `tar` delegates option parsing to libc `getopt_long`,
so it inherits the conventional bare-`--` behaviour. rsync parses options with
popt, whose `poptGetNextOpt` sets `restLeftover` on a bare `--`, making every
later argument an operand; the real-tool test also checks this when rsync is
installed.

CI on Linux installs GNU tar only, so that is the only implementation the suite
verifies there. The rsync test runs on developer machines that have it and
skips otherwise; the guide makes no stronger claim than that.

### Rejection classifiers for `safe_path` and `git_ref`

`cuprum/builders/args.py` exposes `classify_path_string` and `classify_git_ref`
alongside the `PathRejection` and `GitRefRejection` enums. These are the single
source of truth for *why* an input is rejected: each enum member's value is the
exact `ValueError` message, and `safe_path` / `git_ref` raise directly from the
classifier, so the categories cannot drift from the validators. The intended
reuse policy is:

- These are **developer-facing** helpers, deliberately omitted from the
  module's `__all__` (whose public surface is `safe_path`, `git_ref`, and their
  `SafePath` / `GitRef` return types). They remain importable for in-tree use
  and tests, but are not advertised as end-user API.
- **In-tree callers and tests** may depend on the classifiers to assert on the
  rejection *category* (rather than a brittle message substring) — this is what
  the property tests in `cuprum/unittests/test_args_validators_property.py` do.
- The enum member *names* are the stable contract; enum *values* (messages) may
  be reworded, so match on the member, not the string.
- New validation rules must be added to the classifier (and a matching enum
  member) rather than inline in the validators, keeping the reason taxonomy
  authoritative. Preserve the declared member order — the classifier returns
  the first matching category.

### Stream-backend resolution seam

`cuprum/_backend.py` keeps the same public contract for `get_stream_backend`
(the algorithm documented in the design document's stream-backend section) but
factors its internals into three private helpers so each can be reasoned about
and property tested in isolation:

- `_parse_backend_value(raw)` — pure parsing of a `CUPRUM_STREAM_BACKEND` value
  (whitespace/case normalization, empty → `AUTO`, unknown → `ValueError`),
  taking the raw string so tests inject values without mutating `os.environ`.
- `_probe_rust_availability(requested)` — the impure availability probe,
  encapsulating each mode's failure policy (`PYTHON` never probes; `AUTO`
  tolerates a probe `ImportError`; forced `RUST` propagates it).
- `_resolve_backend(requested, *, rust_available)` — the pure decision core
  that never leaks `AUTO` and raises `ImportError` for forced-`RUST`-unavailable
  (`rust_available` is keyword-only).

`get_stream_backend` composes them inside one boundary `try`/`except`, so a
forced-`RUST` failure always emits the `cuprum.stream_backend_unavailable`
warning whether the probe reports unavailable or itself raises. This is an
internal decomposition for testability; the observable behaviour and precedence
are unchanged.

For pipelines, `_spawn_and_drive_pipeline` in `_pipeline_internals.py` calls
`get_stream_backend()` after the before hooks and before spawning any stage. An
unavailable forced Rust backend raises `ImportError` inside the startup cleanup
guard. A successful choice is cached for the process.

## Command argument construction

`cuprum.sh.build_argv(*args, **kwargs)` is the public, pure argv-construction
helper behind `sh.make` builders. It delegates to the same internal coercion
path as builders, so tests and project-specific wrappers can verify argument
normalization without catalogue lookup or subprocess execution.

The two entry points divide this contract between them:

- `build_argv` stays generic. It serializes every keyword argument it is given
  and knows nothing about execution.
- `sh.make` rejects the execution-option names before serializing at all. A
  keyword naming an `ExecutionContext` field or a `run_sync` parameter raises
  `TypeError` rather than becoming a child flag, because the caller almost
  certainly meant the execution setting. Context fields are named through
  `ExecutionContext`; `run_sync`'s own parameters are named directly.
  Positional arguments remain the escape hatch for a tool whose own command
  line genuinely takes such a flag.

The serializer contract itself:

- positional arguments are stringified with `str()` in the order supplied;
- keyword arguments accepted by the builder are serialized after positionals
  as `--flag=value` entries;
- underscores in keyword names are normalized to hyphens;
- insertion order for keyword flags is preserved;
- accepted values are `str`, `int`, `float`, `bool`, and path-like values:
  `Path` and any other `os.PathLike[str]` implementation. A path-like is
  converted with `os.fspath()` rather than `str()`, which is the conversion the
  standard library uses for command arguments and the one the protocol
  documents;
- `None` raises `TypeError` in positional and keyword positions;
- `bytes` raises `TypeError` in positional and keyword positions, with the
  offending value in the message, because `str()` would otherwise pass the
  value's Python `repr` to the child process. A path-like whose `__fspath__`
  returns `bytes` is rejected the same way, and named `bytes` rather than by
  its own class, because the payload is what would have reached argv;
- any other value outside `ArgValue`
  (`str | int | float | bool | Path | os.PathLike[str]`) raises `TypeError`
  naming the real type, in either position. The accepted-type tuple is derived
  at runtime from `ArgValue` with `typing.get_args(ArgValue.__value__)`, so the
  validation and the published annotation cannot drift. `ArgValue` is a PEP 695
  alias, so the union is reached through `__value__` rather than by calling
  `typing.get_args` on the alias object directly. Each member is reduced to a
  runtime-checkable class with `typing.get_origin(member) or member`, because
  `os.PathLike[str]` is a parameterized generic that `issubclass` rejects;
- the domain test uses `issubclass` over the value's real type, not
  `isinstance`. A proxy that overrides `__class__` satisfies `isinstance`
  against a supported type while remaining a different object, and `str()` on
  it would put that object's `repr` on the command line. The real type is not
  spoofable, and `issubclass` still admits genuine subclasses of `str` and
  `Path`.

The boundary, and why a warning or a per-builder opt-out was rejected instead,
is recorded in [Cuprum design](cuprum-design.md) §6.2.6.

`sh.make` resolves its catalogue before building the argv path, through
`_resolve_catalogue` in `cuprum/sh/factory.py`: an explicit `catalogue`
argument, then `current_context().catalogue`, then `DEFAULT_CATALOGUE`. The
context field is populated by `CuprumContext.narrow()`, which sets the derived
context's catalogue through `_resolve_narrowed_catalogue`: a `ScopeConfig`
without a catalogue retains the parent's catalogue, and one that names a
catalogue replaces it. Resolution happens once, at construction. `sh.make`
looks the program up in the resolved catalogue, and the returned builder closes
over the resulting `ProgramEntry`, so a builder keeps serving its program after
the scope that selected it has exited. Changing the resolution order means
changing `_resolve_catalogue`, not the coercion path; keep the lookup out of
`build_argv`, which performs no catalogue work.

Property coverage for this contract lives in
`cuprum/unittests/test_sh_property_based.py`; the drift guard pinning the
reserved run-option names to `SafeCmd.run_sync` lives in
`cuprum/unittests/test_sh.py`. Update those properties whenever argv
construction semantics change.

The positive half of the static-check contract is the checked-in fixture
`cuprum/unittests/typing_fixtures/sh_make_valid.py`, which the repository-wide
`make typecheck` run walks as ordinary source. The negative half is
`cuprum/unittests/test_sh_typing_contract.py`, which writes each rejected call
to a temporary directory and requires the pinned `ty` to report
`invalid-argument-type` with a non-zero exit. Those negative cases stay outside
the repository-wide check scope deliberately: a file the checker is meant to
reject cannot be checked in without failing the gate.

The checker subprocess receives an explicit fixture path, project directory,
and the empty `cuprum/unittests/typing_fixtures/ty.toml` configuration. This
keeps temporary fixtures independent of ancestor projects and user settings: an
unrelated configuration must neither broaden the checked file set nor suppress
the expected diagnostics. The hostile-ancestor regression exercises both valid
and invalid calls under an unrelated project.

The protocol lives in `cuprum/sh/builder.py` and is deliberately not
`typing.runtime_checkable`. `safe_cmd` must not import it back, because the
protocol imports `SafeCmd` from `safe_cmd` and the reverse import would close a
cycle.

## Program catalogue duplicate diagnostics

`ProgramCatalogue` indexes project settings in two passes: first by project
name, then by program ownership. Keep duplicate diagnostics structured so tests
and configuration tooling can assert on fields instead of parsing messages.

- `DuplicateProjectError` is raised for repeated project names and exposes the
  duplicated name as `project_name`.
- `DuplicateProgramError` is raised when a program is claimed by more than one
  project and exposes the contested `program` plus the existing owner's project
  name as `owner`.

Both exceptions intentionally subclass `ValueError` to preserve compatibility
with callers that already treat catalogue construction failures as invalid
configuration.

## Stream line-splitting properties

Line callbacks in the Python stream backend use the helpers in
`cuprum/_stream_line_boundaries.py`.

`_LineAccumulator` is what the drain actually feeds. Text arrives one decoded
chunk at a time, so the earlier concatenate-and-rescan approach copied the
whole pending line on every chunk and searched it again: quadratic work and
unbounded memory for a child that never sends a terminator. The accumulator
instead retains the pending chunks in a deque and searches only the new chunk
for the next boundary, so the total work is linear in the decoded text and
appending never copies what is already held.

Its contract is the following:

- `feed(text)` consumes one decoded chunk and returns the completed lines it
  unlocked, in stream order. `finish()` returns the final unterminated line, or
  `None` when nothing is pending.
- The recognized boundaries match `str.splitlines()`: CRLF, LF, CR, VT, FF,
  FS, GS, RS, NEL, LS, and PS. Exactly one terminator is stripped per line and
  terminators are never part of the event text.
- A chunk ending in a lone `"\r"` sets an internal skip-next-LF flag rather
  than emitting the line, because the next chunk may begin with `"\n"` and
  complete a CRLF pair. That flag is also why `finish()` returns an empty line
  for a stream that ended in a bare carriage return with nothing pending before
  it; when text was pending, `finish()` returns that text, so `"line\r"` yields
  `"line"`.
- `max_line_chars` bounds the *content* retained for one line. Terminators are
  not counted, so a line of exactly the bound followed by a terminator emits
  one event rather than a fragment plus an empty one. A longer line is emitted
  as fragments of exactly the bound, as soon as the bound is exceeded rather
  than only at its terminator, so an unterminated run cannot grow without
  limit. Fragments travel through the same awaited sink as complete lines, so
  backpressure is preserved. `None` disables the bound.
- Output is independent of read boundaries: any partition of the same text
  yields the same sequence of events, which is the property the Hypothesis
  suite checks against a `splitlines()` oracle.

`_split_complete_lines(text, *, final=True)` remains for callers that already
hold a complete string, and now lives in the same module. It calls
`text.splitlines(keepends=True)` and returns completed decoded lines plus a
trailing partial remainder, stripping one recognized terminator from each
completed line. Its `final=False` mode holds a trailing lone `"\r"` in the
remainder so a following `"\n"` can complete the CRLF pair; the default
`final=True` treats it as the terminator it then is. The stream drain does not
call this function: `_consume_stream_with_lines` feeds the flushed decoder
output to `_LineAccumulator` and publishes whatever `finish()` returns.

`_strip_line_ending(line)` removes at most one trailing CRLF pair or one of the
individual LF, CR, VT, FF, FS, GS, RS, NEL, LS, or PS boundaries. It does not
normalize or edit interior text.

`_split_complete_lines` and `_strip_line_ending` are re-exported from
`cuprum/_testing.py` so `test_line_splitting.py` can state the
`cuprum._stream_line_boundaries` contract directly without driving subprocess
I/O. `_LineAccumulator` is imported from `cuprum._stream_line_boundaries`
directly by `test_stream_line_boundaries.py`; it is not re-exported. Keep these
helpers private to the package: they are implementation seams, not public user
API.

The `lines()` driver's queue is a separate bound from `max_line_chars`. The
queue holds at most 256 events, which bounds how many *events* can be
outstanding when the iterator is slower than the child; `max_line_chars` bounds
how much text any one of them can carry. Neither bound substitutes for the
other: a queue of small events is bounded by its capacity, and a single event
is bounded by its characters.

`cuprum/unittests/test_stream_line_boundaries.py` contains the direct
accumulator suite, including a Hypothesis property that compares the event
sequence with a `splitlines()` oracle for any chunking of the same text and
checks that no event exceeds the bound.
`cuprum/unittests/test_stream_drain_line_emission.py` checks chunk-independent
line emission against the `splitlines()` oracle at the stream-drain boundary.
`cuprum/unittests/test_stream_drain_line_observation.py` drives the drain
itself with a chunked reader: bounded fragments from an unterminated run, a
line exactly at the bound, the unbounded opt-out, and a spied boundary search
that proves the per-chunk work is linear.
`cuprum/unittests/test_safe_cmd_lines_line_bounds.py` covers the public
`lines()` iterator under the bound, including a reader slower than the child,
which only completes if the bounded queue's backpressure carries the events.
`cuprum/unittests/test_output_option_line_bounds.py` owns the option's
construction rules, and `cuprum/unittests/test_pipeline_line_bounds.py` owns
the pipeline resolution. These focused modules were split out of larger test
suites so each stays below the 400-line file limit and keeps one cohesive
subject. `cuprum/unittests/test_line_splitting.py` keeps the property suite for
`_split_complete_lines` and `_strip_line_ending`. Hypothesis generates text
with mixed recognized line endings and checks that normalized text is
preserved, the final remainder is partial, and stripping is idempotent.
CrossHair runs PEP 316 (Python Enhancement Proposal 316) contracts over bounded
symbolic inputs for the same invariants. CrossHair is a development dependency
only; the tests skip the symbolic checks whenever CrossHair cannot run on the
active interpreter. Rather than hard-coding a Python-version gate, the suite
probes CrossHair at import time and degrades to skipping only for expected
availability failures: a missing dev dependency (`ImportError`) or an
interpreter whose opcode set CrossHair cannot yet trace
(`crosshair.tracers.TraceException`, as with the `CALL_KW` gap on early Python
3.15 betas, issue #109). Any other probe exception is allowed to propagate so
that unexpected import failures stay visible. The probe self-resolves once
CrossHair supports the interpreter.

When changing `_LineAccumulator`, `_split_complete_lines`, or
`_strip_line_ending`, run:

```bash
uv run pytest -q cuprum/unittests/test_stream_line_boundaries.py \
  cuprum/unittests/test_line_splitting.py \
  cuprum/unittests/test_stream_drain_line_emission.py \
  cuprum/unittests/test_stream_drain_line_observation.py
```

Run `make test` before committing so the stream behaviour and the pure helper
contracts stay aligned.

## `cuprum/context/` package layout

`cuprum/context.py` exceeded the 400-line ceiling and mixed four concerns with
different audiences and change cadences, so it is now a package whose context
surface is re-exported from `cuprum/context/__init__.py`:

- `cuprum/context/env_overlay.py` — pure overlay merging and rendering
  (`EnvMode`, `UNSET`/`UnsetType`, `merge_env_overlays`, `render_env`,
  `_render_env_base`, `resolve_env`, `_coerce_env_overlay`); no `ContextVar`
  dependency.
- `cuprum/context/core.py` — the `CuprumContext` domain dataclass and timeout
  validation. It re-exports `ScopeConfig`, the `ContextError` package-level
  root of the domain exception hierarchy, its `ForbiddenProgramError` subclass,
  and the before/after hook type aliases, all now defined in
  `cuprum/context/_scope.py`.
- `cuprum/context/_scope.py` — `ContextError`, `ForbiddenProgramError`,
  `ScopeConfig`, and the `BeforeHook`/`AfterHook` type aliases, split out of
  `core.py` to keep it under the 400-line ceiling.
- `cuprum/context/state.py` — the `ContextVar` plumbing (`current_context`,
  `get_context`, and the internal set/reset helpers).
- `cuprum/context/scoped.py` — `_ScopedContext` and `scoped`, which narrows a
  `CuprumContext` from either `ScopeConfig` or `ProgramCatalogue` and restores
  the prior context on exit. `registration.py` re-exports `scoped` for
  compatibility.
- `cuprum/context/registration.py` — the `_TokenRegistration` base, the
  registration handles, and the `allow`/`before`/`after`/`env`/`observe`
  factories.

Most context importers are unaffected. `ExecHook` is the exception: its
definition site is `cuprum.events`, it remains available from top-level
`cuprum`, and it is not re-exported by `cuprum.context`. Keep each module under
400 lines; new context features go in the module matching their concern.

## Pipeline execution helper contracts

Pipeline and command execution use small internal helpers whose names expose
their command-query separation contract:

The separate `_enforce_allowlist` and `_collect_hooks` operations supersede the
former combined `_run_before_hooks` helper. Keep authorization as an explicit
command and hook collection as a side-effect-free query; do not recreate the
combined boundary in `_pipeline_types`.

- `_enforce_allowlist(cmd)` is a command. It reads the active context and
  raises `ForbiddenProgramError` when `cmd.program` is not allowed. It must run
  before any before-hook dispatch.
- `_collect_hooks(ctx)` is a query. It copies the hooks already present on
  `ctx` and does not enforce access, dispatch hooks, or mutate the context.
- `_emit_exec_event(hooks, event)` is a dispatcher query over hook return
  values. It invokes synchronous observe hooks inline, schedules awaitable hook
  results as `asyncio.Task` instances, and returns those tasks to the caller.
  If a later hook raises during an ordinary phase, `_ExecEventEmissionError`
  carries the tasks scheduled before the failure so cleanup can still await
  them. During `settled`, dispatch attempts every hook before surfacing the
  first synchronous failure, so stateful adapters can release execution state;
  the error carries all scheduled tasks for cleanup.
- `_write_to_stream_writer(writer, chunk)` is a write command with a semantic
  result. It returns `_WriteOutcome.OPEN` after a successful write/drain and
  `_WriteOutcome.CLOSED` when the downstream pipe closes early. The caller
  keeps writer ownership and closes it exactly once.

`_emit_observe_hook` classifies a hook's *result*, not its hook, and the order
of its checks is a hot-path contract rather than a detail:

- `result is None` returns without scheduling. One synchronous hook runs per
  observed line, so this identity check is the first thing dispatch does after
  the call returns.
- `type(result) is types.CoroutineType` schedules a native coroutine. An
  `async def` hook always returns one, and the exact type test keeps the
  general fallback off the common asynchronous path. The coroutine type cannot
  be subclassed, so the check is total for native coroutines.
- `inspect.isawaitable(result)` decides every remaining shape: objects with
  `__await__`, generator-based coroutines, and awaitables returned through a
  decorator, `functools.partial`, or a mock.

A scheduled result is wrapped in `_await_awaitable` so a task can be created
for any awaitable, not only a coroutine. The task is named
`cuprum.observe.<phase>`, appended to the caller's list inside the dispatcher
so the caller owns it before dispatch continues, and logged at `DEBUG` with the
running count. The wrapper logs `observe_hook_task_started` and
`observe_hook_task_finished`; a non-cancellation exception logs
`observe_hook_task_failed` with `exc_info` and is re-raised, so the task's
failure still reaches whoever awaits it. Cancellation is never logged as a
failure, and is classified by asking whether `asyncio.CancelledError` is a
superclass of `type(error)` rather than with `isinstance`: `isinstance` consults
`__class__`, which a hook exception may define to raise, and such an error
would escape the handler instead of being wrapped and reported.

A hook that raises during an ordinary phase ends the dispatch: the exception is
wrapped in `_ExecEventEmissionError` with the tasks scheduled so far, and raised
`from` the original. Classification itself runs outside that handler, so an
error raised while classifying — a result whose `__class__` or `__await__`
access raises — escapes unwrapped, and the tasks scheduled before it never
reach the caller. The harness described under "Verifying dispatch against a
specification oracle" below treats that escape as part of the contract rather
than an accident.

`SafeCmd.run()` enforces the allowlist, then collects hooks from the current
context, emits the `plan` event, runs before-hooks, and delegates subprocess
execution to `_execute_with_hooks`. Pipeline execution follows the same
ordering per stage: `_build_pipeline_observations` in
`cuprum/_pipeline_observation.py` enforces every stage before collecting hooks,
then `_emit_plan_events_and_run_before_hooks` emits and dispatches. The
`_pipeline_internals.py` compatibility exports do not own those setup helpers.

Observe hooks can return awaitables. Single-command execution and pipeline
execution both keep a `pending_tasks` list and pass it into every
`_StageObservation`. For pipelines, all stage observations share that list on
the same asyncio event loop. Appending a task is synchronous Python bytecode
and the event loop does not pre-empt an `emit()` call halfway through the list
append, so no explicit lock is required. Do not call `_StageObservation.emit`
from a worker thread; marshal back to the execution loop first.

That list is bounded. `_OBSERVE_TASK_CEILING` (256, in
`cuprum/_observe_task_retention.py`) caps the unfinished tasks one execution
retains. It matches `_LINE_QUEUE_CAPACITY` in
`cuprum/_line_stream/line_queue.py`: the two describe the same quantity — how
much asynchronous work one observed run may have in flight. Because a line
event is emitted per decoded line even with capture off, an unbounded list lets
a chatty child exhaust parent memory. The rules:

- `_prune_finished_hook_tasks(pending_tasks)` mutates the list **in place**.
  Never rebind it: every pipeline stage retains into the same object, and a new
  list would leave the other stages appending somewhere finalization never
  drains. It keeps every unfinished task plus the earliest failed or cancelled
  task in list order, because that is exactly what `_wait_for_exec_hook_tasks`
  would raise from an unpruned gather. Later failures are dropped only after
  `task.exception()` has retrieved them, so pruning cannot manufacture a "Task
  exception was never retrieved" warning. Check `task.cancelled()` before
  `task.exception()`: calling the latter on a cancelled task raises its
  `CancelledError`.
- `_StageObservation._retain_hook_tasks` extends the shared list and prunes once
  its raw length reaches the ceiling. It also retains the prefix tasks carried
  by `_ExecEventEmissionError`, so a failing synchronous hook cannot orphan
  work scheduled before it.
- `_admit_hook_capacity` is the admission **command**, `_prune_for_capacity` the
  capacity decision it records, and `_await_hook_capacity` the wait.
  `_prune_for_capacity` is a command rather than a query: reaching the ceiling
  prunes settled tasks in place before the slot count is judged, so the
  mutation is part of the decision rather than a side effect a caller might
  mistake for a pure `has_*` read. Below the ceiling it takes a fast path over
  the raw list length. The wait uses `asyncio.wait(..., FIRST_COMPLETED)`
  rather than `asyncio.gather`: gathering would block until every task settled,
  and cancelling the waiter must release only the wait, never the observer
  tasks the execution still owns and drains. Capacity is admitted once per
  event rather than once per task, so the bound to assert is
  `ceiling + hooks_per_event - 1` unfinished tasks, plus at most one retained
  settled failure in the raw list. Non-line events bypass admission entirely:
  only the line callback calls the admission pair, so lifecycle and terminal
  events may still add their own hook tasks.
- `_compose_line_callbacks` admits before dispatch. With capacity it emits the
  line's observation synchronously and returns the caller's `on_line` outcome
  unchanged, with no suspension point between the check and the task append.
  Without capacity it returns a coroutine that awaits capacity, dispatches the
  observation, then calls `on_line`. Observation stays ahead of `on_line`, and
  a failing synchronous observation prevents `on_line` from running at all. The
  deferred line's `LineEvent` is stamped before the wait, so `LineEvent.at`
  reports when the line was decoded and never includes observer backpressure;
  `ExecEvent.timestamp` stays the wall-clock moment the event is emitted.

Retention is observable. `_RetentionTelemetry` in
`cuprum/_retention_telemetry.py` records one stage's admission timeline: the
depth and high-water mark of the shared list, admissions and refusals, pruned
tasks and pruned failures, and the count and duration of capacity waits.
`_StageObservation.retention_telemetry` creates it on first use, so a run
nothing observes pays nothing and every existing positional construction of the
observation keeps its arguments. The counters are per stage, but `depth` and
`max_depth` read the list every stage shares, so they describe the run. Every
record carries the same fixed `cuprum_*` field set — the execution's
correlation token, the closed phase name, the ceiling, and the counters — and
nothing else: no argv, decoded line, or error message. That bounds each
record's contents and the values it can be labelled with, not how many records
are written: a run held at the ceiling still writes one admission record per
line it admits, so lower the level when a child floods output. Entering
backpressure logs once at `INFO`; admissions, prunes, and each wait's exit log
at `DEBUG`. `record_wait_outcome` wraps `record_wait` for the wait's `finally`
path: a projection failure is logged when the recorded outcome is `cancelled`,
so it cannot replace the `CancelledError` the caller is receiving, and is
re-raised for every other outcome. `_RetentionTelemetry._fields` prefixes the
per-record values it is handed, so a per-prune delta lands as
`cuprum_prune_delta` and cannot overwrite the running `cuprum_pruned` total.
Callers that supply no recorder (the retention helpers default
`telemetry=None`) still get the behaviour, only without the logs.

The same samples feed the bundled adapters through a sink port.
`_RetentionMetricsSink` in `cuprum/_retention_telemetry.py` is a runtime-
checkable protocol with one method, `report_retention(sample)`;
`_StageObservation.retention_telemetry` discovers the observe hooks that
implement it once, when it first builds the recorder, using the same
`isinstance`-over-hooks pattern as `_PipelineWaitReporter`. Adapters therefore
stay plain exec hooks with no registration API. Two mixins project the samples:
`_RetentionMetricsMixin` in `cuprum/adapters/_retention_metrics.py` emits
`cuprum_observe_hook_depth` and `cuprum_observe_hook_capacity_wait_seconds`
histograms plus `cuprum_observe_hook_saturations_total`,
`cuprum_observe_hook_pruned_total`, and
`cuprum_observe_hook_pruned_failures_total` counters, labelled only by the
closed `phase` and `outcome` values. The two pruned counters sum dropped
*tasks*, not prune operations, so a prune that drops nothing moves neither and
a successful admission has no metric of its own; `_RetentionTracingMixin` in
`cuprum/adapters/_tracing_retention.py` records a
`cuprum.observe_task_capacity_wait` span event carrying `operation`, `outcome`,
`wait_seconds`, `depth`, and the phase, for the async wait boundary, plus a
`cuprum.observe_task_retention` event for a prune only when it actually dropped
settled tasks. Depth and saturation samples are not traced at all: they arrive
on the per-line path, so projecting every one would grow the span with the line
count, which is the failure class the bound removes. The two traced kinds share
that path, so each is recorded through `record_span_event_once` at most once
per execution span. That helper and the plain `record_span_event` share
`_append_span_event`, which finds the execution's open span and appends under
its lock; the `_SpanEvent.once` flag makes it remember the event name in the
open span's own `once_events` set and skip a repeat, so the bound is per
execution and is discarded with the span. `record_span_event` does not
deduplicate, so use it only for events that should repeat. The metrics mixin
still counts every capacity wait by outcome and every task a prune drops, so
the repetition stays observable. The per-run `exec_id` is deliberately never a
metric label: it correlates the log record and the span and would otherwise
multiply every series by the number of runs. Both mixins are bases of the
existing `MetricsHook` and `TracingHook`. Only the tracing mixin records
through the shared span-event helpers, so the active-span, closed-span, and
once-per-execution rules live in one place; the metrics mixin labels its
collector calls directly.

Tests for the bound are split by level.
`cuprum/unittests/test_observe_task_retention.py` covers pruning, capacity, and
cancellation isolation. Its capacity-wait case releases exactly one held task
and asserts the waiter returns while the other two stay unfinished; the settled
task is pruned from the shared list in place, so hold task references rather
than list indices when asserting on it. That is what distinguishes
`FIRST_COMPLETED` from a gather. Its two-producer handoff case starts two
waiters behind one held slot and has the woken producer append its task
synchronously, as the emitter does; only one may be admitted, so a freed slot
is refilled before it can be spent twice.
`test_observe_task_retention_property.py` holds pruning to the outcome
finalization reports with Hypothesis: one property compares a single prune with
an unpruned drain over success, failure, cancellation, and pending sequences,
and a second generates several prune steps interleaved with new spawns, earlier
tasks that only fail later, and tasks cancelled after every prune, comparing
the reported outcome with the unpruned run each time.
`test_observe_task_retention_callbacks.py` covers the composed callback with a
patched ceiling (patch `cuprum._line_event_emitter._OBSERVE_TASK_CEILING`,
never the shared constant; the emitter module is where the ceiling is read, so
patching a re-export in the composing module would leave the real call site
unchanged): the deferred dispatch, the decode-time stamp a deferred line keeps,
the per-event overshoot, and the ordering guarantee that a failed observation
never reaches `on_line`. `test_observe_task_retention_telemetry.py` covers the
recorder's counters and the field set of its records; `test_retention_sink.py`
covers the sink port, the injectable clock, and the projection failure policy —
a failing sink surfaces on the path it served, but is logged instead of
replacing the `CancelledError` that ended an abandoned wait. The clock makes a
capacity wait's recorded duration exact and is asserted even for a cancelled
wait. `test_retention_metrics.py` and `test_tracing_retention.py` pin each
adapter's names, values, and label or attribute set.
`test_line_observe_retention_projection.py` then installs both adapters on one
flooded real child, so both project the same retention samples, and holds the
child's span to exactly one capacity-wait and one retention event. The split
keeps each module inside the repository's file-size ceiling.

The real-child cases share their scaffolding in
`cuprum/unittests/test_line_observe_support.py`: the chatty child and pipeline
builders, the observe hooks, the `_emit_event` spy, and the delivery assertion.
The spy records `len(observation.pending_tasks)` after each emission to measure
the high-water mark, and `monkeypatch` installs it so a failing test cannot
leave the dispatcher wrapped for the rest of the session.

`test_line_observe_backpressure.py` runs the hook matrix — fast, slow, blocked,
and failing hooks over 20,000, 2,000, 5,000, and 600 lines — twice: once with
capture on and once with capture off. The uncaptured run is the regression
configuration, and it registers a no-op `on_line` sink because cuprum folds a
stream that nothing consumes to DEVNULL; without the sink no line event would
be emitted and the test would pass vacuously. The blocked case proves delivery
pauses at saturation and resumes losslessly; the timeout case proves a blocked
observer holds final completion rather than being abandoned.

`test_line_observe_pipeline_backpressure.py` makes both pipeline stages flood
their own stderr, so two producers dispatch line events concurrently. It
asserts one shared pending-task list object across both stages and a single
bounded high-water mark, which a per-stage bound would not produce.

`test_line_observe_child_backpressure.py` distinguishes reader-side
backpressure from child-write backpressure. The child writes 4,000 lines of 1
KiB each — well past any pipe buffer — and flushes a progress marker to a side
file every 50 lines. While the observer is gated shut the marker stops
advancing, which is evidence the child is blocked in `write` because the parent
stopped reading, rather than merely slow to produce. Releasing the gate lets it
finish, and the last marker reads `done`.

### Presentation-sink session lifecycle

`SessionStart` remains unchanged. Single-command sessions pass the full argv to
sinks; pipeline sessions pass an empty argv tuple. Custom sinks own the
disclosure policy for command-session argv. The GitHub Actions adapter renders
`SessionStart.argv` only when `argv_title=True`, and an explicit `title` wins
over that opt-in. With the opt-in, the group title is the plain space-joined
argv. Otherwise, the group title is `start.label`. Its annotation title is
`title or start.label`; pipelines use `pipeline` as their default label. Since
the group header is written before the child starts and independently of echo
and capture, argv titles can disclose secrets to job-log readers.

When `RunOutputOptions.sink` is set, both runners owe the sink's session a
close on every terminal path. The shared mechanics live in
`cuprum/_sink_lifecycle.py`; the contract (see
[ADR-013](adrs/adr-0013-opt-in-github-actions-presentation-sink.md)):

- `_SinkBracket.open` opens the session *before* any subprocess starts — from
  `_command_session_start` for a single command and from
  `_prepare_pipeline_config` for a pipeline. The bracket is the take-once owner
  of the session, and framing is the adapter's own business: `open_session`
  writes it before returning, with no hook and no duck typing, so child output
  can never appear above the group opening. A declined activation (`None`)
  leaves the bracket empty and the run unchanged with nothing to unwind.
- Stream configuration routes echoed stdout and stderr through the bracket's
  `session.log` when a session is active, replacing the default destinations
  for that run only. A session can expose `redirects_echo = False` to retain
  the original echo destinations while continuing to use `session.log` for its
  own workflow commands; the GitHub Actions adapter does this when only failure
  annotations are enabled.
- Every terminal path finalizes through the sink bracket, which releases the
  session and delegates to `_close_sink_session` with a bounded
  `SessionOutcome`. The close is exactly-once — only the first reaches the
  adapter — so a later guard cannot overwrite an early, precise outcome. With
  bounded delivery, it runs on a daemon finalizer serialized with worker
  writes; the run waits for the delivery grace and terminal framing may remain
  open if an active destination write never returns. `_outcome_for_result` maps
  a completed run's exit code and `_outcome_for_error` maps timeout,
  cancellation, and earlier failures. A pipeline reports its first failing
  stage's exit code through `_pipeline_result_outcome`
  (`cuprum/_pipeline_sink.py`). Only categorical detail reaches the terminal
  outcome; `SessionStart` still carries argv, and each adapter decides what to
  project from it.
- The close runs before the shielded task drain, deliberately: the drain can
  aggregate a failing after-hook or observe task into a `BaseExceptionGroup`,
  so closing afterwards would record the aggregate in place of the precise
  timeout or cancellation, and a drain that raised would skip the close
  entirely.

The adapter's wire vocabulary lives apart from its framing lifecycle.
`cuprum/sinks/_github_actions_commands.py` owns the escaping for
workflow-command data and property positions — the runner applies different
replacements to each — the unpredictable stop-commands token, the frame writer,
and the failure-annotation builder, while `cuprum/sinks/github_actions.py` owns
the session that decides when each block may be published. The session imports
the helpers by name, so `cuprum.sinks.github_actions._new_stop_token` stays the
patch point its tests use; keep that seam by importing the helper rather than
reaching into the helpers module from a test. The split also keeps the session
module inside the 400-line ceiling: a new workflow command adds its escaping
and framing in coordination across the two modules, and neither moves back to
shorten a file.

Overlapping grouped sessions coordinate through
`cuprum/sinks/_github_actions_lease.py`. The registry keys one entry by
`id(destination)` and verifies it with `is`, holding a strong reference so a
live entry's key cannot be reused. A short registry lock covers lookup and
insertion only; each destination's lock covers state transitions and the frame
writes made through the session's `_write_frames`. That preserves the lock order
`_SinkBracket.writer_lock` → destination lease lock and never reverses it. The
first grouped session writes the group and stop command; later sessions join,
write nothing, and adopt its token. The final close writes the resume token and
`::endgroup::`, publishes deferred annotations in close order, and retires and
removes the entry. Lookup retries after acquiring a destination lock that turns
out to belong to a retired entry, so a waiter never joins a dead lease. A
synchronous open acquires the destination lock with a one-second bound and
raises `TimeoutError` rather than waiting indefinitely behind a stalled frame
write. An annotation-only close uses the same bound but leaves the annotation
queued when it expires, so the active grouped close or the next idle drain
publishes it in close order; a grouped close waits for the in-flight
publication instead, because abandoning its holder share would leave the lease
permanently open. Bounded delivery runs those waits off the loop. A finalizer
that outlives its caller's grace can still be a daemon at interpreter exit, so
queued annotations it has not drained are lost, matching the existing
bounded-delivery policy. A destination whose synchronous write needs the loop
to progress already violates the `IO[str]` contract at its first frame. A close
on a bounded-delivery daemon serializes under the bracket writer lock and then
the destination lock. A concurrent open therefore either acquires the lock
first and joins the existing lease, waits past ``acquire_timeout_s`` and raises
`TimeoutError` without starting a lease, or acquires the retired entry after
the close finishes within that wait, retries the lookup, and opens a fresh
lease; it never shares the retired one. A failed opening, release, or
annotation retires the entry and drops remaining deferred annotations; an
unclosed grouped session keeps its lease, which is fail-closed by design. If
the failed block may have delivered its stop command, the destination can stay
shielded on that lost token, so later sessions' frames are ignored until a
valid resume arrives; the adapter never publishes a resume it cannot verify.

The lease's structured records live in
`cuprum/sinks/_github_actions_lease_log.py`. That module reports through the
`cuprum.sinks.github_actions` logger and delegates emission to
`cuprum/_fail_open_logging.py`, whose `_emit_record` suppresses `Exception` and
`CancelledError` raised by record formatting, filters, or handlers. It does not
suppress other `BaseException` subclasses, so a handler raising `SystemExit` or
`KeyboardInterrupt` still propagates. `cuprum/_timeout_reporting.py` uses the
same boundary, so an `Exception` or `CancelledError` raised by a diagnostic
cannot change bookkeeping or replace the primary exception; a `SystemExit` or
`KeyboardInterrupt` from a handler can still replace it.

The coordinator captures an immutable transition or failure event while it
holds its locks and hands it to a `LeaseObserver` only after releasing them, so
a logging handler cannot re-enter the lease and block on a non-reentrant lock.
Observer calls are fail-open for `Exception` and `CancelledError`: those cannot
change holder accounting or replace the publication error. Other
`BaseException` subclasses, including `SystemExit` and `KeyboardInterrupt`,
still propagate. The default observer writes the records; tests inject
recording and raising observers. Each transition (`open`, `join`, `release`,
`contend`, `queue`, `defer`, `abandon`, and `retire`) is a debug record, and
each failure boundary (open, release, annotation drain, and a bounded lock wait
that raises `TimeoutError`) is one warning. An annotation-only close whose lock
wait expires is not a failure: it records the debug `defer` transition and
leaves the annotation queued for the holder's final close. `contend` records a
close that found the destination lock held; `queue` records an annotation
entering the deferred queue; `defer` records an annotation-only close leaving
it queued behind a busy destination; `abandon` records a submitter that found
its entry already retired. Records carry structured `extra` fields: `event`,
`operation`, `holders`, the pending or dropped annotation count, and
`destination_type`; a failure adds `error_category`, the exception's type name.
They never carry the stop token, annotation text, or a frame body, and the
exception message is withheld because it can embed paths or other variable
content.

`dropped_annotations` is the queue depth at the failure boundary. The drain
removes a block before writing it, so a block whose write or flush fails is not
included in the count, even though its bytes may have reached the destination;
the field names the annotations still queued and discarded. A bounded
`acquire_lock` failure is the exception: it reports zero because nothing is
discarded, and the queued annotations remain queued for a later close. The
library only emits records; it installs no handler or subscriber.

`GitHubActionsSession` and `GitHubActionsSink` accept a `leases` constructor
parameter. `None` selects the process-wide `_StopCommandLeases` registry, so
sessions on one destination share a lease without extra wiring; tests inject an
isolated registry and may set `acquire_timeout_s`. `_StopCommandLeases` exposes
`acquire`, `release`, and `annotate`; the session never touches an entry
directly.

The runner model in `tests/helpers/github_actions_runner_model.py` parses a log
stream the way `ActionCommand.TryParseV2` and `ActionCommandManager` do: it
tracks the active token and reports which lines the runner would interpret,
including CR, LF, and CRLF boundaries and a final unterminated line at EOF.
Legacy `##[...]` forms are out of scope: Cuprum emits only the modern form, the
lease suppresses them too while active, and a legacy resume needs the
unguessable token. The overlap tests assert through that model rather than
searching for commands in the text, because a command-shaped line inside an
open lease must count as inert, not as a leak. The `_new_stop_token` import
seam described above remains the patch point; the lease coordinator receives
the drawn token and never draws one itself.

`RunOutputOptions` keeps the identity of an adapter it synthesized in private
`_synthesized_sink` metadata. The initializer compares identity so
`dataclasses.replace` can rebuild only that options object's adapter when the
flags change. Passing the adapter to a new `RunOutputOptions(sink=...)` leaves
the new object's provenance empty, so the supplied sink remains explicit even
when both convenience flags are false. Keep this metadata local to option
synthesis; other adapters should use `GitHubActionsSink` directly.

When adding an exit path to `_execute_with_hooks` or the pipeline runner, close
the run's bracket in the same change. A path that skips the close leaks the
stop-commands lease and leaves the group open for the rest of the job log.

Private helpers emit diagnostic logs rather than installing a global metrics or
tracing backend. Hook scheduling and hook failures use the
`cuprum._observability` logger with structured `extra` fields such as
`cuprum_phase`, `cuprum_program`, `cuprum_error_type`, and
`cuprum_scheduled_task_count`. Stream early-close decisions use debug-level
records on the `cuprum._streams_pump` logger and include
`cuprum_discarded_bytes` when upstream bytes are drained after the downstream
writer has closed. Suppressed writer cleanup failures remain debug-level
diagnostics with `cuprum_operation` and `cuprum_error_type`, because they are
expected during already-closed pipe teardown. User-facing metrics and spans
remain the responsibility of observe-hook adapters such as `MetricsHook` and
`TracingHook`, which consume `ExecEvent` values without coupling core execution
to a telemetry vendor.

Line observation emits at most one debug record per output stream when its
configured character bound first produces fragments. The record uses fixed
`stdout`/`stderr` stream names, the `bounded_fragments_emitted` outcome, and a
bucket for the configured limit. It contains no child output or exact limit,
and does not alter the public `LineEvent` shape.

`MetricsHook` keeps that consumption in two halves. The pure
`_metric_operations` reducer maps an `ExecEvent` to a tuple of `_CounterOp` and
`_HistogramOp` records, and `_apply` is the only step that reaches the
`MetricsCollector`. The reducer is therefore the single source of truth for
which counters and observations each phase yields, and it can be property
tested without a collector at all — `test_metrics_adapter_stateful.py` drives
random event streams through it and checks the accumulated totals against an
independent phase-count oracle.

Two consequences are worth preserving when changing the mapping. Labels are
projected only when the reducer yields at least one operation, so a `plan`
event never touches `event.program` or the project tag. And the reducer is
total over `ExecPhase` — every declared phase has an arm, including
`capture_eof_grace_expired`, with `plan`, `stdin`, `exit`, and `settled`
handled directly and the remaining phases routed through `_PHASE_COUNTERS` —
and fail-closed beyond it: any other phase raises `_UnhandledMetricsPhaseError`
rather than being silently dropped. That is deliberate, and its cost is worth
stating plainly. A hook exception is not swallowed, so adding a value to
`ExecPhase` without adding an arm here would raise for every caller that has
already registered `MetricsHook`. A new phase therefore cannot reach metrics
without a decision in this reducer. The structured logging adapter is fail-open
by contrast, formatting an unrecognized phase generically.

Applying the operations is deliberately non-atomic, and that is a contract
collectors rely on rather than an implementation detail. An `exit` event yields
the resource-measurement counter and up to three resource histograms (maximum
RSS, user CPU, and system CPU, each only where that figure was measured).
`settled` yields the terminal-category counter, the failure counter for every
outcome except `exit_zero`, and the duration observation when measured. Each
operation is a separate collector call, so a collector that raises part-way
through leaves earlier calls applied. The exception propagates out of the hook;
on `settled`, dispatch still gives later hooks a chance to release their state
before `_StageObservation.emit` re-raises the first synchronous failure. A
collector that must not fail the user's command has to swallow its own errors.
Labels are extracted once before the operation loop and are read-only within
it. A collector must treat each call as independent and must not infer a
duration observation from a failure increment. No operation identifier is
passed, so a repeated call increments again; the hook does not retry. See the
metrics-hook dispatch figure in [the design document](cuprum-design.md) and
`test_metrics_adapter_stateful.py` for the contract.

### Choosing a test shape per observe hook

The three observe-hook adapters are verified differently, and the difference is
driven by whether the hook accumulates state across events rather than by
preference:

Table 1: verification shape for each observe hook, and why

| Hook                      | Shape                                                        | Why                                                                                                                        |
| ------------------------- | ------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------- |
| `TracingHook`             | `RuleBasedStateMachine` (`test_tracing_span_stateful.py`)    | holds `_active_spans` keyed by `ExecId`; the interesting bugs are correlation and drain failures across interleaved events |
| `MetricsHook`             | `RuleBasedStateMachine` (`test_metrics_adapter_stateful.py`) | accumulates counters and histograms, checked against an independent phase-count oracle                                     |
| `structured_logging_hook` | `@given` properties (`test_logging_adapter_properties.py`)   | holds no state at all: one record per event, no map to drain                                                               |

A state machine over the logging hook would generate interleavings that cannot
distinguish any two implementations, because nothing carries between events.
Its risks are per-event and shape-dependent instead: an `extra` key colliding
with a reserved `LogRecord` attribute — which raises inside the caller's
logging stack, not in cuprum — a phase falling through the level map, and a tag
value that `JsonLoggingFormatter` cannot serialize. `ExecEvent.tags` is typed
`Mapping[str, object]`, so arbitrary values are in contract, which is why
`_json_serializable` and `json.dumps(..., default=str)` both exist and why the
generator must produce values that are not JSON-native.

Only `TracingHook` has an active map, so "the active map drains correctly" is a
claim about that hook alone; `test_tracing_span_stateful.py` asserts it
directly by cross-checking `hook._active_spans` against a model after every
step.

### Verifying dispatch against a specification oracle

`_emit_exec_event` promises something about *sequences* of hooks, not about any
one hook: exactly the awaitable results are scheduled, in hook order, up to the
first that raises; a settled dispatch runs every hook before it surfaces the
first failure; and each task can be paired with the hook result that produced
it. Per-shape assertions would pin examples of that promise without checking it
over sequences, so these tests state the expected outcome independently of the
implementation and compare the real dispatcher against it.

Six modules under `cuprum/unittests/` split the harness by job; the
[repository layout](repository-layout.md#dispatch-specification-harness) lists
what each one owns.

`DispatchExpectation` names the hooks that must run and in what order, the
probes whose results must schedule, every raising hook, and the surfaced
failure — or the awaitability-check error, which escapes unwrapped and takes
precedence. `scheduled_probe_indices` pairs each scheduled task with the hook
that produced it, which is unambiguous because every occurrence of a shape has
the same awaitability.

`mismatch(dispatch, kinds, event, records)` runs one dispatch and reports the
first departure, in a fixed order:

- calls: each probe's call count, then the trace of the probes that ran, so two
  hooks called in reverse are caught even though every count agrees. The trace
  records each probe's position, not its kind, because two probes of the same
  kind would otherwise trace identically;
- failure: whether the error is wrapped, and whether the wrapped error is the
  raising hook's own exception object — or, when the check itself failed, the
  error type that must escape unwrapped;
- tasks: count, order, the `cuprum.observe.<phase>` name, the
  `_await_awaitable` wrapper, and the identity of the wrapped result;
- logs: the scheduling and failure records in emission order, then the task
  lifecycle records as an unordered multiset.

The task view is taken before settlement, because a completed coroutine drops
its frame and the wrapper and wrapped result are only observable at scheduling
time. Settlement comes before the call comparison, because an async hook
records its call only when its coroutine runs, so comparing calls first would
report a correctly scheduled hook as never called.

Lifecycle records are sorted by level, message, and the `cuprum_*` fields,
because a suspension can interleave two tasks' records; each sorted pair is
then compared in full, so the sort key cannot hide an `exc_info` difference it
omits. That is how a task-failure record missing its exception information is
caught.

One shape needs its own mechanism. A failing awaitability check escapes
unwrapped, so the tasks scheduled before it never reach the caller. The
comparison therefore instruments `asyncio.create_task` for the synchronous
dispatch call in `_recorded_tasks`, records each task as it is created,
compares those tasks like any others, and settles them afterwards — so an
example mixing `async_def` with `check_raises` neither loses evidence nor
leaves a pending task behind.

`test_observe_hook_dispatch_properties.py` runs the comparison over generated
hook sequences: `test_dispatch_matches_specification` covers the ordinary
phases and `test_settled_dispatch_matches_specification` covers `settled`. Named
`@example` cases pin every `HOOK_KINDS` entry, so a change to the domain
cannot silently drop a shape. Both properties hold before and after the
result-guarded fast path: they are preservation properties, not a red test.

`test_observe_hook_dispatch_seeded_faults.py` keeps the comparison honest by
running it against dispatchers that misread the contract — scheduling every
non-`None` result, scheduling only native coroutines, calling hooks in reverse,
reversing task order, and emitting a task failure without `exc_info` — and
requiring a mismatch for each. The reversed call order is seeded twice, once
with two different kinds and once with two hooks of the same kind, because only
the second case proves the trace identifies probes and not kinds. A property
that accepts a wrong dispatcher is worse than no property, so a new rule in the
specification needs a seeded fault that breaks it.
`test_observe_hook_dispatch.py` pins the named shapes and patches
`inspect.isawaitable` with a spy that attributes a call through
`_emit_observe_hook.__code__`, which is what proves a `None` result never
reaches the detector; `test_settled_hook_dispatch.py` covers terminal dispatch,
and `tests/behaviour/test_observe_hook_dispatch_behaviour.py` carries the
scenario-level contract.

### Proving event parity across hooks and output modes

The per-line event optimizations of roadmap items 5.2.1 and 5.2.2 promised that
nothing observable changed. Checking each one in its own corner does not test
that promise across the combinations a caller can choose: a defect that set
`env=None` on every line event once passed the whole suite. The
[event-parity suite](repository-layout.md#event-parity-harness) closes that gap
by running a matrix of real children and judging every line event against one
specification.

A *cell* is one (subject, hook kind, output mode) triple. The core matrix is
the full Cartesian product of four hook kinds (`sync`, `async`, `awaitable`,
`mixed`), eight output modes (capture, echo, and a caller line callback, each
on or off), and three subjects (a command, a two-stage pipeline, and
`SafeCmd.lines()`): 96 cells. Sixteen more items cover byte mode and
overlapping concurrent runs. Each item spawns real children, so a cell that
passes proves the behaviour of the production path, not of a double.

The specification is a set of rules in `tests/helpers/event_parity/`, each
returning the violations it found and the number of items it examined. A rule
must examine at least one item exactly where `applies` says it has content, so
a rule that silently stopped examining its subject is caught rather than
reporting a clean run over nothing. The rules consult the tree under test —
`dataclasses.fields(ExecEvent)` and the members of `ExecPhase` — so one checker
judges every revision without branching on which it is:

- **field**: every line event equals its own stage's `start` event outside
  `phase`, `line`, and `timestamp`. `start` is built by the generic `emit`,
  which neither optimization changed, so it is a trustworthy reference; the
  field set is read off `ExecEvent`, so a field added later is covered without
  editing a list.
- **literal**: the fixed fields carry the workload's own literals — programme,
  argv, cwd, env, project, capture mode, tags, and pid — and each child's
  witness file proves it really ran in that directory under that environment.
  This is the only rule that sees a tag the emitter and `emit` got wrong
  together.
- **lines**: each hook's lines are the literal lines, once each, in order; each
  stage emits one `plan`, `start`, `exit`, and `settled`. Because the awaitable
  hook parks past `exit`, this is also the waiting check.
- **time**: each event's timestamp is a distinct fresh reading of the injected
  wall clock, strictly increasing within a (stage, stream), and the k-th
  emission carries the k-th reading taken after the per-stage spawn reads. The
  readings no event carries are exactly one per stage and equal the results'
  `started_at` values, including a `SafeCmd.lines()` result on a tree that
  records its spawn wall-clock reading. That last relation ties an event to the
  reading its own emission took, in the order the hooks observed the emissions;
  it fixes no order between stdout and stderr, which Cuprum does not guarantee.
  The separate monotonic clock lets a line stamped from the wrong clock be
  named as such.
- **hook**: a mixed cell's two hooks receive the same event objects.
- **order**: with a synchronous hook and a callback, each line reaches the hook
  then the callback.
- **mode**: capture, echo, and the callback each leave their own trace, present
  exactly when the mode was on.

A failing cell prints a short report naming the cell, rule, field, event,
expected value, and actual value. To read a failure, start at the `field`: a
`field` rule failure means the emitter dropped or changed a value its stage's
`start` carries; a `literal` failure means a value disagrees with the workload;
a `lines` or `time` failure means the lines themselves diverged. Each rule has
a seeded fault that must be rejected, which is what makes a passing run
evidence.

To add a hook kind or mode, extend the enums in `matrix.py`; the product grows
and `INV-COVER` fails until the new cells exist. A new field the workload can
populate needs a table row in `field_rules.py` and a seeded fault in
`faults.py`; a field only the emitter drops is covered by the `field` rule
without any edit. The historical validation (roadmap item 5.2.3) ran the same
harness against the trees before and after each optimization, judged each
optimization within its own pair of single-commit trees, and is recorded in
[the design document][event-parity-design] and
`docs/execplans/5-2-3-combinatorial-event-parity-suite.md`. It ran three times
as the checker was repaired, and the passes are not interchangeable: the first
compared each line event with its stage's `start` event and checked the
literals for every field but `env_mode`, whose literal it had no row for; it
covered line semantics and which clock readings occur, and read the stage tags
from the event under test rather than checking them. The second added the
`env_mode` literal, the independent attribution, T4, and T5; only the third
added T6, so the reading-sequence relation rests on that pass alone. All three
passes found zero violations.

Stream pumping continues to drain the upstream reader after
`_write_to_stream_writer` reports `_WriteOutcome.CLOSED`. `_pump_stream` closes
the writer in a `finally` block, so writer cleanup runs after success,
exceptions, and cancellation. When that bounded post-close drain reports
`POST_CLOSE_DRAIN_TIMEOUT`, `_pump_stream` also calls
`_release_stream_reader_transport`, which closes the reader transport so an
early-closed stage's producer normally meets a broken pipe instead of a pipe
nobody drains. The release is best-effort: it closes only a present, open
transport, and a failed `close()` is suppressed with a `WARNING` record,
because a pipeline timeout is still what bounds completion when the producer
survives. EOF, `DOWNSTREAM_CLOSED` and the writerless drain keep their earlier
behaviour; cancellation that interrupts the bounded window also attempts the
release before propagating; see
[design section 13.6](cuprum-design.md#136-thread-safety-and-asyncio-integration)
for the rule and its limits. Tests cover this contract at five levels:

- direct helper tests in `cuprum/unittests/test_cqrs_helpers.py`
- runtime behaviour and stream-drain properties in
  `cuprum/unittests/test_stream_pump_runtime_behaviour.py`
- the release and its skip paths in
  `cuprum/unittests/test_stream_pump_reader_release.py`, which uses the
  transport doubles in `cuprum/unittests/_stream_pump_support.py`; reuse those
  doubles rather than writing another fake reader, and reuse the
  `early_close_pipeline` helper in `tests/helpers/catalogue.py` for the
  continuing-producer case, including the forced-fallback behaviour scenario
- observe-task assertions in `cuprum/unittests/test_observe.py`
- CQRS hook and task-scheduling behaviour in
  `cuprum/unittests/test_cqrs_hook_behaviour.py`, covering allowlist
  enforcement, before/after/observe hooks, and async observe-task scheduling

## Opt-in process-group ownership internals

`ProcessGroupPolicy` rides on `ExecutionContext.process_group` and is read as
`resolved_process_group`. The field accepts a policy member or its spelling;
`__post_init__` resolves the string through the `StrEnum`, and an unknown
spelling raises `ValueError` rather than degrading to `INHERIT`. Consumers
inside the package read the resolved view, never the raw field.

`OWN_GROUP` spawns the child with `start_new_session=True`, which makes the
child both session leader and process-group leader, so its group identifier is
its own pid and teardown needs no `os.getpgid` lookup. Ownership is recorded
per spawn — one flag for a single command, one flag per stage for a pipeline —
and teardown reads that record rather than re-deriving it from the policy. A
spawn path that forgets to record ownership therefore degrades to the
direct-child route, which is why the record, not the policy, is the source of
truth at teardown time.

The conversion from policy to spawn arguments is `_ownership_spawn_kwargs`
(`cuprum/_subprocess_context.py`), beside `_cwd_arg`. It is the single place a
policy becomes `start_new_session=True`, and it is applied at the two spawn
sites rather than duplicated: `_subprocess_execution.py` for a single command
and `_pipeline_spawn.py` for a pipeline. A third spawn route that did not call
it would leave its children unowned whatever the caller asked for, so the
function exists to make that omission a missing call rather than a divergent
copy of the keyword.

The module-by-module responsibility table for the process-group ownership seams
now lives in the repository layout guide, under
[supervised-descendant modules][layout-supervised].

For the Linux policy that reclaims a descendant which leaves the group, see
[Supervised descendant internals](#supervised-descendant-internals).

### The liveness probe

`_probe_group(pgid)` answers a null signal to the group, reporting one of
`_GroupProbe`'s three outcomes. The kernel keeps a group addressable while it
has a member, so while the probe answers, the name — the leader's pid — names
*some* live group. What it knows that the direct child's waiter cannot is
whether a descendant is still inside the group the run created.

The guarantee is one-directional, and the difference is worth stating. The
probe is a **veto, never a licence**:

- A probe that has **stopped** answering is conclusive. No group holds the
  number, so it certainly is not this run's group, and no signal may be sent.
- A probe that **still answers** is necessary but not sufficient. It proves
  only that some group holds the number. This run's group could have emptied
  and the kernel could have recycled the number *before* the probe ran, in
  which case the answering group is a stranger's.

So the probe can forbid a signal; it can never authorize one, because no probe
can attribute a live name to this run. Two windows follow, and they are
separate hazards rather than one. The larger is reuse **before** the probe: the
group empties, the kernel recycles the number onto an unrelated group, and the
next probe answers for the stranger exactly as it would for this run's own.
Nothing here can detect that. The smaller is reuse **between** the probe and
the signal: they are two separate syscalls, so a group that empties in the gap
is signalled under a name the kernel may already have recycled.

Neither window is closable here. A lifetime-safe handle on the target would
close both, which is what `pidfd` gives for a single process, but `pidfd` is
per-pid — `os.pidfd_open` and `signal.pidfd_send_signal` take a process
identifier — and no process-group equivalent exists on this platform. The
residual is the one `Popen` documents between its own liveness check and its
`os.kill` (bpo-38630), bounded in practice by how long the kernel takes to
recycle an identifier.

`ProcessLookupError` means the group has emptied. `PermissionError` means
members exist that this process may not signal: neither the grace period nor
the escalation could reach them, so waiting longer cannot settle the group and
the probe reports it as having no reachable members. Those two answers are not
the same, and only the permission case leaves a member running past teardown;
the probe reports that case as `UNSIGNALABLE`. `_probe_group` is a query and
keeps them apart without judging them: it returns `EMPTY` or `UNSIGNALABLE` and
leaves both the decision and the diagnostic to its caller. The teardown command
is where the two are separated — an unsignalable group is logged as
`cuprum.process_group_unsignalable` before being reported as unsettled —
because moving the log into the probe would give a read an externally visible
side-effect, and because the caller that acts on the answer is the one that
owns the reporting.

### Observability of group teardown

Process-group cleanup is observable through diagnostic log records, a
`group_teardown` execution event, and three metric series. The log record is
what a developer reads while debugging one run; the event is what an adapter
consumes, so a teardown that left a process behind becomes a countable series
rather than a line in a log nobody is tailing. The series are what the metrics
adapter builds from that event:

- `cuprum_group_teardowns_total`, labelled by the closed `GroupTeardownOutcome`
  category. The category is what keeps the series bounded — a pid would not be,
  and is deliberately not a label.
- `cuprum_group_settle_seconds`, observed only on the `settlement_timeout`
  outcome. A refusal and an unsignalable group never reached a wait, so a zero
  recorded for them would drag every percentile toward a figure that was never
  taken.
- `cuprum_supervised_cleanup_seconds`, observed on
  `supervised_cleanup_incomplete` when the final record carries elapsed time.
  Both histograms use only `program` and `project`. The counter alone adds
  `outcome`.

The counter is deliberately absent from `_PHASE_COUNTERS` and resolves through
`_group_teardown_operations` instead, so its name keeps exactly one definition.

What the routes do *not* all have is an observation to report against, and that
is the attribution limit the event and the metric both inherit. The pipeline
fail-fast path *does* carry a `_StageObservation` —
`_terminate_pipeline_remaining_stages` is given a stage index and its caller
holds the observation it emits `cuprum_terminated_stage_count` through. The
spawn-failure and abandoned-run routes reach `_terminate_all_shielded` from
callers that have already abandoned the run, and what they would have to hand
down is a group signal that belongs to the run rather than to any one stage.
They therefore keep the log record alone rather than inventing an attribution;
`_group_teardown.py` skips the event when no observation is available, and the
metric is derived from the event, so those two routes reach no counter either.

That omission is per route, not blanket: the log record covers every route, the
event and the metric cover the routes that can name an execution. The event
carries the closed `GroupTeardownOutcome` category rather than the record's
prose, so no pid, error string, or path can reach a metric label, and
`settle_s` rides along only on the outcome that measured one.

The records, all at WARNING because each one reports an abnormal outcome:

- `cuprum.process_group_unsignalable` (`_group_teardown.py`) — the teardown
  command found a group holding members this process may not signal, so the
  group is reported unreachable rather than settled.
- `cuprum.process_group_settlement_timeout` (`_group_teardown.py`) — the capped
  post-`SIGKILL` wait expired with members still outstanding.
- `cuprum.teardown_signal_failed` (`_group_teardown.py`) — a signal the kernel
  refused with an `OSError` wider than the tolerated race, naming the signal so
  a refused graceful signal is distinguishable from a refused escalation.

The first two are emitted only for a run that owns its group, since only an
owned group can be left unreachable or unsettled. The third is emitted on both
routes: a refused signal is reported for a direct child as well, because the
wrapper is shared and the default policy is the one that inherits.
`signal_or_publish_refusal` in `_signal_reporting.py` interprets the signal
result and calls `report_group_teardown` in `_group_teardown.py`, which
publishes the log record and `group_teardown` observe event together.

The last of those is the subtle one, and the reason `signal_or_publish_refusal`
in `_signal_reporting.py` handles both signal routes rather than the signal
sites growing their own handlers. It returns a `SignalDelivery` value:
`DELIVERED` when the signal was sent, `TARGET_GONE` for the tolerated and silent
`ProcessLookupError` race, and `REFUSED` when a wider `OSError` is reported
through `report_group_teardown` before the result is returned. The enum keeps a
teardown that found no target distinct from one whose signal was refused.

Reporting is diagnosis, not arithmetic. The fail-fast path reduces teardown
outcomes with `outcome is True` (`cuprum/_process_lifecycle.py`), so a refused
signal has always contributed zero to `cuprum_terminated_stage_count` — exactly
as an absent target does. Nothing about the tally changes; what changes is that
the two are no longer indistinguishable to a reader.
`cuprum/unittests/test_process_signal_failure_reporting.py` pins both
directions and both routes: that the benign race stays quiet, that a refused
signal is recorded once and names the signal — once through `os.killpg` under
`owns_group=True`, and once through the direct route under `owns_group=False`,
since the wrapper is shared and the default policy is the one that inherits.
The direct case refuses with a plain `OSError` rather than a
`ProcessLookupError`, because on that route `Popen.send_signal` suppresses the
latter itself before the wrapper could see it.

### Settlement

`_settlement_of` decides whether a teardown target has anything left to signal,
and it is the one place that decision is made. An owning run asks the group
probe; a run that does not own its group, and a child that never had a pid,
keep the `is_done()` short-circuit byte for byte. Every teardown route reads
this helper, and it is `_terminate_process_with_wait` that reads it — including
for the pipeline stages, which reach that function by two different chains:
partial-spawn, timeout, and error cleanup arrive through
`_terminate_all_shielded` and `_terminate_process`, while fail-fast arrives
through `_terminate_pipeline_remaining_stages` and
`_terminate_process_via_wait_task`. The rule is stated once, in the helper, so
the entry point holds no settlement condition of its own to audit.

The answer is the probe's three-way `_GroupProbe` rather than a boolean, and
`_report_teardown` is the companion that reports it. Splitting observation from
reporting is what keeps the query free of side effects: a query that logs
cannot be asserted on independently of a log capture, and it makes an
environmental permission failure look like an answer about the group. The
command boundary calls the two in sequence — query, report, then act on the
answer — in `_members_remain_to_signal`, described below.

`_members_remain_to_signal` is that sequence as one helper, beside the probe
and reporter it uses. Its two callers — `_terminate_process_with_wait` in the
lifecycle module, for the grace period's first signal, and
`_escalate_after_grace` here, for the escalation after it — ask exactly this
question and act on the same answer, so the probe, the diagnostic and the veto
stay in one frame; a probe taken twice to answer two of the parts separately
could report on a group that had changed in between. `False` means the target
had already settled, or holds members this process may not signal and can never
settle by waiting. The second case has a report attached, while the first has
nothing to report: a target that is simply gone is the ordinary case rather
than a failure of the run.

`_settlement` and `_settle_after_escalation` reach `_report_teardown` too, but
they are a different shape and are not callers of the helper. Both probe by
awaiting the group rather than by asking `_settlement_of`, and neither acts on
the probe's answer: `_settlement` reports which way its wait ended, and
`_settle_after_escalation` distinguishes a timeout from a refused signal after
the escalation has already been delivered. Their probe is not a veto, so there
is no query-then-act pair for the helper to own.

`_await_group_exit` polls because a process group has no completion event to
await; the interval backs off from `_PROBE_INTERVAL` to `_MAX_PROBE_INTERVAL`
so a group that takes seconds to die is not re-probed at full frequency. The
post-`SIGKILL` wait is capped by `_POST_KILL_SETTLEMENT_S` and deliberately not
derived from `cancel_grace`: an adopted descendant whose parent died first
cannot exit until an init process reaps it, and waiting unbounded there would
strand the teardown. When the cap expires the group is reported with
`cuprum.process_group_settlement_timeout`.

`owns_group` is mandatory on the wait helper and explicit at every direct
caller. With the settlement rule in one place, the flag selecting between its
two routes is the thing a caller can get wrong, so an omitted keyword is a
`TypeError` at the call site rather than a silently lost guarantee.

### Identity guarantee coverage

`cuprum/unittests/test_process_signal_identity.py` pins the one-directional
probe guarantee above as deterministic tests rather than leaving it as prose.
The hazard it guards is a teardown that signals on the strength of the name
having been this run's at spawn time, rather than on a live probe: once the
group has emptied, the identifier is an ordinary free slot and `killpg` under
it would reach a group this run never created.

Each case has the probe's answer as the only input, so the signalled names are
read directly and no timing is involved:

- a group whose probe no longer answers is never signalled under its name, by
  either the graceful phase or the escalation, and the direct route is not
  substituted for the group route;
- a group whose probe still answers *is* signalled, and the probe is asserted
  to have run first — not because a live answer licenses the signal, which it
  never does, but because it is the last thing consulted before one; the leader
  in this case has already been reaped, which a direct-child-only teardown
  would mistake for settlement;
- reuse before the probe is pinned as a **witness** rather than a prohibition:
  the double models the kernel faithfully, so when a stranger's group holds the
  number the signal reaches the stranger, and the test asserts that outcome.
  The witness covers the signalling, not the reasoning — a teardown that read a
  live answer as proof of ownership would send the same signals to the same
  name, so the suite cannot adjudicate between the readings and the claim rests
  on the prose above;
- a group that empties during the grace period is not escalated into. Every
  poll the grace took was answered live, so the escalation is reached on an
  answer that has since stopped being true; the fresh check before the
  escalation is what notices, and it is the one place a second probe buys
  something the first could not;
- an inherited run reaches its target through the process handle alone, with
  neither the probe nor a group signal touched. The child is `SIGTERM`-immune
  so both phases of the direct route run, making "no group was used" a
  statement about both signals rather than only the first.

The double models a group signal killing the direct child, because the child is
a member of its own group. Without that, a signal sent down the wrong route
presents as a hang rather than as a failed assertion, and the diagnostic is
lost.

### Observing that a descendant has exited

A teardown test that kills a process tree must not decide a descendant's fate
with `kill(pid, 0)`. That probe succeeds for a zombie as it does for a running
process, and an orphaned descendant is reaped by whichever process adopts it,
on that process's schedule. A test waiting for the probe to fail is therefore
timing the host's reaper, and fails on a slow one even though `SIGKILL` worked.

`tests/helpers/process_exit.py` owns the zombie-aware question.
`observe_exit(pid)` reads the scheduler state from Linux procfs through
`tests/helpers/process_state.py`, and asks `ps -o stat= -p PID` where procfs
cannot be read, which is the only route on macOS. `ps` printing no row is not
taken as an exit, because a failing `ps` prints nothing too: the pid is
reported exited only once a null signal confirms that no process holds it. The
probe returns one of three `ExitObservation` members:

- `EXITED` for a zombie or a pid with no process behind it;
- `RUNNING` for a process in any other state;
- `UNOBSERVABLE` when neither route could answer.

A caller must act on `UNOBSERVABLE` rather than fold it into either answer:
reading it as running fails a teardown that worked, and reading it as exited
passes one that did not.
`cuprum/unittests/test_cancelled_run_descendant_tree.py` skips on it. New tests
that assert a descendant was killed, or that it survived, should use this
helper; `process_is_running` in `tests/helpers/timeouts.py` remains correct
only for a process the test itself reaps.
`cuprum/unittests/test_process_exit_probe.py` pins the three states on both
routes by withholding procfs from the probe. The macOS leg described under
[GitHub Actions runners](#the-macos-process-lifecycle-leg) executes the `ps`
route on `macos-latest`: its three `[ps]` cases are required to pass there, and
a skip fails the leg.

## Supervised descendant internals

`ProcessGroupPolicy.SUPERVISE_DESCENDANTS` is the Linux-only policy that
reclaims a descendant which leaves the command's session or group. It applies
to collected `run()`, `run_sync()`, and their byte counterparts; `lines()`,
pipelines, owned handles, and detached launch reject it before any spawn. The
decision and its alternatives are recorded in
[ADR-040](adrs/adr-0040-opt-in-supervised-descendants.md), and the public
behaviour is described in the design document's
[Supervised descendants](cuprum-design.md#supervised-descendants) section.

A per-run supervisor is spawned as the command's parent and calls
`prctl(PR_SET_CHILD_SUBREAPER)` before starting the command. A descendant that
calls `setsid()` or `setpgid()` is still reparented to the supervisor when its
parent exits, so cleanup can discover, signal, and reap it. Cleanup signals
only unreaped direct children of the supervisor; process groups are never
signalled, which removes the pid-reuse window a group signal would inherit. A
child first discovered after the shared graceful window receives its own
`SIGTERM` before `SIGKILL`.

The module-by-module responsibility table for this supervisor and the shared
teardown modules now lives in the repository layout guide, under
[supervised-descendant modules][layout-supervised]. The supervisor entry point
is `_supervisor_runtime.py`; `_supervisor_pipes.py` owns stream transport work,
`_supervisor_channel.py` owns control-channel framing, and
`_supervisor_failures.py` maps failure records to host exceptions.
`_supervisor_startup.py` validates the request and establishes subreaping.
`_supervisor_supervision.py` owns the command lifetime, including reaping.
`_supervisor_messages.py` builds and sends the wire records. A `spawn_input`
failure tells the host to raise `ValueError` before assuming a command exists.
At the outer spawn boundary, take a snapshot of the host environment before the
first suspension if the command inherits its environment. Pass the snapshot
explicitly through startup to request encoding so supervisor locale coercion
cannot leak into the command. If wake-up pipe or signal handler installation
fails before command creation, the host logs `cuprum.supervisor_unavailable`
with `stage=signals` and the error number when available.

In `_subprocess_spawn_config.py`, `_inherited_environment` snapshots the host
environment for an inheriting command. The request receives the mapping through
`_SupervisedSpawnConfig.inherited_environment`. An explicit environment
bypasses that read. Keep frozen `DirectProcessConfig` separate from per-run
`DirectProcessState` holding the startup timer, cleanup reader and observation.

In `_supervised_cleanup_report.py`, `report_supervised_cleanup` and
`report_supervised_final` classify outcomes into `SupervisedCleanupReports`
without side effects. `deliver_supervised_reports` selects the adapters. Pass
`None` for either `publish` or `warn` to omit that effect. By default, events
go to `_group_teardown.py` before warnings reach the `cuprum._group_teardown`
logger. During startup recovery, a failing warning handler must preserve the
startup exception or cancellation. After command exit, both the supervisor
failure diagnostic and the missing-record warning use `_emit_record`. A raising
handler cannot replace the command status, prevent the supervisor wait or hide
incomplete cleanup. The supervised outcomes are `supervised_cleanup_incomplete`,
`supervised_record_missing`, `supervised_allowance_expired`, and
`supervised_reclaim_failed`; the metrics adapter counts them in
`cuprum_group_teardowns_total{outcome=…}`, and the incomplete outcome carries
the measured cleanup duration. `report_supervised_final` builds the outcome
from the final record, and `_SupervisedProcess.configure` supplies the
execution the event correlates with.

`_teardown_policy.py` owns the two ownership inputs a teardown reads: the
per-spawn `_OwnershipFacts` record (whether the run owns its group and whether
it is supervised) and `teardown_policy_for`, which derives a `_TeardownPolicy`
from it. `_wait_for_exit_code` and `_stop_child` read that policy rather than
re-deriving ownership from the `ProcessGroupPolicy` value, so a spawn path that
recorded no ownership cannot silently acquire group teardown.

The post-exit drain reads `_LineActivity` to track line delivery. When an
observer has no capacity, the reader counts the wait and any subsequent hook as
one delivery. Cancellation releases that count even on observer-only streams.
With capacity available, the dispatcher tracks the hook until it returns,
raises, or finishes awaiting its result. A reader with neither an observer nor
a hook starts no delivery. A consumer task that is still pending cannot say
whether a callback is running or a reader is waiting for end-of-file, so the
record reports whether line work is in flight. The record also publishes a
started event that fires when a delivery begins while the pipe window runs, so
the drain returns to its work budget instead of spending the pipe allowance on
work that has only just started. The drain's work and pipe windows are measured
from the work-start and settlement samples; when the run deadline has already
expired, the record's last-completion time also classifies line work that
finished late.

The drain loop applies each window decision explicitly. A `_DrainTransition`
carries the next bound, the output preservation decision, the settlement anchor
and any expiry. Only the wait loop applies these changes to `_DrainState`.
Check expiry after every round that leaves the consumer pending, even when a
callback has started or finished. Otherwise a steady stream of notifications
could keep the drain running beyond its deadline. A proven drain with no
timeout can keep waiting.

Signal-handler setup precedes command creation. If setup fails, the supervisor
sends a `signals` failure record. The host logs `cuprum.supervisor_unavailable`
and raises `RuntimeError`. If pipe attachment fails, the host requests
termination and waits under shield. The host makes its control socket
non-blocking before spawning the supervisor. Attachment recovery can then
honour its deadline even when no terminal record arrives and the host still
holds the peer descriptor. `_supervisor_attachment_cleanup.py` owns the bounded
wait and reads records through the same drain as failed startup. In the final
release step, `_wait4_process_pipe_release.py` closes attached transports and
retained pipe files even when another process still has a writer. A prompt exit
alone cannot establish complete cleanup. The host checks the control records
within the remaining allowance and reports a known incomplete outcome even when
the supervisor exited successfully. A clean prompt exit stays silent. Expiry
and failed reclaim have independent reports so that a raising warning handler
cannot prevent the second report or replace the attachment error or caller
cancellation.

The host side of that settlement is split so each decision has one home.
`_supervisor_teardown.py` owns the allowance: `settle_cleanup` waits for the
wrapper's cleanup task up to `cleanup_allowance`, then records through
`mark_cleanup` whether the cleanup is incomplete or the allowance expired, and
returns at once when an earlier settlement already spent the allowance.
`settle_supervised_cleanup` wraps that in the shared `_shielded_cleanup` so a
caller's cancellation cannot abandon the wait, and
`terminate_supervised_process` stops a supervised run through the same request
rather than a group signal. Both take a `_SupervisedView`, a runtime-checkable
protocol, so `supervised_view` is the single explicit test that narrows a
process to one; no production call site casts a process it has not checked.
`_SupervisedProcess` exposes `cleanup_task`, `cleanup_allowance`,
`allowance_expired`, `cleanup_incomplete`, `configure`, and `mark_cleanup`; the
drain reads those, so a run's result is not published until its cleanup has
been settled or abandoned. The wrapper takes its clock from the observation it
is attached to, so tests can inject time instead of waiting on
`time.monotonic`. The wrapper is the process handle; `_supervisor_record.py`
owns what the supervisor's records mean — the command's status and usage, the
cleanup bookkeeping, and the interpretation of the final record — and
`_supervisor_signals.py` owns the process-wide signal dispositions, wake-up
pipe. `_supervisor_standard_streams.py` releases inherited standard streams.
`_supervisor_failure_reclaim.py` uses the command ledger to reclaim the command
after a failure.

[layout-supervised]: repository-layout.md#supervised-descendant-modules

The routing that selects this supervisor lives in `_subprocess_spawn.py` and
`_subprocess_spawn_config.py`; the deadline and abandonment routes reach it
through `_subprocess_deadline.py` and `_subprocess_startup_abandon.py`, and
`_teardown_policy.py` and `_wait4_spawn.py` carry the ownership facts the
teardown reads. The policy refusal itself is `reject_unsupported_supervision` in
`_subprocess_context.py`; calling it on every unsupported entry point is what
keeps an explicit request from silently degrading to group-only cleanup.

`_subprocess_stream_run.py` and `_subprocess_stream_exit.py` construct
`_CollectionContext` from `_subprocess_wait_types.py`. It carries the process,
task ownership, line activity and exit time into post-exit collection.
`_subprocess_stream_wait.py` and `_subprocess_stream_reconcile.py` use this
state to decide how long to wait and which results to retain.
`_CollectionTimeout.classify` in the reconciliation module distinguishes
collection expiry from a consumer's own timeout and selects the join policy.
The streamed run passes it the original exception and execution context.
`_subprocess_stream_release.py` owns `_release_abandoned_run`,
`_release_parked_stdin` and `_close_child_stdin`, which release an abandoned
settlement and close a parked stdin writer or the child's stdin.

`_stream_writer_completion.py` defines `_WriterCompletion` and
`_watch_writer_completion` to record when the stdin writer finishes.
`_subprocess_stream_run.py` starts this tracking and calls `_hold_stdin_writer`
in `_subprocess_stdin_hold.py` to preserve a writer across the post-exit
window. Both this hold and the rendezvous read the same
`_published_writer_failure` in `_subprocess_task_outcomes.py` before selecting
a consumer error. Direct and bounded reconciliation share `_start_settle` in
`_subprocess_stream_settlement.py` to release parked stdin and retrieve late
settlement failures. The settlement task, its timer and cancellation handling
share one owner so exactly one path can claim the drains or abandon the work.
Resource release remains in the separate release module.

`_stream_capture_finalize.py` defines `_LateIoFinalization`.
`_subprocess_stream_run.py` builds it from the collection context, writer
tracking and drain results. The capture finalizer uses the predicates in
`_stream_late_io.py` to classify line and writer activity against the work
window before reporting a late timeout. `_capture_file_finalize.py` provides
`_SpillFinalize` for spill-file finalization, while `_capture_spill_io.py`
implements `_close_and_unlink_spill` to close and unlink spill files.

`_supervisor_record.py` defines `_SupervisorRecord` for supervisor command
status, resource usage and cleanup state. Its `read_exit_report()` returns an
immutable `_ExitReport` without publishing status or starting cleanup.
`publish_exit_report()` records the observation before cleanup may consume
another frame. Waiters share a shielded task that only reads the report.
`_ExitWaiter.wait_for_exit()` validates and returns the status while leaving
the handle's return code, usage and cleanup state unchanged. The generic wait
adapter selects `_ExitPublisher._read_and_publish_exit()` when available. The
handle's `wait()` publishes those facts and then settles cleanup.

The process handle also owns a separate `_CleanupSettlement` in
`_supervisor_record.py`. Only this unit schedules the shared settlement task.
It uses the published exit report to avoid a second channel read when the first
record was final. It records incomplete cleanup before publishing diagnostics
against the current observation, then closes the channel even if the reporter
raises. When translating a stream timeout, pass the recorded exit time to
`_handle_stream_timeout` via `_timeout_timestamp`. Supply the run's monotonic
clock explicitly. Only a missing exit time causes a read. A supplied
observation with a missing or non-callable clock raises `TypeError`. A
supervisor without an observation retains the clock supplied to the record
constructor. Pass the clock into teardown and startup reclaim explicitly.

During supervisor startup, translate only expiry of the run's deadline into
`TimeoutExpired`. A `TimeoutError` raised by the startup operation itself
propagates unchanged, including when the run has no timeout. Once pipe
attachment has failed, the startup timer must no longer replace that error
during supervisor cleanup. Caller cancellation still propagates after the
shielded cleanup settles.

The record delegates channel reads and decoding to `_SupervisorRecordReader` in
`_supervisor_record_reader.py`. The reader returns the decoded record and any
error without publishing state. The process handle delegates signal delivery to
`_route_supervisor_signal` in `_supervisor_signal_routing.py`. This function
accepts only `SIGTERM` and `SIGKILL`. If the control request fails with an
operating system error, it signals the supervisor directly.

`_supervisor_reclaim.py` groups a reclaim attempt's inputs in `_ReclaimContext`
and returns its outcome in `_ReclaimResult`. `_group_teardown.py` publishes
`GroupOutcomeEvent` through `publish_group_outcome`, which returns
`_PublishOutcome` to distinguish delivery, a skipped event and hook failure.

The
[repository layout table](repository-layout.md#supervised-descendant-modules)
lists the full protocol boundary. `_supervisor_records.py` declares the record
types. `_supervisor_protocol.py` frames, decodes and validates records. It
draws scalar and list checks from `_supervisor_validation.py` and compound
checks from `_supervisor_payload.py`. `_supervisor_handshake.py` bounds the
first read. `_supervisor_control.py` decodes subsequent requests. A failed
control or wake read initiates cleanup. After each selector round, the command
wait loop reaps exited children. A failed wait is retained as a single
unidentified reap failure in the cleanup report, even after a later wait
succeeds.

On supervision failure, `reclaim_after_failure` attempts forced cleanup and a
bounded fallback wait for an unreaped command. The supervisor retains the
original failure and reports when it cannot confirm command reaping. Standard
stream and wake-up descriptor release return unexpected close errors. These
closes are best effort in the disposable supervisor. Already closed slots are
harmless, retrying a close risks a reused descriptor, and writing diagnostics
to inherited stderr would contaminate command output. Instead, the terminal
message carries an optional `close_errnos` list, with zero for an unknown error
number. The host logs these separately on a final result and retains them
alongside the original error on failure. `_supervisor_fds.py` keeps internal
descriptors clear of standard streams. `_supervisor_messages.py` constructs
exit and final messages. `_supervisor_errors.py` supplies shared errors and
constants. `_supervisor_diagnostics.py` identifies incomplete cleanup and
describes supervisor failures.

### Test seams

`_CleanupHooks` injects `wait4`, `scan`, `kill`, `clock`, `sleep`, and
`force_requested`, so a cleanup round runs against a controlled child table.
`_scan_children` takes a `proc_root`, which lets the namespace and discovery
tests build a synthetic `/proc`. `_SupervisedSpawnConfig.clock` injects the
spawn deadline clock, and `_SupervisedSpawnConfig.deadline` carries what the
run budget leaves for the handshake.

Use the following fault injection points in lifecycle tests. Keep each
replacement scoped to the test and exercise the real caller.

- Observe a pending stdin writer through `_write_stdin_stream` by recording
  its task and delegating the write. Observe the post-exit wait through
  `asyncio.wait` on that task. For reader abandonment, use the production
  settle interval and inspect structured warnings and teardown events.
- For real commands whose descendants must keep pipes open after a lost
  final record, `_SupervisedProcess._read_final` marks the point after command
  exit and before cleanup completes. Killing the supervisor there avoids racing
  command startup. Check the caller's result and reap survivors.
- Where real waits use loop time alongside a controlled command clock,
  scope changes to the consuming module's drain, reclaim or forced-exit
  allowance. Establish that the writer, callback or reader is still pending
  before measuring expiry. Use the observer ceiling to force saturation.
- Inject descriptor, process creation and attachment failures at the
  resource acquisition in the owning module. Verify descriptor closure, child
  reaping and propagation of the original failure. Inject signal and settlement
  errors at the respective send and wait boundaries to exercise fallback and
  cancellation order.
- Use the reporting adapters to observe delivery independently. Install a
  raising logging handler when the contract covers actual logger failure.
  `test_supervisor_reporting_delivery.py` covers both paths.

The deterministic contracts live in `test_supervisor_cleanup_contracts.py`,
`test_supervisor_cleanup_rounds.py`, `test_supervisor_cleanup_scan.py`,
`test_supervisor_cleanup_results.py`, `test_supervisor_spawn_contracts.py`,
`test_supervisor_descriptor_contracts.py`,
`test_supervisor_process_contracts.py`,
`test_supervisor_raw_cleanup_contracts.py`,
`test_supervisor_reclaim_report_contracts.py`,
`test_supervisor_protocol_frames.py`, and
`test_supervisor_protocol_records.py`. The real-process cases live in the
`test_supervised_descendants_*` modules and use the shared helpers in
`_supervised_descendants_support.py`. The worker in
`_supervised_tree_source.py` ignores `SIGTERM` and calls `setsid()` before
publishing readiness. The stream settlement and reconciliation contracts live
in the `test_stream_*_contracts` modules, with their shared doubles in
`_stream_contract_support.py`, `_stream_abandonment_support.py`, and
`_stream_allowance_contract_support.py`. Supervisor tests share fixtures in
`_supervisor_review_support.py`, `_supervisor_review_readers.py`, and
`_supervisor_reclaim_report_support.py`.

Use `_await_ready_or_done` from `_stream_contract_support.py` when a test must
see readiness before interrupting work. It bounds observation and retrieves
early failures. The caller retains the work task and must release and collect
it on every exit. The supervisor's `_SplitReader.reads` counts consumed records
so that equal status values cannot hide an extra read.

The process-tree and script fixtures share `WorkerOwner` in
`tests/helpers/worker_owner.py` for fallback cleanup. Linux tree workers
transfer a pidfd opened for themselves before writing their PID. Before
starting a tree, `require_tree_capability` checks that the test process can
open its own pidfd and send signal zero through it. Missing support skips the
affected local tests and fails them in CI. `_supervised_worker_ownership.py`
retains that handle for the fixture. Portable script probes use a control
connection to a guardian that owns the unreaped child. Only these test fixtures
use this handoff. A PID file can confirm readiness, but cannot authorize a
signal because another process can reuse the PID within the same clock tick.

The Makefile includes `scripts/tests/test_supervised_contract_inherit.py` and
`scripts/tests/test_supervised_inherited_output.py` in `PYTEST_TARGETS`. They
exercise the fixture lifecycle and the inherited-output checks in
`scripts/supervised_contract_inherit.py`. The two installed-wheel probes share
this helper so both detect output on the wrong descriptor.

## Detached command launch internals

`SafeCmd.launch_detached()` and `launch_detached_sync()` transfer a child's
lifetime to the caller. The feature is two modules, split by what they own:

| Module                       | Responsibility                                                                                                                                                |
| ---------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `cuprum/_detached_launch.py` | The `DetachedLaunch` receipt, the launch core, the ownership boundary, and the two `SafeCmd` entry points contributed as `_DetachedLaunchEntryPoints`.        |
| `cuprum/_detached_spawn.py`  | `_DetachedPopen` and `_spawn_detached`: the one place a detached child is created, and the one place `subprocess.Popen`'s finalizer is replaced with a no-op. |

*Table 1: Modules that implement detached command launch.*

Both entry points are thin spellings of `_launch_detached`, which is a plain
synchronous function: it enforces the allowlist, reads the platform gate through
`_ownership_spawn_kwargs(ProcessGroupPolicy.OWN_GROUP)`, resolves the
executable with `_resolve_executable_for` and `_bound_executable`, spawns, and
builds the receipt. The platform keyword is read rather than assumed so the
spawn cannot request session isolation the gate would refuse, and
`_bound_executable` is the same fallback rule the managed spawn reaches through
`_StageObservation.argv0`, so the two paths cannot disagree about what runs.

### The transfer boundary

Ownership changes hands when the receipt is returned, so everything between the
spawn returning and the receipt reaching the caller belongs to the launch.
`_launch_detached` wraps the receipt construction in `except BaseException` and
calls `_abandon_detached`, which kills the worker's group and reaps it. A
signal or injected failure at that point therefore ends a child nobody can name
yet, rather than leaving it running.

The window inside the spawn is covered by `_spawn_detached` itself. It builds
the process object in two steps, so a `Popen` constructor that raises after the
fork still leaves a reference to reclaim; `_reclaim_partial_spawn` confirms the
child is this process's unreaped child, signals its group or the child itself
depending on whether `setsid` has run, and reaps it before the exception
propagates.

The asynchronous spelling adds one suspension point after the transfer:
`await asyncio.sleep(0)`. A cancellation requested while the launch was running
cannot be delivered until the coroutine yields, and CPython cancels the task
even if the coroutine would otherwise return normally. Yielding immediately
after the transfer gives that cancellation a place to land while cuprum still
holds the PID; if it lands there, the same `_abandon_detached` stops the worker
and the cancellation is re-raised. Without that yield the caller would be
reported as cancelled while the worker it never received kept running.

The synchronous entry point has no suspension point and therefore calls the
core directly. Neither spelling checks `asyncio.get_running_loop()`, so the
sync spelling is safe inside a running loop and no event loop has to exist for
either.

### Why the process object is a private `Popen`

`_DetachedPopen` overrides exactly one method: `__del__`, which does nothing.
`Popen.__del__` assumes the object still owns its child: it reports a
still-running child as a `ResourceWarning`, polls the child and reaps it if it
has already exited, and appends the object to `subprocess._active`, where a
later `Popen` construction polls it again. Each is a terminal act of ownership,
and by the time the object is dropped the launch has given that ownership away.
Spawning, the error-pipe report that turns a failed `exec` into an exception,
and the closing of parent-side descriptors remain `Popen`'s, so a missing or
unexecutable file fails a detached launch exactly as it fails a managed spawn.

`_spawn_detached` pins all three streams to `subprocess.DEVNULL`,
`close_fds=True`, and `shell=False`. The last is not configurable: the argv is
already a validated command, and no detached spelling accepts a command string.

### Verification

The resolution rules are proved with the spawn recorded rather than a real
child: `cuprum/unittests/test_detached_launch.py` compares the recorded `argv`,
environment, working directory, and accessor results with what a managed run
would resolve, including the shared `_bound_executable` fallback. The ownership
boundary is proved in `cuprum/unittests/test_detached_launch_lifecycle.py`,
which drives the spawn double into cancelling its own task and asserts that the
worker was abandoned, drives a real worker through the same boundary and
asserts that it was killed and reaped, and interrupts the `Popen` constructor
after the fork to assert that the child it created is reclaimed. That module
also drops the process object and asserts that no `ResourceWarning` is raised
and the worker keeps running.

Survival of the launcher cannot be observed from inside the launcher, so
`tests/helpers/detached_process.py` runs a launcher in a separate interpreter
and `tests/behaviour/test_detached_launch_harness.py` reads back what the
worker wrote. The worker reports through a JSON file because a detached launch
gives it no stream to report on, and then keeps publishing a heartbeat file so
a case can prove that it is still making progress. Each case enters
`_launched`, which stops the recorded worker however the case ends, including a
failure while the launcher is still publishing its receipt or report. One case
runs the launcher through `asyncio.run(launch_detached())` and waits for
heartbeat updates after the loop has closed; the receipt records which entry
point ran, so the case cannot pass by silently using the synchronous spelling.
The recorder that stands in for the spawn in the unit modules rewrites
`cuprum._detached_launch._spawn_detached`, so a recorded launch that reached
`_abandon_detached` would signal the fake PID it reports. `record_spawns`
therefore installs a guard there that fails the case instead; a case that
expects abandonment replaces it with `record_abandonment`, which patches the
same attribute afterwards.

## Timeout and fail-fast reducer verification

The temporal, branch-heavy subprocess-timeout and pipeline-cleanup paths are
backed by two pure reducers, each verified twice: Hypothesis samples them
randomly, and CrossHair confirms the same invariants symbolically over a
bounded state space. Keep both layers when changing either reducer.

`_resolve_timeout_payload` (`cuprum/_subprocess_timeout.py`) — the
timeout-payload seam. The symbolic contracts confirm that:

- a carried `_SubprocessTimeoutError` returns exactly its own timeout, stdout,
  stderr, and exit time, independently of the fallback (the fallback in that
  contract deliberately holds different values and a `None` configured timeout,
  so a resolver that consulted it would return a wrong field or raise);
- a bare `TimeoutError` with a configured timeout present returns exactly the
  fallback's timeout, stdout, stderr, and exit time;
- a bare `TimeoutError` with `configured_timeout is None` raises
  `_SubprocessInvariantError` rather than inventing a timeout.

`_stages_to_terminate` (`cuprum/_process_lifecycle.py`) — the fail-fast
selection. The symbolic contracts confirm that:

- every selected index is in range, unique, and ordered;
- no selected index is the `failure_index`;
- every selected index corresponds to a stage whose `done` flag is `False`;
- the selection is exactly the set of unfinished, non-failed indices;
- cleanup is idempotent — after marking the selected stages done, a second
  invocation selects nothing.

Run the verification with either of:

```bash
uv run pytest -q cuprum/unittests/test_subprocess_timeout_reducers_crosshair.py
uv run crosshair check \
  cuprum/unittests/test_subprocess_timeout_reducers_crosshair.py \
  --analysis_kind=PEP316
```

The ordinary Hypothesis module remains alongside it:

```bash
uv run pytest -q cuprum/unittests/test_subprocess_timeout_reducers.py
```

### Deliberate bounds

The symbolic domains are kept small and finite so CrossHair exhausts them
rather than returning `CANNOT_CONFIRM`:

- pipelines are capped at three stages, with `failure_index` constrained to a
  valid index by precondition;
- the per-stage `done` flags are encoded as a single bounded integer bitmask
  rather than a symbolic list of symbolic booleans, which is what makes the
  space enumerable;
- timeouts and exit times come from a three-value enumeration instead of
  unrestricted floats, and stdout/stderr from a three-value enumeration that
  includes `None`. The reducers only ever copy these values, so representative
  values suffice — what matters is that carried and fallback values stay
  distinguishable, which the enumerations preserve.

These checks run in CI rather than only on demand: the module matches the
`cuprum/unittests/test_*.py` pattern in the Makefile's `PYTEST_TARGETS`, so
`make test` collects and executes it. `check_states` requires
`MessageType.CONFIRMED`, so an available-but-unconfirmed result
(`CANNOT_CONFIRM`) or a refuted postcondition (`POST_FAIL`) fails the run
instead of being downgraded to a skip or a warning. Availability is probed
through the shared helpers in `cuprum/unittests/_crosshair_support.py`, which
degrade to a skip only for a missing CrossHair dependency (`ImportError`) or an
interpreter whose opcode set the tracer cannot handle
(`crosshair.tracers.TraceException`, as with the `CALL_KW` gap on early Python
3.15 betas, issue `#109`); every other failure is re-raised. Supported
interpreters therefore confirm the contracts rather than skipping them.

### Pipeline stream module boundaries

For the modules that carry the startup selection into each hop and coordinate
native hand-off, see
[pipeline stream modules](repository-layout.md#pipeline-stream-modules).

### Rust pump raw-descriptor lifecycle

Routing an inter-stage hop through the Rust pump uses worker-owned duplicates
of the raw pipe descriptors for the duration of the transfer. Asyncio retains
ownership of the original reader and writer descriptors throughout.
`cuprum/_pipeline_stream_fds.py` owns that hand-off, keeping its
partial-failure paths in one place rather than inlined in the pump:

- `_extract_stream_fd` pulls the raw descriptor out of an asyncio transport,
  returning `None` when the transport does not expose one.
- `_BlockingModeGuard` is the FD-state object. `engage()` switches both worker
  duplicates to blocking mode while capturing their prior modes, rolling back a
  partial change if the second switch fails; `restore()` returns the worker
  descriptors to their captured modes. The original asyncio descriptors are
  never changed to blocking mode.
- `_paused_reader` is a context manager that pauses the reader transport and
  resumes it on every exit path, including exceptions and cancellation. Only a
  pause that took effect is resumed. The caller settles callbacks queued before
  the pause and completes the one-time delivery of any bytes in
  `StreamReader._buffer` before handing descriptors over. A *failed* pause
  answers `False`, because asyncio may still be consuming the reader, and the
  caller falls back to the Python pump rather than racing it. A transport
  exposing no pause hooks answers `True`, since there are no callbacks to
  suspend. A transport with `pause_reading()` but no `resume_reading()` answers
  `False`: pausing it could not be undone. A transport that is already closing
  is never paused — `_pause_reader_transport` asks `is_closing()` before
  pausing — because asyncio silently ignores a pause there and its queued
  `connection_lost` callback can still close the descriptor during hand-off.
  The outcome is an instance of `_ReaderPause`, the frozen slots dataclass that
  carries `may_hand_off`, `resume`, `decline_reason`, the `closing_transport`
  marker, and the `release` hook, reporting a `reader_pause_failed` decline.
  `may_hand_off` is derived rather than supplied: only a named `decline_reason`
  refuses the hand-off, so a permit and a decline reason cannot disagree.

Before native I/O begins, the reader transport is paused, then the worker
descriptor pair is acquired synchronously, before the hand-off first awaits.
The hand-off carries descriptor *numbers*, so opening them after the buffered
drain would let a transport that closed during that await release its number
for another pipeline to reuse; the worker would then attach to the wrong pipe.
Acquiring before the first suspension keeps the numbers naming the pipe the
hand-off was authorized to borrow. If acquisition fails, the reader is resumed
and dispatch falls back before draining, leaving the still-buffered prefix for
the Python pump.

Only after the acquisition does the hand-off settle callbacks queued before the
pause and, if `StreamReader._buffer` contains bytes, deliver them once to the
downstream writer, clearing the buffer only after delivery succeeds or
downstream closure is known. Blocking activation deliberately stays after the
drain: on non-Linux platforms `os.dup` shares the transport's status flags, so
switching early would make asyncio's own descriptor blocking while the drain
still awaits. If the drain raises or is cancelled, the unactivated pair is
closed exactly once, the reader is resumed, and the original exception
propagates unchanged; blocking mode was never engaged, so there is nothing to
restore.

The bounded outcome follows the failure that caused it: an error raised by the
drain emits `drain_failed`, the caller's cancellation reaching the drain emits
`drain_cancelled`, and a shutdown signal raised while the acquisition is being
published, before the drain starts, emits `hold_observer_shutdown`. The publish
is guarded separately from the drain for exactly that reason.

Two observers can instead raise a shutdown signal on this path: a hold
observer, while the release of the hold is delivered, and an outcome observer,
while one of those outcomes is emitted. `_emit_pump_event` lets `BaseException`
travel, so a signal wins over the drain error, which is kept in its
`__context__` chain. A signal raised on the release carries the original error
as its immediate `__context__`; if the outcome observer then raises a distinct
signal, that signal propagates with the release signal as its immediate
`__context__`, leaving the original error one link further down.

The release is delivered to every registered hook before such a signal travels,
and the outcome is emitted from a `finally` around that release, so both the
release and the outcome survive whichever observer raised, and the pair has
already been released before the outcome is emitted. An observer registered
after the one that raised still sees the release; without that rule the
held-pair gauge would stand at one with no hold behind it.

Once the drain completes, the acquired pair is switched to blocking mode and
handed to the worker, which receives a further duplicate reader and duplicate
writer descriptor and handles the remaining raw bytes. Rust borrows the reader
duplicate and consumes the writer duplicate. After the worker settles, Python
closes the remaining reader duplicate; it closes the writer duplicate itself
only when preparation or executor submission fails.

Dispatch falls back to the Python pump when a step *declines*: descriptor
acquisition from the paused transport, blocking activation, or a missing or
unloadable native entry point. Loading the native module, duplicating
descriptors Cuprum already owns, and rejecting executor submission are
re-raised after their outcome and rollback. That fall-back has one exception,
confined to test support: the synthetic native-pump context in
`tests/behaviour/_synthetic_native_pump_support.py` wraps
`_pause_reader_transport` so a reader whose transport is already closing is
still permitted. The synthetic descriptors come from the context itself, not
from the transport, so the closing-reader hazard does not apply; a real
hand-off keeps the decline and derives its worker descriptor from the
transport. The permitted verdict carries no resume hook, because nothing was
paused. Production dispatch dependencies carry only the raw descriptor
extractor and the Python pump.

`_PipelineSpawnResult.stream_backend` carries the startup selection into
`_collect_pipeline_inputs`. It builds a `_PumpStreamDispatchPlan` with that
`StreamBackend` and the context's `native_pump_cleanup_grace` as
`cleanup_grace_s`, then passes the plan to `_create_pipe_tasks` through the
keyword-only `dispatch=` argument. Only direct private calls that omit
`stream_backend` need the resolver fallback in `_pump_stream_dispatch`.

The separate `pipeline_backend` field holds an optional `PipelinePumpBackend`.
When it is absent, `_try_rust_pump` probes native capability after extracting
raw descriptors and before pausing or duplicating anything. Python dispatch
skips that probe. Tests can use `make_pump_dispatch_plan()` for a direct call or
`install_pump_dispatch_overrides` to replace dependencies on the incoming plan
while preserving the startup choice and cleanup grace.

Cancellation is handled explicitly. `run_in_executor` cannot interrupt the
worker thread running the Rust pump. `_run_rust_pump_with_blocking_fds` shields
the executor future and re-raises `CancelledError` after a bounded wait for
cleanup (`ExecutionContext.native_pump_cleanup_grace`, 0.5 seconds by default);
its completion callback closes the remaining reader duplicate, restores its
descriptor state, and resumes the reader transport only once the worker
settles. If that grace expires first, the caller has already released (closed)
the paused reader transport at expiry — while its loop could still run the
close — so the callback's later resume is a no-op. Pipeline teardown remains
coupled to that cleanup, so restoring blocking mode or resuming the transport
earlier cannot hand descriptors back to asyncio while native code is still
mid-transfer; the grace-expiry release closes only the asyncio-owned reader,
since the worker reads its own duplicate.

The synchronous lifecycle tests coordinate native-worker readiness before
arming their 50 ms timeout. They exercise both immediate dispatch and a 100 ms
delayed dispatch, so startup scheduling cannot prevent the held-worker cleanup
state from being reached. Their test-only wait wrapper retains the production
timeout and cleanup path, including descriptor ownership and transport-release
assertions. Both child stages stay alive until that timeout, so delayed
dispatch cannot lose the native handoff to an already-closed reader. Shared
fixture support lives in
`cuprum/unittests/_native_pump_lifecycle_test_helpers.py`; this is not a
production deadline policy or a general-purpose timing abstraction.

During cancellation, `_await_native_pump_cleanup` emits structured `DEBUG`
records at cleanup start and completion. Both records carry
`cuprum_action=rust_pump_cleanup`, `cuprum_operation=native_pump_cleanup`, and
an outcome of `started` or `completed`; completion also carries the monotonic
`cuprum_duration_s`.

The module's reuse policy is narrow: further descriptor-lifecycle concerns for
this hand-off belong here, but the seams are not a general-purpose descriptor
utility. Anything serving a different caller should be designed against that
caller's real requirements instead of widening these.

#### Observing a declined hand-off

Each of those partial failures ends the same way: the hop falls back to the
Python pump and completes correctly. That is the point — the fall-back is not
an error, and nothing surfaces to the caller. It does mean a deployment that
has quietly stopped taking the fast path is indistinguishable from one that
never had it, which is the question an operator actually asks.

`_log_rust_pump_declined` in `cuprum/_pipeline_streams.py` records each decline
against the `cuprum._pipeline_streams` logger, following the same convention as
the pipeline fail-fast records: a `cuprum_action` of `rust_pump_declined` plus a
`cuprum_reason` naming the seam that refused.

Table 1: `cuprum_reason` values and the seam each one reports

| `cuprum_reason`             | Seam that declined                                                            |
| --------------------------- | ----------------------------------------------------------------------------- |
| `raw_fd_unavailable`        | `_extract_stream_fd` found no descriptor on at least one transport            |
| `reader_unresumable`        | `pause_reading` exists but `resume_reading` does not, so it is not paused     |
| `reader_pause_failed`       | `pause_reading()` raised, or the transport was already closing                |
| `blocking_mode_unavailable` | `_BlockingModeGuard.engage` could not switch both descriptors                 |
| `duplicate_fds_unavailable` | the worker's copy of a transport descriptor could not be re-opened            |
| `platform_unsupported`      | the platform cannot safely use synchronous native pipe I/O                    |
| `pipeline_pump_unavailable` | the installed extension lacks the private pipeline entry point                |
| `native_load_failed`        | the native extension could not be imported, so it cannot pump a pipelined hop |

These are logged at `DEBUG`, deliberately. A fall-back is a per-hop routing
decision rather than a fault, so promoting it to a warning would make a
correctly-working pipeline noisy on any platform where the fast path does not
apply. To diagnose fast-path coverage, raise that one logger:

```python
import logging

logging.getLogger("cuprum._pipeline_streams").setLevel(logging.DEBUG)
```

`cuprum/unittests/test_pipeline_streams_observability.py` pins each reason to
the real code path that emits it, so a decline that stops being recorded fails
the suite rather than going unnoticed.

A pump failure can also be masked by cancellation. `asyncio.wait` never
retrieves a future's outcome, so when a hop is cancelled
`_report_pump_outcome_after_cancel` consumes the worker's future and records
any error it carried under a `cuprum_action` of
`rust_pump_failed_after_cancel`, with the traceback attached via `exc_info`.
The caller is told about the cancellation it asked for; without this record the
pump's own error would resurface when the future is garbage-collected as an
unretrieved-exception warning, detached from the hop that caused it.
`cuprum/unittests/test_pipeline_streams_cancellation.py` pins the field.

#### Counting those records

`PumpEvent` carries these routing decisions on a dedicated observation channel,
separate from `ExecEvent`. This avoids adding a new `ExecPhase`, which would
break already-registered `MetricsHook` instances that match that closed set.
`observe_pump` registers synchronous hooks in a `ContextVar`, and
`PumpMetricsHook` maps the events to bounded counters and a cleanup-duration
histogram:

Table 1: metrics emitted by `PumpMetricsHook`

| Metric                                       | Labels    |
| -------------------------------------------- | --------- |
| `cuprum_rust_pump_declined_total`            | `reason`  |
| `cuprum_rust_pump_failed_after_cancel_total` | none      |
| `cuprum_rust_pump_cleanup_total`             | none      |
| `cuprum_rust_pump_cleanup_duration_seconds`  | none      |
| `cuprum_rust_pump_handoff_total`             | `outcome` |
| `cuprum_rust_pump_held_pairs`                | none      |

`RustPumpDeclineReason` bounds the decline label to its declared values — the
eight `cuprum_reason` values in the decline-reason table above. The `outcome`
label is also closed: it is exactly `submitted`, `blocking_setup_failed`,
`drain_failed`, `drain_cancelled`, `hold_observer_shutdown`,
`submission_abandoned`, `executor_submission_rejected`, `native_load_failed`,
`buffer_validation_failed`, `platform_writer_transfer_failed`,
`native_io_failed`, `duplicate_writer_failed`, `reader_preparation_failed`,
`prefix_downstream_closed`, or `windows_raw_handle_rejected`. The last value
records the deliberate Windows raw-handle rejection exposed by the Python shim.
The hand-off counter increments once for each such outcome, including a
successful submission. `outcome` is the only label on the hand-off counter.
Descriptor numbers, Windows handle values, errno values, exception types,
exception messages, and tracebacks are never metric labels. Observer failures
are logged and do not alter the successful fallback or the caller's
cancellation. [ADR-008](adrs/adr-0008-rust-pump-observation-channel.md) records
the decision.

`cuprum_rust_pump_held_pairs` is the channel's only gauge. The coordinator
emits a `handoff_hold` event with `held_delta=1` after acquisition and before
the buffered drain, and one with `held_delta=-1` when its own hold ends. After
a successful activation that release lands before submission, while the
coordinator still owns the activated pair: submitting hands the state to the
completion callback immediately afterwards. A shutdown signal raised by a
release observer therefore rolls the pair back — closing it, restoring its
blocking modes, and publishing `submission_abandoned` — before the signal
travels. A failed drain and a refused activation close the pair before the hold
ends, so their release follows that closure. After a successful activation the
order reverses: the release lands first, and a native load, a descriptor
duplication, or an executor rejection that then fails rolls the pair back
afterwards.

`PumpMetricsHook` accumulates those deltas per collector, and hooks given the
same registry share that collector's count, so one hook's release cannot
publish zero while another still holds a pair. Sharing is an explicit
dependency: a `HeldPairCounterRegistry` constructed at the composition root is
passed to every hook reporting to the collector, and a hook constructed without
one reports no gauge and registers nowhere. That keeps constructing a hook from
mutating process-global state: a library may emit metrics and tracing, but it
must not install a global recorder. Every hook reporting to one collector must
use the same registry, because two registries would give that collector two
unrelated totals.

That sharing also covers a collector without weak-reference support: an entry
for a collector that can be weakly referenced retires with the collector, and
one whose collector cannot be weakly referenced holds it — keeping its identity
unique — and retires once the last hook reporting to it is gone and nothing is
held. The registry retires such an entry from a weak-reference finalizer, which
can run inside publication and so can take the registry's lock while the
counter's is still held. The nesting is one-way: retirement reads the counter's
total without taking the counter's lock, and nothing else in the registry
acquires it, so the two locks cannot form a cycle. The counter's lock guards
the claim, the update, and the publication; the registry's lock guards only its
entries.

One event delivered to more than one of those hooks — a nested `observe_pump`
registration delivers every event to both contexts — moves the shared total
once, so the gauge counts held pairs rather than hook deliveries. The core
emitter stamps each delivery with a `PumpEmission` token and closes it once the
delivery ends; the counter claims each event by that token and only while the
token is still open. One emission's deliveries all run inline on the thread
that emitted it, so a second thread's event arriving between them cannot make
the rest count again, and a hook that emits an event of its own while it is
being called nests a separate emission with its own token, which counts on its
own without releasing the outer event's claim. The adapter reads the token from
`PumpEvent.emission` and imports no private core state. The running total is
published under the same lock, so a release cannot reach the collector before
the acquisition it followed.

Gauges are a separate, optional capability: `GaugeMetricsCollector` in
`cuprum/adapters/gauge_metrics.py` is a runtime-checkable protocol, and a
collector that does not implement it keeps working for counters and histograms
and is simply skipped for gauges. This keeps the existing two-method
`MetricsCollector` contract intact.

#### Pump hook failure policy

Every pump event, including a hand-off outcome, is delivered through
`_emit_pump_event` in `cuprum/pump_observation.py`.
`_emit_rust_pump_handoff_outcome` delegates to it rather than wrapping it, so
hand-off events share the channel's one failure policy.

A hook that raises an ordinary `Exception` is reported at `WARNING` on the
`cuprum.pump_observation` logger as `pump_observer_failed`, naming the hook's
error type and the event's phase, then absorbed; the remaining hooks still
receive the event. A hook that returns a value is reported as
`pump_observer_returned_value`, and a returned coroutine is closed. Should
closing that coroutine itself raise an ordinary `Exception`, it is reported as
`pump_observer_disposal_failed` and absorbed the same way, so disposal can
neither interrupt emission nor skip later hooks.

Anything that is not an `Exception` — `SystemExit`, `KeyboardInterrupt`,
`asyncio.CancelledError` — propagates unchanged, whether raised from the hook
call or from disposal, but only after every registered hook has received the
event. A signal raised by the first hook must not deny a later observation to
the hook behind it, and the hold gauge depends on that: the release it matches
would otherwise be skipped and the gauge would stay at one. Propagation is safe
at every hand-off site because each has already closed, rolled back, or handed
off the descriptors it owns before emitting: a failure site closes the writer
first, the rollback emits after restoring state, the hold release rolls an
activated pair back if a signal interrupts it, and the `submitted` emission
happens once the completion callback owns cleanup — so a propagating signal
cannot strand a descriptor.

This deliberately differs from `sh.observe` hooks, whose exceptions fail the
observed command: a pump observer must not be able to turn a hop that would
have succeeded into a failure. `cuprum/unittests/test_pump_observation.py` and
`cuprum/unittests/test_pump_hook_disposal.py` carry the regression coverage.

#### Echo and stream-operation hook disposal policy

Echo hooks and stream-operation hooks are synchronous and must return `None`.
Other return values are reported by the existing `echo_observer_returned_value`
and `stream_operation_observer_returned_value` warnings. Each channel closes a
returned native coroutine, but does not await, cancel, or close other
awaitables or objects.

If a native coroutine's `close()` raises an ordinary `Exception`, its channel
reports the traceback at `WARNING`, absorbs the exception, and continues
delivery to later hooks. Echo reports `echo_observer_disposal_failed` on the
`cuprum.echo_observation` logger with `cuprum_stream` context. Stream-operation
reports `stream_operation_observer_disposal_failed` on the
`cuprum.stream_observation` logger with `cuprum_operation` context. The shared
module-private `cuprum._hook_disposal._close_returned_coroutine` helper accepts
one channel-specific context carrying its logger, action, message, and event
fields, keeping the close guard and exception boundary consistent. Its reuse
scope is synchronous hook disposal in the pump, echo, and stream-operation
observation channels; each channel retains its own log message and context
fields. `SystemExit`, `KeyboardInterrupt`, and `asyncio.CancelledError`
propagate unchanged from disposal.

The cross-channel design boundary is recorded in
[Cuprum design: observation-hook coroutine disposal](cuprum-design.md#observation-hook-coroutine-disposal-boundary).

`cuprum/unittests/test_echo_hook_disposal.py` and
`cuprum/unittests/test_stream_operation_hook_disposal.py` cover these
contracts. They share the started-coroutine fixtures in
`cuprum/unittests/_hook_disposal_test_helpers.py`; that module is scoped to
hook-disposal tests and is also used by the pump disposal suite.

### `_pipeline_wait` completion command/query seam

`cuprum/_pipeline_wait.py` splits completion handling on the same command-query
line, so the fail-fast ordering rules can be verified without processes or a
clock.

The seam is also a module boundary. `cuprum/_pipeline_wait_state.py` owns the
pure `_PipelineWaitState` transition — the command, the query, and the
`from_processes` constructor that builds the wait tasks — while
`cuprum/_pipeline_wait.py` owns the asyncio orchestration around it
(`_wait_for_pipeline`, `_process_completed_task`, and the `asyncio.wait` batch
tie-break below). The class is imported into `_pipeline_wait.py` from the state
module rather than defined there, and that import is the compatibility surface:
existing importers — including `_pipeline_wait_records.py` and the symbolic,
state-machine, and async test modules — keep reaching `_PipelineWaitState`
through `cuprum._pipeline_wait`, so the split moved the definition without
moving the import target. New code should import it from
`cuprum._pipeline_wait_state` directly; the `_pipeline_wait` name is retained
for callers and tests written before the split, not as the preferred entry
point.

The split has two reasons, and they reinforce each other. The first is
verification: the state module has no I/O, no signals, and no clock of its own,
which is what lets Hypothesis and CrossHair drive it directly, and folding it
back into `_pipeline_wait.py` would put it behind the asyncio machinery those
tools cannot cheaply exercise. The second is module size: `_pipeline_wait.py`
had grown to 415 lines against the repository's 400-line `max-module-lines`
limit, so the seam drawn on the command-query line is also the line the
decomposition had to follow. See the addendum to ADR-007.

- `_PipelineWaitState.record_completion(completed_idx, exit_code, *, ended_at)`
  is a **command**. It writes the completed stage's exit code and the injected
  completion time into that stage's slots, and latches `failure_index` only for
  the *first* non-zero exit in completion order — completion order, not stage
  order, so a stage failing earlier in time wins over a lower-indexed stage
  failing later. It stays deterministic because the caller supplies `ended_at`
  rather than the method reading the clock.
- `_PipelineWaitState.should_terminate_others(completed_idx)` is a
  **side-effect-free query**. It returns `True` only for the latched first
  failure, and `False` for a final-stage failure because no other pipeline
  stage needs stopping. It reads state without changing it, so it is safe to
  call repeatedly and in any order after the command has run.
- `_process_completed_task(...)` owns the runtime concerns: it reads the clock,
  invokes the command, emits the structured records described below, and acts
  on the query by awaiting `_terminate_pipeline_remaining_stages`. Keep logging
  and I/O here — moving either into the command or the query would break the
  determinism the symbolic verification depends on.

Completion order governs — except in the one case where there is no completion
order left to observe. `asyncio.wait` hands back the settled tasks as an
*unordered set*, so stages that land in the same batch are indistinguishable in
time. `_wait_for_pipeline` therefore feeds each batch through
`_process_completed_task` in ascending stage-index order:

```python
for wait_task in sorted(done, key=lambda task: state.task_to_index[task]):
```

That sort is a tie-break, not a priority. Across batches the stage that
completed first still latches `failure_index`, exactly as `record_completion`
describes; the sort only orders the stages *within* a single `asyncio.wait`
batch, where the alternative is set iteration order and a `failure_index` that
varies between runs of the same pipeline. Ascending stage index is the tie
worth breaking towards because in a pipeline the upstream stage is the one
whose failure causes the downstream failures it triggers, so the earliest stage
names the cause rather than a symptom.

Two consequences follow for anyone changing this seam. Removing the sort does
not change which stage is *usually* reported, so a test that fails stages at
distinct times will not catch its loss; only one that forces stages into a
single batch will, which is what `TestSimultaneousCompletions` in
`cuprum/unittests/test_pipeline_wait_async.py` exists to do. And the tie-break
lives at the async boundary rather than in the pure transition, which is why
`record_completion` is specified purely in terms of the order it is called in —
the Hypothesis and CrossHair layers drive that transition directly and never
see a batch.

When that fail-fast path fires it is no longer silent. Three structured records
are emitted through `logging.getLogger("cuprum._pipeline_wait")`, distinguished
by a stable `cuprum_action` field and sharing `cuprum_stage_index`,
`cuprum_stage_count`, `cuprum_exit_code`, `cuprum_duration_s` (elapsed from the
stage's recorded start to the injected completion time), and `cuprum_exec_id`:

- `pipeline_stage_first_failure` — emitted once, when a completion newly
  latches `failure_index`.
- `pipeline_fail_fast_termination` — emitted immediately before termination is
  awaited.
- `pipeline_fail_fast_terminated` — emitted once termination returns, adding
  `cuprum_terminated_stage_count` and `cuprum_termination_duration_s`.

No record is emitted for a successful exit, for a later failure once
`failure_index` is latched, or — for the two termination records — for a
failure with no other stage left to stop. That last case covers more than the
final-stage and single-stage failures the ordering query rules out: a batch is
processed in stage order, so an upstream failure can be reached after every
sibling has already exited. `_process_completed_task` therefore asks
`_has_stages_to_terminate`, which wraps the same `_stages_to_terminate` reducer
the teardown selects its targets with, before publishing anything; the
`pipeline_fail_fast` event is withheld on the same condition.
`pipeline_stage_first_failure` is not, because the failure latched regardless.

Their shape lives in `cuprum/_pipeline_wait_records.py`, separately from the
decision that fires them, because the payload is a published contract that the
users' guide documents while the ordering decision is a verified transition.
That module hard-codes the logger name rather than using `__name__` for the
same reason: operators are told to attach handlers to `cuprum._pipeline_wait`,
so the name is part of the contract and must not follow the module the code
happens to live in.

Two of those fields exist to make a record joinable rather than merely
descriptive:

- `cuprum_exec_id` is the stage's `_StageObservation.exec_id`, the same
  per-execution token the observe hooks publish on that stage's span and its
  `start` and `exit` events. It reaches the wait path through
  `_PipelineSpawnResult.stages.observations`, the immutable `_StageWaitContext`
  snapshot passed to `_PipelineWaitState.from_processes` alongside
  `started_at`. It defaults to an empty tuple, and `_PipelineWaitState.exec_id`
  then reports `None` because the pure transition never reads it and the
  symbolic model must not carry it.
- `cuprum_terminated_stage_count` is what
  `_terminate_pipeline_remaining_stages` returns. Reporting it from the helper
  that does the terminating, rather than recomputing the selection at the call
  site, is what keeps the count honest when the selection changes.

The fail-fast decision is also projected through the opt-in adapters:
`MetricsHook` increments `cuprum_pipeline_fail_fast_total` with only the
`program` and `project` labels, while `TracingHook` records a
`cuprum.pipeline_fail_fast` event on the failing stage's span. The event and
the three structured records above share the stage's `cuprum_exec_id`; no
captured output or unbounded identifiers are used as metric labels.

Three verification layers cover this seam; keep all three when changing it:

```bash
# The state machine, boundary cases, async boundary, batch ordering,
# observability, fail-fast event, and end-to-end wiring are split into eight
# focused modules sharing `cuprum/unittests/_pipeline_wait_support.py` scaffolding.
uv run pytest -q \
  cuprum/unittests/test_pipeline_wait.py \
  cuprum/unittests/test_pipeline_wait_state_machine.py \
  cuprum/unittests/test_pipeline_wait_examples.py \
  cuprum/unittests/test_pipeline_wait_async.py \
  cuprum/unittests/test_pipeline_wait_batch.py \
  cuprum/unittests/test_pipeline_wait_observability.py \
  cuprum/unittests/test_pipeline_wait_fail_fast_event.py \
  cuprum/unittests/test_pipeline_fail_fast_wiring.py
# CrossHair PEP 316 contracts over the bounded symbolic model.
uv run pytest -q cuprum/unittests/test_pipeline_wait_crosshair.py -m crosshair
uv run crosshair check \
  cuprum/unittests/test_pipeline_wait_crosshair.py \
  --analysis_kind=PEP316
```

The symbolic model in `cuprum/unittests/test_pipeline_wait_crosshair.py` is
bounded on purpose: preconditions cap the pipeline at three stages, exit codes
at `-2..2`, and timestamps at `0.0..4.0`, and the state is built directly with
only the fields the pure transition reads, so no asyncio task, subprocess, or
clock enters the symbolic space. The contracts confirm that a completion writes
only its own slot, that the first non-zero completion latches `failure_index`
and a later one does not replace it, that `should_terminate_others` is true
exactly for a non-final first failure (covering the final-stage and
single-stage cases), and that repeating the query changes nothing.

That module probes CrossHair at import time through the same shared helpers
described above, so it degrades to a skip only for a missing dependency or an
unsupported tracer, and confirms its contracts on every supported interpreter.

## Canonical stream-drain loop

`_StreamConfig.read_size` carries the active private read size for one stream;
its default is `_READ_SIZE`, currently 65536 bytes. The private
`cuprum._streams._consume_stream(stream, config, *, on_line=None,
relay_diagnostics=None)`
and `_drain(stream, config, *, on_chunk=None, relay_diagnostics=None)`
functions use `config.read_size` for each read. `_drain` is the single
read-and-fan-out loop behind both consume variants. It reads in that configured
size, awaits `CaptureSink.absorb` with the **raw** chunk when capturing, echoes
each chunk to the configured sink when echoing, and hands the chunk to the
optional `on_chunk` callback for variant-specific processing:

- `_consume_stream_without_lines` calls `_drain` with no callback.
- `_consume_stream_with_lines` supplies an `on_chunk` callback that feeds the
  incremental decoder and emits completed lines, then flushes the decoder tail
  after the drain returns.

`CaptureSink` in `cuprum._capture_types` is the drain's per-stream capture
capability. The accumulator built from the resolved policy decides what it
retains: all bytes received by the drain for full capture, a bounded tail for
bounded capture, or memory followed by a spill file for file-backed capture.
`finalize()` returns a `CaptureFinal` with the rendered payload,
`CapturedStream` metadata, and an optional `SpillHandle`. `_finish_drain`
carries those values together in `_CapturedDrain` so result assembly cannot
separate a payload from the record or cleanup handle that describes it.

Re-use policy: the public entry point remains `_consume_stream`, which
dispatches between the two variants on whether an `on_line` callback was
supplied. Any fix to the read/echo/capture mechanics belongs in `_drain` so the
capture path and the line-emitting path cannot silently diverge; new consume
variants must layer behaviour through `on_chunk` rather than copying the loop.

`CaptureSink` in `cuprum._capture_types` is asynchronous — `absorb`,
`finalize`, and `cleanup` are all coroutines — but no single owner awaits all
three. The drain awaits `absorb` once per raw chunk and `finalize` once when
the drain settles. `cleanup` belongs to the run's teardown instead:
`_finalize_capture_handles` is awaited by the success path beside result
assembly and by `_reconcile_run_tasks` after a teardown drain, and it closes
the handles the drain results carry before calling `_cleanup_capture_sinks` on
the accumulators. That second call is the only path reaching a drain that was
cancelled mid-await and so never finalized. `_cleanup_capture_sinks` in
`cuprum/_capture_cleanup.py` gives every non-`None` sink its own turn: it
gathers every `sink.cleanup()` with `return_exceptions=True`, then re-raises
the first collected failure once all attempts have finished. A sink that cannot
remove its own file therefore cannot strand another stream's file, and the
caller still learns that a file may remain. The two heap-backed accumulators
answer without suspending, so awaiting costs one coroutine step per chunk; the
file-backed one spills through `cuprum._capture_spill_io`, whose `_SpillIo`
serializes that accumulator's blocking calls onto a worker thread so the loop
stays free and the file's contents stay in the order the child wrote. Its
read-back and rendering half — the single flush, the byte-mode read, and the
`CaptureFinal` it builds — lives in `cuprum._capture_file_finalize` as a mixin
the accumulator inherits, so `cuprum._capture_file` stays within the module
line budget while the two halves keep one owner. A new accumulator implements
the same three coroutines rather than a second synchronous protocol, because a
policy test in the drain would be one place where a file-backed sink could be
driven on the loop inadvertently.

The pipeline side uses the same keyword-only contract: `_pump_stream` and its
`_relay_chunks`, `_drain_stream_reader`, and `_drain_stream_reader_bounded`
helpers accept `read_size` overrides. The `_pump_stream_dispatch` adapter
accepts an optional override and otherwise falls back to the execution-local
read size held by the private `ContextVar`. Profiling scopes each worker with
`_override_read_size`, so every value supplied through `--read-sizes` reaches
the consume and pipeline pump paths without changing public runtime
configuration.

### Bounded echo copy-volume regression

`_encode_prefix` in `cuprum/_echo_truncation.py` must stay linear in the line
it is given: the text-sink path records the last safe source and encoded
lengths and copies each prefix once, and each marker-adjustment pass re-runs
that linear search. `cuprum/unittests/test_echo_truncation_cost.py` guards the
contract without wall-clock timing by counting copied bytes directly. A
duck-typed stand-in for the source line records every slice it is given, and a
module-local shadow of `bytes` counts conversions from a `bytearray` or
`memoryview` while excluding the per-byte `bytes((byte,))` decode probe. The
shadow is a callable rather than a type, so an `isinstance(..., bytes)` check
added to the module would fail the test loudly. Every measurement asserts a
non-zero counter first, and the bounds are stated as ratios — one line against
eight, and a bound against four times that bound — so a faster machine cannot
weaken the regression.

### Byte-exact capture mode

The `run_bytes()` entry points on `SafeCmd` and `Pipeline` are not separate
runners. A byte run is an ordinary run carrying one extra fact,
`capture_bytes`, on its resolved `_SubprocessExecution` state. That fact flows
to `_StreamConfig.capture_bytes`. Every capture accumulator retains raw bytes;
`cuprum._capture_decode._render` is the single seam that returns those bytes
unchanged for byte mode or decodes them with the configured encoding and error
policy for text mode. A kept file-backed text capture leaves its bytes at the
reported path; a spill the caller does not keep is removed during cleanup. Byte
mode reads a spill back because the caller asked for the child's bytes as the
result. That read-back means byte mode does not retain the bounded-memory
guarantee of text mode.

Capture and line emission are independent channels, which is what lets one
drain serve both modes:

- The per-stream capture accumulator receives raw chunks and applies its
  retention policy without changing the bytes sent to the other consumers.
- `_consume_stream_with_lines` decodes a *copy* through its own incremental
  decoder to find line boundaries and publish lines.
- The two therefore compose. A byte-exact run with a registered `sh.observe()`
  hook returns the child's own bytes while its observers receive decoded lines.

Narrowing happens on the way out, at one seam per result class:
`_require_bytes` and `_require_text` in `cuprum._result_assembly` re-take the
guarantee that a drain's widened `str | bytes | None` payload matches the mode
the result is being built for, raising `_ExecutionInvariantError` on a mismatch.
`cuprum._bytes_run` holds the equivalent narrowing for whole result objects,
plus `_validate_bytes_output`, which rejects a caller-supplied
`RunOutputOptions.on_line` before anything spawns.

The resolved mode reaches observation as a typed event field, not a tag.
`_prepare_execution_observation` reads `_ExecutionState.capture_bytes` and
`_build_pipeline_observations` reads `_PipelineRunConfig.capture_bytes`; each
builder resolves the flag to a `CaptureMode` member on
`_StageObservation.capture_mode`, and every emitted `ExecEvent` therefore
carries `capture_mode` on every phase, exactly as `env_mode` does and for the
same reason. It must stay a trusted field: the adapters assert that
`cuprum_tags` never reaches their extras, so a mode travelling as a tag would
never be projected at all. `_event_common_fields` in `cuprum.adapters._support`
renders it once for both the `cuprum_` and `cuprum.` prefixes;
`cuprum.adapters._metrics_operations` adds the `capture_mode` label to
`cuprum_executions_total` and `cuprum_failures_total` through
`_execution_mode_labels`, the one place both execution-mode labels are composed.

Two diagnostics sit on the mode boundaries and neither may render a captured
payload: `_validate_bytes_output` in `cuprum._bytes_run` warns on the pre-spawn
`on_line` refusal — a rejection emits no execution event, so the warning is the
only record an operator can see — and `_require_mode_payload` in
`cuprum._result_assembly` logs the mode, stream, expected type, and actual type
on a mode/payload invariant mismatch before raising. Both must keep to bounded
fields; the callback object and the payload stay out.

Re-use policy: a new narrowed result class must go through both seams rather
than asserting a payload's type away with a cast, and any new consume variant
must keep the buffer raw so byte mode stays available to it. A new mode value
must be added to `CaptureMode` rather than spelled as a literal, since the
value is a metric label and a log field that operators filter on. The `on_line`
rejection is policy, not capability — the drain itself honours the combination;
see [ADR-007](adrs/adr-0007-subprocess-execution-module-boundaries.md) for the
module boundaries it belongs to, and the
[binary output section](users-guide.md#binary-output) of the users' guide.

A stream that was never attached is the one payload the drain does not render:
`_empty_capture` reports `b""` or `""` according to the mode, matching
`_consume_stream_without_lines`.

## Owned live byte-stream internals

`SafeCmd.start_bytes()` is a separate immediate owner, not a flag on
`run_bytes()` or `start()`. It returns `RunningBytesCommand`, which shares the
process record, settlement task, stop lock, control operations, and shielded
`async with` teardown with `RunningCommand` through
`cuprum/_process_handle/base.py`; only the result type and the reader surface
differ. `cuprum/_byte_stream/handle.py` owns that handle.

The live surface is two `ByteStreamReader`s fed from the existing single drain.
`cuprum/_stream_tap.py` carries the per-stream chunk, end-of-stream, failure,
and completion callbacks; `cuprum/_stream_drain_loop.py` invokes them from the
one fan-out, after capture and echo and before line decoding. A byte run and a
text run therefore call the same consume entry point with the same argument
counts. The tap is a field on `_StreamConfig`, not an extra parameter, and it
must be invoked by exactly one layer: composing it into the line feeder as well
delivers every chunk twice.

`cuprum/_byte_stream/byte_queue.py` owns the lossless byte-bounded queue. While
the reader is live, `put` waits for capacity and never drops a byte; settlement
sets a provisional release that lets a blocked `put` finish with the part that
fits and count the rest. The first terminal state published is final — `FAILED`,
`EOF`, `READER_CLOSED`, or `TRUNCATED_BY_SETTLEMENT` — and a failure recorded
after another state is retained for settlement without rewriting the reader's
closure. `cuprum/_byte_stream/reader.py` turns the queue into `ByteChunk`
values, publishes `capacity_waiting` from the queue's outstanding `put` flag,
and raises `LiveStreamError` only for a `FAILED` closure;
`cuprum/_byte_stream/wiring.py` builds the queues, readers, and taps, so a
reader cannot be wired to the other stream's queue.

`cuprum/_byte_stream/settlement.py` owns the byte-specific settlement half: it
releases both queues before waiting for the child, races the exit against the
stdin writer and both consumers, publishes a failed consumer as
`LiveStreamError`, keeps a producer failure a `StdinSourceError`, and raises a
recorded stop cause even when the stop made the child exit first. The generic
coordinator, delivery close, and result assembly belong to the text handle; the
byte path reuses them through `_SettlementPlan` and `_assemble_handle_result`.

The shared seams the byte path builds on, with their responsibilities, are
listed in
[repository layout](repository-layout.md#owned-live-byte-stream-seams).

The failure boundaries record bounded structured fields on `cuprum.stream`
(consumer stop and settlement truncation) and `cuprum.reclaim` (failed-start
reclaim). ADR-0032's observability amendment lists each record and its fields,
and states why no metric counter accompanies them.

`cuprum/_process_handle/reclaim.py` owns `_reclaim_failed_start`, the guarded
reclaim both `start()` and `start_bytes()` run when the child exists but its
announcement or task attachment fails. It shields termination and output-
transport release. A termination failure, or a transport-release failure raised
outside the shared helper's own reporting, is noted on the startup error and
reported through `_ReclaimFailure`; the shared `_release_output_transports()`
helper may report an internal close failure without adding that note, so the
note is not a complete inventory of transport-close records.
`cuprum/_cleanup_reporting.py` owns `_report_discarded_cleanup`, which records
a shielded cleanup failure that a cancelled caller cannot receive. The record
is best-effort: a raising logging handler can drop it, but it never replaces
the cancellation.

Re-use policy: a new live-reader behaviour belongs in the queue or the drain
tap, not in a second pipe reader; a new terminal state belongs in
`StreamClosure` and must be added to the queue's publish rule and the reader's
iteration rule together. A new handle-wide lifecycle rule belongs in
`_OwnedCommandHandle`, and a byte-specific stop or settlement step belongs in
`cuprum/_byte_stream/settlement.py` or in a reconcile hook, not in a second
copy of the coordinator. The public vocabulary (`ByteChunk`, `StreamClosure`,
`ByteStreamReader`, `RunningBytesCommand`, `LiveStreamError`) is re-exported
from `cuprum` and `cuprum.sh`; see design section 13.11.6 for the module
boundaries and the users' guide for the caller-visible contract.

### Live-byte test infrastructure

The live-byte suite is split by responsibility: the supervised scenarios in
`cuprum/unittests/test_live_byte_streams.py`, the public surface in
`test_live_byte_stream_api.py`, cancellation in
`test_live_byte_stream_cancellation.py`, capture and parity in
`test_live_byte_stream_capture.py`, and platform probes in
`test_live_byte_stream_platform.py`. Their shared child builder, scenario
tuples, reader helpers, and cleanup probes live in
`cuprum/unittests/_live_byte_stream_support.py`.

The POSIX trailer scenarios wait for a live stdout capacity wait before calling
`terminate()`. The child blocks `SIGTERM` and consumes it with
`signal.sigwait`, keeping buffered writes outside a signal handler. One case
leaves the last prefix byte buffered and another flushes it before readiness.
In a third, the child's raw writer emits readiness after a partial write inside
the first flush. It records a pending signal (`P`) before returning the short
count. Only after the flush completes does the child consume the signal. This
distinguishes an active flush from buffered data alone. Stderr records readiness
(`R`), signal receipt (`S`), prefix flush completion (`F`) and trailer
completion (`T`). The trailer exceeds two mebibytes so the pipe and asyncio
reader cannot absorb it on the tested hosts while live delivery is blocked.
Live delivery may truncate during settlement. Full capture must still contain
the exact prefix and trailer.

`tests/helpers/supervised_scenario.py` runs each scenario in a separate
interpreter in a new POSIX session. At a hard deadline it kills the scenario's
process group, and also reclaims a group the scenario published for an
`OWN_GROUP` run; a descendant that moved itself into another group of the same
session is outside that reach. On Windows it kills the process tree with
`taskkill /T` and falls back to a recursive PowerShell walk plus a direct root
kill. A rescued timeout is reported as a failure. Collection after the kill is
bounded: a scenario whose pipes stay open because a descendant left the killed
group is reported with `collection_abandoned` instead of holding the supervisor
open, and the abandoned pipes are deliberately not closed on the supervisor's
thread, because a timed-out `communicate()` can leave a reader thread holding
the stream's buffered-I/O lock. The scenario modules and their responsibilities
are listed under
[live-byte supervised scenario modules](repository-layout.md#live-byte-supervised-scenario-modules);
setting `CUPRUM_LIVE_SCENARIO_WAIT_ROUTE=fallback` makes the dispatcher select
the asyncio reaping route instead of `wait4`, which is how the POSIX scenarios
are run under both routes.

Re-use policy: a new scenario is one function in the module that owns its
category, registered in the dispatcher and in the portable or POSIX tuple; it
communicates only through the child's actual bytes and closures, and gets its
deadline from the supervisor rather than an in-process sleep.

### Aggregate Python stream-operation observation

The stream paths expose opt-in aggregate completion telemetry through
`cuprum.stream_observation.observe_stream_operation`. Registration is
context-local, so an unregistered drain, pipeline transfer, or native-hop
settle performs no measurement or event dispatch. A completed operation emits
at most one `cuprum.stream_events.StreamOperationEvent`, after the operation
(including any bounded post-close drain) has finished. No event is emitted per
read or per chunk.

`StreamOperationEvent` has these fields:

- `operation`: `stream_drain` for `_drain`, `pipeline_transfer` for
  `_pump_stream`, and `native_hop_settle` for the post-close window a native
  Rust hop runs after its worker has settled. The native hop has its own value
  because the worker wrote its bytes: the settle measures only what the
  coordinator read and released, so reporting it as a transfer would understate
  the hop and double-count the reader.
- `outcome`: one of the closed values `eof`, `cancelled`, `failed`,
  `downstream_closed`, or `post_close_drain_timeout`.
- `bytes_consumed`: the aggregate number of bytes returned by the reader,
  including bytes discarded after downstream closure.
- `read_operations`: the aggregate number of completed reader calls, including
  the call that returns EOF.
- `duration_s`: monotonic elapsed duration in seconds.
- `exec_id`: an existing pipeline-stage execution token when it can be safely
  inherited; direct drains carry `None`.

`observe_stream_operation` accepts synchronous hooks. Hook failures are logged
and suppressed, so an observer or metrics collector cannot change stream
execution. `cuprum.adapters.stream_metrics.stream_operation_metrics_hook`
adapts events to the established `MetricsCollector` protocol:

| Metric                                          | Type and unit       | Labels                 |
| ----------------------------------------------- | ------------------- | ---------------------- |
| `cuprum_stream_operation_bytes_total`           | counter, bytes      | `operation`, `outcome` |
| `cuprum_stream_operation_read_operations_total` | counter, operations | `operation`, `outcome` |
| `cuprum_stream_operation_duration_seconds`      | histogram, seconds  | `operation`, `outcome` |

*Table: aggregate metrics emitted for completed stream operations.*

Both labels use only the closed `StreamOperation` and `StreamOperationOutcome`
vocabularies. Payloads, read sizes, paths, PIDs, descriptors, command
arguments, exception text, and other unbounded values are not metric labels.

When echoing, `_drain` writes raw bytes to sinks with a `.buffer`. For
text-only sinks, it owns an incremental decoder configured with
`config.encoding` and `config.view_errors`, then flushes that decoder at end of
stream. This preserves multibyte characters that span read chunks.

Presentation framing has a matching flush obligation. A sink session that
redirects echo writes each workflow-command block through `_write_frames`,
which writes the whole block to the session's text destination and then flushes
it once, so the block is published at the flush that ends it rather than at
some later line or at close. That is an ordering guarantee, not an atomicity
one: another writer can interleave between a block's writes, and a failed flush
leaves the bytes already written in the destination. Otherwise a buffered text
wrapper would retain the frame while the binary fast path wrote child bytes to
the same underlying buffer and flushed them first, so the runner could read
child output above the protective frame. The raw-byte echo path is unchanged:
it still writes to `.buffer` and flushes there, and the session's own flush is
what makes the frame visible ahead of it.

`_StreamConfig.view_errors` resolves the error policy for a view: byte-exact
runs replace undecodable input under `OBSERVER_ERROR_POLICY`, because reading
`config.errors` there would let a strict capture policy end a run from the read
loop, while text runs keep `config.errors`, so a strict text run still raises
from echo exactly as it did before byte mode existed. See
[ADR-007](adrs/adr-0007-subprocess-execution-module-boundaries.md). Capture
receives each raw chunk independently of the echo decoder, and
`cuprum._capture_decode._render` renders the accumulator's retained bytes as
text or bytes at finalization.

`_drain_chunks` invokes `config.activity` immediately after a non-empty raw
read, before capture retention, decoding, echoing, and line callbacks. This is
the only activity signal the idle heartbeat sees, so a partial line, a
multibyte sequence split across reads, discarded output, and a chunk that is
never echoed all count as activity, while EOF and parent-generated diagnostics
do not. The callback receives no child bytes: it exists to reset a timer, not
to observe output.

The echo renderer lives in `cuprum/_stream_echo.py`, which owns the sink write
and incremental decoder and records where a mirrored sink ended up; the mirror
cursor it records into is created and retained by the idle heartbeat
(`cuprum/_idle_heartbeat.py`) and reaches the renderer through `_StreamConfig`.
The drain loop in `cuprum/_streams.py` reads the bytes and coordinates capture,
echo, and line delivery; capture rendering remains in
`cuprum._capture_decode._render`.

Each `_drain` call builds one frozen `_DrainState` carrying a mutable
`_EchoGuard` payload, so concurrent stdout and stderr drains disable echoing
independently. The drain loop sends ordinary chunks through `_echo_chunk`,
which applies the per-line byte bound; the bounded-line writer and the final
decoder flush through `_flush_echo_decoder` call `_echo_write` directly.
`_echo_write` in `cuprum/_stream_echo.py` owns this write-side policy;
`_streams` retains the drain lifecycle and re-exports `_write_chunk` for
existing internal callers. It catches `UnicodeEncodeError` unconditionally and
`BrokenPipeError` only under `BrokenPipePolicy.BEST_EFFORT`: the first failure
of either kind disables echo for the rest of that drain, logs one `WARNING` on
the `cuprum.stream` logger with structured `cuprum_*` extras, and lets every
other error propagate unchanged. The two recoveries share `_disable_echo`, so
the guard flip and its three bounded projections cannot drift apart; only the
`cuprum_error_category` differs. `CaptureSink.absorb` always runs before the
echo step, so a rejected echo write never loses bytes already accepted by the
capture policy, and the binary `.buffer` fast path inside `_write_chunk` is
unchanged. The catch is by `BrokenPipeError` name rather than `OSError`, which
is what keeps a genuinely unreachable device propagating under both policies.

The first failure is owned entirely by that one `_echo_write` transition: the
`cuprum.stream` `WARNING`, the opt-in `cuprum.echo_observation.observe_echo`
event, and the owned `RelayFallback` are three projections of the same guard
flip, emitted once per affected drain and never repeated by a later chunk or
the final decoder flush. Because `ExecPhase` is a closed set that registered
consumers match exhaustively, the echo channel carries its own
`cuprum.echo_events.EchoEvent` type on its own hook registry rather than a new
phase, so consumers opt in by registering and unregistered callers pay nothing.
`cuprum.echo_observation._emit_echo_event` reports and skips ordinary
`Exception` failures, mirroring `cuprum.pump_observation`, while
`KeyboardInterrupt`, `SystemExit`, and `asyncio.CancelledError` propagate
untouched, so a broken metrics backend cannot change what a run captures.

### Result diagnostics ownership

The same transition also appends one `cuprum.echo_events.RelayFallback` record
to a caller-owned `cuprum._streams._RelayDiagnostics` collector. Each command
hands one collector per stream into its `_consume_stream` calls and retains the
pair on its `_RunTaskOwnership` (single-command) or per-stage spawn state
(pipeline), so the exactly-once reconciliation point settles each collector and
its result builder flattens stdout-then-stderr records into that command's
`CommandResult.relay_fallbacks`. Collectors are never shared between commands,
stages, or nested runs, and the result diagnostics are not collected by
registering a public echo observer: context-scoped events carry no execution
identity, so they cannot attribute nested or concurrent runs. On a timeout or
cancellation that prevents a result, the records stay on the echo observation
channel and the collectors are simply never settled; no exception payload
fields are added.

`cuprum/unittests/test_stream_property_based.py` and
`tests/behaviour/test_stream_property_preservation_behaviour.py` hold the
public-boundary property coverage: Hypothesis generates byte payloads split at
arbitrary boundaries and asserts that real subprocess pipelines preserve
payloads, keep final stdout and stderr captures independent, and echo all
stdout and stderr text when both streams share one sink.
`cuprum/unittests/test_stream_drain.py` keeps focused direct coverage for the
canonical helper contract and the two `_consume_stream` variants.

The 65536-byte value is a private, profile-selected Python tuning constant, not
a public configuration option. It is independent of the Rust extension's
`buffer_size`; changes to either value require their own benchmark evidence.
The selection evidence and raw samples are recorded in
[`tee-hotpath-read-size-sweep-2026-08-29.md`](tee-hotpath-read-size-sweep-2026-08-29.md).

### Concurrency model

Each `_drain()` invocation is self-contained. It receives its own
policy-specific `CaptureSink`, the line-emitting variant's
`codecs.IncrementalDecoder`, and any text-only echo decoder. The `on_chunk`
callback closes over the line decoder and acts only as the chunk delivery hook.
Concurrent stdout and stderr drains therefore do not share mutable capture or
decoder state; a file-backed accumulator serializes its disk operations through
its spill I/O helper.

The echo sink (`config.sink`) may be shared between concurrent drains when
stdout and stderr are both echoed. Writes to that sink interleave only at
`await` points: once a drain starts writing a single decoded chunk, there is no
intermediate `await` before that chunk write finishes.

Cancellation preserves partial capture when the policy asks for it. If a read
or a file-backed absorb is cancelled and the drain has a `CaptureSink`,
`_finish_drain` finalizes the bytes already accepted under that stream's
policy. Text mode returns decoded retained text or a spill path; byte mode
returns the exact retained bytes, reading a spill back when needed. If
`config.discard_on_cancel` is set, or no capture sink exists, cancellation
propagates without a partial capture result.

Callers must not share one `asyncio.StreamReader` between two `_drain()`
invocations. Each invocation must receive its own reader.

The idle heartbeat is run-owned rather than stream-owned: exactly one watchdog
exists per run, never one per stream and never a task per chunk.
`_build_idle_monitor` returns `None` when idle reporting is off, so a disabled
run creates no task and no timer. When enabled it is armed once, as described
below, and settled exactly once through `_stop_idle_monitor`, the idempotent
stop/cancel/await that every exit path shares, with the shielded cleanup path
as the backstop; a timeout, a cancellation, a callback failure, and a partial
pipeline spawn all leave no task behind. The watchdog is a second owner of the
run's lifetime, not of the child's: it observes silence and never terminates a
process or extends a timeout.

Structured observers are independent of the existing notification. The
`_IdleMonitor.launch` path snapshots registrations from
`cuprum.idle_observation` when the monitor is armed. Owned command handles arm
at settlement, on the first `wait()` or stop. Line streams arm when iteration
begins and ordinary run paths arm on their first successful spawn. Every due
tick sends one `IdleEvent` to the snapshot before calling `notify`. An ordinary
exception, a synchronously raised `asyncio.CancelledError` or an invalid return
retires only that observer for the run. These failures leave the child result
and timeout and cancellation cleanup unchanged. `KeyboardInterrupt` and
`SystemExit` retain their process-level behaviour.

### Structured idle-observation channel

Register a prompt synchronous hook with `observe_idle` to receive each frozen
`IdleEvent`. Detach its `IdleRegistration` in the same context and in reverse
registration order. Once armed, `_IdleObservers` retains its own snapshot.
Registration alone does not start a heartbeat. `RunOutputOptions.idle_after`
continues to control whether a watchdog is created. `ExecPhase` and
`MetricsHook` remain unchanged and retain their existing fail-propagating
contract.

Register `IdleMetricsHook` and `IdleTracingHook` through the same channel. The
metrics adapter increments `cuprum_idle_heartbeats_total` with only the closed
`scope` label (`command` or `pipeline`). The tracing adapter adds a
`cuprum.idle` span event with the fixed attributes `cuprum.scope`,
`cuprum.elapsed_total`, and `cuprum.elapsed_idle`, plus `cuprum.exec_id` only
for a single command. Neither adapter adds an unbounded metric label or
arbitrary event payload. Pipeline observations omit an execution ID because the
parent reads aggregate several stages. If an observer fails, one sanitized
warning on `cuprum.idle` carries `cuprum_action="idle_observer_disabled"`,
`cuprum_scope`, `cuprum_error_type`, and `cuprum_exec_id` when available. It
does not include exception text, traceback, or observer identity, and there is
no disabled-observer metric counter. See
[ADR-039](adrs/adr-0039-isolate-structured-idle-observation.md) and
[Cuprum design §7.4](cuprum-design.md#74-tee-and-output-observation) for the
decision and detailed contract.

### Startup abandonment after a post-spawn failure

A spawned child belongs to the run only once the setup that follows the spawn
has returned. `cuprum/_subprocess_startup_abandon.py` is the route that
reclaims it when that setup raises: `_abandon_started_process` takes the
process, the run's execution bundle, whatever tasks the failed setup had
already started, and, as a keyword-only `captures`, the capture accumulators it
had resolved, and runs one fixed sequence inside a single `_shielded_cleanup`.
Stop and reap the child under the run's own ownership policy, cancel and gather
the recorded tasks, close stdin, discard stdout and stderr to end-of-file,
close the output transports, then release the capture accumulators. Each step
is suppressed independently, so an ordinary cleanup failure cannot abort a
later step or replace the exception the caller is unwinding; a cancellation
propagates only after the sequence completes. ADR-007's 2026-10-30 addendum
records why the steps are ordered this way, and ADR-021 records why the pipe
release is bounded. The close is not redundant with the reaping on either
backend. The `wait4` owner collects the child and nothing else, and asyncio's
read-pipe transports wait for end-of-file before closing, so a discard that
ends at the grace rather than at end-of-file would otherwise leave the parent's
descriptor to be released only when the transport holding it was collected. The
reclaim asks the `wait4` owner through `close_output_transports`, and for the
fallback closes each output pipe's own transport through the stream that holds
it — never the subprocess transport, so termination and process-group ownership
are untouched. That close is the shared release every early-stop route uses,
and the context manager that composes it with a route's own cleanup lives
beside it. The bounded discard that precedes it belongs to
`cuprum/_subprocess_output_discard.py`, split out so this module stays within
the Pylint module ceiling; the reclaim still imports `_discard_outputs` into
its own namespace, so a failed discard is reported exactly as before.

Three rules matter when adding or moving a post-spawn step:

- A step that starts a task must record it immediately through
  `_record_started`, not after the whole set is built. A later step's failure
  means the finished tuple never exists, and a consumer started before the
  failure would then have no owner for the reclaim to cancel. The same rule
  applies to the owned handle, whose `_attach_run_tasks` passes its own
  `started` list to `_build_run_task_ownership` — the helper the streamed run
  and the line iterator also use — so the writer and both consumers are
  recorded as each is created.
- A new post-spawn failure point belongs inside the existing guard, passing the
  run's `recorded` list. Do not add a second unwind route and do not release
  the pipes before stopping the child: both drain policies wait for their
  consumers to reach end-of-file, which a live child can prevent.
- A failure point placed after the stream configs are resolved must also pass
  their accumulators through `captures`: a drain cancelled before it settles
  never builds the result that would carry its spill handle, so the reclaim is
  the only thing left that can remove the file.

The assembly those rules depend on is split in two, and the split is the
contract. `_build_run_task_ownership` starts the streamed run's stdin writer
and stream consumers and hands each task to the `recorded` list as it is
created; `_build_task_ownership` then assembles the record they are retained in
— the latch, the relay diagnostics, the idle monitor, and the capture
accumulators — without starting anything. The streamed run, the line iterator,
and the owned handle all come through the pair, so capture, echo, and sink
selection cannot drift between the three routes. The direct run
(`_run_subprocess_without_streams`) is the exception: it wires no stream
consumers and starts its own stdin writer through `_spawn_run_stdin_writer`,
records the task with `_record_started`, and keeps the `stdin_log` that call
returns for its own exit rendezvous, so it calls neither builder. A step that
starts a task belongs in `_build_run_task_ownership`; a field the run must keep
belongs in `_build_task_ownership`, where it cannot introduce a failure the
reclaim would have to cover.

`_report_reclaim_failure` lives in `cuprum/_reclaim_reporting.py` rather than
beside the reclaim sequence for two reasons: the sequence is already at the
400-line ceiling, and reporting is a distinct responsibility from deciding what
to reclaim. The reporter only writes the `cuprum.reclaim` log record and the
`teardown_error` event, and never suppresses, retries, or reorders a step. Its
operation categories are literals in the reclaim module, collected into
`_TEARDOWN_OPERATIONS` beside the `_ReclaimOperation` type so the metrics
adapter can bound the `operation` label by that set rather than by an open
string; a test asserts the type and the set agree. A category the adapter does
not recognize folds to `unknown` rather than being dropped, so a new step that
forgets to extend the set still appears in telemetry, just without its own
label.

The `SafeCmd.lines()` coordinator keeps its own unwind helper for a run whose
tasks were all built, because that abandons a larger record — the line stream
settles its queue telemetry and settlement latch — rather than a bare process.
When the builder itself fails partway there is no such record, so the line
iterator calls `_abandon_started_process` with the tasks it recorded as they
started. The owned-handle start keeps its own helper because it settles the
task set it attached. The single-command routes are pinned by
`test_direct_start_ownership.py` with real children: the failing `start` hook
in both streamed and direct shapes with and without stdin, an injected consumer
failure after the first consumer started, an injected stdin-writer failure, the
POSIX `OWN_GROUP` case, and a successful start that must be delivered unchanged.
`test_owned_group_start_failure.py` adds the case a single-pid teardown would
also pass: a descendant left in the owned group must die too, which only a
group signal reaches. `test_streamed_setup_capture_ownership.py` watches the
hand-off at the seam, because a run that dropped the accumulators would still
reap the child and leave no task pending. `test_startup_abandon.py` pins the
reclaim's own obligations against a real child — the reaped process, the
removal of a spill file the capture had already opened, and the release of an
output pipe that a surviving descendant still holds.
`test_startup_abandon_read_failure.py` covers a read that fails during the
discard, which must be reported as `output_discard` rather than dropped in the
gather's results. `test_startup_abandon_task_failure.py` separates a task that
had already failed, which must be reported, from the cancellation the step
itself requested, which must not. `test_startup_abandon_properties.py` states
the orchestration contract over every pattern of step failure: each step gets
its turn, each failure is reported and suppressed, and the caller's own error
survives unchanged. `test_pipeline_process_lifecycle.py` pins the same
guarantee for a pipeline stage.

### Canonical adapter projection, redaction, and locked-store base

`cuprum/adapters/_support.py` keeps the three telemetry adapters from repeating
the same event projection and in-memory collector locking. It owns the
canonical logging/tracing `(key, value)` projection helper for optional
execution fields, the `project` tag helper, the shared unhandled-phase debug
log, and `_LockedStore` with its lock-guarded `reset()`. Each adapter retains
backend-specific key names and value shaping, such as tuple versus list `argv`,
at its call site.

This module was extracted to prevent three-way projection drift and keep each
adapter within its cohesion budget. It is importable only by adapter modules:
do not add backend rendering, logging configuration, event construction, or
general-purpose utilities. Production imports stay adapter-only; contract tests
such as `cuprum/unittests/test_adapter_projection.py` may import
`_event_common_fields` to pin the projection contract. Add an adapter-visible
`ExecEvent` field once to `_event_common_fields`; new in-memory collectors
derive from `_LockedStore` and implement `_clear()` while its lock is held.

`cuprum/unittests/test_adapter_projection.py` pins this contract with
Hypothesis properties and redacted per-phase syrupy snapshots.

[ADR-023](adrs/adr-0023-opt-in-telemetry-redaction.md) defines the scope and
trust boundary for opt-in redaction. `cuprum/redaction.py` owns
`RedactionPolicy`, which normalizes caller-supplied literal and compiled
pattern rules. It gathers matches from the original text, merges overlapping or
adjacent spans, and inserts the configured mask without rescanning it. The
inert default adds no rules and changes no output; it does not infer secrets.

The policy returns an immutable `ExecEvent` copy with selected text fields
redacted. It does not change the raw event, executed argv, child environment,
captured results, or values delivered to other observers. Event adapters apply
the policy immediately before projection: structured logging before message and
record construction, and tracing before attribute and span-event construction.
`logging_hook()` applies it to the argv-derived start message.
`GitHubActionsSink` applies it to every enabled emitted group or annotation
title, including explicit titles, bounded fallback labels, and argv-derived
group titles when `argv_title=True` is set. A group otherwise uses the bounded
run label; an explicit title wins over the argv opt-in. Disabled title outputs
do not invoke redaction; mirrored child output remains unchanged. Custom
observation consumers opt in by wrapping the hook with
`redacting_hook(consumer, policy)` before registering it with `observe()`.

A failure in a configured rule raises `RedactionError`; export code propagates
it and never retries with raw text. This follows the existing observer error
path, so the failure can affect the command call. Metrics adapters do not use
the policy: their labels remain bounded to trusted program/project values and
closed categories.

`cuprum/adapters/_logging_formatter.py` owns JSON serialization of structured
log records, including the `cuprum_*` fields already projected by the logging
adapter. Keep policy application in the adapter projection path; the formatter
renders records and does not establish the redaction boundary. The wider
telemetry architecture and its design rationale are recorded in the
[observability design](cuprum-design.md#7-observability-and-logging).

### Build and test worker controls

`make test` runs pytest serially by default, apart from the `cuprum/unittests`,
`tests/test_ci_*` and `tests/behaviour` batches, which `PYTEST_PURE_WORKERS`
runs under xdist (`0` makes them serial). The three `cuprum/unittests` modules
in `PYTEST_BUILDING_UNIT_TARGETS` are excluded from that: they build when the
Rust toolchain is present, they race on a shared maturin staging path when two
run at once, so they run in one serial session and every other session
deselects them. Set `PYTEST_WORKERS` to a positive worker count to enable xdist
for every other batch explicitly. The grouped branch, which runs the modules in
`PYTEST_GROUPED_TARGETS`, always passes `--dist loadgroup`: those modules share
session-scoped distribution builds and carry an `xdist_group` marker, so a
positive worker count keeps every consumer of one shared build on a single
worker instead of repeating the build once per worker. Set `CARGO_BUILD_JOBS=N`
to bound Cargo's build parallelism; `make` passes it through unchanged, and
Cargo uses every core when it is unset. Set `TEST_JOBS=N` for the test-thread
count, which nextest takes as `--test-threads` and the `cargo test` fallback
takes after `--`. `BUILD_JOBS=-jN` is appended verbatim to the Rust test
commands and no longer sets `CARGO_BUILD_JOBS` or `RAYON_NUM_THREADS`.

`PYTEST_EXTRA_DESELECT` (empty by default) is appended to the grouped pytest
command. The hosted `typecheck-test` matrix sets it to
`--deselect=cuprum/unittests/test_pipeline.py`, because that module aborts the
interpreter when the native extension is installed (issue #124); the `coverage`
job runs it without an extension.

Before `make develop`, the matrix runs
`rustup toolchain install --profile minimal` inside `rust/`. The
`rust/rust-toolchain.toml` file names `rust-analyzer`, which the setup action
does not install, and several xdist workers would otherwise each ask rustup for
it at once and corrupt one another's install. The hosted legs also install the
pinned `mold` and dev-fast toolchain through `.github/actions/setup-dev-fast`
before `make develop`.

## Tracing adapter span lifecycle

`cuprum/adapters/tracing_adapter.py` provides `TracingHook`, an observe hook
that turns the `ExecEvent` stream into OpenTelemetry-style spans. It depends
only on the `Tracer` and `Span` protocols from
`cuprum.adapters.tracing_protocols`, so any backend that implements them can be
plugged in. `tracing_adapter` re-exports `Span` and `Tracer` as its public
integration boundary. The legacy `cuprum.adapters._tracing_protocols` module is
a compatibility re-export only and does not define a second protocol contract.
`cuprum/adapters/tracing_memory.py` supplies `InMemoryTracer` and
`InMemorySpan`, the reference doubles used by tests and examples:
`InMemoryTracer` collects spans in memory and protects its span store through
the shared `_LockedStore` lock (its mutators, and `reset()`, run under that
lock), while `InMemorySpan` is a plain mutable record that provides no
synchronization of its own.

**Phase dispatch.** `TracingHook.__call__` matches every `ExecEvent.phase` in a
single `match`, and each phase falls into exactly five categories: span
lifecycle (`start` opens a span, `exit` records child details, and `settled`
closes the span), span event (`stdout`, `stderr`, `stdin_error`, `stdio_error`,
`timeout`, `teardown_error`, `capture_eof_grace_expired`, and `group_teardown`
record a `cuprum.<phase>` event on the already-open span), fail-fast
(`pipeline_fail_fast` is routed to `_record_fail_fast`, which attributes the
decision to the failing stage's span), deliberately ignored (`plan` and `stdin`
carry no tracing semantics), or unhandled (the `case _` logs via
`_log_unhandled_phase` instead of failing silently or raising). A new phase
should be slotted into this policy rather than given an ad-hoc side path.

**State model.** `TracingHook` keeps `_active_spans`, a dictionary keyed by
`ExecEvent.exec_id` (the per-execution correlation token), guarded by an
internal `threading.Lock`:

- **start** builds the span outside the lock, then, under the lock, swaps the
  mapping atomically — capturing any span already registered for that `exec_id`
  (a duplicated or reused token) and installing the replacement in one critical
  section. The detached stale span is then marked failed and ended *outside*
  the lock, so an arbitrary `Span` that blocks on I/O in `set_status()`/`end()`
  cannot stall other executions' handlers; each replaced span is still ended
  exactly once because it is already unreachable via the map.
- **output and ancillary stream phases:** `stdout`, `stderr`, `stdin_error`,
  `stdio_error`, `timeout`, `teardown_error`, `capture_eof_grace_expired`, and
  `group_teardown` all route through the single `_record_span_event` helper: it
  looks up the span for the event's `exec_id` under the lock, then, outside the
  lock, copies whichever of the `line`, `operation`, `error_type`, `note`,
  `timeout_s`, `timeout_mode`, `eof_grace_s`, `pending_readers`, and
  `error_category` fields are set on the event onto a `cuprum.<phase>` span
  event (for example `cuprum.stdout`, `cuprum.timeout`, or
  `cuprum.teardown_error`). The grace-expiry event carries only `eof_grace_s`
  and `pending_readers` in addition to the common correlation fields.
  `error_category` is the one field whose value is an enum member rather than a
  plain string, so a backend receives its value rather than the member's
  `repr`; it is what lets a `stdio_error` distinguish two boundaries that raise
  the same exception class. New event-recording phases should extend this
  shared field set rather than add a bespoke per-phase method. The helper never
  sets the span status or ends the span — only `settled` does that — so
  `stdin_error` (the child process may legitimately ignore its stdin),
  `stdio_error`, `timeout`, `teardown_error`, and `capture_eof_grace_expired`
  are all recorded as diagnostics without failing or closing the execution span.
  `stdout`/`stderr` recording is gated by the hook's `record_output` flag;
  ancillary diagnostics are recorded unconditionally, so a stdin-write failure,
  a timeout, a teardown failure, or an EOF-grace expiry stays diagnosable even
  when line-by-line output recording is switched off. The grace-expiry event
  carries no captured stdout or stderr payload. Ancillary diagnostics leave the
  span open until terminal settlement.
- **exit** looks up the span for the event's `exec_id` and records known child
  exit attributes while leaving the span open.
- **settled** removes (pops) the span for the event's `exec_id` under the lock,
  then records `terminal_outcome`, sets status, and ends the span. Status is
  successful only for `exit_zero`; all other bounded outcomes are failures.
  Settlement dispatch attempts every hook even if an earlier hook raises, so a
  failing telemetry adapter cannot prevent this cleanup.

Keying on `exec_id` rather than PID is what stops a recycled PID, or delayed
output/exit from an earlier execution, from attaching to a later execution's
span. `pid` is retained only as the `cuprum.pid` span attribute for
observability.

`_active_spans` has no eviction policy: a live execution must not be ended
merely because other commands ran. Each planned observation emits one `settled`
event, and terminal dispatch attempts every hook even after a synchronous hook
failure, so `TracingHook` receives the cleanup event and removes its entry. The
stateful tracing test checks that the registry drains under interleaved event
sequences.

**Legacy or manual events.** An event whose `exec_id` is `None` (a legacy or
hand-constructed event) cannot be correlated, so it is ignored rather than
guessed from PID: a `start` without an `exec_id` creates no span, and `stdout`/
`stderr`/`stdin_error`/`stdio_error`/`timeout`/`teardown_error`/
`capture_eof_grace_expired`/`pipeline_fail_fast`/`exit` without one are
dropped. Every event Cuprum itself emits carries an `exec_id`, so this only
affects hand-built event streams.

## Rust-pump executor-hop span boundary

[ADR-010](adrs/adr-0010-rust-pump-hop-span.md) defines the separate, opt-in
tracing surface for Rust-pump executor hops. Keep it separate from the
`PumpEvent` channel: pump events describe routing and cleanup observations,
while hop spans cover the lifetime of one scheduled native transfer.

The implementation is split by responsibility:

- `cuprum/pump_span_events.py` owns the stable span name, bounded attribute
  names, and the closed `PumpHopOutcome` vocabulary.
- `cuprum/pump_span_observation.py` owns the context-local tracer registry,
  registration handles, observer-failure policy, and opening or closing the
  spans held by one hop.
- `cuprum/_pipeline_streams.py` owns Rust-pump dispatch. It opens spans only
  after the fast path accepts the hop and attaches the carrier to the native
  executor future.
- `cuprum/_pipeline_rust_pump_completion.py` owns the completion callback. It
  determines the terminal outcome, closes the hop spans, restores asyncio
  stream state, and signals that cleanup is complete.
- `cuprum/_pipeline_stream_cleanup_observation.py` owns the cancellation drain
  that waits for native worker settlement and emits the existing cleanup
  observations.

The completion callback is the lifetime boundary: it must settle the native
worker before restoration is reported complete, and the cancellation drain must
remain covered by the hop span. Do not pass trace context through the PyO3
boundary; the Rust-internal span remains parentless. Keep hop attributes
bounded and avoid adding command payloads, descriptor values, exception text,
or identifiers to this surface.

## Canonical `_TokenRegistration` handle base

All `ContextVar`-backed scope-registration handles — `AllowRegistration`,
`HookRegistration`, and `EnvRegistration` in `cuprum/context/registration.py` —
derive from one canonical `_TokenRegistration` base. The base owns the `_token`
attribute and the `_install(new_ctx)` step that sets the derived context and
captures the restoration token, and implements `_release()`. Subclasses
implement only the context-derivation step in `__init__`. The consolidated
"Token-based Restoration" docstring lives on the base.

The idempotent `detach()` and the context-manager protocol are one layer
further up, in `_ScopeRegistration` (`cuprum/_scope_registration.py`), which
every registration handle in the package shares — the context registrations
here, the logging hook registrations, and the observation registrations. That
module also owns `_without_identity`, the identity-match, end-first scan used
by handles that remove their own entry from a hook tuple rather than restoring
a token, and `_TupleRegistration`, the base that appends a hook to a
`ContextVar`-backed tuple on behalf of both
`_TokenTupleRegistration`/`_IdentityTupleRegistration`. The two subclasses
differ only in how the tuple is put back — the former resets a captured token,
the latter removes its own entry — so the append lives once in the base and
each subclass implements `_release()`. A handle that detaches out of order must
use the identity form: token restoration would resurrect a hook someone already
removed. Detach runs exactly once per handle, and a `_release` that raises
leaves the handle retryable rather than marking it detached.

Re-use policy: any new scope-registration handle must derive from
`_ScopeRegistration` (directly or through `_TupleRegistration` and one of its
two subclasses) and confine itself to deriving the new context or naming its
hook variable; the restoration protocol is subtle (`ContextVar` token
discipline), so a divergent copy is a latent correctness hazard. Note that
`LoggingHookRegistration` (`cuprum/logging_hooks.py`) is a *pair* handle: it
composes two `HookRegistration` instances and detaches them in reverse order;
it deliberately carries no token of its own.

`cuprum/unittests/test_token_registration_stateful.py` verifies the token
discipline with a Hypothesis `RuleBasedStateMachine` driving randomized
register/detach sequences across all token-backed handle types (nesting,
context-manager exit, LIFO detach, double-detach), plus an example test pinning
the documented non-LIFO hazard. The identity half has its own stateful
companion, `cuprum/unittests/test_identity_registration_stateful.py`, whose
fixture hooks are deliberately equal-but-distinct. That is what makes the
discipline observable: a test registering distinct bound methods cannot tell an
identity match from an equality match, because both agree on its outcome. Its
generated sequences are compared element-wise by identity, and one example test
pins the other half — that the end-first scan drops the *newest* of two equal
entries, a direction that becomes observable only when a distinct hook sits
between them.

## Canonical stage-observation inputs

The observation tag schema is a wire contract for observability, so the
env-overlay resolution and base tag construction shared by the single-command
and pipeline paths live in exactly one place, `cuprum/_observability.py`:

- `_resolve_env_overlay(extra, env_mode)` layers the per-call overlay
  (typically `ExecutionContext.env`) over the scoped overlay from the active
  `CuprumContext`, delegating to `_resolve_env_policy`, and returns the
  immutable merge result together with its effective `EnvMode`. It stays
  overlay-only — `os.environ` is rendered separately at spawn time by
  `render_env`, not here.
- `_base_stage_tags(cmd, capture=…, echo=…)` builds the shared tag schema
  (`project`, `capture`, `echo`). The pipeline observation builder grafts on
  only its stage-specific keys (`pipeline_stage_index`, `pipeline_stages`);
  per-call tags are merged over the base via `_merge_tags`.

Re-use policy: `_pipeline_observation.py` owns the shared pipeline setup
boundary, including `_build_pipeline_observations`,
`_build_spawn_observations`, and `_emit_plan_events_and_run_before_hooks`;
`_pipeline_internals.py` retains compatibility re-exports and runtime
coordination. The three call sites — `_prepare_execution_observation`
(`cuprum/_command_internals.py`), the pipeline builder, and spawn observation
setup — must route through the shared tag helpers. A new shared tag is added
once, in `_base_stage_tags`, or it will silently diverge between the
single-command and pipeline telemetry.

`_StageObservation.emit_terminal()` is the take-once finalizer for a planned
stage: attempts before `plan` are ignored, terminal ownership is marked before
observer dispatch, and the first terminal category wins. Pipeline success
settlements are emitted after after-hooks complete; when an after-hook raises,
each planned stage settles as `error` while retaining any known child PID and
exit code.

Command finalization is split at the hand-off to `_execute_with_hooks`.
`_finalize_prepared_command_failure` owns a prepared command that fails before
that hand-off: it closes the sink, best-effort settles an emitted plan, and
drains tasks scheduled by plan or before-hooks. After hand-off, after
`_execute_with_hooks` completes after-hooks, `_finalize_command_run_success`
closes the sink, emits the result's terminal outcome, and drains successful
observers; `_finalize_command_run_failure` closes the sink, best-effort emits
the outcome derived from the primary error, and drains observers without losing
that error.

The pipeline helpers split the corresponding paths in `_pipeline_internals.py`.
`_finalize_pipeline_execution` settles successful results after after-hooks; if
an after-hook fails, it closes the sink and attempts `error` settlement for
every planned stage. On execution failure, `_finalize_pipeline_run_failure`
cancels stream tasks, settles stages after process cleanup, then drains
observer tasks. `_finalize_pipeline_timeout` reports timeout and exit details
before settlement, while `_finalize_pipeline_stage_result_failure` settles
after result assembly has failed. These paths close the sink before
observer-task draining and retain the known child details only.

Finalizer drains use `_shielded_cleanup`, which keeps waiting for the owned
cleanup task through repeated caller cancellation before re-raising
cancellation. `_drain_tasks_during_cleanup` groups an observer-task failure
with the active execution error in a `BaseExceptionGroup`.
`_safe_emit_terminal()` in `_timeout_reporting.py` suppresses ordinary
`Exception` and `asyncio.CancelledError` during best-effort dispatch so they
cannot replace an existing timeout or cleanup error; it does not suppress every
`BaseException`.

`cuprum/unittests/test_stage_observation_builder.py` pins the contract with
Hypothesis properties (overlay resolution matches `merge_env_overlays`
semantics and stays immutable; both paths agree on the shared tag keys), a
check that only a `REPLACE` policy publishes the reserved `env_mode` tag, and a
syrupy snapshot of representative single-command and pipeline tag dictionaries.

## Context allowlist internals

`CuprumContext` stores an `allowlist` plus the internal
`_allowlist_is_restricted` marker. The marker distinguishes the permissive
default context from a context that has deliberately narrowed to an empty
allowlist. It defaults to `False` on the default context and becomes `True` for
explicit narrowing, when `ScopeConfig.allowlist` is provided, or when
`with_allowlist()` receives a non-empty replacement. Direct allowlist
replacement also preserves restriction when the previous context already had an
explicit policy. Replacing that allowlist with `frozenset()` therefore cannot
widen the context back to the permissive default by accident.

`check_allowed()` therefore has two empty-allowlist modes. Empty and
unrestricted means *no policy has been established yet*, so every program is
permitted for the adoption-friendly default. Empty and restricted means a
policy has been established and then narrowed to no programs, so every program
is denied. Keeping that bit separate from the set contents prevents permission
broadening regressions where `frozenset()` could otherwise mean both "allow
everything" and "deny everything".

`narrow()` handles allowlists in three cases:

- An empty unrestricted parent uses the provided allowlist directly, creating
  the first explicit base scope.
- An empty restricted parent stays empty, preserving the deny-all result of
  earlier narrowing.
- A non-empty parent intersects its allowlist with the provided allowlist, so
  nested scopes can remove programs but cannot add new ones.

`with_allowlist()` is the direct replacement path. It preserves restriction
when the current context already has an explicit policy, even if the
replacement allowlist is empty, and a non-empty replacement establishes an
explicit policy by setting restriction. So direct replacement cannot turn a
deny-all context into the permissive default.

The allowlist, hook, timeout, and environment-policy rules are split into pure
helpers in `cuprum/context/_policy.py` so the invariants can be tested directly:

- `_narrow_allowlist(parent, config, parent_is_restricted=...)` returns the
  narrowed allowlist for the three parent/config cases without mutating either
  input.
- `_is_narrowed_allowlist_restricted(config, parent_is_restricted=...)`
  returns whether the child context should enforce allowlist policy after
  narrowing.
- `_merge_hooks(parent, config, *, scoped_first)` merges parent and scoped
  hooks under one generic ordering contract. With `scoped_first=False` it
  returns `parent + config`, preserving FIFO ordering for before hooks and
  observe hooks. With `scoped_first=True` it returns `config + parent`,
  preserving LIFO teardown ordering for after hooks.
- `_validate_timeout(timeout, class_name)` coerces non-negative timeout values
  to `float`, preserves `None`, and rejects negative values as well as
  non-finite values (NaN and positive or negative infinity).
- `_resolve_narrowed_timeout(parent, config)` inherits the parent timeout when
  the scoped config is silent and otherwise uses the scoped value.
- `_resolve_env_policy(parent_overlay, parent_mode, child_overlay, child_mode)`
  composes two environment policies without rendering them. A `REPLACE` child
  discards the parent overlay and selects `REPLACE`; an `OVERLAY` or `INHERIT`
  child keeps the parent's effective mode and merges its values over the parent
  overlay, so the two are indistinguishable in every mode combination. It
  rejects non-`EnvMode` arguments with `TypeError`, and `UNSET` markers survive
  composition until render time.

Core context tests live in `cuprum/unittests/test_context.py`. Context policy
property tests live in `cuprum/unittests/test_context_narrowing.py` and
`cuprum/unittests/test_context_timeouts.py`; they exercise both ordering modes
of `_merge_hooks` (parent-first FIFO and scoped-first LIFO) through the generic
helper rather than per-hook variants. Run them directly with:

```bash
uv run pytest -q cuprum/unittests/test_context_narrowing.py \
    cuprum/unittests/test_context_timeouts.py
```

Those property modules mark pure-helper properties for optional CrossHair
execution. The `crosshair` Hypothesis profile is registered in
`cuprum/unittests/conftest.py`; using it requires the `hypothesis-crosshair`
package from the dev dependency group.

### Extracted module boundaries

Several implementation modules were split out of larger files to keep each seam
small and single-purpose. `cuprum/context/_policy.py` is described above; the
subprocess module boundaries (among them `cuprum/_subprocess_execution.py`,
`cuprum/_subprocess_spawn.py`, `cuprum/_subprocess_deadline.py`,
`cuprum/_subprocess_stdin.py`, `cuprum/_subprocess_timeout.py`, and
`cuprum/_subprocess_wait.py`) and concurrent execution are covered in
[Cuprum design](cuprum-design.md) §8.1.5 (with
[ADR-007](adrs/adr-0007-subprocess-execution-module-boundaries.md)) and §8.3.1
respectively, and are not repeated here.

Runtime (`cuprum/`):

- `cuprum/_catalogue_helpers.py` — pure program coercion and project-name
  derivation helpers used by `cuprum/catalogue.py`.
- `cuprum/_catalogue_defaults.py` — immutable built-in project and program
  metadata consumed by `cuprum/catalogue.py`.

These private modules feed `cuprum/catalogue.py`, which assembles and validates
the public catalogue APIs. Callers should use those public APIs rather than
importing the private modules directly.

- `cuprum/_pipeline_wait_records.py` — typed completion-report payloads.
  `_CompletionLogFields` carries shared completion fields; `_CompletionReport`
  carries an action, message, and optional record fields; and
  `_PipelineWaitReporter` is the optional adapter port for the three canonical
  direct pipeline-wait WARNING records. That direct-record contract is distinct
  from the typed `pipeline_fail_fast` `ExecEvent` contract.
- `cuprum/_concurrent_config.py` — the `ConcurrentConfig`/`ConcurrentResult`
  dataclasses and their validation; an implementation detail of
  `cuprum.concurrent`.
- `cuprum/_pipeline_collect.py` — drives a spawned pipeline to completion and
  collects its output; also hosts the `cuprum.sh` lazy-import shim. Its
  `_PipelineInvariantError` reports a missing lazy import or a `TimeoutError`
  reached without a configured timeout. It derives from the shared
  `_ExecutionInvariantError` and `RuntimeError`, and the timeout path chains
  the originating exception.
- `cuprum/_pipeline_stream_results.py` — pipe-result triage for pipeline
  stages.
- `cuprum/_streams_pump.py` — the stream pump loop with backpressure.
  `_log_suppressed_stream_close_error(event, operation, exc)` takes the event
  separately so its log record says which direction failed: the reader release
  reports `stream_reader_release_suppressed`, while writer teardown reports
  `stream_writer_close_suppressed`. The settle and reader-release machinery is
  re-exported here from `cuprum/_streams_pump_settle.py` and
  `cuprum/_streams_pump_release.py` so importers are unchanged.
- `cuprum/_streams_pump_settle.py` — the bounded post-close drain and settle
  policy, split from the transport release to keep `_streams_pump` within the
  module-size cap. `_settle_downstream_close` requires an explicit `timeout_s`
  and runs one bounded drain, returning `DOWNSTREAM_CLOSED` or
  `POST_CLOSE_DRAIN_TIMEOUT`; on the timeout, and on cancellation that
  interrupts the bounded window before re-raising, it delegates to
  `_release_stream_reader_transport`. Both pumps settle through it — the
  pure-Python pump directly, the native pump through `_pump_stream_dispatch`
  after its worker settles — so the window's length, its outcome, and the
  release cannot drift between backends. `_streams_pump.py` owns the default
  window length and re-exports the helpers for existing importers.
- `cuprum/_streams_pump_release.py` — the best-effort upstream reader
  transport release and its terminal log records.
  `_release_stream_reader_transport` takes the discarded-byte count and timeout
  explicitly; `_attempt_reader_close` emits the bounded records. Its records
  stay on the `cuprum._streams_pump` logger.

  The release is diagnosable at the default log level, because a forced close
  is the cause of a pipeline failure an operator would otherwise see only as a
  broken-pipe stage. All three terminal records are `WARNING` with bounded
  fields — no payload, path, or descriptor number — carrying
  `cuprum_operation="close"`, `cuprum_timeout_s`, and `cuprum_discarded_bytes`:

  | Event                              | Meaning                                                             |
  | ---------------------------------- | ------------------------------------------------------------------- |
  | `stream_reader_released`           | The transport was closed; the producer meets a broken pipe.         |
  | `stream_reader_release_skipped`    | No transport, or one already closing: nothing was released.         |
  | `stream_reader_release_suppressed` | `close()` raised; logged with `reason=close_failed` and suppressed. |

  *Table: terminal records emitted by the bounded post-close reader release.*

  A native hop runs the window through `_settle_native_hop`, which measures it
  as a `native_hop_settle` stream operation so an `observe_stream_operation`
  hook sees the same completion the pure-Python pump reports.
- `cuprum/_stream_transport.py` — the transport a stream object answers to,
  consulting `StreamWriter.transport` and `StreamReader._transport`. It is a
  leaf importing nothing from `cuprum`, shared by the pump's reader release,
  the raw-descriptor hand-off, and the abandoned-startup reclaim, so a caller
  that needs only the lookup does not reach into another module's seams.
- `cuprum/adapters/tracing_protocols.py` — the canonical PEP 544 `Span`/
  `Tracer` protocols. `tracing_adapter` re-exports both;
  `_tracing_protocols.py` remains a compatibility re-export only.
- `cuprum/_enum_parse.py` — `parse_enum_member` coerces a policy given as
  either its enum member or its string spelling, and rejects an unknown
  spelling with a `ValueError` naming the field and the accepted values. It is
  a leaf importing nothing from `cuprum`, because its two callers sit on
  opposite sides of the package's layering and neither may import the other:
  `cuprum.echo_events._parse_broken_pipe_policy` coerces `BrokenPipePolicy`
  from a module the `cuprum.sh` package itself imports, while
  `cuprum.sh.execution._parse_process_group_policy` coerces the
  `ProcessGroupPolicy` that module defines, so importing the one from the other
  would close a cycle rather than share a helper.

Benchmarks (`benchmarks/`):

Artefact extraction accepts only STORED and DEFLATE members, rejects
archive-level ZIP64 layouts and oversized central directories before
constructing `ZipFile`, and streams DEFLATE through bounded zlib output chunks.
`benchmarks/_archive_preflight.py` returns one `ArchiveLayout` that both gates
parser construction and bounds every member region. Each local header must
agree with its central record on the name, compression method, and descriptor
flag. For a member whose descriptor flag is clear, the local CRC and sizes must
also agree with the central record; a member that sets the flag must carry a
data descriptor whose CRC and sizes repeat the central record. ZIP64 local size
fields are resolved through the local ZIP64 extra field. For streamed file
members, declared sizes and CRCs are validated; directory entries are validated
from their headers, and their payloads are not streamed. Understated,
truncated, encrypted, inconsistent, and corrupt file members are rejected; and
nothing is published until every member has been staged in a directory inside
the output root, which is removed on failure. Extraction ownership moved from
`benchmarks/fetch_main_benchmark_baseline.py` to
`benchmarks/_artefact_archive.py`; the fetcher keeps the
`extract_artefact_archive` import and remains the download-side caller. The
module bullets below record that ownership; the
[repository layout](repository-layout.md) lists the same modules alongside the
rest of the tree.

Cooperating extractions of one output directory are serialized by an exclusive
operating-system lock held from destination resolution through staging, every
publication move, staging cleanup, and every rollback write. On POSIX the lock
is an advisory `flock(LOCK_EX)` on the output directory itself, so it creates
no entry. On Windows it is a blocking exclusive `LockFileEx` byte-range lock on
the persistent file `.cuprum-benchmark-artefact.lock` in the output root;
Windows releases the lock when the owning process exits, and the file is never
deleted so waiters always open the same object. A symbolic link or other
reparse point at that Windows path is rejected rather than followed. The lock
is advisory: it coordinates extractors that use
`benchmarks/_artefact_archive.py`, not arbitrary readers or other writers.
Every platform reserves the lock filename so an archive member cannot claim it,
including through lexical normalization, resolved symlink aliases, and Windows
case, trailing-character, alternate-stream, and short-name aliases.

Publication requires anchored directory operations: `dir_fd`, `O_DIRECTORY`, and
`O_NOFOLLOW`. A platform without them — Windows among them — fails before
creating the output directory, because CPython implements `dir_fd` only on
POSIX. The Windows `LockFileEx` branch in `benchmarks/_artefact_lock.py`
remains the lock's own contract for callers that hold it directly; artefact
extraction itself is POSIX-only. A symlink the caller supplies as the
destination is the caller's choice, so the path is resolved once before any
containment check; a link loop is rejected. From that point the resolved output
root must be symlink-free: the output root is created one component at a time
below a verified parent, so a symlink swapped in before a `mkdir` is rejected
rather than followed. The created root's descriptor is held across lock
acquisition: the lock opens a fresh readable descriptor (`flock` requires one)
and rejects it unless its identity matches the prepared root, so the locked
root is the directory this extraction created rather than one that replaced it
at the path. All existing destinations are preflighted before the first
replacement, and each is checked again immediately before its rename; the
pinned root is revalidated before every member-parent creation, and the
member's parent is rewalked by path and compared with the descriptor about to
receive the rename. Components are created and opened relative to their parent,
symlinked components and non-regular destinations (symlinks, FIFOs, sockets,
devices, and directories) are refused, and the final replacement uses `rename`
with both directory descriptors. Staging cleanup removes only the entries the
extraction created. The output root path is rewalked from the filesystem root
without following links before each replacement. The lexical layout policy
rejects escaping names, duplicate or case-insensitively colliding names,
differing directory spellings, file-versus-directory prefix collisions, members
that claim the reserved lock entry, and components Windows would fold through
trailing dots or spaces, drive qualifiers, or alternate data streams, before
any member is written.

#### Publication transaction

The design decisions and their limits are recorded in
[Cuprum design, benchmark artefact publication](cuprum-design.md#14-benchmark-artefact-publication).
The [repository layout](repository-layout.md) is the authoritative
module-responsibility inventory.

*Normative.* Publication inside that lock is transactional, and the transaction
is layered over the containment above. `benchmarks/_archive_commit.py` runs the
all-target preflight, then backs up every existing destination, then replaces
each one; `benchmarks/_archive_rollback.py` undoes whatever landed when a later
step fails.

- Every staged payload is created exclusively in the private staging payload
  directory under the pinned staging descriptor, which resides on the
  output-root filesystem, flushed and fsynced before it can be published, and
  its ownership signature is recorded there. The publication rename moves that
  inode under the destination's name, so the recorded signature is also the
  destination's signature once published. Staging retains one duplicated file
  descriptor per regular-file payload until publication and cleanup finish, so
  replacement of a staged name cannot release the recorded inode. `max_members`
  bounds this pin count as well as total archive records and defaults to 1024.
  If the process cannot allocate a pin descriptor, staging fails before any
  destination is published. All pin descriptors are closed on success and
  failure, including when incomplete rollback retains the staging directory. A
  destination on a separate mount is not rejected during preflight: the final
  rename crosses filesystems, fails with `EXDEV`, and that error propagates from
  `Publisher.replace` without a fallback. Each destination is replaced
  atomically on its own; the output set is not atomic as a whole, so a reader
  that does not take the extraction lock can observe the new first file and the
  old second file while a publication is in progress. A failure during
  publication attempts to roll back every destination this run replaced;
  rollback is ownership-checked and best-effort, and a destination whose
  ownership changed or whose restore fails is reported as unresolved rather
  than claimed restored.
- An existing destination is copied into an independent snapshot beside itself
  through the destination parent's verified descriptor, so a directory replaced
  after preflight cannot redirect the snapshot. Snapshot allocation excludes
  every planned destination in that directory. Preparation checks the original
  file's identity, metadata, and byte length, streams exactly that many bytes
  in chunks of at most 64 KiB, probes for trailing bytes, and compares the
  opened source's identity, size, mtime, mode, and ctime before and after the
  copy. The copy is not point-in-time atomic: a writer that changes bytes
  during the copy while preserving every checked field can still produce a
  mixed snapshot. The leaf type is rechecked immediately before each snapshot,
  and snapshot reads use non-blocking, no-follow opens that require a regular
  file, because the preflight and the backup are separate system calls and
  reading a FIFO swapped in between would block.
- Snapshot storage is bounded by the extraction's `ArchiveLimits`: each
  snapshot's logical size is charged against `max_member_bytes` and the running
  total against `max_total_bytes` before the snapshot is created. At the
  default ceilings (64 MiB per member and 256 MiB aggregate), backups can add
  at most 256 MiB of logical bytes plus one restore temporary of up to 64 MiB,
  on top of staged payloads. Limits bound logical bytes per attempt and do not
  bound filesystem overhead or leftovers from earlier attempts. An oversized
  pre-existing destination aborts preparation before any destination is
  replaced. This extra copy I/O and disk use is the trade-off for snapshots
  that are independent of the destination inode: unlike a hard link, a writer
  holding a descriptor opened before publication cannot mutate the saved bytes
  after the snapshot completes, and its later in-place writes reach only the
  replaced destination inode.
- `backup/manifest.json` is written once every backup exists, before the first
  rename, through a descriptor pinned to the staging directory. It maps each
  backup to its output-relative destination and lives in the staging directory,
  which is retained for diagnostic inspection if rollback is incomplete.
- Ownership is decided from an inode, size, modification-time, and
  permission-mode signature. Rollback refuses to overwrite a foreign writer, a
  detected mode change, or a symlink, and reports the destination as unresolved
  instead. The check is best-effort because inspection and replacement are
  separate filesystem operations. The signature has a stated limit: a writer
  that rewrites the file in place while preserving its inode, size,
  modification time, and mode cannot be distinguished from the published file,
  so rollback may still treat that file as owned. Change time is not included
  because a rename updates it. A replaced destination's recorded permission
  mode is applied to the staged inode before the final destination check. That
  check detects a mode change that happened earlier, but a permission change
  between the check and rename cannot be preserved because the staged inode
  already carries the recorded mode.
- On success every backup that can be removed is removed, except one that is
  itself a published destination, which is left alone; backup removal is
  best-effort, so a backup whose removal fails is reported and retained. On
  failure each destination this run replaced is restored from its backup or
  removed when it had none, subject to the ownership checks above; a
  destination whose ownership changed or whose restore fails is left unresolved
  and reported, with staging retained. The directories the run actually created
  are removed only while their identity is unchanged. Staging cleanup removes
  only recorded staging entries relative to the pinned staging descriptor; it
  does not infer ownership from a matching pathname alone.
- Backups, the manifests, replacements, and rollback changes are flushed and
  their directories synced by the finalization policy in
  `benchmarks/_archive_durability.py`. It delegates settled-backup removal to
  `benchmarks/_archive_disposal.py`. This is the strongest durability the
  platform file API offers: directory syncing is skipped on Windows, and macOS
  `fsync` does not flush the drive cache, so it is not an absolute power-loss
  guarantee. Each completed snapshot records its byte length, SHA-256 digest,
  mode, atime, and mtime in transaction state. Restore copies the snapshot into
  the restore temporary while hashing the exact bytes written, then requires
  the copied length and digest to match the recorded evidence, the snapshot
  entry's signature and metadata to be unchanged, and the source to be
  unchanged across the copy before installing the temporary. The restored
  temporary receives the snapshot's recorded mode, access time, and
  modification time rather than whatever metadata the retained snapshot holds
  at restore time, so a later read of the snapshot cannot change the restored
  timestamp. A snapshot that is missing, unreadable, not a regular file, or
  mismatched is never installed: the destination is left untouched and recorded
  as both failed and unknown so it appears in `RollbackIncompleteError` and the
  unresolved manifest, while other owned destinations still roll back and the
  restore temporary is removed. A restored destination keeps its backup until
  the restore's directory sync succeeds, so an incomplete restore still has a
  separate recovery copy. Retained manifests remain diagnostic records for
  manual inspection; Cuprum provides no recovery command that consumes them.

The [repository layout](repository-layout.md) is the module-responsibility
inventory. Transaction APIs follow the staging and publication sequence.
`StagingContents` and `StagingContext` carry the validated archive, layout,
bounds, and pinned staging state into `stage_contents`. After each file has
been staged, `record_staged_signatures` records the writer identity and
signature. `Publisher.preflight(outputs)` checks every target before the first
replacement, then `Publisher.replace(output)` runs once for each output. The
former `publish_staged_outputs` API is no longer available. Generated staging,
backup, and restore-temporary names must be single path components. Empty, dot,
dot-dot, and slash-containing values are rejected.

The commit phase supplies `Publisher.before_install` with
`record_install_intent`. It records the verified parent and staged signature
immediately before the rename. If the rename succeeds and the caller is
interrupted before it regains control, rollback can still identify the output.
The publisher reads the expected signatures without changing them. Restore
checks ownership first and records any loss in the rollback state separately.

No-follow leaf operations are grouped in `benchmarks/_archive_leaf.py`.
`open_payload_file`, `leaf_mode`, `require_regular_leaf`, and `open_regular_at`
were moved from `benchmarks/_archive_fs.py`. `create_directory_entry` now
returns whether it created the entry. During a directory walk, `ChainCreated`
and its `on_created` callback report each new component and its observed
identity so cleanup can avoid claiming an unverified entry. Exclusive file
creation and `apply_source_metadata` are shared by backup creation and restore
temporaries. Backup creation captures identity from the file or link created by
this attempt. Before linking, it opens and verifies the original, keeping that
descriptor open until the backup entry is validated. Substituting both names
cannot transfer ownership to the substitute inode. If closing the buffered copy
sink fails while another error is active, the close failure is attached to that
error.

`ManifestTarget` pins the output-root descriptor for `write_backup_manifest` and
`write_unresolved_manifest`. The read-only `existing_backups` API is
implemented in `benchmarks/_archive_backup_inspection.py`. It requires the
pinned `ManifestTarget`, recorded backup signatures, and parent identities.
Each outcome identifies a present, missing, or uninspectable backup and carries
the original inspection exception when one occurred. Recovery records each
error before requesting the next outcome. If a later inspection is interrupted,
earlier errors remain in the report and all remaining backups are
conservatively unknown. A present backup without a recorded signature is
uninspectable. The parent identity must be verified before a missing basename
can be treated as absent.

Ownership helpers such as `_classify_ownership`, `leaf_signature`, and
`_still_owned` are read-only queries used immediately before rollback
mutations. Restore-temporary mutation and cleanup have their own internal
component. The durability component owns finalization policy. Backup disposal,
created-directory removal, and surviving-parent syncing are commands with
separate internal components. Disposal outcomes are recorded as each backup is
visited, so an interruption preserves prior errors. The filesystem adapter
returns refusal causes and notes without logging. The disposal orchestrator
emits the single batch warning for each retained backup. Error-context helpers
preserve the destination and backup paths in incomplete-recovery reports.

Retryable early disposal refusals remain in rollback-owned state until final
cleanup settles them. A successful retry clears the deferred diagnostic. If
cleanup is interrupted, the report retains the refusal for each backup still
tracked, including its original cause and notes. A retry reporting the same
exception does not duplicate it, while distinct failures remain visible.
Cleanup appends failures directly to caller-owned state before parent-identity
bookkeeping, preserving earlier disposal and removal failures if that work is
interrupted.

`recover_publication` orchestrates those restores and removals. When rollback
cannot finish, `persist_incomplete_recovery` writes best-effort diagnostics and
returns a `RollbackIncompleteError` value. The rollback caller raises that
value from the original publication failure. It retains `backup/manifest.json`
and `backup/unresolved.json` when possible. The manifests can be stale or
missing if their writes or syncs fail, and they are diagnostic records rather
than inputs to a recovery command. Directory sync reopens and checks identities
below the pinned root and is a no-op on Windows. Restore temporaries are
verified before installation. Created directories are removed only while their
identity is unchanged and they are empty. Independent removal and sync failures
are accumulated and reported with retained staging. If a later directory sync
is interrupted, earlier sync failures are attached as notes and the same
interruption propagates.

The transaction's generated properties live in
`cuprum/unittests/test_fetch_main_benchmark_publication_properties.py` and
`cuprum/unittests/test_fetch_main_benchmark_publication_transaction_properties.py`;
they cover ownership classification, backup inspection outcomes,
single-component validation, and commit/rollback invariants under generated
failure points. The snapshot-specific regressions live in
`cuprum/unittests/test_fetch_main_benchmark_snapshot_backups.py`, covering
writes through a pre-publication descriptor, corrupted and missing snapshots,
and snapshot storage limits.

Leading-underscore helpers may be shared among modules inside this one archive
component when their owner module and command/query boundary are respected.
They are unsupported outside the component. Tests patch the module that owns
the operation instead of relying on cross-module aliases as public seams. The
canonical `TokenFactory` type is defined once in the naming component and
imported by its consumers.

Content validation finishes before publication starts. A publication error can
still leave earlier files replaced; the transaction attempts to restore them
under the ownership checks described above, and reports any destination it
could not settle as unresolved while retaining staging. Staging cleanup is
attempted after staging or publication failures, with cleanup errors attached
to the original failure. Incomplete rollback retains staging for diagnostic
inspection. After successful publication, staging cleanup can raise `OSError`
while the new outputs remain installed, without rolling publication back.
Backup removal is best-effort, so a retained backup may remain on disk.
Directory descriptors prevent symlink redirection, but they cannot prevent a
verified directory from being moved after the last check or a file from being
replaced after publication.

#### Concurrency guarantee

*Normative.* Publication is contained against a non-cooperating writer that
replaces a path component with a symlink, substitutes a destination, or plants
a special file, **as observed by the recheck that runs before each rename**.

*Limit.* Each recheck and the operation it guards are separate system calls, so
a writer acting in the interval after the last recheck can still land a member
in a directory that has moved, or replace a leaf between the leaf check and the
rename. Closing that interval needs a containment primitive the filesystem does
not offer; the guarantee is therefore stated over changes the recheck can
observe.

*Excluded.* A writer that already has write access inside the private staging
directory is outside the guarantee: POSIX cannot atomically create-and-open a
directory, so a writer could race creation and the extractor's first `open`.

#### Cleanup guarantee

*Normative.* Cleanup removes only the entries this extraction created. A
directory whose ownership cannot be established is left in place; an unlink
failure after successful publication propagates rather than reporting success;
on the failure path a cleanup error is attached as a note to the primary error.

*Limit.* The identity comparison and the removal are separate calls, so cleanup
does not guarantee the entry is still the same directory when it is removed; a
writer that swaps in an empty directory between them can have that directory
removed. Payload basenames are unlinked by name, so the unlink can remove
whatever now carries the basename. Cleanup is best effort and staged files can
remain after a cleanup that could not complete.

#### Archive extraction contracts

The [repository layout](repository-layout.md) records module ownership and path
responsibilities for these components. Directory records are validated, not
just header-checked: a directory record's payload is streamed through the same
size, CRC, and expansion checks as a file payload and charged to the same
budget, but it is discarded rather than written. A corrupt directory record
therefore rejects the archive before any valid sibling is published.

The behavioural contracts that matter when changing extraction are:

- `ArchiveLimits` bounds each member, the whole archive, and the member count;
  `ExpansionBudget` charges those counters while the streaming reader runs.
- Decompression reads at most one 64 KiB output chunk per zlib call and
  validates declared sizes and CRCs against the bytes produced.
- Data descriptors are validated for presence, truncation, signature, and
  agreement with the central record, including the eight-byte ZIP64 form.
- A member's local header must agree with its central record, and a ZIP64 local
  size is resolved through the local extra field.
- `ArchiveLayout` is the single preflight result shared by parser construction
  and member-region bounds. The preflight counts records before `ZipFile`
  allocates them, enforces the member ceiling, and rejects archive-level ZIP64
  layouts.
- A genuine archive-level ZIP64 end record and locator are distinguished from
  locator-shaped central file comments. A verified locator signature inside a
  comment is neutralized before `ZipFile` reads the archive.
- Raw member names are validated before any output I/O: NULs, backslashes,
  absolute paths, parent traversal, Windows-equivalent spellings, duplicate
  names, differing directory spellings, file-versus-directory prefixes, and the
  reserved lock entry are rejected.
- Every descriptor walk uses `O_NOFOLLOW`; payload files are created
  exclusively under generated basenames and recorded only after creation
  succeeds; and cleanup removes only the recorded entries relative to the
  pinned staging descriptor. The [repository layout](repository-layout.md)
  names the modules that perform these operations.
- Staged members are published only after every member validates, through
  verified directory descriptors, after an all-target preflight, and as one
  transaction: destination-local backups are written before the first rename,
  and every destination this run replaced is restored or removed on failure
  under ownership checks; a destination that cannot be verified or restored is
  reported unresolved and its staging retained.
- An incomplete rollback retains the staging directory and its backups rather
  than discarding the only recoverable copy. Its recovery manifests are
  best-effort: the backup manifest can be stale, and `backup/unresolved.json`
  can be absent when its write fails.
- The staging tree is created by `benchmarks/_artefact_staging_create.py` and
  cleaned up by `benchmarks/_artefact_staging.py`. Creation opens each entry
  once, so the descriptor that proves ownership is the descriptor later
  operations use; the lifecycle module owns the normal exit, the retained tree
  after an incomplete rollback, and the descriptor close.
- `extract_artefact_archive` takes a `token_factory` (`TokenFactory`) that
  supplies generated staging, payload, backup, restore-temporary, and manifest
  basenames. The only production default is `secrets.token_hex`, supplied at
  the composition root; tests inject a deterministic source instead of reading
  randomness a second way. The returned value must be a single path component,
  and a member may not claim the staging prefix `.artefact-` under any case
  folding.
- The archive and artefact modules and their responsibilities are recorded in
  the [repository layout](repository-layout.md).
- `benchmarks/_github_http.py` — authenticated GitHub request construction,
  bounded response reads, retries, and cross-origin redirect policy for
  benchmark baseline discovery and downloads. `_load_bounded_response_bytes`
  rejects non-HTTPS URLs before constructing a request, sends the GitHub bearer
  token and API headers, and enforces the caller's byte ceiling while reading
  64 KiB chunks. `_load_json_response` uses a 1 MiB ceiling; `_download_bytes`
  uses a 64 MiB ceiling. Transient `429`, `5xx`, and URL errors are retried
  after 0.5 and 1.0 seconds before the final failure is raised. The
  `_ResponseLabels` value identifies the response kind in size-limit
  diagnostics and carries a wrapper-specific retry description. Reuse this
  helper for benchmark GitHub transfers; keep general-purpose HTTP concerns
  outside this private module.
- `benchmarks/ratchet_ratio_extraction.py` — extracts within-run Rust/Python
  ratio maps and owns validation that baseline and candidate comparison groups
  match. `benchmarks/ratchet_rust_performance.py` consumes that validation
  while orchestrating comparisons; this module owns ratio extraction and its
  comparison-group validation.
- `benchmarks/_tee_profile_worker_backend.py` — backend selection for the tee
  hot-path profiling worker (`_EnvBackendSelector` and its supporting state).

Test helpers:

- `cuprum/unittests/test_maturin_pins.py` — reads and validates the
  synchronized maturin version pins; its narrowly shared exceptions live in
  `cuprum/unittests/_maturin_pin_support.py` (see
  [Maturin pin synchronization and native wheel tests](#maturin-pin-synchronization-and-native-wheel-tests)).

## `rust_consume_stream` integration status

`rust_consume_stream` is implemented, tested, and exported, but production
consumes currently go through the pure-Python `_consume_stream` function until
Phase 2 is complete. Integration is deferred to
[ADR-002: Additional Rust components](adrs/adr-0002-additional-rust-components.md)
(Phase 2). The rationale is to defer consume-side dispatch until the ADR-002
Phase 2 stack is complete, including dispatcher wiring, the Python fallback
path, and parity/property coverage.

## Fail-fast reducer properties

`_build_final_results` in `cuprum/concurrent.py` is the pure reducer that
compacts fail-fast concurrent command results. It drops `None` (cancelled)
entries and remaps failure indices to the compacted result list. The reducer
carries explicit postcondition-style contracts in its docstring:

- `final_results` contains only non-`None` entries (cancelled slots removed).
- `len(final_results)` equals the number of non-`None` entries in `inputs`.
- Every index in `failures` is within `[0, len(final_results))`.
- `failures` is sorted in ascending order.
- Every index in `failures` points at an entry with `ok == False`.
- `failures` contains *all* such indices — no non-ok entry is omitted.
- The relative order of non-`None` inputs is preserved in `final_results`.
- `submission_indices[i]` is the original position of `final_results[i]` in
  `inputs`, so the submission order is recoverable after compaction.

These invariants are verified at two levels:

- **Hypothesis** (`cuprum/unittests/test_build_final_results_property.py`)
  generates up to 50 compact `CommandResult | None` lists and asserts
  `_build_final_results_invariants_hold` over each. Run:

  ```bash
  uv run pytest -q cuprum/unittests/test_build_final_results_property.py
  ```

- **CrossHair** performs bounded symbolic verification over the assertion
  target. Run:

  ```bash
  uv run crosshair check \
    cuprum.unittests.test_build_final_results_property._assert_build_final_results_invariants \
    --analysis_kind asserts
  ```

  CrossHair is a development dependency only. The property module probes it at
  import time and skips symbolic checks only when the probe raises
  `ImportError` or `crosshair.tracers.TraceException`, leaving `check_states`
  unavailable. Every other probe failure propagates. The `CALL_KW` tracer gap
  (tracked in issue `#109`) affects early Python 3.15 betas, not every Python
  3.15 interpreter.

When changing `_build_final_results`, run both verification paths before
committing.

## ConcurrentResult submission mapping

`ConcurrentResult` (in `cuprum/concurrent.py`) exposes the compacted results
alongside a submission-stable mapping so callers can relate any result — or
failure — back to the command they submitted:

- `submission_indices` is a tuple parallel to `results`; each entry is
  the original submission index of the corresponding result. It defaults to the
  identity sequence when omitted (the constructor treats `None` as "omitted"),
  and a supplied sequence whose length differs from `results` raises
  `ValueError`.
- `failure_submission_indices` maps each entry of `failures` through
  `submission_indices`, yielding the original submission positions of the
  failed commands. Unlike `failures` (positions within the possibly compacted
  `results`), it is stable across collect-all and fail-fast modes.

## Environment overlay resolution

The user-facing `env(...)` context manager and the related `ScopeConfig` field
carry an *overlay-only* mapping that is layered on top of the live `os.environ`
at subprocess spawn time, under a policy selected by an `EnvMode` of `INHERIT`,
`OVERLAY`, or `REPLACE` (`OVERLAY` is the default). The implementation sits in
`cuprum/context/env_overlay.py` and is built on these cooperating helpers:

- `merge_env_overlays(parent, child)` (public) returns an immutable
  `MappingProxyType` whose entries are `parent` updated by `child`. Either
  layer may be `None`, in which case the result is whichever layer is set (or
  `None`); empty mappings are treated as "no contribution".
- `render_env(overlay, mode=EnvMode.OVERLAY)` (public) renders a composed
  policy for spawning. `REPLACE` starts from `{}` and every other mode from a
  live `os.environ` copy; in a non-`REPLACE` mode a policy with no entries
  renders to `None` so the caller can pass it straight through to
  `subprocess.Popen` to mean *inherit the parent environment unchanged*, which
  is also the path that avoids the redundant `os.environ` copy. Any `UnsetType`
  value (`UNSET`) removes its key from the rendered mapping, in every mode.
- `_render_env_base(overlay, mode)` (internal) is the only place that calls
  `os.environ.copy()`, and the only place that returns `{}` for `REPLACE`.
- `_coerce_env_overlay(overlay)` (internal) wraps any caller-supplied
  mapping in `MappingProxyType(dict(overlay))` so the stored overlay cannot be
  mutated through the original reference.
- `resolve_env(*layers)` (public) is a thin convenience wrapper over
  `merge_env_overlays` and `render_env`: it merges the layers left-to-right and
  renders the result in the default `OVERLAY` mode. It returns `None` when
  every layer is `None` or empty.

The split between `merge_env_overlays` and `render_env` is deliberate.
`merge_env_overlays` is the overlay-only merge used by observation tagging
(`_StageObservation.env_overlay` and the `ExecEvent.env` field) — it must not
include a snapshot of `os.environ`, otherwise structured event logs would carry
the entire parent process environment on every emission. `render_env` is the
spawn-time render that *does* include `os.environ`, except under `REPLACE`; the
spawn path reaches it through `_merge_env` (`cuprum/_process_lifecycle.py`),
which composes the ambient and per-call policies and their modes via
`_resolve_env_policy` (`cuprum/context/_policy.py`) and is shared by both the
single-command (`cuprum/_subprocess_execution.py`) and pipeline
(`cuprum/_pipeline_spawn.py`) paths. `resolve_env` renders only in the default
`OVERLAY` mode and is not on the spawn path.

The live-view contract from issue #100 is enforced at one place only:
`render_env` reads `os.environ` at call time, not when the overlay is
registered. Any code that touches the spawn path must therefore route through
`render_env` (via `_merge_env`) — never via a captured snapshot of `os.environ`
at registration time.

The `CuprumContext.env_overlay` field is a `MappingProxyType` (or `None`) and
is itself part of the immutable context dataclass.
`scoped(ScopeConfig(env_overlay=...))` and `env(...)` both build a new
`CuprumContext` via `with_env_overlay`, capture the resulting `ContextVar`
token, and reset it on scope exit; nested scopes therefore behave as a stack
and are restricted by the same LIFO detach rule as `AllowRegistration` and
`HookRegistration`.

Property tests for the merge, render, and policy-composition invariants live in
`cuprum/unittests/test_env_context_properties.py`. They use
[Hypothesis](https://hypothesis.readthedocs.io/) to exercise arbitrary layer
counts, payload contents, overlap patterns, and mode pairs, confirming that
`OVERLAY` and `INHERIT` children preserve the parent mode, that a `REPLACE`
child discards the parent overlay, and that the helpers never mutate
caller-supplied mappings.

## Building the native extension

The optional Rust extension needs two tools beyond the Python development
environment:

- **Rust 1.88 or later**, including `cargo`. The crates use `edition = "2024"`,
  which requires Rust 1.85, the pipe constructor needs `std::io::pipe`,
  stabilized in 1.87.0, and `encoding_rs` 0.8.44 declares Rust 1.88. Install
  the toolchain with [rustup](https://rustup.rs/); `rust/rust-toolchain.toml`
  pins the exact version used inside `rust/`.
- **maturin**, the Rust-to-Python build bridge. It is pinned in the `dev`
  dependency group (`maturin==1.15.0`), so `uv sync --group dev` installs it.

Build the extension into the development virtual environment with:

```bash
make develop
```

[Building the extension for tests](#building-the-extension-for-tests) explains
why that target, rather than a bare `maturin develop`, is the supported route.
Confirm the result with:

```bash
uv run python -c "import cuprum; print(cuprum.is_rust_available())"
```

The command prints `True` once the extension is importable.

### Building distributable wheels

The source distribution and the pure Python wheel need no Rust toolchain; both
are built with `uv_build`. Without `--sdist` or `--wheel`, uv builds the sdist
first and then builds the wheel from it, which is how CI proves the sdist is
buildable:

```bash
uv build --out-dir dist
```

The sdist carries the Rust workspace so the extension can be built from it; see
[Native Rust source-distribution contract](#native-rust-source-distribution-contract).

A native wheel is built per platform with maturin:

```bash
maturin build --release --out wheelhouse \
  --manifest-path rust/cuprum-rust/Cargo.toml
```

The declared `uv_build` backend builds the pure-Python artefacts; native wheels
use the pinned Maturin CLI directly. Native-wheel CI sets
`MATURIN_NO_MISSING_BUILD_BACKEND_WARNING=1` on direct builds and forwards it
into the Linux Maturin containers to suppress this intentional backend-split
warning. Keep the setting scoped to native-wheel builds so other Maturin
diagnostics remain visible.

Linux wheels are built inside a manylinux-compatible container, with a matching
compatibility tag and an explicit interpreter. The interpreter only drives the
build: every native wheel targets the CPython 3.12 stable ABI.

```bash
maturin build --release --manylinux 2_28 \
  -i python3.13 --out wheelhouse \
  --manifest-path rust/cuprum-rust/Cargo.toml
```

`.github/workflows/build-wheels.yml` supplies `manylinux 2_28` through the
maturin action and builds one `cp312-abi3` wheel each for Linux x86_64 and
aarch64, macOS x86_64 and arm64, and Windows x86_64. The `abi3-py312` feature on
`pyo3` makes each wheel load on CPython 3.12 and every later version; see
[ADR-016](adrs/adr-0016-stable-abi-native-wheels.md). `verify-wheel-install`
checks the Linux x86_64 wheel on both 3.12 and 3.14. Keep the feature's floor
equal to `requires-python` in `pyproject.toml`.

### Verifying a wheel pair

Check a release candidate's two wheels against each other:

1. Install the pure Python wheel and confirm that `is_rust_available()` returns
   `False`.
2. Force-reinstall the native wheel and confirm that it returns `True`.
3. Compare the name, version, `requires-python`, dependencies, and
   classifiers of the two installations to detect metadata drift.

### Publishing a release

Before pushing a release tag, a repository administrator must complete the
one-time setup in
[Repository and PyPI settings for publishing](#repository-and-pypi-settings-for-publishing):

- create a GitHub environment named `pypi`, restricted to tags matching
  `v*.*.*`;
- set that environment name, `pypi`, in PyPI's Trusted Publisher settings for
  the `cuprum` project.

Without the second step the upload still succeeds, but the tag restriction is
not enforced.

Pushing a `v*.*.*` tag runs `.github/workflows/release.yml`. It builds the
sdist and every wheel through `build-wheels.yml`, attests them, publishes them
to PyPI using Trusted Publishing, so no token is stored in GitHub, and then
publishes a GitHub Release carrying the same files. Runs for one tag share a
concurrency group with `cancel-in-progress: false`: a re-pushed tag queues
behind the running release rather than cancelling it part-way through the
upload, so the queued run starts from a complete state that reconciliation can
safely repeat. See
[ADR-017: Attested, reconciled release pipeline](adrs/adr-0017-release-pipeline.md)
for the decision record behind the job graph below.

The workflow grants nothing at the top level (`permissions: {}`), and each job
declares only the scopes it uses:

Table 1: Release jobs and their token scopes

| Job               | Scopes                                                         | Waits on                                         |
| ----------------- | -------------------------------------------------------------- | ------------------------------------------------ |
| `check-version`   | `contents: read`                                               | nothing                                          |
| `build-wheels`    | `contents: read`                                               | nothing                                          |
| `attest`          | `contents: read`, `id-token: write`, `attestations: write`     | `check-version`, `build-wheels`                  |
| `draft-release`   | `contents: write`, `attestations: read`                        | `check-version`, `attest`                        |
| `publish-pypi`    | `contents: read`, `id-token: write`, in the `pypi` environment | `attest`, `draft-release`                        |
| `publish-release` | `contents: write`, `attestations: read`                        | `check-version`, `draft-release`, `publish-pypi` |

The jobs do the following:

1. `check-version` requires the tag to name the version being released. The
   shared `ensure-cargo-version` action from `leynos/shared-actions` strips the
   leading `v` and compares the rest with `rust/cuprum-rust/Cargo.toml`, and
   the next step compares the same value with `[project].version` in
   `pyproject.toml`. Both comparisons are exact strings, so `v0.2.0-beta1`
   passes against manifests declaring `0.2.0-beta1`, while `v1.2.3` fails
   against `1.2.2`, as does the PEP 440 respelling `v0.2.0b1`. The shared
   pyproject validator lives only inside the `release-to-pypi-uv` action, which
   also builds and publishes and expects the GitHub Release to be published
   first, so this repository repeats its comparison in-line. The job also
   reports whether the version is a pre-release, recognizing a SemVer or PEP
   440 marker (`-beta1`, `b1`, `rc2`, `a3`, and so on) directly after the
   release segment. It runs beside the build so the paid build lane never
   queues behind it, and every job that attests, uploads, or releases waits on
   it.
2. `attest` collects every wheel and requires exactly one sdist, then
   generates a build provenance attestation for all of them with
   `actions/attest-build-provenance`. It hands the files and a run-unique
   Sigstore bundle, `cuprum-<tag>-run<run_id>-<attempt>.sigstore.json`, on as
   the `release-dist` artefact, so every later job ships the attested bytes.
   The bundle name is unique per run, so a later run's bundle never overwrites
   an earlier one's. Verify a downloaded file with the same identity policy as
   the workflow:

   ```bash
   gh attestation verify <file> --repo leynos/cuprum \
     --signer-workflow leynos/cuprum/.github/workflows/release.yml \
     --source-ref refs/tags/v1.2.3 --deny-self-hosted-runners --format json
   ```

   Replace `v1.2.3` with the release tag. When the carryover list is non-empty,
   the automated step requires GitHub CLI `2.102.0` or newer, verifies each
   carried asset after download, and stores successful JSON results beside the
   files in `release-github-state`. An empty carryover list skips the verifier
   version check. The verifier checks the tag ref through `GITHUB_REF`, not the
   run's commit SHA, so a previous attempt for the same release tag can be
   carried over.

   `publish-release` verifies the bytes it fetched from PyPI under a stricter
   identity: those bytes must belong to the commit the tag names now, so the
   verifier also passes `--source-digest` and a pinned predicate type. Check
   one file by hand with:

   ```bash
   gh attestation verify <file> --repo leynos/cuprum \
     --signer-workflow leynos/cuprum/.github/workflows/release.yml \
     --source-ref refs/tags/v1.2.3 --source-digest <commit> \
     --predicate-type https://slsa.dev/provenance/v1 \
     --deny-self-hosted-runners --format json
   ```

   Supply the tag's current commit as `<commit>`. GitHub CLI `2.102.0` or newer
   is required, which fixes
   [GHSA-wjmr-j3rp-mh2g](https://github.com/cli/cli/security/advisories/GHSA-wjmr-j3rp-mh2g)
   and
   [GHSA-4mq3-hpgx-9cx8](https://github.com/cli/cli/security/advisories/GHSA-4mq3-hpgx-9cx8).
   `check-version` runs the gate before any job attests, publishes, or
   releases, so a runner with an old GitHub CLI fails before PyPI holds files;
   `build-wheels` runs alongside rather than behind it, so that job still
   builds if the check fails. Both verifier call sites check the CLI again, and
   `publish-release` does so on every run, not only when a carryover list is
   non-empty.
3. `draft-release` reuses the tag's GitHub Release if one exists, draft or
   published, and otherwise creates a draft with generated notes, marked as a
   pre-release when `check-version` says so. It snapshots the release's current
   assets and downloads same-named files, then verifies repository, workflow,
   tag-ref, and non-self-hosted-runner identity. A failed verification removes
   any partial result, emits an asset-specific warning, and continues; the
   later PyPI job knows whether those bytes are needed. It hands the files and
   successful verifier results on as `release-github-state`. A draft is visible
   only to a token that can write contents, so this is how `publish-pypi`,
   which holds no such token, can still carry verified GitHub bytes forward.
4. `publish-pypi` reads the files already published from PyPI's JSON simple
   index. For each artefact this run built: a name PyPI already has is dropped,
   logging a notice. When PyPI lacks a name that GitHub already has,
   `stage-pypi` keeps this run's attested bytes if their digest already matches
   the release asset. If they differ, it copies the carried bytes only when
   GitHub's digest and a verified provenance subject match the exact filename
   and SHA-256. A self-reported GitHub digest alone is insufficient. Missing or
   mismatched provenance stops staging before `dist/publish` changes and asks
   for the release to be rerun once to retry provenance verification; if it
   still fails, delete the GitHub asset and rerun. Any other name keeps this
   run's freshly built file. The index request retries transient failures and
   is bounded by connection and total timeouts, and a 404 reads as an empty
   index. It uploads what remains with `pypa/gh-action-pypi-publish` and
   `skip-existing: true`, which also skips a file an interrupted earlier
   attempt already uploaded. That action is used rather than `uv publish`
   because, under Trusted Publishing, it also signs and uploads a PEP 740
   attestation for every file; `skip-existing` takes the place of uv's
   `--check-url`. When every artefact is already on PyPI, the upload step is
   skipped and the job succeeds. `publish-pypi` has `contents: read` for a
   sparse checkout of `scripts/` and the telemetry action, plus the separate
   `id-token: write` permission for PyPI Trusted Publishing. Checkout uses the
   job's read-only `GITHUB_TOKEN`, with credentials not persisted. The release
   scripts receive no `GH_TOKEN`, and the job has no attestation permission.
5. `publish-release` re-reads the PyPI index and the release's current asset
   list, then uploads to the GitHub Release exactly the names it still lacks —
   fetching PyPI's bytes when PyPI already has the name, checked against PyPI's
   recorded SHA-256, or this run's bytes otherwise — plus this run's Sigstore
   bundle. Every file fetched from PyPI is then verified against an approved
   attestation bound to this repository's release workflow, the tag ref, the
   triggering commit, and the file's own staged bytes; the index digest alone
   never authorizes an upload. The job holds `attestations: read` to query
   GitHub's attestation store. There is no `--clobber`: an asset the release
   already holds is left untouched. It then verifies that every artefact name
   carries an identical SHA-256 on PyPI and on the GitHub Release, and that the
   run's bundle is attached, before un-drafting the release and setting its
   pre-release status. A digest mismatch, a missing bundle, or any upload
   failure leaves the release a draft.

#### Reconciliation, verification, and manual recovery

PyPI never accepts a second upload of an existing filename, and rebuilt wheels
are rarely byte-identical, so the `scripts/release_assets.py` library, called
through the `scripts/release_assets_cli.py` entry point, reconciles by filename
rather than by content. Each name's canonical bytes are PyPI's when it already
holds the name. Otherwise, if the GitHub Release holds the name, the workflow
uses that asset only when its build provenance is verified; when this run's
attested bytes already have the same digest, it keeps the local copy. If the
bytes differ and provenance is missing or mismatched, staging fails before
publication. Names held by neither destination use this run's freshly built and
attested file. Each destination receives only the names it lacks, and nothing
already published is ever overwritten.

The PyPI-to-GitHub direction has its own gate.
`scripts/release_github_upload.py` holds `stage_github()`, `check_fetched()`,
and `check_provenance()`; the last hashes each file fetched from PyPI and
requires a verifier record binding that exact filename and digest.
`stage-github`, `check-fetched`, and `check-provenance` all refuse to run
without `--index`, because without it the plan holds no PyPI names: staging
would substitute the local rebuild for PyPI's bytes, and both checks would pass
while examining nothing. The index digest cannot stand in for provenance: an
index record that agrees with the downloaded bytes would equally agree with
malicious bytes served under the same URL. Every failing file is named in one
error, and nothing is uploaded.

Because the verifier pins `--source-digest` to the triggering commit, bytes can
carry over between attempts only while the tag still names that commit. Moving
a tag to a different commit changes the identity, so bytes attested by the
earlier commit no longer qualify. PyPI stays canonical for a filename it holds,
so a rerun does not replace those bytes: it keeps them and discards its own
rebuild, and the gate fails until the tag names the attesting commit again. If
the check fails because the tag was moved, restore it to the commit that built
PyPI's files and rerun. If PyPI holds bytes that no run attested, no rerun can
approve them unless the rebuild is byte-identical, so publish a new version.
PyPI files cannot be deleted or replaced, and they are never a reason to relax
this gate.

`publish-release`'s final check compares PyPI's and the GitHub Release's
SHA-256 digest for every artefact name and confirms the run's Sigstore bundle
is attached. If a name already differs between the two destinations — for
example, one left over from an earlier run that used the retired `--clobber`
upload — the check fails, the release stays a draft, and the tag cannot be
published automatically. Recovery is manual: an administrator must delete the
offending asset from the GitHub Release (PyPI's published files cannot be
deleted) so that the next run's reconciliation has a single candidate for that
name. This is deliberate friction, confined to names that predate this
reconciliation scheme.

The provenance check adds a recovery case before that final digest check. When
an existing GitHub asset lacks a matching approved attestation and differs from
this run's build, `publish-pypi` fails before upload and `publish-release` does
not run. The workflow retries verification three times with short backoffs. A
failed verification warning does not always require recovery: staging skips a
name already on PyPI, and uses the current build when its bytes match. If PyPI
lacks the filename and staging needs differing GitHub bytes, rerun the tag
workflow once to recheck the reported digest and provenance. Downloaded bytes
that disagree with GitHub's reported digest block staging even when their
provenance verifies. If that mismatch persists, or provenance remains
untrusted, delete the named GitHub asset and rerun. An asset with a valid
repository, workflow, tag-ref, runner, filename, and digest match can be
carried over from an interrupted attempt. If its bytes already match the
current attested build, the current build is retained without a prior-run
record. During `stage_pypi()`, names already on PyPI are skipped without
checking or copying the GitHub asset; `draft-release` has already attempted
provenance verification for each carryover asset. The standard-library-only
`scripts/release_provenance.py` module implements `has_matching_subject` to
check the verifier JSON subject shape; it must not import third-party packages
while `publish-pypi` holds its OIDC credential. `stage_pypi()` and
`check_provenance()` share it, so both directions demand the exact filename and
its digest in the same subject. When carried assets need verification, the
GitHub CLI minimum of 2.102.0 fixes
[GHSA-wjmr-j3rp-mh2g](https://github.com/cli/cli/security/advisories/GHSA-wjmr-j3rp-mh2g),
which prevents affected versions from accepting a different signer workflow
whose path merely shares the configured prefix, and
[GHSA-4mq3-hpgx-9cx8](https://github.com/cli/cli/security/advisories/GHSA-4mq3-hpgx-9cx8),
which makes `--source-ref` comparison case-sensitive so verification binds to
the exact release tag.

`cuprum/unittests/test_release_publish_steps.py` and
`cuprum/unittests/test_release_github_steps.py` execute the steps' scripts
against scratch directories and a recording `gh` stand-in, through
`tests/helpers/release_workflow.py`, which is scoped to `release.yml`.
`cuprum/unittests/test_release_workflow_contract.py` pins the job scopes, the
environment, the concurrency, the job ordering, and the pinned actions, and
also holds a repository-wide rule: no `run` script in a workflow or composite
action may expand a `${{ }}` expression. Values reach a shell through `env` and
are read as quoted shell variables. The single reviewed exception is the
CodeScene token check in `coverage-main.yml`, which renders only `true` or
`false` and must name the secret there rather than in an `env` value.

#### Release telemetry

Each job/phase writes one bounded JSONL record through
`.github/actions/release-telemetry`, following the same fail-open pattern as
[CI benchmark-gate telemetry](ci-benchmark-gate-telemetry.md)
([ADR-014](adrs/adr-0014-benchmark-gate-telemetry-sink.md)). The metric is
`release_phase_outcomes_total`, schema version 2, labelled with `operation`
(`check_version`, `attest`, `draft_release`, `publish_pypi`, `github_upload`,
`publish_release`), `outcome` (`success`, `failure`, `skipped`),
`failure_category`, `retry_bucket`, `verification_failure_bucket` (`0`, `1`,
`2-5`, `6+`), `elapsed_bucket`, and `http_status_class`; `run_id`,
`run_attempt`, `tag`, and `recorded_at` are metadata outside `labels`. See
[ADR-017](adrs/adr-0017-release-pipeline.md#telemetry) for the original label
vocabulary and
[its addendum](adrs/adr-0017-release-pipeline.md#telemetry-and-verifier-retry-outcomes)
for schema version 2 and `verification_failure_bucket`. The draft phase counts
failed per-asset verifier outcomes in that bucket, even when PyPI already holds
those names and the release can continue without recovery.

Records are written even when a step fails, guarded by `!cancelled()`, and are
uploaded as the artefact `release-telemetry-<job>-<attempt>`, retained for 90
days. Download one run's records the same way as the benchmark-gate artefacts:

```bash
gh run download RUNID --pattern 'release-telemetry-*' --dir logs/RUNID
```

A missing record is a delivery question, not evidence that a phase did not run:
telemetry never gates the release, and a write or upload failure only emits a
bounded `::warning::` annotation.

#### Repository and PyPI settings for publishing

The upload is guarded to release tags by a GitHub environment. This mirrors the
`codescene` environment in `coverage-main.yml`, whose `main`-only deployment
policy holds the CodeScene token, and it exists for the same reason. A trigger
restricts only when the checked-in workflow runs: a branch that edits
`release.yml` to add another trigger would otherwise obtain a token PyPI
accepts, because PyPI trusts the workflow file rather than the ref. The
environment's deployment rule is enforced by GitHub, outside anything a branch
can edit. A repository administrator must:

1. create an environment named `pypi` under **Settings → Environments**;
2. restrict its deployment branches and tags to selected tags matching
   `v*.*.*`, so only a release tag can deploy to it;
3. register the environment in PyPI's Trusted Publisher settings for the
   `cuprum` project: owner `leynos`, repository `cuprum`, workflow
   `release.yml`, environment `pypi`.

Until the environment exists, GitHub creates it unprotected on the first run,
and a PyPI publisher registered without an environment accepts any. Both work,
but neither enforces the tag restriction, so complete all three steps before
the next release.

### The PEP 561 typing marker

`cuprum/py.typed` is an empty marker, which under
[PEP 561](https://peps.python.org/pep-0561/) declares the package fully typed
and is what makes a type checker read Cuprum's annotations rather than falling
back to `Any`. It stays empty deliberately: the only other content PEP 561
gives a meaning to is the literal `partial`, which would understate a package
whose public surface is annotated throughout. The optional native extension
needs no exception to that claim, because `cuprum._rust_backend_native` is
reached only through `importlib.import_module` behind a `typ.Protocol`, so no
type checker resolves it statically.

Neither backend needs configuration for the file. Both already treat everything
under `cuprum/` as package source — `[tool.uv.build-backend]` sets
`module-root = ""` and `[tool.maturin]` sets `python-source = "."` — so the
marker is picked up from its position in the tree. Do **not** add it to
`[tool.uv].source-include` or `[tool.maturin].include`: those lists carry Rust
workspace files that would otherwise be omitted, and their entries are scoped
to the sdist.

`tests/test_native_sdist.py` and `tests/test_py_typed_marker.py` hold the
archive contracts. They share a lazy session fixture keyed by frontend and
format, so each wheel and source archive is built once per pytest process while
both modules retain their workspace, marker, and archive assertions. The
Makefile groups those modules with the doctest-warning contract, so the
prepared Cargo home serves both the native wheel and doctest routes. A fixture
session is local to one pytest invocation and one xdist worker; separate
invocations or workers prepare their own home and artefacts. The native wheel
is covered a second way: `test_maturin_wheel_build_snapshot` compares the
packaged file list against a syrupy snapshot, so adding `cuprum/py.typed`
required regenerating `cuprum/unittests/__snapshots__/test_maturin_build.ambr`:

```bash
uv run pytest \
  cuprum/unittests/test_maturin_build.py::test_maturin_wheel_build_snapshot \
  -p no:xdist -q --snapshot-update
```

## Running the benchmark suite

The benchmark suite compares the Python and Rust stream backends. Benchmark
modules are excluded from `make test` unless `CUPRUM_RUN_BENCHMARKS=1` is set,
which the targets below do.

Run the pytest-benchmark microbenchmarks, which write
`dist/benchmarks/microbenchmarks.json`:

```bash
make benchmark-micro
```

Its `consume-invalid-utf8` group feeds 64 KiB, 256 KiB, and 1 MiB all-invalid
payloads through a pipe to `cuprum._streams_rs.rust_consume_stream`, with
`buffer_size` equal to the payload size so the consumer never caps reads below
what the kernel delivers. Pipe capacity and writer scheduling still decide how
the payload is split, so this measures end-to-end throughput through the
consumer loop rather than any single read.

Its `observe-dispatch` group times `_emit_exec_event` over a batch of 1,000
events per benchmark call, once per hook shape (`sync` and `async`), which
keeps pytest-benchmark's own loop entry out of the per-event figure. The batch
size also fixes what each case measures, and the two differ: the sync hook
schedules nothing, so its figure is dispatch alone, while the async case
collects the batch's tasks and awaits them inside the timed call, so its figure
covers task execution and settlement as well. Because the batch is timed as a
whole and settled once, the async case measures the cost of producing and
completing a run's worth of tasks rather than the marginal cost of one
dispatch. Comparing the group across trees requires the same benchmark file in
both, which is why a measurement of an older tree copies the current file into
it.

Run the hyperfine end-to-end throughput benchmarks, which write
`dist/benchmarks/pipeline-throughput.json`:

```bash
make benchmark-e2e
```

Measure the fixed cost a process pays to import Cuprum, which the throughput
harnesses deliberately amortize away:

```bash
make benchmark-import
```

It writes `dist/benchmarks/import-time.json` and prints the same summary table.
Each sample runs in a fresh interpreter started with `-P`, `-S` and a cleared
environment, so a developer's editable install cannot shadow the tree under
test. The repeat count is `IMPORT_TIME_REPEAT` (default 20), and every raw
sample is retained in the document rather than only the summary, because the
minimum is the figure to quote on a loaded host and a reader may want to
recompute it. Pass `--compare <root>` twice to interleave two import roots —
directories that *contain* a `cuprum` package, such as two `git archive`
extractions — so a drifting load biases each equally. The harness asserts no
threshold: it produces the numbers, and a human decides whether a delta is
worth a code change. See [the facade's measured cost][facade-import-cost] for
what the measurements showed and the follow-up they justify.

Generate a dry-run plan without executing hyperfine:

```bash
uv run python benchmarks/pipeline_throughput.py \
  --smoke \
  --dry-run \
  --worker-iterations 20 \
  --output /tmp/pipeline-throughput-plan.json
```

The plan records scenario metadata, command lines, the benchmark profile, the
worker iteration count, and whether the Rust extension is available. Each
worker process batches `--worker-iterations` pipeline executions (default 20),
so the recorded mean covers all of them. Do not compare baselines produced with
different iteration counts; profile validation rejects mismatched plans.
Iteration options are bounded to prevent accidental resource exhaustion:
`--warmup`, `--runs`, `--warmup-count`, and `--repeat-count` each accept at most
`1000`.

### Scenario matrix

The end-to-end suite runs every combination of:

- payload size: small (1 KB), medium (1 MB), and large (100 MB), reduced to
  1 KB, 64 KB, and 1 MB in smoke mode;
- pipeline depth: single-stage (`writer|sink`) and multi-stage
  (`writer|passthrough|sink`);
- line callbacks: with (line-by-line sink processing) and without (bulk binary
  reads).

That gives 12 scenarios per available backend, named
`{backend}-{size}-{depth}-{callbacks}`, for example `python-small-single-nocb`
or `rust-large-multi-cb`.

### The CI ratchet workload

Separate from the throughput sweep, `--ci-ratchet` selects the single-payload
matrix that the continuous integration (CI) ratchet compares between runs:

```bash
uv run python benchmarks/pipeline_throughput.py \
  --ci-ratchet \
  --dry-run \
  --output /tmp/ratchet-plan.json
```

The workload replaces the three payload tiers with one 64 MiB payload, which
yields four scenarios per available backend — single-stage and multi-stage,
each with and without line callbacks — named with a `ratchet` size label, for
example `python-ratchet-single-nocb`.

The payload is large so that the ratio the ratchet computes tracks the
pipeline. The ratchet compares each scenario's within-run
`rust_mean / python_mean` between a baseline and a candidate, so a cost that
every run pays regardless of payload — interpreter start, the `cuprum` import,
per-iteration pipeline set-up — cancels out only in proportion to how small it
is. At the smoke payloads that fixed cost dominated what hyperfine timed, which
made the gate flaky (issue #219). At 64 MiB the streaming work dominates while
the measurement still fits the job's wall-clock budget.

`--ci-ratchet` and `--smoke` select contradictory payloads and are mutually
exclusive: the command line rejects the pair, and `default_pipeline_scenarios`
raises `ValueError` for a caller that bypasses argparse.

`--ci-ratchet` also changes the default `--worker-iterations` to `5`, where the
sweep and smoke matrix default to `20`. The iteration count is measurement
protocol rather than a tuning dial: it is recorded in every sample, and the
ratchet compares only samples whose profile metadata agrees. An explicit
`--worker-iterations` still overrides the default, but its samples are not
comparable with the CI ratchet's own.

The job does not invoke the benchmark once per command. It runs
`benchmarks/ci_benchmark_ratchet_profile.py`, which rebuilds the filtered
command line and passes `--warmup 1` with `--runs 20`, so each matched scenario
pair sits next to its counterpart and records twenty measured runs per command
after one discarded warm-up. The worker iteration count says how many pipelines
run inside each measured process; the run count says how many times hyperfine
measures that process.

### Reading benchmark results

- Pump-latency microbenchmarks reflect inter-stage transfer overhead;
  consume-throughput microbenchmarks reflect stdout capture, which always uses
  the Python path.
- Small payloads show little difference between backends, because the
  overhead avoided is per chunk.
- `splice()` is Linux-only. macOS uses the Rust read and write loop, and
  Windows inter-stage pumping declines to the Python path until overlapped I/O
  is implemented for asyncio subprocess pipes.
- The CI comparison summary reports speed-up as `python_mean / rust_mean`:
  `2.00x` means Rust was twice as fast, `1.00x` a tie, and `0.80x` that Python
  was faster.

Both backends are tested for identical pipeline output across empty streams,
multibyte UTF-8 split at chunk boundaries, broken pipes, and backpressure under
large payloads, with Hypothesis generating random payloads and chunk
boundaries. For parent-side tee and capture profiling, use the harness
described in [Profiling harness overview](#profiling-harness-overview).

## Pipeline throughput benchmark configuration

`PipelineBenchmarkConfig` controls the hyperfine-based end-to-end throughput
suite in `benchmarks/pipeline_throughput.py`. Scenario commands run
`benchmarks/pipeline_worker.py` with `python_bin`, which defaults to the active
interpreter and is resolved to an absolute executable path before measured
non-dry-run benchmarks. The measured command intentionally avoids `uv run` so
the Rust ratchet measures worker pipeline throughput rather than environment
startup overhead.

Each worker process executes `worker_iterations` pipeline runs (default: 20).
Hyperfine therefore measures a batched worker invocation rather than one cold
pipeline execution, reducing Python interpreter startup noise in the ratchet.
The ratchet itself compares each scenario's within-run
`rust_mean / python_mean` ratio between the baseline and candidate runs, so
runner-speed differences and residual startup overhead cancel out of the
comparison. Its CI profile places each matched Python/Rust scenario pair next
to each other and records twenty measured runs per command, reducing temporal
runner drift and small-sample outliers. Dry-run plans record
`benchmark_profile_version` and `worker_iterations`; ratchet comparison skips
older baseline artefacts whose profile metadata does not match the current
benchmark shape.

`benchmarks/ci_benchmark_ratchet_profile.py` owns the measured-run count as
`_CI_RATCHET_RUNS`, passed to hyperfine as `--runs`. The discarded warm-up is a
separate `--warmup 1` literal in the same invocation, so `_CI_RATCHET_RUNS`
does not govern it. Both are protocol rather than tuning: the ratchet compares
only samples whose profile metadata agrees, so changing either invalidates the
existing baseline rather than merely shifting it.

The remaining fields follow the benchmark plan: `output_path` receives
hyperfine JSON or dry-run plan JSON, `worker_path` points at the worker module,
`scenarios` supplies the rendered command matrix, `warmup` and `runs` configure
hyperfine iteration counts, `hyperfine_bin` selects the hyperfine executable,
`dry_run` writes the plan without invoking hyperfine, and `rust_available`
records whether Rust scenarios are included.

`uv_bin` is a deprecated legacy field that remains accepted in the dataclass
for backward compatibility, but current benchmark command construction ignores
it entirely. Keep it unset in new usage and set `python_bin` when a specific
interpreter is required. In dry-run mode, command rendering does not resolve
`python_bin` via PATH.

### Benchmark workload identity (`benchmarks/benchmark_workload.py`)

`benchmarks/benchmark_workload.py` is the benchmark-plan workload parsing and
validation boundary. It owns the workload identifiers a plan may declare and
the validated protocol read back from one; it does not render report prose, and
it does not own the CLI flags, which are documented in
[Running the benchmark suite](#running-the-benchmark-suite).

The identifiers are `THROUGHPUT_SWEEP_WORKLOAD` (`throughput-sweep`), the
default three-tier sweep; `SMOKE_WORKLOAD` (`smoke`), the reduced-payload
matrix for fast validation; and `CI_RATCHET_WORKLOAD` (`ci-ratchet`), the
single-payload matrix the ratchet compares between runs. `WORKLOADS` is the
tuple of every workload a plan may declare, and it is the membership set the
validator checks against.

`WORKLOAD_PLAN_KEY` (`workload`) names the plan field recording which workload
produced the plan's scenario matrix; the module docstring owns why it cannot be
inferred from the scenario names. Newly written plans record the producing
workload there. Plans written before the runner recorded one describe the
throughput sweep — the only workload then available — so `read_workload` reads
a missing or null field as `THROUGHPUT_SWEEP_WORKLOAD`, which keeps those
artefacts readable. That is a compatibility rule for absent metadata, not an
implied value for a plan that recorded something else.

`WorkloadProtocol` is the frozen, slotted, validated value object a plan's
metadata is read into. It carries the `workload`; an optional benchmark profile
version (`profile_version`) and an optional worker iteration count
(`worker_iterations`); and `payload_bytes`, the distinct ascending payload
sizes the plan's scenarios measure at. It preserves absence as `None` — or, for
`payload_bytes`, an empty tuple — so a plan that recorded no protocol metadata
is represented as carrying none rather than a default.

`read_workload` returns the validated workload identifier, applying the legacy
default above. `read_workload_protocol` parses the plan's metadata and
constructs the `WorkloadProtocol`, delegating the workload itself to
`read_workload`.

The validation contract these enforce is:

- A workload value must be a non-empty string drawn from `WORKLOADS`; an
  unknown workload is rejected rather than passed through.
- Optional profile metadata must be a non-empty string when present.
- `worker_iterations` must be a positive integer, and must reject booleans:
  `bool` is an `int` subclass, so `True` would otherwise read as a count of one.
- `scenarios` must be a sequence — not a string or bytes — of mapping entries
  when present. A scenario may omit `payload_bytes`, and a present
  `payload_bytes` must be an integer, likewise rejecting booleans.
- Parsed payload sizes are deduplicated and sorted ascending, so the carried
  tuple is canonical whatever order the plan listed its scenarios in.

Rendering is a separate concern with its own reason to change.
`benchmarks/comparison_report.py::describe_protocol` summarizes the workload
and the metadata the plan carried, and
`benchmarks/comparison_report.py::describe_workload` expands the workload's
description; both render report prose from an already-validated protocol.
Report formatting must not invent omitted protocol metadata, because that would
state a measurement protocol as fact when nothing recorded it.

Add a workload by extending `WORKLOADS`, the `WorkloadName` literal, and the
report's description table together. `benchmarks/comparison_report.py` states
why the keyed lookup cannot be total at the type level, and
`test_every_workload_the_runner_produces_can_be_described` holds the two
collections together.

### The baseline the ratchet compares against

The bar is the median of a rolling window of the last seven `main` runs, held in
`main-baseline-history.json` inside the `benchmark-ratchet-main-baseline`
artefact. `benchmarks/ratchet_history.py` owns the pure rolling-window domain
and statistics, while `benchmarks/ratchet_history_persistence.py` owns the
history JSON and filesystem persistence.
`benchmarks/update_baseline_history.py` appends samples through that
persistence adapter.

It used to be the single latest `main` measurement, and two properties of that
arrangement combined into a failure that no re-run could clear:

- **One sample is not an estimate.** Its noise was the bar's noise.
- **The sample was only published if its own run passed.** A run passes when
  it is no more than 30% *slower* than the bar, so an anomalously fast
  measurement was always accepted, while the ordinary measurements that would
  have corrected it were rejected — a bar biased towards the low tail of the
  noise, and sticky once it got there.

On 2026-08-06 a `main` run measured `medium-single-nocb` at 0.760 against a
baseline of 1.013, passed as a 25% improvement, and published. Pull requests
whose code was identical to `main` then reported a 46% regression on that one
scenario, three re-runs included, while the other three scenarios agreed with
the baseline to within 0.14. Issue #219 has the wider analysis.

Both properties are fixed, and both fixes are needed:

- The window's **median** is the bar, so one sample cannot be it. The spread
  of those samples then widens the threshold: a candidate must exceed both the
  flat 0.30 and three estimated standard deviations of the observed spread. The
  estimate is `3 * 1.4826 * MAD` relative to the median, because the outlier
  being tolerated barely moves the median absolute deviation but would inflate
  a standard deviation in proportion to itself. The band is capped at 1.00 —
  past that the benchmark indicates that it cannot measure what it gates on,
  and an uncapped band would disable the ratchet silently instead of saying so.
- **Every non-cancelled completed `main` run records its sample and publishes
  the artefact**, whichever way its own ratchet went. That is why the recording
  and upload steps are gated on `!cancelled()` rather than on success, and why
  the fetch passes `--run-status completed`: a run that failed its own ratchet
  is still part of the compatible history. A cancelled run records no
  half-finished measurement.

The window makes the *bar* robust to one noisy run. It cannot make the
*candidate* robust: a pull request is measured once, on whichever runner CI
gave it. So when the comparison reports a regression, the job measures again
under the `confirmation` prefix, compares again against the same window, and
`benchmarks/ratchet_confirmation.py` performs the typed intersection while
`benchmarks/confirm_regression.py` adapts the reports and CLI — a scenario
fails only if it regressed both times. A flake has to land on the same scenario
twice to survive, which turns a one-in-N false failure into roughly one-in-N².
The second benchmark is only ever spent on a run that was about to fail, so
ordinary runs cost exactly what they did before.

Three properties of that pass are load-bearing:

- Confirmation may only turn a failure into a pass. A scenario the first run
  did not flag is not failed by the second, or re-measuring would be a second
  chance to fail and would double the false failures it exists to halve.
- A confirmation that could not compare at all — a skip report — leaves the
  first verdict standing. The primary comparison succeeded on the same inputs,
  so an unusable confirmation is a fault in the retry, not evidence about the
  candidate.
- The re-measurement writes under its own prefix, so `candidate-*`, and
  therefore the sample recorded into the window, stays the primary measurement.
  Recording the confirming run instead would put a second sample into the
  window only for the merges that were about to fail — a verdict-dependent bias
  in the samples, which is the thing being removed.

An exit code of 2 from the comparison is malformed input rather than a
regression, and fails on the spot rather than spending a second benchmark to
reread the same broken file.

Two consequences are worth knowing. A re-run cannot clear a ratchet failure
caused by the window, because a re-run does not change the window — only a
merge does. And a regression that survives several merges eventually enters the
window and raises the bar; the flat threshold still applies to each step, but
the ratchet measures drift from recent `main`, not from a fixed point.

Samples are pruned to those sharing the candidate's `benchmark_profile_version`
and `worker_iterations`. A window emptied that way, or absent on a first run or
after the artefact expires, falls back to comparing against the latest completed
`main` baseline artefact as a single sample — the pre-window bar, reported in
`ratchet-report.json` as `baseline_sample_count: 1` so a surprising verdict can
be read against the evidence behind it.

Every `ratchet-report.json` carries a bounded decision record.
`baseline_source` is `history`, `fallback`, or `none`; `baseline_reason` is
`compatible_history`, `history_unavailable`, `no_compatible_history`,
`no_baseline_available`, or `incompatible_profile`. The
`compatible_sample_count` records compatible samples in the selected window
before scenario-specific selection, while `comparison_state` is `compared`,
`skipped_no_baseline`, or `skipped_incompatible_profile`. These fields explain
passes, regressions, fallbacks, and intentional skips from the artefact.

The combined confirmation report preserves `confirmation_performed` and adds
`confirmation_status`: `not_required`, `confirmed`, `unconfirmed`, or
`unavailable`. It records whether retry evidence reproduced, cleared, or could
not re-measure a primary regression; confirmation-only regressions cannot
change the verdict.

### Benchmark-ratchet implementation boundaries

The ratchet is split by responsibility rather than by the workflow steps that
invoke it:

- `benchmarks/ratchet_history.py` contains the typed rolling-window model.
  `HistorySample` records ratios and provenance, `BaselineHistory` filters and
  appends samples, and `RatchetPolicy` holds the flat and noise thresholds.
  `median_ratio` and `noise_tolerance` are the statistics used by the policy.
- `benchmarks/ratchet_history_persistence.py` owns the history JSON schema,
  domain-to-payload conversion, typed read errors, file loading, and atomic
  persistence. `load_history` distinguishes an absent history
  (`BaselineHistoryNotFoundError`, the only empty-window fallback) from
  unreadable or invalid data (`BaselineHistoryReadError`).
- `benchmarks/ratchet_ratios.py` is the benchmark-data adapter. `load_plan`
  and `load_throughput` validate the two input payloads, `run_ratios` derives
  the matched Rust/Python ratios, and `profile_metadata` exposes the profile
  version and worker-iteration contract used for compatibility filtering.
- `benchmarks/ratchet_baseline.py` selects compatible history or the
  single-sample fallback and returns its typed `RatchetDecision` provenance.
  `ratchet_rust_performance.py` consumes that selection during orchestration.
- `benchmarks/ratchet_rust_performance.py` is the comparison entry point. Its
  `compare_rust_regressions` function consumes the selected baseline and
  comparison-group validation from `ratchet_ratio_extraction`, and returns the
  typed report. It loads optional history through `ratchet_history_persistence`
  before evaluating the pure ratchet domain; `main` supplies the CLI exit
  status and `write_report` serializes the result. A malformed input returns
  status 2, a regression status 1, and a passing or profile-skipped comparison
  status 0.
- `benchmarks/ratchet_confirmation.py` is the pure typed retry policy.
  `confirm_regressions` intersects the primary and confirmation regression
  lists, preserving the primary verdict when confirmation has no comparison
  evidence. `benchmarks/confirm_regression.py` is the JSON/CLI adapter: it
  writes the combined report and returns status 1 only for a reproduced
  regression.
- `benchmarks/benchmark_workload.py` is the plan workload parsing and
  validation boundary. It owns the workload identifiers and the validated
  `WorkloadProtocol` read back from a plan's metadata through `read_workload`
  and `read_workload_protocol`; see the workload-identity section above for the
  identifiers, the legacy default, and the validation contract.
  `benchmarks/comparison_report.py` renders the report prose instead —
  `describe_protocol` and `describe_workload` — and must not invent protocol
  metadata a plan did not record.
- `benchmarks/update_baseline_history.py` is the `main`-run recorder. It loads
  the previous history through `ratchet_history_persistence`, derives one
  sample from the candidate plan and throughput, appends it when valid, and
  always writes the resulting history file through the same adapter. Missing or
  malformed candidate measurements carry the existing window forward; an
  unreadable history or failed write returns status 2.

Keep these boundaries intact when changing the ratchet: ratio extraction must
remain shared by comparison and recording, while history compatibility and
regression policy must not be reimplemented in the workflow or in JSON callers.
Parsing and validation stay in `benchmark_workload` and report rendering stays
in `comparison_report`, so a plan's metadata is validated once on construction
rather than re-checked at each render.

## Profiling harness overview

The profiling benchmark harness provides deterministic parent-side tee and
capture hot-path profiling for Cuprum, distinct from end-to-end throughput
benchmarks that measure whole pipelines. It lives under `benchmarks/`, uses
Linux `perf` as the primary profiler, supports optional `py-spy` corroboration,
and can run unprofiled smoke scenarios when only command construction and
worker behaviour need to be checked.

### Profiling prerequisites and build settings

Linux is the reference platform for profiler artefacts. Symbol-quality and
sampling settings must match those used to collect the baseline, otherwise the
call graphs lose Rust and Python frames:

- Build the native extension with frame pointers so `perf` can unwind mixed
  Python and Rust stacks: set `RUSTFLAGS="-C force-frame-pointers=yes"`, then
  run
  `uv run maturin develop --release --manifest-path rust/cuprum-rust/Cargo.toml`
  from the repository root (as in the reproduction block below).
- Export `PYTHONPERFSUPPORT=1` so CPython emits `perf` map entries for
  interpreted frames.
- Sample with `perf record -F 999 -g --call-graph dwarf,16384`. DWARF
  unwinding is more robust than frame-pointer-only unwinding for the mixed
  stacks here; the driver applies these defaults and exposes `--perf-frequency`
  and `--perf-call-graph` overrides.
- Grant `perf` permission to collect user-space samples. The baseline was
  taken at `perf_event_paranoid=2`, which is sufficient for the user-space call
  graphs this harness needs; kernel symbols remain unresolved at that level
  (raw addresses in the call trees). Check the current level with
  `cat /proc/sys/kernel/perf_event_paranoid`. If sampling is denied, either
  lower it on the host (`sudo sysctl -w kernel.perf_event_paranoid=2`, or a
  lower value such as `1` or `-1` if kernel frames are also required), or grant
  `CAP_PERFMON` to the `perf` binary (for example with `setcap`).
- Install `perf`, `inferno-collapse-perf`, and optionally `py-spy` on `PATH`.

These settings, the deterministic fixtures, and the full reproduction sequence
are recorded in
[the tee hot-path profiling baseline](tee-hotpath-profiling-baseline-2026-06-12.md).
The harness reproduction entrypoint is:

```bash
export RUSTFLAGS="-C force-frame-pointers=yes"
export PYTHONPERFSUPPORT=1
uv run maturin develop --release --manifest-path rust/cuprum-rust/Cargo.toml
uv run python benchmarks/profile_tee_hotpath.py --profiler perf run
```

### Hot-path frame census (`benchmarks/summarize_hot_path_frames.py`)

Roadmap item 5.2.2's gate asks a narrower question than the 5.2.1
construction-share classifier: after the change, does any sampled weight still
reach a named detector frame while sitting under a named anchor frame?
`benchmarks/summarize_hot_path_frames.py` answers it from one py-spy raw-stack
capture:

```bash
python -m benchmarks.summarize_hot_path_frames <stacks.folded> \
  --anchor FUNCTION@LOCATION --target FUNCTION@LOCATION \
  --min-anchor-weight N --output <out.json>
```

Both frame specs are exact: `FUNCTION@LOCATION` must split into exactly two
non-empty halves, and an over- or under-specified value is rejected rather than
silently truncated. `--min-anchor-weight` is required and must be positive, so
a caller can neither inherit a default floor that would weaken the claim nor
supply a floor of zero that admits every capture.

The result document reports `total_weight`, `anchor_weight`, `target_weight`,
`target_weight_any_location`, `target_weight_outside_anchor`, and `status`.
Every weight counts a stack once, however many matching frames it holds.
`target_weight` matches the target at its own location, while
`target_weight_any_location` matches the function name alone, because py-spy
renders different `inspect.py` line numbers across interpreters; the two must
agree or the run is inconclusive. `target_weight_outside_anchor` counts samples
that reach the target without passing through the anchor, which shows whether
the detector is reachable by another route.

Exit status 0 means both target weights are zero and the anchor meets the
floor; 1 means they agree and are non-zero; 2 means the input or the command
line was malformed, the floor was not positive or the anchor fell below it, or
the two target weights disagreed. A floor failure is reported even when the
target weight is zero, because observing no target samples is only evidence of
absence when the anchored region carried enough samples to have shown one. The
flags come from a Cyclopts command, as the
[scripting standards](scripting-standards.md) require, so `--help` documents
them and a malformed command line takes the inconclusive status rather than a
separate usage-error code.

The command reads the capture with `read_capture`, `Frame`, and `FramePattern`
from `benchmarks/_line_event_profile_model.py`, so the 5.2.1 classifier parses
the same stacks identically. `Frame` and `FramePattern` are owned by
`benchmarks/_line_event_profile_shapes.py`, which the model imports them from,
so the frozen capture, frame, and rule shapes stay apart from the parsers and
validation that fill them, and each module stays small enough to read whole. It
differs from the classifier in one way: a folded-stack line the parser cannot
read makes the census inconclusive rather than merely absent, because weight
the census did not read cannot support a claim about weight that is gone. The
only line it tolerates without counting is py-spy's frame-less record, a bare
sample weight such as `' 34'` for a sample with no resolvable frames. Its
arithmetic is checked against an independent brute-force recount in
`cuprum/unittests/test_hot_path_frame_census.py`, whose generated inputs always
cover the five stack shapes that decide the answer.

## Fixture generation (`benchmarks/deterministic_b64_fixture.py`)

`FixtureConfig` describes deterministic fixture generation with three fields:
`seed`, `raw_bytes`, and `wrap`. `raw_bytes` must be greater than or equal to
zero, and `wrap` must be one of `0` or `76`; `wrap=0` writes unwrapped base64
output, while `wrap=76` writes line-oriented output for callback scenarios.

The generator uses an SHA-256 (Secure Hash Algorithm 256) counter-mode seeded
stream. It encodes `str(seed).encode("utf-8")` plus successive big-endian
counters, reads deterministic bytes in stable chunks, base64-encodes those
chunks, and streams the encoded output to disk. The JSON (JavaScript Object
Notation) manifest records `seed`, `raw_bytes`, `wrap`, `output_bytes`,
`sha256`, and `algorithm`.

Use the command-line interface (CLI) as a module entry point:

```bash
python -m benchmarks.deterministic_b64_fixture \
  --seed N \
  --raw-bytes N \
  --wrap 0|76 \
  --output F \
  --manifest M
```

## Sink model (`benchmarks/sinks.py`)

<!-- markdownlint-disable MD013 -->

| Sink kind        | Implementation                                   | Cost model                                                                        |
| ---------------- | ------------------------------------------------ | --------------------------------------------------------------------------------- |
| `devnull`        | Operating system null device                     | Discards bytes without allocation.                                                |
| `text_blackhole` | `TextBlackhole` text stream                      | Counts characters and exposes no `.buffer`, forcing the text branch.              |
| `pty_blackhole`  | `PtyBlackhole` pseudo-terminal master/slave pair | Drains the master side from a daemon thread to simulate terminal-like throughput. |

<!-- markdownlint-enable MD013 -->

`PtyBlackhole` transfers master-file-descriptor and wake-pipe ownership to its
daemon drainer before `__enter__` returns. It configures slave output
processing as `OPOST` with `ONLCR` where available, and counts encoded bytes
accepted by the slave after that newline expansion. On exit, it flushes the
text stream, publishes the exact byte target through the wake pipe, and keeps
the slave open until the drainer acknowledges that target. The drainer has a
bounded five-second join; `drained_bytes` is available only after successful
acknowledgement and thread termination. It is `None` while a timed-out reader
is still active and remains unavailable after reader failure. Tests cover
multibyte encoding and newline translation.

## Worker (`benchmarks/tee_profile_worker.py`)

`benchmarks/tee_profile_worker.py` remains the public module and CLI entry point
(`main()`), re-exporting the stable API while the implementation is split
across supporting modules: configuration and result types in
`benchmarks/_tee_profile_worker_config.py`, command construction in
`benchmarks/_tee_profile_worker_command.py`, and execution and result assembly
in `benchmarks/_tee_profile_worker_execution.py`. Backend selection continues
to live in `benchmarks/_tee_profile_worker_backend.py`.

`TeeProfileWorkerConfig` defines one worker run. It validates that
`fixture_path` points to an existing file, `stages >= 1`, `repeat_count >= 1`,
and that `mode`, `sink_kind`, and `backend` are members of the supported
literal sets. It also carries `encoding` and `errors`, which default to `utf-8`
and `replace`, plus the private `read_size` tuning value, which defaults to
65536 bytes for the current Python baseline.

`run_tee_profile_worker` builds a command or pipeline through `_build_command`,
selects the stream backend through `_EnvBackendSelector`, runs the workload
`repeat_count` times, accumulates `captured_output_length` and
`stdout_line_count`, and returns a `TeeProfileWorkerResult`. The result's
`read_size` reports the active value read from the execution-local stream
configuration, rather than merely echoing the requested argument. The worker
result is the machine-readable payload written by the worker CLI and by the
scenario driver.

The worker mode maps directly to Cuprum's final consume flags:

| Mode      | `capture` | `echo`  |
| --------- | --------- | ------- |
| `echo`    | `False`   | `True`  |
| `capture` | `True`    | `False` |
| `tee`     | `True`    | `True`  |

Backend selection is process-local and environment-driven. `auto` unsets
`CUPRUM_STREAM_BACKEND`; `python` and `rust` set it explicitly.
`_EnvBackendSelector` holds a process-wide lock while the worker runs so
concurrent benchmark workers cannot race on `os.environ` or the backend
availability and selection caches. The selector clears those caches before
entering the context and again when restoring the previous environment value.
It holds `_BACKEND_LOCK` across the complete `repeat_count` loop, serializing
concurrent benchmark workers for the full worker workload, including every
`run_sync` subprocess execution. Consequently, workers that require different
or process-local stream backend selection cannot execute their repeat loops in
parallel, which limits their aggregate throughput. It is intentionally not
re-entrant: a thread-local guard detects nested entry on the same thread, logs
the rejected backend and thread identifier, and raises
`ReentrantBackendSelectorError` (a `RuntimeError` subclass, retained for
backward compatibility) before mutating backend state.

### Selector observability metrics

`TeeProfileWorkerResult` includes selector metrics gathered while activating
the backend. The metrics are thread-local, reset for each worker run, and
reported with the rest of the worker payload. They represent per-invocation
totals for `TeeProfileWorkerResult`, not process-lifetime aggregates.

| Field                       | Type    | Description                                                                          |
| --------------------------- | ------- | ------------------------------------------------------------------------------------ |
| `lock_wait_seconds`         | `float` | Cumulative time spent blocking on `_BACKEND_LOCK` during selector activation.        |
| `reentrant_rejection_count` | `int`   | Count of selector re-entrancy violations detected and rejected on the worker thread. |

*Table: Selector observability metrics reported in each
`TeeProfileWorkerResult`, with field name, type, and what each value records.*

### Stream telemetry (`benchmarks/_tee_profile_stream_telemetry.py`)

`TeeProfileWorkerResult` also includes a `stream_telemetry` field: bounded
aggregate measurements of completed pure-Python stream operations, grouped by
closed operation and outcome. It reuses the existing opt-in observer channel,
`cuprum.stream_observation.observe_stream_operation`; no per-read or per-chunk
production telemetry is added, and stream read behaviour, including read-size
and line-ending handling, is unchanged. The worker registers one observer
around the complete `repeat_count` loop, so the reported groups accumulate
across every repeat of the run.

Each group carries four aggregate fields:

| Field              | Type    | Description                                                     |
| ------------------ | ------- | --------------------------------------------------------------- |
| `bytes_consumed`   | `int`   | Total bytes consumed by completed operations in the group.      |
| `read_operations`  | `int`   | Total completed reader calls, including EOF reads.              |
| `operation_count`  | `int`   | Number of completed operations in the group.                    |
| `duration_seconds` | `float` | Sum of monotonic operation durations, in seconds, in the group. |

*Table: Aggregate fields of one `stream_telemetry` group.*

`benchmarks/_tee_profile_stream_telemetry.py` owns the aggregation contract.
Its public pieces divide the work as follows:

| Piece                         | Responsibility                                                                                                                  |
| ----------------------------- | ------------------------------------------------------------------------------------------------------------------------------- |
| `StreamTelemetryGroup`        | One closed `(operation, outcome)` group, with `as_dict` for serialization and `merged_with` for summation.                      |
| `StreamTelemetryAccumulator`  | The callable observer hook; adds one completion event to its group, offers `reset`, `add_snapshot`, and `snapshot`.             |
| `StreamTelemetrySnapshot`     | Immutable frozen view keyed by the closed enums, with `as_dict` for the payload and `from_dict` for parsing one worker payload. |
| `StreamTelemetryPayload`      | The `TypedDict` JSON shape written into the profiling artefacts.                                                                |
| `StreamTelemetryGroupPayload` | The `TypedDict` for one group's four aggregate fields.                                                                          |

*Table: Public pieces of the stream telemetry module.*

The vocabulary is closed. An operation is a member of
`cuprum.stream_events.StreamOperation` (`stream_drain`, `pipeline_transfer`, or
`native_hop_settle`) and an outcome is a member of `StreamOperationOutcome`
(`eof`, `cancelled`, `failed`, `downstream_closed`, or
`post_close_drain_timeout`). Accumulated events whose operation or outcome is
not a member of those enums are ignored, so a caller cannot widen the label
domain.

`StreamTelemetrySnapshot.from_dict` treats a worker payload as untrusted.
Unknown operation or outcome labels are ignored, and non-mapping payloads,
non-mapping group mappings, and invalid group values are discarded. Counters
must be non-negative integers excluding booleans; durations must be finite and
non-negative, and a duration whose integer magnitude exceeds the binary64 range
discards that group rather than letting the `OverflowError` escape into
sweep-report assembly. Integer counters are not narrowed to a float range and
are preserved exactly. Totals are always recalculated from the accepted groups,
so a `totals` value in an input payload is ignored and cannot manufacture an
aggregate.

The observer records every completed stream-operation event, including the
bounded post-close settle that follows a native Rust pipeline hop. A
`pipeline_transfer` group may therefore be absent when the Rust backend handles
a pipeline hop, and a `native_hop_settle` group appears only when that settle
runs. An absent group means the path did not run, and must not be read as a
failure.

Sweep aggregation lives in
`benchmarks/tee_profile_execution.py::_stream_telemetry_summary`, which merges
the per-sample snapshots after all samples complete. `read-size-sweep.json`
gains the resulting payload as an additive `stream_telemetry_summary` key,
leaving the existing `randomize_order`, `read_sizes`, `rounds`, and `samples`
keys unchanged.

## Scenario driver (`benchmarks/profile_tee_hotpath.py`)

`benchmarks/profile_tee_hotpath.py` remains the public driver and module entry
point. It re-exports the stable API while the implementation is split across
supporting modules: scenario composition in
`benchmarks/tee_profile_scenarios.py`, configuration resolution and worker
command construction in `benchmarks/tee_profile_configuration.py`, plan and
sweep execution in `benchmarks/tee_profile_execution.py`, profiler
orchestration in `benchmarks/tee_profile_profilers.py`, stable JSON artefact
writing in `benchmarks/tee_profile_output.py`, and command-line interface
helpers in `benchmarks/tee_profile_driver.py`. `TeeProfileScenario` records a
resolved scenario: name, fixture path, stage count, mode, sink kind,
line-callback flag, backend, repeat count, read size, encoding, and error
handling. `TeeProfileDriverConfig` records fixture paths, output directory,
profiler choice, warm-up count, measured repeat count, `perf` frequency,
call-graph configuration, read sizes, sweep rounds, randomization order, and an
optional scenario name. `read_sizes` must be a non-empty tuple of positive,
unique integers and `rounds` must be at least one; the configuration also
validates the run counts, `perf` frequency, and non-blank `perf` call-graph
setting.

The default matrix is stable and ordered:

1. `echo-devnull-nocb-s1`
2. `echo-textblackhole-nocb-s1`
3. `echo-pty-nocb-s1`
4. `tee-devnull-nocb-s1`
5. `capture-devnull-nocb-s1`
6. `echo-devnull-cb-s1`
7. `echo-devnull-nocb-s4-python`
8. `echo-devnull-nocb-s4-rust`

The Rust scenario is conditional on `can_use_rust_backend()`, so pure-Python
installs omit `echo-devnull-nocb-s4-rust` from the plan before execution.

The driver exposes three CLI subcommands:

- `plan` emits a JSON plan with the resolved `worker_command` for each
  scenario.
- `run-scenario` runs the named scenario with warm-up executions followed by
  one measured run for each configured read size in each round, emitting
  `len(read_sizes) * rounds` result mappings.
- `run` executes the full matrix serially.

The profiling sweep controls are `--read-sizes`, a comma-separated list of
positive byte counts, and `--rounds`, the number of complete matrix passes.
`--randomize-order` shuffles the configured read-size order within each round;
the emitted plan and sweep artefact retain every requested size and round.

A read-size sweep also writes `read-size-sweep.json` under the scenario
directory, with an additive `stream_telemetry_summary` key that combines the
`stream_telemetry` of every completed sample. The existing `randomize_order`,
`read_sizes`, `rounds`, and `samples` keys are preserved; the aggregation
itself is documented under the worker section above.

Profiler modes are selected through `TeeProfileDriverConfig.profiler`. `none`
runs the worker directly and writes a note that profiler artefacts were not
generated. `perf` uses Linux `perf record`, then post-processes with
`perf report`, `perf script`, and `inferno-collapse-perf`. `py-spy` runs the
optional Python-first profiler and writes its raw output.

### Profiler adapter protocol

Profiler orchestration is decoupled from scenario execution through the
`ProfilerAdapter` protocol (defined in `benchmarks/tee_profile_profilers.py`).
Any object with a `run(scenario, *, scenario_dir, config)` method satisfies the
protocol. Three concrete adapters are provided:

<!-- markdownlint-disable MD013 -->

| Adapter class    | `profiler` value | Behaviour                                                                                                                                         |
| ---------------- | ---------------- | ------------------------------------------------------------------------------------------------------------------------------------------------- |
| `_NoneProfiler`  | `"none"`         | Runs the worker directly and writes `notes.txt` explaining that profiler artefacts were not generated.                                            |
| `_PerfProfiler`  | `"perf"`         | Records `perf.data`, generates `perf.report.txt` and `stacks.folded` via `inferno-collapse-perf`, and summarizes folded stacks to `summary.json`. |
| `_PySpyProfiler` | `"py-spy"`       | Records a raw `py-spy` trace to `pyspy.raw`.                                                                                                      |

<!-- markdownlint-enable MD013 -->

`_profiler_for(name)` is the factory that maps a `ProfilerName` literal to its
adapter. Adding a new profiler requires implementing the protocol and
registering it in `_profiler_for`.

### `TeeProfileScenario` semantics

`TeeProfileScenario` is a frozen dataclass representing one fully resolved
profiling scenario. Its fields are:

<!-- markdownlint-disable MD013 -->

| Field                 | Type           | Description                                                                     |
| --------------------- | -------------- | ------------------------------------------------------------------------------- |
| `name`                | `str`          | Unique scenario identifier, used as the sub-directory name under `output_dir`.  |
| `fixture_path`        | `pathlib.Path` | Path to the base64 fixture file replayed by the worker.                         |
| `stages`              | `int`          | Number of pipeline stages (1 = single stage, >1 = chained pass-through stages). |
| `mode`                | `TeeMode`      | Consumption mode: `"echo"`, `"capture"`, or `"tee"`.                            |
| `sink_kind`           | `SinkKind`     | Output sink variant used during execution.                                      |
| `with_line_callbacks` | `bool`         | Whether stdout-line observers are registered during the run.                    |
| `backend`             | `BackendName`  | Stream backend: `"auto"`, `"python"`, or `"rust"`.                              |
| `repeat_count`        | `int`          | Number of measured repetitions.                                                 |
| `read_size`           | `int`          | Stream read size in bytes used by this scenario.                                |

<!-- markdownlint-enable MD013 -->

`as_dict()` returns a JSON-serializable dictionary. `worker_config()` converts
the scenario into a `TeeProfileWorkerConfig`, optionally overriding
`repeat_count`.

### Worker configuration validation

`TeeProfileWorkerConfig.__post_init__` delegates validation to three private
methods:

- `_coerce_fixture_path` coerces `fixture_path` to `pathlib.Path` and raises
  `ValueError` if the path does not refer to an existing file.
- `_validate_numeric_bounds` raises `ValueError` if `stages < 1` or
  `repeat_count < 1`.
- `_validate_enum_fields` raises `ValueError` if `mode`, `sink_kind`, or
  `backend` are not members of the respective `_VALID_*` sets.

### Worker test suite layout

The worker test suite is split across focused modules so that each file covers
one boundary of behaviour:

- `cuprum/unittests/test_tee_profile_worker_core.py` covers parent-side consume
  hot-path execution, result accounting, and snapshotted worker output.
- `cuprum/unittests/test_tee_profile_worker_cli.py` covers CLI invocation, the
  JSON payload shape, and `TeeProfileWorkerConfig` validation errors.
- The `_EnvBackendSelector` concurrency coverage is itself split across two
  modules sharing a common support module, keeping each file's responsibility
  count within the cohesion budget:
  - `cuprum/unittests/test_tee_profile_worker_selector_reentrancy.py` — the
    `_BACKEND_LOCK` `RLock` reentrancy guarantee, plus same-thread re-entrant
    selector rejection, recovery, and the structured warning log (snapshot).
  - `cuprum/unittests/test_tee_profile_worker_concurrency.py` — concurrent
    `run_tee_profile_worker` race-freedom across backend pairs and
    `CUPRUM_STREAM_BACKEND` preservation under concurrent, interleaved access.
  - `cuprum/unittests/_tee_profile_concurrency_support.py` — the coordinating
    backend selectors and race harness, plus the timeout constants, worker
    plumbing, and the thread join/assert helper used by those tests.
  - `cuprum/unittests/_tee_profile_signalling_lock.py` — the instrumented
    `_SignallingRLock` wrapper that flags first-observed lock contention.
  - `cuprum/unittests/_tee_profile_backend_support.py` — backend-availability
    detection and the Hypothesis backend strategies/parametrization shared by
    the concurrency and reentrancy modules.
- `cuprum/unittests/test_tee_profile_worker_selector_metrics.py` covers the
  selector observability metrics (`lock_wait_seconds`,
  `reentrant_rejection_count`): their accumulation, thread-locality, reset per
  run, and presence in the worker result payload.

Keeping the concerns in separate files makes the coverage boundary explicit: a
change to command construction touches the core module, a change to the CLI
contract touches the CLI module, a change to backend locking or the selector
state machine touches one of the two concurrency modules (with shared
scaffolding in the support module), and a change to selector metrics touches
the metrics module.

### `_EnvBackendSelector` concurrency invariants

The two concurrency modules verify the `_EnvBackendSelector` state machine that
serializes process-local backend selection. The selector is backed by a
process-wide reentrant lock (`_BACKEND_LOCK`) and a thread-local reentrancy
guard; the tests assert the following invariants:

1. `_BACKEND_LOCK` is held for the full duration of the selection context.
2. `os.environ["CUPRUM_STREAM_BACKEND"]` is restored to its previous value on
   context exit.
3. Backend availability and dispatch caches are cleared on entry and on exit.
4. Same-thread reentrancy is rejected before any nested environment mutation.

These invariants mirror the state transitions a threading-level model checker
would explore. Candidate full model-checking routes include `pynusmv` and
translating the selector state machine to Promela for SPIN (Simple Promela
Interpreter). Full tool integration is out of scope; the explicit checkpoint
tests keep the observable states aligned with the model such tools would verify.

#### Hypothesis property-based generation

[Hypothesis](https://hypothesis.readthedocs.io/) generates the input domains
that fixed examples cannot cover exhaustively:

The root `conftest.py` disables Hypothesis's per-example deadline because these
properties assert correctness under shared-host scheduling. The suite-wide
pytest timeout remains the bound for hung tests; use an explicit marker only
when a generated test's bounded workload needs a longer whole-test budget.

- `test_nested_selector_rejects_generated_backend_pairs` draws an outer and an
  inner backend from the available set and asserts that same-thread nested
  entry always raises `ReentrantBackendSelectorError` before mutating backend
  state, regardless of which backend pair is generated.
- `test_generated_concurrent_workers_complete` draws a thread count (2–8) and a
  same-length sequence of backend selections, then runs one worker per backend
  concurrently and asserts every worker completes with `status == "ok"` and
  `exit_code == 0`.

The strategies sample only backends available in the current environment
(`_available_backend_names`), so pure-Python installs omit the Rust backend
from generated cases rather than skipping individual examples. Both generated
tests set `deadline=None` because real worker execution time is not a useful
signal for these properties, and suppress the `function_scoped_fixture` health
check because each example reuses the per-test `tmp_path` fixture.

#### Checkpointed interleaving tests

Property generation establishes that races do not occur across the input
domain; the checkpointed tests prove *why* by pinning a specific interleaving
that would expose a missing lock. They inject a coordinating backend selector
and a `_SignallingRLock` wrapper that signals when a blocking acquire first
observes contention, then drive two worker threads through a deterministic
schedule using `threading.Event` checkpoints:

- `test_concurrent_workers_preserve_backend_environment` holds the lock in the
  first ("python") worker while a second worker contends, and asserts the first
  worker's view of `CUPRUM_STREAM_BACKEND` stays pinned to `"python"`.
- `test_selector_interleaving_blocks_environment_observation_until_unlock`
  asserts the second worker cannot enter its context — and therefore cannot
  observe the environment — until the first worker releases the lock, yielding
  the serialized observation sequence `["python", None]`.

When changing `_EnvBackendSelector`, `_BACKEND_LOCK`, or the reentrancy guard,
run the two concurrency modules together:

```bash
uv run pytest cuprum/unittests/test_tee_profile_worker_selector_reentrancy.py \
  cuprum/unittests/test_tee_profile_worker_concurrency.py
```

## Rust availability probe stack

The Rust availability API uses a single source of truth:

- `cuprum.rust.is_rust_available()` is the public entry point and returns
  `cuprum._backend._check_rust_available()`.
- `_backend._check_rust_available()` is `functools.lru_cache(maxsize=1)` and
  short-circuits to `set_rust_availability_for_testing()` while an override is
  active; otherwise it delegates to the private `_rust_backend.is_available()`
  probe.
- `get_stream_backend()` reads the same cached resolver, so
  `CUPRUM_STREAM_BACKEND` dispatch and calls to `cuprum.is_rust_available()`
  stay aligned.
- Tests can force a deterministic result via
  `set_rust_availability_for_testing(is_available=...)`, which also clears the
  two relevant caches.

Keep tests that bypass `cuprum.is_rust_available()` focused on this private
layer, because `_rust_backend.is_available()` is an uncached import probe
without lifetime caching.

## Folded-stack summarizer (`benchmarks/summarize_folded.py`)

The folded-stack summarizer consumes one text file where each non-empty line
has the form `frame1;frame2 count`. Malformed lines, empty stacks, and
non-positive sample counts are ignored.

It writes a JSON summary with `total_samples`, `top_inclusive_frames`,
`top_leaf_frames`, and `top_stacks`. Frame entries include inclusive samples,
leaf samples, normalized percentages, and example stacks, while stack entries
record sample counts and percentages.

Inclusive frame accounting counts each distinct frame name **once per stack**,
regardless of how many times it appears in that stack (for example, through
recursion or inlined duplicate symbols). This matches the convention used by
most sampling profilers: a recursive frame inflates the wall-time cost of the
leaf, not the inclusive tally of every caller on the path.

## Construction-share classification (roadmap 5.2.1)

Roadmap item 5.2.1's gate is reproduced with
`benchmarks/summarize_line_event_profile.py`, which classifies one py-spy raw
capture against a rule set:

```bash
python -m benchmarks.summarize_line_event_profile <stacks.folded> \
  --rules <rules.json> --output <out.json>
```

`--output` is required; the result document is written there as well as
printed. Exit status 0 means the share is within the limit, 1 that it is above
it, and 2 that the input was malformed, insufficient, or contained unresolved
frames. A control capture is expected to exit 1. The committed rule set is
`docs/profiling/5-2-1-line-event-emission/classifier-rules.json`, and committed
inputs and results live beside it under
`docs/profiling/5-2-1-line-event-emission/`; the 2 GiB fixtures are
deliberately kept in the gitignored `dist/`.

The limit applies to `N/D`. `D` is the weighted samples of stacks containing
`_consume_stream_with_lines`; `N` is those that also contain a matched
construction frame, counted once per stack. The limit constant is
`CONSTRUCTION_SHARE_LIMIT_PERCENT` in
`benchmarks/_line_event_profile_classifier.py`.

**The metric is structurally non-monotonic, and that is a property to design
around rather than a defect to fix.** 100% of the numerator sits inside the
retained generated `ExecEvent.__init__`, so an optimization that removes work
*outside* the constructor lowers `D` while holding `N`, and therefore
**raises** the share. A higher share after a successful optimization is this
metric's known behaviour, not a regression; judge such work by the per-frame
contributions the classifier reports instead. The 5.2.1 measurement records the
case concretely, and item 5.2.2 has since measured it: removing the per-line
`inspect.isawaitable` call moved the share from a control median of 28.1409% to
a candidate median of 29.3436%, a rise of 1.2027 points, while the detector's
sampled weight fell to zero in every candidate capture. See
[the 5.2.1 evidence](tee-hotpath-line-event-emission-5-2-1.md) and
[the 5.2.2 evidence](tee-hotpath-observe-hook-dispatch-5-2-2.md).

## Cargo cache snapshots

[ADR-0029](adrs/adr-0029-shared-build-resources-and-prepared-cargo-state.md)
records the decision to prepare content-keyed read-only snapshots before timed
work, give each run private writable state, record preparation separately from
the workload, and retain redacted diagnostics.

Build routes that use `scripts/cargo_state.py` prepare a cache snapshot, then
copy it into a writable `CARGO_HOME` owned by that run. `make test-rust` invokes
`scripts.prepare_cargo_state` before its test commands, uses a persistent
target directory keyed by toolchain and Rust flags, and passes `--frozen` with
`CARGO_NET_OFFLINE=true`; it records dependency preparation and workload time
separately. `make test` runs `test-python` before `test-rust`, so their sibling
build workloads cannot overlap under parallel Make. The pytest session fixture
shares one copied home within an invocation and xdist worker; the boundary
harness prepares one for each run. The snapshot seeds registry indexes, Cargo
git databases, and only those registry `.crate` archives whose package names
and versions appear in the workspace lockfile. Filtering the archives during
seeding means staging never needs room for the caller's whole download history;
a prune after locked fetch retains the same selection as a defensive final
pass. Registry indexes and Git databases remain copied as cache metadata. Cargo
configuration and credentials are copied into staging for the locked fetch
only; neither is retained by a published snapshot. Each run home receives the
caller's configuration as it stands when that home is created, and never its
credentials. Applying current settings per run keeps a reused snapshot from
pinning stale options such as `build.rustc-wrapper`, source replacement, or
linkage choices, and it is why the snapshot key does not hash configuration the
snapshot no longer captures. Locked fetch materializes the sources and
checkouts selected by the current lockfile, without copying stale extracted
versions from the caller's cache. Copies contain ordinary files, not links to
the snapshot or caller cache. Snapshot preparation and copying are recorded as
dependency-preparation time; current packaging and doctest timeout marks remain
finite end-to-end bounds and include any compiler-admission wait inside Cargo.
The packaging frontend watchdog defaults to 180 seconds for uv and 3600 seconds
for Maturin, whose cold target compiles the native extension; either can be
raised with `CUPRUM_PACKAGING_BUILD_TIMEOUT` when a runner needs more queue
headroom, and the override never lowers a backend below its default. A cold
Maturin wheel build measured 163 seconds on a loaded developer host on
2026-10-30, but a gate run then waited behind 67 and then 123
compiler-admission requests and overran a 600-second bound. Because the
coordinator exposes no workload lease, the native watchdog stays at the finite
end-to-end bound inherited from the pre-factory contract rather than at the
measured workload. The packaging consumer mark is derived from the largest
frontend bound with a 60-second margin. This timeout remains an end-to-end
watchdog, not an execution-only budget. The snapshot key follows the Cargo
lockfile, toolchain, Cargo version, and runner scope. Do not hand the snapshot
itself to Cargo: Cargo coordinates cache access only within one home, and
offline mode does not remove those locks. `CARGO_BUILD_JOBS` remains
caller-owned. CPU, memory, and the host-wide compiler-admission limit remain
separate resource constraints.

Target directories are keyed by build configuration: the route, toolchain
fragment, Rust flags, and doctest Rustdoc flags all enter the key, so two
incompatible configurations never share one. Configurations that do share a
directory run in sequence within a single recipe, and Cargo's own
target-directory lock arbitrates that intentional sharing. No repository-local
target-directory ownership lock is added in front of it. Such a lock would only
put a second queue ahead of the one Cargo already takes inside the same
invocation, so it could not shorten the wait, and its expiry could not be
reported as an allocation failure while Cargo's own lock was still held by
another run. Only the external coordinator could bound that wait, and its
contract exposes no workload lease.

Snapshots remain in the per-user cache under their content keys. Remove an
unneeded snapshot only when no preparation or run-home copy is active, first
restoring its write permissions with `make_tree_writable` from
`scripts/cargo_cache_tree.py`. An automatic age-based pruner would need to
coordinate with active copies so it cannot delete a snapshot being read.

The measured packaging and doctest command durations currently include any wait
inside Cargo for compiler admission. The external coordinator has no parent
workload lease, so those invocation times are not execution-only budgets. Keep
finite end-to-end watchdogs, but do not treat their durations as the workload
budget after resource waits are removed.

## External compiler admission contract

The installed mechanism is the compiler-wrapper contract documented by
[`leynos/dev-env-rocky` revision `dc870c5`](https://github.com/leynos/dev-env-rocky/tree/dc870c553505778d263bfbaea0535223a4e3dfc3/python/build_limits/README.md),
in particular its adapter guide and
[ADR 011](https://github.com/leynos/dev-env-rocky/blob/dc870c553505778d263bfbaea0535223a4e3dfc3/docs/adr-011-sccache-under-compile-admission.md).
`RUSTC_WRAPPER` submits one rustc invocation to the owner's supervisor. A
guildmaster token accounts for that invocation's transient compiler scope;
`build-limits-status` reports capacity, held tokens, queued requests, and
running groups. The supervisor owns scope creation, cancellation, and token
release, retaining a token until the scope is empty and any sccache work is
accounted for. Nested compiler wrappers detect an admitted scope through
`/proc/self/cgroup` and execute directly within it.

This contract does not expose a lease for an outer Cargo or test workload. Its
300-second unavailable setting bounds connecting to the supervisor, but the
adapter drops that deadline after the supervisor reports `Queued`; queue wait
has no finite limit. The installed commands are the rustc and rustdoc wrappers,
status, recovery, and metrics tools. They do not provide a bounded top-level
Cargo acquisition with a distinct expiry result. The token count bounds
concurrent compiler scopes, not host CPU or memory, and it does not bound
Cargo's caller-selected internal parallelism. Until the shared coordinator
exposes a documented workload lease with bounded acquisition and
cancellation-owned release, Cuprum cannot safely bind Make's top-level test
workloads to that lease. A repository-local lock would create a second queue
and is not a valid substitute. Cuprum therefore uses this external boundary
unchanged;
[ADR-0029](adrs/adr-0029-shared-build-resources-and-prepared-cargo-state.md)
records why a local admission queue was rejected, that admission waits still
count against the end-to-end watchdogs, and that a top-level workload lease is
follow-up work tracked in issue #694.

## Makefile tooling changes

On POSIX platforms, `LOCAL_TOOL_ENV` prepends `~/.local/bin` and `~/.bun/bin` to
`PATH` for `uv` and tool-discovery recipes only. This supports non-interactive
Continuous Integration/Continuous Delivery (CI/CD) hook environments without
globally shadowing system tools for unrelated Makefile workflows.

On Windows, `make` sees `OS=Windows_NT` and leaves `LOCAL_TOOL_ENV` empty. Git
Bash discovers commands with colon-separated paths, whereas the Windows PATH
installed by `setup-uv` uses semicolons; reconstructing it with the POSIX
prefix would hide `uv`. Leaving the environment untouched preserves the path
that `setup-uv` supplied. `UV_RUN_ENV` still adds the repository-local `uv`
cache and tool directories on both platforms.

### Worktree environment ownership

Cuprum keeps one persistent uv project environment at `.venv` in each worktree.
Independent Make gates can otherwise run at the same time: one gate may run
`uv venv --clear`, `uv sync`, or `uv run`, which can replace the environment,
while another runs pytest, resolves the maturin module, or imports the native
extension.
[ADR-035](adrs/adr-0035-serialize-worktree-project-environment-access.md)
records why the repository keeps the persistent environment and serializes
access instead of giving each gate an ephemeral one.

The ownership model is:

- **One lock per canonical worktree.** The launcher takes an exclusive
  advisory lock on `.cache/cuprum-environment.lock`, which is Git-ignored,
  outside `.venv`, and not removed by `make clean`. The lock file stays in
  place after release; deleting it while a gate owns it splits the lock domain.
- **One active environment operation.** The lock is held from before the first
  access until the guarded command and its environment-using descendants have
  stopped. Dependent commands that must agree, such as `typecheck`'s sync and
  inspection, `develop`'s ensurepip and maturin install, and parity's
  interpreter probe and Cargo run, share one ownership period. A gap between
  separate operations is not reserved: a multi-step sequence that depends on
  retained state between commands, such as `develop` followed by
  `test-extension`, needs an exclusive checkout. On POSIX the launcher execs
  and the inherited descriptor covers the command's process tree; a descendant
  that closes every inherited descriptor is outside that guarantee. On Windows
  the parent holds the descriptor while the foreground command runs. The child
  starts suspended, joins a job object carrying
  `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, and is resumed, so it cannot spawn a
  descendant before the job owns it and a hard-killed launcher ends the job's
  remaining members when its handle closes. A normal exit drains the job, and
  an interruption terminates it; both drain by reading the job's active-process
  accounting, bounded at 120 seconds. If the drain expires on a normal exit,
  the launcher terminates the remaining members and releases the lock only
  after the termination. A known build daemon, such as the MSVC PDB server that
  waits ten idle minutes or the Visual C++ telemetry helper, preserves the
  command's status; any other member fails the run because its work may have
  been cut short. If termination cannot be confirmed, the launcher fails and
  reports the members; the termination was already requested and kill-on-close
  reissues it when the last handle closes, so no member can continue user-mode
  work, but the unconfirmed drain is reported rather than hidden. If the job
  object cannot be created or assigned, the launcher terminates the suspended
  child and exits with status 1 without running the command. The `taskkill /T`
  and direct-child fallback applies when an interruption cannot terminate an
  owned job, and reports that cleanup was not confirmed. A child that cannot be
  resumed is terminated and fails the run the same way, because the command
  never started. A descendant that survives a failed `taskkill` fallback is
  ended by the job's kill-on-close limit when the launcher closes its handle; a
  host where the job cannot be established never runs the child at all.
- **Independent worktrees.** The lock path is derived from the worktree root,
  so two checkouts do not block each other.
- **Reentrancy.** The launcher exports `CUPRUM_ENVIRONMENT_LOCK_HELD` with the
  canonical lock identity, the holder pid, and the inherited descriptor. A
  descendant that kept the descriptor re-enters only when it still names the
  lock file and holds its lock; adoption joins a newest-first recorded ancestry
  and republishes the marker, so parent and sibling markers still match through
  a live owner. A descendant that closed the descriptor (Python's `close_fds`
  default) falls back to any live recorded owner, which keeps the nested-Make
  contract tests deadlock-free. A descriptor-less descendant that outlives its
  owner is the documented descriptor-lifetime limitation; one that kept the
  descriptor cannot enter a lock another gate owns.
- **Fail-closed redirection.** A guarded uv command may not select another
  project environment, project, working directory, or active virtual
  environment through `UV_PROJECT_ENVIRONMENT`, `UV_PROJECT`, `UV_WORKING_DIR`,
  `--project`, `--directory`, or `--active` with a foreign `VIRTUAL_ENV`. The
  refusal happens before acquisition and exits with status
  78. `UV_PYTHON`, `--python`, `--frozen`, `--locked`, `--no-sync`,
  `--no-project`, `--isolated`, and `--script` are supported. The scan covers
  uv's child arguments too, because the guard cannot tell a child's option from
  uv's without reimplementing uv's parser; pass a child's own `--project` or
  `--directory` after `--`. Grouped recipes pass `--grouped` because their
  program is a shell script that invokes uv itself; the environment and
  working-directory checks still apply, while the script text is not scanned as
  uv argv.
- **Bounded wait.** A contender waits 3,600 seconds by default, printing one
  contention diagnostic that names the recorded holder by pid and program name,
  never its argument values. An exhausted bound exits with status 75 before the
  guarded command starts. `--try` attempts once and exits 75 when the lock is
  held.

The implementation is a set of standard-library modules: the launcher
`scripts/environment_lock.py`, the redirection policy in
`scripts/environment_lock_policy.py`, the shared request value objects in
`scripts/environment_lock_request.py`, the lock backend in
`scripts/environment_lock_backend.py`, the injectable execution seams in
`scripts/environment_lock_execution.py`, the holder record in
`scripts/environment_lock_holder.py`, the re-entry decision in
`scripts/environment_lock_marker.py`, the Win32 binding in
`scripts/environment_lock_win32.py`, the Windows job lifecycle in
`scripts/environment_lock_windows.py`, and the Windows supervision path in
`scripts/environment_lock_supervise.py`. The launcher resolves the siblings
through the `scripts` namespace and re-exports the names its contracts use, as
does the policy module for its request objects; this narrow bootstrap facade
keeps each contract's import stable while the definitions live in one owning
module. All of them run under a host interpreter (`python3` on POSIX, `python`
on Windows) and must not import `cuprum`, `tests`, or a third-party package,
because they load before the protected environment is available.

#### Local invocation rules

Run repository gates through Make. `GUARDED_UV` expands to the launcher plus
`$(UV)`, and every command-position uv operation in the `Makefile` uses it,
including `.venv`, `build`, `develop`, `typecheck`, the test and benchmark
routes, the tool routes, and `clean`'s removal of `.venv`. `build-release` runs
`python -m build` under `$(UV_GUARD)` as well, because an activated `.venv`
would otherwise supply the interpreter that consumes the environment. Do not
bypass `$(GUARDED_UV)` by invoking `uv`, `.venv/bin/python`, or a uv-shebang
helper directly while a gate is running; those operations are outside the
guarantee. If a helper must run directly, make the worktree importable and run
it under the launcher:

```sh
PYTHONPATH="$PWD" python3 scripts/environment_lock.py --worktree "$PWD" -- \
    uv run --script <script>
```

`PYTHONPATH` reaches the helper, so a helper that imports `scripts.*` resolves
the package even when its script environment is fresh.

`test-boundary-parity` wraps its Cargo run in `$(UV_GUARD)` because the parity
tests launch the project interpreter; the lock covers the whole run, not just
the interpreter lookup.

`make clean` takes the lock before removing `.venv`, so it cannot delete the
environment under a running gate. A clean that waits is queued, not hung.

#### Hosted invocation rules

Each hosted job normally owns an exclusive checkout, so contention usually does
not arise there. The model still applies: repository-owned direct project uv
steps call the launcher explicitly. `ci.yml` wraps the project-interpreter
verification and the Loom smoke steps and the benchmark-ratchet script
invocations; `macos-lifecycle.yml`, `rust-boundaries.yml`, and `loom.yml` wrap
their direct `uv sync`, `uv run`, and `uv run pytest` steps. The shared
coverage and mutation workflows own their checkouts and environments. The
mutation workflow runs its helper scripts through `uv run --script`; under local
`act` emulation its change-detection step points `UV_PROJECT_ENVIRONMENT` at
`/tmp/uv-project`, while a hosted run relies on its own checkout as the
isolation boundary rather than on that variable. The later mutation step uses
the act checkout's environment, so a local mutation run must use an exclusive
checkout.

Wheel verification in `build-wheels.yml` uses a `mktemp` directory with a
cleanup trap instead of creating `.venv` or `.venv-newest` in the checkout.
`uv tool install`, `uv build`, and `uv run --script` routes that use an
environment of their own remain independent.

#### Property and state-machine evidence

`tests/test_ci_environment_lock_property_contract.py` generates uv argv and
environment forms against the redirection policy, and
`tests/test_ci_environment_lock_state_machine_contract.py` runs a Hypothesis
state machine over real advisory locks held on separate descriptors; that
module also proves the typed `probe_lock` result distinguishes a free lock, a
held lock, and an unreadable path. Both use Hypothesis's default profile and
seed policy; no custom profile or example database is committed. A failure
prints a `Falsifying example` and, when the database is enabled, a
`@reproduce_failure` blob; replay it by rerunning the test, or pass
`--hypothesis-seed=<seed>` (or set `HYPOTHESIS_PROFILE`) to reproduce the
reported run. The fixed tables in the policy and behaviour modules remain the
readable regression cases.

#### Remaining limitations

- A hard kill releases the advisory lock when the owning descriptor closes. A
  descendant that closes every inherited descriptor and outlives the owner is
  outside the guarantee.
- Network or emulated filesystems that do not implement advisory locks are
  outside the guarantee. Local CI checkouts are in scope.
- Invoking a uv-shebang helper in `scripts/` directly, outside Make or the
  launcher, bypasses the lock.
- Routing tool-only uv commands through the same lock serializes more work than
  strictly necessary. The conservative choice keeps one invariant and one
  contract.
- The lock does not protect unrelated shared outputs such as the repository's
  Cargo caches or lint caches; those keep their own ownership rules.

## Rust error taxonomy (`PumpError`)

The `cuprum-streams` crate reports stream pump and consume failures through one
semantic error enum, `PumpError` (`rust/cuprum-streams/src/errors.rs`), derived
with `thiserror`:

- `LengthOverflow` — an integer length conversion overflowed its target
  type ("impossible" on supported platforms, kept observable rather than
  silently truncating).
- `BufferRangeExceeded` — a computed range exceeded the backing buffer.
- `BufferAllocationFailed` — the scratch buffer or output append could not be
  allocated. The stream loops reserve fallibly because `vec![0_u8; len]` aborts
  the process on allocation failure instead of unwinding, which would take an
  embedding interpreter down with it.
- `DecoderStalled` — the incremental UTF-8 decoder returned full output without
  consuming input or producing output. Its stable message is "incremental UTF-8
  decoder made no progress", and it maps to a plain `OSError`; the wrapper
  emits a bounded `decoder_stalled` error event before returning it.
- `Io(io::Error)` — an operating-system I/O failure (transparent wrapper).

Conversion to a Python exception happens in exactly one place,
`From<RustStreamError> for PyErr` in `rust/cuprum-rust/src/errors.rs`, which the
`?` operator and `map_err(PyErr::from)` both reach from
`stream_pyfunctions.rs`. That impl splits the two error domains — argument
failures become `ValueError`, and the `Stream` arm delegates to the private
`pump_error_to_py_err`. Every non-`Io` variant surfaces as a plain `OSError`
carrying the stable message from `PumpError::py_os_error_message`. The
non-fatal write classification (broken pipe / connection reset) lives on the
enum as `PumpError::is_nonfatal_write`, replacing the free function the splice
and read/write paths previously shared. New failure conditions get a variant
here rather than a stringly-typed `io::Error::other(...)`.

### Preserving the operating-system error code

The tested POSIX `Io` path needs care, because PyO3's own
`From<io::Error> for PyErr` loses the number. It selects the exception *type*
from `io::ErrorKind` and then constructs it with a single argument, the error's
`Display` string — and Python populates `OSError.errno` and `OSError.strerror`
only when it receives **two or more** arguments. The number therefore survived
in the message text and nowhere a caller could branch on, forcing callers to
parse English to tell `EBADF` from `EPIPE`. This was issue `#265`;
`io_error_to_py_err` now handles it.

On POSIX, `raw_os_error` is an `errno`, and the two-argument form
`OSError(code, strerror)` exposes that code to Python. The platform-specific
construction is selected by `os_error_to_py_err`.

Two details are worth knowing before changing this code. First, `io::Error`
renders a raw OS error as `"{strerror} (os error {code})"`, so the suffix is
stripped before it becomes `strerror` — otherwise the number appears twice, as
`"[Errno 9] Bad file descriptor (os error 9)"`. `strip_os_error_suffix` is
anchored to *this* error's own code so it can never truncate a message
belonging to a different one; three proptests pin that. Second, an `io::Error`
with no `raw_os_error` — one synthesized in Rust rather than returned by a
syscall — has no number to preserve, so PyO3's `ErrorKind` mapping remains the
best available and is used unchanged.

`cuprum/unittests/test_rust_errno.py` covers POSIX error conversion. The
Windows module `test_rust_errno_windows.py` checks that pump still rejects raw
handles and that consume rejects a descriptor outside the CRT's range with a
`ValueError` before the CRT is called. Its `OSError.errno` assertion covers the
binary-mode setup helper, not native consume.

The POSIX conversion is tested natively; the Windows integration test exercises
a different boundary, so a green run does not establish conversion coverage on
both platforms:

- **POSIX** — the cases run natively on Linux whenever the extension is built,
  so a local `make develop` followed by `make test-extension` executes them.
  `cuprum/unittests/test_rust_errno.py` is one of the `EXTENSION_TEST_TARGETS`,
  so CI's `extension-tests` job runs them with
  `CUPRUM_REQUIRE_RUST_EXTENSION=1`: a build that never produced the extension
  fails rather than skipping quietly (`#258`).
  `cuprum/unittests/test_native_pump_early_close_release_extension.py` is
  another: it recovers the `#822` regression through the real wheel, so a run
  that quietly fell back to the Python pump — and therefore passed — would be
  indistinguishable from the native path without it.

- **Windows** — the `CI` workflow's `extension-tests-windows` job builds the
  extension and runs the extension-gated modules on `windows-2022`. This is
  deliberately not the full suite because of the `#124` interpreter-abort
  constraint; it executes `test_rust_errno_windows.py` and the consume parity
  suites. Reproduce the native check from a Windows checkout with:

  ```bash
  make develop
  make test-extension
  ```

The wheel build is a plain `maturin build`, so it compiles the Windows arm
without `-D warnings`. It therefore catches a Windows arm that fails to
compile, and only that. Warn-level regressions pass it — and the cheapest way
to introduce one is to gate a helper on `#[cfg(unix)]` incorrectly, which makes
it dead code on Windows rather than a compile error. `make lint-windows` closes
that gap by running Clippy for the Windows target with the same `-D warnings`
posture the host gate uses:

```bash
rustup target add x86_64-pc-windows-msvc
make lint-windows
```

No Windows machine is needed: Clippy type-checks without linking, so the target
standard library is sufficient. `PYO3_CROSS_PYTHON_VERSION` is required and the
Makefile sets it, because PyO3 cannot probe an interpreter for the target
platform and so the ABI version has to be stated explicitly; keep the
`WINDOWS_PYTHON_VERSION` variable in step with the `python-version` the Windows
wheel job builds against.

`make lint-windows` is deliberately not part of `make lint`. It hard-fails when
the target standard library is absent rather than skipping, and requiring every
contributor to install a second standard library before any lint run is a poor
trade for a check this narrow. CI's `lint-test` job installs the target and
runs it on every pull request, which is where it has to hold.

This is the only check in the repository that reads the `#[cfg(windows)]`
branches with warnings denied. A doctest cannot substitute for it: rustdoc
compiles doctests for the host target, so on a Linux runner it selects the Unix
stream module and does not compile the Windows module. The Windows exports are
in `stream_pyfunctions_windows.rs`, selected by `#[cfg(windows)]` at
`rust/cuprum-rust/src/lib.rs:87-94`, so Linux coverage excludes those lines.

## Rust FD-borrow ownership contract

On Unix, the PyO3 pump and consume paths
(`rust/cuprum-rust/src/stream_pyfunctions.rs:50-69,88-101`) sort each
descriptor they touch into a *borrowed* or a *consumed* role. `pump_stream`
borrows its reader and consumes its writer; `consume_stream` borrows its reader
and takes no writer at all. On Unix, the unsafe raw-reader constructor
`cuprum_native_io::borrow_reader` is called only at this PyO3 integration
boundary. The safe `cuprum_native_io::borrow` API returns a lifetime-bound OS
borrow; `cuprum-streams` receives typed `AsStream` values and cannot
reconstruct a resource from an integer. The native crate's
`with_retained_owner` kernel is used by the Windows `cap_std::fs::File` adapter
to keep a temporary reconstructed owner from closing a caller-owned handle
across normal return, error, or real unwind.

Windows synchronous I/O has an additional requirement: the handle must support
blocking `ReadFile` and `WriteFile` semantics and must not have been opened with
`FILE_FLAG_OVERLAPPED`. `SynchronousBorrowedStream` represents that
capability, while `SynchronousOwnedStream` can lend it safely; the native
adapter accepts the borrowed capability rather than a generic handle. Win32
documents no way to query this mode from a bare handle, so
`SynchronousBorrowedStream::new_unchecked` is the audited unsafe construction
path and its caller must establish the mode at creation, duplication, or
handoff. `synchronous_pipe` is the safe construction path for Cuprum-created
anonymous pipes, whose `CreatePipe` endpoints have synchronous semantics. These
APIs and the adapter are in
`rust/cuprum-native-io/src/windows.rs:16-59,91-105,182-237`; the foreign-handle
obligations are recorded by `borrow_reader` and `adopt_writer` in
`rust/cuprum-native-io/src/lib.rs:76-129`.

On Unix, the private `stream_pyfunctions::run_stream_operation` helper is
limited to the two PyO3 stream exports. It owns their shared buffer validation,
reader descriptor preparation, GIL release, and the typed `RustStreamError`
conversion; the pump export alone prepares its ownership-consuming writer and
both exports supply their stream operation. The helper wraps a stream failure as
`RustStreamError::Stream` and reaches Python through `map_err(PyErr::from)`;
the classification a caller branches on is decided by the single
`From<RustStreamError> for PyErr` implementation in
`rust/cuprum-rust/src/errors.rs`. That implementation also maps
`InvalidBufferSize` and `InvalidDescriptor`, keeping argument and stream
failures separate from the call sites. Do not reuse the helper outside this
Unix FFI adapter boundary or move writer ownership into it, because that would
blur the distinct borrow-versus-consume contract.

This supersedes an earlier pattern that reconstructed the handle and called
`std::mem::forget` after the inner operation returned. Because a panic unwinds
past the trailing `forget`, that pattern dropped — and therefore closed — the
caller-owned descriptor on the unwind path, exposing the Python transport to a
double close of the same FD (the `#125` panic-unwind hazard). The borrowed
reader path now constructs a lifetime-bound `BorrowedStream` directly. The
Windows adapter uses `ManuallyDrop` through `with_retained_owner`; the real
`catch_unwind` tests cover that retention path.

On Unix, there is deliberately no borrowed *writer* variant. The writer FD
handed to `pump_stream` is consumed: it must close on drop — including during
unwinding — so downstream readers observe EOF. The Unix PyO3 boundary calls the
unsafe `cuprum_native_io::adopt_writer` only after Python has transferred a
unique resource. `cuprum_native_io::with_owned_writer` then owns the drop scope
and gives its callback only an immutable reference to the writer. This prevents
callback code from replacing or moving the actual owned resource out of the
scope. The normal path explicitly drops the writer after the callback; unwind
relies on automatic RAII. Reserve `cuprum_native_io::borrow` for resources
whose ownership stays with the caller. Unix Python callers must therefore fully
relinquish the writer descriptor supplied to `pump_stream`/`rust_pump_stream`.
The Unix pipeline caller passes worker-owned duplicates of both asyncio
transport descriptors: asyncio keeps and closes the originals, Rust borrows the
reader duplicate without closing it, and Rust closes the received writer
duplicate on drop to signal EOF. The Python hand-off owner closes the reader
duplicate after the worker settles. The two descriptor numbers in each pair
must never be shared between those owners. For this Unix hand-off, the helper's
safety contract obliges the caller to guarantee each descriptor is valid and
open for the duration of the call and that ownership remains with the caller;
in return the helper guarantees it never closes the borrowed reader descriptor.

The Windows PyO3 pump rejects raw handles because those integers do not
establish the synchronous-I/O capability. It consumes and closes its
transferred writer on rejection;
`rust/cuprum-rust/src/stream_pyfunctions_windows.rs:10-19,36-52` implements
that boundary, and `cuprum/unittests/test_rust_errno_windows.py` checks
rejection and writer closure. Windows consume instead accepts a CRT descriptor,
which Python duplicates and sets to binary mode before the native `_read` path;
the Rust borrow lasts only for the detached call. The Python pipeline
dispatcher still declines Windows asyncio subprocess-pipe handles with
`platform_unsupported`: `ProactorEventLoop` uses overlapped handles, which do
not satisfy the synchronous adapter's precondition. That fallback remains the
policy until an overlapped-I/O implementation is designed.

The contract is checked at two levels, which are deliberately not
interchangeable. `rust/cuprum-native-io/src/ownership_tests.rs` holds the
integration-level regression tests: they open *real* descriptors, run the
helper both normally and through a panicking operation, and assert the borrowed
FD is still open afterwards. That is the only place actual `close(2)` behaviour
is exercised, and it stays the authority on it. Alongside them,
`rust/cuprum-native-io/src/fd_ownership_kani_proofs.rs` carries the historical
bounded close-count model proof. The current production drop and progress
proofs are in `rust/cuprum-native-io/src/kani_proofs.rs`: a borrowed reader is
retained, an owned writer is dropped once, and checked counts reject invalid
external progress.

Kani does not interpret I/O, so the proof cannot use real descriptors. The
historical model in `rust/cuprum-native-io/src/fd_ownership_model.rs` remains
provenance for the earlier close-count proof, while the current production
ownership proof exercises `with_owned_writer` and the shared
`memory::with_retained_owner` kernel. Neither model observes an OS close. The
historical model is gated `#[cfg(any(test, kani))]`, so `make test` exercises
it as ordinary unit tests too — where `ModelFd` records a close on drop instead
of issuing one. The `ManuallyDrop` wrapper, the closure call, and the
early-exit edge are all real Rust, so Rust's own drop elaboration decides the
outcome rather than any handwritten accounting. The model covers only its
explicit `Normal` and `Error` outcomes; it does not simulate panic unwind. Real
`catch_unwind` native tests remain authoritative for that path and for OS close
effects. Being a bounded model checker, Kani establishes its claims over an
explicitly bounded state space rather than for all executions. The final fault
run passed its controls and detected the historical trailing-`mem::forget`,
invalid-prefix-bound, incorrect-accounting, and leaked-writer mutations; the
archived results and exact command are recorded in the boundary verification
document. Active verification tracking and the distinction between model
evidence and real OS effects lives in
[Rust boundary verification](rust-boundary-verification.md) and issue `#89`.

### Const accessors in the test and Kani ownership model

`CloseLog` in `rust/cuprum-native-io/src/fd_ownership_model.rs` counts modelled
closes for the bounded model, and its accessor is
`const fn closes(self) -> u32`. Both details of that signature follow from the
Rust 1.87 floor under which it was written rather than from an ownership
decision.

The workspace denies `missing_const_for_fn`, so an accessor with no reason to
run at runtime must be `const`. `Cell::get` is not const-stable on 1.87; the
compiler reports that `Cell::<T>::get` is not yet stable as a const fn.
`Cell::into_inner` is const-stable, and it consumes the cell, so reaching it
requires taking `self` by value. The consuming receiver is therefore what keeps
the accessor `const` on that toolchain. Rust 1.88 makes `Cell::get`
const-stable, so the consuming shape is now a conservative carry-over; it
remains valid and keeps every existing call site unchanged. It is not a new
ownership rule: `CloseLog` stays `pub(crate)` inside a
`#[cfg(any(test, kani))]` module, and each caller reads the log once as its
final use, so the model's unit tests and `fd_ownership_kani_proofs.rs` keep
their existing call sites. This remains an internal test-and-proof helper
rather than a supported API.

The pump helpers `step` and `apply_write` in
`rust/cuprum-streams/src/pump_machine.rs` take `const fn` for the same lint
reason. `const` qualifies how a function may be called, not who may call it, so
neither helper widens its visibility and the pump contract is unchanged. The
compile-fail doctests on the `mod pump_machine` declaration in
`rust/cuprum-streams/src/lib.rs` still pin the encapsulation boundary: each
fails if its item is widened, even to `pub(crate)`.

### Native boundary verification

The boundary checks have dedicated Makefile targets so the normal Rust
toolchain and the verifier toolchains remain separate:

```bash
make boundary-test
make boundary-verus
make boundary-kani
make boundary-miri
make boundary-contract
make boundary-faults
```

`make boundary-contract` confirms the safe targets reject unsafe Rust, and
`make boundary-faults` requires the verification harnesses to detect deliberate
faults.

The external-source symlink test builds nothing. It keeps two real Cargo
metadata calls, each bounded by `CARGO_METADATA_TIMEOUT_SECONDS`, and records
the boundary verifier's compile call through a seam. See
[Boundary harness compile tier](coverage-timeout-tiers.md#boundary-harness-compile-tier).

CI installs the checksum-verified prebuilt tools through the shared
`leynos/shared-actions/.github/actions/install-prover-tools` action, pinned by
full SHA. Cuprum keeps no installer of its own; the installers and their
download tests are owned upstream in `leynos/rust-prover-tools`. Verus uses Rust
`1.98.0`, Verus `0.2026.09.06.8dea4a2`, and a separately installed prebuilt Z3
`4.16.0`. Kani uses `0.67.0` with compiler
`rustc 1.93.0-nightly (53732d5e0 2025-11-20)` and CBMC `6.8.0`; Miri uses
`nightly-2026-08-07` with `rustc 1.99.0-nightly (84b36a78a 2026-08-06)`. The
Verus input is regenerated from the production progress kernels on every run.
The final-source progress proof verifies two functions with zero errors,
recorded in `/tmp/issue379-round24-verus.log`, while direct assessment of the
unchanged production `adopt_writer` fails on unsupported `OwnedFd` and
`FromRawFd::from_raw_fd` representations; see
`/tmp/issue379-verus-resource-assessment.log`. The installer succeeds in
fetching and validating the pinned Verus and Kani binary caches. Current proof
status, bounds, excluded targets, and trusted assumptions are recorded in
[Rust boundary verification](rust-boundary-verification.md); a tool that is not
available or compatible is a blocker rather than a passing skip.

The final native Kani boundary run passed 7 harnesses with 0 failures in
`/tmp/issue379-round27-kani-native.log`. The current safe-policy set is the six
pump-machine harnesses in
`rust/cuprum-streams/src/pump_machine_kani_proofs.rs`. The six decoder
harnesses in the deleted `utf8_kani_proofs.rs` were historical evidence for
Cuprum's former custom decoder and are not proofs of `encoding_rs`. The native
ownership proofs enumerate two exits; the repeated-borrow harness restricts
borrows to three and uses `#[kani::unwind(4)]`. Production progress proofs use
symbolic `usize` count/capacity and `u64` total/remaining/written values. Safe
pump proofs use symbolic `PumpState`, `usize` read lengths, and `u64` write
counts; the three-step proof uses `#[kani::unwind(4)]`. These are bounded
results, not an unbounded proof and not a complexity proof; the native scaling
regression in `rust/cuprum-streams/src/utf8_scaling_tests.rs` protects the
linear-time contract. Its timing excludes the input copy the old decoder
required: the input slice is passed directly and the output `String` is created
outside the timed region. The pinned `make boundary-miri` target runs separate
Miri invocations for `cuprum-native-io` and `cuprum-streams`. The observed
results were 13 native tests passed with zero ignored and 94 stream tests
passed with zero ignored on the current tree. Miri interprets the stream
crate's pure fallback read/write progress and short-I/O policy, deterministic
retry/error classification, the `encoding_rs` decoder-wrapper chunk handling,
progress accounting, and the `with_owned_writer` normal/error drop crossing
through an in-memory writer. The stream invocation compiles with SSE target
features disabled so `encoding_rs` selects its scalar UTF-8 validation: Miri
cannot execute the `cpuid` inline assembly in the SIMD dispatch. This selects a
different validation routine in the same decoder, disables no
undefined-behaviour check, and passes no `-Zmiri-*` flag.

The stream run compiles out tests requiring real pipes or descriptors:
`consume_snapshot_tests`'s four fixed decoder tests and two property tests; the
five real-descriptor `io_utils` tests; the six real-pipe `lib_tests` tests; and
the three `test_support_tests` descriptor tests. The three real-descriptor
splice tests (`splice_transfers_all_bytes_between_pipes`,
`unsupported_descriptors_signal_fallback`, and
`broken_pipe_stops_reader_and_reports_the_close`) remain excluded because Miri
has no unshimmed `libc::splice` support. PyO3/CPython is excluded at the
`cuprum-rust` boundary and has no tests in `cuprum-streams`. Proptest uses 16
cases under Miri and disables failure persistence only because Miri isolation
has no current directory; these are runtime bounds only.

Round 27's native Miri result is retained in `/tmp/issue379-round27-miri.log`.
Round 33's prior local checkpoint passed, and Round 35's integrated local run
passed the native and repository gates. Windows and macOS runtime tests are no
longer pending hosted execution. On 2026-09-15, `Rust boundary verification`
run 35004943625 succeeded with its `Native contracts (windows-2022)`,
`Native contracts (macos-latest)`, and `Native contracts (ubuntu-latest)` jobs,
and `CI` run 35004943782 succeeded with its
`Extension-gated tests (Windows Python/Rust boundary)` and
`Extension-gated tests (Python/Rust boundary)` jobs. The boundary workflow's
`extended` job is skipped on pull requests by design.

Prover installation is delegated to the shared action, which runs the
`leynos/rust-prover-tools` revision pinned in `tools/rust-prover-tools/REF`
(the same revision the action defaults to). To adopt a new revision, replace
the commit hash in that file and the action's `prover-tools-sha`; the
`hashFiles` inputs for the file in the verifier and extended-check cache keys
invalidate the archived tools.

The PyPy downloader's bounded-download harness lives under `scripts/tests/`.
`boundary_download_support.py` creates a throwaway certificate authority and
serves one HTTPS connection on a loopback socket, and
`boundary_download_scenarios.py` names the responses that must be refused.
`test_boundary_pypy_https.py` holds the assertions and is skipped unless
`CUPRUM_RUN_DOWNLOAD_INTEGRATION=1`, so the default suite never reaches the
network.

`make boundary-download-integration` runs that module, which drives the PyPy
downloader and the `install` entry point over the same loopback server.
`test_boundary_pypy_transfer.py` holds the unit and property cases that need no
socket, `test_boundary_pypy_watchdog.py` holds the deadline-watchdog cases,
`test_boundary_pypy_metrics.py` holds the metric and span cases, and all three
take their fake responses and clocks from `boundary_pypy_transfer_support.py`.
The PyPy downloader keeps one deadline across the redirects, each hop's
connection setup and request, the header parse, and the body, and a watchdog
shuts the socket down when that deadline passes, so a server that trickles
header or body bytes, or stalls a close-delimited body, cannot hold the
transfer open. A socket timeout bounds one blocking call rather than a sequence
of them, so each phase is armed with the time that remains instead of the
budget its hop opened with. A call already in flight cannot be re-armed, and
the standard library applies a hop's timeout to every resolved address before
reusing it for TLS negotiation, so a multi-address host can overrun the
deadline by one hop timeout per address. Host name resolution is outside the
deadline altogether, because it happens before a connection exists. The
watchdog starts before the request so a blocked send is cut short too, and it
captures the socket before the header parse, because `getresponse` hands a
close-delimited response that socket and clears the connection's reference. It
re-reads the transfer's clock after every wait, so a wakeup that arrives before
the deadline starts another wait instead of shutting down a healthy read. It
re-reads its own stop signal after every wait as well, so a substituted waiter
that never reaches the deadline cannot leave the watchdog spinning after the
transfer has finished. `_download` takes its clock from the injected
`Environment` and accepts the watchdog's waiter beside it, so a test can drive
a blocked read through the whole download boundary and advance that one clock
past the deadline without sleeping. A substituted waiter is handed the
watchdog's stop event beside the remaining time, and returns `True` once the
watchdog must stop, exactly as `threading.Event.wait` does; a waiter that
blocks on that event is therefore released by the same signal `__exit__` sets,
so the download's exit cannot join a parked thread. The deadline, the clock and
waiter seam, and the watchdog live in `scripts/pypy_download_deadline.py`. The
target needs the `openssl` binary to mint the throwaway certificate authority,
and a loopback socket for each scenario. They trust the test certificate
authority through `SSL_CERT_FILE` for the duration of one test.

The retired `scripts/install_boundary_kani.py` and
`scripts/install_boundary_z3.py` entry points are gone.
`scripts/pypy_download.py` owns the linter interpreter's bounded HTTPS fetch,
including its byte ceiling, transfer deadline, and digest check. Each transfer
stages its bytes in a sibling file named for the destination plus a random
token and publishes it only once the digest matches, so two installers sharing
one cache path cannot truncate or unlink each other's bytes. Only staging
siblings older than twice the transfer deadline are swept, so a later run still
collects a killed transfer's debris without ever removing a live transfer's
file. `scripts/pypy_download_cache.py` owns that staging name, the sweep of
expired siblings, the digest check, and the atomic publish. Every dependency it
cannot supply itself — the monotonic clock, the HTTPS connection factory, the
metric sink, and the logger its span record is written through — enters through
the `Environment` passed to `checked_download`, so a test injects its doubles
at the public boundary rather than patching the module.
`scripts/install_pypy312.py` owns the release layout and the extraction that
turns a verified archive into the configured interpreter.
`scripts/pypy_download_metrics.py` owns the download's observability: one
outcome counter, byte and duration histograms, and one timed span. The outcome
label is drawn from a fixed vocabulary (`cached`, `success`, `oversize`,
`deadline`, `checksum_mismatch`, `transfer_error`, `refused`), so no URL,
filename, or error text can reach a label and a hostile server cannot inflate
cardinality. The installer runs under `uv run --no-project`, where no metrics
backend is importable, so `LoggingMetrics` renders every sample as a structured
log record and `install_pypy312.main()` enables INFO to surface the span
summary. A caller with a backend passes anything that matches the local
`MetricsSink` protocol, whose methods mirror cuprum's `MetricsCollector`,
through the `metrics` field of that `Environment`, and redirects the span
record by supplying its own logger through the `logger` field.
`report_download` takes the finished measurement as one `Sample` and that
logger. Reporting is diagnostic, so a backend that raises is logged as a
warning and discarded: telemetry can neither fail a download whose archive was
verified and published nor replace the transfer error on its way to the caller,
and this transfer's staging file is removed even when the reporting path fails.
`scripts/boundary_fault_invocations.py` scopes its runner to the four
verification commands and a disposable source copy; it is not a general process
abstraction. `scripts/check_boundary_faults.py` owns the fault catalogue and
calls that runner rather than defining its own. The runner upholds the
allowlisted-verifier, offline-Cargo and lockfile contract described below. Its
progress and ownership checks have separate private runners; their scope is the
existing four mutations, with the same controls and failure diagnostics. Native
`cargo` checks pass `--frozen`, but a `cargo kani` check cannot: Cargo consumes
a global `--frozen` before dispatching an external subcommand, and cargo-kani
`0.67.0` rejects that flag itself. The Kani route therefore relies on the
run-local home and `CARGO_NET_OFFLINE`, and compares the copied workspace's
lockfile digest after every run so a build that rewrites it fails closed. The
compiler-contract checker uses a named predicate requiring both failure and an
unsafe-forbid diagnostic, so unrelated compiler failures cannot pass the probe.

Windows borrowed I/O lives beside its handle adapter in
`rust/cuprum-native-io/src/windows.rs`. Its private `with_file` helper retains
the borrowed handle and converts the byte count once for both read and write;
Unix adapters retain their direct syscall and buffer contracts.

`make boundary-faults` archives controls and deliberate fault failures for the
scheduled `extended` job. Each run writes per-command output under
`.cache/boundary-faults/runs/run-<id>/logs/`, and the workflow archives the
whole run directory. Run roots are retained deliberately: the harnesses do not
prune a run root during a run, because a concurrent invocation may be active
and the workflow archives the directory after the step completes. `make clean`
removes `.cache/boundary-contract/runs` and `.cache/boundary-faults/runs`. The
final run passed its controls and detected all four mutations; see
`/tmp/issue379-round27-faults.log`.

Each ownership control and its fault use a distinct directory under
`<run-root>/build`, never under `<run-root>/logs`, because CI archives the run
root wholesale with `include-hidden-files` and a Cargo target tree in `logs/`
would bury the evidence. The control and the fault must never share one build
directory, because Kani would then treat the unchanged control as needing no
rebuild and hand it the mutation's prebuilt harness. They are scratch: their
verdicts are already archived, so each pair's directories are removed once that
pair finishes, including when the check fails. That per-pair cleanup is not
run-root pruning; `logs/` and the run root survive it.

### Python-side native pump descriptor lifetime

`_run_rust_pump` keeps both original asyncio transport descriptors in Python's
ownership. It pauses the reader transport, completes the buffered-reader
hand-off, and gives the native worker a duplicate reader and duplicate writer.
The native worker borrows the reader duplicate and consumes the writer
duplicate; Python closes the remaining reader duplicate after the worker
settles. Python closes both duplicates when preparation or executor submission
fails. On Windows, the shim transfers independently owned Win32 handles and
closes the temporary CRT descriptors before invoking Rust. No descriptor number
may be closed by both asyncio and the worker. Blocking mode is restricted to
the duplicates, and the reader transport remains paused until the worker has
settled, its remaining duplicate is closed, and its mode is restored — unless
the hop's grace expired first, in which case the caller releases (closes) the
paused reader transport at expiry so it cannot outlive the loop that can no
longer resume it. This prevents cancellation cleanup from racing with native
I/O on a descriptor that is still in use.

Executor-side failures split on whether a fall-back could route around them.
Descriptor acquisition or blocking-mode activation is a decline, and
`_pump_stream` carries the hop exactly as it does when blocking mode is
unavailable. If creation of the later worker duplicates or executor submission
fails, the error is re-raised after rollback, because neither is a condition a
fall-back could route around. Both failures are recorded at `DEBUG` on the
`cuprum._pipeline_streams` logger. Shim-side failures while preparing the
reader or transferring the platform writer are likewise recorded at `DEBUG`,
but on the `cuprum._streams_rs` logger. These records use
`cuprum_action="rust_pump_handoff_failed"`, a fixed hand-off phase, the
exception class, and `errno` when available; they contain no descriptor number
or exception text. Duplicate-creation failure emits `duplicate_writer_failed`,
and reader-preparation failure emits `reader_preparation_failed`. Executor
rejection emits `executor_submission_rejected` before it is re-raised.
Blocking-mode failure emits `blocking_setup_failed`. A drain failure emits
`drain_failed` and a drain cancellation emits `drain_cancelled`, each once the
acquired pair has been released, and a hold observer's shutdown signal raised
while the acquisition is published emits `hold_observer_shutdown`. The outcome
events are counted by `cuprum_rust_pump_handoff_total` as described above.
`_settle_hold_outcome` and `_release_declined_hold` in
`cuprum/pump_observation.py` publish their outcome around the hold release, so
a shutdown signal raised by a hold observer still leaves the failure counted.
They interpose differently. `_settle_hold_outcome` publishes the outcome from a
`finally` around the release: a hold observer's signal does not skip it, and a
signal raised by the outcome observer itself travels only once the pair has
been released and the failure counted. `_release_declined_hold` publishes the
decline from an `except BaseException` handler around the release and then
re-raises, so the decline is emitted only when the release was interrupted —
the caller publishes `BLOCKING_SETUP_FAILED` itself when the release returns.

Two setup failures still re-raise, and the distinction between them and the
declines is what the two duplication stages exist to draw.

The first stage, `_open_native_pump_worker_fds`, re-opens each transport's
descriptor *from its number*: on Linux through `/proc/self/fd/N`, elsewhere
through `os.dup`. Acquisition runs before the hand-off first awaits, in the
same synchronous stretch as descriptor extraction, so no event-loop callback
can close the transport and release the number for another pipeline between
those two steps. Opening the pair after the buffered drain would leave exactly
that window: the drain awaits `writer.drain()`, and a transport that closed in
the meantime can have its descriptor number reassigned to another pipe, after
which the worker would read the wrong one. A re-open can still fail for reasons
outside the loop, such as descriptor exhaustion. That is a *decline*: nothing
was transferred, no state outlived the attempt, and the hop is perfectly
serviceable on the Python pump. Re-raising it left the writer transport open,
so the downstream stage never saw EOF and the pipeline hung until its deadline
— an intermittent wedge that only the native fast path could produce. The
decline records its own `duplicate_fds_unavailable` reason in the
decline-reason table above, alongside `blocking_mode_unavailable`.

The acquisition is deliberately separate from blocking activation. The pair is
acquired before the drain, but it is only switched to blocking mode and handed
to `_RustPumpState` after the drain completes, because non-Linux `os.dup`
duplicates share the transport's status flags. A drain failure or cancellation
closes the unactivated pair exactly once and resumes the reader without
restoring blocking mode, since none was engaged.

The second stage, `_duplicate_native_pump_fds`, duplicates descriptors Cuprum
already owns, so it cannot lose that race: a failure there means descriptor
exhaustion, which a fallback could not route around and which the caller should
hear about. It re-raises, as does an executor rejection — the one failure not
about descriptors at all, where every later hop would be rejected identically
and a silent fallback would hide a broken executor. Both emit their bounded
`duplicate_writer_failed` or `executor_submission_rejected` outcome first.

A re-raise with no fallback behind it still has to release the writer
transport, and `_run_rust_pump` does that on the way out. A hop that declined
keeps the writer, because the Python pump writes through it; a hop that failed
fatally has nothing left to write through it, and leaving it open left the
downstream stage waiting for an EOF that never came. The pipeline then reported
its deadline rather than the error that caused it — the same wedge as the
decline fix above, on the paths that must still raise.

### Native pump worker pooling

`_PooledNativePumpExecutor` in `cuprum/_pipeline_native_pump_runtime.py` runs
submitted pumps on reusable worker threads. It replaced a thread-per-submission
executor that never reclaimed its threads, so a long-lived process taking many
hand-offs accumulated one thread per hop ever attempted.

The pool's central invariant is that **`submit` never waits**. It hands the job
to an idle worker if one is free and starts a fresh worker otherwise, so the
number of pumps running at once is unbounded, and `_IDLE_NATIVE_PUMP_WORKERS`
(4) bounds only how many *idle* workers are kept for reuse. A worker that
finishes above that limit exits instead of parking.

That asymmetry is not an optimization, and it must not be "fixed". A native
pump cannot finish while its downstream pipe is full, and only a later hop in
the same pipeline can drain that pipe. A submission that waited for a free
worker, or that queued behind one, would therefore be waiting on work that
cannot start until it completes — the deadlock returns, and it returns as a
hang rather than an error. Bounding the queue is exactly as fatal as bounding
concurrency here. `test_submission_never_waits_behind_a_busy_worker` in
`cuprum/unittests/test_pipeline_native_pump_runtime.py` pins this by submitting
more blocking jobs than the limit allows and asserting every one starts.

Worker threads are daemon threads and are never joined at exit, so a worker
still blocked in native I/O cannot keep the interpreter from shutting down.

### Python adapter argument contract

`rust_pump_stream` and `rust_consume_stream` in `cuprum/_streams_rs.py`, and
the private `rust_pump_pipeline_stream` in `cuprum/_pipeline_pump_entry.py`,
share one argument policy. The checks themselves live in
`cuprum/_stream_argument_policy.py`, so the wrappers cannot drift from one
another. They load the native module, validate `buffer_size`, validate the raw
reader, apply the platform step, and only then call the native entry point.
`_prepare_rust_pump_call` performs that sequence for both pump entry points
while Python still owns the writer; the pipeline entry point then transfers the
writer and returns the pipeline's `(bytes_written, downstream_closed)` pair.
`_pipeline_pump_entry.resolve_pipeline_pump_backend()` performs the capability
probe through the loader on each call. It returns a typed `PipelinePumpBackend`:
`AVAILABLE` with the entry point, `ABSENT` for a wheel without the symbol, or
`LOAD_FAILED` retaining the original `ImportError`. Dispatch plans may carry an
explicit backend, but production builds the plan without one and resolves it
lazily only when a Rust hop reaches the capability check after raw descriptor
extraction, so a Python-selected hop never loads the native extension.
Resolution, loading, and pipeline preparation accept an optional
`native_loader` callable; production omits it and uses the shared loader, while
tests inject an explicit loader or backend at the edge rather than patching
module attributes. Dispatch declines `ABSENT` with `pipeline_pump_unavailable`
and `LOAD_FAILED` with `native_load_failed` before pausing or duplicating
descriptors; both let the Python pump carry the hop. A failed direct
`load_pipeline_pump()` or `_prepare_pipeline_pump_call()` closes the writer and
emits `native_load_failed`. The consume wrapper performs the same argument
preparation inline and, on Windows, duplicates the already-validated reader
before the native call.

Table 1: shared stream adapter argument checks

| Stage                   | Accepted                            | Failure         |
| ----------------------- | ----------------------------------- | --------------- |
| `operator.index`        | any object implementing `__index__` | `TypeError`     |
| `i64` extraction range  | `i64::MIN..=i64::MAX`               | `OverflowError` |
| Buffer policy           | `1..=1 GiB` (`_MAX_BUFFER_SIZE`)    | `ValueError`    |
| Reader sign             | `>= 0`                              | `ValueError`    |
| Reader descriptor range | `<= i32::MAX`                       | `ValueError`    |

Table 2: shared stream adapter failure messages

| Failure                 | Message                                          |
| ----------------------- | ------------------------------------------------ |
| `i64` range             | `Python int too large to convert to C long`      |
| Non-positive buffer     | `buffer_size must be greater than zero`          |
| Buffer above the cap    | `buffer_size exceeds the maximum permitted size` |
| Negative reader         | `file descriptor must be non-negative`           |
| Reader above `i32::MAX` | `file descriptor out of range`                   |

Buffer validation runs first on both entry points and every platform, so a call
with both arguments invalid always reports the buffer. The raw reader checks
run before any platform conversion: `_convert_fd_for_platform` in the pump and
`os.dup` in the Windows consume wrapper. A negative or oversized raw value
therefore never reaches `msvcrt`, so it cannot turn a documented `ValueError`
into a Windows `OSError`. The checks say nothing about whether an in-range
descriptor is open. `_prepare_native_reader` then converts the validated raw
value and rechecks only `i64` representability, because a Windows `PlatformFd`
is pointer-sized rather than a 32-bit descriptor.

Each native pump pre-check failure closes the writer Python still owns
(`_close_writer_after_pre_native_failure`) and emits the matching hand-off
outcome (`native_load_failed`, `buffer_validation_failed`, or
`reader_preparation_failed`); a reader-preparation failure additionally logs the
`reader_preparation` phase at `DEBUG` on the `cuprum._streams_rs` logger.

### Never depend on native argument extraction order

PyO3 documents how the generated wrapper extracts regular and keyword
arguments, but not the order in which it extracts several arguments[^1]. Native
code therefore cannot be the place that establishes which competing argument
failure a caller sees. Where precedence is part of the observable contract,
enforce it in Python before the call, as these adapters do. The native entry
point may recheck the same policy as a last line of defence, but a recheck that
runs after another argument has already been extracted cannot restore the
documented precedence. `cuprum/unittests/test_rust_stream_native_order.py`
records the native checks as observed behaviour for this reason, and its
docstring forbids promoting that observation to a contract.

[^1]: PyO3, "Python functions", <https://pyo3.rs/main/function>.

## Rust splice-loop and early-close contract

The Linux zero-copy policy in `rust/cuprum-streams/src/splice/mod.rs` follows
one canonical loop. Its native syscall adapter is
`rust/cuprum-native-io/src/lib.rs`; `try_splice_pump` performs the first
`splice_once` solely to detect support: `EINVAL` on that first call signals
unsupported descriptor types and the read/write fallback. Every outcome
thereafter — including the first call's, which is fed into the loop — is
handled by the same arms: `Ok(0)` ends the transfer, `Ok(n)` accumulates, a
non-fatal write error (broken pipe / connection reset) ends the write phase,
and anything else propagates.

What the loop does after that close is the transfer mode's decision. Under
`StopAtClose` — the private pipeline entry point — the transfer ends at once
with `downstream_closed` set and the bytes so far retained, and the caller
releases the reader. Draining there would keep the upstream read end open for
as long as the producer keeps writing, which is the hold that makes a native
hop outlive its consumer. The pipeline coordinator runs that release through
the same bounded post-close window the pure-Python pump uses, once the native
worker has settled and its reader duplicates are gone, so both backends reach
the same rule. Under `DrainToEof` — the standalone `pump_stream` entry point —
the loop discards the remaining source to end of input and reports
`downstream_closed` false, preserving its established draining contract. The
read/write fallback and the splice loop return the same `PumpSummary`, so the
two cannot drift.

`splice_once` retries at the syscall level: an interrupted splice (`EINTR`) is
re-issued rather than surfaced, matching the Unix read and write policies, so a
signal delivered mid-transfer does not spuriously fail an otherwise-healthy
pump. The retry loop is factored into `splice_once_with`, which a regression
test drives with an injected `EINTR`, mirroring the `read_raw_fd` coverage, and
a proptest exercises the retry across any number of interruptions and either
terminal outcome. The accumulation loop is factored the same way into
`accumulate_splices`, whose `next` (splice) side effect is injected so a
proptest can assert the `Ok(0)` / `Ok(n)` / downstream-close / fatal
transitions over generated outcome sequences. Exhaustive bounded model-checking
of these paths with Kani remains tracked in issues `#87` and `#88`.

Behavioural tests in the module cover full pipe-to-pipe transfer, the fallback
signal for regular files, a downstream close that stops the pipeline transfer
and leaves the source unread, its drain-mode counterpart that consumes the
source to end of input, and the syscall-level `EINTR` retry.

Those tests exercise the two strategies, not the choice between them: the
module's own tests call `try_splice_pump` directly, and `lib_tests` calls
`pump_stream_files_readwrite` directly, so neither would notice an inverted
dispatch. `pump_stream_files` is the only place that decides, and
`rust/cuprum-streams/src/dispatch_tests.rs` is what holds it to account. The
module is Linux-only, matching the `#[cfg(target_os = "linux")]` splice arm,
and excluded under Miri, which cannot run the unshimmed splice syscall on real
descriptors. Its three scenarios enter through the public `pump_stream` and
assert the selected path from the trace as well as from the bytes delivered,
because either branch moves the payload:

- a pipe pair splices, so neither the support-detection event nor the fallback's
  operation span appears;
- two regular files cannot splice, so the event fires exactly once and the
  `pump_stream_readwrite` span opens;
- a pipe write end used as the reader fails with `EBADF`, which is not
  `EINVAL`, so the error propagates and neither fallback signal appears.

Exact event cardinality comes from `Captured::event_count`, which counts direct
events whose level and message both match and ignores fields inherited from
enclosing spans. The span check is `Captured::span_field` on the `operation`
field. Keep both signals in any new dispatcher scenario: a byte-count assertion
alone passes on either path.

The read/write fallback's write half routes through `io_utils::write_all_unix`,
whose partial-write loop is factored into `write_all_unix_with` — the
injectable write seam mirroring `read_raw_fd_with`. Unit tests drive it over a
scripted single-write operation so the write policy is exercised
deterministically without real descriptors: interrupted writes (`EINTR`) retry,
zero progress raises `WriteZero`, partial writes accumulate, over-long progress
surfaces `BufferRangeExceeded`, non-fatal short writes (broken pipe /
connection reset) report the bytes transferred so far, and other errors
propagate. Proptests confirm `PumpError::is_nonfatal_write` and
`map_short_write_error` suppress exactly `BrokenPipe`/`ConnectionReset` while
preserving the accepted byte total. These raw-fd helpers live in the `io_utils`
directory module (`io_utils/mod.rs`, with tests in `io_utils/tests.rs`), split
from the former single file to stay within the per-module line cap.

The read/write fallback's control flow — how each read and write outcome moves
the running byte total and the latched `writer_open` flag — is factored into a
pure, `io::Error`-free state machine in `src/pump_machine.rs`.

[Cuprum design](cuprum-design.md) §13.7, "Read/write fallback state machine",
is the normative reference for this API: it carries `advance_with`'s full
signature, the `TransferMode` contract, and the reasoning behind the shape. The
notes below record the conventions that govern using it, and name the types so
a reader arriving from the `io_utils` sections above knows what to look for.

`advance_with` is the shared transition policy. It takes a `PumpState` by
mutable reference, the raw read length, a `TransferMode`, and a closure that
performs one write, and it returns a `Flow` — `Continue` to keep reading,
`Stop` on end of input, or `DownstreamClosed` when the writer latches closed.
`TransferMode::DrainToEof` is the standalone pump's continuing post-close
policy; `TransferMode::StopAtClose` is the pipeline hop's stopping policy.
`PumpState` holds exactly the two values the loop must not get wrong, the
running `total_written` total and the latched `writer_open` flag, exposed
through `total_written()` and `writer_open()` accessors rather than as public
fields, so only the machine may move them. The `#[cfg(test)]` `advance` wrapper
remains as an `advance_with` call fixed to `DrainToEof` for existing tests;
production code calls `advance_with` through the read/write loop.

`advance_with` owns both decisions the loop would otherwise have to make for
itself: a zero-length read is end of input, anything else is a chunk; and the
write runs **only** for a chunk read while the writer is still open.
`pump_stream_with_io` in `src/transfer.rs`, the property tests, and the bounded
proofs all go through it, so there is one definition of that policy rather than
copies that could drift.

The write closure yields a `WriteEvent`, the machine's `io::Error`-free view of
one write: `Complete { bytes }` accepted the whole chunk and leaves the writer
open, while `Closed { bytes }` carries the bytes accepted before a broken pipe
or connection reset and latches the writer shut for good. The sole production
adapter that builds one is `io_utils::classify_write`, which collapses a
`WriteOutcome` and the non-fatal error partition into those two variants; the
test-only `classify_write_with` shares its mapping through a `write(2)` seam.
Genuinely fatal failures never reach the machine at all — they propagate as
`PumpError` — which is what keeps `pump_machine` free of `io::Error` and so
tractable for Kani. Re-use policy: a new caller of the machine must classify
its writes through `classify_write` rather than constructing a `WriteEvent`
inline, otherwise "non-fatal" stops having one definition. Byte totals use
saturating `u64` addition, so the monotonicity invariant holds even at the
integer bound.

The precondition is enforced by a guard in `advance_with`, not by the type
alone. Internally `advance_with` builds a private `Transition` —
`Wrote(WriteEvent)` or `Eof` — and constructs `Wrote` only on the branch that
has already established the writer is open and the read is non-zero. An earlier
API took a read event and an `Option<WriteEvent>` independently, which let a
caller pass a write for an EOF read or for a closed writer; both were silently
ignored, so the precondition lived in a doc comment. Routing the decision
through `advance_with`'s guard also removed the defensive re-check inside
`step`, which had been masking exactly the mistake it looked like it was
guarding against; inside the module, `Transition::Wrote` remains constructible,
so the guard is the enforcement.

That encapsulation is what the proptests and Kani proofs assume rather than
establish — neither can observe a transition it cannot spell — so external
access is pinned separately by the compile-fail doctests on the
`mod pump_machine` declaration in `rust/cuprum-streams/src/lib.rs`. Each
includes `src/pump_machine.rs` as a child module, reproducing the relationship
`lib.rs` has with it; one asserts the compiler's refusal to build a
`Transition::Wrote` from the parent and the other its refusal to name `step`.
Widening either item, even to `pub(crate)`, fails its doctest. The doctests pin
external visibility only; they do not prevent code inside `pump_machine` from
constructing an invalid transition.

Whether the write *ran* is what the tests assert, not merely its effect: a
dropped precondition would leave the resulting state identical and differ only
in having performed a spurious write, so the drivers report invocation.

Extracting the decision this way lets it be checked without descriptors:
proptests drive random scripts of `(read_len, WriteEvent)` through the machine
under `StopAtClose` to assert the total is monotonic, the writer never reopens
once a broken pipe latches it closed, a closed writer invokes no write and
accrues no bytes, the loop stops exactly on a zero-length read or a downstream
close (EOF alone under `DrainToEof`), and the write runs exactly when the
transition permits it. Kani proves the same pure-state-machine invariants over
symbolic read lengths, symbolic write byte counts, and arbitrary starting
states in `src/pump_machine_kani_proofs.rs` (`#[cfg(kani)]`, so outside the
commit gate), covering both `StopAtClose` and `DrainToEof` behaviour — the
draining branch continues without writing while the writer stays latched closed
— and closing the model-checking follow-up from issue `#84`. Those proofs target
`advance_with` rather than the private `step`, because `advance_with` is where
the precondition lives — proving `step` in isolation would establish nothing
about a closed writer. The byte total uses saturating `u64` arithmetic, so the
assertions establish monotonicity, not an exact mathematical total beyond
`u64::MAX`, and write counts are not related to the read length. The draining
proof assumes a non-zero read where it asserts `Continue`, because a
zero-length read is end of input and is covered by the separate EOF harness.
These are bounded results: they do not prove unbounded iteration, eventual EOF
while draining, descriptor cleanup, error classification, scheduling, or
producer termination.

Neither the proptests nor the proofs call `advance_with` directly. Both go
through `drive`, a `#[cfg(any(test, kani))]` helper beside it that supplies the
write closure and returns the `Flow` alongside whether the closure was invoked.
That is deliberate: it keeps the two harnesses driving the machine identically,
and it is where the "was the write attempted?" observable comes from. Add new
harnesses through `drive` rather than reconstructing the closure in each one.

Kani's scope is the pure state machine. The Linux `splice` path shares the
`TransferMode` and `PumpSummary` contract but has its own `accumulate_splices`
and `finish_after_close` loop rather than calling `advance_with`; its behaviour
is covered by separate Rust unit tests and Unix BDD scenarios. The Kani
harnesses likewise do not prove descriptor I/O, error mapping, or end-to-end
producer release; those are covered by the Rust transfer tests, the
extension-gated regressions, and the pipeline lifecycle tests.

The path emits bounded `tracing` diagnostics at the three boundaries operators
need visibility into: support detection logs a `debug` event when the
descriptors cannot splice and the read/write fallback takes over; the
`splice_once` `EINTR` retry logs a `trace` event per re-issue (the lowest
level, filtered out by default, so signal-heavy workloads stay quiet unless
trace is enabled); and the broken-pipe drain logs a `debug` event carrying the
`bytes_transferred` so far. Messages are static and low-cardinality. Following
the library convention, the crate emits instrumentation but installs no
subscriber — the embedding application (the Python command boundary) owns
subscriber configuration and higher-level command observation, and `PumpError`
values with transfer counts are still returned across that boundary as the
primary signal.

The read/write fallback loop is instrumented to the same standard. Each seam
emits a `debug` event per successful read or write (carrying the byte count and
platform), a `warn` event on every `EINTR` retry, and an `error` event on a
fatal read/write failure, a zero-progress write, or a length-conversion
overflow — so no fatal boundary stays silent. The `pump_stream_readwrite` and
`consume_stream` loops wrap these seams in an operation span
(`io_utils::operation_span`) that carries the `operation` and `buffer_size`
and, on completion, records `total_bytes` and the cumulative `EINTR` retry
counts as structured fields. `pump_stream_readwrite` reads and writes, so it
records both `read_retries` and `write_retries`; `consume_stream` only reads,
so it records `read_retries` alone (`write_retries` stays unset). The retry
counts are accumulated in operation-scoped thread-local counters that
`pump_stream_readwrite` and `consume_stream` explicitly reset at operation
start (right after entering the span, via `io_utils::reset_retry_counters`;
`operation_span` itself does not touch the counters), so the seams stay
parameter-free while the span still reports them.

One event in that loop comes from the pump's own state rather than a seam. When
the writer-close latch first closes — the downstream stage hung up and the
remaining reads only drain the upstream, the `head`-style early exit — the loop
emits a `debug` event carrying `bytes_transferred`, using the same field and
message as the splice path's broken-pipe report so a hang-up looks identical
whichever path handled it. It is observed in the loop rather than in
`pump_machine`, which stays free of I/O and logging so its bounded proofs stay
tractable.

The span is created at `error` level so the `warn`/`error` events keep their
operation context even under a `warn`/`error`-only production filter, where an
`info` span would be disabled; it emits no log line of its own.

Safe stream tests share pipe creation, typed descriptor duplication, result
helpers, and descriptor-state checks through
`rust/cuprum-streams/src/test_support.rs`. Re-use that module for
descriptor-backed test setup; keep production code independent of test helpers.
Its `OwnedFd`-typed cloning API rejects a raw integer by construction, while
the duplicate-owner lifetime test confirms that dropping the clone leaves the
original usable. Keep the wrong-direction `EBADF` regressions for attempting to
write through a pipe reader and read through a pipe writer. The splice
behavioural tests expose the shared `make_pipe` as an rstest `pipe` fixture, so
scenarios needing several independent pipes inject it once per `#[from(pipe)]`
parameter.

## Rust property testing and verification

Rust-level tests for safe stream policy live with `cuprum-streams` under
`rust/cuprum-streams/src/`; native ownership and syscall tests live with
`cuprum-native-io` under `rust/cuprum-native-io/src/`. Use them for pure
decoder, parsing, state-machine, and adapter logic where Python integration
tests would only cover a few examples.

### Public stream entry-point behavioural coverage

`rust/cuprum-streams/src/unix_tests/mod.rs` drives the public `pump_stream` and
`consume_stream` over real Unix pipes. It sits beside `windows_tests.rs` rather
than merging with it: each suite names the platform contract it exercises, and
the Windows suite keeps the synchronous-handle boundary explicit. The Unix
steps live in `unix_tests/steps/mod.rs`, with the shared downstream-close steps
in `unix_tests/steps/close.rs`; the payload table and shared helpers live in
`unix_tests/support.rs`.

Writer closure is always proved behaviourally, by reading the sink to EOF: a
pipe reports end of input once its last writer drops. The `fd_is_open` writer
probe runs only under the isolation marker that `unix_tests/scenario_guard/`
sets when it re-runs a scenario alone, because a freed descriptor number in a
shared binary can be reused before it is observed. That observer is exported
from `cuprum-native-io` behind its `test-support` feature, which only a Unix
dev-dependency enables, so a default build does not compile it. A Unix build
with `test-support`, including `--all-features`, does expose it.

Bind every `#[scenario]` by `name`. `scenario_guard` compares, as multisets,
the feature declarations, the named bindings parsed from the module source, and
the `SCENARIOS` table. It then lists the generated test names, resolves exactly
one per binding, and re-runs each scenario alone, requiring the child's own
output to report exactly one passing test. A declared-but-unbound scenario
therefore fails the suite instead of silently re-running the first declaration.

Keep a scenario's payload below the destination pipe's ring depth, or drain the
sink concurrently. A pump that fills every destination slot blocks until its
reader drains: that is correct backpressure, but it deadlocks a scenario that
reads the sink only after the pump returns. Ring depth is not a fixed number —
the kernel shrinks it under memory pressure — so a chunk size that works on an
idle host can need more slots than a loaded one provides. Prove the transfer
with one chunk that carries the whole payload, and leave the multi-chunk
boundaries to the crate-private loop tests, which drive an injectable seam.

### Loom native-pump lifecycle models

The native-pump hand-off crosses the Python event loop, an executor worker, and
a completion callback. The bounded model in `rust/cuprum-rust/tests/loom.rs`
represents those actors explicitly and maps each resource and transition to
production code in [Native-pump Loom model](design-loom-native-pump-model.md).
It uses Loom's replacement mutex, atomics, cell, and thread primitives for the
modelled state, then reuses the production `pump_machine::advance_with`
transition policy with `TransferMode::StopAtClose` through the Loom support
wrapper, plus the `with_borrowed_reader` `ManuallyDrop` ownership model. It
does not introduce concurrency primitives into the synchronous production
splice/read-write loop.

Run the full bounded set locally with:

```bash
make loom
```

The driver first lists the dedicated `--test loom` target, then executes it with
`RUSTFLAGS="--cfg loom -D warnings"`. It rejects a zero discovered or executed
count, so a dependency-only or `--no-run` check cannot look healthy. The
regular smoke lane uses at most two pre-emptions, 300 branches, and four
threads; `.github/workflows/loom.yml` uses three pre-emptions, 2,000 branches,
and four threads. The full lane runs every day at 17:15 UTC and on manual
dispatch. To reproduce a bounded counterexample, pass all three explicit
overrides, such as:

```bash
uv run scripts/run_loom.py --mode full --max-preemptions 3 --max-branches 2000 --max-threads 4
```

UTC is deliberate: the slot does not preserve a Europe/London wall-clock time
through daylight-saving transitions.

Loom's compiler cache uses the `loom` build shape and its own sccache family.
The full schedule is the sole writer; pull-request smoke runs restore that
family. A full run writes `loom-summary.md` to the Actions summary with the
commit, Rust tool versions, selected mode, actual test count, bounds, and
elapsed time. On a failure, retain the command output and reproduce with the
same `LOOM_MAX_PREEMPTIONS`, `LOOM_MAX_BRANCHES`, and `LOOM_MAX_THREADS`; Loom
also supports `LOOM_CHECKPOINT_FILE`, `LOOM_LOG=trace`, and `LOOM_LOCATION=1`
to isolate a counterexample. Triage the failed workflow in the normal CI
failure path; it deliberately creates no duplicate issues.

The claim is limited. These are safety checks over bounded interleavings of the
modelled ownership state: one closer owns the duplicate writer, the reader
stays borrowed, and cleanup cannot release resources while the worker is
active. They do not verify kernel I/O, asyncio, the GIL, uninstrumented Rust,
or third-party internals. They also do not prove liveness: an actual blocking
read can fail to return, and Loom does not assume an unfair scheduler will run
an actor. Loom complements the existing Verus/Kani and Miri work and the native
and Python integration regressions; it does not replace them.

Property tests use [proptest](https://docs.rs/proptest/latest/proptest/) as a
development dependency. Prefer generated payloads and small helper functions
that expose pure behaviour. The UTF-8 decoder tests generate arbitrary byte
vectors and chunk split points, then compare the decoded output with
`String::from_utf8_lossy` as the oracle. Named rows pin CPython's
`errors="replace"` output for the replacement categories, including BOMs, and
`tests/helpers/consume_boundary_incremental.py` checks CPython's incremental
decoder against its whole-payload decoder at every one-split partition.

The decoder engine is `encoding_rs` 0.8.44, used with its default `alloc`
feature; `simd-accel` and `serde` stay off. Cuprum's wrapper creates it with
`new_decoder_without_bom_handling` so a leading BOM is preserved as U+FEFF,
matching Python's `utf-8` codec rather than `utf-8-sig`. The dependency's
internal unsafe is trusted third-party code; Cuprum's wrapper remains inside the
`#![forbid(unsafe_code)]` crate.

The `encoding_rs` engine does a bounded amount of work per byte in each
buffered read: it decodes each byte at most once per call and retains only the
incomplete tail. The wrapper must not reintroduce a rescan or copy the whole
read per retry. That matters because `rust_consume_stream` decodes lower-trust
bytes, so a chunk of invalid UTF-8 is adversarial input rather than a
programming error. `rust/cuprum-streams/src/utf8_scaling_tests.rs` guards the
contract by comparing the minimum decode time for 32 KiB and 256 KiB malformed
workloads; its timing excludes the input copy the previous decoder required,
and it is compiled out under Miri and Kani, where wall-clock measurement is
meaningless. The all-invalid case in
`benchmarks/test_stream_microbenchmarks.py` measures end-to-end pipe throughput
at 64 KiB, 256 KiB, and 1 MiB with `buffer_size` equal to the payload size; it
is opt-in with `CUPRUM_RUN_BENCHMARKS=1` and runs through
`make benchmark-micro`.

The wrapper is `Utf8ReplacementDecoder` in `rust/cuprum-streams/src/utf8.rs`;
`ReservationCap` selects how much output space a call may expose. Each call
sizes a reusable output scratch from `max_utf8_buffer_length`, decodes into it
with `decode_to_utf8`, and appends only the produced UTF-8 after
`buffer::reserve_string` accepts the reservation. `buffer::reserve_bytes`
allocates the scratch fallibly. An `OutputFull` result retries with the
unconsumed input; `classify_decode` treats an `OutputFull` that read and wrote
nothing as a stall, and `report_stall` emits the bounded diagnostic before
`PumpError::DecoderStalled` is returned. `finish` consumes the decoder, so EOF
finalization happens exactly once.

The capped retry tests use the test-only `consume_with_reader_capped` entry
point and `ScriptedReader::with_buffer_size`; production reaches the decoder
through `consume_with_reader`, which uses `ReservationCap::UNLIMITED`. The
tracing capture tests drive a forced zero-progress step through the real
decoder loop, while the direct `report_stall` test pins the event's field
formatting.

When a property fails, proptest writes the shrunk case to a seed file under
`rust/cuprum-rust/proptest-regressions/`. Commit that file: it re-runs the
failing case ahead of the generated ones, so the same regression cannot return
unnoticed.

Seeds are only worth keeping when they came from a genuine failure. Running the
Rust suite against deliberately-broken code — to prove a property is not
vacuous — also writes a seed, and that one pins a case that never failed
against correct code. Disable persistence for those runs so the file is never
created:

```bash
PROPTEST_DISABLE_FAILURE_PERSISTENCE=1 make test
```

If a seed file does appear after a mutation run, delete it rather than
committing it. Checking it in would imply a history the code does not have.

Snapshot tests use [insta](https://docs.rs/insta/latest/insta/) as a
development dependency, declared with `default-features = false` so the crate
pulls in none of insta's optional format integrations. Prefer insta where the
valuable assertion is the *exact* output text rather than a property of it —
`consume_snapshot_tests.rs` pins the UTF-8 replacement output of the
`consume_stream_files` read loop this way, so a regression in the loop, the
bounds-checked slicing, or the finalization at EOF surfaces as a concrete text
diff rather than a boolean failure.

These Rust-side cases are not the only coverage of these categories, and it is
worth knowing why they carry the load. `TestRustConsumeStream` in
`cuprum/unittests/test_rust_consume_stream.py` also defines Python/Rust
boundary tests over named malformed vectors — overlong encodings, a surrogate,
a scalar above U+10FFFF, lone continuation bytes, invalid runs, truncated 2-,
3-, and 4-byte sequences at end of input, and valid 2-, 3-, and 4-byte scalars.
Each vector is crossed with buffer sizes from one byte to 64 KiB and run twice;
every case calls `rust_consume_stream` and compares the result against Python's
own replacement decoding, `payload.decode("utf-8", errors="replace")`.

Those cases do now execute in CI — see
[Building the extension for tests](#building-the-extension-for-tests) — but
they did not until `#258` was resolved, because `make build` only runs
`uv sync --group dev` and never compiled `cuprum._rust_backend_native`. Running
them also surfaced `#265`, where an `OSError` crossing the boundary lost its
`errno`; that is fixed too, under
[Preserving the operating-system error code](#preserving-the-operating-system-error-code).

The two layers verify different things and neither replaces the other: the
snapshots and properties cover the `consume_stream_files` read-and-decode loop,
while `TestRustConsumeStream` covers the exported surface a caller actually
touches. Keep both when changing either.

Both platform entry points named `consume_stream_files` delegate to one private
loop, `consume_with_reader`. Each entry point passes a read closure over its
own capability-typed `read_stream`, plus its platform label for the
length-overflow event. Windows PyO3 consume also has a CRT-descriptor adapter
that passes `_read` through the same loop. Two duplicates are taken, for
different reasons: the Python wrapper's keeps the caller's translation mode
untouched before the GIL is released, and the native entry's is what the
detached read actually uses, so no close from another thread can race it. Both
set binary mode on the duplicate only and close it afterwards, leaving the
caller's descriptor and its mode alone. A direct extension caller therefore
does not need its descriptor in binary mode, but it must keep that descriptor
bound to the intended readable, synchronous resource until duplication
completes, because the native entry reads the number it is handed. This adapter
does not make overlapped asyncio subprocess handles suitable for native reads.
`SynchronousBorrowedStream` remains the capability for known synchronous Win32
handles used by the pump and Rust-side stream tests. `consume_tests.rs` drives
the shared loop through a scripted read closure. It pins split sequences, EOF,
and read-error propagation on every platform, including Windows, where the
pipe-backed snapshots do not run.

The extension-gated tests keep the Windows consume boundary active. The
`TestRustConsumeStream` suite checks CRLF and Ctrl-Z bytes while the caller's
descriptor is in text mode, then confirms that native consume leaves that mode
unchanged. The boundary property suites run consume validation on Windows with
50 Hypothesis examples per generated case; pump-only properties retain their
Unix marker. The 1,048,577-byte incomplete-sequence witness also launches a
bounded Python producer and drains its live stdout pipe through the direct
native entry point, checking complete output, EOF, and borrowed-descriptor
ownership. Reproduce those focused checks with:

```bash
uv run pytest cuprum/unittests/test_rust_consume_stream.py -q
uv run pytest cuprum/unittests/test_rust_errno_windows.py -q
uv run pytest cuprum/unittests/test_rust_streams_boundary_property.py -q
uv run pytest cuprum/unittests/test_rust_streams_roundtrip_property.py -q
uv run pytest tests/helpers/test_consume_boundary_oracle.py -k incomplete_mebibyte -q
uv run pytest tests/behaviour/test_rust_streams_behaviour.py -k large_boundary -q
```

The text-mode check lives in `test_rust_errno_windows.py`, which is
Windows-only and skips elsewhere, together with the unusable-descriptor child
regression.

Run the full extension target with `make test-extension`. Rust's parity child
still uses its recorded proptest case counts and fixed seeds from
`rust/cuprum-rust/tests/consume_boundary_parity.rs`; replay a stored failure
with `make test-boundary-parity` after preserving the corresponding
`proptest-regressions` entry. That target deliberately builds with the plain
project `CARGO` rather than the dev-fast nightly: `make test-extension` is also
a prerequisite of `make modern-stable`, whose lane must not provision dev-fast,
so taking the accelerated route here would give the parity check a toolchain
dependency the modern-stable job cannot satisfy. The target itself selects no
toolchain. It prepends whatever a caller passes in `PARITY_CARGO` — empty by
default, so an ordinary `make test-extension` uses exactly the Cargo that built
the extension. `make modern-stable-extension` passes
`$(MODERN_STABLE_CARGO_ENV)`, because the lane above it built the extension
with 1.99.1 into `rust/target/modern-stable`; running the parity cases there on
a different toolchain would test a binary the caller never built. A focused
failure should report the first payload mismatch, buffer size, and the producer
or native error. For hangs, the producer helper terminates and reaps its child
after 30 seconds, then closes both pipe ends; the outer Rust boundary child
retains its own deadline.

`rust/cuprum-streams/src/consume.rs` owns that whole path: both
`consume_stream` entry points, their `consume_stream_files` targets,
`consume_with_reader`, and the read helpers the loop uses (`read_length_as_u64`,
`filled_prefix`, `read_nonempty`, `DecodeState`, and `absorb_read`).
`rust/cuprum-streams/src/lib.rs` declares the module, re-exports
`consume_stream` so the public path is unchanged, re-exports the crate-private
seams under the `cfg` gates their callers need —
`cfg(all(test, unix, not(miri)))` for the Unix-only test modules and
`cfg(any(test, windows))` for the tests plus the Windows C runtime (CRT)
adapter — and keeps the pump path plus the rest of the public API. The split
exists to hold `lib.rs` inside the repository's 400-line module limit: the pump
machine and its doctests carry enough weight that the consume path no longer
fits beside them. Keep new read or decode helpers in `consume.rs` rather than
re-growing the crate root.

Those snapshots are written inline with
`insta::assert_snapshot!(value, @"...")` rather than as separate `.snap` files,
which keeps the expected text beside the case that produces it and leaves no
snapshot files to review or prune. Accept a deliberate change by editing the
inline literal; `cargo insta` is not required for the inline form.

### Building the extension for tests

Several test modules exercise the compiled PyO3 extension and are gated on it
being importable. `make build` does not build it — that target only syncs
dependencies — so build it explicitly:

```bash
make develop
```

That runs `maturin develop` against `rust/cuprum-rust/Cargo.toml` in the
project virtual environment, preceded by `ensurepip` because maturin resolves
its own script through the interpreter's `sysconfig` scheme, which needs pip
present in the environment. CI's `extension-tests` and
`extension-tests-windows` jobs run the same target, so local and CI runs build
the extension identically. The Makefile keeps only a pointer to this section
rather than repeating the reasoning.

Maturin warns that `build-backend` in `pyproject.toml` is not set to `maturin`
during `make develop`. The warning is expected: `pyproject.toml` declares
`uv_build` for the pure Python source distribution and wheel route, while the
pinned Maturin CLI builds the native extension directly. Maturin reads the root
`pyproject.toml` while resolving `rust/cuprum-rust/Cargo.toml`; the warning
describes what a packaging frontend such as pip would select, not a failure of
the direct command, so it can be disregarded when `make develop` succeeds and
the extension imports. The suppression under
[Building distributable wheels](#building-distributable-wheels) is scoped to
native-wheel builds (issue
[#430](https://github.com/leynos/cuprum/issues/430)), leaving this test-setup
diagnostic visible.

The Windows job provisions Python 3.13, `uv`, Rust 1.88.0, and GNU Make before
it runs those targets in Git Bash. To reproduce it from a Windows checkout,
make those tools available in Git Bash, let `setup-uv` (or an equivalent
installation) add `uv` to PATH, then run `make develop` and
`make test-extension`. `LOCAL_TOOL_ENV` deliberately leaves that PATH unchanged
on `Windows_NT`; see [Makefile tooling changes](#makefile-tooling-changes).

Every CI job that installs the extension and then runs against it goes through
this target — `extension-tests`, `extension-tests-windows`, and
`benchmark-ratchet`, and no others. The wheel build is not one of them:
`.github/workflows/build-wheels.yml` runs `maturin build` to produce a
distributable artefact rather than installing it into a virtual environment, so
it neither uses nor needs this target.

The `benchmark-ratchet` job needs an optimized, in-place build of the mixed
Python/Rust project. It passes
`make develop MATURIN_DEVELOP_FLAGS='--release --skip-install'` rather than
restating the three-step sequence. `--skip-install` avoids Maturin's
unnecessary editable dependency install while still building the extension in
place. Keep it that way: a second copy of the sequence is how the two drift,
and the ratchet then measures a build nobody maintains. `MATURIN_DEVELOP_FLAGS`
is empty by default, because a debug build is what contributors and the
`extension-tests` job want.

Without it these modules skip rather than fail, which is the right default
locally — most changes do not need the native path rebuilt — and the wrong one
in CI, where a job that never built the extension reports a green run
indistinguishable from one that exercised the whole boundary.
`make test-extension` sets `CUPRUM_REQUIRE_RUST_EXTENSION=1` to make that
silence fatal:

```bash
make develop
make test-extension
```

Run that rather than `CUPRUM_REQUIRE_RUST_EXTENSION=1 make test`. Once the
extension is installed the full suite aborts the interpreter — see the `#124`
constraint below — so `make test-extension` runs only the gated modules. Their
list lives in one place, the Makefile's `EXTENSION_TEST_TARGETS`, which the CI
job consumes too, so the two cannot drift apart.

None of that wiring is exercised by ordinary tests — drop the guard variable
and the suite still passes — so two contract modules read it back, split by
what they read rather than by what they assert.

`test_extension_build_contract.py` covers the Makefile: that the recipe sets
the guard variable, and what `EXTENSION_TEST_TARGETS` must contain. It reads
the Makefile with `make --dry-run` rather than by parsing the file, because the
expanded recipe is the command line CI actually runs. It scrubs the Makefile's
`?=` variables from that nested `make`'s environment first. `make` exports each
of its command-line overrides under its own name, and a `?=` assignment yields
to a name already in the environment, so without the scrub a run of
`make test EXTENSION_TEST_TARGETS=…` would have the contract report on whoever
invoked it rather than on the repository — passing or failing according to the
command line rather than the wiring. Stripping `MAKEFLAGS` alone does not
prevent that, because the override travels under its own name as well.

`test_extension_ci_contract.py` covers `ci.yml`: that both extension-test jobs
run `make develop` before `make test-extension`, that `benchmark-ratchet`
builds through the same target with `--release`, and that no job reintroduces a
second copy of the build sequence.

It reads the workflow through `tests/helpers/workflow.py`, which is the one
place `ci.yml` is parsed. That helper declares the shapes it reads — jobs,
steps, and a step's `run:` — so a misspelled key is a type error rather than a
`None` that quietly satisfies the assertion above it. Keep it the only parser:
a second one drifts from the first, and then two suites disagree about what the
same file says.

The gated modules split across two test layers, and the split follows from the
build rather than from taste. The integration crate is compiled with
`pyo3/extension-module`, which deliberately leaves the Python symbols to be
resolved by the host process, so no `cargo test` binary can link an
interpreter. Rust tests therefore assert typed values — which variant a failure
classifies as, which code an error retains — and anything asserting a `PyErr`
or a Python exception class cannot live in them at all; it belongs in the
extension-required Python suite, which runs against an installed extension and
a real interpreter.

The two layers also cover different code. `cuprum._streams_rs` is the Python
shim in front of the native entry points, and its pump path validates
`buffer_size` itself before delegating, so a writer is never handed to the
native ownership boundary on a rejected size. One consequence is that a
mutation in the *native* conversion for the pump path is invisible through the
shim, which raises first: only a direct call to `cuprum._rust_backend_native`
observes the native ordering, which is why
`cuprum/unittests/test_rust_stream_native_order.py` imports the compiled module
directly rather than going through the shim. The consume path is the other
witness, because it has no writer to adopt and so no pre-adoption check in
front of it. The shim's check is a resource-ownership guarantee; the native
check is the typed-boundary guarantee. Both are wanted, and neither test stands
in for the other.

A newly gated module is not merely uncovered until it is wired up: the scan in
`test_extension_build_contract.py` derives the gated modules from the test tree
and fails until each is declared in `EXTENSION_TEST_TARGETS`, so a module added
to the suite without a Makefile entry breaks the contract tests rather than
passing unnoticed. The two properties that pin that list, and what each of them
does and does not catch, are set out under
[Shared workflow test support](#shared-workflow-test-support).

### Shared workflow test support

The session-scoped `workflow_data` fixture parses the checked-in
`.github/workflows/ci.yml` once. `filter_path_patterns` derives the
performance-relevant paths from that same model. The workflow contract tests
consume the parsed model directly, while the behavioural tests use both
fixtures to exercise the gate and its summary against the checked-in
configuration.

The shared `run_bash` helpers in `tests/helpers/release_workflow.py` and
`tests/helpers/workflow_steps.py` remove inherited `BASH_ENV` before layering
an explicit `env` mapping, so a caller-provided `env["BASH_ENV"]` remains
honoured. Both helpers capture standard output and error as text. The
regression contract for ambient and explicit values is in
`tests/test_ci_workflow_step_bash_env.py`.

The support is split by responsibility: `workflow_types.py` defines the narrow
`TypedDict` shapes; `workflow.py` parses the workflow and provides queries over
its jobs and steps; `workflow_gate.py` contains the pure path matching and
benchmark-admission model; `workflow_shell.py` recognizes commands in `run:`
scripts while ignoring comments and here-document bodies; and
`workflow_recipe.py` answers what a step's recipe says — which shell function
it declares, what a flag is set to, and how a condition binds its operators.
Keep repository access in the fixtures and use these helpers rather than
creating another workflow parser in a test.

`EXTENSION_TEST_TARGETS` gets two separate checks, because neither implies the
other:

- A scan derives the extension-gated modules from the suite itself — those
  requesting the root `rust_streams` fixture, skipping with the shared "Rust
  extension is not installed" reason, or naming `cuprum._rust_backend_native` —
  and requires each one to be a declared target. This is the check that notices
  a *new* gated module being forgotten, which a hard-coded copy of today's list
  never would. The scan is textual and deliberately narrow, so it is a lower
  bound: a module gating through some other idiom goes unnoticed. A companion
  check fails when a signal stops matching anything, so a renamed fixture
  cannot quietly empty the scan instead of failing it.
- Modules that do not gate at all, but belong in the job anyway, are named
  explicitly alongside the reason. `test_extension_requirement_guard.py` is
  one: running it inside the guarded job is what proves the guard stays silent
  when the extension is present, rather than only that it fires when the
  extension is absent.

So add a newly gated module to `EXTENSION_TEST_TARGETS`. If it is boundary
coverage that never skips, add it to the companion list with its reason instead.

Running `make test-extension` without having built the extension is safe: the
guard fails the run with a message naming `make develop`, which is the whole
point of it.

The check runs once per session in `conftest.py`, so it covers every gated
module regardless of how each one gates — fixture, module-level guard, or
availability probe — and a new module cannot opt out by skipping differently.
The decision itself lives in `tests/helpers/extension_requirement.py` rather
than in the root `conftest.py`, because a root conftest is shadowed by the
per-package one and so cannot be imported by name from a test module;
`test_extension_requirement_guard.py` covers it, and reaches the hook through
the plugin manager to check that it actually raises.

CI runs these in a dedicated `extension-tests` job rather than folding the
extension into `typecheck-test`. That is a deliberate constraint, not tidiness:
with the extension present, `test_pipeline.py` trips the file-descriptor close
race tracked by issue `#124` (roadmap 8.1.1) and aborts the interpreter part
way through the suite, reproducibly. Until that is fixed, the extension must
not be installed for the general test run. Widening the job is the natural
follow-up once `#124` lands.

Table 1: modules gated on the compiled extension

| Module                                                  | Covers                                                                                                                                                                           |
| ------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `test_rust_streams.py`                                  | the Rust-backed pump entry point                                                                                                                                                 |
| `test_rust_consume_stream.py`                           | the Rust-backed consume entry point, including the malformed-vector and buffer-size matrix that is the end-to-end regression coverage for `#105` and the I/O-error boundary case |
| `test_rust_streams_boundary_property.py`                | the rejection boundary: invalid buffer sizes and descriptors                                                                                                                     |
| `test_rust_streams_roundtrip_property.py`               | randomized payloads over a real pipe, and that omitting `buffer_size` equals the explicit default                                                                                |
| `test_rust_stream_native_order.py`                      | the compiled boundary's validation order, asserted by calling `cuprum._rust_backend_native` directly rather than through the shim                                                |
| `test_rust_extension.py`                                | extension availability and module surface                                                                                                                                        |
| `test_rust_splice.py`                                   | the Linux `splice` fast path                                                                                                                                                     |
| `test_rust_errno.py`                                    | POSIX `OSError.errno` conversion and subclass selection across the boundary                                                                                                      |
| `test_rust_errno_windows.py`                            | Windows pump raw-handle rejection, writer closure, and consume CRT error-code preservation                                                                                       |
| `test_backend.py`                                       | the extension-dependent backend-selection cases                                                                                                                                  |
| `test_loom_model_conformance.py`                        | cancellation lifecycle trace correspondence to the Loom transition mapping                                                                                                       |
| `test_extension_requirement_guard.py`                   | the fail-loud guard itself                                                                                                                                                       |
| `tests/behaviour/test_rust_streams_behaviour.py`        | the consumer-facing pump and consume scenarios                                                                                                                                   |
| `tests/behaviour/test_rust_streams_errors_behaviour.py` | the exception category each native failure maps to                                                                                                                               |
| `tests/behaviour/test_rust_extension_behaviour.py`      | availability agreeing with the installed native module                                                                                                                           |
| `tests/behaviour/test_stream_backend_pipeline.py`       | pipelines dispatched through the Rust backend                                                                                                                                    |

The behavioural modules are listed for the same reason as the unit ones: their
extension-dependent scenarios skip in the ordinary test jobs, so they were
never boundary coverage there either. Confirm with `pytest -rs` against a
virtual environment that has no extension — ten scenarios report
`Rust extension is not installed`: three in `test_rust_streams_behaviour.py`,
four `Examples` rows in `test_rust_streams_errors_behaviour.py`, and three in
`test_stream_backend_pipeline.py`. `test_rust_extension_availability` is the
exception, and is listed here because it *asserts* the absent case rather than
skipping it, so it passes with or without the extension.

Kani harnesses are reserved for bounded verification of small, high-value state
spaces. Gate Kani-only modules and helpers with `#[cfg(kani)]`, and share pure
test helpers behind `#[cfg(any(test, kani))]` when both proptest and Kani need
the same simulation path. Register new custom cfg names in the workspace lint
configuration so `unexpected_cfgs` warnings remain meaningful.

Run the normal project test gate from the repository root:

```bash
make test
```

`make test` runs the Python pytest batches before the crate tests. The
`test-rust` target uses `cargo nextest run` when `cargo-nextest` is available
and otherwise falls back to `cargo test`, including proptest cases compiled
under `#[cfg(test)]`. It then runs Cargo doctests separately because Nextest
does not execute them. Run the complete Rust lint and formatting gates before
committing Rust changes:

```bash
make check-fmt
make lint
```

### Rust lint baseline

`rust/Cargo.toml` is the authoritative shared Rust lint table and every
workspace member declares `[lints] workspace = true`. `rust/clippy.toml` holds
the shared thresholds: four arguments, 70 lines, and four nesting levels. New
workspace members must inherit these tables rather than replicate or weaken
them.

Cognitive complexity is not gated by Clippy. Clippy's `cognitive_complexity`
scores code after macro expansion, so it counts branching a macro generated.
Whitaker's experimental `macro_aware_cognitive_complexity` gates it at
`max_complexity = 9`, CodeScene's ceiling, over every workspace package, and
`rust/dylint.toml` opts in with
`[whitaker] experimental = ["macro_aware_cognitive_complexity"]`. Fix a finding
by extracting named helpers, never by raising the threshold.

The baseline follows Concordat revision
`cf4333c3f38b55bf3d4d5d2663e2147e2da1cec8` with local extensions for
`missing_assert_message` and environment-method injection. `std::env` readers
and mutators are disallowed in favour of injected environment or
working-directory seams. Fix findings at source; `#[allow]` is not permitted,
and a reasoned `#[expect]` is reserved for macro-expansion artefacts or genuine
floating-point arithmetic.

The workspace cannot forbid unsafe code globally: `cuprum-native-io` and
`cuprum-rust` are the audited syscall and FFI boundaries. `cuprum-streams`
keeps its explicit crate-level prohibition, which the boundary contract checks.
The
[ADR-011 addendum](adrs/adr-0011-audited-rust-boundaries.md#addendum-2026-09-20-lint-baseline-and-target-discovery)
records why that source-level contract complements the shared lint tables. The
Rust 1.88.0 maintenance toolchain provides `clippy` and `rust-analyzer`;
`RUSTFMT_TOOLCHAIN=nightly-2026-05-28` provides `rustfmt`. Linux debug Rustdoc,
Clippy, and doctests use the separately pinned dev-fast configuration, while
MSRV, coverage, release, verification, and Whitaker retain their prescribed
routes.

The Python doctest-warning contract invokes Cargo twice to prove that the
former route accepts a warning and the corrected route rejects it. Each call
has its own finite 3600-second end-to-end watchdog and the pytest mark is 7260
seconds, twice that bound plus a 60-second margin for surrounding work. These
bounds include shared compiler-admission waits because the coordinator has no
parent workload lease, so they are not execution-only budgets; on 2026-11-03 a
270-second bound expired while the captured stream reported 343 requests ahead.
The suite's default 30-second unit-test budget is too short for the two Cargo
calls. Build artefacts stay under the invocation's
`rust/target/pytest-<run-key>/doctest-warning-contract` directory, outside the
temporary fixture source directory. Independent pytest invocations get separate
targets, while both Cargo calls in this test share one target. Both warning
assertions remain mandatory.

### Rustfmt fixture compatibility

The formatter maintenance pin is `nightly-2026-05-28`; Continuous Integration
(CI) provisions it before restoring the supported Rust 1.88.0 project
toolchain. The formatter profile's `fn_single_line` option formats some
`rstest` fixtures into a form that triggers `unused_braces` when the stable
project compiler builds the configured profile. This is a formatter and
`rstest` compatibility constraint, not a lint-policy exception.

Exactly four fixtures carry a direct `#[rustfmt::skip]` while that combination
remains incompatible:

- `rust/cuprum-native-io/src/ownership_tests.rs`: `descriptor_guard`
- `rust/cuprum-streams/src/dispatch_tests.rs`: `pipe`
- `rust/cuprum-streams/src/io_utils/tests.rs`: `pipe`
- `rust/cuprum-streams/src/splice/tests.rs`: `pipe`

Remove each skip only when the pinned formatter formats the source first and
the stable project compiler then compiles the formatted `rstest` fixture with
warnings denied, reporting no `unused_braces` diagnostic. Do not add another
skip merely to preserve a formatter shape. Reproduce the incompatibility with
the pinned toolchains first, then update the exact approved set in
`cuprum/unittests/test_rust_formatter_toolchain.py`. That source contract is
the mutation proof: it scans every Rust source file and fails unless every skip
directly precedes one of the approved `rstest` fixtures. The scan blanks
comments and literals before matching so attribute text quoted in prose or in a
string cannot trip it. Each literal is delimited by its own rules: block
comments track nesting depth to the `*/` that closes the outermost comment, a
raw string closes only on the exact hash count from its opener, and a character
literal is recognized before a plain string so a quoted character does not
desynchronize the scan. Detection of real attributes is unaffected: the
contract still reports the offending file and line for a skip that does not
precede an approved fixture.

Run Kani separately because it is a bounded model checker rather than a normal
unit-test runner. Install the pinned Kani through the shared
`install-prover-tools` action's installer (`prover-tools kani install`), then
run the boundary harness from the repository root:

```bash
make boundary-kani
```

`make boundary-kani` confirms the pinned Kani `0.67.0` installation, discovers
the proofs in `cuprum-native-io` and `cuprum-streams`, checks the discovered
identities against `tools/kani/HARNESSES`, and runs each harness under the
pinned `rust-prover-tools` supervisor. The reviewed inventory holds 13
identities: seven in `cuprum-native-io` and six in `cuprum-streams`. The six
UTF-8 decoder harnesses were removed with the `encoding_rs` adoption; the
safe-policy proof set is the six pump-machine harnesses. The supervisor
qualifies `$HOME/.kani/kani-0.67.0` once and derives every exact `cargo kani`
invocation from it, so the target does not set `KANI_LIBRARY_PATH`. A new or
renamed proof requires updating `tools/kani/HARNESSES`; the static contract
test and the pre-run inventory check both fail closed until it is reviewed.

The supervisor policy is configurable through Make variables:

- `KANI_INSTALLATION`: qualified release root, default
  `$HOME/.kani/kani-0.67.0`.
- `KANI_HARNESS_TIMEOUT`: per-harness wall-clock seconds, default 1200.
- `KANI_SAMPLE_INTERVAL`: resource sampling seconds, default 0.1. The 13
  current proofs finish in under five seconds (the longest observed is 4.17
  seconds), so the supervisor's five-second default would take no measurement
  for any of them.
- `KANI_HEARTBEAT`: silent-prover heartbeat seconds, default 15.
- `KANI_WATCHDOG_MIB`: host available-memory floor in MiB, default 1024.

Evidence is written beneath `rust/target/boundary-verification/` as
`kani-harnesses.json`, `kani-evidence.jsonl`, and `kani-report.json`; the
workflow archives the directory. `KANI_INSTALLATION` is separate from the
`KANI_CACHED_BIN` PATH entry: the installer places the `cargo-kani` and `kani`
frontends in `.cache/boundary-kani/bin`, and `cargo kani setup` fills the
release root the supervisor qualifies.

`tools/rust-prover-tools/REF` and the `prover-tools-sha` input of every
`install-prover-tools` call move together. `tests/test_ci_rust_boundaries.py`
pins their parity, and the installer revision decides the supervisor and every
digest the installer checks, so a change to one without the other is a
mismatch, not a partial upgrade.

When adding new Kani proofs, keep the bounds explicit with attributes such as
`#[kani::unwind(N)]`, include `kani::cover!` statements for the intended
boundary cases, and avoid broad symbolic comparisons that force Kani through
large allocation-heavy standard-library internals unless the proof genuinely
requires that surface.

### Side nightlies and the compatibility pin: named exception

The toolchain-pin policy (DF12-102) asks for one toolchain source per
repository, a daily Dependabot `rust-toolchain` entry, and no dated nightly in
CI beyond the toolchain file's own. Cuprum records two named exceptions to it,
and neither is a defect to repair.

- **Compatibility pin.** `rust/rust-toolchain.toml` pins the supported
  compiler, which is also the MSRV (`rust-version` in the workspace). It is
  held deliberately: the MSRV check, coverage, release and verification routes
  rely on it, and a Dependabot bump would raise the floor silently. For that
  reason `.github/dependabot.yml` carries no `rust-toolchain` entry for
  `/rust`. Raise the pin by hand, together with `rust-version` and the MSRV
  documentation.
- **Side nightlies.** Three tools need a nightly of their own, each independent
  of the project compiler and of the others: `RUSTFMT_TOOLCHAIN` (rustfmt),
  `DEV_FAST_TOOLCHAIN` (the optional Cranelift backend and its Clippy) and
  `MIRI_TOOLCHAIN` (Miri). Each moves on its own schedule, because a nightly
  that carries one tool's component or option may lack another's. The Makefile
  is the single source for all three. The CI literals in
  `.github/workflows/ci.yml`, `.github/workflows/rust-boundaries.yml` and
  `.github/actions/setup-dev-fast/action.yml` mirror those values, and the
  contracts in `cuprum/unittests/test_dev_fast_contract.py`,
  `cuprum/unittests/test_rust_formatter_toolchain.py` and
  `cuprum/unittests/test_toolchain_pins.py` fail when the dev-fast or formatter
  mirror drifts from the Makefile (the last one checks the `DEV_FAST_TOOLCHAIN`
  value in the `typecheck-test` job of `ci.yml`); the Miri mirror has no such
  contract, so check it by hand. Change a side nightly in the Makefile and in
  every mirror in one pull request.

## Python linting

The import-order contract test invokes Ruff with the repository's
`pyproject.toml` explicitly, so temporary-directory ancestors cannot alter the
check. Its diagnostic assertion follows the `unsorted-imports` rule name
emitted by the pinned checker with the repository's preview setting.

Cuprum uses a seven-stage Python lint gate. Ruff is the first stage and remains
the fast, broad lint pass for formatting-adjacent checks, import order,
docstring *style*, security checks, naming, complexity, and Ruff's native
Pylint-derived rules. `interrogate` is the second stage and enforces docstring
*presence* at 100 per cent across every Python scope: `benchmarks`,
`conftest.py`, `cuprum`, `scripts`, and `tests`. Built-in Pylint checks run
third under the checksum-verified PyPy 8.0.0 Python 3.12 binary, so no
parser-patching shim is required. The pinned `df12-python-lints` plugin runs
fourth under CPython 3.14, `ambrleaks` scans Syrupy snapshots fifth under the
same interpreter, Skylos runs the strict production dead-code scan sixth, and
the blocking nose code-duplication gate runs seventh.

The decisions are recorded in
[ADR-003: Two-tier Python linting](adrs/adr-0003-two-tier-python-linting.md) and
[ADR-004: Interrogate docstring-coverage gate](adrs/adr-0004-interrogate-docstring-gate.md).
The short version is:

- Ruff owns fast feedback and the primary rule set, including docstring style.
- `interrogate` owns docstring coverage: it fails the gate when any
  documentable node — including nested closures, dunder methods, properties,
  test doubles, benchmark helpers, and stub classes — lacks a docstring that
  Ruff's `D` rules do not require. Its
  `[tool.interrogate].ignore_overloaded_functions = true` setting excludes
  overload signatures because Ruff requires their shared docstring on the
  implementation. The implementation still needs a docstring. This exception
  applies only to signatures: no directory or scope is excluded, and the same
  rule applies from the production package down to nested scenario fixtures.
- Pylint owns selected checks that Ruff does not cover, especially logging
  interpolation, pattern matching, generator control flow, environment
  handling, subprocess safety, and selected readability checks.
- Pylint runs under PyPy so that the third tier is isolated from the project
  virtual environment and matches the lint approach used by `leynos/episodic`.
- `$(PYLINT)` uses vanilla `python -m pylint --jobs=0` in an isolated PyPy
  tool environment seeded from the checksum-verified binary above. It pins
  Pylint with `--from 'pylint==$(PYLINT_VERSION)'` and Astroid with
  `--with 'astroid==$(ASTROID_VERSION)'`, currently 4.0.9 and 4.0.4, and
  verifies PyPy 8.0.0, Python 3.12, and both package versions before analysing
  source. Every available core is used (`--jobs=0`). The pinned
  df12-python-lints commit emits each message once per run, so the output
  matches a single worker.
- `$(DF12_PYLINT)` keeps its own `PYLINTHOME` under CPython 3.14, so the two
  Pylint passes never share cache state.
- `$(DF12_PYLINT)` enables every message shipped by
  the pinned `df12-python-lints` commit (`DF12_PYTHON_LINTS_REF`) under CPython
  3.14 while retaining Cuprum's `py-version = "3.12"` semantic baseline.
- `$(AMBRLEAKS)` scans `cuprum/unittests`, `scripts/tests`, and `tests`; exact
  deterministic fixture values that resemble secrets belong in `ambrleaks.toml`.
- `$(SKYLOS)` runs the installed `df12-skylos` command from
  [df12-python-lints](https://github.com/leynos/df12-python-lints) in its own
  `uv tool` environment with Python 3.14, pinned by `DF12_GATES_SHA` (a pin
  separate from the Pylint plugin's commit pin). The package's `skylos` extra
  carries the one Skylos pin. Skylos parses source with that interpreter's AST,
  so the interpreter prevents phantom dead-code findings from newer syntax, and
  the detector's dependencies stay out of Cuprum's application dependency
  closure.
- `$(DUPLICATION)` runs the installed `df12-duplication` command from the same
  pin over the roots in `[tool.nose]` and fails while any family is
  unsuppressed. See "Code-duplication gate" below.

Both commands' behaviour, tests and benchmarks live in df12-python-lints, and
CI runs them through the shared-actions `df12-skylos` and `df12-duplication`
actions. Bumping the package means editing `DF12_GATES_SHA` here and the action
SHAs in `.github/workflows/ci.yml`.

### Markdown formatting

`make fmt` runs `mdtablefix` directly with
`--wrap --renumber --breaks --ellipsis --fences --in-place`, then applies
`markdownlint-cli2 --fix`. `mdtablefix` therefore owns table padding and
paragraph wrapping, while `markdownlint-cli2` owns its rule fixes. Both stages
cover `.md`, `.markdown`, and `.mdx` files.

`make check-fmt` uses `mdtablefix --check` directly, so it does not modify the
worktree. Its `--git --include-untracked` selector covers Git-tracked and
nonignored untracked regular Markdown files while excluding ignored files and
symbolic links. Run `make test-markdown-format` after changing this Makefile
contract.

The gate installs the `mdtablefix` version named by `MDTABLEFIX_VERSION`
through the `leynos/shared-actions/.github/actions/install-mdtablefix` action,
which CI selects as 0.6.1 in both `.github/workflows/ci.yml` and
`.github/workflows/coverage-main.yml`. The shared action accepts `mdtablefix`
0.5.1 or later with no upper bound, installs only a matching prebuilt release,
and fails closed when the runner has no supported archive; it never builds the
formatter from source, and it refuses a binary whose reported version is not
exactly the requested one.

The 0.5.1 floor belongs to the action rather than to Cuprum. The recipes above
need `mdtablefix` 0.6.0 or later, so a lower pin is outside what `make fmt` and
`make check-fmt` support here, and 0.6.1 is the version CI actually installs.
Cuprum's project toolchain remains Rust 1.88.0.

Install the pinned prebuilt version locally with `cargo-binstall` so formatter
output matches CI:

```bash
MDTABLEFIX_VERSION=0.6.1
cargo binstall --no-confirm --locked --disable-strategies compile \
  --install-path "$HOME/.local/bin" "mdtablefix@${MDTABLEFIX_VERSION}"
```

### Docstring structure

Public functions, classes, and methods require comprehensive NumPy-style
docstrings, with examples where appropriate. Prefer single-line docstrings for
private helpers, and use structured NumPy-style sections only to describe
non-obvious behaviour.

When a private helper needs an explanatory paragraph, first inspect whether it
combines query and command responsibilities or unrelated concerns. Split or
extract a focused helper when doing so makes the boundary or invariant local
and simpler. Retain the paragraph when the helper remains cohesive and the
explanation records an unavoidable local constraint.

Run the complete lint gate with:

```bash
make lint
```

`make lint` performs the following commands in order:

1. `$(RUFF) check`
2. `$(INTERROGATE)` —
   `$(UV_RUN_ENV) $(GUARDED_UV) run interrogate --fail-under 100`
   `benchmarks conftest.py cuprum scripts tests`
3. The PyPy-backed vanilla Pylint command stored in `$(PYLINT)`, run twice
   over `$(PYLINT_TARGETS)`: once over `$(PYLINT_STRICT_TARGETS)` and once over
   `$(PYLINT_TEST_TARGETS)`, where only `too-many-lines` is disabled.
4. The CPython 3.14 `df12-python-lints` pass stored in `$(DF12_PYLINT)`, over
   `$(DF12_PYLINT_TARGETS)` — a narrower set than `$(PYLINT_TARGETS)`. DF12
   keeps its established package-root discovery, so the non-package test roots
   named directly for the classic pass are absent from it.
5. The CPython 3.14 `ambrleaks` scanner over unit, script, and behavioural
   test roots.
6. `$(SKYLOS) check`, scanning the `[tool.df12_skylos]` roots for dead code,
   excluding the `[tool.skylos]` exclusions, with gate mode enabled.
7. `$(DUPLICATION) check`, the blocking nose code-duplication gate.

Each stage must pass before the next runs. When investigating a lint failure,
fix findings in execution order, then rerun `make lint` to reach the next
stage. Do not disable df12 messages to absorb existing findings; repair the
assertion, alias, suppression rationale, or dispatch structure instead.

A `# pylint: disable=` pragma cannot silence a df12 message, and reaching for
one costs a cycle rather than saving one. The classic PyPy-backed pass runs
without the plugin, so it cannot resolve the message id and reports
`W0012: unknown-option-value` at each site; the leaf then aborts with
`Error 20` before the df12 pass the pragma was meant to satisfy ever runs. For
`R9104` (`trivial-attribute-wrapper`) the plugin's own message names the
repair: expose a property, or otherwise move the forwarding out of the
function. Reusing a shape the rule tolerates is usually cheaper than the
suppression would have been, because a double whose body does real work, or a
clock shared from an existing helper, is clearer as well as unremarkable to the
rule.

### Code-duplication gate

`make lint` (and the standalone `make duplication` target) runs
`df12-duplication check`, the installed command from df12-python-lints, which
drives the pinned nose detector with the `[tool.nose]` settings in
`pyproject.toml` and fails while unsuppressed duplication families remain. The
command's behaviour, tests and benchmarks live in df12-python-lints, and CI
runs it through the shared-actions `df12-duplication` action. Findings name
every member as a `path:start-end ~ path:start-end` family, with nose's unit
name appended to each location it named, followed by the witness kind and
refactoring value, so a finding can be pasted directly into a refactoring task
or coding-agent prompt. The tool choice, settings, and exception policy follow
[ADR-022](adrs/adr-0022-adopt-nose-duplication-gate.md), which adopts the
decision already recorded as ADR-021 in `leynos/episodic` at revision
`d9e5ac0d254f375e2986f52d91a3b88c117c833b` rather than rerunning a detector
comparison here.

`make duplication` first runs `df12-duplication install`, which downloads the
`nose` release named by `[tool.nose] version` into `.tools/nose` and verifies
it against the digest table shipped in the pinned package; it is a no-op when
the binary is already present and correct. Source compilation never happens, so
a missing release artefact fails provisioning rather than starting a build. Set
`NOSE_BIN` to run a detector provisioned elsewhere; a relative path resolves
against the repository root. `[tool.nose] version` is the only detector pin.

The floor of 24 intermediate-language tokens is a scope decision. Both
directions of drift change what the gate enforces: a lower floor admits
families the reviewed surface excluded, a higher one hides families it
included, and neither is visible in the gate's output, because a family under
the floor is never reported at all. Review any edit to `min-size` in
`pyproject.toml` as a scope change.

A scan that finds no source files is a configuration error, not a pass. nose
reports an empty scope with exit 0 and a summary of `families: 0, shown: 0` —
identical to a genuinely clean tree — so the command also reads stderr for the
warning `no supported source files found under: <root>` and exits 2. This is
what stops a mistyped `roots` entry, or a directory that exists but holds no
Python, from reporting success while scanning nothing. The check keys on the
empty scope alone: a root that does contain sources still returns its findings.

`[tool.nose]` pins what is scanned and how: the `cuprum` package as the root,
with `cuprum/unittests` excluded, `mode = "syntax,semantic,near"` so a change
to nose's defaults cannot widen or narrow the gate silently, a floor of 24
intermediate-language tokens, `surface = "all"` so families nose hides behind
its dashboard ranking are still adjudicated, and `top = 0`, nose's unbounded
spelling, so every family above the floor is adjudicated. The gate was first
accepted with `top = 30`, which was not binding at introduction — the full
surface above the floor was 26 families, falling to 25 once the first
extraction landed — but that is a measurement, not a guarantee, and it
saturated as the package grew. The bound has since been removed rather than
raised, because a positive bound does not merely narrow the view: the
stale-entry report is computed from the families the scan returned, so any
family hidden below the bound makes its allow entry look stale and the gate
instructs the maintainer to delete a reasoned exception whose duplication is
still present. Measured on 2026-10-14: 62 families, all allowed by 50 reasoned
exceptions, with nothing stale and nothing blocking — while re-adjudicating
that same report at `top = 30` emits 30 of the 62 and falsely reports 23 of
those 50 entries as stale. A report whose `summary.families` is above its
`summary.shown`, or whose `summary` disagrees with the `families` array it
accompanies, is refused outright rather than adjudicated; that check is what
makes the claim above structural instead of an observation about one run. The
count moves in both directions: a refactor can pair up two windows that were
previously distinct without duplicating anything on purpose, and it can equally
drop a pair below the floor. The semantic channel reports only exact
intermediate-language equivalence, so the gate blocks on a narrow,
witness-backed subset of semantic duplication; broader Type-4 duplication
remains a review concern.

Treat every new finding as copy-paste until proven otherwise: prefer extracting
the shared logic over suppressing the report. When the parallel structure is
intentional — per-channel observer recorders, independent wire-format
declarations, or distribution namespaces that are deliberately not imported by
the code that declares them — record a reasoned exception:

```shell
make duplication-allow FIRST='cuprum/events.py::ExecEvent' \
  MEMBERS='cuprum/line_stream_events.py::LineStreamEvent cuprum/_pipeline_types.py::_EventDetails' \
  REASON="Three distinct event schemas; no field is interchangeable between them"
```

Keys name locations, not line spans, because spans churn whenever code above
them moves. A key is a repository-relative path glob, optionally suffixed
`::name` to require nose's unit name as well; `::name` keys never match the
fragment-level findings nose reports without a name, such as shared import
blocks. An entry silences a family only when *every* location in that family
matches one of its keys, so a new copy in an unlisted file still blocks the
gate. Use `unit` for a single key and `members` for two or more; the target
rejects a `members` list with fewer than two entries and accepts `FIRST` plus
`MEMBERS` only when both are given on the Make command line, never from the
ambient environment.

`SECOND` is deliberately not a Make variable. GNU Make overwrites a repeated
command-line variable with its last occurrence, so `SECOND=a SECOND=b` would
silently keep only `b` and an exception for a three-member family would be
recorded as covering two. `MEMBERS` carries every location past the first as
one space-separated value, forwarded as its own `--second`; to record entries
with another tool, call `df12-duplication allow` directly and repeat `--second`.

The target refuses empty keys or reasons and stores entries under
`[tool.duplication_gate]`.

The spelling gate does not read a file named `pyproject.toml`. Typos excludes
that basename at any depth, and neither the shared dictionary nor the
`typos.local.toml` overlay lists it, so a misspelling inside a `reason` string
is reported nowhere. This is easy to satisfy by accident: an identically spelled
`reason` in `control.toml` fails the gate while the same line in
`pyproject.toml` passes, which reads as a licence to use the non-Oxford form
rather than as a hole in the check. Keeping reasons in Oxford `-ize` spelling
is therefore on the author, not on the gate. Adjudicating this repository's
cohort turned up four such spellings across the entries here — the agents of
two verbs ending in `-ise`, and one noun for an assignment performed by a
constructor — none of which the gate reported. They were corrected by hand.
Note that this gap is narrow: it covers `pyproject.toml` alone, so prose
*about* those spellings is checked like any other Markdown, and a guide cannot
quote them without tripping the gate it is describing.

The gate reports entries that no longer cover any finding as stale, and
distinguishes an entry whose family has *grown* a location (widen the entry)
from one that no family matches (remove the entry). Growth is only claimed when
the entry named more than one location and the surviving family matches every
one of its keys: a one-key entry's key is a path glob, so any family it still
touches may equally be one the entry never described, and reporting that as
growth would confidently instruct you to re-authorize duplication the entry
never covered. A partial overlap on a multi-key entry is reported as a
path-glob coincidence for the same reason. The scan is untruncated, so a stale
entry means no family in it matched — but that is still not proof the
duplication is gone, because the detector reports *windows* of tokens rather
than the units you wrote, and an extraction can dissolve a window while leaving
the resemblance it caught in place somewhere else. Confirm by reading the
source before removing an entry, and never lower the enforced surface to obtain
a green run.

Allowlist updates take an advisory cross-process lock, so a concurrent writer
waits until the current update completes. The lock coordinates processes that
participate in its protocol; it does not coordinate unrelated editors of the
same file. If a writer is cancelled or interrupted, closing its lock descriptor
releases the lock. Each successful update fsyncs a temporary sibling before
atomically replacing `pyproject.toml` with the destination file's mode
preserved, so concurrent updates cannot overwrite one another. The lock file is
the ignored `.pyproject.toml.df12.lock`.

nose is deterministic: repeated scans of the same tree produce byte-identical
reports without a hash-seed or interpreter pin, so the gate needs no
environment of its own beyond the pinned binary. The gate runs as isolated
tooling through `uv tool run`, so it needs neither the application virtualenv
nor the compiled extension.

### Markdown linting

The `markdownlint` target lints `.md`, `.markdown`, and `.mdx` files with
`markdownlint-cli2` resolved through `$(LOCAL_TOOL_ENV)`, so the tool resolves
from `~/.local/bin` or `~/.bun/bin` even under a minimal `PATH`. Its glob set
matches the CI action and `.markdownlint-cli2.jsonc` honours `.gitignore`; the
configuration also excludes session scratch directories such as `.vtcode/**`.
The target then runs the shared `spelling` recipe, so one invocation covers
both Markdown structure and en-GB-oxendict spelling.

### GitHub Actions workflow linting

`make lint` finishes by running `make github-actions-lint`: `yamllint --strict`
over every tracked `.yml` and `.yaml` file, then `actionlint`. Yamllint
enforces the YAML policy; actionlint enforces GitHub Actions semantics
(expression syntax and context, the workflow schema and `uses:` references) and
runs ShellCheck over the `run:` scripts. The configuration is described under
"YAML lint" at the end of this guide.

The lint job invokes trusted `/usr/bin/make`, so checkout contents cannot shadow
`make`. Before it, the `install-yaml-lint` action of `leynos/shared-actions`
installs the pinned, checksum-verified tools. actionlint 1.7.12 writes each
`run:` body to its ShellCheck child's standard input before starting that
child, so a body larger than the pipe buffer can deadlock once a host's pipe
allocation shrinks (rhysd/actionlint issues 702, 704, and 712). The hung
process has been reported to ignore `SIGTERM`, so a stuck gate may need
`SIGKILL`.

### Skylos dead-code policy

Skylos analyses production code only: `cuprum/unittests` is excluded so
test-only references cannot keep a production symbol live. It runs with
`--no-grep-verify`, which prevents repository-wide text matches from masking a
dead production symbol, and its strict gate configuration is in
`pyproject.toml`.

Remove confirmed dead code. Do not suppress a finding until its runtime caller
has been verified. For framework callbacks, protocol implementations, or other
implicit callers, add a narrowly typed entry-point record in
`[tool.skylos.dead_code]`, using the symbol's full name and a reason naming the
caller; declare methods as `type = "method"`. If that model cannot describe a
verified false positive, record a named exception with:

```bash
make skylos-allow SYMBOL=handler REASON="Loaded by plugin registry"
```

The target hands both values to `df12-skylos allow`, which rejects empty or
whitespace-only `SYMBOL` and `REASON` values. Use `SYMBOL` rather than `NAME`
because WSL may inject `NAME` with the hostname. It stores the reason in
Skylos's documented allow list. The command serializes updates with the ignored
`.pyproject.toml.df12.lock` file. Never use a broad or unreasoned exception.

The roots live in `[tool.df12_skylos]` and the exclusions in `[tool.skylos]`.
Run `df12-skylos validate-config` (through the `$(SKYLOS)` macro) after
changing entry-point rules.

Documentation is a liveness signal, and it has a silent size ceiling. A
`SKY-U001` that appears after a docs-only change may mean the documentation
crossed that ceiling rather than that the symbol died; check whether the symbol
still has a runtime caller before silencing it.
[ADR-003: Two-tier Python linting](adrs/adr-0003-two-tier-python-linting.md)
records the ceilings and what to do about them.

The Makefile contracts are parsed by the pinned `makeutil` executable;
`make test` verifies that the parser is available before running the test
suite. In CI the jobs that run the Makefile contracts install it with the shared
`install-makeutil` action, pinned by commit, which installs makeutil's
prebuilt static binary and verifies it against a digest table pinned in the
action. The mutation lane installs it through the shared mutation workflow's
`install-makeutil: true` opt-in, which puts the parser on the mutants job's
`PATH`. The action keeps its own cache of the binary, keyed on the version,
target and pinned digest, and re-verifies a restored binary before trusting it,
so this repository's tool cache neither carries makeutil nor skips its install.
Each install step sets one input, `bin-dir`, to a directory under
`runner.temp`, because the action's default, `~/.local/bin`, is archived by
this repository's tool cache. It has no `run` key and names no version, so the
version is the one the action ships; the step after it, `Verify makeutil`,
requires `makeutil --version` to equal the version the action reports and a
complete parse of the `Makefile`. It never names a version.
`tests/test_ci_makeutil_install.py` holds the arrangement, using the step
shapes in `tests/helpers/ci_makeutil.py`: the helper asserts the action's name
and a full 40-character commit SHA, never a particular SHA, so a Dependabot
bump of the workflows needs no edit there. The shared predicate is
`uses_shared_action(uses, name)` in `tests/helpers/ci_shared_actions.py`; the
action constants (`SETUP_RUST`, `GENERATE_COVERAGE`, `INSTALL_ACTION`) are bare
action names, and `cuprum/unittests/test_uses_shared_action.py` holds its
accept and reject cases and property tests. The coverage action is covered by
the same shape-only rule: the guarantee that a pull request never publishes a
baseline, including under `publish-baseline: always`, is owned and tested in
`leynos/shared-actions` where the save decision lives, and
`tests/test_ci_ratchet_publication.py` keeps only the caller-side contract. The
makeutil contract also refuses any other route that fetches or builds makeutil,
and any job-level copy of a pin.

For local test runs, put `makeutil` on `PATH` before running `make test`:
download `makeutil-x86_64-unknown-linux-musl` (or the `aarch64` build) from the
release of the version the `install-makeutil` action defaults to, listed at
<https://github.com/leynos/makeutil/releases>, and verify it against the digest
for that version and target in the `_DIGESTS` table of `makeutil_plan.py` at
the pinned action revision (under `.github/actions/install-makeutil/scripts/`).
That table is immutable at the pinned commit; the release's own `.sha256` asset
is replaceable together with the binary, so it is no independent anchor. Then
install the binary as `makeutil`.

### Spelling policy

`make spelling` is the whole gate. It runs the shared
[typos-config-builder](https://github.com/leynos/typos-config-builder) at the
version pinned by `TYPOS_CONFIG_BUILDER_VERSION`, which regenerates
`typos.toml`, runs Typos itself with British English and Oxford `-ize`
conventions, then runs the shared phrase check. `--scope all` passes every
tracked file, so the policy governs code identifiers, comments, docstrings,
string fixtures, and prose. Only spellings required by external contracts or
deliberate spelling-test fixtures are exempt. `make lint` and
`make markdownlint` both depend on this recipe.

`typos.toml` is regenerated from the live shared dictionary and the
`typos.local.toml` overlay on every run, so it is never drift checked in CI. A
shared dictionary change reaches this repository on its next run without any
change here. Never edit `typos.toml` by hand.

Put an unavoidable external-contract spelling or a deliberate spelling-test
fixture in `typos.local.toml` as a narrowly anchored `[patterns] ignore` entry.
Document the specific upstream contract or fixture beside the entry. Do not
accept a globally incorrect Oxford form under `[words] accepted`.

A mask that should relax documentation without relaxing source belongs under
`[patterns] markdown_only`. The builder withholds each listed expression from
the merged `[default]` ignore set and renders it under a `[type.markdown]`
table scoped to `*.md` instead. This repository confines the fenced-block mask
that way, because ADR 009 requires Oxford spelling in source identifiers and
masking fenced blocks everywhere would let a misspelled identifier through.
Inline code spans stay checked in every file; a backticked identifier that must
keep another spelling gets its own narrow `ignore` entry instead.

The builder fetches the shared dictionary over HTTPS only, refuses any redirect
that would downgrade the connection to plain HTTP, binds its cache to the
content digest, falls back to a valid stale cache on a transient failure, and
reports each of those decisions through structured logging.

Ruff and ty are invoked through pinned `uv tool run` commands rather than
floating host tools. `RUFF` expands to
`$(RUFF_ENV) $(UV_RUN_ENV) $(GUARDED_UV) tool run`, followed by
`--from 'ruff==$(RUFF_VERSION)' ruff`; `TY` expands to
`$(UV_RUN_ENV) $(GUARDED_UV) tool run --from 'ty==$(TY_VERSION)' ty`.
`RUFF_VERSION` is a lazy `?=` default resolved through the host interpreter
already selected for the environment guard (`scripts/read_tool_pin.py`,
standard library only), which reads the exact `ruff==` requirement from the
`pyproject.toml` dev group. That host interpreter must be Python 3.11 or later
because the reader uses `tomllib`; an older interpreter fails with a diagnostic
naming the required version and the `UV_GUARD_PYTHON` override rather than a
bare import error. No uv invocation or environment sync happens during Make
expansion, a target that does not expand `$(RUFF)` never performs the lookup,
and a command-line `RUFF_VERSION` override bypasses it. If the manifest
declaration is missing or malformed, Make fails with the reader's diagnostic
before invoking Ruff. `TY_VERSION` remains a Makefile default of `0.0.74`; the
workflow-level `TY_VERSION: '0.0.74'` environment value in
`.github/workflows/ci.yml` overrides that default, and the pin-parity contract
test keeps the literal sites, the canonical manifest pins, and `uv.lock`
aligned. The `typecheck` recipe passes `--python .venv` so the tool-run ty
process checks the project environment. `interrogate` runs through
`$(GUARDED_UV) run` in the `lint` recipe, as `RUFF` and `TY` do.

Because `interrogate` requires a docstring on every documentable node,
documenting a large module can take it over the project's 400-line ceiling
enforced by Pylint's `too-many-lines`. Split the module by feature rather than
suppressing the limit; this is why the pipeline dataclasses live in
`cuprum/_pipeline_types.py` and the observation builders in
`cuprum/_pipeline_observations.py`, both re-exported from
`cuprum/_pipeline_internals.py` rather than declared inline. The coverage gate
applies to tests, benchmarks, and scripts as well as the production package.
Most gaps there are nested helpers whose docstring would merely restate the
enclosing fixture; when that happens, give the helper a name and a one-line
docstring that states its intent, and keep single-line docstrings on scenario
dataclasses and adapters. Do not exclude a scope or a name pattern from the
gate; a broader exclusion only hides the next undocumented helper. The
overload-signature exception described above does not change which directories
the gate checks.

### Lint Makefile variables

The root `Makefile` exposes the following lint-related variables:

<!-- markdownlint-disable MD013 -->

Table: Lint-related Makefile variables and their defaults.

| Variable                | Default                                                                                | Purpose                                                                                                                                                   |
| ----------------------- | -------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `VENV_TOOLS`            | `pytest ruff`                                                                          | Tools checked in the project virtualenv; Ruff uses its pinned command.                                                                                    |
| `RUFF_VERSION`          | Resolved from `pyproject.toml`                                                         | Exact Ruff release read at recipe expansion; override on the command line for diagnosis.                                                                  |
| `RUFF_ENV`              | `RAYON_NUM_THREADS=1`                                                                  | Keeps Ruff parallelism deterministic for the lint and format gates.                                                                                       |
| `RUFF`                  | `$(RUFF_ENV) $(UV_RUN_ENV) $(GUARDED_UV) tool run --from 'ruff==$(RUFF_VERSION)' ruff` | Pinned Ruff command used by `fmt`, `check-fmt`, and `lint`.                                                                                               |
| `TY_VERSION`            | `0.0.74`                                                                               | ty release supplied to `uv tool run --from`.                                                                                                              |
| `TY`                    | `$(UV_RUN_ENV) $(GUARDED_UV) tool run --from 'ty==$(TY_VERSION)' ty`                   | Pinned ty command used by `typecheck`.                                                                                                                    |
| `INTERROGATE_TARGETS`   | `benchmarks conftest.py cuprum scripts tests`                                          | Directories and files interrogated for docstring coverage.                                                                                                |
| `INTERROGATE`           | Derived command                                                                        | Docstring-coverage command used by `make lint` at `--fail-under 100`.                                                                                     |
| `PYPY312_VERSION`       | `8.0.0`                                                                                | PyPy release whose Linux x86_64 archive seeds the classic Pylint tier.                                                                                    |
| `PYPY312_SHA256`        | Pinned digest                                                                          | SHA-256 the downloaded PyPy archive must match before extraction.                                                                                         |
| `PYPY312_PYTHON`        | `$(abspath .pypy/pypy3.12-v8.0.0-linux64/bin/pypy3.12)`                                | Explicit interpreter path handed to `uv tool run` for the classic tier.                                                                                   |
| `PYLINT_PYTHON`         | `$(PYPY312_PYTHON)`                                                                    | Python interpreter requested by `uv tool run` for the classic Pylint tier.                                                                                |
| `PYLINT_TARGETS`        | Broad roots plus the non-package test directories                                      | Directories and files passed to the classic Pylint pass; `$(DF12_PYLINT_TARGETS)` governs the DF12 pass instead.                                          |
| `PYLINT_TEST_TARGETS`   | `cuprum/unittests scripts/tests tests/behaviour tests/features`                        | Test roots analysed with only `too-many-lines` disabled.                                                                                                  |
| `PYLINT_STRICT_TARGETS` | `$(PYLINT_TARGETS)` minus `$(PYLINT_TEST_TARGETS)`                                     | Targets held to the full classic diagnostic set, including the line cap.                                                                                  |
| `DF12_PYLINT_TARGETS`   | `benchmarks conftest.py cuprum scripts tests`                                          | Directories and files passed to the DF12 Pylint pass; narrower than `$(PYLINT_TARGETS)`.                                                                  |
| `PYLINT_VERSION`        | `4.0.9`                                                                                | Pylint package version supplied to `uv tool run` through `--from`.                                                                                        |
| `ASTROID_VERSION`       | `4.0.4`                                                                                | Astroid package version pinned between the classic and DF12 Pylint passes.                                                                                |
| `PYLINT_CACHE`          | `.cache/pylint/pypy312`                                                                | Worktree-local cache for the classic PyPy Pylint pass.                                                                                                    |
| `DF12_PYLINT_CACHE`     | `.cache/pylint/cpython314`                                                             | Worktree-local cache for the DF12 CPython Pylint pass, kept separate.                                                                                     |
| `PYLINT`                | Derived command                                                                        | Full PyPy-backed Pylint command used by `make lint`.                                                                                                      |
| `DF12_PYTHON_LINTS_REF` | `390ab091…` (full SHA)                                                                 | Commit pinned for DF12 lint tooling; no tag carries the fix.                                                                                              |
| `DF12_PYTHON`           | `3.14`                                                                                 | CPython runtime used for df12 Pylint and `ambrleaks`.                                                                                                     |
| `DF12_PYLINT_MESSAGES`  | All pinned-commit message IDs, incl. `R9112`                                           | Explicit allowlist for the df12 Pylint pass.                                                                                                              |
| `DF12_PYLINT`           | Derived command                                                                        | CPython 3.14 Pylint command loading `df12_python_lints`.                                                                                                  |
| `AMBRLEAKS`             | Derived command                                                                        | Lock-backed snapshot-scanner command used by `make lint`.                                                                                                 |
| `DF12_GATES_SHA`        | `53468d808fb322146f084bc282a83d934c62ebc5`                                             | Pinned df12-python-lints commit providing the Skylos and duplication gates.                                                                               |
| `SKYLOS`                | Derived command                                                                        | `df12-skylos` under Python 3.14; the package's `skylos` extra carries the one Skylos pin.                                                                 |
| `DUPLICATION`           | Derived command                                                                        | `df12-duplication`; `[tool.nose] version` is the only detector pin.                                                                                       |
| `LOCAL_TOOL_ENV`        | POSIX: derived `PATH`; Windows: empty                                                  | On POSIX, adds local binary directories before invoking tools; on `Windows_NT`, preserves the PATH `setup-uv` configured.                                 |
| `UV_ENV`                | `UV_CACHE_DIR=.uv-cache UV_TOOL_DIR=.uv-tools`                                         | Keeps `uv` cache and tool installs local to the worktree.                                                                                                 |
| `UV_RUN_ENV`            | `$(LOCAL_TOOL_ENV) $(UV_ENV)`                                                          | Shared environment prefix for locked `uv run` commands and the pinned `uv tool run` commands used by `$(RUFF)` and `$(TY)`.                               |
| `UV`                    | `uv`                                                                                   | Executable the environment guard wraps; remains overridable for diagnosis.                                                                                |
| `UV_GUARD_PYTHON`       | Resolved absolute `python3` (POSIX) or `python` (Windows)                              | Host interpreter that runs the guard before the project environment is acquired. It is resolved at parse time so a restricted recipe PATH cannot hide it. |
| `UV_GUARD_SCRIPT`       | `$(CURDIR)/scripts/environment_lock.py`                                                | Launcher path used by every guarded operation.                                                                                                            |
| `UV_GUARD_TIMEOUT`      | `3600`                                                                                 | Seconds a contender waits for the lock before exiting with status 75.                                                                                     |
| `UV_GUARD`              | Derived                                                                                | Launcher prefix carrying the worktree and bounded wait.                                                                                                   |
| `GUARDED_UV`            | `$(UV_GUARD) $(UV)`                                                                    | The guarded uv command every Make recipe uses.                                                                                                            |

<!-- markdownlint-enable MD013 -->

Override these variables only for local diagnosis. For example, to lint a
single module with the classic Pylint pass:

```bash
PYLINT_TARGETS=cuprum/sh make lint
```

Overriding `PYLINT_TARGETS` does not narrow the DF12 pass, which reads
`DF12_PYLINT_TARGETS`. Set both to restrict either pass to one module.

Do not change the PyPy, Pylint, or Astroid pins casually. Their runtime
identities are part of the lint contract, `verify-classic-pylint` and
`verify-df12-pylint` assert them before each pass, and
`make pylint-integration` exercises the assertions. A new Pylint release can
change lint behaviour without any repository change, so treat the whole trio
like any other toolchain update. Update the `df12-python-lints` development
dependency and `DF12_PYTHON_LINTS_REF` together so the Pylint plugin and
standalone scanner select the same full commit SHA. The pin is a commit because
no release tag carries the fix that stops `--jobs` from repeating each message
once per worker. When a tag carries it, both references may return to that tag;
until then, update both references to the new commit together.

### Episodic lint policy

Cuprum imports the lint policy used by `leynos/episodic` rather than inventing
a separate house style. The imported policy consists of:

- Ruff `target-version = "py312"` for Cuprum's supported Python baseline.
- Ruff banned `typing.*` generic aliases, requiring modern built-in generics or
  `collections.abc` and `contextlib` equivalents.
- Test-file exceptions for assertion-heavy tests and pytest method conventions.
- A focused Pylint configuration that disables all messages by default, then
  enables only the selected messages that complement Ruff.
- A PyPy-backed vanilla Pylint invocation in an isolated tool environment,
  pinned to specific PyPy, Pylint, and Astroid releases.
- Every message shipped by the pinned `df12-python-lints` commit, including
  `R9112`, executed under CPython 3.14.
- `ambrleaks` coverage for unit, script, and behavioural Syrupy snapshots.

This means new code should prefer:

```python
from __future__ import annotations

import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def names(values: cabc.Iterable[str]) -> list[str]:
    return list(values)
```

Use `typing as typ` for `TYPE_CHECKING`, casts, aliases, and other `typing`
helpers that are not banned. Use `collections.abc` imports inside
`typ.TYPE_CHECKING` when annotations are deferred and the names are only needed
for type checking.

### `pyproject.toml` lint configuration

The canonical lint configuration lives in `pyproject.toml`:

- `[dependency-groups] dev` pins `ruff==0.16.4`. The pin exists so that Ruff's
  version — and therefore its rule set and preview-rule behaviour — is
  reproducible between developer machines and CI; an unpinned Ruff could
  silently gain or lose findings when a new release ships. The Makefile resolves
  `RUFF_VERSION` from this declaration at recipe expansion, so there is no
  second Ruff version literal to update; the pin-parity contract test in
  `cuprum/unittests/test_toolchain_pins.py` keeps the manifest pin and
  `uv.lock` aligned (alongside the literal `ty` pins) without asserting any
  specific version.
- `[tool.ruff]` sets line length, preview mode, and target Python version.
- `[tool.ruff.lint]` selects the active Ruff rule families; the selection
  mirrors the `episodic` repository's configuration, including `TD` (require
  authors and issue links on TODO comments). Individual rules that Ruff 0.17
  renamed (`PLR0202`, `PLR0203`, `PLR6301`, and the `per-file-ignores` entries
  for `PLR0913`, `PLR0917`, `FBT001`, and `ASYNC240`) are selected or ignored
  by stable rule code so the same configuration lints cleanly under both
  `ruff==0.16.4` and the 0.17.7 Dependabot candidate. `extend-ignore` also
  silences 0.17's `RUF101` (renamed rule in a suppression comment) and `RUF201`
  (rule code used as a selector) style diagnostics while the manifest pin
  remains on 0.16; suppression comments keep the rule names 0.16 understands,
  which 0.17 still accepts as redirects.
- `[tool.ruff.lint.per-file-ignores]` records test-specific exceptions,
  including:
  - `FBT001` (`boolean-type-hint-positional-argument`) is ignored for
    `**/test_*.py` because parameters bound by `@pytest.mark.parametrize` or
    Hypothesis `@given` are data rows, not API flags, and pytest's
    signature-based binding rules out keyword-only parameters.
  - `scripts/tests/conftest.py` carries `assert` and `PLR6301` (`no-self-use`)
    exemptions because it is test-support code outside the test globs,
    whose stub opener must keep the `OpenerDirector` instance-method
    shape.
- `[tool.ruff.lint.flake8-import-conventions]` and
  `[tool.ruff.lint.flake8-import-conventions.aliases]` enforce import aliases
  such as `typing as typ` and `collections.abc as cabc`.
- `[tool.ruff.lint.flake8-tidy-imports.banned-api]` bans deprecated
  `typing.*` aliases and explains each replacement.
- `[tool.ruff.lint.pylint]` sets Ruff's Pylint-derived thresholds.
- `[tool.ruff.lint.pydocstyle]` and `[tool.ruff.lint.pydoclint]` configure the
  `DOC` docstring-consistency gate; see
  [Docstring consistency gate](#docstring-consistency-gate) below.
- `[tool.pylint.main]`, `[tool.pylint.design]`, and
  `[tool.pylint."messages control"]` configure the second-tier Pylint pass.
- `[dependency-groups].dev` selects the pinned `df12-python-lints` commit
  (`DF12_PYTHON_LINTS_REF`), matching the standalone scanner. The enabled
  message list includes `R9112` (`prefer-type-statement`).
- `ambrleaks.toml` contains narrow value allowlists for deterministic public
  fixture data that matches a scanner pattern.

When changing lint policy, update both `pyproject.toml` and this guide. If the
change alters the architecture of the lint gate, update
[ADR-003](adrs/adr-0003-two-tier-python-linting.md) as well.

### Ruff `ASYNC` (flake8-async) policy

Cuprum selects the Ruff `ASYNC` (flake8-async) rule family in
`[tool.ruff.lint]` so async-correctness lints run as part of `make lint`. The
two that matter for the subprocess surface are `ASYNC109` (async functions that
take a `timeout` parameter) and `ASYNC240` (blocking `pathlib` calls inside an
async function). The family guards the async subprocess code against
callee-owned deadlines and accidental blocking I/O.

Two suppressions are scoped as narrowly as possible rather than disabling the
family:

- **Public API and the prepared-run helper
  (`# ruff: ignore[async-function-with-timeout]`).** `SafeCmd.run` and
  `Pipeline.run` keep their documented `timeout` parameter, which deliberately
  mirrors `subprocess.run(timeout=...)`. `ASYNC109` would instead have the
  caller own the deadline through `asyncio.timeout()`, but the parameter is
  public, documented ergonomics, so each definition carries a per-line
  `# ruff: ignore[async-function-with-timeout]` with a rationale comment rather
  than dropping the parameter. Two sites carry the suppression in total: the
  two public methods above. The internal helper `_run_prepared_command` no
  longer takes the deadline as a parameter of its own — it receives the
  already-resolved deadline inside the run's resolved-inputs bundle — so it
  carries no suppression. The deadline itself stays caller-owned: the wait
  helpers apply it with `asyncio.timeout()` rather than taking a `timeout`
  parameter of their own (see
  [ADR-007](adrs/adr-0007-subprocess-execution-module-boundaries.md)).
- **Test scaffolding (`per-file-ignore`).** `ASYNC109` and `ASYNC240` are
  ignored through `[tool.ruff.lint.per-file-ignores]` in `pyproject.toml` for
  two modules — `cuprum/unittests/test_observe_stdin_early_close.py` and
  `tests/behaviour/_execution_runtime_support.py`. Their async scaffolding
  polls a PID file with asyncio-only helpers, so a `timeout` parameter and
  blocking `pathlib` calls are acceptable there; the async-native path libraries
  (`trio.Path` / `anyio.Path`) that `ASYNC240` recommends are not in use. A
  third module, `cuprum/unittests/test_pipeline_teardown_cancellation.py`,
  shares only the `ASYNC240` exemption, for the same reason as the two modules
  above: it polls a cross-process marker file that no asyncio primitive can
  observe. Naming these paths rather than globbing `**/test_*.py` stops
  unrelated and future async tests inheriting the exemption silently. The
  rationale is recorded next to each ignore in `pyproject.toml`.

When changing either suppression, keep the `pyproject.toml` comments and this
section in step.

### Ruff 0.17 compatibility

Ruff 0.17 renames several rule names (for example
`docstring-extraneous-exception` to `extraneous-docstring-exception`,
`no-self-use` to `unused-self`, and `blocking-path-method-in-async-function` to
`blocking-path-call-in-async-function`) and adds `UP052`
(`context-manager-iterator`) and `ASYNC401` (`pytest-raises-exception-group`).
To keep one configuration linting cleanly under both the manifest pin
`ruff==0.16.4` and the Dependabot 0.17.7 update: generator-based context
managers annotate their return type with `cabc.Generator[T, None, None]` or
`cabc.AsyncGenerator[T, None]`; tests that assert on exception groups match
them with `pytest.RaisesGroup(...)`; and `pyproject.toml` uses stable rule
codes in `select`, `extend-ignore`, and `per-file-ignores` with `RUF101` and
`RUF201` ignored as described above. Once the manifest pin moves to 0.17,
remove those two ignores and rename the suppression comments and selectors to
the 0.17 spellings.

### Docstring consistency gate

Ruff's `DOC` rule family, configured under `[tool.ruff.lint.pydocstyle]` (NumPy
convention, section order Parameters -> Returns -> Raises) and
`[tool.ruff.lint.pydoclint]`, checks that a docstring's structured sections
match the signature it documents:

- `DOC201` — a value-returning function documents no `Returns` section.
- `DOC402` — a generator documents no `Yields` section.
- `DOC501` — an exception raised directly in the function body is not
  documented in a `Raises` section.
- `DOC502` — a documented exception is not raised directly in the function
  body (it only propagates from a callee).

`ruff==0.16.4` is pinned in the dev dependency group because the `DOC` rules
are preview-only (`[tool.ruff]` sets `preview = true`). An unpinned Ruff could
change which docstrings pass the gate and make it non-reproducible between
machines and CI. The rule-name suppression comment form used throughout this
codebase (`# ruff: ignore[rule-name]`, for example
`# ruff: ignore[docstring-extraneous-exception]`) is itself preview-only in
Ruff 0.16, so `preview = true` and the pinned Ruff version are load-bearing for
every suppression in this codebase, not only for the `DOC` gate.

`[tool.ruff.lint.pydoclint]` sets `ignore-one-line-docstrings = true`, so a
single-line docstring needs no structured sections at all. This drives a
recurring judgement call: a multi-line docstring on a value-returning function
must carry a `Returns` section, so there are exactly two legal shapes — a
one-line summary, or a multi-line docstring with the required sections. An
explanatory paragraph cannot be kept while dropping `Returns`. When a private
helper's rationale is worth keeping but the structured sections would be noise,
the established pattern is to collapse the docstring to one line and move the
rationale to an inline `#` comment immediately above the relevant code.

When an exception merely propagates from a callee rather than being raised by a
literal `raise` in the function's own body, documenting it trips `DOC502`. The
house convention is a scoped suppression on the docstring's closing line, with
a justification naming where the exception comes from:

```python
    """Run the command.

    Raises
    ------
    ForbiddenProgramError
        If the program is not permitted by the active context allowlist.
    """  # ruff: ignore[docstring-extraneous-exception] - propagates from allowlist
```

Use only one such suppression per docstring.

## Maturin pin synchronization and native wheel tests

These checks span three test modules, one per concern — `test_maturin_pins.py`,
`test_maturin_toolchain.py`, and `test_maturin_build.py` — and the helpers
behind them are split across three boundaries.

The **pin-synchronization** checks live in
`cuprum/unittests/test_maturin_pins.py`. They read maturin's version through
the same structured readers as every other tool pin — `read_pyproject_pin` and
`read_lock_pin` from `cuprum/unittests/_tool_pin_support.py` for the manifest
and the lock, and `tests/helpers/strict_yaml.py` for the two YAML sites, which
refuses a document declaring one key twice. A text pattern would accept the
first of a duplicated `MATURIN_VERSION` while GitHub used the last, so the YAML
sites are parsed rather than searched. The `Generator` assertion in
`test_maturin_build.py` reads the installed distribution's metadata instead,
because its subject is the maturin that actually built the wheel.

One helper sits in `cuprum/unittests/_maturin_pin_support.py` because it
genuinely has a second consumer — the threshold this policy asks for before
sharing anything: `MANYLINUX_CONTAINER_SHA256_RE`, used by the container-pin
assertion here and by the generated references in
`test_manylinux_container_ref_properties.py`. Sharing it through the support
module keeps one test module from importing a private name out of another.

The **availability detectors** are tested together in
`cuprum/unittests/test_maturin_toolchain.py`: `toolchain_available` and
`maturin_script_locatable` answer adjacent questions about the same build, and
the wheel test is gated on both.

The **wheel build and toolchain detection** stay in `tests/helpers/maturin.py`,
because they wrap `subprocess` and `sysconfig` probing that does not inline
cleanly: build a wheel (`build_native_wheel_artefact`), report toolchain
availability (`toolchain_available`), and report separately whether maturin's
own script lookup can find its binary (`maturin_script_locatable`).

The build runs `python -m maturin` under the current interpreter, so it uses
whichever maturin that environment provides rather than selecting a version
itself. Two separate mechanisms enforce alignment with the declared pin.
`test_installed_maturin_matches_expected_pin` compares the `pyproject.toml` pin
against the installed maturin distribution's version, read from the current
interpreter's package metadata with `importlib.metadata.version("maturin")` —
the same interpreter that runs the build — and gates on that interpreter being
able to *import* `maturin`, not on a CLI being present on `PATH`. A launcher
found on `PATH` can belong to a different environment from the one the build
uses. The snapshot test asserts the built wheel's `Generator` matches that same
pin, so a wheel built by an unexpected maturin fails the suite.

The **wheel-artefact snapshot** parsers (`wheel_build_snapshot` and its private
helpers) live in the sibling module `tests/helpers/maturin_wheel.py`, keeping
each module below the Pylint module-length limit. `tests/helpers/maturin.py`
re-exports `wheel_build_snapshot`, so import sites use
`from tests.helpers.maturin import wheel_build_snapshot` unchanged.

The re-use policy for all three is to stay that way — do not re-externalize
further helpers until a second concrete consumer exists and the shared
interface can be designed against real requirements rather than anticipated
ones.

**Pin synchronization** (`test_maturin_pins_are_synchronized`) Asserts that the
maturin version declared in `pyproject.toml`,
`.github/workflows/build-wheels.yml`, and
`.github/actions/build-wheels/action.yml` are identical. When updating the
maturin pin, update all three locations and run this test to confirm they are
in step. The pinned version at the time of writing is 1.15.0. The two version
checks are complementary: the pin-synchronization test detects drift across the
three pin locations, while the wheel snapshot's `Generator` assertion detects a
wheel built with an installed maturin version that differs from the expected
`pyproject.toml` pin.

**Aarch64 manylinux container pin**
(`test_manylinux_aarch64_container_is_pinned_to_sha256` and
`test_manylinux_aarch64_container_is_referenced_by_build_step`) Asserts that
`MANYLINUX_AARCH64_CONTAINER` in `.github/workflows/build-wheels.yml` is pinned
to an SHA-256 digest and that `build-wheels.yml` uses the pinned variable in
the Linux aarch64 maturin build step.

When refreshing this container, update the value in
`MANYLINUX_AARCH64_CONTAINER` to
`ghcr.io/rust-cross/manylinux_2_28-cross@sha256:<digest>` and keep the inline
comment to the original mutable reference:
`# ghcr.io/rust-cross/manylinux_2_28-cross:aarch64`.

The deterministic tests assert that the live workflow value is correctly formed
and consumed by the aarch64 build step. The property-based tests prove that the
shared regex accepts every valid 64-character hexadecimal digest and rejects
the unbounded space of mutable tags and truncated digests, giving confidence
beyond any single example.

To update the pinned digest, resolve the tag digest for
`ghcr.io/rust-cross/manylinux_2_28-cross:aarch64`, replace only the value in
`MANYLINUX_AARCH64_CONTAINER`, and rerun:

```bash
uv run pytest cuprum/unittests/test_maturin_pins.py \
    -k "manylinux_aarch64_container"
```

**Installed version check** (`test_installed_maturin_matches_expected_pin`)
Skipped automatically when the `maturin` *module* cannot be imported by the
running interpreter. That is the right boundary rather than `PATH`, because the
build runs `python -m maturin`: a `maturin` launcher earlier on `PATH` can
belong to an entirely different environment from the one the build uses. When
the module is importable, asserts that the installed version matches the pinned
development dependency.

**Wheel build snapshot** (`test_maturin_wheel_build_snapshot`) Requires the
Rust toolchain (`cargo` and `rustc`). Builds a native wheel into a temporary
directory, extracts normalized metadata and layout information, and compares
the result against a [syrupy](https://github.com/syrupy-project/syrupy)
snapshot stored at `cuprum/unittests/__snapshots__/test_maturin_build.ambr`.

To update the snapshot after a maturin or PyO3 bump, run:

```bash
uv run pytest cuprum/unittests/test_maturin_build.py \
    --snapshot-update -k test_maturin_wheel_build_snapshot
```

### Debug Rust-pump early-exit regression

`cuprum/unittests/test_rust_pump_debug_abort.py` checks the Rust pump's writer
ownership on broken-pipe and timeout paths. It requires both the Rust toolchain
and a maturin script that the current interpreter can locate, using
`toolchain_available()` and `maturin_script_locatable()` for those
prerequisites.

The test uses `build_debug_native_wheel_artefact()` without `--release`, so the
debug build retains Rust's I/O-safety assertions. It extracts that fresh wheel
and starts a fresh child interpreter to run the scenarios with
`CUPRUM_STREAM_BACKEND=rust`; this keeps the child from reusing a native module
loaded by the test process. The child must exit successfully, and the test
explicitly rejects `SIGABRT` (`-6`) and `SIGSEGV` (`-11`).

### `maturin_script_locatable()` — native-wheel skip boundary

`maturin_script_locatable()` (in `tests/helpers/maturin.py`) is the shared
probe that decides whether the native-wheel build contract can actually run. It
mirrors `maturin.__main__.get_maturin_path`: maturin resolves its bundled
binary by scanning each `sysconfig` scheme's `scripts` directory for a file
named `maturin`, keyed off the running interpreter's `sys.prefix` — **not**
`sys.path` or `PATH`.

This is deliberately narrower than `toolchain_available()`, and the two answer
different questions:

- `toolchain_available()` — is the `maturin` module importable and are `cargo`
  and `rustc` on `PATH`? It uses `importlib.import_module` rather than
  `importlib.util.find_spec`, because the build runs `python -m maturin`, which
  needs the module to *import*: a module that is merely findable can still fail
  to import.
- `maturin_script_locatable()` — can maturin find its own compiled script the
  way `python -m maturin build` will at runtime?

The two disagree in layered or ephemeral interpreters — most importantly the
`uv run --with mutmut==3.8.1` overlay used by the mutation-testing workflow.
There, the project virtualenv is on `sys.path` (so the module imports and
`toolchain_available()` returns `True`), but `sys.prefix` points at a temporary
environment that never received maturin's script, so `python -m maturin build`
fails with `` Unable to find `maturin` script `` before it can invoke `cargo`.
This previously aborted the whole mutmut baseline. In a normal virtualenv (CI,
`build-wheels.yml`, local `uv run pytest`) `sys.prefix` matches the install
location, the probe returns `True`, and the real build runs — so the skip never
masks a genuine regression.

**Reuse policy.** Any test that shells out to `python -m maturin build` (or
otherwise depends on maturin locating its own binary) — for example a new
wheel-layout, packaging, or reproducibility test — should gate on **both**
`toolchain_available()` and `maturin_script_locatable()`, skipping with a
reason that names `sys.prefix` when the script is unreachable. Tests that only
import the `maturin` Python module, or that inspect pins/metadata without
building, need only the checks they already use and should **not** adopt this
probe. Reuse the existing helper rather than re-deriving the `sysconfig` scan;
extend `maturin_script_locatable()` in place if maturin changes how it locates
its binary.

## Native Rust source-distribution contract

A source distribution must be able to build the optional native extension, so
the Rust workspace travels inside the sdist. `tests/test_native_sdist.py` holds
that contract: it builds a real archive with both packaging frontends and
checks the members that result.

`[tool.uv].source-include` in `pyproject.toml` lists the workspace files the
`uv build --sdist` archive must retain:

- the workspace manifests and pins — `rust/Cargo.toml`, `rust/Cargo.lock`,
  `rust/clippy.toml`, `rust/rust-toolchain.toml`, and `rust/dylint.toml`;
- each crate manifest — `rust/cuprum-rust/Cargo.toml`,
  `rust/cuprum-streams/Cargo.toml`, and `rust/cuprum-native-io/Cargo.toml`;
- all three crate source trees, including each crate's `src/` and the
  integration `tests/` of `cuprum-rust` and `cuprum-streams`.

Cargo build output is excluded: `target` never appears in an archive, so an
sdist carries sources rather than a multi-gigabyte build cache.

Maturin builds its archive from the same workspace, and the
`[tool.maturin].include` entries carry the three files it would not otherwise
copy — `rust/clippy.toml`, `rust/rust-toolchain.toml`, and `rust/dylint.toml`,
all restricted with `format = "sdist"` so they never enter a wheel.

`tests/test_native_sdist.py` verifies both frontends, and it is deliberately
not a unit test: each case builds a genuine archive with `uv build --sdist` or
`uv run maturin sdist`, so the check fails if either frontend stops honouring
the configuration. Its parametrization covers `uv` and `maturin` separately
because the two read different manifest keys and can drift independently.

**When the workspace changes.** Adding, renaming, or removing a crate — or
adding a file a build needs at the workspace root — requires a matching update
in three places: `[tool.uv].source-include` in `pyproject.toml`, the
`[tool.maturin].include` list when the file is a root-level pin, and the
expected-member set in `tests/test_native_sdist.py`. Run the contract with:

```bash
uv run pytest tests/test_native_sdist.py -q
```

## Mutation-testing harness

The mutmut mutation-testing workflow runs the selected test suite from its
`mutants/` working tree. mutmut copies `source_paths` (`cuprum/`), the entries
in `[tool.mutmut].also_copy` in `pyproject.toml`, and its own defaults
(`tests/`, `test/`, `setup.cfg`, `pyproject.toml`, and root-level `test*.py`).
Anything the baseline resolves relative to the repository root must therefore
be declared in `also_copy`.

mutmut skips a declared entry that does not exist without failing, and the
baseline runs pytest with `-x -q`, so an omission surfaces as the first
missing-file or import error only. Audit the suite for root-relative reads
rather than adding one file per failure.

### Declared inputs

Directories are listed before loose files. mutmut creates parent directories
only when it copies a directory, so a loose file listed ahead of the directory
that would create its parent fails with `FileNotFoundError`. `rust/` is copied
piecewise so a local `rust/target/` build directory is never included; the same
rule excludes `build/`, `.cache/`, `__pycache__/`, and `.pytest_cache/`.

That rule governs only the declared entry itself. mutmut copies each declared
directory with `shutil.copytree` and no ignore filter, so a cache nested inside
one — `scripts/__pycache__`, `tests/.pytest_cache`, a stray
`benchmarks/build/` — is copied with its parent even though no entry names it.
`tests/helpers/sandbox_hygiene.py` removes those directories from the sandbox
during mutmut's statistics phase, before any test observes them. The root
`conftest.py` first runs an inlined, stdlib-only bootstrap that deletes every
`__pycache__` before any project package is imported — importing the purger
itself would execute `tests/helpers/__init__`, which imports helpers eagerly —
then runs the full purge immediately after, and re-runs it from
`pytest_configure` for anything created since. Those phases run in the process
that owns the sandbox — statistics collection and the collection pass of a
resumed run, which copies `also_copy` again before listing tests — and every
subprocess the suite starts inherits `MUTANT_UNDER_TEST`, so both calls also
require the directory to be named `mutants` inside a git worktree. mutmut
captures the statistics output and dumps it only when that phase fails; a purge
appears there as `mutation sandbox: purged N generated directories`.
`cuprum/unittests/test_mutation_sandbox_hygiene.py` covers a populated cache
tree, the import-time boundary, and each guard. Its probe copies
`pyproject.toml` into the synthetic checkout first: the probe reaches
`pytest_configure`, which imports `cuprum`, whose trampoline import resolves
mutmut's source configuration from the working directory. A real `mutants/`
tree carries `pyproject.toml` because mutmut copies it, so the synthetic tree
must supply the same input.

Directories:

- `benchmarks/`, `docs/`, `.github/`, and `scripts/`: packages and files
  imported or read by the benchmark, documentation, workflow, release, and
  helper contract tests. `scripts/` is imported at collection time by
  `tests/helpers/` and several `cuprum/unittests/` modules.
- `tools/dev-fast/`: `test_dev_fast_contract` reads `config.toml` and
  `test_dev_fast_adapter` executes the `cargo` adapter.
- `tools/mold/`: `test_dev_fast_prerequisites` reads `VERSION`, and the
  `Makefile` parses it while loading.
- `tools/rust-prover-tools/`: the `Makefile` parses `REF` while loading, so
  every route that dry-runs it — including `test_dev_fast_contract`'s
  protected-route checks — fails without the file.
- `rust/.config/`: the timeout-lane helpers read `nextest.toml`.
- `rust/cuprum-rust/`, `rust/cuprum-streams/`, and `rust/cuprum-native-io/`:
  the wheel-build snapshot test builds from the crates.

Loose files:

- `conftest.py`: the shared root fixture module.
- `README.md`: read while the documentation examples are collected by
  `tests/behaviour/_documentation_examples_support.py`, so its absence fails
  collection before any test runs.
- `.yamllint.yml`: read by `test_workflow_lint_provisioning`.
- `.concordat`: read by `test_rust_dev_build_footprint` and
  `test_dev_fast_contract`.
- `CHANGELOG.md`: read by
  `test_changelog_records_cleanup_telemetry_contract` in
  `cuprum/unittests/test_tracing_native_pump_cleanup.py`.
- `Makefile`: read by `test_toolchain_pins` in
  `cuprum/unittests/test_toolchain_pins.py`, and by the make-based contracts.
- `pyproject.toml`: a mutmut default, declared explicitly so the harness inputs
  stay visible in one place.
- `rust/Cargo.toml`, `rust/Cargo.lock`, `rust/clippy.toml`, `rust/dylint.toml`,
  and `rust/rust-toolchain.toml`: read by the Rust toolchain, build-footprint,
  and wheel-build contracts.

`cuprum/unittests/test_mutmut_config_contract.py` checks this inventory: it
asserts the declared entries exist with the expected kind, that the list is
exactly the inventoried set, that no directory entry names a build output, and
that directories precede the loose files that depend on them. Update the
configuration and this inventory together when a test gains another
repository-root dependency. Run the focused check with:

```bash
uv run pytest cuprum/unittests/test_mutmut_config_contract.py -q
```

### Mutation selection

mutmut rewrites every sandboxed module to import `mutmut` and installs itself
in an ephemeral `uv run --with` overlay. A test that builds an environment of
its own therefore sees the rewritten `cuprum` without the `mutmut` it imports.
Two tooling contracts do exactly that and are omitted from the mutation
selection through `pytest_add_cli_args_test_selection`:

- `cuprum/unittests/test_nextest_route_floor.py` drives `make test-rust`, whose
  `uv run --frozen` creates a project environment with no `mutmut`.
- `cuprum/unittests/test_sh_typing_contract.py` points `ty` at `sys.prefix`,
  which under `uv run --with` is an overlay whose package paths `ty` cannot
  read.

The three `act` scenarios under `tests/integration/` are omitted for a second
reason: they need a container runtime, and `make test` already runs them only
from `test-act`. A mutation selection that collected them would turn on whether
the host has `act` installed, and on scenario expectations that exercise
workflow files rather than `cuprum` source. The recorded-output parser beside
them, `tests/integration/test_act_stream_parsing.py`, is plain string handling
and stays selected.

Two observe-hook dispatch modules are omitted for a third reason: their oracle
compares what the dispatcher scheduled by reading the task's coroutine — its
code object and, for the wrapped result, a frame local. mutmut runs every
mutated function through an async trampoline that creates its own coroutine, so
the oracle sees `_trampoline_wrapper` rather than `_await_awaitable` and cannot
read the original frame. The named examples beside them stay selected: they
attribute `inspect.isawaitable` calls to the dispatcher through
`cuprum/unittests/_observe_hook_dispatch_code.py`, which recognizes both the
function's own code object and the renamed copies mutmut's trampoline builds
(`x_<name>__mutmut_orig` and `x_<name>__mutmut_<n>`), instead of comparing
identity.

The Makefile-reading contracts are omitted or narrowed for a fourth reason:
they parse the Makefile with `makeutil`, a Rust binary that the Makefile's own
`makeutil` target installs locally. The mutation workflow invokes pytest
directly and never runs that target, so the parser is supplied instead by the
mutation lane's `install-makeutil` opt-in (`install-makeutil: true`).
`makeutil` is also a declared required command in `[tool.mutation-preflight]`,
so an absent parser fails as a named finding rather than in the baseline. The
exclusion stays until a hosted run proves the install reaches the baseline; a
parser missing from the sandbox would otherwise fail collection rather than
read the selector as empty. `tests/test_ci_exemption_contract.py`,
`tests/test_ci_recipe_flow_contract.py` and
`tests/test_ci_test_selection_contract.py` are about the selector itself and
are omitted whole. In `tests/test_ci_rust_boundaries.py`,
`tests/test_ci_selection_guard_controls.py` and
`tests/test_distribution_artefacts.py` only the parser-dependent tests are
deselected through `pytest_add_cli_args_test_selection`, so the rest of each
module still runs and can kill mutants. The pinned failure diagnostics from
canary runs on a runner recorded exactly that error, first in one contract and
then in another.

The omitted modules keep running in every `make test`, pull-request gate, and
direct `uv run pytest` invocation; only the mutation harness omits them.
`test_mutmut_selection_contract.py` pins the exclusion list, so widening it
fails the contract, and it asserts each ignored module still exists under a
selected suite root so the exclusion cannot hide a deletion. Do not add a
behavioural test to this list: a test that fails only because of the sandbox
environment belongs here, but a test that can catch a mutant must run.

### Hypothesis in the sandbox

mutmut runs the suite more than once in a single process: statistics
collection, the clean baseline, and then a rerun per mutant in a forked worker.
A class-based `@given` test is therefore observed from a different executor on
each pass, and Hypothesis raises its `differing_executors` health check even
though the test is correct. The root `conftest.py` registers a `mutmut-sandbox`
Hypothesis profile that inherits the suite profile (`deadline=None`) and
suppresses only that check; `[tool.mutmut]. pytest_add_cli_args` selects it with
`--hypothesis-profile=mutmut-sandbox`, so every ordinary run keeps the check
enabled. `test_mutmut_selection_contract.py` pins both the flag and the
profile's contents, including the inherited deadline, so the relaxation cannot
widen into the normal suite and cannot silently drop the suite's own settings.

Suppress a health check this way only when the harness, not the test, creates
the condition. A check that a real test defect triggers must still fail.

The workflow pins `mutmut-version: "3.8.1"` in
`.github/workflows/mutation-testing.yml`. 3.8.1 is the first release whose
statistics hook reads `item.nodeid`; 3.7.0 and 3.8.0 call `item._nodeid`, which
pytest 9.2.0 removed, so the unchanged-source baseline aborted in the stats
phase before any mutant ran (boxed/mutmut#615). It also keeps the 3.7.0
async-generator trampoline fix, which forwards `close()` and `athrow()` to the
wrapped generator; 3.6.0 only iterated, so cleanup in a mutated async generator
stayed pending until loop shutdown and the baseline failed in
`test_bounded_delivery_lines`. `tests/test_ci_mutation_workflow_contract.py`
pins the version the caller passes.

To reproduce the baseline in a fresh sandbox, remove `mutants/` and run the
harness as Continuous Integration (CI) does under Python 3.13:

```bash
rm -rf mutants
uv run --python 3.13 --with mutmut==3.8.1 mutmut run
```

`mutmut run` exits zero when mutants survive; a non-zero exit means the clean
baseline run failed, or mutmut itself errored. Inspect the results with
`uv run --python 3.13 --with mutmut==3.8.1 mutmut results --all true`. The
documentation helpers resolve the repository root from their own location, so
inside the sandbox they read the copied `README.md` and `docs/` files rather
than the working tree.

### Environment preflight and baseline diagnostics

Every failure recorded in `leynos/shared-actions#591` happened before a mutant
was exercised: a sandbox missing a copied file, an interpreter outside the
project's range, an external command that was never installed.
`leynos/shared-actions#698` consolidated that work into one shared preflight
and closed #591; the shared workflow now owns both the prevention and the
diagnosis, so the caller carries no repair job of its own.

The caller opts in with `preflight: true`. Before mutmut enumerates a mutant,
the shared preflight reads `[tool.mutation-preflight]` from `pyproject.toml`
and checks the declared `sandbox_paths` against the copy contract of the mutmut
release the caller pins — not against what merely exists in the checkout — plus
any required command and declared check. A path the run will not materialize in
`mutants/` fails there as a named finding, with the preflight report uploaded
under `always()`, instead of surfacing later as a failing baseline.

`[tool.mutation-preflight].require_commands` names both `make` and `makeutil`,
the two external commands the baseline's contracts invoke: `make` through the
protected-route dry runs and `makeutil` through the Makefile-reading contracts.
Declaring `makeutil` here is what turns its absence into a preflight finding
rather than a baseline error inside the sandbox.

The preflight also runs the declared `makefile-dry-run` check inside a fresh
sandbox copy built from the same contract the mutation run receives. The
Makefile parses its root-relative pins while it loads, so the dry run is the
smallest command that proves they reached the sandbox; it is what caught the
missing `tools/rust-prover-tools/REF` entry that the `also_copy` inventory now
carries.

The pinned caller revision also bounds a failing baseline's output. On failure
the shared workflow uploads `mutation-failure-diagnostics-mutmut` with
`stdout.log`, `stderr.log` and `metadata.json`, independently of whether the
results or statistics files exist, keeping each stream's first 512 KiB so the
earliest error survives. `tests/test_ci_mutation_workflow_contract.py` pins the
`preflight: true` input, and
`cuprum/unittests/test_mutation_preflight_contract.py` pins the declaration to
the audited `also_copy` inventory.

### The forced-fail probe

Before running mutants, mutmut verifies its setup by setting
`MUTANT_UNDER_TEST=fail` and running the tests once. The trampoline raises
`MutmutProgrammaticFailException` from the first trampolined call, and mutmut
accepts any non-zero outcome except pytest's usage-error code: an exception
that escapes the test run is the expected signal, while exit code 4 is refused
and aborts the whole run.

That makes the root `conftest.py` an implicit harness input. Importing the
package under test from the conftest body raises during conftest import, which
pytest reports as a usage error, so mutmut never reaches the first mutant. Keep
`cuprum` imports inside the fixtures that need them, and declare fixture-only
modules under `pytest_plugins` rather than importing them: in the sandbox the
probe then fails where the mutated package actually runs, which is the
condition mutmut tests for. `test_mutmut_selection_contract.py` imports the
root conftest in a fresh interpreter and asserts `cuprum` was not imported.

An ordinary run is unchanged: the fixtures import the same modules when they
first run.

## Rust stream buffer-size validation

`rust/cuprum-rust/src/lib.rs` validates the `buffer_size` argument to
`rust_pump_stream` / `rust_consume_stream` at the PyO3 boundary through
`validate_buffer_size(i64) -> Result<BufferSize, RustStreamError>`. The
validator returns a typed error rather than a `PyErr`, so the message reaches
`PyValueError` through the boundary's single conversion point,
`From<RustStreamError> for PyErr` in `rust/cuprum-rust/src/errors.rs`.
`BufferSize::new(size)` in `rust/cuprum-streams/src/lib.rs` owns the validation
and returns the validated size used by the stream loops. The contract is:
reject non-positive values, values that overflow `usize` on the target
platform, and values above `MAX_BUFFER_SIZE` (1 GiB, `1 << 30`) — the cap
guards against absurd allocations while comfortably exceeding any realistic
transfer buffer (the default is 64 KiB). The Rust boundary cases are property
tested in `rust/cuprum-streams/src/buffer_size_tests.rs`; the Python-side error
mapping is exercised in
`cuprum/unittests/test_rust_streams_boundary_property.py`, and the accepted
arguments in `cuprum/unittests/test_rust_streams_roundtrip_property.py`. Keep
the `_streams_rs.py` wrapper docstrings, `docs/cuprum-design.md`, and the
users' guide aligned with this contract when the cap changes. The
[7 December 2026 audition](buffer-size-representation-audition.md) compared
deranged, Bounded Integer, and nutype at this boundary and retained the
handwritten wrapper; the note records the adapter evidence and the separate
Wireframe clamping comparison.

## Development dependency pins

Test tooling occasionally needs a temporary upper bound while an upstream
project catches up with a newer release. These pins live in `pyproject.toml`'s
`[dependency-groups]` `dev` group — dev-only, never in the runtime
`[project.optional-dependencies]` — each with an inline rationale and a
tracking link, and are lifted once the upstream fix lands.

No pin is currently active. The `pytest<9.1` bound was retired because
`pytest-bdd` 9.0 supports pytest's node-based fixture registration (the
[pytest-bdd#823](https://github.com/pytest-dev/pytest-bdd/issues/823) report,
shipped in the
[9.0 releases](https://github.com/pytest-dev/pytest-bdd/releases)), so the
`PytestRemovedIn10Warning` families no longer appear under the behavioural
suite. Leave `pytest` and `pytest-bdd` unbounded in the `dev` group; a future
cap should carry the same inline rationale and tracking link.

## Gating the paid benchmark job

`benchmark-ratchet` is the longest-running job in `ci.yml` and runs on a paid
`ubicloud-standard-2` runner, declared to `actionlint` in
`.github/actionlint.yaml` alongside the configuration variables the workflows
read. Most pull requests — documentation edits, Dependabot `github-actions`
batches — cannot change pipeline throughput, so a cheap `changes` job, on the
same Ubicloud lane as the check waiting on it, classifies the diff with
`dorny/paths-filter` and publishes a single `bench` output. `benchmark-ratchet`
takes `changes` in `needs` and gates on:

```yaml
if: needs.changes.result == 'success' && (github.event_name != 'pull_request' || needs.changes.outputs.bench == 'true')
```

Three properties of that arrangement are load-bearing:

- **`changes` runs on every event, not only pull requests.** A skipped
  dependency skips its dependants, so gating `changes` itself would stop pushes
  to `main` from benchmarking.
- **Non-pull-request events are never gated.** The run on `main` republishes
  the `benchmark-ratchet-main-baseline` artefact that pull-request runs compare
  against. Gating it fails open: the baseline ages, and regressions stop being
  detected rather than being reported.
- **The filter watches inputs, not just sources.** `cuprum/**`, `rust/**` and
  `benchmarks/**` are the obvious entries; `uv.lock`, `pyproject.toml`,
  `Makefile`, `conftest.py` and `.github/workflows/ci.yml` are there because a
  dependency bump or a change to how the benchmark is invoked can move the
  numbers as readily as a change to the code being measured.

The benchmark checkout sets `persist-credentials: false`, keeping the
repository-scoped token out of the checked-out code's Git configuration. The
benchmark needs Maturin and the development benchmark tooling, so its
optimized, in-place build calls the shared target with the runner's job limit:

```bash
CARGO_BUILD_JOBS="${LINUX_RUNNER_VCPUS}" make develop MATURIN_DEVELOP_FLAGS='--release --skip-install'
```

The baseline client and benchmark scripts are invoked directly with
`UV_CACHE_DIR=.uv-cache UV_TOOL_DIR=.uv-tools uv run python ...`, keeping the
`uv` caches and tools local to the checkout while using the prepared project
environment.

The `changes` job also writes the decision — event, detector status, filter
verdict, and whether the benchmark ran or was skipped — to
`$GITHUB_STEP_SUMMARY` on every run. A skipped job and a broken gate are
indistinguishable in the run list, so that table is where a maintainer auditing
paid-runner spend, or wondering why a pull request has no benchmark report,
reads what happened. Every field is a closed set, so the summaries stay
countable across runs; `benchmark-ratchet` is exactly one of `run`, `skip`, or
`skip-detector-failed`.

That step carries `if: ${{ !cancelled() }}` rather than inheriting the implicit
`success()`. A failed detector is the case most worth recording, because the
benchmark then skips for a reason that has nothing to do with the diff, and a
summary that stops being written exactly when the gate misbehaves documents
only the runs that needed no explanation. When the detector did not produce a
verdict the table says `unknown` rather than `false`: recording `false` would
assert "no performance-relevant changes", which is a claim nothing measured.

Each non-cancelled run also persists a durable observation, per
[ADR-014](adrs/adr-0014-benchmark-gate-telemetry-sink.md); the
[telemetry contract](ci-benchmark-gate-telemetry.md) owns its schema.

The workflow declares `concurrency: ci-${{ github.ref }}` with
`cancel-in-progress` true only for pull requests. A superseded pull-request run
only spends benchmark minutes on a diff nobody will merge; a cancelled `main`
run, by contrast, abandons the baseline upload, so `main` runs are left to
finish.

Be precise about what that does *not* buy. GitHub replaces a pending run when a
newer one arrives and promises nothing about the order runs complete in, so two
merges in quick succession may still publish baselines out of commit order, and
a superseded pending run publishes nothing at all. Concurrency is not an
ordering mechanism; anything that needs monotonic baselines has to enforce it
where the artefact is written.

The gate deliberately names no status function. GitHub inserts an implicit
`success()` into a job's `if:` unless the expression already names one, so a
failed `changes` job skips `benchmark-ratchet` rather than running it. Adding
`always()` reads as a harmless robustness tweak and is the single edit that
turns a broken detector into an unconditional paid run, so a test pins its
absence.

None of this is exercised by ordinary tests — invert the condition and the
suite still passes — so two suites read it back, split by what they assert
rather than by what they parse. Both go through `tests/helpers/workflow.py`,
which owns the parsing and the path model, so neither can pass against a gate
the other does not see:

- `cuprum/unittests/test_benchmark_gate_ci_contract.py` pins the
  *declarations*: the `bench` output wiring, the `needs` edge, the gate
  expression verbatim, the absent status function, the exact filter path set,
  the runner `changes` uses, the summary step's condition, and the concurrency
  policy. Property tests over sampled changed-path sets then check the rule
  those declarations encode — any watched path benchmarks however it is mixed
  with docs, a diff touching nothing watched skips, and a non-pull-request
  event always benchmarks.
- `tests/behaviour/test_benchmark_path_gate_behaviour.py`, with
  `tests/features/benchmark_path_gate.feature`, states the *decision* for pull
  requests a maintainer would recognize: docs-only, a Rust change, a dependency
  bump, a mixed diff, an empty diff, and a push to `main`.
- `tests/behaviour/test_benchmark_gate_summary_behaviour.py`, with
  `tests/features/benchmark_gate_summary.feature`, extracts the summary step's
  script from `ci.yml` and *runs* it under `bash` for each combination of event
  and detector state, then reads back the row it emitted. Asserting that the
  script mentions the right words is not enough: one that emitted nothing, or
  the opposite verdict, would contain the same words. The script touches only
  `$GITHUB_STEP_SUMMARY` and its own environment variables, which is what makes
  running it outside Actions evidence rather than simulation.

### Running the scenarios locally

`make test-act` runs the harness scenarios; `make test` does not, since they
need `act` 0.2.89 and a Docker or rootless Podman runtime. The target refuses
to skip when CI demands them, and
`.github/workflows/benchmark-gate-harness.yml` runs it weekly on GitHub-hosted
`ubuntu-latest`, never the paid one.
[ADR-015](adrs/adr-0015-actions-runner-integration-harness.md) owns the design;
the
[local validation guide](local-validation-of-github-actions-with-act-and-pytest.md)
owns the contract and pins.

The path model handles the two pattern forms the filter is allowed to use — a
literal path, and a `dir/**` prefix — and a companion test fails if a pattern
outside those forms is added, so the model cannot silently stop describing the
filter. Pinning the gate expression verbatim is what keeps the model honest
about the other half: the property and behavioural tests reason with
`benchmark_runs`, which is only evidence about `ci.yml` because the expression
it mirrors is asserted character for character.

## Workflow pins and Dependabot

Dependabot owns the upgrade of GitHub Actions and reusable workflows, including
calls into `leynos/shared-actions`. Contract tests that assert a caller's exact
commit SHA create a lockstep dependency: every time Dependabot opens a bump PR,
the test fails until a human edits the pinned constant to match. That defeats
the purpose of automated dependency updates and turns a routine bump into a
manual chore.

Contract tests may still verify the *shape* of a reusable-workflow caller. Each
call into `leynos/shared-actions` must use an immutable, lowercase 40-character
commit SHA. Tests must not prescribe a particular SHA value: Dependabot owns
revision updates. A behaviour that a caller relies on from a shared action is
guaranteed and tested in `leynos/shared-actions`, where the code lives; Cuprum
keeps no revision allowlist. For example, the coverage action's save decision
excludes pull-request events, and the regression tests for that live upstream.
The same shape rule covers third-party actions pinned in workflow steps, such as
`actions/upload-artifact`: a contract test asserts the
`actions/<name>@<40 lowercase hex>` form rather than a literal revision, so a
Dependabot bump does not fail the suite. Calls do not have to share one
revision; a workflow may pin an action to the commit that provides the
behaviour and compatibility that workflow needs. One exception is enforced
outside Cuprum: the CV-005 contract requires the coverage publisher's
`generate-coverage` generator and `upload-codescene-coverage` uploader to share
one commit pin, so those two must be bumped together.

- Do assert the workflow references the correct reusable workflow path.
- Do assert that every shared-action call uses a full, lowercase 40-character
  commit SHA, while allowing Dependabot to choose the SHA value.
- Do assert the expected `on:` triggers, least-privilege `permissions:`, and
  the inputs the caller relies on.
- Do not hard-code a current SHA value as an expected string.
- Do not fail a test purely because Dependabot bumped the pinned SHA.

```python
import re

SHARED_ACTIONS_RE = re.compile(
    r"^leynos/shared-actions/[^\s@]+@(?P<revision>[0-9a-f]{40})$"
)


def test_shared_actions_use_immutable_revisions(caller_steps):
    matches = [
        SHARED_ACTIONS_RE.fullmatch(step["uses"])
        for step in caller_steps
        if step["uses"].startswith("leynos/shared-actions/")
    ]
    assert matches and all(match is not None for match in matches)
```

If a workflow's behaviour genuinely depends on a feature only present from a
particular commit onwards, express that as a comment or a changelog note, not
as a test assertion on the SHA string.

## Mutation-testing workflow contract tests

This repository runs scheduled, informational mutation testing through a thin
caller workflow,
[`.github/workflows/mutation-testing.yml`](../.github/workflows/mutation-testing.yml),
which delegates to the shared reusable workflow
`leynos/shared-actions/.github/workflows/mutation-mutmut.yml`. The heavy
lifting — running `mutmut` and summarizing survivors — lives in
`shared-actions`; this repository carries only declarative configuration. The
run is **informational only**: it never gates a pull request. Survivors are
reported through the job summary and downloadable artefacts so they can be
triaged into tests, not enforced as a blocking check. Only the Python package
is enrolled: the pinned `mutation-cargo.yml` reusable workflow always fans a
repository-root `cargo-mutants` target out for `workflow_dispatch` full runs,
and Cuprum has no repository-root `Cargo.toml` (the Rust workspace manifest
lives at `rust/Cargo.toml`), so a Rust job cannot ride the shared workflow at
this pin. The mutation targets and test selection are configured separately in
`[tool.mutmut]` in `pyproject.toml` (`source_paths`,
`pytest_add_cli_args_test_selection`, `do_not_mutate`).

The workflow runs in two modes. A **daily schedule** fires a change-scoped run
that mutates only the source files touched within the detection window, so
quiet days are cheap no-ops. A **manual dispatch** (the Actions "Run workflow"
control) mutates the whole package; select a branch in that control to exercise
a feature branch.

The caller passes six configuration inputs:

- `paths` — `cuprum/`, the change-detection glob that decides whether a
  scheduled run has anything to mutate. The flat repository layout puts the
  mutable source directly at the repository root, so change detection watches
  the package itself.
- `module-prefix-strip` — the empty string, because the flat layout has no
  `src/` prefix to strip before module-glob translation.
- `mutmut-version` — `3.8.1`, the first release whose statistics hook uses
  `item.nodeid`, which pytest 9.2.0 requires, while retaining the
  async-generator trampoline fix that forwards `close()` and `athrow()`.
- `install-makeutil` — `true`, so the pinned Makefile parser is on the mutants
  job's `PATH`.
- `prepare-environment` — `true`, so the shared workflow puts the pinned mutmut
  on `PYTHONPATH` for the nested `uv`/`python` processes the baseline spawns,
  which do not inherit the `uv run --with` overlay.
- `preflight` — `true`, so the shared environment preflight validates the
  `[tool.mutation-preflight]` declaration before enumeration.

The `uses:` reference pins the shared workflow to a full 40-character commit
SHA rather than a branch or tag, so a force-push upstream cannot silently
change what runs here. The contract test asserts only that the pin is a full
commit SHA, not a particular value, so Dependabot bumps it automatically
without any accompanying test edit (see
[Workflow pins and Dependabot](#workflow-pins-and-dependabot) above for the
shape-only rationale).

When a scheduled run fails, the `report-failure` job opens an issue that links
to the run. Later scheduled failures add a comment to that issue while it stays
open; once it is closed, the next failure opens a new one. Manual runs do not
report. Survivors do not fail the run, so an issue means that the run itself
broke, for example in the unmutated baseline.

### Workflow contract tests

Because the caller is configuration rather than code,
`tests/test_ci_mutation_workflow_contract.py` pins the shape it must uphold,
failing the pull request when the caller drifts — repointing the pin at a
branch, widening the token scope, or dropping a configuration input — rather
than letting the breakage surface only in a scheduled run. Unlike some sibling
repositories, this module has no `skipif` guard: `.github/` is listed in
`[tool.mutmut].also_copy`, so the workflow file is present inside mutmut's
sandbox and the contract test runs there too.

The module carries the `test_ci_` prefix, so the `tests/test_ci_*.py` pattern in
`PYTEST_TARGETS` collects it and `make test` runs it on every machine. It also
has no dedicated Makefile target, so the focused local command is:

```bash
uv run --with pytest --with pyyaml pytest tests/test_ci_mutation_workflow_contract.py -q
```

A full mutmut pass runs it as well, through the same `also_copy` entry that puts
`.github/` inside the sandbox. The test validates:

- the `uses:` reference targets `mutation-mutmut.yml` pinned to a full commit
  SHA;
- the `with:` block carries exactly the flat-layout configuration, the pinned
  mutmut release, the two prerequisite installs (`install-makeutil: true` and
  `prepare-environment: true`), and `preflight: true`;
- job permissions are least-privilege (`contents: read`, `id-token: write`)
  and the workflow-level default token scope is empty;
- `concurrency` serializes runs per ref without cancelling one in progress;
- the triggers keep the daily 08:20 UTC schedule and a plain
  `workflow_dispatch` with no inputs; and
- the `report-failure` job is the only other job, needs only `mutation-python`,
  runs only for a failed scheduled run, has exactly `issues: write`, uses the
  non-cancelling `report-failure-mutation-testing` concurrency group, and pins
  the shared `report-scheduled-failure` action to a full commit SHA. Its
  runner, timeout, action inputs, step-level conditions and live issue creation
  are intentionally unasserted; the shared action owns the reporting behaviour.

## Compile-time contracts

Some Rust contracts hold only at compile time, so no runtime test can observe
them. They are compiled inside the ordinary build graph rather than by a nested
Cargo build, because a nested build inside a timed test queues behind the
host-wide compiler admission pool, and no per-test timeout can bound that queue.
[ADR-027](adrs/adr-0027-compile-contracts-in-the-build-graph.md) records the
decision and the `trybuild` timeouts that prompted it.

- **Compile-pass cases** are ordinary doctests. The `PyO3` macro shapes,
  including the const-evaluable availability marker, are doctests on the
  extension's `#[pymodule]` and on `is_available` in
  `rust/cuprum-rust/src/lib.rs`. Do not move them into an integration test: an
  integration-test binary that references the extension crate fails to link,
  because `PyO3`'s `extension-module` feature leaves the Python C-API symbols
  unresolved.
- **Compile-fail cases** are `compile_fail,EXXXX` doctests. Rustdoc compiles
  each one against the libraries the test build already produced, and
  `make test` runs them after nextest.

Every compile-fail doctest must:

- name the error code it expects. Only nightly rustdoc, which the dev-fast
  route of `make test` uses, checks it. Stable rustdoc, including the pinned
  1.88.0 that CI uses, accepts any code and passes the case for any compile
  error; and
- share its doc comment with a positive control, a doctest of the same shape
  without the violation that must compile, and have that control import
  everything the negative case does. On a toolchain that ignores the code, the
  control is what stops a broken include or a renamed import from making the
  negative case pass for the wrong reason.

Where one diagnostic could mask another, give each guarded item its own
negative case. A compile-fail doctest passes when the expected error occurs
anywhere in the snippet, so one snippet that exercises two items stays green
when only one of them regresses. The pump machine's privacy contract on the
`mod pump_machine` declaration in `rust/cuprum-streams/src/lib.rs` is the
worked example: one case probes `Transition` and another probes `step`, so
widening either item, even to `pub(crate)`, fails its own doctest while the
other still reports `E0603`. The Windows adapter splits `read_once` and
`write_once` the same way. A case that pins an encapsulation boundary must
include the real module with `#[path]` rather than restating its shape, because
a handwritten copy would only prove the copy private. Such a doctest cannot
live in the file it includes, because rustc rejects a module that includes
itself, so place it on the parent's module declaration.

`cuprum/unittests/test_compile_contracts_build_graph.py` enforces these rules,
reading doc comments through `cuprum/unittests/_rust_doctest_support.py`. It
refuses a `trybuild` dependency or lockfile entry and any Rust source that
starts a nested `cargo` or `rustc`. It requires an error code, a control in the
same doc comment, and a control that imports every name its negative case does.
It also pins the inventory of compile-fail doctests, so add a contract and its
inventory entry in the same change.

The same test keeps the retired `compile_tests` shape from returning. Compile
time contracts run as doctests in the ordinary build graph: do not add a
`[[test]]` target named `compile_tests`, a `tests/compile_tests.rs` or
`tests/compile_tests/main.rs` entry point, or a nextest override whose filter
names `compile_tests` in `[profile.default]` or any named profile.
`docs/coverage-timeout-tiers.md`, "Retired trybuild compile tier", records the
cost history behind the rule.
[ADR-031](adrs/adr-0031-retain-default-nextest-scheduling.md) records the
scheduling decision that follows from it. With the long-running binaries gone,
issue #606's priority and one-slot test-group candidates have no target, so
nextest's default ordering, grouping, and concurrency stay, and the caller-owned
`NEXTEST_TEST_THREADS` setting is the only concurrency control.
`cuprum/unittests/test_nextest_scheduling_baseline.py` refuses a priority, a
test group, or a profile `test-threads` or `threads-required`; a legitimate
future use must update the decision record first.

Doctests in a module compiled only under `cfg(windows)`, such as the
synchronous-handle cases on `read_once` and `write_once` in
`rust/cuprum-native-io/src/windows.rs`, are collected only on Windows. The
`rust-boundaries.yml` native matrix runs `cargo test --doc` for the native
crates on Windows, Linux, and macOS for that reason. Before committing such a
case, check every snippet against the Windows target, for example as a
temporary example built with
`cargo check --target x86_64-pc-windows-msvc --example <name>`.

Run the doctests with:

```bash
cd rust && cargo test --workspace --doc --all-features
```

Before committing a new compile-fail case, verify that it is not vacuous:
weaken the item it guards, confirm that its doctest then fails, and restore the
item.

## Design decisions

### Deterministic fixtures over random data

Fixtures are generated from an SHA-256 counter-mode seeded stream rather than
from `os.urandom` or `random`. This makes every profiling run reproducible from
the same `--seed` and `--raw-bytes` arguments, enabling artefact comparison
across runs and across machines without storing large binary files in the
repository.

### Extracted helper methods in `__post_init__`

`TeeProfileWorkerConfig.__post_init__` delegates to private helpers rather than
containing all validation inline. This keeps the cyclomatic complexity of each
method below the project threshold of 9 while preserving the single-class
boundary. Inlining the helpers back into `__post_init__` would restore a
complexity of 13 and is explicitly rejected.

### Table-driven validation in `TeeProfileDriverConfig.__post_init__`

`TeeProfileDriverConfig.__post_init__` uses a table of `(name, value, minimum)`
triples to validate numeric bounds in a single loop, reducing measurable
cyclomatic complexity while preserving exact error messages.

### Scenario matrix order is a stable contract

The default scenario matrix order is fixed and documented. Callers, snapshot
tests, and CI artefact directories all depend on it. It must not be reordered
without updating snapshot files and any downstream tooling.

## Pipeline stdio policy and cwd conversion

Two canonical helpers own the subprocess spawn flags used by the subprocess
spawn paths:

- `_get_stage_stream_fds(idx, last_idx, *, consumes_stdout, consumes_stderr)`
  in `cuprum/_pipeline_stage_streams.py` is the single source of truth for the
  PIPE-versus-DEVNULL stdio selection when spawning pipeline stages. Its input
  domain is the stage position (first / intermediate / final) crossed with the
  two independent boolean parent-consumption gates. A gate is true when
  capture, that stream's echo, or an idle heartbeat requires the parent to read
  the stream. The first stage reads stdin from `DEVNULL` and every later stage
  from a `PIPE`; a non-final stage always pipes stdout so it can relay into the
  next stage regardless of capture or echo; the final stage's stdout follows
  its own `consumes_stdout` gate, and every stage's stderr follows its own
  `consumes_stderr` gate. `_spawn_pipeline_processes`
  (`cuprum/_pipeline_spawn.py`) routes through this helper — do not re-derive
  the flags inline at pipeline-stage spawn sites, and do not use it for
  single-command spawning.
- `_cwd_arg(cwd)` in `cuprum/_subprocess_context.py` renders an optional
  working directory (`str | Path | None`) into the `cwd` argument for
  `asyncio.create_subprocess_exec`. Every spawn site must use it, so the
  conversion cannot drift between single-command and pipeline paths.

Re-use policy: any new spawn site must call `_cwd_arg`, and pipeline-stage
spawn sites must call `_get_stage_stream_fds` rather than copying the policy.
Changes to stdio selection (for example, adding stdin handling to pipelines)
belong in `_get_stage_stream_fds` so pipeline-stage behaviour and the
exhaustive tests in `cuprum/unittests/test_stage_stream_fds.py` stay
authoritative. That test module covers the full finite input domain (stage
position × the two parent-consumption booleans) and asserts agreement with the
single-command policy on the overlapping cases.

During pipeline startup, the mutable `_SpawnedPipelineStages` accumulator in
`cuprum/_pipeline_spawn.py` retains the processes, capture tasks, start
timestamps, and per-stage relay-diagnostics collectors created so far.
`_spawn_pipeline_stages` fills it one stage at a time, allowing
`_spawn_pipeline_processes` to clean up a partial spawn without losing task or
diagnostic ownership. After startup succeeds, `_run_pipeline` projects those
values into the immutable `_PipelineSpawnResult` used by the wait and
collection paths.

## Output behaviour carrier

`RunOutputOptions` is the canonical carrier for command output behaviour: it
holds the `capture` and `echo` shorthands, the per-stream `capture_stdout`,
`capture_stderr`, `echo_stdout` and `echo_stderr` fields, the idle-reporting
fields `idle_after` and `on_idle`, and the optional `delivery` policy for
bounded presentation output. Resolution is one rule for both options: a
per-stream field left at `None` inherits its shorthand, and an explicit value
wins for its own stream. `resolved_capture` and `resolved_echo` are the queries
that apply it, and `captures_any_stream` reports whether either resolved policy
retains anything. The idle fields follow the same rule as the rest of the
carrier: spawn paths read `idle_after` and `on_idle` off the object rather than
threading them as separate arguments, and a run that sets neither idle field
keeps the existing no-stream fast path. Public command execution should accept
or construct this object rather than threading separate `capture` and `echo`
keyword arguments through new APIs. Keep that carrier intact so stdout/stderr
handling stays explicit, testable, and compatible with the `IOOptions`
deprecation path.

`SafeCmd.run` / `run_sync` accept `RunOutputOptions` via the `output` parameter
and pass it straight through to `_prepare_execution_observation`, which reads
`output.captures_any_stream` / `output.resolved_echo` for the observation tags.
`Pipeline.run` / `run_sync` use the same `output` parameter and resolve it
before building the pipeline execution config. There is no parallel internal
`(capture, echo)` value object: the former `_IOBehaviour` was redundant with
`RunOutputOptions` and has been removed. `IOOptions` remains only as a
deprecated subclass alias that emits a `DeprecationWarning`.

Internal adapters may translate legacy or aggregate configuration into
`RunOutputOptions` at the boundary. For example, the concurrent runner converts
its `_ConcurrentRunConfig` flags into `RunOutputOptions` once before calling
`SafeCmd.run`. Avoid reintroducing parallel output-option structures unless a
new boundary genuinely has different semantics; in that case, document the
translation rule here and cover it with behavioural tests.

`Pipeline.run` and `Pipeline.run_sync` retain `capture` and `echo` keyword
arguments only for compatibility. Those flags emit `DeprecationWarning` and
must not be combined with `output=RunOutputOptions(...)`; mixed usage raises
`ValueError` before any deprecation warning is emitted, so warning filters do
not obscure the documented ambiguity error.

`cuprum.sh.output_rules._validate_positive_bound` is scoped to output-option
bounds whose shared contract is a positive, non-boolean integer or `None`.
Callers pass the field name so errors retain their `RunOutputOptions` context.
Reuse the helper only when acceptance and error semantics match; bounds with
different sentinels or coercion rules need their own validator.

### Per-stream echo mechanics

`RunOutputOptions.__post_init__` resolves the `echo` shorthand into
`echo_stdout` and `echo_stderr`: a `None` per-stream field inherits `echo`,
while an explicit field overrides it for that stream alone. Capture resolves by
the same rule into one policy per stream, so a run may bound stdout while
leaving stderr complete; a stream that is not echoed is still captured when its
own policy retains it, and the `capture` shorthand alone still sets both.

`ConcurrentConfig` exposes `echo_stdout` and `echo_stderr` as keyword-only
fields and forwards them, with `capture` and `echo`, into `RunOutputOptions`.

`_SubprocessExecution` carries separate `echo_stdout` and `echo_stderr` gates
and the run-owned idle monitor. Its `consumes_stdout` and `consumes_stderr`
predicates each report `capture or echo_<stream> or an idle watchdog exists`;
spawning pipes a stream exactly when its own predicate holds, so a run with
idle reporting enabled reads both streams even when `capture` and echo are off.

Pipeline fd selection follows the same per-stream predicates through
`_get_stage_stream_fds`. A non-final stage always pipes stdout so it can relay
into the next stage, regardless of capture or echo. The final stage's stdout
and every stage's stderr are piped only when their own parent-consumption gate
is true. `_PipelineRunConfig` builds a `_StreamConfig` per stream so both
streams can share capture while differing in echo, attaches the idle monitor's
`note_activity` callback as the `activity` hook on final-stage stdout and every
stage's stderr, and gives each config the shared `mirror` cursor when that
stream's resolved sink is the keepalive's own destination: stderr normally, and
final-stage stdout too when the caller points both sinks at one object, since
either echo can then strand a keepalive mid-line.

## Line observation

Line observation has two public entry points. `SafeCmd.lines()` returns a
`LineStream` async iterator that yields `LineEvent` values and exposes the
completed `CommandResult` through `LineStream.result`. The
`RunOutputOptions.on_line` option registers a synchronous `LineHook` for
`run()` and for the same underlying line-consumer path used by `lines()`. Both
carry the stream name, decoded text without its terminator, and monotonic
seconds measured from the subprocess start; per-stream order is preserved.

For synchronous text runs, keep awaitable line hooks on a private loop.
Preserve any event loop already installed on the caller's thread. Check for
reader cancellation before invoking another hook. Keep this policy out of
shared drain settlement, where an asynchronous caller owns the event loop.

Build the shutdown policy at the public synchronous entry point. Pass it through
`_SyncRunOptions` to `_run_sync`. Check for a running loop before constructing
the coroutine. Select the private loop only for a synchronous text run with a
line hook. Both byte entry points use `_run_bytes_sync` to supply the byte
method names without registering a text callback strategy.

Command and pipeline text entry points share the execution helpers in
`cuprum/sh/_text_run.py`. Keep the caller's hook in `RunOutputOptions.on_line`.
Pass `callback_scope` separately from `_TextRunRequest`. For a synchronous
callback run, `_run_with_sync_callbacks` supplies the scope to the factory. The
command passes ownership through `_ExecutionState` to `_SubprocessExecution`.
The pipeline passes it through `_PipelineMode` to `_PipelineRunConfig`. Both
stream builders pass it to the line handler. Asynchronous runs pass no scope.

Supply the reader cancellation query when composing line callbacks. The gate
can then be tested without an event loop. Report a skipped hook once per scope
and send late callback failures to the same injected reporter as the shutdown
outcomes.

At shutdown, take a snapshot of the private loop's remaining tasks, including
work spawned by hooks. Skip cancellation for tasks already handling a request
so they can finish cooperative cleanup. Use one monotonic deadline for task
settlement and asynchronous generator finalization. Observe the deadline
without waiting for stalled work to acknowledge cancellation. Report the
outcomes through the reporter supplied by `_ShutdownPolicy`. The observation
module publishes unowned failures to the loop exception handler and writes the
structured diagnostics for skipped hooks and shutdown outcomes. Recognize both
spellings of CPython's executor join warning for the applicable allowance and
propagate unrelated warnings.

Shutdown warnings describe the private loop. A pipeline can have several stage
execution IDs, and a task left on the loop may belong to none of them. The loop
closes after the command coroutine finishes, when a stage may already have
published its terminal `settled` event. Keep these warnings independent of
stage IDs and stage observation hooks. Dispatching an asynchronous hook here
could also create new work on the loop being closed.

On Python 3.12.0 to 3.12.2, `_join_legacy_executor` bounds the await before the
executor join. Those versions apply the join timeout only after the await
finishes. Passing zero to the final join keeps shutdown within the same
allowance. The shutdown future can complete just before the joining thread
exits. If the warning from that zero-time join becomes an exception, preserve
the command result. Other warnings retain their normal handling. Later versions
enforce the timeout on the await themselves. Those versions can return normally
after a timeout warning. Observe the allowance with a private-loop timer and
cancel it after the join so the expiry record is independent of the caller's
warning filters.

During shutdown, `_retrieve_callback` owns late callback failures. Pass the
settled tasks, abandonment count and unowned failures back to the shutdown
sequence. Report unowned failures to the loop exception handler. A nested task
can propagate the same exception object to its parent callback. Compare
exceptions by identity so that only the callback reports that failure and
independent failures with matching messages remain visible.

Use `run_isolated_sync_probe` from
`cuprum/unittests/_sync_callback_probe_support.py` for line-hook regressions
that can block synchronous loop shutdown. The helper runs a fixed test script
in a separate process group with an external deadline. The script owns its
children and must verify cleanup before reporting success. The helper stops the
group if the script exceeds its deadline.

For partial capture tests, use `retained_stdout_writer` in the same helper. The
command queues its stdout descriptor on a private Unix datagram socket. The
queue keeps the writer open through timeout without creating an orphan. The
probe receives the descriptor after timeout and verifies its release after the
fixture closes.

The two observation channels have separate payloads and responsibilities. The
line callback path delivers `LineEvent` values. `sh.observe()` delivers
structured `ExecEvent` lifecycle and output records, including the existing
`plan`, `start`, `stdout`, `stderr`, and `exit` phases. A line event therefore
does not extend the closed `ExecPhase` type. In a pipeline, final stdout and
stage stderr can be observed; an interior stage's stdout feeds the next stage
and is not exposed as a line event.

Line-stream lifecycle telemetry is a separate `LineStreamEvent` channel exposed
through `observe_line_stream()`. Its hook is fail-open: a telemetry-hook
failure is reported through the established diagnostics path and does not
replace the command's result, timeout, cancellation, or teardown error. Events
carry the existing `exec_id` and PID correlation fields where available. Queue
size and capacity are structured event or log details only, never metric
labels, and line-stream telemetry must remain separate from `ExecEvent`
lifecycle records.

Line observation is independent of capture and echo. Enabling either line
interface keeps the relevant subprocess streams consumed even when
`capture=False` and `echo=False`; capture still controls whether the drain's
bytes are kept on the result, and echo still controls whether text is mirrored
to the configured sinks. This is why a line-only result can have `stdout` and
`stderr` set to `None` while its callers receive every line.

`SafeCmd.lines()` uses a finite, bounded queue between the stream consumers and
the iterator. Its line sink awaits `queue.put`, and the consumer awaits that
sink, so a full queue applies backpressure to the child rather than dropping
lines or retaining an unbounded backlog. The coordinator posts the final
`CommandResult` after the lines and the shared reconciliation settles the stdin
writer, stream consumers, and pending observe-hook tasks. Timeout,
cancellation, explicit close, and other early exits use the same termination
and drain rules as `run()`.

The implementation boundaries are deliberately narrow:

Table 1: Line-observation implementation boundaries

| Module                                                                                                                                                          | Responsibility                                                                                                                                                                                        |
| --------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `cuprum/_line_stream/`                                                                                                                                          | Package namespace for selected helpers re-exported by `__init__.py`; helper rows identify package exports where relevant.                                                                             |
| `cuprum/_line_stream/authorization.py`                                                                                                                          | Re-checks the allowlist and re-resolves the deadline in the consuming context, and closes a refused run's delivery worker.                                                                            |
| `cuprum/_line_stream/coordinator.py`                                                                                                                            | Owns subprocess start, exit wait, teardown, and coordinator/result hand-off; tests patch this module to replace those steps' collaborators.                                                           |
| `cuprum/_line_stream/telemetry.py`                                                                                                                              | Owns the correlated lifecycle telemetry types emitted for one line-stream run.                                                                                                                        |
| `cuprum/_line_stream/line_queue.py`                                                                                                                             | Owns the queue item type, its capacity, the spawned-run record, and the sink/hook wrappers that feed the queue.                                                                                       |
| `cuprum/_line_stream/spawn.py`                                                                                                                                  | Builds and, on failure, unwinds one unstarted line-stream run before it is handed back to its caller.                                                                                                 |
| `cuprum/_line_stream/drain.py`                                                                                                                                  | Drains a line stream's settled consumers once the child has exited.                                                                                                                                   |
| `cuprum/_line_stream/captures.py`                                                                                                                               | Finalizes line-stream capture records; `_finalize_line_stream_captures` is re-exported by package `__init__.py`.                                                                                      |
| `cuprum/_line_stream/reader_wait.py`                                                                                                                            | Owns `_await_consumers` and `_first_reader_failure`; both are re-exported by package `__init__.py`.                                                                                                   |
| `cuprum/_line_stream/result_assembly.py`                                                                                                                        | Owns `_assemble_line_stream_result`; the coordinator imports it directly and supplies `_wait_for_line_stream_exit`; it is not re-exported.                                                            |
| `cuprum/_line_iteration.py`                                                                                                                                     | Exposes `LineStream`, owns the deferred re-authorization in `_iter_line_events`, starts plan and before hooks when iteration begins, and closes its inner event generator deterministically.          |
| `cuprum/_line_stream_finalization.py`                                                                                                                           | Settles a line stream: reconciles the coordinator, drains observe-hook tasks, closes the delivery worker, and maps how iteration ended onto the session's terminal outcome before the shielded close. |
| `cuprum/_line_callbacks.py`                                                                                                                                     | Performs one decoded-line fan-out to observe output events and the caller's `on_line`, including timestamp construction; also owns the callback composition and the per-stream emitter factory.       |
| `cuprum/_line_event_emitter.py`                                                                                                                                 | Bound per-stream emitter that holds the invariant half of a line `ExecEvent`, emits one event per decoded line, and applies the observer-task admission bound.                                        |
| `cuprum/_line_hook_chaining.py`                                                                                                                                 | Chains several per-line hooks into one fan-out, so every hook sees each line and the drain loop awaits all of their outcomes.                                                                         |
| `cuprum/_subprocess_streams.py`                                                                                                                                 | Builds the stdout and stderr consumer tasks and attaches the shared per-line callback composition.                                                                                                    |
| `cuprum/_execution_tracking.py`                                                                                                                                 | Carries execution hooks and the pending asynchronous observe-hook tasks used by line iteration.                                                                                                       |
| `cuprum/_subprocess_execution.py`, `cuprum/_subprocess_spawn.py`, `cuprum/_subprocess_deadline.py`, `cuprum/_subprocess_wait.py`, and `cuprum/_stream_drain.py` | Supply the shared spawn, deadline, result, and consumer-drain primitives used by `run()` and `lines()`.                                                                                               |
| `cuprum/_process_lifecycle.py`                                                                                                                                  | Supplies shielded process termination and teardown used when a line stream ends early or expires.                                                                                                     |
| `cuprum/_pipeline_config.py` and `cuprum/_pipeline_stage_streams.py`                                                                                            | Normalize pipeline output options and attach line observation to the final and stderr stage consumers while preserving pipeline wiring.                                                               |

Changes to line delivery should keep both public entry points on the shared
consumer path. Changes to termination or task ownership belong in the shared
lifecycle modules so timeout and cancellation behaviour remains aligned with
`run()`.

### Deferred authorization of a prepared line stream

`SafeCmd.lines()` returns a lazy stream, so the allowlist check and timeout
resolution in `lines()` are provisional. The binding checks belong to
`_iter_line_events`, whose body runs in the task that pulls the first event and
therefore in that task's context — possibly a different task, and a different
`scoped()` block, from the one that built the stream.
`_refresh_line_stream_execution` in `cuprum/_line_stream/authorization.py` owns
the repeat: it re-runs `_enforce_allowlist` and `_resolve_timeout` with the raw
`requested_timeout` that `lines()` passed through, then rebuilds the frozen
execution bundle with `dataclasses.replace` so the new deadline reaches the
spawn. Do not resolve the timeout in `lines()` and hand *that* value on,
because a resolved number cannot distinguish "the caller asked for nothing"
from "the preparing scope supplied a default", and the latter must not outlive
its scope.

The order in `_iter_line_events` is load-bearing. Refreshing before the queue,
the result future, the plan event, the before hooks, and the coordinator task
is what makes a denial total: a forbidden command raises
`ForbiddenProgramError` with nothing planned, nothing spawned, no hook run, and
`stream.result` left as `None`. The refusal path also closes any bounded
output-delivery worker the preparation already started because no coordinator
exists yet to close it and a daemon delivery thread must not be left parked.
`_start_line_stream_run` keeps its signature and documents the contract
instead: it may assume the execution it receives is already authorized, with
its timeout resolved.

The seam tests observe is `cuprum._line_stream.spawn._spawn_subprocess`, which
is the global `_start_line_stream_run` resolves; patch it on `spawn`, not on
the defining module, or the call never sees the spy. A spy there can read
`execution.timeout` and `execution.cmd` from the bundle actually handed to the
spawn, which witnesses both halves of the deferred check — the deadline that
was resolved and the fact that the denied run never arrived — without depending
on wall-clock timing. The zero-timeout cases keep a literal equality assertion
with a narrow `float-equality-comparison` suppression because the point is that
`0.0` survives resolution unchanged; the short scoped deadline cases use
`pytest.approx` instead.

Every pre-flight refusal that decides whether options can become a line
iteration at all lives in `_reject_line_iteration_conflicts` in
`cuprum/sh/line_options.py`, which `lines()` calls before it builds the lazy
execution. Add a new refusal there rather than inline in `SafeCmd.lines`: the
bounded-capture rule shows why the placement matters, because it would
otherwise fire only when the first event was pulled, after the caller had
already begun consuming.

The authorization tests live in `test_safe_cmd_lines_authorization.py` (the
denial, hand-off, allowed-run, and deadline cases) and
`test_safe_cmd_lines_authorization_delivery.py` (the delivery-worker and
stale-preparation cases), with their shared spy and helpers in
`_safe_cmd_lines_authorization_support.py`. That module is registered in the
root `conftest.py` as a `pytest_plugins` entry, exactly like
`_safe_cmd_lines_support`. Pytest 9 accepts plugin declarations only in the
repository-root conftest, so a test module must not import a fixture from the
support module: import only the helpers it calls and let the plugin supply
`spawn_recorder`. Annotation-only names such as `_SpawnRecorder` belong in the
test module's `TYPE_CHECKING` block.

### The line stream's presentation-sink lifecycle

A `run()` opens its presentation session eagerly, in `_prepare_owned_command`:
a command run has no lazy boundary at which the caller could still abandon it,
so the bracket spans preparation, spawn, and every terminal path. Pipelines
match that shape: `_prepare_pipeline_config` opens one bracket before any stage
starts, because the pipeline's framing is a single session around the whole
pipeline. `SafeCmd.lines()` is different. Its stream may be built and never
iterated, and its first pull happens in whichever task the caller chooses, so
the session opens at the first pull and not when the stream is constructed.

The opener is `_line_iteration_sink_opener` in `cuprum/sh/line_options.py`. It
re-runs `_enforce_allowlist` for the command and only then calls
`tracking.sink_bracket.open_session`, so a program refused at the first pull
writes no group and takes no `::stop-commands::` lease. The pre-flight refusals
in `lines()` (`_reject_line_iteration_conflicts` and the prepare-time allowlist
check) run earlier still, before a lazy stream exists. `open_sink` also runs
before the execution bundle is built in `_start_line_iteration`, because the
bundle resolves its destinations from the session; a later refusal from
`_refresh_line_stream_execution` therefore lands inside an open frame, and the
finalizer closes it without any child line in between.

One `_SinkBracket` spans preparation and iteration. `SafeCmd.lines()` builds it;
`open_sink` opens its session exactly once; `_ExecutionTracking` carries it to
the finalizer as `tracking.sink_bracket`. The bracket enforces both ends of the
take-once contract: `open_session` raises on a second open, and `_take_session`
transfers the session out exactly once, so a repeated close cannot frame the
run again. `open_session` records `bounded_delivery` and `delivery_grace_s`,
because only the opener knows which delivery worker the run will actually start.

`cuprum/_line_stream_finalization.py` owns settlement. `_settle_line_iteration`
runs on every exit — exhaustion, `aclose()` after a `break`, timeout,
cancellation, and a setup failure — and enforces one order:

1. reconcile the coordinator and publish a genuine iteration failure;
2. drain the pending observe-hook tasks, aggregating a hook failure with the
   failure that ended iteration;
3. close the run's delivery worker off-loop;
4. close the sink session, shielded, as the last writer.

Closing the worker first keeps mirrored lines inside the framing, and the
session close is outside every guard so a refused or half-built run still
releases the frame its opener created. `_line_stream_outcome` then maps the
ending onto `SessionOutcome`: a genuine iteration failure wins; otherwise the
run's own result wins unless a teardown failure accompanied a clean exit
(`_result_outranks_teardown`); then the teardown failure; otherwise `CANCELLED`.
`GeneratorExit` is the ordinary shape of closing the generator after the
terminal yield, so it is never a failure.

Coverage follows the same boundaries. `test_line_stream_sink_framing.py` drives
a real child and asserts every child line sits between lease acquisition and
release. `test_line_stream_teardown_outcome.py` pairs a teardown failure with a
successful and a failed child, and `test_line_stream_settlement_stateful.py`
models the close-once rule, the worker-before-session order, the observer
publication, and the outcome precedence over generated endings.

### The per-stream line-event emitter

`_LineEventEmitter` in `cuprum/_line_event_emitter.py` is a frozen slotted
private dataclass holding the invariant half of a line `ExecEvent`. The class
lives in the emitter module while `_line_event_emitter` and the callback
composition remain in `cuprum/_line_callbacks.py`, so the split keeps each file
inside the size ceiling. `_line_event_emitter` builds it once per observed
stream, after spawn, so the pid is known; the dispatcher then calls `emit_line`
per decoded line. Everything bound at preparation time — the program, the full
argv, cwd, the environment overlay, the pid, the stream, the observation's
tags, the project name, the execution id, and the observation's own
`_emit_event` — is fixed for the life of that stream, so a line event needs
only a line and one fresh clock read to complete. The per-line `_EventDetails`
construction and the per-line `argv_with_program` walk are what this type
exists to remove.

The emitter holds `observation._emit_event` **bound rather than called**. That
method catches `_ExecEventEmissionError`, retains the observation's
pending-task list, and owns the tasks of hooks that already ran when a later
hook failed. Re-implementing the dispatch inside the emitter — or reaching past
it to `_emit_exec_event` — would silently drop that ownership, so the private
access is deliberate and confined to the factory that builds the emitter. Any
change to emission policy belongs in `_emit_event`, not here.

`_line_event_emitter` returns `None` when no observe hook is installed, and
`_compose_line_callbacks` returns `None` outright when neither an observe hook
nor a caller `on_line` needs the stream. Both guards exist to keep the
zero-callback drain path at its previous cost: a stream nobody observes must
prepare nothing. Preserve them when touching the composition.

Callers reach the composition through `_compose_observation_line_callback`
rather than by building `_LineEmissionContext` themselves. It takes the
observation, the stream name, and a `_StageStreamCallbacks` carrying the pid,
the caller's `on_line`, and the start reference, and binds
`observation.monotonic_clock` as the stamp's clock itself. That is the
one-clock rule made structural: a caller supplies the start reference and
cannot pair it with a different clock, so every `LineEvent.at` is a difference
of two readings of the same callable.

See [Cuprum design](cuprum-design.md) §8.1.3 for the accepted rationale.

### The construction-share gate, and why it is not monotonic

Roadmap item 5.2.1 accepted its hoist against a profiled **construction
share**, not a wall-clock speedup. The metric is a share `N/D` over py-spy
samples: `D` counts weighted samples whose stack contains
`_consume_stream_with_lines`, and `N` counts those samples that also contain a
matched construction frame. The denominator is therefore the *whole consume
subtree*, not just the code the change edits.

That shape gives the gate a property worth knowing before touching this path:
**it can get worse when the code gets faster.** Anything that removes general
consume work shrinks `D` without shrinking `N`, so a genuinely faster emission
path can score a higher share. The share is an attribution metric, not a
stopwatch, and it must not be used as an acceptance instrument for a change
whose goal is speed.

The concrete instance is roadmap item 5.2.2, which removed the per-line
`inspect.isawaitable` call. 5.2.1 counted 589 samples on that frame, all
denominator-only, and forecast from that leaf count that the share would rise
0.9686 points to 30.9686%. The census counts every stack that *reaches* the
detector, including the `abc.__instancecheck__` work beneath it, which is 1,932
to 2,207 samples per capture at repeat count 2. Measured on the delivered
revisions, the share moved from a control median of 28.1409% to a candidate
median of 29.3436%, a rise of 1.2027 points, while the detector's sampled
weight fell to zero in every candidate capture. The forecast's direction and
approximate size were both right: the measured rise is 0.23 points above it.
Both arms sit below the level the 5.2.1 collection measured — by 1.80 and 0.60
points — and about as far below this item's own previous collection, which
measured the same two trees before the base's line-emission refactor moved the
emission path; that shift belongs to the shared base, not to either arm. An
earlier collection of this item measured a 2.30-point rise and explained it as
the forecast counting only leaf frames; neither later collection reproduces
that size, and the explanation is withdrawn. The full analysis is in
[`docs/tee-hotpath-observe-hook-dispatch-5-2-2.md`](tee-hotpath-observe-hook-dispatch-5-2-2.md).

To re-run or re-judge the gate, the committed captures and the classifier rules
are in `docs/profiling/5-2-1-line-event-emission/`, whose `README.md` documents
the layout and the reproduction command. Note that the captures were collected
against a 28% limit and were later re-judged unchanged at 30%; both verdicts
are kept, and `verdict.txt` carries a header saying which is standing. Because
`N` and `D` are sample counts, re-judging at a new limit changes only
`limit_percent` and `status` — never the measured share.

## Subprocess execution module boundaries

See the
[subprocess execution layout](repository-layout.md#subprocess-execution-boundaries)
for module responsibilities and the
[supervised-descendant modules](repository-layout.md#supervised-descendant-modules)
for the shared teardown paths. Keep the public observer API separate from
private heartbeat timing and rendering.

The bounded reconciliation allowances apply only to `SUPERVISE_DESCENDANTS`.
The direct exit and post-exit routes reach `_reconcile_shielded`, whose
supervised branch uses `_reconcile_within_allowance` and whose other branch
calls `_reconcile_unbounded`; `lines()`, pipelines, and owned handles never
reach either. `INHERIT` and `OWN_GROUP` therefore keep the unbounded shield
they have always had, which issue #779 requires and
`test_an_unsupervised_run_keeps_its_unbounded_reconcile` pins.
`_subprocess_stdin_hold.py` holds an unproven supervised run's stdin writer to
the drain's own work window instead of the fixed writer settle, so a producer
the enclosing window still has time for is not cancelled early.

Bounded output has a parallel ownership seam: `_bounded_delivery.py` owns the
shared byte-bounded FIFO and its daemon worker; `_command_execution_config.py`
and `_pipeline_config.py` resolve destinations and retain setup ownership;
`_delivery_lifecycle.py` closes the worker and publishes loop-side diagnostics;
and `_sink_lifecycle.py` serializes presentation-session close after active
writes. `_daemon_thread.py` bridges only these bounded teardown operations
without depending on the event loop's shared default executor. See
[ADR-025](adrs/adr-0025-bounded-output-delivery.md) for the queue, loss, and
shutdown contract.

A process-level complement sits outside those run-owned seams. CPython flushes
`sys.stdout` and `sys.stderr` after every `atexit` callback, so a reader that
closes before shutdown turns the requested exit status into 120.
`cuprum/exit_status_guard.py` owns the opt-in `install_exit_status_guard()`
entry point: one idempotent `atexit` registration, a flush per standard stream,
and a redirect — `dup2` onto the null device, or a discarding sink when the
stream has no descriptor or the redirect fails — only for `BrokenPipeError`.
Any other failure is contained per stream and reported, best effort, on
`sys.stderr`, so one stream's unexpected defect neither escapes the hook nor
costs the other stream its guard. Keep the hook independent of the echo path
and of `BrokenPipePolicy`, which cover writes during a run; the guard covers
the interpreter's final flush after it. Its unit tests use stream doubles, and
`tests/behaviour/test_exit_status_guard_pipe.py` proves the real-pipe contract,
including a control that reproduces status 120.

Keep these boundaries intact. New stdin pipe behaviour belongs in
`_subprocess_stdin`; the streaming source — pulling a producer's chunks, the
incremental encoder, and deciding which failures are the producer's — belongs in
`_subprocess_stdin_stream`, whose dispatcher stays the
`_subprocess_stdin._spawn_stdin_writer` entry point, and whose run-scoped
inputs are assembled only by `_subprocess_stdin._spawn_run_stdin_writer`, the
single entry both of a run's start paths call: it creates the `_StdinWriterLog`
the exit race reads, binds the `_StdinWriterContext` (the stream encoder, the
observation, and that log) once, starts the writer, and returns the task with
the log, so a caller cannot pair one run's log with another run's encoder;
building the public `StdinSourceError` a classified failure raises belongs in
`_subprocess_stdin_errors`, which stays a leaf so no importer gains a cycle;
reclaiming a stdin writer that is still running — the bounded window and both
operations that bound it — belongs in `_subprocess_stdin_reclaim`, whose seam
is the policy's own split between *what* cuprum writes and *how a running
writer is taken back*; naming which standard-stream boundary failed belongs in
`cuprum/stdio_events.py`, a leaf holding the closed `StdioFailureCategory` set;
emitting the bounded `stdio_error` diagnostic for a failing boundary belongs in
`_stdio_diagnostics`; refusing a stream binding the child cannot actually be
given (a platform without POSIX descriptors, or a negative descriptor that
`subprocess` reads as a sentinel) belongs in `_stdio_binding_guards`, whose
responsibility is the legality of a resolved binding rather than its selection;
timeout or exit-event policy belongs in `_subprocess_timeout`; the child-exit
half of *ending* a run — the wait and the deadline that bounds it, the process
termination a deadline expiry reaches, and the remainder that bounds what
follows — belongs in `_subprocess_deadline`; the reconciliation that cancels
the stdin writer alongside the consumers belongs in `_subprocess_wait`, while
draining those consumers exactly once belongs in `_stream_drain`; the race that
ends a run on a stdin failure rather than on the child's exit belongs in
`_subprocess_rendezvous`; resolving a run's stdio targets into the plan and
bindings the spawn layer consumes belongs in `_stdio_plan`, whose
`_resolve_stdio_binding` records an owned *path* rather than opening it; the
open and close of every cuprum-owned descriptor, the borrowed-file flush, and
the spawn call itself belong in `_subprocess_spawn`; choosing each mirrored
stream's destination and single-command stream-consumer construction — the
stdout `_StreamConfig`, the stderr config derived from it, and the consumer
tasks that drain into it — belong in `_subprocess_streams`; orchestration that
coordinates them — spawning and deciding which streams are consumed — belongs in
`_subprocess_execution`; constructing the settled result belongs in
`_subprocess_outcome`; and everything after the child exists — driving it,
invoking the after-hooks, and settling the sink bracket, the terminal event,
and the observer tasks on every exit path — belongs in `_command_finalization`.
On the pipeline side, starting stages — and cleaning up whatever a failed
startup left running — belongs in `_pipeline_spawn`, while terminating stages
that are already running belongs in `_process_lifecycle` alongside
`_shielded_cleanup`. Deciding *when* to signal — the two-phase grace and its
escalation — is `_process_lifecycle`'s; deciding *what* the signal reaches
(`signal_or_publish_refusal`, which lives in `_signal_reporting` and is called
from `_process_signal`), and what a completed teardown waits for (`_settlement`,
`_terminate_process_with_wait`, `_settle_after_escalation`), belongs in
`_process_signal`.

The public `cuprum.sh` package has its own split, and `stdio` is the one module
there with a sibling rules module rather than an adapter. All three are
re-exported by `cuprum.sh` with unchanged object identity, so callers and the
tests that monkeypatch them by module path resolve the same names as before:

- `cuprum/sh/stdio.py` owns the `StdioTarget` vocabulary and its per-variant
  rules: which of the four kinds a target names, which payload each kind
  carries, and the normalization a `path` payload undergoes, so two spellings
  of one file compare equal.
- `cuprum/sh/output_rules.py` owns the construction-time checks on
  individual `RunOutputOptions` fields: `_validate_max_line_chars` (a positive
  decoded-character count, or `None`) and `_validate_convenience_flags` (the
  `group` and `annotate_failure` flags must be real `bool` values).
  `cuprum/sh/output.py` re-exports both under their original names, so
  `RunOutputOptions.__post_init__` still calls them by those names and
  `cuprum.sh` keeps publishing `_validate_convenience_flags` with unchanged
  object identity. The split keeps `output.py` --- which owns the dataclass and
  its long docstring --- under the module ceiling, and follows the same
  vocabulary-versus-policing boundary as `stdio` and `stdio_rules`.
- `cuprum/sh/stdio_rules.py` owns the rules policing *combinations* of
  targets, which read a whole `RunOutputOptions`. `_validate_stdio_targets` is
  every construction-time rule — the three `_reject_*` helpers,
  `_share_one_owned_path`, and the `_STDIN_KINDS` set they consult — and
  `cuprum/sh/output.py` re-exports it, so `RunOutputOptions.__post_init__`
  still calls it by its old name and the rules fire at construction rather than
  at spawn. `_reject_contested_stdin` is the one rule that cannot run there,
  because whether the run call also supplied a source is unknown when the
  options are built; `cuprum/_command_internals.py` calls it from the run's
  preparation instead.
- `cuprum/sh/pipeline.py` owns `Pipeline`, which `cuprum.sh` re-exports, and
  re-exports the deprecated flat `capture`/`echo` adapter
  `_resolve_pipeline_output` with its `_DeprecatedOutputFlags` payload from
  `cuprum/sh/pipeline_output.py`. That module owns the whole question of what a
  pipeline call's output configuration means, and `Pipeline.run`/`run_sync`
  call its `_reject_stdio_targets`, which refuses an explicit `stdin`,
  `stdout`, or `stderr` target: the stage wiring that would carry a target to
  the right stage does not exist, so accepting one would silently discard it
  and the run would exit `0` with the file the caller named never created.
  Redirect a single `SafeCmd` instead.
- `cuprum/sh/safe_cmd.py` keeps `SafeCmd` itself, and re-exports two pairs of
  helpers it used to define. `cuprum/sh/line_options.py` holds the pre-flight
  checks a line iteration applies to one command's options; the driver that
  consumes their output stays in `cuprum._line_iteration`.
  `cuprum/sh/bytes_entry_points.py` holds `run_bytes` and `run_bytes_sync` as a
  `__slots__ = ()` mixin that `SafeCmd` inherits, exactly as
  `cuprum/_process_handle/owned_start.py` contributes `SafeCmd.start`.
  `cuprum/_detached_launch.py` contributes `launch_detached` and
  `launch_detached_sync` the same way, through `_DetachedLaunchEntryPoints`,
  because a detached launch shares the managed resolution rules without sharing
  their ownership. All three splits exist to keep `safe_cmd` under the module
  ceiling without changing a public signature: the byte mixin deliberately omits
  `from __future__ import annotations`, because those methods are public and
  `typing.get_type_hints` evaluates their annotations eagerly.
- `cuprum/adapters/logging_adapter.py` re-exports `_build_extra` and
  `_format_message` from `cuprum/adapters/_logging_projection.py`. The
  projection module is pure — an `ExecEvent` in, a record's `extra` mapping or
  its message out — and holds no state, no logger, and no level policy; the
  adapter keeps the hook, the levels, and the JSON formatter.

`cuprum/_subprocess_execution.py` stays the composition root. It spawns through
`_start_owned_process`, decides in `_await_direct_completion` which streams to
consume, and leaves result construction to `_build_command_result` in
`_subprocess_outcome.py`, which it re-exports. It also re-exports
`_build_stream_config` and `_spawn_stream_consumers`, so a change in *which*
streams a run consumes is an orchestration change and belongs here, while a
change to how one `_StreamConfig` is assembled belongs in `_stream_config`, and
a change to how its consumer task is created belongs in `_subprocess_streams`.
The split is what keeps the execution module under the Pylint module ceiling
now that the idle-heartbeat wiring reaches into the stream configs; see the
[ADR-007](adrs/adr-0007-subprocess-execution-module-boundaries.md) addendum of
2026-09-16 for why this boundary was accepted after an earlier, differently
shaped one was withdrawn.

`cuprum/_subprocess_spawn.py` owns the one step that creates a child. It holds
`_SubprocessExecution` — the bundle that decides how a child is wired —
`_spawn_subprocess`, the spawn seam every entry point resolves through, and
`_start_owned_process`, which spawns and announces a child for the direct run.
The two live together because the spawn is what the bundle describes: a caller
that has to refuse a spawn patches the seam, and a caller that patches the seam
would otherwise be reaching for a name on the result-assembly path.

`cuprum/_subprocess_direct_run.py` owns the non-streaming single-command path:
it waits for the child and reconciles its stdin writer under the run's
remaining deadline, then settles the writer and any owned process group on
failure. The direct path has no stream consumers; the streamed command path and
its post-exit drain remain in `_subprocess_stream_run.py`.

`_start_owned_process` is not the only announcement site, and the split does
not pretend it is. `_spawn_subprocess` has three callers; the direct run
reaches it through `_start_owned_process`, while
`cuprum/_line_stream/coordinator.py` and `cuprum/_process_handle/tasks.py` call
it directly and emit their own `start` event. Each announces its own child
because each needs the process in hand first: the coordinator to attach its
stream consumers, the handle to attach the tasks that will drive and settle the
run. The seam is shared; the announcement is not.

`_start_owned_process` takes the already-sampled `started_at` as an argument
rather than reading a clock, because *when* that reading is taken is what its
meaning depends on: a run's published duration must include the time its own
spawn blocked, so `_execute_subprocess` samples before it calls this helper, and
`SafeCmd.lines()` samples before its own spawn await for the same reason.
Passing the value in keeps that per-caller ordering where it belongs and stops
a clock read here from being reordered against the spawn await. Everything
between the spawn and the `start` emission is synchronous, so no child is ever
running without a `started_at`-stamped bundle and an announced PID to match it.

`cuprum/_subprocess_execution.py` re-exports `_SubprocessExecution` and the
stream-wiring names it no longer defines, so `cuprum._subprocess_execution`
stays a module importers can reach them through. It deliberately does **not**
re-export `_spawn_subprocess`. `_start_owned_process` resolves that name from
`_subprocess_spawn`'s own globals, so a patch applied to a re-export rebinds a
name nothing calls and silently no-ops — the test keeps passing while the real
spawn runs. A spawn seam a test can refuse has to be patched where its caller
looks it up, which is why the spawn-refusing tests patch a different module per
entry point: `cuprum._subprocess_spawn` for `SafeCmd.run()`,
`cuprum._line_stream.coordinator` for `SafeCmd.lines()`, and
`cuprum._process_handle.tasks` for `SafeCmd.start()`, each of which binds
`_spawn_subprocess` into its own globals. This is the same rule by which
`cuprum._line_stream.coordinator` resolves its collaborators from its own
globals, and is why its tests patch that module rather than the module that
defines them.

`cuprum/_stdio_plan.py` owns the stdio *plan* for one direct command run: it
turns the caller's `StdioTarget` values and resolved stdin into the per-stream
values the spawn layer binds. `_ResolvedStdio` carries a stdin plan
(`_DefaultStdin`, `_InheritStdin`, `_PayloadStdin`, `_StreamStdin`, or
`_PipeStdin`) and one `_StdioBinding` per output stream, and its `pipes`
frozenset names the streams cuprum really holds a parent-side pipe for — the
one piece of the resolution neither backend can re-derive. The two no-writer
plans are deliberately separate: `_DefaultStdin` is reached when no source and
no target were supplied and hands the child `DEVNULL`, while `_InheritStdin` is
reached only through `StdioTarget.inherit()` and hands it the parent's
descriptor. Neither appears in `pipes`, so neither starts a writer; see
[ADR-034](adrs/adr-0034-default-standalone-command-stdin-to-end-of-file.md).
Resolution happens when the run is *prepared*, before the child exists, which
is what keeps the spawn layer a translation rather than a decision; the one
deliberate exception is the owned path, where `_resolve_stdio_binding` records
the path and the spawn layer opens it immediately before the spawn and closes
cuprum's copy immediately after. A borrowed file object travels on the binding
for the same reason: it still owes a flush at the fork, and only the object can
perform it. The module is small on purpose, and `_subprocess_spawn.py` imports
from it rather than the other way round.

`cuprum/_subprocess_rendezvous.py` owns the race that ends a run on a stream
task's failure rather than on the child's exit.
`_await_exit_or_writer_failure(exit_wait, stdin_task, *, consumers=(),
stdin_log=None)`
waits on the exit wait, the stdin writer, and the run's stream consumers
together, and a settled exit is that call's outcome outright — even over a
monitored task that has failed, and even while another is still pending. A
producer that dies or a callback that raises while the child would otherwise
still be running surfaces as its own error instead of being reported as a
timeout. The consumer arm exists for the same arithmetic from the other end of
the pipe: a raising `on_line` callback ends the task draining the child's
output, nothing reads the pipe any more, and a child that keeps writing blocks
on a full pipe rather than exiting. A task that *failed* is an outcome, and so
is a consumer that ended **cancelled** or returned while preserving a partial
capture: either leaves the pipe undrained, so the run ends there rather than
waiting for an exit that cannot arrive. A task that merely finishes first — a
producer exhausted, a stream reaching EOF — is the ordinary case, and the exit
wait keeps running, so the run still ends on the child's exit. A cancelled
*writer* is quiet teardown, not a failure. It is a monitored failure or a
consumer cancellation, or the caller's own cancellation, that cancels the exit
wait, and that cancellation is itself the termination, since the wait's own
cancellation handler escalates through `_terminate_all_shielded`. The
cancellation grace and the termination policy are not restated here.

The precedence between those sources is fixed rather than first-past-the-post,
because `asyncio.wait` reports a settled *set* with no completion order. A
settled exit wins outright; then the stdin writer; then the consumers in
stdout-then-stderr order, selected by `_first_early_failure` over the writer
query `_stdin_writer_failure` and the consumer query `_consumer_outcome`
(through `_consumer_failure`). `_subprocess_rendezvous.py` imports
`_consumer_failure` and `_stdin_writer_failure` from
`cuprum/_subprocess_task_outcomes.py`, which owns both queries and the shared
post-exit wait `_await_consumer_outcomes` described below. A consumer that
ended cancelled is reported as `ConsumerCancelledError` naming its stream, with
the task's own cancellation chained as its cause when one is retrievable; a
cancelled writer remains quiet. That order decides once that the run must stop;
the writer alone is then asked again after the exit wait's cancellation has
terminated the child, because a stdin writer unwinding its own cleanup settles
on its failure only during that termination. The consumers are deliberately not
re-read: terminating the child makes its pipes reach EOF, so a reader still
draining can fail on what that leaves behind — a truncated sequence flushed by
a strict decoder, say — and that artefact would replace the callback failure
already selected whenever it landed on stdout while the callback failed on
stderr. Neither writer read is enough alone, because the window has two ends. A
writer that has already raised is still *running* while it unwinds — its
producer's finalizer is the caller's code, run inside a window of its own — so
a read taken during that unwinding sees a task that has not failed. The writer
therefore publishes its failure to the `_StdinWriterLog` the run creates for
it, before the raise and so before that unwinding, and both writer reads
consult the publication ahead of the task. That ordering covers the payload
writer as well, whose unwinding suspends: its pipe close waits, within a bound,
for the child-side reader to reach EOF, so a publication made after the close
would be invisible to a race asking during it. Without the hand-off, a bad
`encoding` would report the output decoder's `LookupError` in place of the
`StdinSourceError` the input contract promises, because an unknown encoding
fails the writer and both decoders, and the decoders settle first. Consumer
tasks are never cancelled or gathered here: they belong to the caller, whose
reconciliation on every failure route settles them, and doing it here as well
would settle them twice and race that teardown. What the rendezvous does owe
every caller is provenance.
`_is_early_failure(error, stdin_task, consumers, *, stdin_log=None)` answers,
by identity, whether a caught error is a monitored task's own failure — or the
failure its writer published — and that is what lets each caller tell a
callback's `TimeoutError` from its own expired deadline: `TimeoutError` is an
`OSError` subclass, so a type check cannot. A task that failed *after* the exit
settled is left to the caller's post-exit await, whose existing check already
reports it.

The same classification serves both supervisors *after* the exit.
`_await_consumer_outcomes` records completion order through done callbacks,
classifies each settled consumer, and stops on the first failure rather than
spending the budget on a wedged sibling. Every settled consumer is classified
before it is dropped, even one whose done callback has not run yet; a consumer
that settled between the wait's completion set and its callback would otherwise
escape as a raw `CancelledError` or as success. If several consumers were
already settled when the wait began, the callback registration order — stdout
before stderr — is the deterministic tie-break. The streamed `run()` raises the
failure through its ordinary failure handler; `lines()` returns it from
`_await_consumers`, which adds the line stream's remaining budget to the shared
wait and publishes the error on the iterator's result future.
`_CapturedDrain.reached_eof` is what lets a preserving drain that returned a
partial capture be recognized as a short stop; pipelines and owned handles
ignore the marker. The supervisor's own cancellation is never reclassified: the
rendezvous forwards it to the exit wait and re-raises the `CancelledError` it
was given.

Its three call sites are the non-streaming single-command path
(`_run_subprocess_without_streams` in `cuprum/_subprocess_direct_run.py`), the
streaming path (`_wait_for_streamed_process_exit` in
`cuprum/_subprocess_stream_run.py`), and line iteration
(`_wait_for_line_stream_exit` in `cuprum/_line_stream/coordinator.py`). The
direct run passes no consumers because it wires none, so it races the exit wait
against the stdin writer exactly as before; it hands over the `stdin_log` its
own `_spawn_run_stdin_writer` call returned. The streaming callers receive that
pair through `_build_run_task_ownership` and pass the log on unchanged, so
every route reads the same publication and none assembles the pair by hand. The
exit wait is passed in already constructed so each caller resolves
`_wait_for_exit_code_within_timeout` from its own module namespace, which is
where the test suite's monkeypatch seams replace it. `_subprocess_wait`
re-exports the name, and `_is_early_failure` with it, for the same
one-import-path reason its deadline names are re-exported.

A route that stops the run before its streams have necessarily drained also
releases the child's output transports. Settling a reader is not enough: one
cancelled before end-of-file leaves its parent-side descriptor with the
transport that owns it, and a descendant holding an inherited write end means
end-of-file never arrives to release it — the `wait4` owner reaps without
closing anything, and the fallback's asyncio transports close only at
end-of-file. `cuprum/_subprocess_startup_abandon.py` owns the obligation:
`_release_output_transports` closes what the run still holds, and the
`_releasing_output_transports` context manager composes that close with a
route's own cleanup, so every caller uses one primitive. Closing is idempotent,
so a stream that already drained is unaffected. The release must be composed
with the cleanup rather than sequenced after it: `_shielded_cleanup` finishes
its task and then re-raises the caller's cancellation, so a release awaited
after a separately shielded reconciliation is skipped whenever a cancellation
interrupts that reconciliation. Every early stop therefore runs its cleanup and
the release as one shielded sequence:

- `_wait_for_streamed_process_exit`'s three handlers — the consumer failure,
  the deadline expiry and the caller's cancellation.
- the streamed route's own post-exit collection, in
  `_settle_group_and_reconcile_consumers`, which settles the owned group,
  reconciles the run's tasks and releases the pipes in a `finally`.
- the line-stream coordinator's `_run_line_stream_teardown`, which every
  line-stream early stop reaches: the exit wait's failure, expiry and
  cancellation, the post-exit collect's failure and expiry, and the discard
  used by startup abandonment. Its result-assembly path never calls the
  wrapper, so a line stream that read every stream to end-of-file is
  unaffected, and `TEARDOWN_COMPLETED` still follows a successful teardown
  only, once the release has returned.
- the line stream's fully built startup abandonment, in `_discard_whole_run`,
  where the termination and the discard are one shielded sequence whose
  `finally` releases the pipes. The discard is skipped when the termination
  raises, because nothing is left settled to drain; the release is not. The
  abandonment's heartbeat stop is inside a shield as well: it awaits the idle
  monitor's own cancellation, so a cancellation arriving there would otherwise
  escape before either reclaim path was entered, leaving the child and its
  inherited descriptors owned by nothing the caller can reach.

The pipeline coordinator is deliberately outside this guarantee.
`cuprum/_pipeline_collect.py` waits for every stage and reconciles its readers
afterwards, so it is not a rendezvous call site; its early-close behaviour is
tracked by issue #552.

A consumer failure that *ends* a run is a decision point — cuprum terminates
and reaps a child that was still working — and it is reported through the
teardown channels the run already owns rather than through a signal of its own.
Three fire: the `subprocess_teardown_drain_failed` `ERROR` record on the
`cuprum.timeout` logger, carrying `cuprum_operation="drain"`,
`cuprum_teardown_outcome="drain_error"`, and `cuprum_streams`; the
`stream_consumer_failed` `DEBUG` record on `cuprum._subprocess_wait`, carrying
`cuprum_operation="drain_<stream>"`; and, beside the first, a best-effort
`teardown_error` observe event whose note names the same failing streams. The
run then settles once with `terminal_outcome=error` (`TerminalOutcome.ERROR`),
which is the event a consumer watching only the phase stream sees.

A consumer that ends *cancelled* takes the same terminal route but not the same
per-stream records. The caller receives `ConsumerCancelledError` naming the
stream, because the cancellation was classified before the teardown; by the
time reconciliation runs, the consumer's own `CancelledError` is what the drain
collects, and the drain deliberately filters that type out of its failure
records. The `settled` event still reports `terminal_outcome=error`, and
`cuprum/unittests/test_consumer_failure_telemetry.py` pins that terminal
outcome for a callback-raised cancellation on both entry points.

A dedicated signal for the decision would be a new `ExecPhase` member, and that
literal is matched exhaustively by consumers — `MetricsHook` raises
`_UnhandledMetricsPhaseError` on an unknown phase — so adding one makes an
adapter that was correct when it was written start raising. Reusing the
teardown channels keeps that contract intact; the guarantee is that a failure
ends a run *and* that these channels are reached on the route, which
`cuprum/unittests/test_consumer_failure_telemetry.py` pins for both `run()` and
`lines()` and for either stream. The record and the event carry the stream
because the outcome label alone cannot distinguish a failure that ended a run
from one a teardown merely absorbed after a timeout or a cancellation.

The owned-handle route (`_settle_handle_run` in
`cuprum/_process_handle/coordinator.py`) and the pipeline coordinator
(`cuprum/_pipeline_collect.py`) are deliberately not call sites. Both wait for
the process — or every stage — to exit and only then reconcile their readers,
so a reader failure there is reported at finalization rather than ending the
run early, and a child that keeps writing is bounded only by the run's
`timeout=`. Racing their readers would mean choosing a precedence between a
reader failure and a stage failure, and settling a partly-run pipeline's
output, which is a change to the pipeline contract rather than to this race.
`docs/users-guide.md` states the limit for pipeline `on_line` callbacks.

`cuprum/_subprocess_stream_run.py` owns the streamed single-command run after
the process has been spawned. `_run_subprocess_with_streams` waits for exit,
reconciles the stdin writer and both stream consumers on every exit path, and
settles the per-stream relay-diagnostics collectors before returning captured
output. `_subprocess_execution.py` retains orchestration and re-exports
`_build_command_result` from `_subprocess_outcome.py`, alongside
`_run_subprocess_without_streams` from `_subprocess_direct_run.py`,
`_start_owned_process` and the execution bundle from
`cuprum/_subprocess_spawn.py`, and stream-consumer construction and stream
configuration from `_subprocess_streams`. `_StreamConsumerSpawnContext` is the
private bundle of stream configuration, PID, and the stdout/stderr diagnostics
collectors that the streamed run creates before handing those values to the
consumer tasks. `_reconcile_shielded` is the reconciliation both pre-gather
exit routes owe: it drains the consumers under one `_shielded_cleanup`, and
takes a `preserve` flag rather than deciding for itself, because the routes
disagree about what the drained text is for — the exit-wait deadline hands it
to the caller's `TimeoutExpired`, while the route re-raising some other failure
settles promptly and keeps `preserve=False` so the capture grace is not spent
on text nobody will read. Preserving applies the run's per-stream capture
policies; discarding reports the policy pair `(None, None)`, and every stream
the drain then settles comes back as an empty `_CapturedDrain` rather than as
captured text.

`cuprum/_command_finalization.py` owns the post-spawn finalization cluster that
was split out of `cuprum/_command_internals.py` when the stdio-resolution work
pushed that module past the 400-line ceiling. The seam is the one the code
already drew: `_command_internals` decides *what* a run is — its observation,
its stdio plan, its resolved inputs — while this module owns everything that
happens once the child exists. `_execute_with_hooks(cmd, execution, tracking)`
is the single site that runs `_execute_subprocess`, iterates the after-hooks,
and settles the sink bracket, the terminal event, and the observer tasks on
every exit path, on success and failure alike; `_finalize_command_run_failure`
and `_finalize_command_run_success` are the two settle paths behind it, and
`_finalize_prepared_command_failure` is the same work for a command that failed
before ownership passed on, where a plan observer or before-hook can already
have scheduled tasks that this layer still owns and must drain before
re-raising. The ordering is the point of the cluster: closing the sink before
draining means a drain failure cannot replace a timeout annotation, and
draining through `_shielded_cleanup` means a caller who cancels repeatedly is
still waited on rather than leaving observer tasks stranded. The two entry
points `_execute_with_hooks` and `_finalize_prepared_command_failure` are
re-exported from `cuprum/_command_internals.py` with unchanged object identity,
so `cuprum.sh`, `cuprum.sh.safe_cmd`, and the tests that import them are
unchanged. See the
[ADR-007](adrs/adr-0007-subprocess-execution-module-boundaries.md) addendum of
2026-10-11.

`cuprum/_subprocess_streams.py` holds the consumer wiring itself:
`_create_stream_callback` builds the per-line observability hook,
`_prepare_stream_spawn` resolves the stdout and stderr configs before any
consumer starts, and `_spawn_stream_consumers` creates both reader tasks. The
config construction those consumers use lives in `cuprum/_stream_config.py`:
`_resolve_stream_sink` picks the destination for one mirrored stream — a live
presentation-sink session's log first, so mirrored output lands inside the
adapter's framing (the GitHub Actions group, say) in the order the adapter
received it, then the execution context's configured sink, then the process's
own stream — `_build_stream_config` assembles the stdout `_StreamConfig`, and
`_resolve_stream_configs` derives the stderr config from it.
`cuprum/_subprocess_streams.py` re-exports all three config helpers, and
`cuprum/_subprocess_execution.py` re-exports `_build_stream_config`, so callers
and the tests that monkeypatch them by module path resolve the same names as
before. `cuprum/_subprocess_streams.py` was split out of
`_subprocess_execution` to keep both modules within the 400-line ceiling.

`cuprum/_subprocess_outcome.py` owns what a settled run reports:
`_DirectCompletion` is the record the waiting helpers produce, and
`_build_command_result` turns it into the result class the run's mode calls
for, with `_relay_fallbacks_for_result` flattening the per-stream echo
diagnostics those results carry. It was split out of `_subprocess_execution` to
bring that module back under the 400-line ceiling once the post-exit deadline
work pushed it over, on the boundary the code already drew: the orchestration
module owns *when* a run settles, this one owns *what* it reports.
`_subprocess_execution` re-exports `_DirectCompletion` and
`_build_command_result` and `_relay_fallbacks_for_result`, so the reporting
paths and the tests that monkeypatch them by module path resolve the same names
as before.

`cuprum/_subprocess_wait.py` holds `_drain_context` and `_reconcile_run_tasks`
(see the wait-path detail below). The child-exit wait — `_wait_for_exit_code`,
`_wait_for_exit_code_within_timeout`, and the `_deadline_for_collection`
remainder that bounds what follows them — now lives in
`cuprum/_subprocess_deadline.py`, and `_subprocess_wait` re-exports those
names, so callers and the tests that monkeypatch them by module path resolve
the same names as before; the drain half lives in `cuprum/_stream_drain.py`.
The drain interface is explicit: `_RunTaskOwnership` bundles the optional
stdin-writer task with the stdout and stderr consumer tasks, `_DrainContext`
carries capture, observability, and the optional `discard_on_cancel` event, and
`_reconcile_run_tasks(tasks, context)` cancels stdin before settling both
consumers. The reconciliation is one unit for shielded cleanup. A capturing
context gives readers the bounded EOF-grace window and renders absent output as
the mode's empty value, while a non-capturing context settles promptly and
discards output. `_await_capture_eof_grace` uses an injected waiter when
supplied and otherwise delegates to the bounded `_await_eof_grace`;
`_settle_consumers` is the single optional settlement boundary that sets the
discard event before cancelling pending readers.
`_build_stream_config(execution, discard_on_cancel)` (in
`cuprum/_stream_config.py`, re-exported by `cuprum/_subprocess_streams.py` and
`cuprum/_subprocess_execution.py`) passes that shared event into each stream's
`_StreamConfig`, so timeout capture can hand back the bytes buffered so far —
decoded for a text run, raw for a byte-exact one — while cancellation and
failure cleanup can discard it. It was split out of `_subprocess_execution` so
that module stays about orchestration; termination routes through
`_terminate_all_shielded` (`cuprum/_process_lifecycle.py`), so a caller
cancelling during the grace period cannot skip the `SIGKILL` escalation.

The pipeline side has an analogous split. `cuprum/_pipeline_results.py` owns
per-stage *reporting*: the terminal `exit` event a stage owes its observers
(`_emit_timeout_exit_events`) and the `CommandResult` assembly alongside it
(`_build_pipeline_stage_results`). It was split out of
`cuprum/_pipeline_internals.py`, which keeps that module about *running* a
pipeline — spawning, waiting, and cleanup. `_pipeline_internals` calls into
`_pipeline_results` to emit each stage's `exit` event and assemble its result,
on both the success and the timeout paths.

`cuprum/_pipeline_settlement.py` owns the shared sequence for an expired
pipeline: terminate the stages first, then reconcile the pumps and settle the
readers so they can preserve output already written. Both the stage-wait expiry
and an unfinished final gather use this sequence; the module does not decide
how the caller reports the timeout.

`cuprum/_pipeline_observations.py` owns the state a run is observed *through*:
`_build_pipeline_observations` assembles one `_StageObservation` per command —
enforcing the allowlist, collecting the context's hooks, resolving the working
directory and environment overlay, and grafting the pipeline's stage index and
stage count onto the base tags — and `_emit_plan_events_and_run_before_hooks`
fires each stage's `plan` event and before hooks before any process is spawned.
It was split out of `cuprum/_pipeline_internals.py`, which re-exports its names
alongside the `cuprum/_pipeline_types.py` dataclasses. `_enforce_allowlist` and
`_collect_hooks` are pure queries with no emission or mutation, which is what
lets `cuprum._command_internals` reuse both on the single-command path without
inheriting the pipeline's event traffic.

`cuprum/_sink_lifecycle.py` holds the presentation-sink session lifecycle the
two runners share: the `_SinkBracket` that is the take-once owner of one run's
session, opening it before the work starts (`_open_sink_session`, with
`_command_session_start` framing a single command), closing it on every
terminal path (`_close_sink_session`), and mapping a result or an error onto
the bounded `SessionOutcome` set (`_outcome_for_result`, `_outcome_for_error`).
It also holds `_close_sink_and_drain_after_failure`, the pair every failure
branch that ends a run before finalization owes: close the bracket with the
error outcome, then drain the observe-hook tasks. The ordering is the whole
point of the helper — `_SinkBracket.close` clears its session on the first
call, so an error close issued after some other close would silently do nothing
— and it is the caller's shape, not the helper's, that decides the finalization
label passed in. `cuprum/_pipeline_sink.py` keeps only the pipeline's own
result mapping, `_pipeline_result_outcome`, which reports the first failing
stage's exit code; the command-versus-pipeline split there is the shape of the
run, not of the session.

### CommandResult timing and child-resource accounting

`cuprum/_rusage.py` is the optional platform boundary for aggregate
child-resource accounting. It detects whether `resource.getrusage` with
`RUSAGE_CHILDREN` exists, captures normalized snapshots when it does, and
returns `None` when the module, API, or snapshot call is unavailable. The
direct-command path on Linux and macOS instead uses `cuprum._wait4_process`: its
`Popen`-based wrapper connects the child pipes to asyncio, while its sole
child-reap owner calls `os.wait4` and returns usage for that specific child.
The direct path must keep exactly one child reaper: do not add a second waiter,
because a second reap would take the resource usage away from the owner that
publishes it. `_Wait4Process.send_signal` is bound by the same rule, which is
why it calls `os.kill` directly instead of `Popen.send_signal`: that method
polls before signalling and its `waitpid` would claim a zombie, leaving this
owner's `os.wait4` to fail with `ChildProcessError` and the child's usage to be
lost. The suppression must not creep back in either. A guard checking only the
published `returncode` would let a delivery pass in the gap between `wait4`
collecting a status and this instance recording it, so the guard also asks
`_child_was_collected`, and a refusal raises `ProcessLookupError` rather than
reporting a delivery that cannot be shown to have happened. The guard and the
kill sit together under the settlement lock described above, so the handle's
own reap cannot free a PID between them. The result builder uses that usage for
user and system CPU time and maximum RSS, converting Linux KiB to bytes and
preserving macOS bytes.

The direct wait4 path never derives RSS by subtracting snapshots, because
`ru_maxrss` is a process-global high-water mark rather than an accumulating
counter. Platforms without that path retain aggregate `RUSAGE_CHILDREN` CPU
deltas, which are approximate under concurrent execution, and leave
`max_rss_bytes` as `None`. Windows and platforms without child-resource
accounting leave all three resource fields as `None`. Pipeline stages also
leave them as `None`: concurrently reaped children cannot be attributed safely
to individual stages.

The terminal `exit` event reports the same measurement the returned
`CommandResult` carries, along with a `resource_usage_mode` naming how it was
obtained, so a consumer reading the event stream need not correlate an event
with a result object. That classifier lives beside the producers it
distinguishes, in `cuprum/_rusage.py::resource_usage_mode_for`. The timeout
path deliberately reports `unavailable`, because it signals the child rather
than reaping it.

The execution boundary supplies the wall-clock callable used for
`CommandResult.started_at`; direct commands, pipeline stages, and
`SafeCmd.lines()` read it immediately before their respective spawn awaits. The
monotonic start reading is taken at the same boundary. Direct commands and
pipeline stages pair it with the exit reading to compute a non-negative
`duration`; a `SafeCmd.lines()` result leaves `duration` at its `0.0` default
and uses the monotonic reference for its line stamps and deadlines. This keeps
spawn-await latency inside each measured interval and leaves the clocks
replaceable in tests. The public dataclass gives both timing fields a `0.0`
default so legacy six-argument positional construction remains valid; execution
paths supply the fields they measure.

The subprocess wait path uses caller-owned deadlines: `asyncio.timeout()` was
adopted in place of `asyncio.wait_for()`, so the deadline is applied by the
caller rather than threaded through a `timeout` parameter. The wait logic is
split accordingly: `_wait_for_exit_code` awaits the process and terminates it
on cancellation, and no longer takes a timeout argument, while
`_wait_for_exit_code_within_timeout` applies `execution.timeout` around it. A
non-positive timeout is special-cased to expire immediately and
deterministically, because `asyncio.timeout()` alone would let a fast,
already-exited process race past a zero or negative deadline; this preserves
the behaviour of the previous `asyncio.wait_for()` implementation and is
guarded by regression tests in
`cuprum/unittests/test_subprocess_wait_teardown.py`.

Neither wait helper terminates unconditionally, and neither drains.
`_wait_for_exit_code` terminates the process only when the wait is cancelled —
which is also how an `asyncio.timeout` expiry arrives. A successful wait
completes when `_await_process_exit` obtains either the normal `process.wait()`
result or an already-published `process.returncode` when the asyncio waiter is
stranded, leaving the process alone in both cases.
`_wait_for_exit_code_within_timeout` terminates on its non-positive fast path
before any wait begins; when a positive timeout expires it instead cancels
`_wait_for_exit_code`, which terminates the running process.

Draining is the caller's job either way: after termination it drains the stream
consumers exactly once via `_drain_stream_consumers` (see the stdin-injection
sequence below), and terminating the process before that drain is what lets it
reach EOF.

A configured timeout covers **all** of a streamed run after its exit, not only
the exit wait. The direct child exiting settles the wait and nothing else: for
an owning run a descendant the child left behind can still hold the run's
inherited pipes, so the consumers never see EOF and the run would otherwise
wait past its own deadline — the timeout silently covering only the first half.

`_settle_cleanup_and_collect_with_timeout_reconciliation` in
`cuprum/_subprocess_stream_run.py` watches the writer, settles supervised
cleanup and starts the bounded collection. The wait loop recalculates the
remaining budget on each round, including callback notifications. The
collection stops idle monitoring and handles stdin before checking writer and
consumer failures and decoding the drains. A descendant that inherits stdin
without reading can leave the writer parked in `drain` on a full pipe. Starting
the deadline after the writer await would miss this case.

If the EOF window expires while cleanup is unproven, reconciliation can
preserve settled output. A failed consumer still raises its own error on that
path. In particular, a strict decoding error must never become a successful
empty capture. A run deadline or caller cancellation retains its own failure
precedence.

Bounding the scope is necessary but not sufficient, because a deadline can
expire and still never reach its handler inside it. Cancelling a task suspended
on `await other_task` cancels the *inner* task and delivers the
`CancelledError` outward only once that task finishes, so an await parked
somewhere it will not finish defers the expiry meant to interrupt it. That was
observed directly: the run at `cancelling() == 1` with the writer parked at
`wait_closed` for as long as the probe ran. The writer's close in
`cuprum/_subprocess_stdin.py` is therefore bounded by `_CLOSE_GRACE_S` — the
reader end may never drain, so `wait_closed` cannot be awaited unbounded — and
the writer await in `_await_stdin_writer` is additionally shielded so the
cancellation returns to the boundary immediately rather than after the writer
has spent that grace. Measured against a 1.0 s deadline with a parked writer,
the expiry lands at 1.52 s shielded and 2.02 s unshielded.

The shield is a latency improvement, not the fix, and the distinction is worth
keeping because the intuitive reading is the wrong one. With `wait_closed` left
unbounded, shielding the await still left the run hanging past a 90 s cap: the
shield returns the cancellation to the boundary at once, but the expiry
handler's reconciliation then calls `_cancel_stdin_writer`, whose `gather`
waits for the cancelled writer — which never finishes. The hang moved into the
cleanup rather than disappearing. The bounded close is what makes the run
terminate on its deadline under both policies; the shield only shortens the
path to that termination under `OWN_GROUP`.

Every expiry path attempts the applicable cleanup before propagating the
timeout. After exit, `_settle_group_and_reconcile_consumers` attempts to
release inherited pipes before `_handle_stream_timeout` raises the internal
`_SubprocessTimeoutError`. The caller receives `TimeoutExpired` even if a group
member survives the capped wait or supervised cleanup exhausts its allowance.
Inspect the teardown outcome to distinguish those cases.

The three post-exit awaits — stopping the idle monitor, awaiting the stdin
writer, and the gather — sit inside **one** boundary, and the cleanup that
follows a cancellation in any of them is **one** shielded unit.
`_shielded_cleanup` finishes its task and then re-raises the caller's
cancellation, so two sequential shielded calls are not one shielded sequence: a
second cancel arriving during the group settlement would exit before
reconciliation was ever awaited. `_settle_group_and_reconcile_consumers`
composes the two phases into a single coroutine held under one shield for
exactly that reason.

That cleanup reconciles **every** task the run still owns, not the consumers
alone, because a cancellation can arrive before the writer was ever awaited.
Settling the group releases the child's stdin, but releasing a pipe is not the
same as having settled the task that was writing to it, and under `INHERIT`
there is no group signal to release it at all. The phase therefore calls
`_reconcile_run_tasks`, which stops the monitor, cancels and collects the stdin
writer, drains the consumers, and settles the diagnostics.

The drain boundary carries an important teardown policy. The routes that reach
the caller as a `TimeoutExpired` pass `preserve=True`, allowing the fixed
`_CAPTURE_EOF_GRACE_S` window to preserve text that is about to arrive at EOF.
There are two such routes, and they must agree: a deadline expiring during the
*exit wait* drains from `_wait_for_streamed_process_exit`, and one expiring
*after* the child has exited — in the post-exit boundary the module docstring
describes — drains from `_settle_group_and_reconcile_consumers`. Both build the
drain context from the run's per-stream capture policies and hand the drained
text to `_handle_stream_timeout`, so a capturing run reports its output
whichever half of the run the deadline landed in. Cancellation, stdin-writer
failure, and consumer-failure cleanup pass `preserve=False`, so they cancel and
settle promptly without waiting for that window or retaining output. The
timeout and cancellation reconciliations run under `_shielded_cleanup`; if
cancellation arrives during capture grace, both consumer tasks are settled
before `CancelledError` is re-raised. Keep these choices at the drain boundary:
moving capture draining into generic cleanup changes both timeout output and
cancellation latency.

All three subprocess exit-wait paths use `_await_process_exit` from
`cuprum/_process_exit.py`: the single-command wait in `_wait_for_exit_code`,
the per-stage waits created by `_PipelineWaitState.from_processes`, and the
standalone teardown wait used by `_terminate_process` for timeout or
cancellation cleanup. Fail-fast pipeline teardown awaits the existing per-stage
wait tasks and therefore inherits the same protection. The helper first accepts
an already-published `process.returncode`; otherwise it races `process.wait()`
against a bounded exponential-backoff poll of that return code, starting at
0.01 seconds and capped at 1.0 second, and cancels the losing task. This closes
the asyncio lost-wakeup race where `returncode` has been published but the
waiter remains pending. Keep the regression in
`cuprum/unittests/test_process_exit.py` aligned with this contract.

`cuprum/_process_exit.py` owns three further POSIX-only readings, all built on
`waitid` with `WNOWAIT`, so none of them collects the status a reaper still has
to record. `_observed_exit_code` reports *how* a child ended while leaving that
status in place, and folds a still-running child and one whose status has been
collected into the same `None`; it is what a terminal refusal reads before
answering. `_child_was_collected` asks the narrower question a delivery needs —
whether this process can still wait for a PID at all — and those folded answers
must be told apart there, because a running child and an uncollected zombie are
both still reachable while a collected PID is one the kernel may have reused.
The two situations the kernel does *not* separate are a collected child and a
PID that was never this process's child; both raise `ChildProcessError`, and
the helper reports both as collected. That looseness is safe only because
callers pass a PID they spawned, and it makes the answer err towards refusing a
delivery rather than signalling a stranger. A platform without the probe answers
`False`, so an unanswerable question is never read as evidence the child is
gone.

`_await_child_waitable` is the blocking counterpart of that last question, and
it exists so the reaper can be uncontended for the one instant that matters.
Dropping `WNOHANG` makes it wait for the child to become waitable; keeping
`WNOWAIT` makes that wait consume nothing. When it returns, the collection the
reaper is about to perform cannot block, which is what lets `_reap_blocking`
take the settlement lock only *after* the wait and release it in a few
instructions — a lock held across the child's lifetime would stall every
delivery to a healthy child until that child happened to exit.

On a platform without the probe it answers `False`, and the reaper has no such
wait available: nothing can tell it when the child becomes collectable. The
lock is *not* abandoned there — that would put the fallback outside the
coordination the rest of the design provides, and it was the shape this route
originally had. `_reap_without_a_probe` instead turns the wait into a poll:
`_collect_when_waitable` performs the collection under the lock with `WNOHANG`,
which cannot block, and a poll that finds nothing sleeps with the lock released
and tries again after a capped backoff. The lock is still held for only one
syscall plus the publication, so a delivery to a live child never waits on the
reap, and a poll that collects publishes before releasing, so the PID cannot be
reused in between.
`test_fallback_delivery_to_a_live_child_does_not_wait_for_the_reap` is what
fails if the poll is ever rewritten to hold the lock across its own sleep.
macOS on Python 3.12 is this route in practice: CPython exposes `wait4` there
while guarding `os.waitid` behind `!defined(__APPLE__)` until 3.13.

The settlement lock is what makes the reap-to-publication window unreachable
rather than narrow. `_collect_and_publish` runs under it and records
`returncode` before releasing, and `send_signal` takes the same lock for its
guard-and-kill pair, so no delivery can observe a status the kernel has already
taken while `returncode` still reads `None`. Recording still happens in the
reaping thread: an event-loop hop between the collection and the publication
would reopen the window, and a lock cannot cover a gap that spans a thread
boundary. A delivery that waits reads a published code and its refusal carries
it; a child collected by code the library does not own leaves nothing to read,
and that refusal reports `-1` because no code was ever established.

### Pipeline timeout and teardown

A pipeline enforces one deadline for the whole run, rather than a separate
deadline per stage. `_collect_pipeline_inputs`, in
`cuprum/_pipeline_collect.py`, awaits the pipeline against that single deadline
and maps its expiry to `TimeoutExpired`.

The collector's private `_PipelineDeadline` pairs the absolute deadline with
the resolved monotonic clock that stamped it. The stage wait and output gather
debit that same clock. This record is local to collection; it is not a reusable
deadline layer. A spawn without observations retains the collector's fallback
clock.

On expiry, `_collect_pipeline_inputs` calls `_terminate_timed_out_stages` (in
`cuprum/_process_lifecycle.py`) before it gathers stage output. Doing so first
lets the stage pipes reach EOF, so a captured pipeline cannot block on a
producer stage that is still running.

`_terminate_timed_out_stages` delegates to `_terminate_all_shielded`, which
runs the terminations in an owned, `asyncio.shield`ed task and holds off a
caller's cancellation until they finish before re-raising it. Without that
shielding, a cancellation landing in the grace-period wait would skip the
`SIGKILL` escalation and leave a `SIGTERM`-immune stage running. A shield
covers only the one `await` it wraps, so the wait is resumed behind a fresh
shield after each cancellation rather than re-awaited bare: only the teardown's
own completion ends the loop, and the first cancellation is re-raised so the
caller still sees exactly one. `_terminate_all_shielded` also backs
`_cleanup_spawned_processes` (`cuprum/_pipeline_spawn.py`) and
`_cleanup_pipeline_on_error`, and the fail-fast route in
`_terminate_pipeline_remaining_stages` uses the shared
`_await_teardown_shielded` helper directly.

`_await_teardown_shielded` retries the shielded wait in a loop rather than
awaiting the teardown task once: cancelling a task propagates to whatever
future it is blocked on, so a second cancellation landing on a bare
`await termination` would cancel the teardown itself, and `asyncio.gather`
would pass that on to each `_terminate_process`, again skipping the `SIGKILL`
escalation and leaving a `SIGTERM`-immune child alive. The loop re-enters
`asyncio.shield(termination)` until the task reports done, so every wait —
including the retries — stays shielded, and it terminates because the
termination always settles, bounding it by the grace period rather than by the
caller's patience.

`_await_teardown_shielded` is itself built on `_shielded_cleanup`
(`cuprum/_process_lifecycle.py`), the shared primitive behind every shielded
cleanup in the codebase:
`async def _shielded_cleanup[T](cleanup: cabc.Awaitable[T]) -> T`. It owns
`cleanup` in a task, awaits it under `asyncio.shield`, and on cancellation
re-enters the shielded wait until the task reports done, then re-raises. A bare
`await asyncio.shield(coro)` is not enough on its own: the shield keeps
cancellation off the inner coroutine, but the *awaiting* coroutine resumes
immediately, so the run propagates its `CancelledError` while its own cleanup
tasks are still live — leaking exactly the tasks the cleanup exists to
reconcile. The retry loop exists because cancelling a task propagates to
whatever future it is awaiting, so re-awaiting the cleanup task unshielded
would cancel the cleanup itself. It returns the cleanup's value and propagates
the cleanup's own failure when the caller was not cancelled; callers that must
absorb failures do so themselves — `_await_teardown_shielded` does this by
passing `return_exceptions=True`.

`_run_shielded_step` in the same module is the *reporting* variant, for a
caller that must run two cleanup steps and weigh them against each other before
it can say what the caller is owed. It shields the step identically and returns
a `_ShieldedStepFailure(cancellation, failure, value)` rather than raising: a
step that absorbs a cancellation reports it separately from a step that raises
an ordinary failure because the two are owed different treatment. The third
field carries the step's own outcome, which stays meaningful even when the step
was cancelled — a stop that successfully stopped the child and *then* had its
caller cancelled still stopped the child, so the control event describing it
reads its outcome from `value` rather than discarding it alongside the
cancellation. `_settle_teardown` and `_settle_after_stop`
(`cuprum/_process_handle/settle.py`) are the callers, serving
`RunningCommand.__aexit__`, `terminate()` and `kill()`; they need the
separation for both of their rules — the stop's failure has to be known before
the settle's failure can be ranked against it, and the cancellation has to be
re-raised even when the block itself is already failing. Absorbing either
inside the helper would decide too early; raising would abandon the settle and
leave a handle whose `result` stays `None`.

`_arbitrate` is the ranking rule those two callers share, stated once rather
than written out per caller now that the steps report their failures as values.
The one clause that differs between them is whether an ordinary failure is
suppressed when the block already failed, and that difference is passed as the
presence of a pending exception rather than as a strategy flag: the deferred
case is a fact about the caller's own state, so a caller cannot select
suppression without also supplying the exception it is suppressing for. The
rank is otherwise unchanged — cancellation outranks an ordinary failure and is
never suppressible, and the stop's failure outranks the settle's. The helper
raises what it owes rather than returning it, because every caller either
raises it or leaves it to the caller above, and a returned exception invites
one to be dropped.

`_settle_teardown_bounded` in the same module adds a caller-facing ceiling to
that rule for a live byte handle. It runs `_settle_teardown` inside one task
and awaits it through `asyncio.wait` against a single absolute deadline, so a
cancellation absorbed while waiting cannot renew the budget and the shield's
guarantee becomes a supervision rather than a wait with no end. When the
deadline expires the task is handed to `cuprum/_teardown_supervisor.py`, which
retains it in a module-level strong reference set — the loop's own reference to
a task is weak, so an unretained task could be collected mid-reap — attaches a
done callback that retrieves the outcome and logs it, and reports the handoff
once with `operation="reap"`. The reuse is deliberate: the bounded and
unbounded paths must arbitrate identically, and only the unbounded path's
docstring needs to state the rule twice. One rule for anyone editing this area:
do not add a second reaper, and do not cancel the settlement to bound a caller.
The settlement is the only thing that reaps the child.

Callers routed through `_shielded_cleanup` now include
`_await_teardown_shielded`; the timeout, cancellation, and stdin-failure
cleanup paths in `_run_subprocess_with_streams`
(`cuprum/_subprocess_stream_run.py`) and `_run_subprocess_without_streams`
(`cuprum/_subprocess_direct_run.py`, where the direct run moved once the two
run shapes were split); the spawn-failure, timeout, and run-failure paths, plus
`_finalize_pipeline_execution`, in `cuprum/_pipeline_internals.py`; and
`_execute_with_hooks` in `cuprum/_command_internals.py`, which previously used
a bare `await asyncio.shield(...)`. Two further helpers keep multi-step cleanup
as one shielded unit: `_reconcile_run_tasks` in `cuprum/_subprocess_wait.py`
cancels the stdin writer, then drains the stream consumers, and
`_reconcile_pipeline_run_failure` in `cuprum/_pipeline_internals.py` cancels
the stream tasks, then drains the observe-hook tasks. Shielding the halves
separately would let a cancellation landing between them abandon the second.

The direct run's cleanup is one such multi-step unit and is composed rather
than inlined: `_cleanup_direct_run` in `cuprum/_subprocess_direct_run.py`
cancels the stdin writer and *then* settles the owned process group, under a
single shield. The group settlement matters because the writer may be parked on
a pipe that only the descendant holding it can release, and under
`ProcessGroupPolicy.INHERIT` there is no group to signal and the cancellation
is all there is. That helper delegates to `_settle_owned_group_before_draining`
in `cuprum/_subprocess_stream_post_exit.py`, which the direct run, the streamed
run, and the `lines()` drain all share.

The inter-stage pump tasks, created by `_create_pipe_tasks`, are created and
owned by `_collect_pipeline_inputs` rather than by `_wait_for_pipeline`. This
matters because a non-positive deadline gives `asyncio.wait_for` a zero
timeout, and that cancels `_wait_for_pipeline` before its body — and therefore
its `finally` — ever runs, so that `finally` cannot reconcile the pumps. On the
timeout route, `_reconcile_pipe_tasks` cancels and drains the pump tasks
instead.

### Command preparation, and the owned running-command handle

The boundaries above carry a single command or a pipeline through to its result.
`SafeCmd.start()` is the entry point that does not: it hands the spawned child
back to the caller as a `RunningCommand`, so the caller decides when, and
whether, the run ends. The handle is a second way to own a `run()`, not a
second implementation of one, and the boundaries below are what keeps it that
way.

`cuprum/_process_handle/reporting.py` owns the handle's half of the control
observation channel: which `ControlOutcome` a control operation is reported as.
The classification has three arms — the refusal named by the error a delivery
helper raised, a stop that delivered nothing against a still-live child, and a
delivery or escalation read off the outcome directly — and it is stated once
there rather than inline at each public verb, so `signal`, `terminate`, and
`kill` cannot drift apart as they change. A fourth situation is not an arm:
with no observer registered the measurement is `None` and nothing is reported
at all, which is why every function in the module tolerates `None`.

`cuprum/adapters/_tracing_control_join.py` owns the adapter's half: how one
control event is projected onto the execution span its run already opened. It
is a sibling of `_tracing_fields.py`, `_tracing_line_stream.py`, and
`_tracing_native_pump_cleanup.py` under the same convention — a mixin
`TracingHook` inherits, so `record_event_on` is a method of the hook while its
implementation lives beside the other projections.
`cuprum/adapters/tracing_adapter.py` re-exports `record_control_events`, so the
join stays importable from the module callers already import.

`cuprum/_command_prepare.py` is the shared preparation seam between `run()` and
`start()`. `_prepare_owned_command(cmd, state)` opens the run's
presentation-sink session, prepares its observation, emits the `plan` event,
runs the `before` hooks, and builds the execution bundle, returning a
`_PreparedCommand` that carries the bundle and the tracking together — neither
is usable without the other, because the tracking owns the session the bundle
was opened from and the pending tasks the run's finalization drains. Keeping
that prefix in one place is what stops the two entry points drifting apart: a
change to the plan event's tags, or to the order the bracket opens in, lands
for both. The prefix owns its own failure handling, because a plan observer or a
`before` hook can raise before any child exists and the session it opened
still has to be closed.

`SafeCmd.run()` and `run_bytes()` reach the seam through
`_run_prepared_command` in `cuprum/_command_internals.py`; pipeline execution
does not use this seam at all, and emits its own per-stage `plan` events and
runs each stage's `before` hooks in `cuprum/_pipeline_observation.py`, where
`_emit_plan_events_and_run_before_hooks` is the pipeline's counterpart of the
same prefix. A pipeline opens its session in `_pipeline_config.py` instead, so
the shared prefix covers the two single-command entry points and nothing else.
The three helpers `_command_prepare` borrows from `_command_internals` are
imported inside the function rather than at module scope, because
`_command_internals` imports `_prepare_owned_command` back for the `run()` path.

`cuprum/_process_handle/` owns the handle itself, split by question:

The handle's modules and their single responsibilities are listed in
[repository layout](repository-layout.md#owned-running-command-handle-modules).

`_process_handle_errors` is the one module of the handle that lives outside the
package, because `cuprum.sh` re-exports both refusals: the facade needs them
importable without reaching into the handle's internals.

Four claims are worth knowing before changing the handle: settlement,
caller-owned deadlines, cancellation-safe teardown, and what the control
operations promise.

**Settlement happens once.** The handle holds the single task that drives a run
to its end, and every operation that needs an outcome awaits that same task
rather than starting a second. That is what makes concurrent waits one
settlement with several readers, and it is also what keeps `terminate()` from
racing a wait: stopping the child first unblocks the shared task, which then
completes normally and hands every waiter the result. Because it is a task
rather than a lock held across the wait, a cancelled caller leaves the
settlement running, and the next caller awaits the same task and gets the same
outcome. There is deliberately one assembly path: `terminate()` and `kill()` do
not build a result of their own — they stop the child, and the ordinary wait
that follows observes the death and reports the signal that caused it. A second
assembly path would be a second place for the exit code, the exit event, and
the relay diagnostics to be read at different moments.

**A deadline belongs to the caller that named it.** The settlement task carries
no deadline at all, and the wait under `coordinator.py` is unbounded: the
child's own end is the only thing that stops it. The handle spawns from a
bundle with its standing timeout stripped, so nothing on that path can act on
one; the resolved value travels on `_HandleRun.default_timeout` instead, where
`RunningCommand.wait` consults it when the caller supplies no deadline of their
own. What `settlement.py` applies is therefore a deadline on *that caller's*
await of the shared task: a caller that names a deadline and runs out of time
stops the child, records the outcome that stop produced, and raises its own
`TimeoutExpired` built from its own deadline and the drained output, while
every other caller — the one that named none, the one that named a longer one,
the one that arrived afterwards — simply reads the one recorded outcome.
Keeping the caller's clock out of the shared wait is what stops one caller's
deadline being imposed on another's wait.

**Teardown is cancellation-safe, and reconciliation always runs after the
process is gone.** Every stop and teardown path runs shielded, through
`_shielded_cleanup` or its reporting variant `_run_shielded_step`, so a
cancellation arriving mid-grace cannot leave a child running with nobody
holding it; the caller's cancellation is re-raised afterwards. The order
matters as much as the shield: cancelling a stream consumer while the child is
still writing would turn a clean shutdown into a broken pipe, and a
cancellation landing mid-drain would leave consumers nobody holds. Leaving an
`async with` block runs stop and settle as two separately guarded steps, and
neither is skipped when the other fails — reaping without settling would leave
a handle whose `result` stays `None` forever. Escalations are serialized on the
run's `stop_lock`, which is what stops a second stop racing the first one's
grace period and delivering the forced signals twice; the settlement shares the
*outcome* a stop produced, while this one lock shares the escalation itself.

**Control operations are ordered by how much they ask of the child.**
`signal()` asks for exactly the number named and takes no view on how the child
responds, so it does not settle the run: a child it has not ended is still the
caller's to wait on or stop. `signal()` is the one operation the operating
system can refuse in ways the caller must act on, so its two refusals have
types of their own — a child that has already exited is an ordinary racing
outcome reported with the exit code the handle recorded, while a platform that
cannot deliver a caller-named signal is a limitation no retry can fix.
`terminate()` is the cooperative stop — `SIGTERM`, the grace period, then
`SIGKILL` if the child is still there, with the grace defaulting to the
execution context's `cancel_grace`. `kill()` skips the request entirely, which
is why it is a separate path rather than the escalation with a zero grace: a
zero-grace escalation still sends `SIGTERM` first, so a child that dies from it
reports `-15` rather than the `-9` the caller asked for.

`cuprum/_process_handle/tasks.py` owns the other half of ownership, the run
record itself. `_HandleRun` holds the process, the bundle it was spawned from,
the tracking that owns its sink bracket and observe-hook tasks, and the task
ownership that reconciles its stdin writer and stream consumers; every handle
owns one, including a handle whose streams went to `DEVNULL`, so the handle has
one reconciliation path and one teardown path rather than a capture-dependent
fork in each. `_start_handle_run` samples both clocks before the spawn, emits
the child's `start` event, and attaches the tasks that will drive the run.
Announcing and attaching are both inside its guard, because a child nobody has
been told about, and a child whose streams nobody attached, are alike in being
a child nobody would reap; either failure reclaims the child through
`control.py` before it propagates. The idle monitor is armed when the handle
starts waiting rather than at spawn, so the time a caller spends holding a
handle without waiting is not counted as the child's silence, and it is
deliberately not detached from the bundle, because the monitor's presence is
what decides whether the child's streams are piped at all.

The handle reuses the exit and resource paths described above rather than
reimplementing them. Every route to the end converges on `_settle_handle_run`,
which waits through `_await_process_exit` in `cuprum/_process_exit.py` — the
same helper the three subprocess exit-wait paths use, which accepts an
already-published `returncode` and otherwise races `process.wait()` against the
backoff poll that closes the asyncio lost-wakeup race. The state checks reuse
the non-reaping `waitid` probes from that module too: `_deliver_signal` reads a
zombie's ending through `_observed_exit_code` rather than trusting a
`returncode` its owner has not published yet, so a delivery into a child that
has already exited is refused instead of reported as delivered. Child-resource
accounting comes from `cuprum/_wait4_process.py`: the handle's child is spawned
through `_spawn_subprocess`, which routes through `spawn_direct_process`, so on
the `wait4` backend this one reaper owns the reap and the one-reaper rule above
applies unchanged — `_Wait4Process.send_signal` still calls `os.kill` directly,
and the guard and the kill still sit together under the settlement lock. A
handle therefore reports the same resource figures `run()` reports for the same
command: `_build_handle_result` calls `resource_usage_for(run.process, None)`
with no before-spawn snapshot, which selects the child's own figure and leaves
the aggregate fallback unreachable rather than measuring it late.

**The published lifetime-budget recipe depends on four handle guarantees.** The
recipe is a caller-owned watchdog that calls `wait(timeout=remaining)` against
a deadline sampled before `start()`; it is stated in
[ADR-033](adrs/adr-0033-owned-handle-lifetime-budget.md) and tested in
`cuprum/unittests/test_running_command_lifetime_budget.py`. Because it adds no
runtime API, changing any of the four below can break a documented contract
without changing a public signature:

1. **One settlement serves every waiter.** The watchdog must share the same
   settlement as a foreground or later `wait()`, so the two observe one
   `CommandResult` rather than two outcomes.
2. **A deadline belongs to the caller that named it.** The watchdog's expiry
   must stop the child and raise only to the watchdog task; a concurrent
   unbounded `wait()` must receive the recorded result. Moving the deadline
   into the shared settlement would impose it on every waiter.
3. **A cancelled waiter must not cancel the settlement.** The recipe joins
   the watchdog after the ownership context exits, so the settlement has to
   survive both the watchdog's own cancellation and any cancellation that
   reaches the joining caller. This is the shield in `_Settlement`, not a
   property of the watchdog.
4. **Expiry leaves a readable result and an idempotent teardown.** The
   recorded `CommandResult` must remain readable after `TimeoutExpired`, and
   `__aexit__` after expiry must report that result rather than signalling
   again or raising. The expiry's captured output depends on capture being
   forced on for every handle.

The recipe's tests are split by responsibility; the
[repository layout](repository-layout.md#owned-handle-lifetime-budget-recipe-modules)
maps each support module and case file. The process-level guard requires
identity-safe pidfds: it refuses to start without them, and it fails while
recording a live child whose handle cannot be opened, so the started child is
settled through its ownership context rather than left to a body that may never
reach a context exit. The real-child cases skip where pidfds are absent. A
parent whose descendant can be reclaimed only through the guard is recorded with
`reclaim_ack=...`, so an expiry waits for that acknowledgement and refuses to
signal a parent whose reclaim is still unconfirmed. A run that leaves a reader,
writer, or watchdog task pending, or an unretrieved task failure, fails
owned-cleanup assertion.

`tests/helpers/pipe_holding_child_support.py` owns the fixture sources that
make the reclaim barriers real: `PIPE_HOLDING_PARENT_SOURCE` spawns
`PIPE_HOLDING_GRANDCHILD_SOURCE`, which inherits the run's pipes and ignores
`SIGTERM`. The parent reclaims through `SIGUSR1` or by polling
`<pid_file>.reclaim`, waits `CUPRUM_RECLAIM_DELAY` seconds when set, kills and
reaps the grandchild, and only then writes `<pid_file>.reclaimed`; that
acknowledgement is what `reclaim_ack=...` waits for before the guard may signal
the parent. `pipe_holding_child_argv` in `tests/helpers/timeouts.py` assembles
this argv for the cases that need a descendant holding the pipes.

The launch boundary samples two things before anything can observe it.
`_run_bounded` reads the spawn-inclusive deadline before `start()`, so
admission, spawn, the start event, and task attachment all spend the budget.
`_start_launch_with_baseline` reads `Task.cancelling()` after `start()` returns
and before the start observer runs, so a cancellation the observer requests is
recognized as the caller's rather than mistaken for history. If the observer
raises, `_settle_observer_failure` settles the started handle through
`__aexit__` and joins that teardown through cancellation with the same
baseline; a cancellation delivered during teardown outranks the observer's
failure.

The composition's properties are tested at two levels. `_raise_for_outcome` is
enumerated with Hypothesis over cancellation, expiry, block, teardown, and
watchdog outcomes; `_select_teardown_error` and
`_select_independent_cancellation` have their own property module. A stateful
machine draws the orderings of arming, completion, failure, self-cancellation,
watchdog expiry, and caller cancellation, and checks the ranked outcome, a
single composition cancellation, a settled child, and no pending tasks. The
case files are listed in the
[repository layout](repository-layout.md#owned-handle-lifetime-budget-recipe-modules).

See [Cuprum design](cuprum-design.md) §13.10, including §13.10.8 for the
composition, and
[ADR-007](adrs/adr-0007-subprocess-execution-module-boundaries.md) — including
its addenda of 2026-10-11 and 2026-10-13 — for the module boundaries and the
private-import compatibility rules the handle's split preserves.

See [Cuprum design](cuprum-design.md) §8.1.3 for the accepted rationale.

## Subprocess timeout observability

Subprocess timeouts surface through the existing `ExecEvent` / `sh.observe()`
observe-hook stream (see the [users' guide](users-guide.md) for the public
event contract) and, mirroring the `cuprum.stdin` convention, through a
best-effort `cuprum.timeout` log record carrying the same stable `cuprum_*`
`extra` fields. Both accompany — never replace — the public `TimeoutExpired`
exception and the existing `start` and `exit` events.

Three observe events are added to `ExecPhase`:

- **`timeout`** — emitted before `TimeoutExpired` when a run exceeds its
  deadline. Fields: `operation` (`"wait"`), `pid`, `timeout_s` (the configured
  timeout), `error_type` (`"TimeoutError"`), and `timeout_mode`, which
  distinguishes an `"elapsed_deadline"` wall-clock expiry from a
  `"non_positive_immediate"` expiry taken for a non-positive (`timeout <= 0`)
  deadline that never awaits the process. `timeout_s` is always the value the
  caller configured, never the remainder the run had left: an operator reading
  the diagnostic has to be able to match it to the argument they passed.
- **`teardown_error`** — emitted when cancelling and draining a stream
  consumer surfaces an unexpected exception during teardown. Fields: `operation`
  (`"drain"`), `pid`, and `error_type` (the comma-joined failure classes). The
  failure is absorbed to preserve the primary timeout or cancellation, but
  stays observable through this event.
- **`capture_eof_grace_expired`** — emitted when a capturing drain exhausts
  `_CAPTURE_EOF_GRACE_S` with one or two readers still pending. It carries the
  execution's `exec_id` and `pid`, `operation` (`"drain"`), `eof_grace_s`, and
  `pending_readers`. It is projected to the
  `cuprum_capture_eof_grace_expired_total` counter, labelled only by `program`
  and `project`, and to a `cuprum.capture_eof_grace_expired` event on the
  matching trace span. No captured stream payload is emitted; unexpected reader
  failures remain the separate `teardown_error` signal.

The two timeout-expiry routes report through `_report_timeout_expiry` in
`cuprum._timeout_reporting`, which pairs the log record with the observe event
from one set of values so the two channels cannot drift. The single-command
path calls it from `_wait_for_exit_code_within_timeout`; the pipeline path
calls it from `_report_pipeline_timeout_expiry`, once per stage, because a
pipeline enforces its deadline for the whole run and so never passes through
the single-command wait helper. Capture-grace expiry instead uses
`_report_capture_eof_grace_expiry`, which has no payload or timeout exception
to report.

`_timeout_reporting` is a module of its own rather than part of
`_subprocess_timeout` because this surface is shared by both paths: the
pipeline caller cannot import the timeout-translation module without closing an
import cycle. It imports `_EventDetails` from `_pipeline_types`, the module
that defines it, rather than from `_pipeline_internals`, which merely
re-exports it and would reintroduce that cycle. Splitting it out also brought
`_subprocess_timeout` back under the 400-line module ceiling.

Emission is best-effort and cannot alter control flow: a synchronous
observe-hook failure (which `_StageObservation.emit` otherwise re-raises) is
swallowed outright, so it can never mask `TimeoutExpired` or `CancelledError`.
A hook that returns an awaitable is scheduled as a background task instead;
those tasks are still tracked and drained during cleanup, and a failure there
is aggregated with the active error into a `BaseExceptionGroup` rather than
replacing it, so the primary error is preserved within the aggregate. The
metrics adapter counts timeout and teardown phases as `cuprum_timeouts_total`
and `cuprum_teardown_errors_total`, and counts `capture_eof_grace_expired` as
`cuprum_capture_eof_grace_expired_total`. Those counters use the `program` and
`project` labels; `cuprum_teardown_errors_total` additionally carries an
`operation` label naming the failed cleanup step. Every emitter passes a
literal, so the extra series stay bounded: `drain` from the timeout reporter,
and the `_ReclaimOperation` values (`terminate`, `task_settle`, `stdin_close`,
`output_discard`, `transport_close`, `capture_cleanup`) from the startup
reclaim. A teardown error that names no step keeps the shared label set rather
than inventing one. The tracing adapter records them as ancillary span events
and leaves the span open until `settled` closes it.

The parallel `cuprum.timeout` log records use the same field names under the
`cuprum_` prefix (`cuprum_operation`, `cuprum_pid`, `cuprum_timeout_s`,
`cuprum_error_type`, `cuprum_timeout_mode`, `cuprum_streams`, and
`cuprum_teardown_outcome`): `subprocess_timeout_expired` (`WARNING`) for expiry
and `subprocess_teardown_drain_failed` (`ERROR`, `cuprum_teardown_outcome` of
`"drain_error"`) for a drain failure. A logging failure is likewise swallowed.
`cuprum_streams` names the readers that failed, and the paired `teardown_error`
event carries the same streams in its note: the event has no field for them,
and which reader stopped is what separates a failure that ended the run from
one a teardown merely absorbed.

### One execution budget

A configured `timeout` is a budget for the *run*, not for each wait inside it.
The run samples one monotonic instant immediately before it spawns and carries
it as `_SubprocessExecution.started_at`; every phase from that instant on — the
spawn itself, the exit wait, and the post-exit boundaries — then spends the
remainder measured from it, through the single expression
`cuprum._subprocess_deadline._deadline_for_collection`. Its arithmetic lives in
the pure kernel `_remaining_budget`, which the exit wait, the streamed
post-exit boundary, and the line-stream collect all reach.

The start is sampled *after* the preparation that precedes the spawn — the
allowlist and catalogue checks, the `plan` event, the before hooks, and
building the execution bundle, all in `_prepare_owned_command` — so that
preparation is outside this budget and a slow preparation is not bounded by
`timeout`. The budget covers the spawn and everything after it, and nothing
before it.

The exit wait used to be the exception: it wrapped itself in a fresh relative
`execution.timeout`, which refunded the time the spawn had already spent. A run
whose spawn was slow, or that had reached the exit wait with most of its budget
gone, then received another full timeout there. That is the accounting defect
[#821](https://github.com/leynos/cuprum/issues/821) fixes; a regression test in
`cuprum/unittests/test_one_run_deadline.py` pins it, and
`cuprum/unittests/test_one_run_deadline_crosshair.py` proves both a reset and a
re-based budget violate the exactness contract.

Two rules follow, and both are why the code is shaped as it is:

- A non-positive *configured* timeout is answered before any clock is read, so
  `timeout=0` is decided by configuration rather than by scheduling. A positive
  timeout whose remainder a phase finds already spent takes the same immediate
  branch, and reports `mode="elapsed_deadline"` rather than
  `"non_positive_immediate"`, because the caller did not configure a
  non-positive value.
- An owned `RunningCommand.wait(timeout=...)` is *not* covered by this budget.
  Its bundle is built with `timeout=None`, so the exit wait there is unbounded
  and the caller's deadline wraps the shared settlement task separately. The
  handle bounds one wait call, not the child's lifetime; ADR 0033 owns that
  contract and this accounting does not change it.

#### Measuring timeout completion

`scripts/bench_timeout_completion.py` is the timeout-completion measurement
CLI. Its scenarios are `cooperative` (a sleep `SIGTERM` ends), `immune` (a
child that ignores `SIGTERM`, so the escalation must fire), and `noop` (a child
that exits at once), plus `all`; `--group inherit` or `--group owned` selects
the process-group policy. It writes a JSON report and reports measurements
without any pass/fail threshold, because latency depends on host load.

`scripts/timeout_completion_phase.py` is the internal phase-record module: it
owns the phase stamping, the interval calculation, and the summary, and it
drives runs through the public `sh.observe()` hook rather than private state.

Run it with
`uv run --group dev python scripts/bench_timeout_completion.py --help`. Its own
tests, `scripts/tests/test_bench_timeout_completion.py`, are selected through
`PYTEST_TARGETS` in the `Makefile`. Recorded results and the environment they
were taken on live in
[the #821 evidence document](issue-821-timeout-completion-evidence.md).

## Subprocess stdin injection

When `stdin: StdinInput` is passed to `SafeCmd.run()`, the following sequence
executes:

1. `StdinInput.resolve(ctx)` encodes `text` via the execution-context
   encoding/errors, or returns `data` bytes unchanged. Mutual exclusion is
   enforced at `StdinInput` construction time by `__post_init__`.
2. The resolved payload is carried as `_ExecutionState.stdin_data`. The stdio
   plan and the stream bindings are resolved from it — together with `output`'s
   targets — in `_build_subprocess_execution`, which stores the result as
   `_SubprocessExecution.stdio: _ResolvedStdio`.
3. `_spawn_subprocess` writes the binding through as `_stdin_stdio(...)`, which
   is explicit per plan: `DEVNULL` for `_DefaultStdin`, `None` for
   `_InheritStdin`, and `PIPE` for the three plans cuprum writes to. Omission is
   `_DefaultStdin`, so a run with no source and no target gives its child an
   empty stream at end-of-file; a run that asks `RunOutputOptions` for an
   explicit stdin pipe resolves to `_PipeStdin` instead, and one that asks for
   `StdioTarget.inherit()` resolves to `_InheritStdin`.
4. `_spawn_stdin_writer` dispatches on the resolved plan and creates an
   `asyncio.Task` for whichever writer it names. A payload goes to
   `_write_stdin`, which writes the bytes, drains the pipe, and closes it. A
   producer (`StdinStream`) goes to `_write_stdin_stream`, which pulls one
   chunk at a time, writes it, awaits `drain()` before pulling the next, and
   closes the pipe on every exit path. `drain()` returning establishes neither
   that the transport's write buffer is empty — it returns at the low-water
   mark — nor that the child has read the bytes off the pipe, so the bound is
   on how far ahead of the child's reads the writer may run. The payload writer
   logs an `OSError` or a `RuntimeError` to `cuprum.stdin` and emits a
   `stdin_error` trace event, and the run continues: a child that closed its
   stdin early is observed rather than treated as fatal. The producer writer
   distinguishes an early close from a producer that genuinely failed. An early
   close — a `BrokenPipeError`, a `ConnectionResetError`, or an `OSError`
   carrying `EPIPE` — gets the same `cuprum.stdin` log and `stdin_error`
   emission, and the run proceeds to the child's exit code. Any other producer
   or encoder failure is raised as the public `StdinSourceError` and ends the
   run, because a producer that broke is not the same event as a child that
   stopped reading. Successful writes emit a `stdin` event with a byte count.
   The metrics adapter increments `cuprum_stdin_bytes_total` for successful
   writes and `cuprum_stdin_errors_total` for failure events.
5. In the streaming path (`_run_subprocess_with_streams` in
   `cuprum/_subprocess_stream_run.py`), the stdin writer task runs concurrently
   with the stdout/stderr consumer tasks, and the exit rendezvous watches all
   three. A consumer that fails — a raising `on_line` callback, typically —
   ends the run at once instead of waiting for a child that a full, undrained
   pipe will never let exit. On a failure, `TimeoutError`, or
   `asyncio.CancelledError`, `_wait_for_streamed_process_exit` reconciles the
   stdin writer and stream consumers exactly once via `_reconcile_run_tasks`.
   Only a `TimeoutError` the rendezvous did *not* raise from a monitored task
   is the run's deadline: `_is_early_failure` decides that by identity, and a
   task's own error takes the same `preserve=False` route as any other failure.
   The timeout reconciliation passes `preserve=True` so the bounded EOF grace
   preserves partial text before `_handle_stream_timeout` raises
   `_SubprocessTimeoutError`; cancellation passes `preserve=False` and re-raises
   `CancelledError` after all tasks settle.
6. In the non-streaming path, `_execute_subprocess` delegates to
   `_run_subprocess_without_streams` in `cuprum/_subprocess_direct_run.py`,
   which creates the same writer task and awaits the exit through
   `_await_exit_or_writer_failure`, racing the exit wait against the writer so
   a producer that fails at once ends the run with its own error rather than
   being reported later as a slow child. The exit wait it wraps,
   `_wait_for_exit_code_within_timeout`, carries the run's whole configured
   deadline; the *writer* await that follows is a separate await with its own
   bound, and it has to be, because the writer can park on a pipe no reader
   will ever drain — a descendant that inherited the run's stdin and does not
   read it — so an unbounded await there hangs the run past a deadline it had
   already reached. `_await_writer_within_deadline` therefore takes
   `_deadline_for_collection(execution)` and awaits the writer under it,
   shielded so the bound is reached before the writer's own 0.5 s close grace
   rather than after it. A run that configured no `timeout=` has no remainder
   to spend and no expiry to report, so `_await_writer_within_deadline` takes
   the shared `_settle_stdin_writer` window on that branch instead: passing
   `None` to `asyncio.timeout` means no bound anywhere, and the same parked
   writer would hold such a run for ever. The deadline bound applies to the
   runs that have a deadline; the settle window is what bounds one that does
   not. On expiry, and equally on `asyncio.CancelledError` or an unexpected
   failure from either wait, `_cleanup_direct_run` cancels and drains the
   writer task via `_cancel_stdin_writer` and then settles the run's owned
   group, both under one shield, so a stdin drain blocked on an unread pipe can
   neither delay the timeout's translation nor outlive the run. Cancellation
   and other failures are then re-raised unchanged; only the writer-deadline
   expiry is translated through `_handle_stream_timeout` with `None` payloads,
   so a caller receives the same public `TimeoutExpired` whichever route
   expired.

The `tests/helpers/stream_pipes.py` module provides
`drain_blocking_payload_size()`, a shared helper returning a stdin payload size
that reliably wedges the writer's `drain()`. It probes the real OS pipe
capacity (via `fcntl(F_GETPIPE_SZ)` on Linux) and adds a mebibyte of headroom,
falling back to a conservative default on platforms that cannot probe it so
callers need no platform guard. It exists solely to make blocked-`drain()`
regression tests deterministic and is shared by `test_safe_cmd_stdin.py` and
`test_observe_stdin_early_close.py`; new blocked-writer tests should reuse it
rather than hardcoding a payload size.

`_execute_with_hooks(cmd, execution, tracking)` is the single site that runs
`_execute_subprocess`, iterates after-hooks, and co-ordinates cancellation-safe
cleanup of pending hook tasks via `_shielded_cleanup` (see "Pipeline timeout
and teardown" above). It replaces the try/except ladder that previously lived
inline in `SafeCmd.run`, keeping the public method to a minimal orchestration
skeleton (plan event, before-hooks dispatch, delegation).

`_build_stream_config(execution, discard_on_cancel)` centralizes construction
of the `_StreamConfig` used by the streaming execution path
(`_run_subprocess_with_streams` in `cuprum/_subprocess_stream_run.py`).
Extracting it removes one branch from that function, reducing its cyclomatic
complexity below the CodeScene threshold, and makes the stdout-sink resolution
logic testable in isolation. The required `discard_on_cancel` event is shared
by both stream consumers and is set by `_settle_consumers` only for cleanup
paths that must discard retained output.

Passing no `StdinInput` leaves subprocess stdin inherited from the parent
process, preserving the pre-feature behaviour.

## Native hand-off stall diagnostics

`test_auto_backend_repeated_native_pipeline_hand_off` repeats a real two-stage
native pipeline on Linux to catch an intermittent hand-off defect, so it cannot
bound an attempt on elapsed time: a slow host and a stalled hand-off look
identical to a wall-clock deadline. It bounds each attempt on *observed
progress* instead, classifying a stall from evidence captured before the
pipeline is cancelled.

`tests/behaviour/_native_pipeline_liveness.py` holds the clock arithmetic, and
`tests/behaviour/_native_pipeline_hand_off.py` the runner that applies it: an
observe hook refreshes a progress clock on every `start`, `stdout`, `stderr`,
and `exit` event, and a stall is captured once none arrives for
`NO_PROGRESS_INTERVAL_S` (0.5 s). The 30 s
`_REPEATED_NATIVE_PIPELINE_TIMEOUT_S` is a suite-safety backstop for the whole
16-attempt loop, not a per-attempt bound: `expired` tests the quiet period
first, so only a run still progressing when it is spent reaches it. A run that
reaches it before an attempt starts skips unclassified through
`pre_attempt_backstop_reached` — a plain deadline comparison, with no progress
clock yet to tie-break on and no child state yet to classify.

`_classify_stall` in `tests/behaviour/_native_pipeline_stall.py` tests every
`HUNG_HANDOFF` rule before the starvation fallback, so starvation is reported
only when no positive evidence of a missed close was captured. `HUNG_HANDOFF`
fails the attempt; `HOST_STARVATION` skips it.

Table 1: stall verdicts and the evidence that selects them

| Evidence at the stall                                                             | Verdict           |
| --------------------------------------------------------------------------------- | ----------------- |
| A parent-held write end feeds a `pipe_read` child whose upstream stage has exited | `HUNG_HANDOFF`    |
| Every tracked child has exited, but a parent read end still holds unread bytes    | `HUNG_HANDOFF`    |
| Pending tasks outlive every child that is not `R` or `D`                          | `HUNG_HANDOFF`    |
| A child is present and none of the above applies                                  | `HOST_STARVATION` |

Two details are load-bearing. Rules compare stages by the
`pipeline_stage_index` tag, which Cuprum attaches to every pipeline event; the
typed `ExecEvent.stage_index` field is set only on `pipeline_fail_fast`, so
reading that field would find nothing. And they read the upstream stage's
*process* state rather than its `exit` event, because a pipeline emits `exit`
for every stage in one batch once the whole run settles
(`cuprum/_pipeline_results.py`), so a stalled run never emits one.

`tests/helpers/process_state.py` holds the procfs and pipe probes the snapshot
is built from: `process_state`, `child_pipes`, `parent_write_fds`,
`parent_read_fds`, and `read_end_pending_bytes`. Every query degrades rather
than raising, so one procfs race cannot hide the stall that triggered the
diagnostic. A child's own descriptors leave `/proc/<pid>/fd` as soon as it
exits, so bytes it never handed over are observable only on the *parent's* read
end, which is why the snapshot pairs each child's stdout pipe target with the
read descriptor this process still holds. The pipe target is therefore recorded
when the child's `start` event arrives, not at stall time: read any later and
the child is already gone, which is exactly how that check would fail to fire
in the situation it exists for. The access mode is masked out of `F_GETFL`
rather than read from `os.O_ACCMODE`, absent on some runtimes, where naming it
would escape the helper's `OSError` guard as a traceback.

The liveness policy is clock arithmetic, so it is exercised by moving a clock
rather than by waiting on wall time: `quiet_for_s` and `LivenessBound` in
`tests/behaviour/_native_pipeline_liveness.py`, and `_ProgressTracker` in
`tests/behaviour/_native_pipeline_hand_off.py`, each accept an injectable clock
defaulting to `time.monotonic`, so a test advances that clock instead of
sleeping or measuring real elapsed time.
`tests/helpers/native_pipeline_doubles.py` holds the doubles both liveness
modules drive, and reuses `ControllableMonotonicClock` from
`cuprum/unittests/_pump_clock_test_helpers.py` rather than carrying a second
copy of it; each double is handed the clock to move, so a shared module-level
clock does not couple the two modules. The clock is placed at an instant
(`advance_to`) rather than nudged by a delta, so a fixture that resets one
between tests and an attempt that moves one repeatedly both land on the value
they named instead of accumulating.
`tests/test_native_pipeline_liveness_runner.py` drives `_run_liveness_bounded`
and `_NativePipelineHandOff.run_attempt` through a controllable pipeline double
to both bounds: the quiet observation stream and the spent suite-safety
backstop. `tests/test_native_pipeline_stall_diagnostic.py` pins the rendered
`_format_stall` report with Syrupy snapshots, asserting it names the attempt,
the process and pipe evidence, and the pending tasks.
`tests/test_native_pipeline_stall_properties.py` generates snapshots for
`_classify_stall` with Hypothesis, asserting that a positive verdict survives
unrelated children and does not depend on the order evidence was captured in.

The Makefile's `PYTEST_TARGETS` names
`tests/test_native_pipeline_hand_off_support.py`,
`tests/test_native_pipeline_liveness.py`,
`tests/test_native_pipeline_liveness_runner.py`,
`tests/test_native_pipeline_stall_diagnostic.py`,
`tests/test_native_pipeline_stall_properties.py`,
`tests/test_native_pipeline_stdout_capture.py`, and
`tests/test_process_state_helper.py`, so `make test-python` runs them; the
coverage job invokes pytest with no path targets and collects the repository
root. The full reasoning, including the load evidence against host starvation,
is in
`docs/debugging/debugging-plan-2026-09-21-native-pipeline-handoff-stabilize.md`.

## YAML lint

`make lint` runs `make github-actions-lint` as a prerequisite. It runs
`yamllint --strict` over every tracked `.yml` and `.yaml` file, reading
`.yamllint.yml`, which extends the estate base `.yamllint-estate.yml` (a
verbatim copy of the estate canon; do not edit it). The base ignores Helm chart
templates (`**/charts/**/templates/`), so a tracked file there is passed to
yamllint but not checked, and a local `ignore` in `.yamllint.yml` replaces that
entry rather than adding to it. Run it from the repository root, because
yamllint resolves `extends` against the current directory. It then runs
`actionlint`, which checks the GitHub Actions workflows, accepting the runner
labels in `.github/actionlint.yaml`, and runs ShellCheck over their Bash and
`sh` `run:` scripts when it is on `PATH` (it skips PowerShell steps).

Install the tools locally at the versions CI uses:
`uv tool install yamllint==1.38.0`, and the `actionlint` 1.7.12 and
`shellcheck` 0.11.0 release binaries (a package manager's builds can differ and
change what the lint reports). CI installs the same pinned versions with the
`install-yaml-lint` action of `leynos/shared-actions` before it runs
`make lint`. The `YAMLLINT` and `ACTIONLINT` variables name the commands when
they are not on `PATH`.

## Package-root import cost and lazy re-exports

`import cuprum` is a fixed cost every one-shot caller pays, so
`cuprum/__init__.py` resolves its public names on first access rather than
importing them eagerly. Each name is served by a module-level `__getattr__`
(PEP 562) that imports its defining module once, caches the object in the
package globals, and raises `AttributeError` for a name the package does not
publish. The name-to-module table lives in `cuprum/_exports.py`, which imports
nothing, so the package facade is still only docstrings, imports and the two
PEP 562 hooks.

Keep these facts in step when adding a public name:

- **One source of truth is still the public surface.** `cuprum/_exports.py`
  declares each name and its module in `EXPORT_GROUPS`, the submodules in
  `SUBMODULES`, and `__all__` lists the union.
  `cuprum/unittests/test_public_api_lazy_exports.py` asserts that the three
  agree, that every re-export is the defining module's object *by identity*,
  and that every submodule resolves to the module itself.
- **Static analysis needs the `TYPE_CHECKING` block.** The runtime imports are
  deferred, so the same names must be re-declared under
  `if typ.TYPE_CHECKING:`. A name added to `__all__` and the export table but
  omitted there is invisible to `ty`, `pyright` and IDE completion, with no
  runtime symptom; the same test module compares the block against `__all__`.
- **Submodules are not re-exports.** `cuprum.sh` is published by importing
  `cuprum.sh`, not by reading a `sh` attribute from it. A submodule therefore
  belongs in `SUBMODULES`; resolving it as a re-export reads an attribute the
  module never has.

### What the facade does and does not save

The measured attribution for [issue 823][issue-823] is the reason the change is
scoped to the facade. On CPython 3.13, interleaved on the same host:

| import                                             | beta3 modules | candidate modules | beta3 min | candidate min |
| -------------------------------------------------- | ------------- | ----------------- | --------- | ------------- |
| `import cuprum`                                    | 221           | 2                 | 183.8 ms  | 6.5 ms        |
| `from cuprum import Program, ProgramCatalogue, sh` | 221           | 210               | 164.2 ms  | 156.6 ms      |

The first row is the bare import and nothing else. Reaching a name resolves it
through `__getattr__`, which imports the module that defines it, so the saving
depends on which name is touched: `cuprum.Program` costs 3 modules and about 7
ms, while `cuprum.ProgramCatalogue` costs 6 modules and about 19 ms because it
pulls in `cuprum.catalogue`. Those two timings were taken on CPython 3.15.2
free-threaded, not the 3.13.13 the table above uses, so compare the module
counts with the table and not the milliseconds. The 2-module figure is
therefore the floor a caller that imports the package without using it pays,
not the cost of any particular use.

The second row is the honest limit: importing `cuprum.sh` still loads the run
path's own closure, so a one-shot caller that builds and runs a command does
not benefit. The growth between beta2 and beta3 is in that closure — 148
modules with an empty package facade in beta2, 209 in beta3 — and removing it
would mean restructuring `cuprum.sh`'s import graph (the `SafeCmd` mixin bases
and the ordinary internal imports listed in
[the issue's ExecPlan][execplan-823]), not deferring the facade.
`benchmarks/import_time_benchmark.py` measures the before/after reproducibly;
the raw records are under `docs/profiling/issue-823-import-time/`, including
`candidate-statement-paths.json`, which holds one sample set per access path.

[execplan-823]: execplans/issue-823-investigate-import-time-cost-growth-between-beta2-and-beta3.md
[facade-import-cost]: #package-root-import-cost-and-lazy-re-exports
[issue-823]: https://github.com/leynos/cuprum/issues/823
[event-parity-design]: cuprum-design.md#813-structured-execution-events-observe-hooks
