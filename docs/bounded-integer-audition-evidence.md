# Bounded-integer audition evidence (issue 778)

Status: evidence record, 8 December 2026. The decision itself is recorded in the
[decision note](bounded-integer-audition.md).

This appendix preserves the complete frame-length harness: the standalone
adapter crate, its boundary and checked-arithmetic tests, the Wireframe
integration harness, the dependency setup, the measured results, and the
reproduction commands. The harnesses were temporary and did not enter the
maintained workspace. The code below is the code that was run, so a reader can
recreate both crates outside the repository.

## Toolchain and baseline

- Stable compiler: `rustc 1.100.1 (20ddd0171 2026-11-25)` with
  `cargo 1.100.1`.
- Compatibility compiler: `rustc 1.88.0 (6b00bc388 2025-06-23)`.
- Wireframe baseline:
  `d843b1ae7c1be6734956a552d19c5e318c8f8388`.
- Execution target: `x86_64-unknown-linux-gnu`.

The integration harness consumes the public Wireframe repository at the pinned
commit through a path dependency. The adapter crate pins the candidates with
exact requirements and no default features; `rstest` is the only test
dependency.

## Adapter crate manifest

```toml
[package]
name = "frame-limit-adapters"
version = "0.1.0"
edition = "2024"
rust-version = "1.88"
publish = false

[dependencies]
bounded-integer = { version = "=0.6.2", default-features = false }
deranged = { version = "=0.5.9", default-features = false }
nutype = { version = "=0.8.0", default-features = false }

[dev-dependencies]
rstest = { version = "=0.26.1", default-features = false }
```

The resolved candidate versions are `deranged 0.5.9`, `bounded-integer 0.6.2`,
and `nutype 0.8.0`. The `cargo tree -e features --locked` output enables no
features for the first two and only the `nutype_macros` proc-macro dependency
for the third.

## Adapter source

The rustdoc examples inside this source use tilde fences so they do not close
the surrounding Markdown block. The tested source used backtick fences with the
same contents.

### Shared constants, the handwritten baseline, and the test trait

```rust
//! Scratch adapters for the Cuprum `#778` frame-length audition.
//!
//! Each adapter presents the same named `FrameLimit` contract over a different
//! representation of Wireframe's 64-byte to 16-MiB clamping policy:
//!
//! - [`HandwrittenFrameLimit`] is the baseline: a private `usize` clamped with
//!   an explicit branch.
//! - [`DerangedFrameLimit`] wraps `deranged`'s `RangedUsize`.
//! - [`BoundedFrameLimit`] wraps `bounded-integer`'s `BoundedUsize`.
//! - [`NutypeFrameLimit`] wraps a `nutype` type that validates construction.
//!
//! The crate is disposable evidence for the decision note. It is not a
//! production dependency and does not propose a shared macro or factory.

mod candidates;

pub use candidates::{BoundedFrameLimit, DerangedFrameLimit, FrameLimitError, NutypeFrameLimit};

/// Smallest maximum frame length Wireframe accepts.
pub const MIN_FRAME_LENGTH: usize = 64;

/// Largest maximum frame length Wireframe accepts (16 MiB).
pub const MAX_FRAME_LENGTH: usize = 16 * 1024 * 1024;

/// Clamp a requested maximum into the supported inclusive range.
///
/// The clamp applies to the configured maximum, never to a payload length.
/// A payload shorter than [`MIN_FRAME_LENGTH`] remains valid.
#[must_use]
pub const fn clamp_frame_length(value: usize) -> usize {
    if value < MIN_FRAME_LENGTH {
        MIN_FRAME_LENGTH
    } else if value > MAX_FRAME_LENGTH {
        MAX_FRAME_LENGTH
    } else {
        value
    }
}

/// Whether `value` is a valid configured maximum frame length.
#[must_use]
pub const fn in_range(value: usize) -> bool {
    value >= MIN_FRAME_LENGTH && value <= MAX_FRAME_LENGTH
}

/// The common surface each candidate representation exposes to the audition.
///
/// `clamped` returns `None` only when a construction-validated candidate
/// rejects the already-clamped value, which would be a contract violation.
pub trait FrameLimit: Copy + core::fmt::Debug + Eq {
    /// Build from a requested maximum, clamping into the supported range.
    fn clamped(value: usize) -> Option<Self>;

    /// Build from a requested maximum, rejecting values outside the range.
    fn rejecting(value: usize) -> Option<Self>;

    /// Return the effective configured maximum.
    fn value(self) -> usize;

    /// Checked addition against a raw operand, then domain validation.
    fn checked_add(self, rhs: usize) -> Option<Self>;

    /// Checked subtraction against a raw operand, then domain validation.
    fn checked_sub(self, rhs: usize) -> Option<Self>;

    /// Checked multiplication against a raw operand, then domain validation.
    fn checked_mul(self, rhs: usize) -> Option<Self>;
}

/// Baseline: a private `usize` with a handwritten clamp.
///
/// # Examples
///
/// ~~~
/// use frame_limit_adapters::{FrameLimit, HandwrittenFrameLimit};
///
/// let limit = HandwrittenFrameLimit::clamped(0).expect("clamping is total");
/// assert_eq!(limit.value(), 64);
/// ~~~
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct HandwrittenFrameLimit(usize);

impl HandwrittenFrameLimit {
    /// Clamp a requested maximum into the supported range.
    #[must_use]
    pub const fn new_saturating(value: usize) -> Self {
        Self(clamp_frame_length(value))
    }

    /// Reject a maximum outside the supported range.
    #[must_use]
    pub const fn new(value: usize) -> Option<Self> {
        if in_range(value) {
            Some(Self(value))
        } else {
            None
        }
    }

    /// Return the effective configured maximum.
    #[must_use]
    pub const fn get(self) -> usize {
        self.0
    }

    /// Checked addition against a raw operand, then domain validation.
    #[must_use]
    pub const fn checked_add(self, rhs: usize) -> Option<Self> {
        match self.0.checked_add(rhs) {
            Some(value) if in_range(value) => Some(Self(value)),
            _ => None,
        }
    }

    /// Checked subtraction against a raw operand, then domain validation.
    #[must_use]
    pub const fn checked_sub(self, rhs: usize) -> Option<Self> {
        match self.0.checked_sub(rhs) {
            Some(value) if in_range(value) => Some(Self(value)),
            _ => None,
        }
    }

    /// Checked multiplication against a raw operand, then domain validation.
    #[must_use]
    pub const fn checked_mul(self, rhs: usize) -> Option<Self> {
        match self.0.checked_mul(rhs) {
            Some(value) if in_range(value) => Some(Self(value)),
            _ => None,
        }
    }
}

impl FrameLimit for HandwrittenFrameLimit {
    fn clamped(value: usize) -> Option<Self> {
        Some(Self::new_saturating(value))
    }

    fn rejecting(value: usize) -> Option<Self> {
        Self::new(value)
    }

    fn value(self) -> usize {
        self.0
    }

    fn checked_add(self, rhs: usize) -> Option<Self> {
        self.0
            .checked_add(rhs)
            .filter(|value| in_range(*value))
            .map(Self)
    }

    fn checked_sub(self, rhs: usize) -> Option<Self> {
        self.0
            .checked_sub(rhs)
            .filter(|value| in_range(*value))
            .map(Self)
    }

    fn checked_mul(self, rhs: usize) -> Option<Self> {
        self.0
            .checked_mul(rhs)
            .filter(|value| in_range(*value))
            .map(Self)
    }
}

```

### Candidate adapters

```rust
//! Candidate representations behind the same [`FrameLimit`] contract.
//!
//! Deranged and Bounded Integer both offer a native saturating constructor and
//! checked arithmetic over the inner primitive. Nutype offers construction
//! validation with a typed error; clamping is performed by the adapter before
//! `try_new`, and the raw `try_new` path demonstrates rejection.

use bounded_integer::BoundedUsize;
use deranged::RangedUsize;
use nutype::nutype;

use crate::{FrameLimit, MAX_FRAME_LENGTH, MIN_FRAME_LENGTH, clamp_frame_length, in_range};

/// Deranged `RangedUsize` behind a named frame-limit adapter.
///
/// # Construction safety
///
/// The representation is private. Callers cannot build one without the checked
/// constructors, and there is no mutable accessor:
///
/// ~~~compile_fail,E0616
/// use frame_limit_adapters::{DerangedFrameLimit, FrameLimit};
///
/// let limit = DerangedFrameLimit::clamped(64).expect("clamping is total");
/// let _inner = limit.0;
/// ~~~
///
/// The checked constructor remains available and keeps the range invariant:
///
/// ~~~
/// use frame_limit_adapters::{DerangedFrameLimit, FrameLimit};
///
/// let limit = DerangedFrameLimit::clamped(0).expect("clamping is total");
/// assert_eq!(limit.value(), 64);
/// assert_eq!(DerangedFrameLimit::rejecting(0), None);
/// ~~~
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct DerangedFrameLimit(RangedUsize<MIN_FRAME_LENGTH, MAX_FRAME_LENGTH>);

impl DerangedFrameLimit {
    /// Clamp a requested maximum with Deranged's saturating constructor.
    #[must_use]
    pub const fn new_saturating(value: usize) -> Self {
        Self(RangedUsize::new_saturating(value))
    }

    /// Reject a maximum outside the range with Deranged's checked constructor.
    #[must_use]
    pub const fn new(value: usize) -> Option<Self> {
        match RangedUsize::<MIN_FRAME_LENGTH, MAX_FRAME_LENGTH>::new(value) {
            Some(inner) => Some(Self(inner)),
            None => None,
        }
    }

    /// Return the effective configured maximum.
    #[must_use]
    pub const fn get(self) -> usize {
        self.0.get()
    }

    /// Deranged's native checked addition, which accepts the inner primitive.
    #[must_use]
    pub const fn checked_add(self, rhs: usize) -> Option<Self> {
        match self.0.checked_add(rhs) {
            Some(inner) => Some(Self(inner)),
            None => None,
        }
    }

    /// Deranged's native checked subtraction, which accepts the inner primitive.
    #[must_use]
    pub const fn checked_sub(self, rhs: usize) -> Option<Self> {
        match self.0.checked_sub(rhs) {
            Some(inner) => Some(Self(inner)),
            None => None,
        }
    }

    /// Deranged's native checked multiplication, which accepts the inner primitive.
    #[must_use]
    pub const fn checked_mul(self, rhs: usize) -> Option<Self> {
        match self.0.checked_mul(rhs) {
            Some(inner) => Some(Self(inner)),
            None => None,
        }
    }
}

impl FrameLimit for DerangedFrameLimit {
    fn clamped(value: usize) -> Option<Self> {
        Some(Self::new_saturating(value))
    }

    fn rejecting(value: usize) -> Option<Self> {
        Self::new(value)
    }

    fn value(self) -> usize {
        self.0.get()
    }

    fn checked_add(self, rhs: usize) -> Option<Self> {
        self.0.checked_add(rhs).map(Self)
    }

    fn checked_sub(self, rhs: usize) -> Option<Self> {
        self.0.checked_sub(rhs).map(Self)
    }

    fn checked_mul(self, rhs: usize) -> Option<Self> {
        self.0.checked_mul(rhs).map(Self)
    }
}

/// Bounded Integer `BoundedUsize` behind a named frame-limit adapter.
///
/// # Construction safety
///
/// The representation is private. Bounded Integer's unchecked constructors are
/// `unsafe`, so safe adapter code cannot reach them, and no mutable accessor is
/// exposed:
///
/// ~~~compile_fail,E0616
/// use frame_limit_adapters::{BoundedFrameLimit, FrameLimit};
///
/// let limit = BoundedFrameLimit::clamped(64).expect("clamping is total");
/// let _inner = limit.0;
/// ~~~
///
/// The checked constructor remains available and keeps the range invariant:
///
/// ~~~
/// use frame_limit_adapters::{BoundedFrameLimit, FrameLimit};
///
/// let limit = BoundedFrameLimit::clamped(0).expect("clamping is total");
/// assert_eq!(limit.value(), 64);
/// assert_eq!(BoundedFrameLimit::rejecting(0), None);
/// ~~~
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct BoundedFrameLimit(BoundedUsize<MIN_FRAME_LENGTH, MAX_FRAME_LENGTH>);

impl BoundedFrameLimit {
    /// Clamp a requested maximum with Bounded Integer's saturating constructor.
    #[must_use]
    pub const fn new_saturating(value: usize) -> Self {
        Self(BoundedUsize::new_saturating(value))
    }

    /// Reject a maximum outside the range with Bounded Integer's checked
    /// constructor.
    #[must_use]
    pub const fn new(value: usize) -> Option<Self> {
        match BoundedUsize::<MIN_FRAME_LENGTH, MAX_FRAME_LENGTH>::new(value) {
            Some(inner) => Some(Self(inner)),
            None => None,
        }
    }

    /// Return the effective configured maximum.
    #[must_use]
    pub const fn get(self) -> usize {
        self.0.get()
    }

    /// Bounded Integer's native checked addition, which accepts the inner
    /// primitive.
    #[must_use]
    pub const fn checked_add(self, rhs: usize) -> Option<Self> {
        match self.0.checked_add(rhs) {
            Some(inner) => Some(Self(inner)),
            None => None,
        }
    }

    /// Bounded Integer's native checked subtraction, which accepts the inner
    /// primitive.
    #[must_use]
    pub const fn checked_sub(self, rhs: usize) -> Option<Self> {
        match self.0.checked_sub(rhs) {
            Some(inner) => Some(Self(inner)),
            None => None,
        }
    }

    /// Bounded Integer's native checked multiplication, which accepts the inner
    /// primitive.
    #[must_use]
    pub const fn checked_mul(self, rhs: usize) -> Option<Self> {
        match self.0.checked_mul(rhs) {
            Some(inner) => Some(Self(inner)),
            None => None,
        }
    }
}

impl FrameLimit for BoundedFrameLimit {
    fn clamped(value: usize) -> Option<Self> {
        Some(Self::new_saturating(value))
    }

    fn rejecting(value: usize) -> Option<Self> {
        Self::new(value)
    }

    fn value(self) -> usize {
        self.0.get()
    }

    fn checked_add(self, rhs: usize) -> Option<Self> {
        self.0.checked_add(rhs).map(Self)
    }

    fn checked_sub(self, rhs: usize) -> Option<Self> {
        self.0.checked_sub(rhs).map(Self)
    }

    fn checked_mul(self, rhs: usize) -> Option<Self> {
        self.0.checked_mul(rhs).map(Self)
    }
}

/// Nutype validation type for the inclusive frame-length range.
///
/// The `new_unchecked` and `derive_unchecked` features are deliberately not
/// enabled, so the generated type exposes no unchecked constructor.
#[nutype(
    validate(greater_or_equal = 64, less_or_equal = 16_777_216),
    derive(Clone, Copy, Debug, Eq, PartialEq)
)]
struct FrameLengthValue(usize);

/// Rejection reason returned by the Nutype adapter.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum FrameLimitError {
    /// The requested value is below the 64-byte floor.
    BelowMinimum,
    /// The requested value is above the 16-MiB ceiling.
    AboveMaximum,
}

/// Nutype construction validation behind a named frame-limit adapter.
///
/// Clamping is explicit adapter code: Nutype validates the already-clamped
/// value. The raw `try_new` path rejects out-of-range input with the mapped
/// violation.
///
/// # Construction safety
///
/// Both the representation and the generated validation type are private, so a
/// caller cannot construct the adapter without validation, and no mutable
/// accessor is exposed:
///
/// ~~~compile_fail,E0616
/// use frame_limit_adapters::{FrameLimit, NutypeFrameLimit};
///
/// let limit = NutypeFrameLimit::clamped(64).expect("clamping is total");
/// let _inner = limit.0;
/// ~~~
///
/// The validated constructors remain available:
///
/// ~~~
/// use frame_limit_adapters::{FrameLimit, FrameLimitError, NutypeFrameLimit};
///
/// let limit = NutypeFrameLimit::clamped(0).expect("clamping is total");
/// assert_eq!(limit.value(), 64);
/// assert_eq!(NutypeFrameLimit::rejecting(0), None);
/// assert_eq!(NutypeFrameLimit::try_new(0), Err(FrameLimitError::BelowMinimum));
/// ~~~
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct NutypeFrameLimit(FrameLengthValue);

impl NutypeFrameLimit {
    /// Clamp a requested maximum, then validate the clamped value.
    ///
    /// # Errors
    ///
    /// Returns a [`FrameLimitError`] if validation rejects the clamped value,
    /// which would indicate the adapter and Nutype range disagree.
    pub fn new_saturating(value: usize) -> Result<Self, FrameLimitError> {
        Self::try_new(clamp_frame_length(value))
    }

    /// Validate an unclamped maximum, rejecting values outside the range.
    ///
    /// # Errors
    ///
    /// Returns [`FrameLimitError::BelowMinimum`] below 64 bytes and
    /// [`FrameLimitError::AboveMaximum`] above 16 MiB.
    pub fn try_new(value: usize) -> Result<Self, FrameLimitError> {
        match FrameLengthValue::try_new(value) {
            Ok(inner) => Ok(Self(inner)),
            Err(FrameLengthValueError::GreaterOrEqualViolated) => {
                Err(FrameLimitError::BelowMinimum)
            }
            Err(FrameLengthValueError::LessOrEqualViolated) => Err(FrameLimitError::AboveMaximum),
        }
    }

    /// Return the effective configured maximum.
    #[must_use]
    pub fn get(self) -> usize {
        self.0.into_inner()
    }

    /// Checked addition on the inner primitive, then validation.
    #[must_use]
    pub fn checked_add(self, rhs: usize) -> Option<Self> {
        Self::try_new(self.get().checked_add(rhs)?).ok()
    }

    /// Checked subtraction on the inner primitive, then validation.
    #[must_use]
    pub fn checked_sub(self, rhs: usize) -> Option<Self> {
        Self::try_new(self.get().checked_sub(rhs)?).ok()
    }

    /// Checked multiplication on the inner primitive, then validation.
    #[must_use]
    pub fn checked_mul(self, rhs: usize) -> Option<Self> {
        Self::try_new(self.get().checked_mul(rhs)?).ok()
    }

    /// Whether a raw value would pass validation.
    #[must_use]
    pub const fn accepts(value: usize) -> bool {
        in_range(value)
    }
}

impl FrameLimit for NutypeFrameLimit {
    fn clamped(value: usize) -> Option<Self> {
        Self::new_saturating(value).ok()
    }

    fn rejecting(value: usize) -> Option<Self> {
        Self::try_new(value).ok()
    }

    fn value(self) -> usize {
        self.get()
    }

    fn checked_add(self, rhs: usize) -> Option<Self> {
        Self::try_new(self.get().checked_add(rhs)?).ok()
    }

    fn checked_sub(self, rhs: usize) -> Option<Self> {
        Self::try_new(self.get().checked_sub(rhs)?).ok()
    }

    fn checked_mul(self, rhs: usize) -> Option<Self> {
        Self::try_new(self.get().checked_mul(rhs)?).ok()
    }
}

```

## Boundary tests

```rust
//! Boundary table shared by the four frame-limit representations.
//!
//! The inputs pin Wireframe's 0, 63, 64, 65, maximum minus one, maximum,
//! maximum plus one and `usize::MAX` cases against the effective clamp.

use frame_limit_adapters::{
    BoundedFrameLimit, DerangedFrameLimit, FrameLimit, FrameLimitError, HandwrittenFrameLimit,
    MAX_FRAME_LENGTH, MIN_FRAME_LENGTH, NutypeFrameLimit,
};
use rstest::rstest;

/// Requested input and the expected effective maximum after clamping.
const CLAMP_CASES: [(usize, usize); 8] = [
    (0, MIN_FRAME_LENGTH),
    (63, MIN_FRAME_LENGTH),
    (64, 64),
    (65, 65),
    (MAX_FRAME_LENGTH - 1, MAX_FRAME_LENGTH - 1),
    (MAX_FRAME_LENGTH, MAX_FRAME_LENGTH),
    (MAX_FRAME_LENGTH + 1, MAX_FRAME_LENGTH),
    (usize::MAX, MAX_FRAME_LENGTH),
];

/// Assert clamping and rejection for one representation against every case.
fn assert_boundaries<A: FrameLimit>() {
    for (input, expected) in CLAMP_CASES {
        let clamped = A::clamped(input).expect("a clamping constructor must accept any input");
        assert_eq!(
            clamped.value(),
            expected,
            "clamped effective maximum for input {input}"
        );

        let rejected = A::rejecting(input).map(FrameLimit::value);
        let expected_rejection = (MIN_FRAME_LENGTH..=MAX_FRAME_LENGTH)
            .contains(&input)
            .then_some(input);
        assert_eq!(
            rejected, expected_rejection,
            "checked constructor outcome for input {input}"
        );
    }
}

#[test]
fn handwritten_boundaries_match_the_policy() {
    assert_boundaries::<HandwrittenFrameLimit>();
}

#[test]
fn deranged_boundaries_match_the_policy() {
    assert_boundaries::<DerangedFrameLimit>();
}

#[test]
fn bounded_integer_boundaries_match_the_policy() {
    assert_boundaries::<BoundedFrameLimit>();
}

#[test]
fn nutype_boundaries_match_the_policy() {
    assert_boundaries::<NutypeFrameLimit>();
}

/// The Wireframe default of 1024 bytes is inside the range for every adapter.
#[test]
fn every_adapter_accepts_the_wireframe_default() {
    const DEFAULT: usize = 1024;
    assert_eq!(
        HandwrittenFrameLimit::clamped(DEFAULT).map(FrameLimit::value),
        Some(DEFAULT),
        "handwritten default"
    );
    assert_eq!(
        DerangedFrameLimit::clamped(DEFAULT).map(FrameLimit::value),
        Some(DEFAULT),
        "deranged default"
    );
    assert_eq!(
        BoundedFrameLimit::clamped(DEFAULT).map(FrameLimit::value),
        Some(DEFAULT),
        "bounded-integer default"
    );
    assert_eq!(
        NutypeFrameLimit::clamped(DEFAULT).map(FrameLimit::value),
        Some(DEFAULT),
        "nutype default"
    );
}

/// Nutype's raw rejection path preserves which bound was violated.
#[rstest]
#[case::zero_is_below(0, None)]
#[case::sixty_three_is_below(63, None)]
#[case::sixty_four_is_the_floor(64, Some(64))]
#[case::maximum_is_the_ceiling(MAX_FRAME_LENGTH, Some(MAX_FRAME_LENGTH))]
#[case::maximum_plus_one_is_above(MAX_FRAME_LENGTH + 1, None)]
#[case::usize_max_is_above(usize::MAX, None)]
fn nutype_raw_validation_matches_the_range(#[case] input: usize, #[case] expected: Option<usize>) {
    let accepted = NutypeFrameLimit::try_new(input).ok().map(FrameLimit::value);
    assert_eq!(
        accepted, expected,
        "nutype raw validation for input {input}"
    );
    assert_eq!(
        NutypeFrameLimit::accepts(input),
        expected.is_some(),
        "nutype accepts() agrees with try_new for input {input}"
    );
}

/// Nutype distinguishes the two rejection reasons, unlike the `Option`-only
/// constructors in the other candidates.
#[test]
fn nutype_reports_the_violated_bound() {
    for below in [0, 1, 63] {
        assert_eq!(
            NutypeFrameLimit::try_new(below),
            Err(FrameLimitError::BelowMinimum),
            "input {below} must report the lower bound"
        );
    }
    for above in [MAX_FRAME_LENGTH + 1, usize::MAX] {
        assert_eq!(
            NutypeFrameLimit::try_new(above),
            Err(FrameLimitError::AboveMaximum),
            "input {above} must report the upper bound"
        );
    }
}

```

## Checked arithmetic tests

```rust
//! Checked arithmetic against an independent primitive oracle.
//!
//! The oracle applies `usize` checked arithmetic and then validates the result
//! against the configured range. This separates primitive overflow or underflow
//! from a representable result that falls outside 64 bytes to 16 MiB.

use frame_limit_adapters::{
    BoundedFrameLimit, DerangedFrameLimit, FrameLimit, HandwrittenFrameLimit, MAX_FRAME_LENGTH,
    MIN_FRAME_LENGTH, NutypeFrameLimit,
};
use rstest::rstest;

/// One checked operation under test.
#[derive(Clone, Copy, Debug)]
enum Op {
    Add,
    Sub,
    Mul,
}

/// Base value, raw operand, operation, and the oracle's expected result.
const CASES: [(usize, usize, Op, Option<usize>); 13] = [
    (64, 64, Op::Add, Some(128)),
    (64, 0, Op::Add, Some(64)),
    (MAX_FRAME_LENGTH - 1, 1, Op::Add, Some(MAX_FRAME_LENGTH)),
    (MAX_FRAME_LENGTH, 1, Op::Add, None),
    (64, usize::MAX, Op::Add, None),
    (MAX_FRAME_LENGTH, 1, Op::Sub, Some(MAX_FRAME_LENGTH - 1)),
    (64, 0, Op::Sub, Some(64)),
    (64, 1, Op::Sub, None),
    (64, 65, Op::Sub, None),
    (64, 2, Op::Mul, Some(128)),
    (4096, 4096, Op::Mul, Some(MAX_FRAME_LENGTH)),
    (4096, 4097, Op::Mul, None),
    (64, usize::MAX, Op::Mul, None),
];

/// Independent oracle: primitive checked arithmetic, then domain validation.
fn oracle(base: usize, rhs: usize, op: Op) -> Option<usize> {
    let result = match op {
        Op::Add => base.checked_add(rhs),
        Op::Sub => base.checked_sub(rhs),
        Op::Mul => base.checked_mul(rhs),
    };
    result.filter(|value| (MIN_FRAME_LENGTH..=MAX_FRAME_LENGTH).contains(value))
}

/// Apply the adapter operation named by `op`.
fn apply<A: FrameLimit>(base: A, rhs: usize, op: Op) -> Option<usize> {
    let result = match op {
        Op::Add => base.checked_add(rhs),
        Op::Sub => base.checked_sub(rhs),
        Op::Mul => base.checked_mul(rhs),
    };
    result.map(FrameLimit::value)
}

/// Assert every case against both the oracle and the literal expectation.
fn assert_arithmetic<A: FrameLimit>() {
    for (base, rhs, op, expected) in CASES {
        let limit = A::rejecting(base).expect("the base value must be in range");
        let actual = apply(limit, rhs, op);
        assert_eq!(
            actual,
            oracle(base, rhs, op),
            "oracle agreement for {base:?} {op:?} {rhs:?}"
        );
        assert_eq!(
            actual, expected,
            "expected result for {base:?} {op:?} {rhs:?}"
        );
    }
}

#[test]
fn handwritten_arithmetic_matches_the_oracle() {
    assert_arithmetic::<HandwrittenFrameLimit>();
}

#[test]
fn deranged_arithmetic_matches_the_oracle() {
    assert_arithmetic::<DerangedFrameLimit>();
}

#[test]
fn bounded_integer_arithmetic_matches_the_oracle() {
    assert_arithmetic::<BoundedFrameLimit>();
}

#[test]
fn nutype_arithmetic_matches_the_oracle() {
    assert_arithmetic::<NutypeFrameLimit>();
}

/// The oracle itself must distinguish primitive overflow from domain overflow.
#[rstest]
#[case::primitive_add_overflow(64, usize::MAX, Op::Add, None)]
#[case::primitive_sub_underflow(64, 65, Op::Sub, None)]
#[case::primitive_mul_overflow(64, usize::MAX, Op::Mul, None)]
#[case::domain_add_overflow(MAX_FRAME_LENGTH, 1, Op::Add, None)]
#[case::domain_mul_overflow(4096, 4097, Op::Mul, None)]
#[case::domain_sub_underflow(64, 1, Op::Sub, None)]
fn oracle_cases_are_not_vacuous(
    #[case] base: usize,
    #[case] rhs: usize,
    #[case] op: Op,
    #[case] expected: Option<usize>,
) {
    assert_eq!(
        oracle(base, rhs, op),
        expected,
        "the independent oracle must agree with the literal expectation"
    );
}
/// The public inherent checked methods agree with the oracle.
///
/// The trait tests above use `FrameLimit`, whose implementations do not
/// delegate to the inherent methods. This test calls the public inherent
/// methods directly, so an incorrect inherent implementation cannot hide
/// behind a correct trait implementation.
#[test]
fn inherent_arithmetic_matches_the_oracle() {
    for (base, rhs, op, expected) in CASES {
        let handwritten =
            HandwrittenFrameLimit::new(base).expect("the base value must be in range");
        let deranged = DerangedFrameLimit::new(base).expect("the base value must be in range");
        let bounded = BoundedFrameLimit::new(base).expect("the base value must be in range");
        let nutype = NutypeFrameLimit::try_new(base).expect("the base value must be in range");

        let handwritten = match op {
            Op::Add => handwritten.checked_add(rhs),
            Op::Sub => handwritten.checked_sub(rhs),
            Op::Mul => handwritten.checked_mul(rhs),
        }
        .map(FrameLimit::value);
        let deranged = match op {
            Op::Add => deranged.checked_add(rhs),
            Op::Sub => deranged.checked_sub(rhs),
            Op::Mul => deranged.checked_mul(rhs),
        }
        .map(FrameLimit::value);
        let bounded = match op {
            Op::Add => bounded.checked_add(rhs),
            Op::Sub => bounded.checked_sub(rhs),
            Op::Mul => bounded.checked_mul(rhs),
        }
        .map(FrameLimit::value);
        let nutype = match op {
            Op::Add => nutype.checked_add(rhs),
            Op::Sub => nutype.checked_sub(rhs),
            Op::Mul => nutype.checked_mul(rhs),
        }
        .map(FrameLimit::value);

        for (name, actual) in [
            ("handwritten", handwritten),
            ("deranged", deranged),
            ("bounded-integer", bounded),
            ("nutype", nutype),
        ] {
            assert_eq!(
                actual,
                oracle(base, rhs, op),
                "{name} inherent oracle agreement for {base:?} {op:?} {rhs:?}"
            );
            assert_eq!(
                actual, expected,
                "{name} inherent expected result for {base:?} {op:?} {rhs:?}"
            );
        }
    }
}

```

## Wireframe integration harness

### Manifest

```toml
[package]
name = "wireframe-audition"
version = "0.1.0"
edition = "2024"
rust-version = "1.95"
publish = false

[dependencies]
frame-limit-adapters = { path = "../frame-limit-adapters" }
wireframe = { path = "../wireframe" }

[dev-dependencies]
bytes = "1"
rstest = "=0.26.1"
tokio-util = { version = "0.7", features = ["codec"] }
```

### Test target

```rust
//! Drive Wireframe's real client, server and builder paths against the
//! candidate frame-limit adapters.
//!
//! The baseline is Wireframe's handwritten clamp at the pinned revision. Each
//! candidate must produce the same effective limits and leave the codec
//! encoder and decoder policy intact.

use std::io;

use bytes::{Bytes, BytesMut};
use frame_limit_adapters::{
    BoundedFrameLimit,
    DerangedFrameLimit,
    FrameLimit,
    HandwrittenFrameLimit,
    NutypeFrameLimit,
    MAX_FRAME_LENGTH,
    MIN_FRAME_LENGTH,
};
use rstest::rstest;
use tokio_util::codec::{Decoder, Encoder};
use wireframe::{
    app::WireframeApp,
    client::ClientCodecConfig,
    codec::{CodecError, FrameCodec, FramingError, LengthDelimitedFrameCodec},
    frame::{Endianness, LengthFormat},
};

/// The Wireframe default maximum and prefix width.
const DEFAULT_MAX_FRAME_LENGTH: usize = 1024;

/// Requested input and the expected effective maximum after clamping.
const CLAMP_CASES: [(usize, usize); 8] = [
    (0, MIN_FRAME_LENGTH),
    (63, MIN_FRAME_LENGTH),
    (64, 64),
    (65, 65),
    (MAX_FRAME_LENGTH - 1, MAX_FRAME_LENGTH - 1),
    (MAX_FRAME_LENGTH, MAX_FRAME_LENGTH),
    (MAX_FRAME_LENGTH + 1, MAX_FRAME_LENGTH),
    (usize::MAX, MAX_FRAME_LENGTH),
];

/// Return the effective maximum held by the application builder.
fn builder_codec_max(input: usize) -> usize {
    let app: WireframeApp = WireframeApp::new()
        .expect("the application builder constructor must succeed")
        .buffer_capacity(input);
    app.codec().max_frame_length()
}

/// Extract an oversized-frame classification from a codec error.
fn oversized(error: &io::Error) -> Option<(usize, usize)> {
    match error.get_ref()?.downcast_ref::<CodecError>()? {
        CodecError::Framing(FramingError::OversizedFrame { size, max }) => Some((*size, *max)),
        _ => None,
    }
}

/// The candidates and the baseline agree with every real configuration path.
#[test]
fn adapters_match_the_client_server_and_builder_boundaries() {
    for (input, expected) in CLAMP_CASES {
        let client = ClientCodecConfig::default().max_frame_length(input);
        let server = LengthDelimitedFrameCodec::new(input);
        let builder = builder_codec_max(input);

        assert_eq!(
            client.max_frame_length_value(),
            expected,
            "client configuration for input {input}"
        );
        assert_eq!(
            server.max_frame_length(),
            expected,
            "server codec constructor for input {input}"
        );
        assert_eq!(
            builder, expected,
            "application builder for input {input}"
        );

        let adapters = [
            (
                "handwritten",
                HandwrittenFrameLimit::clamped(input)
                    .expect("the baseline clamp is total")
                    .value(),
            ),
            (
                "deranged",
                DerangedFrameLimit::clamped(input)
                    .expect("deranged saturating construction is total")
                    .value(),
            ),
            (
                "bounded-integer",
                BoundedFrameLimit::clamped(input)
                    .expect("bounded-integer saturating construction is total")
                    .value(),
            ),
            (
                "nutype",
                NutypeFrameLimit::clamped(input)
                    .expect("the clamped value must satisfy validation")
                    .value(),
            ),
        ];

        for (name, value) in adapters {
            assert_eq!(value, expected, "{name} adapter for input {input}");
            assert_eq!(
                value,
                client.max_frame_length_value(),
                "{name} adapter against the client for input {input}"
            );
            assert_eq!(
                value,
                server.max_frame_length(),
                "{name} adapter against the server constructor for input {input}"
            );
            assert_eq!(
                value, builder,
                "{name} adapter against the application builder for input {input}"
            );
        }
    }
}

/// Untouched defaults and the prefix policy are unchanged by the audition.
#[test]
fn defaults_and_prefix_policy_are_preserved() {
    let client = ClientCodecConfig::default();
    assert_eq!(
        client.max_frame_length_value(),
        DEFAULT_MAX_FRAME_LENGTH,
        "client default maximum"
    );
    assert_eq!(
        client.length_format_value().bytes(),
        4,
        "client default prefix width"
    );
    assert_eq!(
        client.length_format_value().endianness(),
        Endianness::Big,
        "client default prefix byte order"
    );

    let server = LengthDelimitedFrameCodec::default();
    assert_eq!(
        server.max_frame_length(),
        DEFAULT_MAX_FRAME_LENGTH,
        "server codec default maximum"
    );
    let app: WireframeApp = WireframeApp::new().expect("the builder must initialize");
    assert_eq!(
        app.codec().max_frame_length(),
        DEFAULT_MAX_FRAME_LENGTH,
        "application builder default maximum"
    );
}

/// The real server encoder and both decoder paths enforce the effective limit,
/// while payloads below the 64-byte floor remain valid.
#[rstest]
#[case::zero_clamps_to_the_floor(0, MIN_FRAME_LENGTH)]
#[case::floor_is_accepted(64, 64)]
#[case::just_above_the_floor(65, 65)]
#[case::maximum_minus_one(MAX_FRAME_LENGTH - 1, MAX_FRAME_LENGTH - 1)]
#[case::maximum(MAX_FRAME_LENGTH, MAX_FRAME_LENGTH)]
#[case::usize_max_clamps_to_the_ceiling(usize::MAX, MAX_FRAME_LENGTH)]
fn server_codec_enforces_the_effective_maximum(
    #[case] requested: usize,
    #[case] effective: usize,
) {
    let codec = LengthDelimitedFrameCodec::new(requested);
    assert_eq!(
        codec.max_frame_length(),
        effective,
        "effective server maximum for requested {requested}"
    );

    let mut encoder = codec.encoder();
    let mut decoder = codec.decoder();

    // A payload shorter than the 64-byte floor is a payload, not a limit.
    let mut tiny = BytesMut::new();
    encoder
        .encode(Bytes::from_static(b"x"), &mut tiny)
        .expect("a one-byte payload must encode");
    let decoded = decoder
        .decode(&mut tiny)
        .expect("a one-byte frame must decode")
        .expect("the one-byte frame must be present");
    assert_eq!(decoded.as_ref(), b"x", "the one-byte payload must survive");

    // Exactly the effective maximum encodes and round-trips.
    let at_limit = Bytes::from(vec![0x5a_u8; effective]);
    let mut encoded = BytesMut::new();
    encoder
        .encode(at_limit, &mut encoded)
        .expect("a payload at the effective maximum must encode");
    let mut decoder = codec.decoder();
    let decoded = decoder
        .decode(&mut encoded)
        .expect("a payload at the effective maximum must decode")
        .expect("the at-limit frame must be present");
    assert_eq!(
        decoded.len(),
        effective,
        "the at-limit payload length must round-trip"
    );

    // One byte over the effective maximum is rejected by the encoder.
    let over_limit = Bytes::from(vec![0x5a_u8; effective + 1]);
    let mut sink = BytesMut::new();
    let error = encoder
        .encode(over_limit, &mut sink)
        .expect_err("a payload over the effective maximum must be rejected");
    assert_eq!(
        oversized(&error),
        Some((effective + 1, effective)),
        "encoder oversized-frame classification"
    );

    // A prefix alone declaring one byte over is rejected on `decode`.
    let declared = u32::try_from(effective + 1).expect("the declared size must fit u32");
    let mut prefix = BytesMut::new();
    prefix.extend_from_slice(&declared.to_be_bytes());
    let mut decoder = codec.decoder();
    let error = decoder
        .decode(&mut prefix)
        .expect_err("an oversized prefix must be rejected on decode");
    assert_eq!(
        oversized(&error),
        Some((effective + 1, effective)),
        "decode oversized-frame classification"
    );

    // The same prefix is rejected on `decode_eof` with the same classification.
    let mut prefix = BytesMut::new();
    prefix.extend_from_slice(&declared.to_be_bytes());
    let mut decoder = codec.decoder();
    let error = decoder
        .decode_eof(&mut prefix)
        .expect_err("an oversized prefix must be rejected on decode_eof");
    assert_eq!(
        oversized(&error),
        Some((effective + 1, effective)),
        "decode_eof oversized-frame classification"
    );
}

/// A two-byte client prefix reports the configured limit but enforces the
/// tighter declarable payload limit.
#[test]
fn client_two_byte_prefix_enforces_the_declarable_limit() {
    let config = ClientCodecConfig::default()
        .length_format(LengthFormat::u16_le())
        .max_frame_length(MAX_FRAME_LENGTH);

    assert_eq!(
        config.max_frame_length_value(),
        MAX_FRAME_LENGTH,
        "the configured maximum is reported unchanged"
    );
    assert_eq!(
        config.max_payload_length(),
        65_535,
        "a two-byte prefix declares at most 65,535 bytes"
    );
    assert_eq!(
        config.decoder().max_frame_length(),
        65_535,
        "the inner client codec clips its limit to the prefix capacity"
    );

    let mut encoder = config.encoder();
    let mut encoded = BytesMut::new();
    encoder
        .encode(BytesMut::from(vec![0_u8; 65_535].as_slice()), &mut encoded)
        .expect("a payload at the declarable limit must encode");

    let mut decoder = config.decoder();
    let decoded = decoder
        .decode(&mut encoded)
        .expect("a payload at the declarable limit must decode")
        .expect("the declarable-limit frame must be present");
    assert_eq!(
        decoded.len(),
        65_535,
        "the declarable-limit payload length must round-trip"
    );

    let mut sink = BytesMut::new();
    let error = encoder
        .encode(BytesMut::from(vec![0_u8; 65_536].as_slice()), &mut sink)
        .expect_err("a payload above the declarable limit must be rejected");
    assert_eq!(
        error.kind(),
        io::ErrorKind::InvalidInput,
        "the declarable-limit rejection is an invalid-input failure"
    );
}

/// A three-byte prefix is one byte tighter than the 16-MiB configured maximum.
#[test]
fn client_three_byte_prefix_trims_one_byte_from_the_maximum() {
    let config = ClientCodecConfig::default()
        .length_format(LengthFormat::new(3, Endianness::Big))
        .max_frame_length(MAX_FRAME_LENGTH);

    assert_eq!(
        config.max_frame_length_value(),
        MAX_FRAME_LENGTH,
        "the configured maximum is reported unchanged"
    );
    assert_eq!(
        config.max_payload_length(),
        MAX_FRAME_LENGTH - 1,
        "a three-byte prefix declares at most 16,777,215 bytes"
    );
    assert_eq!(
        config.decoder().max_frame_length(),
        MAX_FRAME_LENGTH - 1,
        "the inner client codec clips its limit to the prefix capacity"
    );

    let mut encoder = config.encoder();
    let mut sink = BytesMut::new();
    encoder
        .encode(
            BytesMut::from(vec![0_u8; MAX_FRAME_LENGTH - 1].as_slice()),
            &mut sink,
        )
        .expect("a payload at the declarable limit must encode");
    let mut sink = BytesMut::new();
    let error = encoder
        .encode(BytesMut::from(vec![0_u8; MAX_FRAME_LENGTH].as_slice()), &mut sink)
        .expect_err("a payload above the declarable limit must be rejected");
    assert_eq!(
        error.kind(),
        io::ErrorKind::InvalidInput,
        "the declarable-limit rejection is an invalid-input failure"
    );
}

/// A client clamped to the 64-byte floor still carries short payloads.
#[test]
fn client_payloads_below_the_configured_floor_still_work() {
    let config = ClientCodecConfig::default().max_frame_length(0);
    assert_eq!(
        config.max_frame_length_value(),
        MIN_FRAME_LENGTH,
        "a zero request clamps to the floor"
    );

    let mut encoder = config.encoder();
    let mut encoded = BytesMut::new();
    encoder
        .encode(BytesMut::from(&b"tiny"[..]), &mut encoded)
        .expect("a four-byte payload must encode below the floor");
    let mut decoder = config.decoder();
    let decoded = decoder
        .decode(&mut encoded)
        .expect("a four-byte frame must decode")
        .expect("the four-byte frame must be present");
    assert_eq!(
        decoded.as_ref(),
        b"tiny",
        "the short payload must survive the round trip"
    );
}
/// Candidate-produced limits drive the public codec paths.
///
/// The parity test proves each adapter produces the expected effective
/// maximum. This test feeds that value into the client configuration, the
/// server constructor, the application builder, and a real encoder and
/// decoder, so the codec policy is exercised for candidate-produced limits
/// rather than only for the raw requested value.
#[test]
fn candidate_limits_drive_the_public_codec_paths() {
    for (input, expected) in CLAMP_CASES {
        let candidates = [
            (
                "handwritten",
                HandwrittenFrameLimit::clamped(input)
                    .expect("the baseline clamp is total")
                    .value(),
            ),
            (
                "deranged",
                DerangedFrameLimit::clamped(input)
                    .expect("deranged saturating construction is total")
                    .value(),
            ),
            (
                "bounded-integer",
                BoundedFrameLimit::clamped(input)
                    .expect("bounded-integer saturating construction is total")
                    .value(),
            ),
            (
                "nutype",
                NutypeFrameLimit::clamped(input)
                    .expect("the clamped value must satisfy validation")
                    .value(),
            ),
        ];

        for (name, effective) in candidates {
            let server = LengthDelimitedFrameCodec::new(effective);
            assert_eq!(
                server.max_frame_length(),
                expected,
                "{name} server codec for input {input}"
            );

            let client = ClientCodecConfig::default().max_frame_length(effective);
            assert_eq!(
                client.max_frame_length_value(),
                expected,
                "{name} client configuration for input {input}"
            );
            assert_eq!(
                builder_codec_max(effective),
                expected,
                "{name} application builder for input {input}"
            );

            let mut encoder = server.encoder();
            let mut encoded = BytesMut::new();
            encoder
                .encode(Bytes::from_static(b"x"), &mut encoded)
                .expect("a one-byte payload must encode through the candidate limit");
            let mut decoder = server.decoder();
            let decoded = decoder
                .decode(&mut encoded)
                .expect("a one-byte frame must decode through the candidate limit")
                .expect("the one-byte frame must be present");
            assert_eq!(
                decoded.as_ref(),
                b"x",
                "{name} one-byte payload for input {input}"
            );
        }
    }
}

```

## Dependency resolution

The adapter crate lockfile follows in full. The integration harness resolves
`wireframe` from the pinned checkout and the adapter from the path dependency;
its direct versions were `bytes 1.12.2`, `tokio-util 0.7.20`, and
`rstest 0.26.1`. The harness lockfile is its own resolved graph, recorded in
full after the adapter lockfile; it is not identical to the pinned Wireframe
lockfile at `wireframe/Cargo.lock`.

```toml
# This file is automatically @generated by Cargo.
# It is not intended for manual editing.
version = 4

[[package]]
name = "aho-corasick"
version = "1.1.5"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "c982642fa9e8606056828ee9a8505737230110bb1099153c79efe865c59d12ba"
dependencies = [
 "memchr",
]

[[package]]
name = "bounded-integer"
version = "0.6.2"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "67c210ac9fa33f699b394d9a66471402ff987305afd02ab1e3ba7b11bf71a237"

[[package]]
name = "cfg-if"
version = "1.0.5"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "4e7648175b45a9a48536d676f68d918270699102aa8dab5496df06904c914600"

[[package]]
name = "convert_case"
version = "0.11.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "affbf0190ed2caf063e3def54ff444b449371d55c58e513a95ab98eca50adb49"
dependencies = [
 "unicode-segmentation",
]

[[package]]
name = "deranged"
version = "0.5.9"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "9e9de72ce2ad1f90dc62fa25f0f430ef85eb4b0d8fa0be4f30373bc40a21d28e"

[[package]]
name = "frame-limit-adapters"
version = "0.1.0"
dependencies = [
 "bounded-integer",
 "deranged",
 "nutype",
 "rstest",
]

[[package]]
name = "glob"
version = "0.3.4"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "e4eba85ea1d0a966a983acd07deee566e67395d2d96b6fb39e62b5a833f1eb0b"

[[package]]
name = "kinded"
version = "0.5.1"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "21677048d7aa2c4c73e7edac4a9d5aee810a3987ccef2762c8449ffd0b92f8d2"
dependencies = [
 "kinded_macros",
]

[[package]]
name = "kinded_macros"
version = "0.5.1"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "6eaa04e7e45e39b21765756cc9544a4eb4a7f41abefbe77e6256a1649789551d"
dependencies = [
 "convert_case",
 "proc-macro2",
 "quote",
 "syn",
]

[[package]]
name = "memchr"
version = "2.8.4"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "4566d79b1fa17cb1520b5ec00f8d8865b2121b8e2e27a6ebbac504f45d86eb36"

[[package]]
name = "nutype"
version = "0.8.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "ae5a3dbe7b39891991de649985f7930fea69131fc7492d1cf2621d279ad56f77"
dependencies = [
 "nutype_macros",
]

[[package]]
name = "nutype_macros"
version = "0.8.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "ea8ebf0265a233787dc277bd299f7facf14954a4e8a40c7c3435d8a58c9cd522"
dependencies = [
 "cfg-if",
 "kinded",
 "proc-macro2",
 "quote",
 "rustc_version",
 "syn",
 "urlencoding",
]

[[package]]
name = "proc-macro2"
version = "1.0.107"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "985e7ec9bb745e6ce6535b544d84d6cd6f7ad8bd711c398938ae983b91a766d9"
dependencies = [
 "unicode-ident",
]

[[package]]
name = "quote"
version = "1.0.47"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "1fbf4db142a473a8d80c26bbf18454ed458bf8d26c8219c331daecfdbd079001"
dependencies = [
 "proc-macro2",
]

[[package]]
name = "regex"
version = "1.13.2"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "9807af0e638c12e753aa1b4e601791bf2a8f71274023c8bbeec12fc149950857"
dependencies = [
 "aho-corasick",
 "memchr",
 "regex-automata",
 "regex-syntax",
]

[[package]]
name = "regex-automata"
version = "0.4.19"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "41d60ef07df457506a0a1a2073112eb4aae5733dbd2813c3da77d1b0fd441158"
dependencies = [
 "aho-corasick",
 "memchr",
 "regex-syntax",
]

[[package]]
name = "regex-syntax"
version = "0.8.12"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "d902046e6a28a1e4c3cab97258a0ce11e994903f01c2d97a9447a0b3df85f4f6"

[[package]]
name = "relative-path"
version = "1.9.3"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "ba39f3699c378cd8970968dcbff9c43159ea4cfbd88d43c00b22f2ef10a435d2"

[[package]]
name = "rstest"
version = "0.26.1"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "f5a3193c063baaa2a95a33f03035c8a72b83d97a54916055ba22d35ed3839d49"
dependencies = [
 "rstest_macros",
]

[[package]]
name = "rstest_macros"
version = "0.26.1"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "9c845311f0ff7951c5506121a9ad75aec44d083c31583b2ea5a30bcb0b0abba0"
dependencies = [
 "cfg-if",
 "glob",
 "proc-macro2",
 "quote",
 "regex",
 "relative-path",
 "rustc_version",
 "syn",
 "unicode-ident",
]

[[package]]
name = "rustc_version"
version = "0.4.1"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "cfcb3a22ef46e85b45de6ee7e79d063319ebb6594faafcf1c225ea92ab6e9b92"
dependencies = [
 "semver",
]

[[package]]
name = "semver"
version = "1.0.28"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "8a7852d02fc848982e0c167ef163aaff9cd91dc640ba85e263cb1ce46fae51cd"

[[package]]
name = "syn"
version = "2.0.119"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "872831b642d1a07999a962a351ed35b955ea2cfc8f3862091e2a240a84f17297"
dependencies = [
 "proc-macro2",
 "quote",
 "unicode-ident",
]

[[package]]
name = "unicode-ident"
version = "1.0.27"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "a2c754d6c33795a1c324727428e5a7dedb5b06195f9890bdbcba760d3e246563"

[[package]]
name = "unicode-segmentation"
version = "1.13.3"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "c6f5d3c3b1bf09027a88a6bc961fc00497d651009560b5463668dc81b0fa87a8"

[[package]]
name = "urlencoding"
version = "2.1.3"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "daf8dba3b7eb870caf1ddeed7bc9d2a049f3cfdfae7cb521b087cc33ae4c49da"
```

### Integration harness lockfile

The harness lockfile follows in full. Copy it into
`wireframe-audition/Cargo.lock` before the locked run.

```toml
# This file is automatically @generated by Cargo.
# It is not intended for manual editing.
version = 4

[[package]]
name = "aho-corasick"
version = "1.1.5"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "c982642fa9e8606056828ee9a8505737230110bb1099153c79efe865c59d12ba"
dependencies = [
 "memchr",
]

[[package]]
name = "async-trait"
version = "0.1.92"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "82f6aeea286b8eb4dd3431a1be1b59d290ace00f5bfd8e2a159bc2a05e2c1667"
dependencies = [
 "proc-macro2",
 "quote",
 "syn 3.0.10",
]

[[package]]
name = "bincode"
version = "2.0.1"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "36eaf5d7b090263e8150820482d5d93cd964a81e4019913c972f4edcc6edb740"
dependencies = [
 "bincode_derive",
 "serde",
 "unty",
]

[[package]]
name = "bincode_derive"
version = "2.0.1"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "bf95709a440f45e986983918d0e8a1f30a9b1df04918fc828670606804ac3c09"
dependencies = [
 "virtue",
]

[[package]]
name = "bitflags"
version = "2.13.2"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "3ded4057c258ba199e2d26386d3af3780957ecaee6c4ef4041c6b4b8b97c0b06"

[[package]]
name = "bounded-integer"
version = "0.6.2"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "67c210ac9fa33f699b394d9a66471402ff987305afd02ab1e3ba7b11bf71a237"

[[package]]
name = "bytebudget"
version = "0.0.1-rc.1"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "0a333b10952faa5bba198eae85398341c643ed4bce31ae9efb3d8feb22979d25"

[[package]]
name = "bytes"
version = "1.12.2"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "776dfebd015e2d8732c684a2c71003674ccb49457b539b9e82151ba38e96dd7c"

[[package]]
name = "cfg-if"
version = "1.0.5"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "4e7648175b45a9a48536d676f68d918270699102aa8dab5496df06904c914600"

[[package]]
name = "convert_case"
version = "0.10.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "633458d4ef8c78b72454de2d54fd6ab2e60f9e02be22f3c6104cdc8a4e0fceb9"
dependencies = [
 "unicode-segmentation",
]

[[package]]
name = "convert_case"
version = "0.11.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "affbf0190ed2caf063e3def54ff444b449371d55c58e513a95ab98eca50adb49"
dependencies = [
 "unicode-segmentation",
]

[[package]]
name = "crossbeam-utils"
version = "0.8.23"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "a31eee39dddec8330830986fcd7625edb5a24ec90ea038215273bbc3adb08ac6"

[[package]]
name = "dashmap"
version = "6.2.1"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "e6361d5c062261c78a176addb82d4c821ae42bed6089de0e12603cd25de2059c"
dependencies = [
 "cfg-if",
 "crossbeam-utils",
 "hashbrown 0.14.5",
 "lock_api 0.4.14",
 "once_cell",
 "parking_lot_core 0.9.12",
]

[[package]]
name = "deranged"
version = "0.5.9"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "9e9de72ce2ad1f90dc62fa25f0f430ef85eb4b0d8fa0be4f30373bc40a21d28e"

[[package]]
name = "derive_more"
version = "2.1.1"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "d751e9e49156b02b44f9c1815bcb94b984cdcc4396ecc32521c739452808b134"
dependencies = [
 "derive_more-impl",
]

[[package]]
name = "derive_more-impl"
version = "2.1.1"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "799a97264921d8623a957f6c3b9011f3b5492f557bbb7a5a19b7fa6d06ba8dcb"
dependencies = [
 "convert_case 0.10.0",
 "proc-macro2",
 "quote",
 "rustc_version",
 "syn 2.0.119",
 "unicode-xid",
]

[[package]]
name = "equivalent"
version = "1.0.3"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "00d174d5400e5e8fd687ad1049e2f578285fa914201b1af7e8b112a4546bd826"

[[package]]
name = "errno"
version = "0.3.15"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "e35d6e78f4cebb90e51d543db8fe41528851d6deeef6ef21ebd4bfdc1e784776"
dependencies = [
 "libc",
 "windows-sys",
]

[[package]]
name = "frame-limit-adapters"
version = "0.1.0"
dependencies = [
 "bounded-integer",
 "deranged",
 "nutype",
]

[[package]]
name = "futures"
version = "0.3.34"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "9a31d2a3fbaaeb2af2368bbdd904aa8e812d3c04a1ee10d3171f52d556e5d0a3"
dependencies = [
 "futures-channel",
 "futures-core",
 "futures-executor",
 "futures-io",
 "futures-sink",
 "futures-task",
 "futures-util",
]

[[package]]
name = "futures-channel"
version = "0.3.34"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "b1f9e3d69d39e4862ffed03ed071a76f9a13ba1d9109d355b0f0aa6b15e393c4"
dependencies = [
 "futures-core",
 "futures-sink",
]

[[package]]
name = "futures-core"
version = "0.3.34"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "92d699e522242e69e3003b94ecc1f960f3a5e015aa7c5d7486e65ad01dd94f5e"

[[package]]
name = "futures-executor"
version = "0.3.34"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "031b47cf1a3c6cc8bc2fc76cd437f521619387907d469316e7c0bc278f1f5432"
dependencies = [
 "futures-core",
 "futures-task",
 "futures-util",
]

[[package]]
name = "futures-io"
version = "0.3.34"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "53c0fa8157de1303bfffdaa1cc2a673bfffb60102f76b0ef4441659124373fed"

[[package]]
name = "futures-macro"
version = "0.3.34"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "9fb9654ba8355388abeb8dcb4fc62f511300867002afc858860463bdd9fe0c44"
dependencies = [
 "proc-macro2",
 "quote",
 "syn 3.0.10",
]

[[package]]
name = "futures-sink"
version = "0.3.34"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "1944426bf7d03f1d14f708785e4b33efd750b36d48a157b836b3efc15ede8e1d"

[[package]]
name = "futures-task"
version = "0.3.34"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "cd417de3d1d015fc3bfd2b1ea46dfc7bab72ef86f1cc7cc9c78e728b34a6d1fd"

[[package]]
name = "futures-timer"
version = "3.0.4"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "af43fadb8a98512d547e37b4e92e0ced13e205c061b87b4623eff01d918d6968"

[[package]]
name = "futures-util"
version = "0.3.34"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "0d50a92467f8ba5dd6e3ee5d4bd04d73ab2e4e1c44474a0674821dfce14b79bc"
dependencies = [
 "futures-channel",
 "futures-core",
 "futures-io",
 "futures-macro",
 "futures-sink",
 "futures-task",
 "memchr",
 "pin-project-lite",
 "slab",
]

[[package]]
name = "generator"
version = "0.8.13"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "66831419d9074e766421508dff218bf79d99616bc5e56e34599d3b433714a4a4"
dependencies = [
 "libc",
 "log",
 "windows-core",
 "windows-sys",
]

[[package]]
name = "glob"
version = "0.3.4"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "e4eba85ea1d0a966a983acd07deee566e67395d2d96b6fb39e62b5a833f1eb0b"

[[package]]
name = "hashbrown"
version = "0.14.5"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "e5274423e17b7c9fc20b6e7e208532f9b19825d82dfd615708b70edd83df41f1"

[[package]]
name = "hashbrown"
version = "0.17.2"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "735eaa21a6a5ffb2e84362faaeb90c05ba8e19797ca30428478cb6ea3a4921bc"

[[package]]
name = "indexmap"
version = "2.14.2"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "cc4e190f5d26ca7051642629da2c52fc03bde85a03197c99408dcd291734c855"
dependencies = [
 "equivalent",
 "hashbrown 0.17.2",
]

[[package]]
name = "kinded"
version = "0.5.1"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "21677048d7aa2c4c73e7edac4a9d5aee810a3987ccef2762c8449ffd0b92f8d2"
dependencies = [
 "kinded_macros",
]

[[package]]
name = "kinded_macros"
version = "0.5.1"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "6eaa04e7e45e39b21765756cc9544a4eb4a7f41abefbe77e6256a1649789551d"
dependencies = [
 "convert_case 0.11.0",
 "proc-macro2",
 "quote",
 "syn 2.0.119",
]

[[package]]
name = "lazy_static"
version = "1.5.1"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "20870f649af7073d53e38067b2a84312175d56ea15217e1b15bc83506ec50afb"

[[package]]
name = "leaky-bucket"
version = "1.1.3"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "266715e93bfd1cb561382a262f7d2e06d2d6ab2ba5514a0ad132eb1787b6a95f"
dependencies = [
 "parking_lot",
 "pin-project-lite",
 "tokio",
]

[[package]]
name = "libc"
version = "0.2.191"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "65cd87c9a6d60536580b316ad985726104730a5151c99845f2490428ef91240a"

[[package]]
name = "lock_api"
version = "0.4.14"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "224399e74b87b5f3557511d98dff8b14089b3dadafcab6bb93eab67d3aace965"
dependencies = [
 "scopeguard",
]

[[package]]
name = "lock_api"
version = "0.5.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "65d91b22da179613dcf4d6ec8349563f52a363f6849e03b00dd0a185ec4a59af"
dependencies = [
 "scopeguard",
]

[[package]]
name = "log"
version = "0.4.35"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "5d15f86d12da44cd8d4ec3c73984537eb7f4cadcb9776a575a0a8a05ca11005c"

[[package]]
name = "loom"
version = "0.7.3"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "f1611ddbf89dc6ae42cfbd51fc207836140130257646eab8d6d2fb16577db2d2"
dependencies = [
 "cfg-if",
 "generator",
 "scoped-tls",
 "tracing",
 "tracing-subscriber",
]

[[package]]
name = "matchers"
version = "0.2.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "d1525a2a28c7f4fa0fc98bb91ae755d1e2d1505079e05539e35bc876b5d65ae9"
dependencies = [
 "regex-automata",
]

[[package]]
name = "memchr"
version = "2.8.4"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "4566d79b1fa17cb1520b5ec00f8d8865b2121b8e2e27a6ebbac504f45d86eb36"

[[package]]
name = "metrics"
version = "0.24.6"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "89550ee9f79e88fef3119de263694973a8adb26c21d75322164fb8c493039fe2"
dependencies = [
 "portable-atomic",
 "rapidhash",
]

[[package]]
name = "mio"
version = "1.2.5"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "20521a903f02b0a573cd6840e9d0a5a0cc043d361fe924092cd70f8556cc9c4a"
dependencies = [
 "libc",
 "wasi",
 "windows-sys",
]

[[package]]
name = "monotony"
version = "1.0.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "239e59ecd6113a01bb9f9b2c85666af8f94d8b8e545d66d425ffc5fc75ffb874"

[[package]]
name = "nu-ansi-term"
version = "0.50.3"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "7957b9740744892f114936ab4a57b3f487491bbeafaf8083688b16841a4240e5"
dependencies = [
 "windows-sys",
]

[[package]]
name = "nutype"
version = "0.8.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "ae5a3dbe7b39891991de649985f7930fea69131fc7492d1cf2621d279ad56f77"
dependencies = [
 "nutype_macros",
]

[[package]]
name = "nutype_macros"
version = "0.8.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "ea8ebf0265a233787dc277bd299f7facf14954a4e8a40c7c3435d8a58c9cd522"
dependencies = [
 "cfg-if",
 "kinded",
 "proc-macro2",
 "quote",
 "rustc_version",
 "syn 2.0.119",
 "urlencoding",
]

[[package]]
name = "once_cell"
version = "1.21.4"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "9f7c3e4beb33f85d45ae3e3a1792185706c8e16d043238c593331cc7cd313b50"

[[package]]
name = "parking_lot"
version = "0.13.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "a9cf937ca4e1d0b7578784559063422fc39ae7c5a00f02471f2614d5486fd226"
dependencies = [
 "lock_api 0.5.0",
 "parking_lot_core 0.10.0",
]

[[package]]
name = "parking_lot_core"
version = "0.9.12"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "2621685985a2ebf1c516881c026032ac7deafcda1a2c9b7850dc81e3dfcb64c1"
dependencies = [
 "cfg-if",
 "libc",
 "redox_syscall 0.5.18",
 "smallvec",
 "windows-link 0.2.1",
]

[[package]]
name = "parking_lot_core"
version = "0.10.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "9cfff060068cc18aa7815010fcaf80c68c7fb9e85fc7f5c0f9bf142c21d19826"
dependencies = [
 "libc",
 "redox_syscall 0.9.5",
 "smallvec",
 "windows-link 0.2.1",
]

[[package]]
name = "pin-project-lite"
version = "0.2.19"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "f120c8d5021b34abd2f2ffd7ee96687cbcd6c54a3e68d86b6169f4a5cd480ffe"

[[package]]
name = "portable-atomic"
version = "1.15.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "05c8b63e8d9609db387f0324918f81d68fe27748f084ef092fb35954d0539a85"

[[package]]
name = "proc-macro-crate"
version = "3.5.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "e67ba7e9b2b56446f1d419b1d807906278ffa1a658a8a5d8a39dcb1f5a78614f"
dependencies = [
 "toml_edit",
]

[[package]]
name = "proc-macro2"
version = "1.0.107"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "985e7ec9bb745e6ce6535b544d84d6cd6f7ad8bd711c398938ae983b91a766d9"
dependencies = [
 "unicode-ident",
]

[[package]]
name = "quote"
version = "1.0.47"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "1fbf4db142a473a8d80c26bbf18454ed458bf8d26c8219c331daecfdbd079001"
dependencies = [
 "proc-macro2",
]

[[package]]
name = "rapidhash"
version = "4.5.1"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "5da7e78a036ce858e8d55b7e7dc8ba3a88b78350fd2155d3591bbd966b58589e"
dependencies = [
 "rustversion",
]

[[package]]
name = "redox_syscall"
version = "0.5.18"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "ed2bf2547551a7053d6fdfafda3f938979645c44812fbfcda098faae3f1a362d"
dependencies = [
 "bitflags",
]

[[package]]
name = "redox_syscall"
version = "0.9.5"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "580c875845b41ecb1564ad1ae4703044cef774145e3d7a94dc2b3fa7c97868fd"
dependencies = [
 "bitflags",
]

[[package]]
name = "regex"
version = "1.13.2"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "9807af0e638c12e753aa1b4e601791bf2a8f71274023c8bbeec12fc149950857"
dependencies = [
 "aho-corasick",
 "memchr",
 "regex-automata",
 "regex-syntax",
]

[[package]]
name = "regex-automata"
version = "0.4.19"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "41d60ef07df457506a0a1a2073112eb4aae5733dbd2813c3da77d1b0fd441158"
dependencies = [
 "aho-corasick",
 "memchr",
 "regex-syntax",
]

[[package]]
name = "regex-syntax"
version = "0.8.12"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "d902046e6a28a1e4c3cab97258a0ce11e994903f01c2d97a9447a0b3df85f4f6"

[[package]]
name = "relative-path"
version = "1.9.3"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "ba39f3699c378cd8970968dcbff9c43159ea4cfbd88d43c00b22f2ef10a435d2"

[[package]]
name = "rstest"
version = "0.26.1"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "f5a3193c063baaa2a95a33f03035c8a72b83d97a54916055ba22d35ed3839d49"
dependencies = [
 "futures-timer",
 "futures-util",
 "rstest_macros",
]

[[package]]
name = "rstest_macros"
version = "0.26.1"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "9c845311f0ff7951c5506121a9ad75aec44d083c31583b2ea5a30bcb0b0abba0"
dependencies = [
 "cfg-if",
 "glob",
 "proc-macro-crate",
 "proc-macro2",
 "quote",
 "regex",
 "relative-path",
 "rustc_version",
 "syn 2.0.119",
 "unicode-ident",
]

[[package]]
name = "rustc_version"
version = "0.4.1"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "cfcb3a22ef46e85b45de6ee7e79d063319ebb6594faafcf1c225ea92ab6e9b92"
dependencies = [
 "semver",
]

[[package]]
name = "rustversion"
version = "1.0.23"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "cf54715a573b99ac80df0bc206da022bcd442c974952c7b9720069370852e21f"

[[package]]
name = "scoped-tls"
version = "1.0.1"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "e1cf6437eb19a8f4a6cc0f7dca544973b0b78843adbfeb3683d1a94a0024a294"

[[package]]
name = "scopeguard"
version = "1.2.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "94143f37725109f92c262ed2cf5e59bce7498c01bcc1502d7b9afe439a4e9f49"

[[package]]
name = "semver"
version = "1.0.28"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "8a7852d02fc848982e0c167ef163aaff9cd91dc640ba85e263cb1ce46fae51cd"

[[package]]
name = "serde"
version = "1.0.229"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "4148590afebada386688f18773da617792bf2ef03ffc1e4cbd2b1d45b023e0ba"
dependencies = [
 "serde_core",
 "serde_derive",
]

[[package]]
name = "serde_core"
version = "1.0.229"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "67dca2c9c51e58a4791a4b1ed58308b39c64224d349a935ab5039aa360942a48"
dependencies = [
 "serde_derive",
]

[[package]]
name = "serde_derive"
version = "1.0.229"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "e7a5d71263a5a7d47b41f6b3f06ba276f10cc18b0931f1799f710578e2309348"
dependencies = [
 "proc-macro2",
 "quote",
 "syn 3.0.10",
]

[[package]]
name = "sharded-slab"
version = "0.1.7"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "f40ca3c46823713e0d4209592e8d6e826aa57e928f09752619fc696c499637f6"
dependencies = [
 "lazy_static",
]

[[package]]
name = "signal-hook-registry"
version = "1.4.9"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "e8688983a5d291cd2220e0f2823aa7b29a2c221ae7066b5815408ea3a3808a34"
dependencies = [
 "errno",
 "libc",
]

[[package]]
name = "slab"
version = "0.4.12"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "0c790de23124f9ab44544d7ac05d60440adc586479ce501c1d6d7da3cd8c9cf5"

[[package]]
name = "smallvec"
version = "1.16.6"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "3244542535d5de959d90ec55d1b5ff0fd2bb7b1310223907d5f11932847f7b59"

[[package]]
name = "socket2"
version = "0.6.5"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "c3d1e2c7f27f8d4cb10542a02c49005dbd6e93095799d6f3be745fae9f8fedd4"
dependencies = [
 "libc",
 "windows-sys",
]

[[package]]
name = "static_assertions"
version = "1.1.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "a2eb9349b6444b326872e140eb1cf5e7c522154d69e7a0ffb0fb81c06b37543f"

[[package]]
name = "syn"
version = "2.0.119"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "872831b642d1a07999a962a351ed35b955ea2cfc8f3862091e2a240a84f17297"
dependencies = [
 "proc-macro2",
 "quote",
 "unicode-ident",
]

[[package]]
name = "syn"
version = "3.0.10"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "4ae9ccbea3a7b0b09443036490c8f34a8b1b760fd345e5c0dae0aac718faea79"
dependencies = [
 "proc-macro2",
 "quote",
 "unicode-ident",
]

[[package]]
name = "thiserror"
version = "2.0.21"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "09e52cb86a36cede5cb101bf8908837b3e4c6e5e59fe7fd85c23fb56200d189e"
dependencies = [
 "thiserror-impl",
]

[[package]]
name = "thiserror-impl"
version = "2.0.21"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "fe5197923287db20a58125f0bc85c062f7f2c892de97b18c356f9efb14b28524"
dependencies = [
 "proc-macro2",
 "quote",
 "syn 3.0.10",
]

[[package]]
name = "thread_local"
version = "1.1.10"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "1ad99c4c6d32803332c548b1af0540b357b3f5fc0be8f6c6bfe8b2e6ae784070"
dependencies = [
 "cfg-if",
]

[[package]]
name = "tokio"
version = "1.54.1"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "b52fd3255258d26fac7264ab5a76b53c13367136dc011d3d6ad4f8ed070396a3"
dependencies = [
 "bytes",
 "libc",
 "mio",
 "pin-project-lite",
 "signal-hook-registry",
 "socket2",
 "tokio-macros",
 "windows-sys",
]

[[package]]
name = "tokio-macros"
version = "2.7.2"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "78773a2a397f451582ce068015985c33193cf6dea8b74d2a639fe457b2f07b0e"
dependencies = [
 "proc-macro2",
 "quote",
 "syn 3.0.10",
]

[[package]]
name = "tokio-stream"
version = "0.1.19"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "a3d06f0b082ba57c26b79407372e57cf2a1e28124f78e9479fe80322cf53420b"
dependencies = [
 "futures-core",
 "pin-project-lite",
 "tokio",
]

[[package]]
name = "tokio-util"
version = "0.7.20"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "e464cf451ba96ebfc6f9b6542f17ee8b8956e33f1e40d9690624e59d7a7f8a4b"
dependencies = [
 "bytes",
 "futures-core",
 "futures-sink",
 "futures-util",
 "libc",
 "pin-project-lite",
 "tokio",
]

[[package]]
name = "toml_datetime"
version = "1.1.3+spec-1.1.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "173f25c883cd2176a2d8212155638c0a60d484a9d84546d270866f40f56b6e49"
dependencies = [
 "serde_core",
]

[[package]]
name = "toml_edit"
version = "0.25.21+spec-1.1.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "88497dab46de5bf343ec66b05c251e48c6213f3e9170c70a70a823f7abe886a4"
dependencies = [
 "indexmap",
 "toml_datetime",
 "toml_parser",
 "winnow",
]

[[package]]
name = "toml_parser"
version = "1.1.7+spec-1.1.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "0bb28d6e049a9766c3bd91a8326e6179f5b132dec87906bb97018ef7a2f3431a"
dependencies = [
 "winnow",
]

[[package]]
name = "tracing"
version = "0.1.44"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "63e71662fa4b2a2c3a26f570f037eb95bb1f85397f3cd8076caed2f026a6d100"
dependencies = [
 "log",
 "pin-project-lite",
 "tracing-attributes",
 "tracing-core",
]

[[package]]
name = "tracing-attributes"
version = "0.1.31"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "7490cfa5ec963746568740651ac6781f701c9c5ea257c58e057f3ba8cf69e8da"
dependencies = [
 "proc-macro2",
 "quote",
 "syn 2.0.119",
]

[[package]]
name = "tracing-core"
version = "0.1.36"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "db97caf9d906fbde555dd62fa95ddba9eecfd14cb388e4f491a66d74cd5fb79a"
dependencies = [
 "once_cell",
 "valuable",
]

[[package]]
name = "tracing-log"
version = "0.2.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "ee855f1f400bd0e5c02d150ae5de3840039a3f54b025156404e34c23c03f47c3"
dependencies = [
 "log",
 "once_cell",
 "tracing-core",
]

[[package]]
name = "tracing-subscriber"
version = "0.3.23"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "cb7f578e5945fb242538965c2d0b04418d38ec25c79d160cd279bf0731c8d319"
dependencies = [
 "matchers",
 "nu-ansi-term",
 "once_cell",
 "regex-automata",
 "sharded-slab",
 "smallvec",
 "thread_local",
 "tracing",
 "tracing-core",
 "tracing-log",
]

[[package]]
name = "unicode-ident"
version = "1.0.27"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "a2c754d6c33795a1c324727428e5a7dedb5b06195f9890bdbcba760d3e246563"

[[package]]
name = "unicode-segmentation"
version = "1.13.3"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "c6f5d3c3b1bf09027a88a6bc961fc00497d651009560b5463668dc81b0fa87a8"

[[package]]
name = "unicode-xid"
version = "0.2.6"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "ebc1c04c71510c7f702b52b7c350734c9ff1295c464a03335b00bb84fc54f853"

[[package]]
name = "unty"
version = "0.0.4"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "6d49784317cd0d1ee7ec5c716dd598ec5b4483ea832a2dced265471cc0f690ae"

[[package]]
name = "urlencoding"
version = "2.1.3"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "daf8dba3b7eb870caf1ddeed7bc9d2a049f3cfdfae7cb521b087cc33ae4c49da"

[[package]]
name = "valuable"
version = "0.1.1"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "ba73ea9cf16a25df0c8caa16c51acb937d5712a8429db78a3ee29d5dcacd3a65"

[[package]]
name = "virtue"
version = "0.0.18"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "051eb1abcf10076295e815102942cc58f9d5e3b4560e46e53c21e8ff6f3af7b1"

[[package]]
name = "wasi"
version = "0.11.1+wasi-snapshot-preview1"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "ccf3ec651a847eb01de73ccad15eb7d99f80485de043efb2f370cd654f4ea44b"

[[package]]
name = "windows-core"
version = "0.100.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "803590c6856f51d15fa2e9fabe4f4703122c8737f72ef2741b4ac09d4c2192f5"
dependencies = [
 "windows-implement",
 "windows-interface",
 "windows-link 0.100.0",
 "windows-result",
 "windows-strings",
]

[[package]]
name = "windows-implement"
version = "0.100.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "1bc1bc82e5a1b1a4d7255861b07881a0407b552f50a4d8543c0c7276fa96f6e8"
dependencies = [
 "proc-macro2",
 "quote",
 "syn 2.0.119",
]

[[package]]
name = "windows-interface"
version = "0.100.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "b3f7005c3b757b9b82c2f40c0e71094ff1080adddaf3e8b6ce99b545d3c48796"
dependencies = [
 "proc-macro2",
 "quote",
 "syn 2.0.119",
]

[[package]]
name = "windows-link"
version = "0.2.1"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "f0805222e57f7521d6a62e36fa9163bc891acd422f971defe97d64e70d0a4fe5"

[[package]]
name = "windows-link"
version = "0.100.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "9b39de7c7fe78858b0144c50c3fc000bab3be17d5e9b85b1053871693c7f7415"

[[package]]
name = "windows-result"
version = "0.100.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "44873a1ef61c85d5e2991db91fe656cfcf0731097e00dff1ac860f1cb3b752a0"
dependencies = [
 "windows-link 0.100.0",
]

[[package]]
name = "windows-strings"
version = "0.100.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "6a70b590c684f1d2854f74999896f7c0558f1bdde62f599088599e20ea1d2f60"
dependencies = [
 "windows-link 0.100.0",
]

[[package]]
name = "windows-sys"
version = "0.61.2"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "ae137229bcbd6cdf0f7b80a31df61766145077ddf49416a728b02cb3921ff3fc"
dependencies = [
 "windows-link 0.2.1",
]

[[package]]
name = "winnow"
version = "1.0.5"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "8c3b93199df0ab874cdf0c6a94f0a0dc3423fe41f1cafb62b8bd7b1deb277aef"
dependencies = [
 "memchr",
]

[[package]]
name = "wireframe"
version = "0.4.0-alpha1"
dependencies = [
 "async-trait",
 "bincode",
 "bytebudget",
 "bytes",
 "dashmap",
 "derive_more",
 "futures",
 "leaky-bucket",
 "log",
 "loom",
 "metrics",
 "monotony",
 "serde",
 "socket2",
 "static_assertions",
 "thiserror",
 "tokio",
 "tokio-stream",
 "tokio-util",
 "tracing",
]

[[package]]
name = "wireframe-audition"
version = "0.1.0"
dependencies = [
 "bytes",
 "frame-limit-adapters",
 "rstest",
 "tokio-util",
 "wireframe",
]
```

## Reproduction

Run these commands from the Cuprum checkout root. The temporary
`frame-limit-adapters/`, `wireframe-audition/`, and `wireframe/` directories
are created there and are not tracked.

_Table 1: Retained evidence blocks and their reproduction paths._

| Evidence block                             | Destination                                            |
| ------------------------------------------ | ------------------------------------------------------ |
| Adapter crate manifest                     | `frame-limit-adapters/Cargo.toml`                      |
| Adapter lockfile                           | `frame-limit-adapters/Cargo.lock`                      |
| Shared constants, baseline, and test trait | `frame-limit-adapters/src/lib.rs`                      |
| Candidate adapters                         | `frame-limit-adapters/src/candidates.rs`               |
| Boundary tests                             | `frame-limit-adapters/tests/frame_limit_boundaries.rs` |
| Checked arithmetic tests                   | `frame-limit-adapters/tests/checked_arithmetic.rs`     |
| Integration harness manifest               | `wireframe-audition/Cargo.toml`                        |
| Integration harness lockfile               | `wireframe-audition/Cargo.lock`                        |
| Integration test target                    | `wireframe-audition/tests/frame_length_audition.rs`    |

```sh
# 1. Clone Wireframe at the pinned revision.
git clone https://github.com/leynos/wireframe.git wireframe
git -C wireframe checkout d843b1ae7c1be6734956a552d19c5e318c8f8388

# 2. Create the adapter crate directories and save each block at its Table 1
#    destination. Do not regenerate the lockfile: the locked runs use exactly
#    the recorded graph.
mkdir -p frame-limit-adapters/src frame-limit-adapters/tests

# 3. Create the integration harness directories and save its blocks.
mkdir -p wireframe-audition/tests

# 4. Run the adapter tests on the recorded stable compiler.
(cd frame-limit-adapters && cargo +1.100.1 test --locked && \
  cargo +1.100.1 test --locked --release && \
  cargo +1.100.1 clippy --locked --all-targets -- -D warnings)

# 5. Run the adapter tests on Cuprum's 1.88.0 toolchain.
(cd frame-limit-adapters && cargo +1.88.0 test --locked)

# 6. Copy the harness lockfile above into wireframe-audition/Cargo.lock,
#    then run the integration test against it.
(cd wireframe-audition && RUSTFLAGS='-D warnings' cargo +1.100.1 test \
  --locked --test frame_length_audition)

# 7. Run the Wireframe codec regressions in the pinned checkout.
(cd wireframe && cargo +nightly-2026-12-02 test --locked --lib frame_codec && \
  cargo +nightly-2026-12-02 test --locked --lib codec::tests)

# 8. Run the focused Cuprum baselines.
(cd rust && cargo +1.88.0 test --locked -p cuprum-streams --lib \
  buffer_size_tests && \
  cargo +1.88.0 test --locked -p cuprum-rust --lib stream_error_tests)
```

Both lockfiles above are used unchanged; the locked commands do not regenerate
them.

## Measured results

- Adapter crate, debug: 31 passed (1 generated Nutype test, 11 checked
  arithmetic cases including the inherent-method surface, 12 boundary and
  rejection cases, 4 passing doctests, and 3 compile-fail doctests).
- Adapter crate, release: 31 passed.
- Adapter crate on Rust 1.88.0: 31 passed.
- Adapter Clippy: clean with `-D warnings`.
- Wireframe integration harness: 12 passed with
  `RUSTFLAGS='-D warnings'` on stable 1.100.1.
- Wireframe library: 11 `frame_codec` tests and 67 `codec::tests` passed under
  `nightly-2026-12-02`.
- Cuprum baselines: 5 `buffer_size_tests` and 26 `stream_error_tests` passed
  under Rust 1.88.0.

## Limits

The frame-length evidence ran only on `x86_64-unknown-linux-gnu`. It does not
build a 32-bit Wireframe client or server; the companion
[BufferSize audition](buffer-size-representation-audition.md) owns the 32-bit
conversion evidence. No numeric serializer was exercised, because the
configuration values have no serialization contract. The Wireframe codec
commands are regressions of the pinned source, not a second implementation of
the candidate crates.
