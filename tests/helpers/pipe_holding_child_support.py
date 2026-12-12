"""Sources for the pipe-holding child and its immune grandchild.

The child spawns a grandchild that inherits the run's stdout and stderr, so the
grandchild holds the write ends of the run's pipes and ignores ``SIGTERM``. The
parent can reclaim it through ``SIGUSR1`` or a control file, which keeps that
parentage-based cleanup available when signal delivery or pidfd acquisition is
unavailable. The sources live here so the general timeout helpers stay below
the module line cap.
"""

from __future__ import annotations

_BLOCK_SECONDS = 60

# The grandchild writes its pid only after installing its handler, so the pid
# file's arrival is itself the proof that the grandchild is genuinely immune
# rather than mid-start-up. The pid is staged and then renamed into place, so a
# reader polling for that file can never catch it half-written: the expected
# name appears only once the whole pid is on disk.
PIPE_HOLDING_GRANDCHILD_SOURCE = "; ".join((
    "import os, pathlib, signal, sys, time",
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)",
    "target = pathlib.Path(sys.argv[1])",
    "staged = target.parent / (target.name + '.part')",
    "staged.write_text(str(os.getpid()))",
    "os.replace(staged, target)",
    f"time.sleep({_BLOCK_SECONDS})",
))

# The parent spawns the grandchild and then waits, passing its own stdout and
# stderr straight through, which is what leaves the grandchild holding the pipe
# after the parent is gone. Reclaim can be requested by SIGUSR1 or by the
# `<pid_file>.reclaim` control file. The parent is the grandchild's own parent,
# so it can kill and reap it without any recycled-PID risk. The handler is
# installed and the signal blocked before the spawn, so a request cannot arrive
# before the Popen it must reclaim exists; the acknowledgement file is written
# only after the reap, so the caller waits for it before terminating the
# parent.
PIPE_HOLDING_PARENT_SOURCE = "\n".join((
    "import os, pathlib, signal, subprocess, sys, time",
    "",
    "holder = []",
    "requested = [False]",
    "control = pathlib.Path(sys.argv[2] + '.reclaim')",
    "",
    "def _reclaim():",
    "    delay = float(os.environ.get('CUPRUM_RECLAIM_DELAY', '0'))",
    "    if delay > 0:",
    "        time.sleep(delay)",
    "    child = holder[0] if holder else None",
    "    if child is not None:",
    "        if child.poll() is None:",
    "            child.kill()",
    "        child.wait()",
    "    ack = pathlib.Path(sys.argv[2] + '.reclaimed')",
    "    staged = ack.parent / (ack.name + '.part')",
    "    staged.write_text('reclaimed')",
    "    os.replace(staged, ack)",
    "    os._exit(0)",
    "",
    "def _mark(*_args):",
    "    requested[0] = True",
    "",
    "signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGUSR1})",
    "signal.signal(signal.SIGUSR1, _mark)",
    "holder.append(subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]]))",
    "signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGUSR1})",
    f"deadline = time.monotonic() + {_BLOCK_SECONDS}",
    "while time.monotonic() < deadline:",
    "    if requested[0] or control.exists():",
    "        _reclaim()",
    "    time.sleep(0.02)",
))
