"""Measure retained line prefixes and workflow-command escaping expansion.

The delivery_bench driver calls these trials through make delivery-bench.
They measure how _echo_truncation limits partial lines and how the GitHub
Actions command encoder expands titles outside the worker FIFO.
"""

from __future__ import annotations

from cuprum._echo_truncation import _EchoLineLimiter
from cuprum.sinks._github_actions_commands import _escape_property


def _adapter_trial(capacity: int, chunk_bytes: int, chunks: int) -> dict[str, int]:
    """Measure an unterminated line and the worst-case ASCII title expansion."""
    limiter = _EchoLineLimiter(capacity)
    chunk = b"x" * chunk_bytes
    for _ in range(chunks):
        limiter.bound_line(chunk)
    retained = len(limiter._line)
    finished = limiter.finish_line(
        ending=b"\n", encoding="utf-8", errors="replace", is_text_sink=True
    )
    title = "%" * capacity
    escaped = _escape_property(title)
    return {
        "line_limit_source_bytes": capacity,
        "offered_source_bytes": chunk_bytes * chunks,
        "partial_line_retained_bytes": retained,
        "finished_line_bytes": len(finished.payload),
        "line_dropped_source_bytes": finished.dropped_bytes,
        "title_source_characters": len(title),
        "escaped_title_characters": len(escaped),
        "escaped_title_payload_bytes_upper_bound": 4 * len(escaped),
    }
