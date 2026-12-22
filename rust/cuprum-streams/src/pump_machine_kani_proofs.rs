//! Bounded Kani proofs for the pure pump state machine.
//!
//! These proofs establish the invariants over symbolic `u64` byte counts with
//! saturating accounting and arbitrary starting states: the running total is
//! monotonic, the writer latch is sticky, a closed writer accrues no further
//! bytes and either stops or keeps draining according to the transfer mode,
//! and the stopping loop stops exactly on end of input or a downstream close.
//!
//! They exercise [`advance_with`](super::advance_with) rather than the private
//! `step`, because the shared transition policy is where the write
//! precondition lives. Proving `step` alone would establish nothing about a
//! closed writer: `advance_with` guards the write precondition before calling
//! `step`, and these proofs check that guard's observable effect. The narrowed
//! `Transition` type keeps internal combinations disciplined, but it does not
//! itself prevent code inside this module from constructing a variant; the
//! guard in `advance_with` is what enforces the precondition.
//!
//! Every proof reaches `advance_with` through [`drive`](super::drive), the
//! helper it shares with the proptest harness: `drive` supplies the write
//! closure and reports whether `advance_with` actually called it. Calling
//! `advance_with` directly here would let the proofs and the proptests drift
//! into driving the machine differently, and the "was the write invoked?"
//! observable — the one a dropped precondition would change without changing
//! the resulting state — would have to be rebuilt in each proof.
//!
//! The compile-fail doctests on the `mod pump_machine` declaration in `lib.rs`
//! pin external visibility: code outside the module can neither construct a
//! `Transition` nor name `step`, and those checks fail if either is widened.
//! They do not constrain code inside the module, so the guarantees proved here
//! are properties of `advance_with`'s guard and its callers' use of the
//! transition policy, not of type-level impossibility.

use super::{Flow, PumpState, TransferMode, WriteEvent, drive};

fn any_write() -> WriteEvent {
    let bytes: u64 = kani::any();
    if kani::any() {
        WriteEvent::Complete { bytes }
    } else {
        WriteEvent::Closed { bytes }
    }
}

#[kani::proof]
fn total_is_monotonic_across_a_step() {
    let mut state = PumpState::from_parts(kani::any(), kani::any());
    let before = state.total_written();
    drive(
        &mut state,
        kani::any(),
        TransferMode::StopAtClose,
        any_write(),
    );
    kani::assert(
        state.total_written() >= before,
        "the running total never decreases",
    );
}

#[kani::proof]
fn loop_stops_on_eof_or_a_downstream_close() {
    let mut state = PumpState::from_parts(kani::any(), kani::any());
    let read_len: usize = kani::any();
    let (flow, _) = drive(&mut state, read_len, TransferMode::StopAtClose, any_write());
    kani::assert(
        (flow != Flow::Continue) == (read_len == 0 || !state.writer_open()),
        "the loop stops exactly on end of input or a closed writer",
    );
    kani::assert(
        (flow == Flow::Stop) == (read_len == 0),
        "only a zero-length read reports end of input",
    );
    kani::assert(
        (flow == Flow::DownstreamClosed) == (read_len != 0 && !state.writer_open()),
        "a non-empty read stops for a downstream close iff the writer is closed",
    );
}

#[kani::proof]
fn closed_writer_stops_without_writing() {
    // Start from an already-closed writer with an arbitrary running total.
    let mut state = PumpState::from_parts(kani::any(), false);
    let before = state.total_written();
    let read_len: usize = kani::any();
    let (flow, invoked) = drive(&mut state, read_len, TransferMode::StopAtClose, any_write());
    kani::assert(!invoked, "a closed writer is never written to");
    kani::assert(!state.writer_open(), "a closed writer never reopens");
    kani::assert(
        state.total_written() == before,
        "a closed writer accrues no further bytes",
    );
    // A zero-length read is reported as end of input even with a closed
    // writer; any other read reports the downstream close that stopped it.
    kani::assert(
        (read_len == 0 && flow == Flow::Stop) || (read_len != 0 && flow == Flow::DownstreamClosed),
        "a closed writer stops the loop, naming EOF only for a zero-length read",
    );

    // The draining mode keeps reading after the close and discards the chunk,
    // but still must never invoke the write closure or accrue bytes.
    let mut draining = PumpState::from_parts(kani::any(), false);
    let draining_before = draining.total_written();
    let draining_read: usize = kani::any();
    kani::assume(draining_read != 0);
    let (draining_flow, draining_invoked) = drive(
        &mut draining,
        draining_read,
        TransferMode::DrainToEof,
        any_write(),
    );
    kani::assert(
        !draining_invoked,
        "a closed writer is never written to while draining",
    );
    kani::assert(
        !draining.writer_open(),
        "a closed writer stays closed while draining",
    );
    kani::assert(
        draining.total_written() == draining_before,
        "a closed writer accrues no bytes while draining",
    );
    kani::assert(
        draining_flow == Flow::Continue,
        "the draining mode continues until end of input",
    );
}

#[kani::proof]
fn eof_never_writes() {
    // A zero-length read must stop without attempting a write, whatever the
    // writer's state.
    let mut state = PumpState::from_parts(kani::any(), kani::any());
    let before = state;
    let (flow, invoked) = drive(&mut state, 0, TransferMode::StopAtClose, any_write());
    kani::assert(!invoked, "EOF must not attempt a write");
    kani::assert(flow == Flow::Stop, "EOF stops the loop");
    kani::assert(state == before, "EOF leaves the state unchanged");
}

#[kani::proof]
fn write_counts_bytes_and_latches_by_variant() {
    // Cover both write outcomes in one proof: either counts its accepted bytes,
    // and only a completed write leaves the writer open (a broken-pipe short
    // write latches it closed).
    let mut state = PumpState::from_parts(kani::any(), true);
    let before = state.total_written();
    let write = any_write();
    let bytes = match write {
        WriteEvent::Complete { bytes } | WriteEvent::Closed { bytes } => bytes,
    };
    let read_len: usize = kani::any();
    kani::assume(read_len != 0);
    let (_, invoked) = drive(&mut state, read_len, TransferMode::StopAtClose, write);
    kani::assert(invoked, "an open writer and a chunk must perform the write");
    kani::assert(
        state.total_written() == before.saturating_add(bytes),
        "accepted bytes are counted for either write outcome",
    );
    kani::assert(
        state.writer_open() == matches!(write, WriteEvent::Complete { .. }),
        "only a completed write keeps the writer open",
    );
}

#[kani::proof]
#[kani::unwind(4)]
fn total_stays_monotonic_over_three_steps() {
    let mut state = PumpState::start();
    let mut before = state.total_written();
    for _ in 0..3 {
        drive(
            &mut state,
            kani::any(),
            TransferMode::StopAtClose,
            any_write(),
        );
        kani::assert(
            state.total_written() >= before,
            "the running total never decreases across iterations",
        );
        before = state.total_written();
    }
}
