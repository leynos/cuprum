//! Platform adapters and the shared transfer loop for pumping stream bytes.
//!
//! The public entry points in the crate root choose a transfer mode; this
//! module turns that choice into descriptor I/O. Linux tries zero-copy splice
//! first and falls back to the shared read/write loop, while the Unix and
//! Windows adapters keep their capability-typed stream contracts local.

#[cfg(unix)]
use cuprum_native_io::{AsStream, OwnedStream};
#[cfg(windows)]
use cuprum_native_io::{SynchronousBorrowedStream, SynchronousOwnedStream};

use crate::{
    BufferSize,
    errors::{PumpError, PumpSummary},
    io_utils::{
        classify_write,
        operation_span,
        read_retry_count,
        read_stream,
        reset_retry_counters,
        write_retry_count,
    },
    pump_machine::{Flow, PumpState, TransferMode, WriteEvent, advance_with},
};

/// Pump one Unix stream with an explicit post-close transfer mode.
#[cfg(unix)]
pub(crate) fn pump_stream_with_mode(
    reader: &impl AsStream,
    writer: OwnedStream,
    buffer_size: BufferSize,
    mode: TransferMode,
) -> Result<PumpSummary, PumpError> {
    cuprum_native_io::with_owned_writer(reader, writer, |source, sink| {
        pump_stream_files(source, sink, buffer_size, mode)
    })
}

// @codescene(disable:"Code Duplication") This Windows adapter mirrors the Unix adapter to preserve
// its capability-typed stream contract; both forward to the shared transfer mode.
/// Pump one Windows stream with an explicit post-close transfer mode.
#[cfg(windows)]
pub(crate) fn pump_stream_with_mode(
    reader: SynchronousBorrowedStream<'_>,
    writer: SynchronousOwnedStream,
    buffer_size: BufferSize,
    mode: TransferMode,
) -> Result<PumpSummary, PumpError> {
    cuprum_native_io::with_owned_writer(&reader, writer, |source, sink| {
        pump_stream_files(*source, sink.as_synchronous_borrowed(), buffer_size, mode)
    })
}

#[cfg(unix)]
fn pump_stream_files(
    reader: &impl AsStream,
    writer: &impl AsStream,
    buffer_size: BufferSize,
    mode: TransferMode,
) -> Result<PumpSummary, PumpError> {
    // On Linux, attempt zero-copy splice first.
    #[cfg(target_os = "linux")]
    if let Some(result) = crate::splice::try_splice_pump(reader, writer, buffer_size.value(), mode)
    {
        return result;
    }

    // Fallback: read/write loop for non-Linux or unsupported FD types.
    pump_stream_files_readwrite(reader, writer, buffer_size, mode)
}

#[cfg(windows)]
fn pump_stream_files(
    reader: SynchronousBorrowedStream<'_>,
    writer: SynchronousBorrowedStream<'_>,
    buffer_size: BufferSize,
    mode: TransferMode,
) -> Result<PumpSummary, PumpError> {
    pump_stream_files_readwrite(reader, writer, buffer_size, mode)
}

/// Read/write loop fallback for pumping bytes between file descriptors.
///
/// This is used when splice is not available (non-Linux) or when the file
/// descriptors do not support splice (regular files, some sockets).
#[cfg(unix)]
pub(crate) fn pump_stream_files_readwrite(
    reader: &impl AsStream,
    writer: &impl AsStream,
    buffer_size: BufferSize,
    mode: TransferMode,
) -> Result<PumpSummary, PumpError> {
    pump_stream_with_io(
        |buffer| read_stream(reader, buffer),
        |chunk| classify_write(writer, chunk),
        buffer_size,
        mode,
    )
}

// @codescene(disable:"Code Duplication") This Windows adapter mirrors the Unix adapter to preserve
// its capability-typed stream contract; both forward to the shared executable loop.
#[cfg(windows)]
fn pump_stream_files_readwrite(
    reader: SynchronousBorrowedStream<'_>,
    writer: SynchronousBorrowedStream<'_>,
    buffer_size: BufferSize,
    mode: TransferMode,
) -> Result<PumpSummary, PumpError> {
    pump_stream_with_io(
        |buffer| read_stream(reader, buffer),
        |chunk| classify_write(writer, chunk),
        buffer_size,
        mode,
    )
}

/// Run the shared pump loop while platform adapters retain their typed I/O.
fn pump_stream_with_io(
    mut read: impl FnMut(&mut [u8]) -> Result<usize, PumpError>,
    mut write: impl FnMut(&[u8]) -> Result<WriteEvent, PumpError>,
    buffer_size: BufferSize,
    mode: TransferMode,
) -> Result<PumpSummary, PumpError> {
    // Operation span (see `operation_span`) so the native I/O events inherit
    // the operation name, `buffer_size`, and `total_bytes` context on every
    // platform while the closures keep the Windows capability boundary local.
    let span = operation_span("pump_stream_readwrite", buffer_size.value());
    let _guard = span.enter();
    reset_retry_counters();

    let mut buffer = crate::buffer::allocate_buffer(buffer_size.value())?;
    let mut state = PumpState::start();

    loop {
        let read_len = read(&mut buffer)?;
        let writer_was_open = state.writer_open();

        // `advance_with` owns zero-length-is-EOF translation, the write
        // precondition, and the post-close rule, so this loop and the
        // state-machine tests share them. Fatal writes propagate without
        // reaching the pure state machine.
        let flow = advance_with(&mut state, read_len, mode, || {
            let chunk = buffer
                .get(..read_len)
                .ok_or(PumpError::BufferRangeExceeded)?;
            write(chunk)
        })?;

        // Observe the close here so it stays visible outside the deliberately
        // pure `pump_machine`, and say which contract ended it: a stop leaves
        // the reader to the caller, a drain consumes it.
        if writer_was_open && !state.writer_open() {
            match mode {
                TransferMode::StopAtClose => tracing::debug!(
                    bytes_transferred = state.total_written(),
                    "downstream closed; stopping transfer"
                ),
                TransferMode::DrainToEof => tracing::debug!(
                    bytes_transferred = state.total_written(),
                    "broken pipe; draining reader"
                ),
            }
        }

        // StopAtClose ends the loop at the first close and leaves the reader
        // to its caller. DrainToEof instead keeps iterating: with the writer
        // latched closed, `advance_with` discards later chunks without
        // writing until a zero-length read reports EOF.
        let is_finished = match flow {
            Flow::Continue => false,
            Flow::Stop => true,
            Flow::DownstreamClosed => mode == TransferMode::StopAtClose,
        };
        if is_finished {
            break;
        }
    }

    // `downstream_closed` reports that the transfer *stopped* at the close, not
    // merely that a close happened: the draining mode keeps reading to end of
    // input, so it reports `false` exactly as the splice path does.
    let summary = PumpSummary {
        bytes_written: state.total_written(),
        downstream_closed: !state.writer_open() && mode == TransferMode::StopAtClose,
    };
    span.record("total_bytes", summary.bytes_written);
    span.record("read_retries", read_retry_count());
    span.record("write_retries", write_retry_count());
    Ok(summary)
}
