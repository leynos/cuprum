//! Semantic errors and terminal results for safe stream orchestration.
use std::io;

use thiserror::Error;

/// What a completed pump transfer terminated on.
///
/// A pump stops for one of two reasons, and they are not the same fact. The
/// reader reached end of input, so every byte the producer wrote was
/// considered; or a write found the downstream reader gone, so the transfer
/// stopped early. The caller can do nothing useful without that distinction: a
/// pipeline hop must release an upstream producer when its consumer has
/// exited, and must not do so after an ordinary end of input.
///
/// The breakdown is a value rather than an error because an early downstream
/// close is an ordinary outcome for a pipe hop, not a failure of the pump. The
/// bytes written before the close are still real and still reported.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct PumpSummary {
    /// Bytes the downstream writer accepted before the transfer ended.
    pub bytes_written: u64,
    /// Whether the transfer stopped at a downstream close without draining.
    ///
    /// `true` means a write failed with a broken pipe or connection reset and
    /// the pump stopped without draining the rest of the reader. `false`
    /// means it did not stop there: either the reader reached end of input
    /// with the writer still open, or a draining transfer consumed the
    /// reader to end of input after the downstream closed.
    pub downstream_closed: bool,
}

/// Semantic error for stream pump and consume operations.
#[derive(Debug, Error)]
pub enum PumpError {
    /// An integer length conversion overflowed its target type.
    ///
    /// This is an "impossible" condition on supported platforms (for
    /// example, a non-negative `ssize_t` always fits a `usize` on Linux);
    /// the variant exists so the condition stays observable rather than
    /// silently truncating.
    #[error("integer length conversion overflowed")]
    LengthOverflow,
    /// A computed range exceeded the backing buffer's bounds.
    #[error("computed range exceeded the buffer bounds")]
    BufferRangeExceeded,
    /// The scratch buffer could not be allocated.
    ///
    /// The stream loops reserve their buffers fallibly rather than with the
    /// infallible `vec![0_u8; len]`, whose allocation failure aborts the
    /// process instead of unwinding. Keeping the failure on this enum lets an
    /// embedding interpreter raise it rather than die with it.
    #[error("failed to allocate the stream buffer")]
    BufferAllocationFailed,
    /// The incremental UTF-8 decoder returned full output without progress.
    ///
    /// `encoding_rs` can livelock when the output buffer cannot fit one
    /// scalar. Reserving the documented worst case prevents that, but the
    /// failure must stay observable rather than spinning if a reservation
    /// policy changes.
    #[error("incremental UTF-8 decoder made no progress")]
    DecoderStalled,
    /// An operating-system I/O failure.
    #[error(transparent)]
    Io(#[from] io::Error),
}

impl PumpError {
    /// Report whether this is a non-fatal write condition (broken pipe).
    ///
    /// These errors indicate the write end closed, which is expected when
    /// downstream processes exit early. The caller should drain the reader
    /// and return successfully rather than propagating the error.
    #[must_use]
    pub fn is_nonfatal_write(&self) -> bool {
        matches!(
            self,
            Self::Io(err) if matches!(
                err.kind(),
                io::ErrorKind::BrokenPipe | io::ErrorKind::ConnectionReset
            )
        )
    }

    /// Return the Python `OSError` message for semantic non-I/O variants.
    #[must_use]
    pub const fn py_os_error_message(&self) -> Option<&'static str> {
        match self {
            Self::LengthOverflow => Some("integer length conversion overflowed"),
            Self::BufferRangeExceeded => Some("computed range exceeded the buffer bounds"),
            Self::BufferAllocationFailed => Some("failed to allocate the stream buffer"),
            Self::DecoderStalled => Some("incremental UTF-8 decoder made no progress"),
            Self::Io(_) => None,
        }
    }
}
