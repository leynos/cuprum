//! Downstream-close steps shared by the pump scenarios.
//!
//! The two public pump entry points differ after a downstream close: the
//! pipeline pump stops and reports the close, while the standalone pump drains
//! the source. These steps assert each contract's observable outcome and
//! diagnostic log, keeping the main step file within the project's size limit.

use rstest_bdd::StepResult;
use rstest_bdd_macros::then;

use super::{
    super::{
        StreamContext,
        support::{EOF_DEADLINE, ObservedPump},
    },
    recorded,
    recorded_payload,
};
use crate::test_support::read_to_eof_bounded;

#[then("the pump reported a downstream close")]
fn the_pump_reported_a_downstream_close(context: &StreamContext) -> StepResult<(), String> {
    match recorded(&context.pump_outcome, "pump outcome")? {
        ObservedPump::DownstreamClosed(bytes) => {
            if bytes != 0 {
                return Err(format!(
                    "a downstream that hung up accepts no bytes, found {bytes}"
                ));
            }
        }
        other => {
            return Err(format!(
                "the pump must report a downstream close, found {other:?}"
            ));
        }
    }
    if recorded(&context.hangup_logged, "hang-up capture")? {
        Ok(())
    } else {
        Err(concat!(
            "the pump must log \"downstream closed; stopping transfer\" with ",
            "bytes_transferred at DEBUG",
        )
        .to_owned())
    }
}

#[then("the pump logged the broken-pipe drain")]
fn the_pump_logged_the_broken_pipe_drain(context: &StreamContext) -> StepResult<(), String> {
    if recorded(&context.hangup_logged, "hang-up capture")? {
        Ok(())
    } else {
        Err(concat!(
            "the pump must log \"broken pipe; draining reader\" with ",
            "bytes_transferred = 0 at DEBUG",
        )
        .to_owned())
    }
}

#[then("the source is drained to end of input")]
pub(in crate::unix_tests) fn the_source_is_drained_to_end_of_input(
    context: &StreamContext,
) -> StepResult<(), String> {
    let remaining = context
        .reader
        .with_ref(|reader| read_to_eof_bounded(reader, EOF_DEADLINE))
        .ok_or_else(|| "no borrowed reader was recorded; a Given step must run first".to_owned())?
        .map_err(|error| format!("the source EOF observation failed: {error}"))?;
    if remaining.is_empty() {
        Ok(())
    } else {
        Err(format!(
            "the pump must drain the source to EOF, but {} bytes remained",
            remaining.len(),
        ))
    }
}

#[then("the pump stopped before draining the source")]
pub(in crate::unix_tests) fn the_pump_stopped_before_draining_the_source(
    context: &StreamContext,
) -> StepResult<(), String> {
    let payload = recorded_payload(context)?;
    // The source write end is already closed, so reading here returns what the
    // pump did not consume. A stopped pump leaves the unread tail behind; a
    // draining one leaves nothing.
    let remaining = context
        .reader
        .with_ref(|reader| read_to_eof_bounded(reader, EOF_DEADLINE))
        .ok_or_else(|| "no borrowed reader was recorded; a Given step must run first".to_owned())?
        .map_err(|error| format!("the source EOF observation failed: {error}"))?;
    let left_a_tail = !remaining.is_empty() && payload.bytes.ends_with(&remaining);
    if left_a_tail {
        Ok(())
    } else {
        Err(format!(
            "the pump must stop without draining the source, leaving the unread tail; leftover {} \
             of {} bytes",
            remaining.len(),
            payload.bytes.len(),
        ))
    }
}
