# Architectural decision record (ADR) 038: Containment and workload lifetime boundaries

Renumbered from 0037 on 2026-12-16 (duplicate number)

## Status

Proposed for [#810] in v0.3.0. Keep containment with the caller and use the
held launch proposed in [#805]. This design adds no runtime support or
dependency and changes neither v0.2.0-beta3 nor v0.2.0 final under [#763].

## Date

2026-12-16.

## Context and problem statement

A compiler can exit while its workers still consume capacity. Even killing
every process in its scope can leave a cache server compiling on its behalf.
Which component has enough evidence to admit the next compiler?

Today Cuprum owns the direct child by default. On POSIX, [#438] also offers
`OWN_GROUP` under [ADR-021](adr-0021-process-group-ownership.md). Neither
choice gives a caller time to place a child before its first target
instruction. A start notification followed by a stop leaves time to fork or
submit work.

Two deployments expose different gaps.

- Buildlimits [holds the launch child][launch] while its [group manager][groups]
  starts a transient systemd scope and checks actual membership. A successful
  manager request alone cannot authorize release. [Buildlimits ADR-006][cache]
  also distinguishes in-scope work from work in a separate sccache service.
- The [Shared Actions coverage watchdog][coverage] needs to stop and reap
  orphaned workers on timeout even after they start new sessions. Its Linux
  supervisor must be in the ancestry before the command starts. Attaching a
  process to a resource group cannot confer the right to wait for it.

## Options considered

| Approach                                                  | Benefit                                                                        | Cost or counterexample                                                                                               |
| --------------------------------------------------------- | ------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------- |
| Caller composes [#805] with its own supervisor            | The admission owner can refuse release and keep watching after Cuprum returns. | Each caller must handle partial placement and recovery.                                                              |
| Optional strategy to attach, verify, stop and await empty | Could centralize repeated ordering and rollback for equivalent backends.       | A subreaper cannot be installed by attaching to a child. A scope strategy cannot decide when a remote cache is idle. |
| Place from an execution observer                          | Reuses existing telemetry.                                                     | The target may already have escaped. A dropped event would change enforcement.                                       |

_Table 1: Where to put placement and lifetime decisions._

## Proposed direction

Use explicit composition. The missing general primitive is an owned,
single-release pre-execution gate with stable child identity and an explicit
execution outcome. [#805] suffices for the placement handoff. Keep the ancestry
requirement in [#779]. Add no provider methods, registry, plugin discovery or
new execution phases. Reconsider a narrow strategy only if two independent
adopters demonstrate the same remaining operation, authority, failure contract
and cleanup obligation after trying the gate.

### Authority and identity

Cuprum authorizes the command against the catalogue and execution scope, binds
the executable, validates arguments and environment, owns the launch channel
and retains the sole direct-child wait. It controls that child and any
explicitly owned group. A trusted caller may request release or abort but must
never reap the child behind Cuprum's back.

The caller selects and authenticates the manager, obtains the minimum rights to
place, inspect and stop work, and owns the containment object through cleanup.
It must bind the held child to that exact object. A stable process reference
identifies one process across execution. It says nothing about membership. A
job handle or a pinned cgroup object identifies a boundary that can outlive
that process. A reused name, path or numeric process identifier (PID) proves
neither identity. Where attachment takes a PID, keep reuse impossible
throughout the operation, including delayed manager requests, or refuse that
route. Never signal a recycled identifier.

Trust the launcher and manager to enforce the gate and restrict migration and
new entrants. If another principal can move the child between verification and
release, refuse any guarantee that needs continuous membership. Restrict access
to control descriptors and manager handles. Containment alone provides no
security sandbox, filesystem isolation, credential restriction or network
policy. A sandbox launcher needs its own trusted setup and evidence.

### Launch and failure transitions

1. **Requested to held.** Check platform, launcher and manager capabilities
   before spawning where possible. Reject unavailable support, missing
   permission or invalid configuration explicitly. Never retry with weaker
   ownership. Only trusted launch code may run while held. Reserve private
   channels against [#806] descriptor collisions and order remapping before any
   [#807] limit that would prevent it. Child setup failures must prevent target
   execution. Neither proposal admits arbitrary child callbacks.
2. **Held to verified.** The caller records the intended boundary, requests
   placement and reads membership back for the same live child and boundary.
   Use one monotonic admission deadline across setup, attachment, verification
   and release. A mismatch, early death, refusal, cancellation, abandonment,
   timeout or channel loss before release closes the gate without executing the
   target. Cuprum aborts and retains the wait until safe to reap. The caller
   cancels or reconciles outstanding requests and inspects even partially
   created scopes. A request may succeed after its deadline.
3. **Verified to released.** Cuprum serializes release against abort. Exactly
   one can win. Only explicit authorization opens the gate. If release wins,
   Cuprum retains ownership until the running handle takes over, including when
   cancellation interrupts delivery. Distinguish release, confirmed execution,
   setup or execution failure and unknown outcome. End of file alone can mean
   launcher death. On uncertainty assume work may have run, stop it and
   reconcile without replaying the launch.
4. **Running to cleanup.** On cancellation, timeout or lost membership,
   request Cuprum teardown and have the caller stop the whole boundary under
   its own authority. Coordinate both even if one fails. On normal exit the
   caller still checks survivors and applies its wait or stop policy. Bound
   escalation and verification with a separate cleanup allowance. Expiry means
   incomplete cleanup. Retain the original error or cancellation and report
   cleanup failures alongside it. Transfer unresolved work to the caller's
   recovery owner before relinquishing control.

### Platform capabilities and limits

| Mechanism                                    | Placement and control                                                                                                              | Evidence and limits                                                                                                                    |
| -------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------- |
| POSIX process group                          | Cuprum creates a session at spawn and signals its group.                                                                           | Bounded group checks retain ADR-021's group identifier reuse limits. Descendants can change groups or sessions.                        |
| Linux [cgroup v2][cgroup]                    | A delegated owner places the held child and verifies membership. It may use `cgroup.kill` where supported.                         | Read recursive `populated` in `cgroup.events`. Zero covers live members in that subtree. Migration can remove work.                    |
| [systemd scope][scope]                       | The caller asks the manager to group existing processes, checks the resulting control group and requests stop through the manager. | Verify emptiness of that scope's subtree independently of the leader and stop acknowledgement. A missing unit alone is inconclusive.   |
| Linux [subreaper][subreaper] proposal [#779] | A dedicated ancestor adopts eligible orphans and can wait for them across session changes.                                         | Adoption depends on parent death and the nearest living subreaper. It provides no membership fence or resource ledger.                 |
| Windows [Job Object][job]                    | A native launcher could create suspended, assign and verify before resuming. The job owner can terminate the job.                  | Query active processes on the retained job handle. Check nesting restrictions and breakaway policy. Notifications alone can be missed. |

_Table 2: Capabilities of each mechanism. The proposed launch routes do not
imply current Cuprum platform support._

### Settlement, observations and accounting

Keep three independent facts. Child exit supplies a wait status. Cuprum's
`settled` reports the definitive command outcome after its own processing,
including failure. A caller can verify an empty boundary before stream draining
finishes or long after settlement if a worker survives. None of these facts
certifies completion outside that boundary.

The caller records a workload identifier, boundary instance, placement outcome,
observation time, resource counters with units and source, and cleanup result.
Keep sensitive paths and arguments out of telemetry. Treat missing samples as
unknown. Use existing handle operations for control and
[ADR-019](adr-0019-control-observation-channel.md) for control observations.
Log and isolate observer failures. They cannot veto a stop, grant release or
replace a refusal. Keep the twelve `ExecPhase` values closed. No callback
delivery is required for accounting.

For example, Buildlimits can maintain the following ledger independently of
every Cuprum event.

1. Reserve capacity and record the workload, backend and intended scope
   before placement. Keep the reservation through ambiguous failures.
2. Close admission to the instance, reconcile pending moves and query the
   authoritative manager or kernel again after each wake-up. Record empty only
   for the same instance with no further entrants possible. If work escaped,
   the instance was replaced or inspection failed, retain the charge until
   independent reconciliation accounts for that work.
3. For direct work or a verified in-scope kache configuration, verified
   emptiness discharges the scope obligation. For detached sccache work, a
   conservative policy holds the token in `SERVER_DRAIN` until the service
   stops and its control group is verified empty. A scheduler would likewise
   require its own terminal work receipt.
4. Persist the evidence and return capacity exactly once per reservation
   only after all obligations clear. On restart reconcile outstanding records
   before admitting replacements. Buildlimits retains guildmaster, systemd
   policy, admission, cache accounting and crash recovery.

The [ADR-006 addendum][addendum] describes a less restrictive policy. It
estimates surplus capacity from visible compiler trees. An accepted request may
have no visible compiler yet, and an idle group can receive credit for another
group’s compiler. Either can lead to premature release. This estimate cannot
prove drain. Stopped-and-empty evidence still governs start-up and recovery
accounting. The pinned [Buildlimits ADR-012][attribution] marks this refinement
as proposed and implemented on an issue branch. Verify the deployed policy
before relying on attributed release. Neither policy derives capacity from
`settled`.

## Consequences and follow-ups

Callers retain more orchestration, but can change cache or scheduler policy
without changing Cuprum. No experiment here could establish that a future
launcher honours the gate. Require evidence in the owning work items.

- [#805] must demonstrate real Linux placement and verification before any
  target side effect, no execution on refusal or pre-release channel loss, and
  exactly one reap across release, cancellation and failed execution. Test
  unsupported routes and stale identity rejection without requiring systemd for
  ordinary Cuprum use.
- [#779] must exercise an independently sessioned orphan on timeout and
  cancellation, preserve unrelated children's wait statuses and report
  incomplete cleanup at the deadline.
- [#806] and [#807] should test control-channel collisions, descriptor
  exhaustion and denied attributes with no target side effects or parent
  mutation. Buildlimits integration should separately demonstrate that an empty
  compiler scope with outstanding server work retains its token, including
  across recovery.

### Evidence for the gate

For [#805], exhaustively test the finite launch states above with a caller that
requests placement. Assume the manager reports membership truthfully and
prevents unauthorized moves. Check that the caller authorizes release only
after verifying the same child and boundary, and that the launcher cannot
execute the target without release. Include a negative control where the
manager acknowledges placement but reports the wrong boundary.

Use property tests (Hypothesis for Python or proptest for Rust) to vary the
order of release, cancellation, timeout, child death and channel loss. Compare
the implementation with the model. For each held child, exactly one of release
and abort must win and exactly one owner must reap it. Exercise the manager
assumptions separately with real placement and denied migration tests. These
are future acceptance criteria. This record establishes no implementation
guarantee or proof.

## Outstanding decisions

Before acceptance, confirm that [#805] owns the identity guarantee through a
delayed attachment and that unsupported attachment paths can be refused. The
launcher mechanism and supported platform combinations belong there.

[#438]: https://github.com/leynos/cuprum/issues/438
[#763]: https://github.com/leynos/cuprum/issues/763
[#779]: https://github.com/leynos/cuprum/issues/779
[#805]: https://github.com/leynos/cuprum/issues/805
[#806]: https://github.com/leynos/cuprum/issues/806
[#807]: https://github.com/leynos/cuprum/issues/807
[#810]: https://github.com/leynos/cuprum/issues/810
[launch]: https://github.com/leynos/buildlimits/blob/29173fba5a56671790807beb1b1a4f426e25e3d0/buildlimits/launch.py
[groups]: https://github.com/leynos/buildlimits/blob/29173fba5a56671790807beb1b1a4f426e25e3d0/buildlimits/groups.py
[cache]: https://github.com/leynos/buildlimits/blob/29173fba5a56671790807beb1b1a4f426e25e3d0/docs/adrs/adr-0006-kache-cache-backend.md
[addendum]: https://github.com/leynos/buildlimits/blob/29173fba5a56671790807beb1b1a4f426e25e3d0/docs/adrs/adr-0006-kache-cache-backend.md#L766-L776
[attribution]: https://github.com/leynos/buildlimits/blob/29173fba5a56671790807beb1b1a4f426e25e3d0/docs/adrs/adr-0012-attributed-server-drain-release.md
[coverage]: https://github.com/leynos/shared-actions/blob/a9e83dc3b9692e13912aeef001968007f99d232f/.github/actions/generate-coverage/scripts/_coverage_command.py
[cgroup]: https://docs.kernel.org/admin-guide/cgroup-v2.html
[scope]: https://www.freedesktop.org/software/systemd/man/latest/systemd.scope.html
[subreaper]: https://man7.org/linux/man-pages/man2/pr_set_child_subreaper.2const.html
[job]: https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects
