# Architectural decision record (ADR) 036: Session leadership is inseparable from process-group ownership

## Status

Accepted on 2026-12-16. This record amends
[ADR-021](adr-0021-process-group-ownership.md): `ProcessGroupPolicy.OWN_GROUP`
is documented as changing the child's session as well as its process group, and
the users' guide states the trade-off as a capability choice rather than as an
implementation detail.

## Date

2026-12-16.

## Context and problem statement

ADR-021 introduced `ProcessGroupPolicy` with `INHERIT` (the default) and
`OWN_GROUP`, and recorded that `OWN_GROUP` spawns the child with
`start_new_session=True` so teardown can signal the group the child leads. Its
decision outcome describes that as a teardown mechanism, and its addenda refine
settlement, reporting, and the deadline. None of them says what a *new session*
means for the child while it runs.

A downstream adopting Cuprum 0.2.0-beta3 in CmdMox
([leynos/cmd-mox#526](https://github.com/leynos/cmd-mox/pull/526)) found that
gap the expensive way. CmdMox runs one real child per invocation in a
short-lived shim and needs two things at once: descendant reclamation when a
run is torn down, and the caller's session preserved so the child behaves as it
would under `subprocess.run`. `OWN_GROUP` delivered the first and silently
changed the second. The issue is
[leynos/cuprum#829](https://github.com/leynos/cuprum/issues/829).

The behaviour is a property of POSIX sessions rather than of the
implementation, and it is observable from the moment the child starts:

- A session leader inherits no controlling terminal, so `/dev/tty` and
  job-control operations are unavailable until the child acquires one.
- Terminal `SIGINT` goes to the foreground process group of the terminal's
  session, and a hang-up sends `SIGHUP` to the session leader (whose
  termination then signals the foreground group). A child in a different
  session receives neither.
- Prompts are *not* thereby impossible. `setsid` removes the
  controlling-terminal relationship, not the descriptors a child was given, so
  a child whose standard streams are explicitly inherited can still prompt.

The question this record answers is whether Cuprum should offer descendant
reclamation *without* that detachment, or state the coupling as a decision.

## Decision drivers

- A capability should not silently change observable execution. `OWN_GROUP`
  was presented as a teardown setting, and it is not one.
- The default must stay unchanged: `INHERIT` keeps every existing caller's
  session, group, and terminal.
- The guarantee must be stated precisely enough to test and to contradict.
  "Cannot use a terminal" is false for an inherited descriptor and true for
  `/dev/tty` before acquisition.
- A caller must be able to decide deliberately, which means both costs and
  benefits are named in the public documentation.

## Options considered

### Option A: add a policy that owns the group without a new session

Spawn with `setpgid(0, 0)` rather than `start_new_session=True`. The child
leads a new process group and stays in the caller's session, so it keeps the
controlling terminal while teardown can still signal the group.

It preserves the controlling-terminal *relationship*, which is not the same as
preserving foreground behaviour. If the caller is in the terminal's foreground
group, the child's new group is a background group, and a terminal read from it
can stop the child with `SIGTTIN` unless the caller arranges otherwise. The
option is therefore closer to what a launcher needs than `start_new_session`,
but it is not a drop-in for `subprocess.run`'s terminal behaviour either.

Even so, it gives a launcher both capabilities and is the strongest option on
behaviour. It is also a new spawn primitive with its own failure modes. The
direct child is a process-group leader and cannot itself call `setsid()` while
it remains one, so any detachment is a descendant's doing — a non-leader
descendant can call `setsid()` and leave, and the policy would then have to say
what its group signal reaches. A group created without the session boundary
also makes the reuse windows harder to analyse than they are for a session
leader, and the terminal-signal path an owned group inherits would need its own
analysis. It is a capability with its own decision record, not a documentation
change.

### Option B: document the coupling and leave the capability out

State in the users' guide, the design, the API docstring, and an ADR amendment
that `OWN_GROUP` implies a new session, tabulate what that changes, and tell a
launcher with both requirements that the reclamation must come from a
supervisor, a control group, or a container.

This is honest and testable, and it matches what the code does. It does not
give CmdMox the combination it wanted.

### Option C: document the coupling and track the capability separately

Option B, plus a recorded follow-up for the policy Option A describes. The
documentation ships now; the capability is a later decision with its own record.

## Decision outcome

Option C, for this release.

The users' guide gains a "Choose between descendant reclamation and the
terminal" subsection that states the coupling, tabulates the observable
differences between `INHERIT` and `OWN_GROUP`, separates the two terminal
signals from each other, and explains that the restriction is about the initial
state rather than a permanent one. The `ProcessGroupPolicy` docstring and the
`ExecutionContext` field descriptions state the same contract for a developer
reading the API. The design document and ADR-021's addendum carry it for
maintainers, and the migration guide lists it as a default that differs from
`subprocess`. A documentation-contract test pins each clause, so a later
rewrite cannot quietly drop it.

The capability itself — owning a group without a new session — is deliberately
not added here. It would be `Option A`, and it needs its own ADR because it
changes process topology rather than documenting it.

## Goals and non-goals

### Goals

- State that `OWN_GROUP` implies `start_new_session=True` and what follows.
- Give a launcher both honest options and name the outside-Cuprum alternative.
- Prove the observable difference with an executed example.
- Keep the wording defensible against the kernel's actual behaviour.

### Non-goals

- Adding a policy that owns a group without a new session. That is `Option A`.
- Changing `INHERIT`, or the default on any platform.
- Claiming containment for a descendant that leaves the group.

## Consequences

### Positive

- A downstream can decide deliberately instead of discovering the session
  change in production.
- The limitation is recorded as a limit of this release rather than as an
  accident of the implementation.

### Negative

- A caller with both requirements must obtain reclamation outside Cuprum.
- The coupling is one more contract to keep true if the spawn flag changes.

## References

- [ADR-021](adr-0021-process-group-ownership.md), which this record amends.
- [Issue #829](https://github.com/leynos/cuprum/issues/829).
- `docs/postmortems/cuprum-v0-2-0-beta3-adoption.md` in `leynos/cmd-mox`.
