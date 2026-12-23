"""Recognize interrupted CPython thread registration before native launch.

The delivery pool needs positive evidence before releasing a registered
worker's slot. Thread.start can leave its own pending registration behind
on KeyboardInterrupt. Limit recovery to the exact attempt and an interruption
strictly before the native launcher lookup. Unknown layouts retain ownership.
"""

from __future__ import annotations

import sys
import threading
import typing as typ

if typ.TYPE_CHECKING:
    import types


def _before_native_launch(thread: threading.Thread, trace: types.TracebackType) -> bool:
    """Check the interrupted start frame against the interpreter's launch site."""
    import dis

    frame = trace.tb_frame
    if frame.f_code is not threading.Thread.start.__code__:
        return False
    if frame.f_locals.get("self") is not thread:
        return False
    launchers = {"_start_new_thread", "_start_joinable_thread"}
    offsets = [
        instruction.offset
        for instruction in dis.get_instructions(frame.f_code)
        if instruction.opname == "LOAD_GLOBAL" and instruction.argval in launchers
    ]
    return len(offsets) == 1 and 0 <= trace.tb_lasti < offsets[0]


def _confirmed_prelaunch(thread: threading.Thread, error: BaseException) -> bool:
    """Identify a failing start for this attempt in the exception traceback."""
    if sys.implementation.name != "cpython":
        return False
    trace = error.__traceback__
    while trace is not None and not _before_native_launch(thread, trace):
        trace = trace.tb_next
    return trace is not None


class _ThreadRegistry:
    """Isolate CPython's pending launches from worker admission policy."""

    def __init__(self, namespace: dict[str, typ.Any]) -> None:
        """Read the current registry at use time, including after fork."""
        self._namespace = namespace

    def pending_after_registration(self, thread: threading.Thread) -> bool:
        """Exclude an interruption inside the registration critical section."""
        lock = self._namespace.get("_active_limbo_lock")
        owned = getattr(lock, "_is_owned", None)
        if owned is None or owned():
            return False
        return thread in threading.enumerate()

    def undo_failed_start(self, thread: threading.Thread, error: BaseException) -> bool:
        """Return true only when the failed launch cannot enter its target."""
        if thread not in threading.enumerate():
            return thread.ident is None
        if not _confirmed_prelaunch(
            thread, error
        ) or not self.pending_after_registration(thread):
            return False
        return self.remove_pending(thread)

    def remove_pending(self, thread: threading.Thread) -> bool:
        """Remove only a matching unlaunched registration under its registry lock."""
        registry = self._namespace.get("_limbo")
        lock = self._namespace.get("_active_limbo_lock")
        if not isinstance(registry, dict) or lock is None:
            return False
        with lock:
            if registry.get(thread) is not thread or thread.ident is not None:
                return False
            del registry[thread]
        return True


def _runtime_registry() -> _ThreadRegistry:
    """Bind the interpreter registry only at the production boundary."""
    return _ThreadRegistry(vars(threading))
