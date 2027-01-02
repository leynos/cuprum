"""Transfer opening results between the run and its admitted worker.

The bounded-opening coordinator supplies the open and late-finalization
callbacks; this module prevents a late result from changing run ownership after
cancellation or expiry.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import typing as typ
from concurrent import futures

from cuprum._delivery_report import _DELIVERY_LOGGER
from cuprum._fail_open_logging import _emit_record

if typ.TYPE_CHECKING:
    import collections.abc as cabc


class _OpeningTimeoutError(TimeoutError):
    """Distinguish expiry of the run budget from a sink's own exception."""


class _DeliveryStartup[T]:
    """Keep a late opening owned until the same worker can finalize it."""

    def __init__(
        self, open_session: cabc.Callable[[], T], finalize: cabc.Callable[[T], None]
    ) -> None:
        """Snapshot opening and retirement callbacks before worker admission."""
        self._open = open_session
        self._finalize = finalize
        self._result: futures.Future[BaseException | None] = futures.Future()
        self._lock = threading.Lock()
        self._abandoned = False
        self._claimed = False
        self._decision = threading.Event()
        self._session: T | None = None
        self._has_session = False

    def run(self) -> bool:
        """Open once and either transfer the result or retire it after expiry."""
        try:
            session = self._open()
        except BaseException as error:  # ruff: ignore[blind-except] - propagate setup exits.
            self._result.set_result(error)
            return False
        with self._lock:
            self._session = session
            self._has_session = True
        self._result.set_result(None)
        self._decision.wait()
        with self._lock:
            abandoned = self._abandoned
        if abandoned:
            try:
                self._retire()
            except BaseException:  # ruff: ignore[blind-except] - retain a payload-free failure category.
                _emit_record(
                    _DELIVERY_LOGGER,
                    logging.WARNING,
                    ("late_session_retirement_failed", ()),
                    extra={"operation": "retire", "error_category": "close_failed"},
                )
            return False
        return True

    def abandon(self) -> None:
        """Forbid ownership transfer after cancellation or deadline expiry."""
        with self._lock:
            if not self._claimed:
                self._abandoned = True
                self._decision.set()

    def _retire(self) -> None:
        """Take the abandoned opening exactly once on its original worker."""
        with self._lock:
            if self._claimed or not self._has_session:
                return
            self._has_session = False
            session = typ.cast("T", self._session)
            self._session = None
        self._finalize(session)

    async def claim_result(self, remaining: float | None) -> T:
        """Claim initialization only while the caller still owns its wait."""
        try:
            await self._wait_result(remaining)
        except BaseException:
            self.abandon()
            raise
        with self._lock:
            if self._abandoned:
                raise _OpeningTimeoutError
            self._claimed = True
            session = typ.cast("T", self._session)
            self._session = None
            self._has_session = False
            self._decision.set()
        return session

    async def _wait_result(self, remaining: float | None) -> None:
        """Observe initialization without cancelling its cross-thread result."""
        if remaining is not None and remaining <= 0:
            raise _OpeningTimeoutError
        wrapped = asyncio.wrap_future(self._result)
        done, _ = await asyncio.wait({wrapped}, timeout=remaining)
        if not done:
            raise _OpeningTimeoutError
        failure = wrapped.result()
        if failure is not None:
            raise failure
