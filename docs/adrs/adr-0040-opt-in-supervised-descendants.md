# Architectural decision record (ADR) 040: Opt-in supervised descendants

Renumbered from 0033 on 2026-12-12 (duplicate number), from 0034 on 2026-12-15
when `main` took that number for the standalone-stdin policy, from 0035 the
same day when `main` took that number for the worktree-environment policy, from
0036 on 2026-12-16 when `main` took it for the session-leadership decision, and
from 0037 the same day when `main` took it for the byte-handle teardown bound,
from 0038 on 2026-12-17 when `main` took it for the containment and workload
lifetime boundaries decision, and from 0039 on 2026-12-19 when `main` took it
for the structured idle-observation decision.

## Status

Accepted on 2026-12-07. Cuprum adds `ProcessGroupPolicy.SUPERVISE_DESCENDANTS`:
a Linux-only policy that gives a collected `run()` a dedicated child-subreaper
supervisor, which makes bounded attempts to stop and reap the command's
descendant subtree on timeout, cancellation, and ordinary exit; a descendant
can still survive the cleanup allowance or be reparented outside the supervisor
and escape detection. `INHERIT`, `OWN_GROUP`, and detached launch are unchanged.

## Date

2026-12-07.

## Context and problem statement

`ProcessGroupPolicy.OWN_GROUP` (ADR-021) gives a run bounded termination and
reaping of the process group its child leads. Its documented limit is
structural: a descendant that calls `setsid()` or `setpgid()` leaves the group
and is outside the guarantee. A worker that starts its own POSIX session can
therefore outlive the group leader, hold an inherited pipe open, and continue
doing the work a timeout was meant to stop.

The concrete adopter is Shared Actions' caller-supplied coverage command. Its
Linux watchdog already uses child subreaping so orphaned workers that have
started their own sessions can be stopped and reaped on timeout. Cuprum covers
the command's argv, deadline, and inherited stdio; swapping only to `OWN_GROUP`
would lose the descendant cleanup the adopter relies on.

A subreaper is the only non-privileged mechanism that adopts a descendant after
it has left the group. It must be an ancestor of the command, so it cannot be a
monitor running beside the run. Making Cuprum's host process a subreaper is a
process-wide change that would affect every concurrent run and every unrelated
child of the host. The question is therefore where a per-run ancestor can be
placed without changing what `run()` returns or how its stdio works.

## Decision drivers

- One opt-in line at the existing `ExecutionContext` boundary.
- A dedicated per-run supervisor, never a change to the host's process-wide
  subreaper state.
- Cleanup on timeout and cancellation, and an explicit decision for ordinary
  exit.
- Signals delivered only to processes whose identity is established, never to a
  recycled identifier.
- The command's own pid, exit status, resource usage, output, timeout, and
  cancellation contracts preserved.
- A clear failure before the command exists when the platform or setup cannot
  provide the guarantee.
- No claim of portable containment or sandboxing.

## Options considered

### Option A: make the host process a subreaper

Set `PR_SET_CHILD_SUBREAPER` in the library process. Rejected. The attribute is
per-process, so it changes the host's behaviour for every run and for children
the host starts outside Cuprum. Concurrent runs would compete over adopted
orphans, and unsetting it after one run would revoke another's supervision.

### Option B: a control group, container, or Job Object

Contain the command with a kernel control group or a container runtime.
Rejected for this policy. Control groups need privileges or delegated hierarchy
the library cannot assume, are platform-specific, and would turn a command
runner into an orchestration product. A caller that needs that guarantee should
choose it deliberately, not have it implied by a command-run option.

### Option C: a dedicated per-run supervisor with direct-child-only signalling

The host starts a small supervisor as its direct child; the supervisor becomes
a child subreaper and starts the command. The supervisor reaps its children with
`wait4`, adopting orphans as their parents exit. Cleanup signals only the
supervisor's live direct children, never a process group.

Chosen. It confines the subreaper attribute to one short-lived process, keeps
the host's direct child a process it can reap with the existing owner, and
makes the identity argument exact: a pid cannot be recycled while its process
is waitable, and the supervisor is the only reaper of its children. Killing a
child makes its children the supervisor's children, so the next child-list read
reaches a worker that started its own session one level after the parent that
orphaned it. No process-group name is ever signalled, so the group-name reuse
window ADR-021 records does not apply.

## Decision outcome

`ProcessGroupPolicy.SUPERVISE_DESCENDANTS` is a Linux-only member of the
existing policy enum. It applies to `run()`, `run_sync()`, and their byte
counterparts. `lines()`, `Pipeline`, `start()`, `start_bytes()`, and detached
launch reject it with a `ValueError` before any child exists, rather than
accepting an option they do not implement.

### Supervisor process

The host writes one JSON spawn request — argv, resolved environment, working
directory, and `cancel_grace` — into a memfd, and creates an `AF_UNIX` control
socket. It starts `sys.executable -I -S <cuprum/_supervise.py>` with the run's
stdio and the two descriptors. The shim loads the supervisor modules through a
stub `cuprum` package without running `cuprum/__init__.py`, so supervised spawn
overhead does not include the full library import.

Before starting a command, the supervisor compares `/proc/self` with its own
process ID and refuses a procfs mount rendered in another PID namespace, where
the child list's numbers could name unrelated processes under `os.kill`.

The supervisor sets `PR_SET_CHILD_SUBREAPER` through `ctypes`. This is the
package's only `ctypes` use: the standard library exposes no `prctl` binding,
and the call is confined to the Linux-only supervisor. The supervisor reads the
request, starts the command with the request's argv, environment, and cwd, and
sends a `started` record naming the command's pid. It closes its own copies of
fds 0, 1, and 2 so inherited pipes reach end-of-file with the command subtree
rather than with the supervisor.

The supervisor publishes the command's exit status and `wait4` usage in an
`exited` record before it starts cleanup; the final record follows once cleanup
settles. The host awaits the exit under the run's deadline and settles cleanup
afterwards. It reaps the supervisor through the existing `_Wait4Process` and
reports the command's pid, exit status, and usage. Every command-attributed
event, log record, and result field that carries a pid therefore names the
command. The startup-reclamation diagnostic
(`cuprum.supervised_reclaim_failed`) names the supervisor instead, because the
process that did not exit is the supervisor; the host may have recovered a
`started` record from the channel before reporting, but the command's own pid
is not the process the diagnostic is about.

### Cleanup

While the command runs, the supervisor reaps any exited child and remembers the
command's own status and usage. A `terminate` request on the control channel, a
termination signal, or control EOF starts cleanup; a command exit starts it
too, so ordinary exit stops surviving descendants.

Cleanup repeatedly reads the kernel's per-task `children` list
(`/proc/<pid>/task/<tid>/children`), which names exactly this supervisor's
children, signals those children, and reaps them. Reading only the child lists
means a `hidepid` mount cannot hide or deny an owned child; a kernel without
the list is refused before the command is created. The first window is the run's
`cancel_grace`; after it, remaining children are compelled with `SIGKILL` and
the wait is bounded by a fixed one-second settlement window. The final record
names any survivors, refused signals, failed reaps, and whether the forced
window expired. A supervisor that ends without a final record, and a settlement
that exceeded the host's allowance, leave cleanup unproven; the host treats an
unproven cleanup like a reported survivor when it bounds the post-exit capture
drain, so a pipe a survivor may still hold cannot make a run without a
configured timeout hang.

Cleanup is waited for outside the run's deadline, but the post-exit capture
drain is bounded by what remains of that deadline rather than by a fresh
remainder measured from command exit. A stream consumer therefore cannot use
cleanup time as extra I/O budget. Line-driven I/O is judged by when its
callback finished, not by when the consumer task ends, so a descendant holding
a pipe open cannot make an in-time callback late: on time is returned, late,
pending, or drain-cancelled work raises the run's timeout, and a streaming
stdin producer that finishes after the deadline raises on the same terms. The
check is repeated after the drain, so a callback for an unterminated line
cannot finish inside the settle window unnoticed. A capture with no line work
was waiting only for pipes the cleanup released, so it gets a brief settle
window instead. Unproven cleanup separates the two waits and re-evaluates them
as work changes state: active callbacks and a stdin producer settle under a
work window (the remaining run deadline, or five seconds when no timeout is
configured); a callback that starts during the pipe window returns to the work
window; and once the work has settled, the wait for a survivor-held pipe is
bounded by a two-second window. A work-window expiry with active work raises
(reporting the synthetic window when no timeout was configured); the pipe
window preserves the result, and reconciliation after either expiry is bounded
by the work window so a fragment callback cannot outlive it; drains already
settled are still reported, and a settlement abandoned at that bound releases
the run's captures and output transports before a cancellation propagates. That
release is bounded resource cleanup rather than proof the tasks finished.
`INHERIT` and `OWN_GROUP` keep their previous drain behaviour.

The host allows the supervisor `cancel_grace` plus a further two seconds for
its own cleanup. If that expires, it sends a forced request and waits one
second more; if the supervisor still does not settle, it force-kills the
supervisor and waits a final second, then records
`cuprum.supervised_cleanup_allowance_expired`. The worst-case overshoot is
`cancel_grace` plus four seconds.

### Ordinary exit and detachment

A process that must outlive its launcher is an explicit detached launch
(ADR-028), not a managed run. Under `SUPERVISE_DESCENDANTS`, ordinary exit
starts cleanup for a descendant still running when the command exits, and
cleanup makes bounded attempts to stop and reap it before the run returns. A
descendant that cannot be reaped within the allowance, or that is reparented
outside the supervisor, can still survive or escape detection. This is the
policy's contract, stated in the users' guide and in the enum's documentation.

### Startup failure and reclamation

A platform other than Linux is refused with `ValueError` while the spawn
arguments are built, before any supervisor exists. A kernel refusal of the
subreaper request or a malformed spawn request is reported as a `RuntimeError`
naming the stage, again before a command exists.

The supervisor creates the command *before* it reports `started`. A startup
that the host abandons after the command exists -- a cancellation during the
handshake, an invalid record, or a supervisor that exits early -- can therefore
leave a live command and its descendants unless the host reclaims them. The
host therefore writes a forced terminate request to the control channel before
it waits for the supervisor. The frame is buffered if the supervisor is still
starting and is read when it reaches its wait loop, so the command is cleaned
up even though the host has stopped reading records. The host then spends one
shared two-second budget on the supervisor: the graceful wait takes at most
half, the forced wait after `SIGKILL` takes at most the other half, and
draining any records left on the channel takes whatever remains. The host sends
`SIGKILL` only as a last resort and closes the channel. A supervisor that
outlives the budget is reported by the `cuprum.supervised_reclaim_failed`
diagnostic rather than passed over in silence.

A command the supervisor cannot create keeps its kernel error: a missing
executable is still `FileNotFoundError`.

### Reporting

Each cleanup outcome is published through the existing `group_teardown`
execution event with a bounded value: `supervised_cleanup_incomplete`,
`supervised_record_missing`, `supervised_allowance_expired`, or
`supervised_reclaim_failed`. The metrics adapter counts them in
`cuprum_group_teardowns_total{outcome=…}`, and the measured cleanup duration
rides on the incomplete outcome's settle histogram. The bounded vocabulary
keeps pids, survivor lists, and free-form error text out of metric labels.

## Goals and non-goals

### Goals

- Timeout and cancellation make bounded attempts to stop and reap a descendant
  that left the command's session or process group; an unreapable descendant
  can remain a reported survivor.
- Ordinary exit starts cleanup for surviving descendants before the run returns.
- Cleanup signals only an unreaped direct child of the supervisor.
- The command's result, output, timeout, and cancellation behaviour is
  unchanged.
- The guarantee is unavailable rather than silently degraded where the
  platform or setup cannot provide it.

### Non-goals

- A sandbox, PID namespace, cgroup, or container.
- Containing a descendant that an external tracer reparents outside the
  supervisor's subtree, or any process that is not a descendant.
- Supporting pipelines, line streams, owned handles, or detached launches.
- Windows or macOS parity.

## Known risks and limitations

- **A dedicated interpreter per supervised run.** The supervisor is a fresh
  Python process. The shim avoids the package initializer, which keeps the
  overhead to interpreter startup plus two small stdlib-only modules, but the
  overhead is not zero.
- **The per-task `children` list is Linux-specific.** That is the policy's
  scope, and a kernel without the list is refused before the command starts.
- **An unreapable child.** A child in an uninterruptible sleep cannot be
  reaped until it leaves that state. The bounded forced window reports it as a
  survivor instead of waiting without limit.
- **A traced descendant.** A descendant whose parent is ptraced by a process
  outside the subtree can be reparented to the tracer rather than the
  supervisor. It is outside the guarantee and documented as such.
- **No group signal.** Cleanup is deliberately narrower than a group kill, so
  it may take one kill/reap round per level of a deeply nested detached chain.
  The forced window bounds the total.

## Consequences

### Positive

- The gap between "the group" and "the process tree" is closed for the
  descendants the supervisor can still observe and reap, without changing any
  existing policy.
- The identity argument is stronger than a group signal's: every delivery names
  an unreaped child, so a recycled identifier cannot be signalled.
- Unsupported routes and platforms fail loudly instead of accepting an option
  with no guarantee behind it.

### Negative

- A supervised run has a visible extra process while it runs.
- Cleanup on ordinary exit is a new semantic: managed runs under this policy
  make bounded attempts to stop and reap descendants instead of deliberately
  leaving them running; a descendant can still survive the cleanup allowance or
  be reparented outside the supervisor and escape detection.
- The supervisor protocol and its diagnostics are maintenance surface that the
  existing policies do not have.
