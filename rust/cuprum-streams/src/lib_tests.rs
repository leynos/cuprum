//! Tests for the borrowed file-descriptor ownership contract.

use rstest::rstest;
use tracing::Level;

#[cfg(not(miri))]
use crate::{
    BufferSize,
    consume_stream_files,
    io_utils::classify_write,
    pump_machine::{TransferMode, WriteEvent},
    test_support::{make_pipe, read_all_from, run_pump_with_open_writer, unwrap_ok, write_all_to},
    transfer::pump_stream_files_readwrite,
};
use crate::{
    buffer::ALLOCATION_FAILED_CATEGORY,
    errors::{PumpError, PumpSummary},
    io_utils::operation_span,
    tracing_capture::capture,
};

/// Consuming a pipe records its byte total and zero read retries in the span.
#[rstest]
#[cfg(not(miri))]
fn consume_records_total_bytes_and_retries_on_span() {
    let (read_end, write_end) = crate::test_support::unwrap_ok(make_pipe());
    let payload = b"boundary-check-payload";
    crate::test_support::unwrap_ok(write_all_to(&write_end, payload));
    // Close the write end so the read loop reaches EOF and terminates.
    drop(write_end);

    let reader = read_end;
    let expected = std::str::from_utf8(payload).unwrap_or("");
    let captured = capture(Level::INFO, || {
        match consume_stream_files(&reader, BufferSize(64)) {
            Ok(text) => assert_eq!(text, expected, "consume must decode the exact payload"),
            Err(err) => panic!("consume over a closed pipe failed: {err:?}"),
        }
    });

    // The completion `span.record` calls must surface the real byte total and
    // the (zero) retry count; removing or miscounting either fails here.
    assert_eq!(
        captured
            .span_field("consume_stream", "total_bytes")
            .as_deref(),
        Some(payload.len().to_string().as_str()),
        "the consume span must record the total bytes read",
    );
    assert_eq!(
        captured
            .span_field("consume_stream", "read_retries")
            .as_deref(),
        Some("0"),
        "no interruptions occurred, so read_retries must record as 0",
    );
}

/// The pump records completion fields even when its span filter allows errors.
#[rstest]
#[cfg(not(miri))]
fn pump_records_span_fields_under_error_filter() {
    // Source pipe: the payload the pump reads. Sink pipe: where it writes.
    let (source_read, source_write) = crate::test_support::unwrap_ok(make_pipe());
    let (sink_read, sink_write) = crate::test_support::unwrap_ok(make_pipe());
    let payload = b"pump-span-check";
    crate::test_support::unwrap_ok(write_all_to(&source_write, payload));
    // Close the source's write end so the read loop reaches EOF.
    drop(source_write);

    let reader = source_read;
    let writer = sink_write;
    let captured = capture(Level::ERROR, || {
        match pump_stream_files_readwrite(
            &reader,
            &writer,
            BufferSize(64),
            TransferMode::StopAtClose,
        ) {
            Ok(summary) => assert_eq!(
                summary.bytes_written,
                u64::try_from(payload.len()).unwrap_or(u64::MAX),
                "the pump must count every delivered byte",
            ),
            Err(err) => panic!("pump over pipes failed: {err:?}"),
        }
    });
    // Close the write end, then confirm the sink received exactly the source
    // payload — a data oracle so same-length corruption cannot pass.
    drop(writer);
    assert_eq!(
        crate::test_support::unwrap_ok(read_all_from(&sink_read)).as_slice(),
        &payload[..],
        "the pump must deliver the source bytes unchanged to the sink",
    );

    // The pump completion `span.record` calls must surface the real byte total
    // and the (zero) retry counts even under an ERROR-only filter, where the
    // `error_span!` span still applies; removing any of them fails here.
    assert_eq!(
        captured
            .span_field("pump_stream_readwrite", "total_bytes")
            .as_deref(),
        Some(payload.len().to_string().as_str()),
        "the pump span must record the total bytes written",
    );
    assert_eq!(
        captured
            .span_field("pump_stream_readwrite", "read_retries")
            .as_deref(),
        Some("0"),
        "no interruptions occurred, so read_retries must record as 0",
    );
    assert_eq!(
        captured
            .span_field("pump_stream_readwrite", "write_retries")
            .as_deref(),
        Some("0"),
        "no interruptions occurred, so write_retries must record as 0",
    );
}

/// A refused scratch allocation emits a bounded, categorized `error` event.
///
/// Captured at `ERROR` level, exactly the filter a production subscriber is
/// most likely to run: an event that needed a finer level to be seen would
/// have diagnostic value that depends on configuration.
#[rstest]
fn allocation_failure_reports_a_bounded_category_event() {
    let captured = capture(Level::ERROR, || {
        let span = operation_span("miri_allocation_failure", usize::MAX);
        let _guard = span.enter();
        match crate::buffer::allocate_buffer(usize::MAX) {
            Ok(buffer) => panic!(
                "an unallocatable buffer must fail, got {} bytes",
                buffer.len()
            ),
            Err(error) => assert!(
                matches!(error, PumpError::BufferAllocationFailed),
                "the refusal must surface as the typed error, got {error:?}",
            ),
        }
    });

    assert!(
        captured.event_matches(
            Level::ERROR,
            "scratch buffer allocation refused",
            &[
                ("error_category", ALLOCATION_FAILED_CATEGORY),
                // The request cannot be rounded up past the top of the range,
                // so the bucket reports the request itself: an exact, bounded
                // value, never an allocator internal.
                ("buffer_size", &usize::MAX.to_string()),
                // The platform field matches the I/O seam events, so an
                // embedding application filters every stream event alike.
                ("platform", "unix"),
            ],
        ),
        "a refused allocation must emit its stable category and bounded buffer size at error level",
    );
    assert_eq!(
        captured
            .span_field("miri_allocation_failure", "buffer_size")
            .as_deref(),
        Some(usize::MAX.to_string().as_str()),
        "the Miri-compatible allocation path must retain its production span",
    );
}

/// The pump's allocation failure keeps the operation span's context.
#[rstest]
#[cfg(not(miri))]
fn allocation_failure_inside_the_pump_span_keeps_its_context() {
    // The realistic wiring: `pump_stream_files_readwrite` enters its operation
    // span before allocating, so the event is emitted inside that span and
    // inherits the operation context even under an ERROR-only filter.
    let (reader, _reader_writer) = unwrap_ok(make_pipe());
    let (_sink_reader, writer) = unwrap_ok(make_pipe());
    let captured = capture(Level::ERROR, || {
        match pump_stream_files_readwrite(
            &reader,
            &writer,
            BufferSize(usize::MAX),
            TransferMode::StopAtClose,
        ) {
            Ok(summary) => panic!(
                "an unallocatable buffer must fail the pump, moved {}",
                summary.bytes_written
            ),
            Err(error) => assert!(
                matches!(error, PumpError::BufferAllocationFailed),
                "the pump must propagate the allocation failure, got {error:?}",
            ),
        }
    });

    assert!(
        captured.event_matches(
            Level::ERROR,
            "scratch buffer allocation refused",
            &[("error_category", ALLOCATION_FAILED_CATEGORY)],
        ),
        "the allocation event must fire from the pump with its stable category",
    );
    assert_eq!(
        captured
            .span_field("pump_stream_readwrite", "operation")
            .as_deref(),
        Some("pump_stream_readwrite"),
        "the event must sit inside the pump's operation span",
    );
}

/// A successful write is classified with the number of bytes delivered.
#[rstest]
#[cfg(not(miri))]
fn classify_write_reports_a_completed_write() {
    let (read_end, write_end) = crate::test_support::unwrap_ok(make_pipe());

    let event = match classify_write(&write_end, b"chunk") {
        Ok(event) => event,
        Err(err) => panic!("write to an open pipe failed: {err:?}"),
    };

    assert_eq!(event, WriteEvent::Complete { bytes: 5 });
    // Keep the read end open until after the write so the pipe never breaks.
    drop(read_end);
}

/// A fatal write error is returned instead of being treated as a closed writer.
#[rstest]
#[cfg(not(miri))]
fn classify_write_propagates_a_fatal_error() {
    // Writing to the read end of a pipe is a fatal `EBADF`, which must
    // propagate rather than latch the writer closed.
    let (read_end, _write_end) = crate::test_support::unwrap_ok(make_pipe());

    match classify_write(&read_end, b"chunk") {
        Ok(event) => panic!("expected a fatal write error, got {event:?}"),
        Err(err) => assert!(matches!(err, PumpError::Io(_))),
    }
}

/// A broken writer stops the pump and leaves the reader for the caller.
#[rstest]
#[cfg(not(miri))]
fn pump_stops_the_reader_after_the_writer_breaks() {
    // The downstream stage hangs up before the pump writes anything, which is
    // the real-world `head`-style early exit. The loop must latch the writer
    // closed, stop, and report the close with the bytes that actually reached
    // the sink — none, here. It must not keep draining: the caller releases
    // the upstream reader, which is what lets a still-writing producer fail.
    let (source_read, source_write) = crate::test_support::unwrap_ok(make_pipe());
    let (sink_read, sink_write) = crate::test_support::unwrap_ok(make_pipe());
    let payload = b"payload-written-after-the-downstream-hangs-up";
    crate::test_support::unwrap_ok(write_all_to(&source_write, payload));
    // Keep the source's write end open: the pump must stop on the broken sink,
    // not because the source reached end of input.
    drop(sink_read);

    let reader = source_read;
    let writer = sink_write;
    // A small buffer would have forced several read iterations, so a transfer
    // that kept reading would consume the payload rather than leave it.
    let ((outcome_summary, pump_capture, returned_reader), returned_source_write) =
        run_pump_with_open_writer(source_write, move || {
            let mut pumped = None;
            let capture_guard = capture(Level::DEBUG, || {
                pumped = Some(
                    match pump_stream_files_readwrite(
                        &reader,
                        &writer,
                        BufferSize(8),
                        TransferMode::StopAtClose,
                    ) {
                        Ok(delivered) => delivered,
                        Err(err) => {
                            panic!("a broken downstream pipe must not fail the pump: {err:?}")
                        }
                    },
                );
            });
            let Some(resolved_summary) = pumped else {
                panic!("the pump must run inside the capture closure");
            };
            (resolved_summary, capture_guard, reader)
        });

    assert_eq!(
        outcome_summary,
        PumpSummary {
            bytes_written: 0,
            downstream_closed: true,
        },
        "no bytes reach a downstream that hung up, and the close must be reported",
    );

    // The latch closing is an operational event, not just internal state: the
    // splice path reports it, so the read/write fallback must too, or the same
    // hang-up is diagnosable on one path and silent on the other.
    assert!(
        pump_capture.event_matches(
            Level::DEBUG,
            "downstream closed; stopping transfer",
            &[("bytes_transferred", "0")],
        ),
        "the writer-close latch must report the hang-up by name, with the zero byte total that \
         reached the hung-up downstream",
    );

    // The pump stopped after the one chunk it read before the write failed, so
    // the reader holds the rest of the payload. Close the source's write end
    // first, or reading to EOF would block on a pipe that still has a writer.
    // A pump that drained instead of stopping would have consumed the whole
    // payload, leaving nothing here — and, with the write end held open during
    // the pump, would have blocked outright.
    drop(returned_source_write);
    let leftover = crate::test_support::unwrap_ok(read_all_from(&returned_reader));
    assert!(
        !leftover.is_empty() && payload.ends_with(&leftover),
        concat!(
            "the pump must stop short of end of input, leaving the unread tail; ",
            "leftover {} bytes of a {}-byte payload",
        ),
        leftover.len(),
        payload.len(),
    );
}

/// A standalone draining pump consumes the reader after a broken writer.
///
/// The read/write loop must keep reading after the write latches closed when
/// the transfer mode is `DrainToEof`: with a still-open source writer, stopping
/// early would leave the tail unread and keep the upstream producer blocked on
/// a full pipe.
#[rstest]
#[cfg(not(miri))]
fn pump_drains_the_reader_after_the_writer_breaks() {
    let (source_read, source_write) = crate::test_support::unwrap_ok(make_pipe());
    let (sink_read, sink_write) = crate::test_support::unwrap_ok(make_pipe());
    let payload = b"payload-written-after-the-downstream-hangs-up";
    crate::test_support::unwrap_ok(write_all_to(&source_write, payload));
    // Close the source so the draining loop reaches EOF after the failed write.
    drop(source_write);
    drop(sink_read);

    let reader = source_read;
    let writer = sink_write;
    let mut pumped = None;
    let captured = capture(Level::DEBUG, || {
        pumped = Some(
            match pump_stream_files_readwrite(
                &reader,
                &writer,
                BufferSize(8),
                TransferMode::DrainToEof,
            ) {
                Ok(summary) => summary,
                Err(err) => panic!("a broken downstream pipe must not fail the pump: {err:?}"),
            },
        );
    });
    let Some(summary) = pumped else {
        panic!("the pump must run inside the capture closure");
    };

    assert_eq!(
        summary,
        PumpSummary {
            bytes_written: 0,
            downstream_closed: false,
        },
        "a draining pump reports no stop-at-close verdict",
    );
    assert!(
        captured.event_matches(
            Level::DEBUG,
            "broken pipe; draining reader",
            &[("bytes_transferred", "0")],
        ),
        "the draining mode must report the broken pipe by name",
    );

    let leftover = crate::test_support::unwrap_ok(read_all_from(&reader));
    assert!(
        leftover.is_empty(),
        "the draining pump must consume the source to end of input, leaving {} bytes",
        leftover.len(),
    );
}
