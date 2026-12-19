//! Linux-specific `splice()` optimization for zero-copy pipe transfers.
//!
//! This module provides zero-copy data transfer between pipe file descriptors
//! using the Linux `splice()` system call. When splice is not supported for the
//! given file descriptors, the caller should fall back to a read/write loop.
//!
//! # Behaviour
//!
//! The `try_splice_pump` function attempts to use splice for data transfer:
//!
//! - Returns `Some(Ok(summary))` when splice runs, reporting the bytes moved and whether the
//!   transfer ended on a downstream close
//! - Returns `Some(Err(e))` for fatal I/O errors that should propagate
//! - Returns `None` when splice is not supported, signalling fallback needed
//!
//! Splice requires at least one pipe endpoint. Regular files, most sockets,
//! and other file descriptor types return `EINVAL` and trigger the fallback.
//!
//! A broken downstream is handled according to the transfer mode, exactly as
//! on the read/write path. `StopAtClose` stops the loop and leaves the reader
//! to the caller: draining there would keep the upstream read end open for as
//! long as the producer keeps writing, which is the hold a pipeline hop must
//! be able to release. `DrainToEof` instead consumes the reader to end of
//! input for standalone callers.

use std::io;

use cuprum_native_io::{AsStream, BorrowedStream, borrow};

use crate::{
    errors::{PumpError, PumpSummary},
    io_utils::read_raw_fd,
    pump_machine::TransferMode,
};

/// Attempt to pump data using `splice()`. Returns None if splice is not supported.
///
/// # Parameters
///
/// - `reader`: Source file (should be a pipe for splice to work)
/// - `writer`: Destination file (should be a pipe for splice to work)
/// - `chunk_size`: Maximum bytes to transfer per splice call
///
/// # Returns
///
/// - `Some(Ok(summary))`: The transfer ran, and the summary reports the bytes moved and whether a
///   downstream close ended it
/// - `Some(Err(e))`: Fatal I/O error occurred
/// - `None`: splice not supported for these FDs; caller should use read/write
pub(crate) fn try_splice_pump(
    reader: &impl AsStream,
    writer: &impl AsStream,
    chunk_size: usize,
    mode: TransferMode,
) -> Option<Result<PumpSummary, PumpError>> {
    let reader_fd = borrow(reader);
    let writer_fd = borrow(writer);

    // The first splice call detects support: `EINVAL` here means the FD
    // types cannot splice and the caller must fall back to read/write. Once
    // a splice has succeeded, `EINVAL` can no longer mean "unsupported", so
    // the loop below treats it as fatal like any other error.
    let first = splice_once(reader_fd, writer_fd, chunk_size);
    if matches!(&first, Err(e) if is_splice_unsupported(e)) {
        tracing::debug!("splice unsupported for these descriptors; using read/write fallback");
        return None;
    }
    Some(splice_loop(
        SpliceEnds {
            source: reader_fd,
            sink: writer_fd,
        },
        chunk_size,
        first,
        mode,
    ))
}

/// Perform a single splice call, retrying on `EINTR`.
///
/// The `EINTR` retry lives at the syscall level, matching the Unix read and
/// write policies in [`crate::io_utils`]: a signal delivered mid-transfer
/// re-issues the splice rather than surfacing a spurious failure that would
/// abort an otherwise-healthy pump.
fn splice_once(
    fd_in: BorrowedStream<'_>,
    fd_out: BorrowedStream<'_>,
    len: usize,
) -> Result<usize, PumpError> {
    splice_once_with(|| cuprum_native_io::splice_once(fd_in, fd_out, len))
}

/// Retry an interrupted splice syscall and map its result into [`PumpError`].
///
/// Factored out of [`splice_once`] so the `EINTR` retry policy can be
/// exercised deterministically without provoking a real signal, mirroring
/// [`crate::io_utils::read_raw_fd_with`]. Interrupted calls retry, a
/// non-negative result is the byte count, and every other error propagates.
fn splice_once_with(
    mut splice_call: impl FnMut() -> Result<libc::ssize_t, io::Error>,
) -> Result<usize, PumpError> {
    loop {
        match splice_call() {
            // Non-negative ssize_t fits in usize on Linux.
            Ok(transferred) => {
                return usize::try_from(transferred).map_err(|_| PumpError::LengthOverflow);
            }
            Err(err) if err.kind() == io::ErrorKind::Interrupted => {
                tracing::trace!("splice interrupted by a signal (EINTR); retrying");
            }
            Err(err) => return Err(PumpError::from(err)),
        }
    }
}

/// The two descriptor ends one splice transfer moves bytes between.
///
/// Grouped rather than passed separately so the loop's parameters stay a
/// readable set of distinct facts instead of two interchangeable descriptors.
#[derive(Clone, Copy)]
struct SpliceEnds<'a> {
    source: BorrowedStream<'a>,
    sink: BorrowedStream<'a>,
}

/// Splice until EOF, downstream close, or error, from a pre-computed first
/// outcome.
///
/// This is the single canonical accumulation loop: every iteration —
/// including the first, whose outcome the caller supplies after the
/// support-detection check — is handled by the same `Ok(0)` / `Ok(n)` /
/// non-fatal / fatal arms. A non-fatal write error (broken pipe) ends the
/// transfer; whether the reader is then drained or left to the caller is the
/// transfer mode's decision, and the two contracts differ only there.
fn splice_loop(
    ends: SpliceEnds<'_>,
    chunk_size: usize,
    first: Result<usize, PumpError>,
    mode: TransferMode,
) -> Result<PumpSummary, PumpError> {
    accumulate_splices(
        first,
        || splice_once(ends.source, ends.sink, chunk_size),
        mode,
        || drain_reader(ends.source, chunk_size),
    )
}

/// Consume the reader to end of input, discarding what is read.
///
/// This is the standalone pump's post-close behaviour: it returns only once
/// the source is exhausted, so a caller that relies on the pump consuming the
/// reader keeps working. A pipeline hop never reaches it, because holding the
/// read end open is precisely the hold that starves a still-writing producer.
fn drain_reader(fd_in: BorrowedStream<'_>, chunk_size: usize) -> Result<(), PumpError> {
    let mut buf = crate::buffer::allocate_buffer(chunk_size)?;
    loop {
        if read_raw_fd(fd_in, &mut buf)? == 0 {
            return Ok(());
        }
    }
}

/// Accumulate transferred bytes across splice outcomes until EOF or error.
///
/// This holds the loop's control flow with its side effect injected: `next`
/// yields each subsequent outcome (`splice_once` in production). Injecting it
/// lets the accumulation and the `Ok(0)` / `Ok(n)` / non-fatal / fatal
/// transitions be property-tested without real descriptors, while production
/// wiring keeps the single canonical loop.
///
/// A non-fatal write error ends the transfer with `downstream_closed` set and
/// the bytes spliced so far retained. What happens to the reader next is the
/// transfer mode's decision, and it is the only difference between the two
/// contracts this loop serves: `StopAtClose` leaves the reader to the caller,
/// which releases it, while `DrainToEof` consumes it through `drain` so a
/// standalone caller still sees the whole source.
fn accumulate_splices(
    first: Result<usize, PumpError>,
    mut next: impl FnMut() -> Result<usize, PumpError>,
    mode: TransferMode,
    mut drain: impl FnMut() -> Result<(), PumpError>,
) -> Result<PumpSummary, PumpError> {
    let mut total = 0_u64;
    let mut outcome = first;

    loop {
        match outcome {
            Ok(0) => break, // EOF
            Ok(n) => total = accumulate_chunk(total, n)?,
            Err(e) if e.is_nonfatal_write() => {
                return finish_after_close(total, mode, &mut drain);
            }
            Err(e) => return Err(e),
        }
        outcome = next();
    }

    Ok(PumpSummary {
        bytes_written: total,
        downstream_closed: false,
    })
}

/// Add one splice outcome's byte count to the running total.
fn accumulate_chunk(total: u64, read: usize) -> Result<u64, PumpError> {
    let chunk = u64::try_from(read).map_err(|_| PumpError::LengthOverflow)?;
    total.checked_add(chunk).ok_or(PumpError::LengthOverflow)
}

/// Apply the transfer mode's post-close rule and build the final summary.
fn finish_after_close(
    total: u64,
    mode: TransferMode,
    drain: &mut impl FnMut() -> Result<(), PumpError>,
) -> Result<PumpSummary, PumpError> {
    if mode == TransferMode::StopAtClose {
        // Downstream gone: stop, report the bytes delivered, and let the
        // caller release the reader.
        tracing::debug!(
            bytes_transferred = total,
            "downstream closed; stopping transfer"
        );
        return Ok(PumpSummary {
            bytes_written: total,
            downstream_closed: true,
        });
    }
    tracing::debug!(bytes_transferred = total, "broken pipe; draining reader");
    drain()?;
    Ok(PumpSummary {
        bytes_written: total,
        downstream_closed: false,
    })
}

/// Check if error indicates splice is not supported for these file descriptors.
///
/// Only `EINVAL` triggers a fallback to read/write: it indicates the file
/// descriptor type does not support splice (e.g., regular files, most sockets).
///
/// Other errors such as `EBADF` (bad file descriptor) or `ESPIPE` (illegal
/// seek) are configuration or programming errors that should propagate to the
/// caller rather than being masked by a fallback that will likely also fail.
fn is_splice_unsupported(err: &PumpError) -> bool {
    matches!(err, PumpError::Io(io_err) if io_err.raw_os_error() == Some(libc::EINVAL))
}

#[cfg(test)]
mod tests;
