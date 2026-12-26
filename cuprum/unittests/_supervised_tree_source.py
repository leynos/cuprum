"""The process-tree fixture transfers worker ownership before publishing readiness."""

from __future__ import annotations

import errno
import os
import signal
import typing as typ

import pytest

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def _probe_worker_handle() -> None:
    """Exercise both pidfd operations without signalling a live worker."""
    descriptor = os.pidfd_open(os.getpid())
    try:
        signal.pidfd_send_signal(descriptor, 0)
    finally:
        os.close(descriptor)


def _missing_capability() -> str | None:
    """Explain unavailable pidfd operations while surfacing host failures."""
    if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        return "Python lacks the pidfd APIs"
    try:
        _probe_worker_handle()
    except OSError as error:
        if error.errno not in {errno.ENOSYS, errno.EPERM, errno.EACCES, errno.EINVAL}:
            raise
        return f"pidfd operation unavailable (errno={error.errno}): {error}"
    return None


def require_tree_capability(environment: cabc.Mapping[str, str]) -> None:
    """Prove retained worker cleanup is available before starting its tree."""
    reason = _missing_capability()
    if reason is None:
        return
    message = f"supervised tree fixture requires retained pidfd cleanup: {reason}"
    if environment.get("CI") or environment.get("GITHUB_ACTIONS"):
        pytest.fail(message)
    pytest.skip(message)


_TREE_SOURCE = """
import os, signal, socket, sys, time

pidfile, leader_mode = sys.argv[1], sys.argv[2]
signal.signal(signal.SIGTERM, signal.SIG_IGN)
ready_r, ready_w = os.pipe()
pid = os.fork()
if pid == 0:
    os.close(ready_r)
    os.setsid()
    # Transfer a handle opened for this process before it publishes readiness.
    # The kernel retains the queued descriptor even if this worker exits.
    with open(pidfile + ".owner", encoding="utf-8") as discovery:
        address = discovery.read()
    descriptor = os.pidfd_open(os.getpid())
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as owner:
            owner.connect(address)
            payload = ("fd " + str(os.getpid()) + "\\n").encode("ascii")
            sent = socket.send_fds(owner, [payload], [descriptor])
            owner.sendall(payload[sent:])
    finally:
        os.close(descriptor)
    with open(pidfile, "w") as handle:
        handle.write(str(os.getpid()))
    print("worker-ready", flush=True)
    os.write(ready_w, b"1")
    os.close(ready_w)
    if leader_mode == "close-stdio":
        os.close(0)
        os.close(1)
        os.close(2)
    if leader_mode == "late-worker-line":
        # Wait for the test to release this line, which it does only once it
        # has seen the drain select its pipe window. A fixed sleep here would
        # race that selection on a loaded host and make the ordering assertion
        # fail for a reason that has nothing to do with stream handling.
        release = pidfile + ".release"
        release_deadline = time.monotonic() + 10.0
        while not os.path.exists(release) and time.monotonic() < release_deadline:
            time.sleep(0.01)
        if not os.path.exists(release):
            # The test never released this line, so it cannot have seen the
            # pipe window. Printing anyway would let a delayed host produce a
            # line that happens to follow the window, turning a broken
            # handshake into a passing ordering assertion. Stop without the
            # line so the test fails as the handshake failure it is.
            os._exit(0)
        print("late-line", flush=True)
    while True:
        time.sleep(60)
os.close(ready_w)
with open(pidfile + ".leader", "w") as handle:
    handle.write(str(os.getpid()))
print("leader-ready", flush=True)
if leader_mode == "unterminated":
    if os.read(ready_r, 1) != b"1":
        os._exit(1)
    print("fragment-note", file=sys.stderr, flush=True)
    sys.stdout.write("partial")
    sys.stdout.flush()
    os._exit(0)
if leader_mode in {"exit", "close-stdio", "late-worker-line"}:
    if os.read(ready_r, 1) != b"1":
        os._exit(1)
    os._exit(0)
# The read end stays open while the leader sleeps: the worker's one-byte
# acknowledgement must not meet a closed pipe.
while True:
    time.sleep(60)
"""
