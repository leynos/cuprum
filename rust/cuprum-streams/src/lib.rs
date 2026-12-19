//! Safe stream orchestration, decoding, and error policy for Cuprum.
#![forbid(unsafe_code)]

mod buffer;

#[cfg(test)]
mod buffer_size_tests;

mod consume;

#[cfg(all(test, unix, not(miri)))]
mod consume_snapshot_tests;

#[cfg(test)]
pub(crate) mod consume_tests;

#[cfg(all(test, target_os = "linux", not(miri)))]
mod dispatch_tests;

mod errors;

mod io_utils;

#[cfg(all(test, unix))]
mod lib_tests;

#[cfg(loom)]
#[doc(hidden)]
pub mod loom_support;

#[cfg(test)]
mod ownership_tests;

/// The pump machine's transition boundary.
///
/// [`pump_machine`]'s `step` omits a `writer_open` check because a
/// `Transition::Wrote` can only exist for a chunk read while the writer was
/// open: `advance` is its only constructor. That holds only while `Transition`
/// and `step` stay private to the module, so these doctests pin it. Each
/// includes the module source as a child module, so the probe sits in the
/// module's parent — exactly the relationship this crate root has with
/// `pump_machine`, and exactly where a future caller would sit. The doctests
/// live here rather than in `pump_machine.rs` because a file cannot include
/// itself as a module.
///
/// The positive control shows the parent can reach the `pub(crate)` items, so
/// the include itself resolves:
///
/// ```
/// #[path = "pump_machine.rs"]
/// mod pump_machine;
///
/// fn main() {
///     let _state = pump_machine::PumpState::start();
///     let _write = pump_machine::WriteEvent::Complete { bytes: 1 };
/// }
/// ```
///
/// Each private item then gets its own negative case, so widening either one —
/// even to `pub(crate)` — makes its doctest fail while the other still
/// reports `E0603`. Fabricating the combination the machine forbids, a write
/// recorded for an iteration whose writer had already latched closed, needs
/// the private transition type:
///
/// ```compile_fail,E0603
/// #[path = "pump_machine.rs"]
/// mod pump_machine;
///
/// fn main() {
///     let write = pump_machine::WriteEvent::Complete { bytes: 1 };
///     let _ = pump_machine::Transition::Wrote(write);
/// }
/// ```
///
/// and applying any transition needs the private applicator:
///
/// ```compile_fail,E0603
/// #[path = "pump_machine.rs"]
/// mod pump_machine;
///
/// fn main() {
///     let _apply = pump_machine::step;
/// }
/// ```
///
/// Both post-close transfer modes are checked here, because the machine's own
/// examples live on a `#[cfg(test)]` helper that rustdoc does not compile:
///
/// ```
/// #[path = "pump_machine.rs"]
/// mod pump_machine;
///
/// use std::convert::Infallible;
///
/// use pump_machine::{Flow, PumpState, TransferMode, WriteEvent, advance_with};
///
/// fn main() -> Result<(), Infallible> {
///     let mut draining = PumpState::start();
///     let first = advance_with(&mut draining, 4, TransferMode::DrainToEof, || {
///         Ok::<_, Infallible>(WriteEvent::Closed { bytes: 2 })
///     })?;
///     assert_eq!(
///         first,
///         Flow::DownstreamClosed,
///         "the latching write ends its own iteration",
///     );
///     let next = advance_with(
///         &mut draining,
///         4,
///         TransferMode::DrainToEof,
///         || -> Result<WriteEvent, Infallible> {
///             unreachable!("a latched writer is never written to")
///         },
///     )?;
///     assert_eq!(
///         next,
///         Flow::Continue,
///         "drain-to-EOF keeps reading without writing after the close",
///     );
///
///     let mut stopping = PumpState::start();
///     let closed = advance_with(&mut stopping, 4, TransferMode::StopAtClose, || {
///         Ok::<_, Infallible>(WriteEvent::Closed { bytes: 2 })
///     })?;
///     assert_eq!(
///         closed,
///         Flow::DownstreamClosed,
///         "the latching write still reports the close",
///     );
///     let stopped = advance_with(
///         &mut stopping,
///         4,
///         TransferMode::StopAtClose,
///         || -> Result<WriteEvent, Infallible> {
///             unreachable!("a latched writer is never written to")
///         },
///     )?;
///     assert_eq!(
///         stopped,
///         Flow::DownstreamClosed,
///         "stop-at-close keeps the loop stopped for the caller to release",
///     );
///     assert_eq!(
///         stopping.total_written(),
///         2,
///         "a stopped loop adds no bytes after the close",
///     );
///     Ok(())
/// }
/// ```
mod pump_machine;

#[cfg(target_os = "linux")]
mod splice;

#[cfg(all(test, unix))]
mod test_support;

#[cfg(all(test, unix))]
mod tracing_capture;

// Real descriptors and `fcntl`-based liveness observation are both out of
// reach under Miri's isolation, matching the other descriptor-backed modules.
#[cfg(all(test, unix, not(miri)))]
mod unix_tests;

mod utf8;
// Timing regressions are meaningless under Miri's interpreter and Kani's
// bounded symbolic execution, so both compile the module out.
#[cfg(all(test, not(miri), not(kani)))]
mod utf8_scaling_tests;

#[cfg(windows)]
mod windows_crt_consume;

#[cfg(all(test, windows))]
mod windows_tests;

pub use consume::consume_stream;
// Only the unix-gated test modules drive the platform entry point directly,
// and their imports of it are compiled out under Miri; either way the
// re-export would be an unused import under `-D warnings`.
#[cfg(all(test, unix, not(miri)))]
pub(crate) use consume::consume_stream_files;
// The Windows CRT adapter and the crate's tests are the only callers; an
// unconditional re-export would be an unused import on unix under
// `-D warnings`.
#[cfg(any(test, windows))]
pub(crate) use consume::consume_with_reader;
// Only the crate's tests drive the deliberately capped retry path.
#[cfg(test)]
pub(crate) use consume::consume_with_reader_capped;
#[cfg(unix)]
use cuprum_native_io::{AsStream, OwnedStream};
#[cfg(windows)]
use cuprum_native_io::{SynchronousBorrowedStream, SynchronousOwnedStream};
pub use errors::{PumpError, PumpSummary};
use io_utils::{classify_write, operation_span, read_stream};
use pump_machine::{Flow, PumpState, TransferMode, WriteEvent, advance_with};
#[cfg(windows)]
pub use windows_crt_consume::consume_crt_stream;

/// Maximum accepted stream buffer size, in bytes (1 GiB).
///
/// This guards against absurd allocations from a bad `buffer_size` while
/// comfortably exceeding any realistic transfer buffer — the default is
/// 64 KiB and even multi-megabyte buffers stay far below this cap.
const MAX_BUFFER_SIZE: usize = 1 << 30;

/// Configure generated tests for Miri's isolated interpreter.
#[cfg(test)]
pub(crate) fn miri_proptest_config() -> proptest::test_runner::Config {
    #[cfg(miri)]
    {
        // Miri exposes no working directory under isolation. Keep generated
        // inputs small and avoid proptest's failure-persistence filesystem path;
        // this changes test runtime only, not any Miri undefined-behaviour check.
        proptest::test_runner::Config {
            cases: 16,
            failure_persistence: None,
            ..proptest::test_runner::Config::default()
        }
    }

    #[cfg(not(miri))]
    {
        proptest::test_runner::Config::default()
    }
}

/// Validate and convert a raw `buffer_size` into a bounded `usize`.
///
/// This is the pure decision core behind [`validate_buffer_size`]: it takes no
/// Python state and returns a stable, message-carrying error so it can be
/// property tested directly.
///
/// # Errors
/// Returns a stable error message when `buffer_size` is non-positive, overflows
/// `usize` on the target platform, or exceeds [`MAX_BUFFER_SIZE`].
fn checked_buffer_size(buffer_size: i64) -> Result<usize, &'static str> {
    if buffer_size <= 0 {
        return Err("buffer_size must be greater than zero");
    }
    let size = usize::try_from(buffer_size).map_err(|_| "buffer_size is too large")?;
    if size > MAX_BUFFER_SIZE {
        return Err("buffer_size exceeds the maximum permitted size");
    }
    Ok(size)
}

/// Validated positive buffer allocation size, capped at 1 GiB.
#[derive(Clone, Copy, Debug)]
pub struct BufferSize(usize);

impl BufferSize {
    /// Validate a buffer size supplied by the integration layer.
    ///
    /// # Errors
    /// Rejects non-positive sizes and sizes above the allocation cap.
    pub fn new(size: i64) -> Result<Self, &'static str> { checked_buffer_size(size).map(Self) }

    const fn value(self) -> usize { self.0 }
}

/// Pump from a borrowed reader, consuming the uniquely owned writer.
///
/// The writer drops on success, error, and unwind. The reader's owner must
/// outlive this borrow and remains responsible for closing it.
///
/// A downstream close does not stop the transfer: the reader is drained to
/// end of input, and the summary does not report a close
/// (`downstream_closed` is `false`). That is this entry point's established
/// contract: callers rely on it to consume the source whatever the destination
/// does. A pipeline hop, which must release a still-writing producer instead,
/// uses [`pump_pipeline_stream`].
///
/// # Errors
/// Returns a semantic I/O, buffer-range, or accounting failure.
#[cfg(unix)]
pub fn pump_stream(
    reader: &impl AsStream,
    writer: OwnedStream,
    buffer_size: BufferSize,
) -> Result<PumpSummary, PumpError> {
    pump_stream_with_mode(reader, writer, buffer_size, TransferMode::DrainToEof)
}

/// Pump one Unix stream with an explicit post-close transfer mode.
#[cfg(unix)]
fn pump_stream_with_mode(
    reader: &impl AsStream,
    writer: OwnedStream,
    buffer_size: BufferSize,
    mode: TransferMode,
) -> Result<PumpSummary, PumpError> {
    cuprum_native_io::with_owned_writer(reader, writer, |source, sink| {
        pump_stream_files(source, sink, buffer_size, mode)
    })
}

/// Pump one pipeline hop, stopping when the downstream stops reading.
///
/// This is the pipeline contract rather than the standalone one: once a write
/// finds the downstream reader gone the transfer ends, because continuing to
/// read would keep the upstream read end open for as long as the producer
/// writes. The summary reports `downstream_closed`, and the caller releases
/// the reader it still owns so the producer meets a broken pipe.
///
/// Reach for [`pump_stream`] instead when the source must be consumed to end
/// of input regardless of the destination.
///
/// # Errors
/// Returns a semantic I/O, buffer-range, or accounting failure.
#[cfg(unix)]
pub fn pump_pipeline_stream(
    reader: &impl AsStream,
    writer: OwnedStream,
    buffer_size: BufferSize,
) -> Result<PumpSummary, PumpError> {
    pump_stream_with_mode(reader, writer, buffer_size, TransferMode::StopAtClose)
}

/// Pump from a synchronous Windows reader, consuming the synchronous writer.
///
/// The writer drops on success, error, and unwind. The reader's owner must
/// outlive this borrow and remains responsible for closing it.
///
/// A downstream close does not stop the transfer and the summary does not
/// report one; the reader is drained to end of input, as on Unix. See
/// [`pump_stream`]'s Unix form.
///
/// # Errors
/// Returns a semantic I/O, buffer-range, or accounting failure.
#[cfg(windows)]
pub fn pump_stream(
    reader: SynchronousBorrowedStream<'_>,
    writer: SynchronousOwnedStream,
    buffer_size: BufferSize,
) -> Result<PumpSummary, PumpError> {
    pump_stream_with_mode(reader, writer, buffer_size, TransferMode::DrainToEof)
}

// @codescene(disable:"Code Duplication") This Windows adapter mirrors the Unix adapter to preserve
// its capability-typed stream contract; both forward to the shared transfer mode.
/// Pump one Windows stream with an explicit post-close transfer mode.
#[cfg(windows)]
fn pump_stream_with_mode(
    reader: SynchronousBorrowedStream<'_>,
    writer: SynchronousOwnedStream,
    buffer_size: BufferSize,
    mode: TransferMode,
) -> Result<PumpSummary, PumpError> {
    cuprum_native_io::with_owned_writer(&reader, writer, |source, sink| {
        pump_stream_files(*source, sink.as_synchronous_borrowed(), buffer_size, mode)
    })
}

/// Pump one pipeline hop on Windows, stopping when the downstream hangs up.
///
/// The pipeline contract described on [`pump_pipeline_stream`]'s Unix form
/// applies unchanged; see [`pump_stream`]'s Windows form for the draining
/// standalone contract.
///
/// # Errors
/// Returns a semantic I/O, buffer-range, or accounting failure.
#[cfg(windows)]
pub fn pump_pipeline_stream(
    reader: SynchronousBorrowedStream<'_>,
    writer: SynchronousOwnedStream,
    buffer_size: BufferSize,
) -> Result<PumpSummary, PumpError> {
    pump_stream_with_mode(reader, writer, buffer_size, TransferMode::StopAtClose)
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
    if let Some(result) = splice::try_splice_pump(reader, writer, buffer_size.value(), mode) {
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
fn pump_stream_files_readwrite(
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
    io_utils::reset_retry_counters();

    let mut buffer = buffer::allocate_buffer(buffer_size.value())?;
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
    span.record("read_retries", io_utils::read_retry_count());
    span.record("write_retries", io_utils::write_retry_count());
    Ok(summary)
}
