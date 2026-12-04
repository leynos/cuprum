# Cuprum – terms of reference

- **Status:** Draft v0.1; pending maintainer review.
- **Date:** 3 December 2026.
- **Audience:** Cuprum maintainers, Python automation authors, adopting-project
  maintainers, and reviewers of command-execution policy.
- **Purpose:** Establish the problem, users, outcomes, and scope against which
  existing and proposed work can be assessed.
- **Companion documents:** [Design](cuprum-design.md),
  [users' guide](users-guide.md), [roadmap](roadmap.md), [migration guide](v0-2-0-migration-guide.md),
  and [decision index](contents.md#design-and-decisions).

This document reconstructs the product brief after implementation has begun. It
follows the terms-of-reference structure and problem-space contract in
`leynos/df12-documentation-skills`.[^1] It records existing intent and
evidence; it does not approve new implementation, certify a release, or replace
accepted architecture decision records (ADRs).

**Evidence labels:** `[KNOWN]` identifies a sourced statement within the
source's stated scope. `[ASSUMED]` identifies an inference awaiting validation.
`[OPEN]` identifies an unresolved decision or measurement. Approval and
delivery state remain separate: a known proposal is still a proposal. Goals and
success measures below form a proposed consolidation for review.

## 1. Background and motivation

Cuprum exists to make local command automation explicit and inspectable while
preserving live output. The starting problem was concrete: an engineer wanted
to echo a command's stdout and stderr while retaining the output for analysis,
then added line iteration, typed command construction, asynchronous execution,
and pre- and post-execution validation. Subsequent direction in the supplied
discussion prioritized ordinary type checking, explicit builders, contextual
policy, detachable hooks, and a small local library.[^2]

The recurring job is Python utility code that replaces shell scripts or
repeated subprocess glue. The product page identifies deployment helpers,
continuous integration (CI) glue, and maintenance scripts as its applications.
Its approved-program catalogue and structured results express the same
intent.[^3] The rationale is the combination of these behaviours under one
reviewable contract. Tee output alone is not the gap.

The immediate reason to document that contract is the product's development
beyond the initial sketch. Current repository documentation covers scoped
authorization, pipelines, environment policies, output retention and delivery,
process ownership, and optional native acceleration.[^4] A durable brief should
explain which user outcomes justify that work and where expansion stops.

### 1.1 Evidence and delivery baseline

The evidence baseline is 3 December 2026. Repository statements refer to Cuprum
commit `9aad78c9460d78dbf0004838ffd1fede271b39e2`; linked companion documents
remain the living references. The latest published GitHub release inspected was
`v0.2.0-beta2`, published on 18 October 2026.[^5]

| Source                                            | What it establishes                                              | Limit                                                                                          |
| ------------------------------------------------- | ---------------------------------------------------------------- | ---------------------------------------------------------------------------------------------- |
| Supplied conversation                             | The user's problem, priorities, and explicit scope corrections   | Exploratory assistant sketches do not establish valid APIs or accepted requirements.           |
| Product page                                      | Public purpose and examples identified with beta2                | Its example verification date is 19 October 2026; it does not certify later changes on `main`. |
| Current source, guides, and accepted ADRs         | Implemented behaviour, documented limits, and recorded decisions | Implementation does not prove adoption outcomes or publication in beta2.                       |
| Roadmap and proposed requests for comments (RFCs) | Intended work and open design choices                            | A proposal or checkbox is not release or outcome evidence.                                     |

_Table 1: Evidence authority and limits._

## 2. Domain

The domain is local subprocess execution from Python applications. An
application selects an executable, constructs its argument vector, supplies
input and environment, consumes output, and decides what success or failure
means for its own workflow. Cuprum serves that execution boundary; the
application retains the workflow's business decisions.[^2][^4]

The distinction between construction and execution matters. A catalogue
identifies programs that builders recognize. The active execution policy
decides whether a constructed command may run in the current context. Typed
values and builders expose useful distinctions to a type checker, but they do
not prove that every permitted invocation is harmless. An interpreter, build
tool, or other approved executable can itself perform substantial work.[^4]

An argument vector avoids implicit shell parsing. It does not validate every
tool's option language or establish a sandbox. Applications still choose the
programs, arguments, environment, working directory, and permissions
appropriate to their task.

| Term              | Meaning in this brief                                                                           |
| ----------------- | ----------------------------------------------------------------------------------------------- |
| Program           | An explicitly named executable identity used when constructing a command.                       |
| Catalogue         | The declared programs available to a builder, with their project metadata.                      |
| Execution policy  | Contextual permission and configuration checked when a command executes.                        |
| Builder           | A callable that constructs a command and centralizes its argument rules.                        |
| Capture           | Output retained for later inspection, subject to the selected retention policy.                 |
| Delivery          | Output presented to a terminal or another destination while execution proceeds.                 |
| Observation       | Structured lifecycle or output information supplied to application hooks or telemetry adapters. |
| Managed execution | A run whose documented lifetime and cleanup responsibilities remain with Cuprum.                |
| Detached launch   | An explicit transfer of the launched process's subsequent lifetime to the caller.               |

_Table 2: Domain vocabulary._

`docs/context.md` does not exist at this revision. The
[users' guide](users-guide.md) provides the current operational vocabulary;
Table 2 supplies the compact problem-space glossary for this brief. Appendix A
identifies entries to promote if a dedicated context document is introduced.

## 3. Market context

Existing tools already solve substantial parts of this job. The relevant
comparison is the work an application author must assemble and maintain.

| Alternative                                    | Established capability                                                                                            | Cuprum's intended distinction                                                                                                      |
| ---------------------------------------------- | ----------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------- |
| Python `subprocess` and `asyncio.subprocess`   | Direct argument-vector execution, captured results, asynchronous process interaction, and pipe communication.[^6] | Reuse a declared-program, contextual-policy, output, and lifecycle contract instead of rebuilding it at each application boundary. |
| Plumbum                                        | Command objects, argument binding, pipelines, and `TEE` output with capture.[^7]                                  | Prioritize explicit typed construction and contextual execution policy alongside familiar command composition.                     |
| `sh`                                           | Function-like command invocation, piping, callbacks, tee, and asynchronous execution.[^8]                         | Make program approval and construction explicit, with policy that callers can inspect and scope.                                   |
| Invoke                                         | Task discovery, task parameters, pre-tasks, namespaces, and shell-command execution.[^9]                          | Supply the local execution layer while leaving task discovery and workflow scheduling to another layer.                            |
| Existing shell scripts or application wrappers | Preserve an established workflow without migration                                                                | Justify adoption through clearer execution contracts and less duplicated subprocess plumbing.                                      |

_Table 3: Prior art and the intended product gap._

`[KNOWN]` Plumbum already supports the original echo-and-capture use case, and
the standard library already supports execution without an implicit shell.
Cuprum's brief therefore does not depend on those capabilities being absent
elsewhere.

`[ASSUMED]` The combined contract reduces the effort and defects associated
with maintaining application-specific execution code. The reviewed sources do
not establish comparative developer-time savings, market size, or broad
adoption. Those claims require the outcome evidence in O1.

## 4. Users and stakeholders

The primary users are Python developers writing and maintaining local
automation. They understand command-line tools and Python, and need concise
call sites without hiding executable selection, environment changes, or failure
behaviour.[^2][^4]

Lading provides a concrete adopter example: its roadmap records a release
uploader using Cuprum and beta2 policy measurements. The production command
runner's wider migration remains open. That is bounded adoption evidence, not a
claim that all Lading execution already uses Cuprum.[^10]

| Role                                                             | Concern and design question                                                                                                                                                                        | Evidence needed                                                                                 | Decision rights                                                                   |
| ---------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------- |
| Automation author; primary user                                  | Can a deployment, release, or maintenance task execute approved commands with understandable input, output, and failure behaviour? Avoid repeated pipe-handling code and hidden command discovery. | Complete task examples and observable success, failure, and cancellation behaviour.             | Chooses application commands, builders, and execution policy.                     |
| Adopting-project maintainer; primary user                        | Can existing automation move onto one execution boundary with manageable testing and call-site changes?                                                                                            | Integration evidence from the actual consumer and selected distribution.                        | Accepts adoption in that project; does not alone approve Cuprum-wide scope.       |
| Operator or code reviewer; secondary user                        | What ran, why was it permitted, what failed, and what remains running after interruption?                                                                                                          | Inspectable declarations, structured outcomes, and documented ownership and observation limits. | Reviews the application's policy and operational use.                             |
| Cuprum maintainers and df12 Productions; maintainers and sponsor | Does proposed work serve local command execution at a sustainable complexity and maintenance cost?                                                                                                 | Traceable scope, focused design decisions, and release-specific verification.                   | Resolve this brief through review and govern Cuprum design and release decisions. |
| Remote orchestration or hostile-code containment user; non-user  | Needs distributed execution or an enforced isolation boundary.                                                                                                                                     | A product designed for that separate responsibility.                                            | Requirements do not enter Cuprum core by implication.                             |

_Table 4: Stakeholder concerns, evidence, and decision boundaries._

The table describes roles, not a newly appointed approval board. A project's
own review and release rules continue to apply. A specific owner for outcome
measurement remains open under O1.

## 5. Job to be done

**Automation author:** When a local operational task has outgrown a shell
script or scattered subprocess calls, the author wants to express what may
execute and inspect what happened, so the task can evolve without multiplying
execution-policy and stream-handling code.

**Adopting-project maintainer:** When an application has accumulated its own
command runner, relay loops, and test arrangements, the maintainer wants one
execution boundary that covers the application's required behaviours, so
callers and tests can use it consistently.

**Operator:** When a command is slow, noisy, or failing, the operator wants
progress and attributable outcomes while the application retains analysable
output, so diagnosis does not require rerunning an opaque job.

These jobs include confidence in a reviewed invocation and an explanation that
a colleague can inspect. They do not imply that every command succeeds or that
Cuprum decides the application's recovery policy.

### 5.1 Representative scenario

A release helper must invoke several approved local tools. The application owns
step ordering and the release decision. The author supplies its command
declarations and policies; an operator watches progress while application code
examines results.

On success, the helper receives the relevant outputs and exit outcomes. On
failure, it can identify the failed command or pipeline stage. On cancellation
or a configured timeout, it can determine what output remains available and
which processes Cuprum owns and cleans up. A deliberately detached helper has a
separately visible transfer of responsibility. The relevant measures are S1–S4,
rather than whether every workflow uses the same syntax.

## 6. Scope

### 6.1 Goals

| ID  | Intended outcome                                                                                                                                                                                                    | Basis                                                                                                     |
| --- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------- |
| G1  | Authors and reviewers can identify permitted programs and intentional arguments before execution; supported static checks catch expressible construction mistakes, and runtime policy rejects disallowed execution. | `[KNOWN]` User direction and the design's explicit construction and contextual-safety principles.[^2][^4] |
| G2  | Operators can see progress while applications capture or incrementally analyse the same run's output. Callers can distinguish complete output from partial, truncated, spilled, or undelivered output.              | `[KNOWN]` Original output problem and later capture and delivery contracts.[^2][^11]                      |
| G3  | Callers can understand and control a command's lifetime, including failure, cancellation, timeout, and explicit ownership transfer. Resource and platform limits remain visible.                                    | `[KNOWN]` Managed execution, process-group ownership, and detached-launch decisions.[^12]                 |
| G4  | Applications can scope validation, environment policy, and observation without relying on process-global switches. Hook failure and cleanup behaviour remain specified.                                             | `[KNOWN]` User correction, current policy documentation, and observer contracts.[^2][^4][^13]             |
| G5  | Utility-script authors and adopting applications can use a concise execution layer in asynchronous applications or synchronous scripts, with integration evidence for their actual workflows.                       | `[KNOWN]` Original audience and interface priorities; Lading supplies a concrete adoption case.[^2][^10]  |

_Table 5: Product goals and provenance._

### 6.2 Non-goals

- **A shell language.** General shell grammar, implicit globbing, automatic
  command discovery, and shell-style control flow remain outside the core.
  Python and the calling application express workflow logic.
- **Remote execution or distributed orchestration.** Cuprum does not provide
  an SSH transport, fleet manager, workflow scheduler, or durable supervisor.
  An approved local executable may itself communicate over a network; local
  execution does not imply that the child is offline.
- **Host-wide resource scheduling.** Running local commands concurrently does
  not make Cuprum a build scheduler or machine-wide admission controller.
- **Hostile-code containment.** Types and allowlists do not confine arbitrary
  Python code, establish executable provenance, or prove that an allowed
  program's arguments are harmless. Applications needing containment require a
  separate isolation boundary.
- **Complete type-level shell semantics.** Ordinary scripting must not require
  a type algebra for every pipeline shape or every executable's option grammar.
  Tool-specific builders may express narrower domain contracts.
- **Universal command-wrapper generation.** Automatic generation of typed
  adapters is separate companion work. The product site identifies Setwork as
  proposed and not installable; it is not a core capability or dependency.[^3]
- **A mandatory native runtime or new observability service.** Optional
  acceleration and adapters serve the execution contract. They do not require
  callers to adopt a compiler toolchain, telemetry backend, or hosted service
  for ordinary pure-Python use.[^4]

## 7. Success criteria

The following measures connect the goals to observable outcomes. Existing
guides and tests identify evidence to examine; this document does not report a
fresh execution of those suites or certify every published distribution.

| ID and kind                 | Measure and target                                                                                                                                                                                                                                               | Baseline and measurement conditions                                                                                                                                                | Evidence and responsibility                                                                        |
| --------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------- |
| S1; user-facing correctness | For the agreed command and pipeline cases, forbidden execution starts no child; supported invalid argument types fail the declared static contract. Covers G1.                                                                                                   | Catalogue checks and active-scope checks exist. Test allowed controls alongside denials, construction versus execution contexts, and every pipeline stage.                         | Current policy guide and typed-builder contracts; Cuprum verification.                             |
| S2; user-facing output      | For a child that flushes output and remains running, a prompt live consumer receives progress before completion; retained output and its completeness agree with the selected capture policy. Presentation loss is distinguishable from lost capture. Covers G2. | Echo, capture, line consumption, bounded delivery, and bounded or file-backed capture exist. Exercise both streams, partial lines, large output, and a failed or slow destination. | Output guide and capture/delivery contracts; Cuprum verification and adopter integration evidence. |
| S3; operational lifetime    | Failure, timeout, and cancellation produce the documented outcome and ownership disposition; explicit transfer leaves no ambiguity about the caller's responsibility. Covers G3.                                                                                 | Managed and detached paths have different contracts. Measure on each claimed platform, with the documented deadline start, cleanup allowances, and hook limits.                    | Ownership ADRs and lifecycle tests; Cuprum verification. No invented universal completion bound.   |
| S4; operational policy      | Nested or concurrent callers retain their documented policy and registration lifetimes; observation errors follow their channel's stated behaviour and preserve required cleanup. Covers G4.                                                                     | Context-local policy and multiple observation channels exist. Validate restoration, deliberate policy changes, failure propagation, and relevant async task interactions.          | Policy and observation guides; Cuprum verification.                                                |
| S5; adoption outcome        | A named adopter completes a representative workflow through the selected Cuprum distribution and can retire execution glue that Cuprum replaces. Covers G5.                                                                                                      | Lading's uploader and beta2 probes provide partial evidence; wider runner migration remains open. Record exact version, platform, workflow, and remaining local code.              | Adopter-owned integration evidence; accountable measurement owner to be agreed in O1.              |
| S6; strategic value         | Establish whether adoption reduces duplicated execution code and maintenance effort without unacceptable call-site complexity. Covers G1–G5.                                                                                                                     | `[OPEN]` No comparative effort baseline or numerical target is established. Use a before/after assessment of a real adopter; agree the success threshold before claiming savings.  | Maintainer and adopter review under O1; no market-share or revenue claim.                          |

_Table 6: Success measures, evidence limits, and responsibility._

Passing a unit test, merging a change, releasing a wheel, and validating an
adopter outcome are different observations. Performance claims must name the
workload, platform, backend, and measurement conditions; this brief introduces
no universal speed-up or memory ceiling.

## 8. Constraints and assumptions

### 8.1 Hard constraints

- **C1 – local library boundary.** Cuprum executes commands on the caller's
  host. It does not acquire orchestration or machine-resource policy by
  handling that host's subprocesses.[^2][^4]
- **C2 – explicit construction and authorization.** Preserve inspectable
  program declarations and argument construction. Keep catalogue membership
  distinct from permission at execution. A deliberate policy change must be
  visible; implicit executable imports and discovery do not define the safe
  interface.[^2][^4]
- **C3 – established platform and distribution.** The existing project targets
  Python 3.12+, provides a pure-Python package without third-party runtime
  dependencies, and uses the [ISC licence](../LICENSE). Native acceleration
  remains optional, with Python behaviour as its reference.[^4]
- **C4 – scoped application policy.** Application execution policy and hook
  lifetimes belong to logical contexts. They must not silently become global
  settings shared by unrelated callers.[^2][^4]
- **C5 – truthful capability boundaries.** Cross-platform availability does not
  imply identical process-control facilities. The current process-group and
  detached-launch contracts require POSIX facilities and explicitly refuse
  unsupported platforms.[^12]
- **C6 – no inferred source compatibility machinery.** This brief introduces
  no compatibility requirement for pre-1.0, private, test-only, or unreleased
  source APIs. Update interfaces and their callers together where needed.
  Adopter outcome validation does not itself require aliases, wrappers, or
  deprecated interfaces.[^1]

### 8.2 Assumptions

| ID  | Assumption                                                                                                                       | Consequence if false                                                                            | Verification and expiry trigger                                                                                                    |
| --- | -------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------- |
| A1  | `[ASSUMED]` Application maintainers control and review program declarations, policy changes, and privileged argument choices.    | An allowlist assembled from untrusted input would not provide the intended review boundary.     | Review real call sites; revisit when an adopter introduces user-selected executable identities or delegated policy administration. |
| A2  | `[ASSUMED]` The ceremony of declarations and builders costs less than maintaining repeated subprocess glue for the target users. | Authors retain parallel execution paths or bypass the intended interface.                       | Evaluate a representative migration under S5–S6; revisit when an adopter cannot complete it with the public contract.              |
| A3  | `[ASSUMED]` Callers can select output policies and bound application callbacks to match their workloads.                         | Unbounded capture or non-settling callbacks can defeat the application's resource expectations. | Exercise noisy commands and slow observers; revisit when a caller needs a stronger default or end-to-end guarantee under O2.       |

_Table 7: Material assumptions and their failure consequences._

Current limits must remain visible while evaluating A3. Full capture remains
the default; bounded retention and delivery are selected policies. Managed-run
timeouts include specified post-exit work and cleanup allowances, but pipeline
timing begins after stage spawn. The final awaitable observe-hook drain runs
outside the configured timeout and can delay completion indefinitely. Observer
exceptions also have channel-specific propagation rules. A timeout therefore
does not establish a blanket bound on every resource or callback.[^11][^13]

### 8.3 Dependencies

Product dependencies are the facilities needed to execute local commands.
Development tools, consumer projects, and optional companions do not become
runtime dependencies merely because repository work mentions them.

| Required capability                             | Provider and consumer                                         | Availability or unblock condition                                                                        | What it gates                                                                   |
| ----------------------------------------------- | ------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------- |
| Python process and asynchronous I/O facilities  | Supported Python runtime and host operating system → Cuprum   | Python 3.12+ and the documented facilities for the selected execution mode                               | Running Cuprum on that platform.                                                |
| The intended executable and its domain contract | Application deployment environment → the calling application  | Program is installed or bound, permitted, and invoked with arguments valid for the required tool version | That application's command; Cuprum does not install or certify arbitrary tools. |
| Evidence for a consumer's required workflow     | Adopting project → its own adoption decision and S5           | Test the selected Cuprum distribution against the named workflow, including failure and output behaviour | That consumer's adoption claim, not an automatic Cuprum release veto.           |
| A qualified optional native distribution        | Cuprum's native build and release work → callers selecting it | Availability and behavioural evidence for the claimed wheel, interpreter, and platform                   | That acceleration path; pure-Python use remains independent.                    |

_Table 8: Scoped dependency and qualification conditions._

No numerical operating budget, delivery deadline, or market target is
established by this brief. Repository validation and release procedures retain
their own constraints; they do not enlarge the library's product remit.

## 9. Open questions

The resolver column identifies the role needed to close a question. It does not
assign work to a named person or create a new milestone.

| ID  | Question and consequence                                                                                                                                                                    | Resolution evidence                                                                                                                 | Resolver and scope                                                                                                          |
| --- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------- |
| O1  | Which representative adopter workflows and maintenance-cost measures should establish S5–S6, and who owns those measurements? Without them, adoption and effort claims remain unquantified. | Agree the workflow, baseline, target, supported environment, and measurement owner before a comparative claim.                      | Maintainers with adopting engineers; gates outcome validation, not existing execution work.                                 |
| O2  | Do target callers need a stronger end-to-end completion guarantee when application observers are slow or never settle? Current hook settlement is not wholly deadline-bounded.              | Establish a concrete caller requirement and assess it against current semantics; accept any changed contract through design review. | Maintainers and affected adopters; gates stronger promises, not accurate documentation of current limits.                   |
| O3  | Which proposed test-interception and argument-composition improvements justify inclusion in the core? Both RFC-0001 and RFC-0002 remain proposed.[^14]                                      | Review the demonstrated caller burden, settle each RFC's open choices, and record its disposition.                                  | Maintainers and RFC reviewers; gates those proposals only.                                                                  |
| O4  | Which distribution, platform, and workflow evidence will support the next release's claims? `main`, beta2, and individual adopter probes cover different states.                            | Select the candidate and record its applicable qualification evidence and unresolved limitations.                                   | Release maintainers with relevant adopters; gates claims about that release, without creating a new release checklist here. |

_Table 9: Open questions and the work each gates._

## Appendix A. Handoff and change control

**Readiness:** This draft supplies a problem-space basis for review of the
existing design and future proposals. It is ready for maintainer review, with
bounded discovery for O1–O3. It does not supersede accepted decisions or
authorize implementation. O4 belongs to release qualification, not a decision
to reopen the whole product design.

| Brief items            | Existing downstream material                                                                                                  | Required use                                                                                                         |
| ---------------------- | ----------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------- |
| G1, G4, C2, C4, S1, S4 | `docs/cuprum-design.md`, `docs/users-guide.md`, and ADR-020 on typed builder arguments                                        | Assess construction, policy, and observation changes against the stated user outcomes and actual enforcement limits. |
| G2, G3, C5, S2, S3     | Capture and lifecycle sections of `docs/cuprum-design.md`; ADR-021, ADR-025, ADR-026, and ADR-028                             | Preserve explicit retention, delivery, ownership, and platform boundaries when changing behaviour.                   |
| G5, S5, S6, A2, O1     | `docs/roadmap.md` and adopter-owned integration records                                                                       | Supply outcome evidence without inventing an upstream dependency or compatibility freeze.                            |
| O2, O3                 | Observation contract, `docs/rfcs/rfc-0001-execution-interception.md`, and `docs/rfcs/rfc-0002-command-composition-helpers.md` | Keep a proposed improvement separate from current behaviour and accepted scope.                                      |

_Table 10: Handoff to existing design and planning artefacts._

If a later implementation falsifies A1–A3, record the evidence against that ID
and seek a reviewed change to the affected goal, constraint, or success
measure. Then reconcile the design, roadmap, and relevant execution plan.
Preserve IDs across editorial revisions; do not silently redefine an outcome to
fit the implementation.

**Glossary handoff:** Catalogue, execution policy, capture, delivery,
observation, managed execution, and detached launch are candidates for a future
`docs/context.md`. Keep their meanings aligned with the users' guide.

**ADR candidates:** A stronger observer completion contract under O2, or an
accepted execution-interception boundary under O3, may warrant a new ADR.
Existing accepted ownership and output decisions already have ADRs; this brief
does not duplicate or amend them.

## Appendix B. References

Sources were inspected on 3 December 2026. Repository revision links identify
the evidence used for this draft; companion-document links above point to the
living documents. The supplied conversation is evidence of user intent and may
require the original account to access.

[^1]: `leynos/df12-documentation-skills`, revision
    `2aa55237cdb7c81b1056a15dffff36260d9a28bd`:
    [terms-of-reference skill][tor-guidance] and
    [problem-space contract][problem-contract].

[^2]: Maintainer-supplied conversation, _Plumbum command execution challenge_,
    metadata dated 30 November 2025:
    [original conversation][origin-conversation]. The later user corrections
    in the attachment establish explicit builders, contextual policy,
    detachable registrations, and the preference for ordinary type checking.

[^3]: [Cuprum product page][product-page], inspected 3 December 2026.
    Its example names beta2 and a verification date of 19 October 2026; it
    labels Setwork as proposed, design-only companion work.

[^4]: Cuprum evidence revision
    [9aad78c9460d78dbf0004838ffd1fede271b39e2][cuprum-baseline], especially
    `README.md`, `pyproject.toml`, `docs/cuprum-design.md`, and
    `docs/users-guide.md`.

[^5]: [Cuprum v0.2.0-beta2 release][beta2-release], published 18 October 2026.
    Later material in the repository's unreleased changelog is not evidence of
    inclusion in that release.

[^6]: Python documentation:
    [`subprocess`][python-subprocess] and
    [asynchronous subprocesses][python-asyncio].

[^7]: Plumbum documentation:
    [local commands, pipelines, and `TEE`][plumbum-commands].

[^8]: `sh` documentation:
    [command invocation][sh-introduction],
    [asynchronous execution][sh-async], and
    [special arguments including `_tee`][sh-options].

[^9]: [Invoke documentation][invoke-docs], including task functions,
    parameters, pre-tasks, namespaces, and shell-command execution.

[^10]: Lading [command-execution modernization roadmap][lading-roadmap] at
    revision `3255c456e68e0a6f9254d93180c3eb8c60f6fa03`, section 5. It explicitly
    distinguishes uploader adoption and beta2 probes from the incomplete
    production-runner migration and broader qualification.

[^11]: [Bounded capture](users-guide.md#bounded-capture),
    [ADR-025: Bounded output delivery][adr-025], and
    [ADR-026: Complete-text captured results][adr-026], at the Cuprum evidence
    revision. Retention and presentation have separate policies and limits.

[^12]: [ADR-021: Process-group ownership][adr-021] and
    [ADR-028: Detached launch][adr-028], at the Cuprum evidence revision.

[^13]: [Observe-hook failure semantics][observe-failures],
    [awaitable observe-hook limits][observe-limits], and
    [configured timeout coverage][timeout-coverage], at the Cuprum evidence
    revision.

[^14]: [RFC-0001: Execution interception][rfc-0001] and
    [RFC-0002: Reusable command composition helpers][rfc-0002], both with
    status Proposed at the Cuprum evidence revision.

[tor-guidance]: https://github.com/leynos/df12-documentation-skills/blob/2aa55237cdb7c81b1056a15dffff36260d9a28bd/skills/terms-of-reference-doc/SKILL.md
[problem-contract]: https://github.com/leynos/df12-documentation-skills/blob/2aa55237cdb7c81b1056a15dffff36260d9a28bd/skills/terms-of-reference-doc/references/problem-contract.md
[origin-conversation]: https://chatgpt.com/c/692c44fb-1064-8331-a21a-1b48ebac43b2
[product-page]: https://df12.studio/cuprum/
[cuprum-baseline]: https://github.com/leynos/cuprum/tree/9aad78c9460d78dbf0004838ffd1fede271b39e2
[beta2-release]: https://github.com/leynos/cuprum/releases/tag/v0.2.0-beta2
[python-subprocess]: https://docs.python.org/3/library/subprocess.html
[python-asyncio]: https://docs.python.org/3/library/asyncio-subprocess.html
[plumbum-commands]: https://plumbum.readthedocs.io/en/latest/local_commands.html
[sh-introduction]: https://sh.readthedocs.io/en/latest/
[sh-async]: https://sh.readthedocs.io/en/latest/sections/asynchronous_execution.html
[sh-options]: https://sh.readthedocs.io/en/latest/sections/special_arguments.html
[invoke-docs]: https://docs.pyinvoke.org/en/stable/
[lading-roadmap]: https://github.com/leynos/lading/blob/3255c456e68e0a6f9254d93180c3eb8c60f6fa03/docs/roadmap.md#5-command-execution-modernization
[adr-021]: adrs/adr-0021-process-group-ownership.md
[adr-025]: adrs/adr-0025-bounded-output-delivery.md
[adr-026]: adrs/adr-0026-narrowed-results-only-for-complete-text-capture.md
[adr-028]: adrs/adr-0028-detached-command-launch.md
[observe-failures]: users-guide.md#when-an-observe-hook-raises
[observe-limits]: v0-2-0-migration-guide.md#awaitable-observe-hooks-are-bounded
[timeout-coverage]: v0-2-0-migration-guide.md#configured-timeouts-include-post-exit-work
[rfc-0001]: rfcs/rfc-0001-execution-interception.md
[rfc-0002]: rfcs/rfc-0002-command-composition-helpers.md
