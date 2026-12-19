//! Contain the Python stream exports and their generated `PyO3` wrappers.

use cuprum_streams::PumpSummary;

use super::{
    BufferSize,
    PumpError,
    PyErr,
    PyResult,
    Python,
    ReaderFd,
    RustStreamError,
    consume_stream,
    convert_fd,
    pump_pipeline_stream,
    pump_stream,
    pyfunction,
    validate_buffer_size,
};

/// Run a prepared stream operation after validating its buffer size.
///
/// Keep the common `PyO3` boundary behaviour in one place: validate the
/// Python argument, prepare descriptor ownership, release the GIL for I/O,
/// and convert the typed boundary error into the exported Python exception.
///
/// The inner closure performs the existing sequence and yields the typed
/// error, so the one conversion below happens exactly once and after the GIL
/// has been reacquired. The detached operation itself keeps its `PumpError`
/// result: it outlives the argument checks and has no business knowing about
/// them, so only its error is classified on the way out.
fn run_stream_operation<T, Operation>(
    py: Python<'_>,
    reader_fd: i64,
    buffer_size: i64,
    prepare_operation: impl FnOnce() -> Result<Operation, RustStreamError>,
) -> PyResult<T>
where
    T: Send,
    Operation: FnOnce(ReaderFd, BufferSize) -> Result<T, PumpError> + Send,
{
    let result: Result<T, RustStreamError> = (|| {
        let validated_buffer_size = validate_buffer_size(buffer_size)?;
        let reader = ReaderFd(convert_fd(reader_fd)?);
        let operation = prepare_operation()?;
        py.detach(move || operation(reader, validated_buffer_size))
            .map_err(RustStreamError::Stream)
    })();
    result.map_err(PyErr::from)
}

/// Pump bytes between file descriptors outside the GIL.
///
/// Returns the transferred byte count and drains the reader to end of input
/// after a downstream close, which is this standalone entry point's
/// established contract: a caller relies on it to consume the source whatever
/// the destination does. An inter-stage pipeline hop uses
/// [`rust_pump_pipeline_stream`] instead, because it must release a
/// still-writing producer rather than hold the read end open.
///
/// # Parameters
/// - `reader_fd`: File descriptor for the upstream stdout.
/// - `writer_fd`: File descriptor for the downstream stdin.
/// - `buffer_size`: Size of the internal transfer buffer in bytes.
///
/// # Errors
/// Returns a Python `ValueError` for invalid buffer sizes and `OSError` for
/// I/O failures.
#[pyfunction]
#[pyo3(signature = (reader_fd, writer_fd, buffer_size = 65536))]
pub(super) fn rust_pump_stream(
    py: Python<'_>,
    reader_fd: i64,
    writer_fd: i64,
    buffer_size: i64,
) -> PyResult<u64> {
    run_pump(
        py,
        &PumpRequest {
            reader_fd,
            writer_fd,
            buffer_size,
        },
        |source, writer, size| pump_stream(source, writer, size),
    )
    .map(|summary| summary.bytes_written)
}

/// Pump one pipeline hop outside the GIL, stopping at a downstream close.
///
/// Returns `(bytes_written, downstream_closed)`. A downstream close ends the
/// transfer at once rather than draining the reader, so the coordinator that
/// still owns the reader can release it and a producer that keeps writing
/// meets a broken pipe. This is a private pipeline entry point: it exists so
/// the standalone [`rust_pump_stream`] can keep its draining contract.
///
/// # Parameters
/// - `reader_fd`: File descriptor for the upstream stdout.
/// - `writer_fd`: File descriptor for the downstream stdin.
/// - `buffer_size`: Size of the internal transfer buffer in bytes.
///
/// # Errors
/// Returns a Python `ValueError` for invalid buffer sizes and `OSError` for
/// I/O failures.
#[pyfunction]
#[pyo3(signature = (reader_fd, writer_fd, buffer_size = 65536))]
pub(super) fn rust_pump_pipeline_stream(
    py: Python<'_>,
    reader_fd: i64,
    writer_fd: i64,
    buffer_size: i64,
) -> PyResult<(u64, bool)> {
    run_pump(
        py,
        &PumpRequest {
            reader_fd,
            writer_fd,
            buffer_size,
        },
        |source, writer, size| pump_pipeline_stream(source, writer, size),
    )
    .map(|summary| (summary.bytes_written, summary.downstream_closed))
}

/// Descriptor arguments shared by both Python pump entry points.
struct PumpRequest {
    reader_fd: i64,
    writer_fd: i64,
    buffer_size: i64,
}

/// Share the descriptor hand-off and GIL release between both pump entry points.
fn run_pump(
    py: Python<'_>,
    request: &PumpRequest,
    pump: impl FnOnce(
        &cuprum_native_io::BorrowedStream<'_>,
        cuprum_native_io::OwnedStream,
        BufferSize,
    ) -> Result<PumpSummary, PumpError>
    + Send
    + 'static,
) -> PyResult<PumpSummary> {
    let reader_fd = request.reader_fd;
    let writer_fd = request.writer_fd;
    let buffer_size = request.buffer_size;
    run_stream_operation(py, reader_fd, buffer_size, || {
        let writer_raw: super::PlatformFd = convert_fd(writer_fd)?;
        // SAFETY: `_streams_rs` transfers its duplicate exactly once.
        // Python retains no owner after this hand-off; see the boundary
        // contract for direct native callers and submission rollback.
        let writer = unsafe { cuprum_native_io::adopt_writer(writer_raw) };
        Ok(move |reader: ReaderFd, validated_buffer_size| {
            // SAFETY: Python keeps the paused reader transport alive until
            // the worker and cleanup finish, including cancellation. On
            // Unix, the borrow only lasts for this synchronous operation.
            let source = unsafe { cuprum_native_io::borrow_reader(reader.0) };
            pump(&source, writer, validated_buffer_size)
        })
    })
}

/// Consume a stream and decode it as UTF-8 with replacement semantics.
///
/// This helper always uses UTF-8 and replaces invalid sequences with the
/// Unicode replacement character.
///
/// # Parameters
/// - `reader_fd`: File descriptor to read from.
/// - `buffer_size`: Size of the internal read buffer in bytes.
///
/// # Returns
/// The decoded stream content.
///
/// # Errors
/// Returns a Python `ValueError` for invalid arguments and `OSError` for
/// I/O failures.
#[pyfunction]
#[pyo3(signature = (reader_fd, buffer_size = 65536))]
pub(super) fn rust_consume_stream(
    py: Python<'_>,
    reader_fd: i64,
    buffer_size: i64,
) -> PyResult<String> {
    run_stream_operation(py, reader_fd, buffer_size, || {
        Ok(|reader: ReaderFd, size| {
            // SAFETY: the Python consume caller retains its reader throughout
            // this synchronous native call, including the GIL-free interval.
            let source = unsafe { cuprum_native_io::borrow_reader(reader.0) };
            consume_stream(&source, size)
        })
    })
}
