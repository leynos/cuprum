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


def _undo_pending_start(thread: threading.Thread, error: BaseException) -> bool:
    """Undo only this CPython start's registration on proven pre-launch failure."""
    if not _confirmed_prelaunch(thread, error):
        return False
    # Mirror Thread.start's own exception cleanup under its registry lock.
    # Never touch another thread or a registration that advanced to bootstrap.
    return _remove_registration(thread, vars(threading))


def _remove_registration(
    thread: threading.Thread, namespace: dict[str, typ.Any]
) -> bool:
    """Remove only a matching unlaunched registration under its registry lock."""
    registry = namespace.get("_limbo")
    lock = namespace.get("_active_limbo_lock")
    if not isinstance(registry, dict) or lock is None:
        return False
    with lock:
        if registry.get(thread) is not thread or thread.ident is not None:
            return False
        del registry[thread]
    return True
