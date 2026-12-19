//! Behavioural tests for the unified splice loop and its EINTR-correct retry:
//! full transfer between pipes, fallback signalling for unsupported descriptor
//! types, and a downstream close that stops the transfer rather than draining.

use std::io;
#[cfg(not(miri))]
use std::{io::Write, os::fd::OwnedFd};

use proptest::prelude::*;
#[cfg(not(miri))]
use rstest::fixture;
use rstest::rstest;
#[cfg(not(miri))]
use tempfile::NamedTempFile;

#[cfg(not(miri))]
use super::try_splice_pump;
use super::{accumulate_splices, splice_once_with};
#[cfg(not(miri))]
use crate::test_support::{make_pipe, read_all_from, run_pump_with_open_writer, write_all_to};
use crate::{
    errors::{PumpError, PumpSummary},
    pump_machine::TransferMode,
    test_support::unwrap_ok,
};

/// A connected `pipe(2)` pair: `(read_end, write_end)`.
#[cfg(not(miri))]
type PipePair = (OwnedFd, OwnedFd);

/// A `pipe(2)` pair as an [`rstest`] fixture wrapping
/// [`crate::test_support::make_pipe`].
///
/// Exposing the shared pipe setup as a fixture keeps its construction in
/// one place; tests needing several independent pipes request it once per
/// `#[from(pipe)]` parameter.
// `fn_single_line` in rustfmt 1.9.0-nightly turns this rstest fixture into a
// form that triggers `unused_braces` under Rust 1.87. Remove this skip when
// that formatter/rstest combination compiles the configured profile cleanly.
#[cfg(not(miri))]
#[rustfmt::skip]
#[fixture]
fn pipe() -> io::Result<PipePair> {
    make_pipe()
}

/// A pipe payload reaches the sink intact through the splice loop.
#[rstest]
#[cfg_attr(
    miri,
    ignore = "Miri cannot execute unshimmed libc::splice on real descriptors"
)]
#[cfg(not(miri))]
fn splice_transfers_all_bytes_between_pipes(
    #[from(pipe)] source_result: io::Result<PipePair>,
    #[from(pipe)] sink_result: io::Result<PipePair>,
) {
    let (source_read, source_write) = unwrap_ok(source_result);
    let (sink_read, sink_write) = unwrap_ok(sink_result);
    let payload = b"unified splice loop payload";

    unwrap_ok(write_all_to(&source_write, payload));
    drop(source_write); // EOF for the splice loop.

    let outcome = try_splice_pump(&source_read, &sink_write, 4096, TransferMode::StopAtClose);
    drop(sink_write); // EOF for the verification read.

    let expected_len = unwrap_ok(u64::try_from(payload.len()));
    match outcome {
        Some(Ok(summary)) => {
            assert_eq!(
                summary,
                PumpSummary {
                    bytes_written: expected_len,
                    downstream_closed: false,
                },
                "a clean EOF transfer must count every byte and report no close",
            );
        }
        other => panic!("expected Some(Ok(_)) from pipe splice, got {other:?}"),
    }
    let collected = unwrap_ok(read_all_from(&sink_read));
    assert_eq!(collected, payload);
}

#[rstest]
#[cfg_attr(
    miri,
    ignore = "Miri cannot execute unshimmed libc::splice on real descriptors"
)]
#[cfg(not(miri))]
fn unsupported_descriptors_signal_fallback() {
    // Unique temp files avoid name collisions between concurrent test
    // runs; each `NamedTempFile` removes itself on drop, so a mid-test
    // panic leaves nothing behind.
    let mut reader_file = unwrap_ok(NamedTempFile::new());
    let writer_file = unwrap_ok(NamedTempFile::new());
    unwrap_ok(reader_file.write_all(b"file payload"));
    // `reopen()` hands back an independent descriptor to the same inode,
    // verified against replacement, rather than a racy path lookup.
    let reader = OwnedFd::from(unwrap_ok(reader_file.reopen()));
    let writer = OwnedFd::from(unwrap_ok(writer_file.reopen()));

    // Two regular files cannot splice; the first call must signal the
    // read/write fallback rather than erroring.
    let outcome = try_splice_pump(&reader, &writer, 4096, TransferMode::StopAtClose);
    assert!(
        outcome.is_none(),
        "expected fallback signal, got {outcome:?}"
    );
}

/// A broken sink stops the transfer, reports zero delivered bytes, and leaves
/// the source readable so the caller can release it.
#[rstest]
#[cfg_attr(
    miri,
    ignore = "Miri cannot execute unshimmed libc::splice on real descriptors"
)]
#[cfg(not(miri))]
fn broken_pipe_stops_reader_and_reports_the_close(
    #[from(pipe)] source_result: io::Result<PipePair>,
    #[from(pipe)] sink_result: io::Result<PipePair>,
) {
    let (source_read, source_write) = unwrap_ok(source_result);
    let (sink_read, sink_write) = unwrap_ok(sink_result);
    let payload = b"bytes that can no longer be delivered";

    unwrap_ok(write_all_to(&source_write, payload));
    // Keep the source's write end open: the pump must stop on the broken sink,
    // not because the source reached EOF.
    drop(sink_read); // Break the downstream pipe before pumping.

    let ((splice_outcome, returned_source_read), returned_source_write) =
        run_pump_with_open_writer(source_write, move || {
            let pump_outcome =
                try_splice_pump(&source_read, &sink_write, 4096, TransferMode::StopAtClose);
            (pump_outcome, source_read)
        });
    let summary = match splice_outcome {
        Some(Ok(summary)) => summary,
        other => panic!("expected Some(Ok(summary)) after a broken pipe, got {other:?}"),
    };

    assert_eq!(
        summary,
        PumpSummary {
            bytes_written: 0,
            downstream_closed: true,
        },
        "a broken sink must be reported as a downstream close with no bytes delivered",
    );

    // The pump must NOT have drained the source: the payload, or the tail of
    // it after the one failing splice, is still there for the caller to
    // release the reader against. Close the source's write end first, or
    // reading to EOF would block on a pipe that still has a writer alive.
    drop(returned_source_write);
    let leftover = unwrap_ok(read_all_from(&returned_source_read));
    assert!(
        !leftover.is_empty() && payload.ends_with(&leftover),
        "the pump must stop short of end of input, leaving the unread tail; leftover {} bytes of \
         a {}-byte payload",
        leftover.len(),
        payload.len(),
    );
}

#[rstest]
fn splice_once_retries_after_interruption() {
    // A signal delivered mid-transfer surfaces as `EINTR`; the syscall
    // wrapper must re-issue the splice rather than fail. Inject one
    // interruption, then a successful transfer, and confirm the retry.
    let mut attempts = 0_u8;

    let transferred = unwrap_ok(splice_once_with(|| {
        attempts = attempts.saturating_add(1);
        if attempts == 1 {
            return Err(io::Error::from(io::ErrorKind::Interrupted));
        }
        Ok(7)
    }));

    assert_eq!(transferred, 7);
    assert_eq!(attempts, 2);
}

proptest! {
    #![proptest_config(crate::miri_proptest_config())]

    /// Across any number of leading `EINTR`s and either terminal outcome,
    /// `splice_once_with` issues exactly one syscall per attempt and
    /// returns the first non-interrupted result. This exercises the retry
    /// state space the deterministic case above only samples at one point.
    #[test]
    fn splice_once_with_retries_through_interruptions(
        interruptions in 0_u32..64,
        terminal_ok in any::<bool>(),
    ) {
        let mut remaining = interruptions;
        let mut calls = 0_u32;

        let result = splice_once_with(|| {
            calls = calls.saturating_add(1);
            if remaining > 0 {
                remaining = remaining.saturating_sub(1);
                return Err(io::Error::from(io::ErrorKind::Interrupted));
            }
            if terminal_ok {
                Ok(7)
            } else {
                Err(io::Error::from(io::ErrorKind::BrokenPipe))
            }
        });

        prop_assert_eq!(calls, interruptions.saturating_add(1));
        match result {
            Ok(transferred) => {
                prop_assert!(terminal_ok);
                prop_assert_eq!(transferred, 7);
            }
            Err(err) => {
                prop_assert!(!terminal_ok);
                match err {
                    PumpError::Io(io_err) => {
                        prop_assert_eq!(io_err.kind(), io::ErrorKind::BrokenPipe);
                    }
                    other => {
                        prop_assert!(false, "expected BrokenPipe PumpError::Io, got {other:?}");
                    }
                }
            }
        }
    }
}

/// How a generated splice sequence ends, for the accumulation property.
#[derive(Debug, Clone, Copy)]
enum Terminal {
    /// `Ok(0)`: end of input.
    Eof,
    /// Non-fatal write error: the reader must be drained, bytes so far
    /// reported.
    BrokenPipe,
    /// Fatal error: propagate, no drain.
    Fatal,
}

proptest! {
    #![proptest_config(crate::miri_proptest_config())]

    /// The unified loop sums every `Ok(n)` before the terminal outcome,
    /// reports a broken pipe as a downstream close with the bytes so far,
    /// and propagates a fatal error. Covers the `Ok(0)` / `Ok(n)` /
    /// non-fatal / fatal transitions the production loop feeds from
    /// `splice_once`.
    #[test]
    fn accumulate_splices_sums_until_terminal(
        chunks in prop::collection::vec(1_u16..4096, 0..32),
        terminal in prop_oneof![
            Just(Terminal::Eof),
            Just(Terminal::BrokenPipe),
            Just(Terminal::Fatal),
        ],
    ) {
        let mut outcomes: Vec<Result<usize, PumpError>> =
            chunks.iter().map(|&n| Ok(usize::from(n))).collect();
        outcomes.push(match terminal {
            Terminal::Eof => Ok(0),
            Terminal::BrokenPipe => {
                Err(PumpError::from(io::Error::from(io::ErrorKind::BrokenPipe)))
            }
            Terminal::Fatal => {
                Err(PumpError::from(io::Error::from(io::ErrorKind::PermissionDenied)))
            }
        });

        let mut remaining = outcomes.into_iter();
        let first = remaining.next().unwrap_or(Ok(0));

        let result = accumulate_splices(first, || remaining.next().unwrap_or(Ok(0)), TransferMode::StopAtClose, || Ok(()));

        let expected_total: u64 = chunks.iter().map(|&n| u64::from(n)).sum();
        match terminal {
            Terminal::Eof => match result {
                Ok(summary) => prop_assert_eq!(
                    summary,
                    PumpSummary {
                        bytes_written: expected_total,
                        downstream_closed: false,
                    },
                    "EOF must count every byte and report no downstream close",
                ),
                Err(err) => prop_assert!(false, "unexpected error: {err:?}"),
            },
            Terminal::BrokenPipe => match result {
                Ok(summary) => prop_assert_eq!(
                    summary,
                    PumpSummary {
                        bytes_written: expected_total,
                        downstream_closed: true,
                    },
                    "a broken pipe must count the bytes so far and report the close",
                ),
                Err(err) => prop_assert!(false, "unexpected error: {err:?}"),
            },
            Terminal::Fatal => match result {
                Err(PumpError::Io(io_err)) => {
                    prop_assert_eq!(io_err.kind(), io::ErrorKind::PermissionDenied);
                }
                other => {
                    prop_assert!(false, "expected propagated PermissionDenied, got {other:?}");
                }
            },
        }
    }
}

#[cfg(target_pointer_width = "64")]
#[rstest]
fn accumulate_splices_reports_length_overflow() {
    // Two `usize::MAX` chunks sum past `u64::MAX` on 64-bit targets, so the
    // second accumulation exercises the `checked_add` overflow branch and must
    // surface `LengthOverflow` rather than silently capping the total.
    let outcomes: [Result<usize, PumpError>; 2] = [Ok(usize::MAX), Ok(usize::MAX)];
    let mut remaining = outcomes.into_iter();
    let first = remaining.next().unwrap_or(Ok(0));

    let result = accumulate_splices(
        first,
        || remaining.next().unwrap_or(Ok(0)),
        TransferMode::StopAtClose,
        || Ok(()),
    );

    assert!(
        matches!(result, Err(PumpError::LengthOverflow)),
        "expected LengthOverflow, got {result:?}"
    );
}
