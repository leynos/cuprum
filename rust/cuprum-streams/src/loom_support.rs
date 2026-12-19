//! Loom-only bridge to the production pump transition machine.
//!
//! The lifecycle model belongs to the Python integration crate, but its I/O
//! outcomes must drive the same private state machine as production pumping.

use crate::pump_machine::{Flow, PumpState, TransferMode, WriteEvent, advance_with};

/// Advance the production machine in the pipeline's stop-at-close mode.
///
/// The Loom model's `DownstreamClosed` outcome is the pipeline hop stopping at
/// an early close, so the model must exercise `StopAtClose` rather than the
/// standalone pump's draining default.
fn advance<E>(
    state: &mut PumpState,
    read_len: usize,
    write_once: impl FnOnce() -> Result<WriteEvent, E>,
) -> Result<Flow, E> {
    advance_with(state, read_len, TransferMode::StopAtClose, write_once)
}

/// Exercise the production transition sequence for successful native I/O.
pub fn drive_successful_pump() {
    let mut pump = PumpState::start();
    let outcome = advance(&mut pump, 1, || {
        Ok::<WriteEvent, ()>(WriteEvent::Complete { bytes: 1 })
    });
    assert!(outcome.is_ok(), "a completed write must advance the pump");
    assert_eq!(
        pump.total_written(),
        1,
        "the completed write must add bytes"
    );
    assert!(
        pump.writer_open(),
        "a completed write keeps the writer open"
    );
    let eof = advance(&mut pump, 0, || -> Result<WriteEvent, ()> {
        unreachable!("EOF never writes")
    });
    assert!(eof.is_ok(), "EOF must stop the pump without a write");
    assert_eq!(pump.total_written(), 1, "EOF must not add bytes");
    assert!(pump.writer_open(), "EOF must not close the writer");
}

/// Exercise the production transition sequence for a downstream close.
pub fn drive_downstream_close() {
    let mut pump = PumpState::start();
    let outcome = advance(&mut pump, 1, || {
        Ok::<WriteEvent, ()>(WriteEvent::Closed { bytes: 0 })
    });
    assert!(outcome.is_ok(), "a downstream close is a non-fatal outcome");
    assert_eq!(
        outcome.ok(),
        Some(Flow::DownstreamClosed),
        "the latching write must stop the loop"
    );
    assert_eq!(pump.total_written(), 0, "a closed writer accepts no bytes");
    assert!(
        !pump.writer_open(),
        "downstream close must latch the writer shut"
    );
    let stopped = advance(&mut pump, 1, || -> Result<WriteEvent, ()> {
        unreachable!("a closed writer is never written to")
    });
    assert_eq!(
        stopped.ok(),
        Some(Flow::DownstreamClosed),
        "a closed writer must keep the loop stopped, not drain it"
    );
    assert_eq!(pump.total_written(), 0, "a stopped loop must not add bytes");
    assert!(
        !pump.writer_open(),
        "a stopped loop must not reopen the writer"
    );
    let eof = advance(&mut pump, 0, || -> Result<WriteEvent, ()> {
        unreachable!("EOF never writes")
    });
    assert_eq!(
        eof.ok(),
        Some(Flow::Stop),
        "a zero-length read reports end of input even with a closed writer"
    );
    assert_eq!(pump.total_written(), 0, "EOF must not add bytes");
    assert!(!pump.writer_open(), "EOF must not reopen the writer");
}

/// Exercise the production transition sequence for a terminal native failure.
pub fn drive_failed_pump() {
    let mut pump = PumpState::start();
    let outcome = advance(&mut pump, 1, || Err::<WriteEvent, ()>(()));
    assert!(outcome.is_err(), "a native failure must propagate");
    assert_eq!(pump.total_written(), 0, "a failed write must not add bytes");
    assert!(
        pump.writer_open(),
        "a failed write must not latch the writer shut"
    );
}
