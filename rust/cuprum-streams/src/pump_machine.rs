//! Pure, `io::Error`-free model of the read/write pump loop.
//!
//! [`pump_stream_files_readwrite`](crate::transfer::pump_stream_files_readwrite) drives
//! real descriptor I/O, but its bug-prone logic is pure: how a read outcome and
//! a write outcome move the running byte total, the latched `writer_open`
//! flag, and why the loop ends. Extracting that decision here lets it be
//! checked exhaustively with proptest and Kani, free of descriptors and
//! `io::Error`.
//!
//! Fatal read and write errors are handled by the caller — they short-circuit
//! the loop by propagating the real [`PumpError`](crate::errors::PumpError), so
//! they never reach this machine. It models only the non-fatal transitions:
//! reading a chunk, reaching EOF, and the write outcomes that either keep the
//! writer open or latch it closed.
//!
//! A latched-closed writer's continuation depends on the transfer mode. The
//! standalone pump's [`TransferMode::DrainToEof`] keeps reading without
//! writing, discarding what it reads until end of input. The pipeline's
//! [`TransferMode::StopAtClose`] stops the loop and reports
//! [`Flow::DownstreamClosed`] so the caller can release the reader: draining
//! would keep the read end of the upstream pipe open indefinitely, which is
//! exactly the hold that keeps a still-writing producer alive.

/// What one loop iteration did.
///
/// The previous API took a read event and an `Option<WriteEvent>`
/// independently, so a caller could pass a write for an EOF read, or a write
/// performed after the writer had latched closed. Both were silently ignored,
/// which left the precondition living in a doc comment and in whatever each
/// caller happened to do. [`advance_with`] enforces that precondition in one
/// place: it passes [`Transition::Eof`] for a zero-length read and never calls
/// the write closure or constructs [`Transition::Wrote`] for a writer that has
/// already latched closed. The two-variant type does not by itself prevent
/// code inside this module from constructing `Wrote` for a forbidden
/// iteration; the guard in `advance_with` is what enforces the precondition.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Transition {
    /// A chunk was read while the writer was open, and this write resulted.
    Wrote(WriteEvent),
    /// The read returned zero bytes: end of input.
    Eof,
}

/// The non-fatal outcome of writing a chunk while the writer is open.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum WriteEvent {
    /// The whole chunk was accepted: `bytes` written and the writer stays open.
    Complete { bytes: u64 },
    /// A broken pipe or connection reset accepted `bytes` (possibly zero)
    /// before the writer latched closed.
    Closed { bytes: u64 },
}

/// The running state of the pump loop.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct PumpState {
    total_written: u64,
    writer_open: bool,
}

impl PumpState {
    /// The initial state: nothing written yet, writer open.
    pub(crate) const fn start() -> Self {
        Self {
            total_written: 0,
            writer_open: true,
        }
    }

    /// Build a state directly from its parts, for exhaustive verification from
    /// an arbitrary starting point.
    #[cfg(kani)]
    pub(crate) const fn from_parts(total_written: u64, writer_open: bool) -> Self {
        Self {
            total_written,
            writer_open,
        }
    }

    /// Bytes confirmed written downstream so far.
    pub(crate) const fn total_written(self) -> u64 { self.total_written }

    /// Whether the writer is still accepting data.
    pub(crate) const fn writer_open(self) -> bool { self.writer_open }
}

/// Whether the pump loop continues or stops after an iteration, and why.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Flow {
    /// Keep reading: the chunk was written while the writer stayed open.
    Continue,
    /// Stop: the read reached end of input.
    Stop,
    /// Stop: the write found the downstream reader gone.
    DownstreamClosed,
}

/// Advance the machine by one loop iteration, writing only when permitted.
///
/// This convenience wrapper selects [`TransferMode::DrainToEof`], the
/// standalone pump's historical policy; production pipeline hops call
/// [`advance_with`] with [`TransferMode::StopAtClose`] directly. Together they
/// own the pump's whole transition policy. The policy translates the raw read
/// length — zero bytes is end of input, anything else is a chunk — and runs
/// `write_once` **only** when a chunk was read while the writer is still open.
/// A latching write reports [`Flow::DownstreamClosed`] for its own iteration.
/// Under `StopAtClose` the caller must stop reading on that verdict and release
/// the reader, rather than holding it open for a producer nothing will read;
/// under `DrainToEof` the loop keeps reading without writing. The caller has
/// already performed the read this iteration describes, so the rule is a
/// contract on its loop, not something the machine can enforce by refusing the
/// argument.
///
/// Keeping the length translation and the write precondition together here
/// means the pump loop, the property tests, and the bounded proofs exercise
/// one definition of them rather than three copies.
///
/// A closed writer never reopens, never accrues more bytes, and never causes a
/// write. A chunk presented with a closed writer reports
/// [`Flow::DownstreamClosed`] under `StopAtClose` or [`Flow::Continue`] under
/// `DrainToEof`, and changes nothing.
///
/// # Errors
///
/// Propagates whatever `write_once` returns, so a fatal I/O failure aborts the
/// iteration before the state is advanced.
///
/// # Examples
///
/// A completed write accrues its bytes and keeps pumping:
///
/// ```rust,ignore
/// let mut state = PumpState::start();
/// let flow = advance(&mut state, 5, || {
///     Ok::<_, Infallible>(WriteEvent::Complete { bytes: 5 })
/// })?;
/// assert_eq!(flow, Flow::Continue, "a completed write keeps pumping");
/// assert_eq!(state.total_written(), 5, "the written bytes accrue");
/// assert!(state.writer_open(), "a completed write keeps the writer open");
/// ```
///
/// A broken pipe latches the writer closed and, in the pipeline's
/// `StopAtClose` mode, stops the loop. Because `advance` itself selects
/// `DrainToEof`, this stopping example calls `advance_with`. The caller
/// supplies the read length, so the machine does not prevent a read; it
/// prevents a write and tells the caller's loop to stop reading:
///
/// ```rust,ignore
/// let flow = advance_with(&mut state, 4, TransferMode::StopAtClose, || {
///     Ok::<_, Infallible>(WriteEvent::Closed { bytes: 2 })
/// })?;
/// assert_eq!(flow, Flow::DownstreamClosed, "a broken pipe stops the loop");
/// assert!(!state.writer_open(), "a broken pipe latches the writer closed");
/// assert_eq!(state.total_written(), 2, "the bytes written before the close accrue");
///
/// // The caller reports a 4-byte read while the writer is latched closed;
/// // StopAtClose returns without invoking the write closure.
/// assert_eq!(
///     advance_with(
///         &mut state,
///         4,
///         TransferMode::StopAtClose,
///         || unreachable!("a closed writer is never written to"),
///     )?,
///     Flow::DownstreamClosed,
///     "a closed writer reports the downstream close",
/// );
/// assert_eq!(state.total_written(), 2, "a stopped loop adds nothing");
///
/// assert_eq!(
///     advance_with(
///         &mut state,
///         0,
///         TransferMode::StopAtClose,
///         || unreachable!("EOF never writes"),
///     )?,
///     Flow::Stop,
///     "a zero-length read is end of input",
/// );
/// ```
#[cfg(test)]
pub(crate) fn advance<E>(
    state: &mut PumpState,
    read_len: usize,
    write_once: impl FnOnce() -> Result<WriteEvent, E>,
) -> Result<Flow, E> {
    advance_with(state, read_len, TransferMode::DrainToEof, write_once)
}

/// What the loop does once a write has latched the writer closed.
///
/// One transfer loop serves two contracts, and this decision is the only
/// difference between them. `DrainToEof` is the historical standalone pump: it
/// keeps reading without writing until end of input, so an existing caller
/// sees exactly the behaviour it always had. `StopAtClose` is the pipeline
/// contract: holding the read end open is what keeps a still-writing producer
/// alive, so the transfer must end at the close and leave the reader to the
/// caller that can release it.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub(crate) enum TransferMode {
    /// Keep reading after the close, discarding what is read, until EOF.
    #[default]
    DrainToEof,
    /// Stop at the close and report it.
    StopAtClose,
}

/// The shared transition policy with an explicit post-close transfer mode.
pub(crate) fn advance_with<E>(
    state: &mut PumpState,
    read_len: usize,
    mode: TransferMode,
    write_once: impl FnOnce() -> Result<WriteEvent, E>,
) -> Result<Flow, E> {
    if read_len == 0 {
        return Ok(step(state, Transition::Eof));
    }
    if !state.writer_open() {
        return Ok(closed_writer_flow(mode));
    }
    Ok(step(state, Transition::Wrote(write_once()?)))
}

/// The verdict for a chunk read after the writer has latched closed.
///
/// A stopping transfer ends and leaves the reader to its owner; a draining one
/// discards the chunk and keeps reading to end of input.
const fn closed_writer_flow(mode: TransferMode) -> Flow {
    match mode {
        TransferMode::StopAtClose => Flow::DownstreamClosed,
        TransferMode::DrainToEof => Flow::Continue,
    }
}

/// Apply one transition to the state and report whether the loop continues.
///
/// There is deliberately no `writer_open` check here: the guard in
/// [`advance_with`] never constructs [`Transition::Wrote`] for a zero-length
/// read or an already latched-closed writer, so the precondition is enforced
/// once, where the decision is made, rather than re-checked defensively at the
/// point of use — a second check here would silently mask a caller that got it
/// wrong.
///
/// Keeping [`Transition`] and this function private to the module prevents
/// external code from constructing a transition or applying one directly. The
/// compile-fail doctests on the `mod pump_machine` declaration in `lib.rs` pin
/// that external visibility only: they include this file as a child module and
/// show the compiler refusing such access from the parent. Widening either
/// item, even to `pub(crate)`, makes its doctest fail. They do not constrain
/// code inside this module, so the guarantees here are properties of the guard
/// in `advance_with` and its callers, not type-level impossibility.
const fn step(state: &mut PumpState, transition: Transition) -> Flow {
    match transition {
        Transition::Eof => Flow::Stop,
        Transition::Wrote(event) => {
            apply_write(state, event);
            // Only a latching write ends the loop; `apply_write` is what
            // decides that, so the flow and the latch cannot disagree.
            if state.writer_open() {
                Flow::Continue
            } else {
                Flow::DownstreamClosed
            }
        }
    }
}
/// Apply a write outcome to the running total and the `writer_open` latch.
const fn apply_write(state: &mut PumpState, write: WriteEvent) {
    match write {
        WriteEvent::Complete { bytes } => {
            state.total_written = state.total_written.saturating_add(bytes);
        }
        WriteEvent::Closed { bytes } => {
            state.total_written = state.total_written.saturating_add(bytes);
            state.writer_open = false;
        }
    }
}

/// Drive one iteration with a fixed write outcome, reporting whether the write
/// actually ran.
///
/// Shared by the proptest harness and the Kani proofs so a change to the
/// transition policy's signature cannot leave one of them driving the machine
/// differently from the other — which is precisely how a harness stops testing
/// what it claims to.
///
/// Whether the write was *invoked* is the observable that matters:
/// [`advance_with`] promises not to call it at all when the transition forbids
/// one, and the resulting state alone cannot distinguish "never called" from
/// "called and its result discarded".
#[cfg(any(test, kani))]
pub(crate) fn drive(
    state: &mut PumpState,
    read_len: usize,
    mode: TransferMode,
    write: WriteEvent,
) -> (Flow, bool) {
    let mut invoked = false;
    let outcome = advance_with(state, read_len, mode, || {
        invoked = true;
        Ok::<WriteEvent, std::convert::Infallible>(write)
    });
    match outcome {
        Ok(flow) => (flow, invoked),
        Err(never) => match never {},
    }
}

#[cfg(test)]
#[path = "pump_machine_tests.rs"]
mod tests;

#[cfg(kani)]
#[path = "pump_machine_kani_proofs.rs"]
mod kani_proofs;
