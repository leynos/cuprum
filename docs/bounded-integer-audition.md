# Bounded-integer audition: frame-length clamping

## Status

Audition complete for the frame-length workload. The companion `BufferSize`
audition in [Cuprum #777](https://github.com/leynos/cuprum/issues/777) has
landed and retains the handwritten wrapper. The combined outcome retains both
handwritten policies, and no general numeric default is selected.

## Date

2026-12-07.

## Scope

This note records the evidence for
[Cuprum #778](https://github.com/leynos/cuprum/issues/778): whether `deranged`,
`bounded-integer`, or `nutype` should replace Wireframe's handwritten
frame-length clamp. It compares that clamping workload with Cuprum's rejecting
`BufferSize` boundary, which
[Cuprum #777](https://github.com/leynos/cuprum/issues/777) auditions in the
landed
[BufferSize representation audition](buffer-size-representation-audition.md).
Wireframe's duplicated client and server policy is owned by
[Wireframe #992](https://github.com/leynos/wireframe/issues/992); this note
does not modify Wireframe and does not duplicate that consolidation. The shared
bounding-primitives trackers are
[Cuprum #757](https://github.com/leynos/cuprum/issues/757) and
[Wireframe #987](https://github.com/leynos/wireframe/issues/987).

The audition is disposable evidence. It adds no production dependency, generic
factory, shared macro, or toolchain change.

## Inputs and policy under test

The Wireframe baseline was inspected at commit
`d843b1ae7c1be6734956a552d19c5e318c8f8388`, where
`LengthDelimitedFrameCodec::new`, `ClientCodecConfig::max_frame_length`, and
`WireframeApp::buffer_capacity` apply the same policy:

- the configured maximum is clamped to the inclusive range 64 bytes to
  16 MiB;
- the 64-byte floor constrains the configured maximum, not a payload length;
- the client and server defaults remain 1024 bytes;
- the server uses a four-byte big-endian prefix and reports an oversized frame
  as a structured `FramingError::OversizedFrame`;
- a client prefix narrower than four bytes reports the configured maximum but
  clips the enforceable payload budget to what the prefix can declare.

The Cuprum baseline is `BufferSize::new` in
[`rust/cuprum-streams/src/lib.rs`](../rust/cuprum-streams/src/lib.rs). It takes
an `i64`, rejects non-positive input, performs a checked conversion to `usize`,
and rejects values above 1 GiB. Each failure has a distinct stable message. The
native entry points default to 65,536 bytes, and the Python adapter applies the
same accepted range through `_validate_buffer_size`. The rejection message can
differ on 32-bit targets: for 4,294,967,296, Python reports the 1 GiB cap error
before the native conversion, while `BufferSize::new` reports
`buffer_size is too large`. The companion note records the exact 32-bit
messages.

_Table 1: Candidate versions, features, and declared compatibility._

| Candidate         | Version | Requested features | Resolved features                    | Declared `rust-version` |
| ----------------- | ------- | ------------------ | ------------------------------------ | ----------------------- |
| `deranged`        | 0.5.9   | none; defaults off | none                                 | 1.85.0                  |
| `bounded-integer` | 0.6.2   | none; defaults off | none                                 | not declared            |
| `nutype`          | 0.8.0   | none; defaults off | `nutype_macros` default (proc macro) | not declared            |

The adapter crate was compiled with stable
`rustc 1.100.1 (20ddd0171 2026-11-25)` and `cargo 1.100.1`, targeting
`x86_64-unknown-linux-gnu`. A compatibility run on Cuprum's `1.88.0` toolchain
also passed. Wireframe declares `rust-version = "1.95"`, so the integration
harness was built with stable 1.100.1 while the Wireframe repository's own
tests used its pinned `nightly-2026-12-02`.

## Adapters

Each candidate is wrapped in the same named adapter. The baseline is the
three-line handwritten clamp; every candidate constructor is private behind the
adapter, and the inner value is never mutable.

```rust
pub const MIN_FRAME_LENGTH: usize = 64;
pub const MAX_FRAME_LENGTH: usize = 16 * 1024 * 1024;

pub const fn clamp_frame_length(value: usize) -> usize {
    if value < MIN_FRAME_LENGTH {
        MIN_FRAME_LENGTH
    } else if value > MAX_FRAME_LENGTH {
        MAX_FRAME_LENGTH
    } else {
        value
    }
}
```

Deranged supplies the clamping and rejecting constructors directly, and its
checked arithmetic accepts the inner primitive:

```rust
pub struct DerangedFrameLimit(RangedUsize<MIN_FRAME_LENGTH, MAX_FRAME_LENGTH>);

impl DerangedFrameLimit {
    pub const fn new_saturating(value: usize) -> Self {
        Self(RangedUsize::new_saturating(value))
    }

    pub const fn new(value: usize) -> Option<Self> {
        match RangedUsize::<MIN_FRAME_LENGTH, MAX_FRAME_LENGTH>::new(value) {
            Some(inner) => Some(Self(inner)),
            None => None,
        }
    }

    pub const fn get(self) -> usize { self.0.get() }
}
```

Bounded Integer has the same shape:

```rust
pub struct BoundedFrameLimit(BoundedUsize<MIN_FRAME_LENGTH, MAX_FRAME_LENGTH>);

impl BoundedFrameLimit {
    pub const fn new_saturating(value: usize) -> Self {
        Self(BoundedUsize::new_saturating(value))
    }

    pub const fn new(value: usize) -> Option<Self> {
        match BoundedUsize::<MIN_FRAME_LENGTH, MAX_FRAME_LENGTH>::new(value) {
            Some(inner) => Some(Self(inner)),
            None => None,
        }
    }

    pub const fn get(self) -> usize { self.0.get() }
}
```

Nutype validates construction but has no built-in clamping constructor. The
adapter clamps first and then calls the generated `try_new`; a separate raw
`try_new` path demonstrates rejection. A custom `with` sanitizer could clamp
instead, but the explicit adapter clamp keeps rejection demonstrable:

```rust
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum FrameLimitError {
    BelowMinimum,
    AboveMaximum,
}

#[nutype(
    validate(greater_or_equal = 64, less_or_equal = 16_777_216),
    derive(Clone, Copy, Debug, Eq, PartialEq),
)]
struct FrameLengthValue(usize);

pub struct NutypeFrameLimit(FrameLengthValue);

impl NutypeFrameLimit {
    pub fn new_saturating(value: usize) -> Result<Self, FrameLimitError> {
        Self::try_new(clamp_frame_length(value))
    }

    pub fn try_new(value: usize) -> Result<Self, FrameLimitError> {
        match FrameLengthValue::try_new(value) {
            Ok(inner) => Ok(Self(inner)),
            Err(FrameLengthValueError::GreaterOrEqualViolated) => {
                Err(FrameLimitError::BelowMinimum)
            }
            Err(FrameLengthValueError::LessOrEqualViolated) => {
                Err(FrameLimitError::AboveMaximum)
            }
        }
    }
}
```

## Boundary results

All four representations produced the same effective maximum for every
requested input. The real client configuration, direct server constructor, and
application builder matched both the baseline and the candidates.

_Table 2: Clamping and rejection at the requested boundaries._

| Requested    | Effective maximum | Checked constructor |
| ------------ | ----------------- | ------------------- |
| 0            | 64                | rejected            |
| 63           | 64                | rejected            |
| 64           | 64                | accepted            |
| 65           | 65                | accepted            |
| 16,777,215   | 16,777,215        | accepted            |
| 16,777,216   | 16,777,216        | accepted            |
| 16,777,217   | 16,777,216        | rejected            |
| `usize::MAX` | 16,777,216        | rejected            |

The server encoder accepted a payload of exactly the effective maximum and
rejected one byte more with `OversizedFrame { size, max }`. A declared length
one byte over the maximum was rejected on both `decode` and `decode_eof` with
the same structured error. One-byte payloads still round-tripped with the
maximum configured at its 64-byte floor.

The untouched defaults remained 1024 bytes on the client, the server codec, and
the application builder, and the client default prefix remained four bytes,
big-endian.

A client configured at 16 MiB with a two-byte prefix reported the configured
maximum through `max_frame_length_value`, reported a 65,535-byte budget through
`max_payload_length`, and enforced that budget in the inner codec. A
65,535-byte payload round-tripped; 65,536 bytes were rejected with
`io::ErrorKind::InvalidInput`. A three-byte prefix similarly reported the
configured maximum while clipping the enforceable payload to 16,777,215 bytes.

## Checked arithmetic

Every adapter's checked addition, subtraction, and multiplication was compared
with an independent oracle that applies `usize` checked arithmetic and then
validates the result against the configured range. All four agreed on every
case.

_Table 3: Checked arithmetic against the primitive oracle._

| Operation         | Oracle result | Adapter result | Classification                   |
| ----------------- | ------------- | -------------- | -------------------------------- |
| 64 + 64           | 128           | 128            | success                          |
| 16,777,215 + 1    | 16,777,216    | 16,777,216     | success at the ceiling           |
| 16,777,216 + 1    | none          | none           | representable, outside the range |
| 64 + `usize::MAX` | none          | none           | primitive overflow               |
| 16,777,216 - 1    | 16,777,215    | 16,777,215     | success                          |
| 64 - 1            | none          | none           | representable, below the floor   |
| 64 - 65           | none          | none           | primitive underflow              |
| 4096 * 4096       | 16,777,216    | 16,777,216     | success at the ceiling           |
| 4096 * 4097       | none          | none           | representable, outside the range |
| 64 * `usize::MAX` | none          | none           | primitive overflow               |

Deranged and Bounded Integer provide these operations natively over the inner
primitive. The handwritten and Nutype adapters require small adapter methods
that combine primitive checked arithmetic with range validation. Nutype
generates no arithmetic of its own.

The companion audition independently exercised the same clamp boundary. Its
Wireframe clamp probe produced the same values for every requested boundary,
and showed that a clamped addition saturates at the maximum for the legacy
clamp and the Nutype sanitizer, while checked addition returns `None` for
Deranged and Bounded Integer. The divergence is policy, not arithmetic overflow.

## Construction safety and API surface

_Table 4: Construction and mutation surface of each representation._

| Representation | Clamping                   | Rejection         | Rejection detail | Const             | Default              | Bypass                                                                                |
| -------------- | -------------------------- | ----------------- | ---------------- | ----------------- | -------------------- | ------------------------------------------------------------------------------------- |
| Handwritten    | explicit                   | explicit `Option` | none             | yes               | none                 | none                                                                                  |
| Deranged 0.5.9 | `new_saturating`           | `new`, `TryFrom`  | none             | `new_static`      | none for `Ranged*`   | `new_unchecked`, `narrow_unchecked`, and unchecked arithmetic are `unsafe`            |
| Bounded 0.6.2  | `new_saturating`           | `new`, `TryFrom`  | none             | `const_new`       | only when `MIN` is 0 | `new_unchecked`, `new_ref_unchecked`, `new_mut_unchecked`, and `get_mut` are `unsafe` |
| Nutype 0.8.0   | adapter clamp or sanitizer | `try_new`         | bound-specific   | opt-in `const_fn` | opt-in derive        | none with default features                                                            |

The adapter types keep their representation private. Compile-fail doctests
confirm that the field cannot be read or mutated from outside, and positive
controls confirm that the checked constructors remain usable. Deranged and
Bounded Integer expose no infallible conversion from the raw primitive:
`TryFrom` rejects values outside the range, and the outward conversion to the
primitive is safe. Both expose unsafe unchecked paths; safe adapter code cannot
reach them. Deranged's unsafe surface includes `new_unchecked`,
`narrow_unchecked`, and unchecked arithmetic. Bounded Integer's includes
`new_unchecked`, `new_ref_unchecked`, `new_mut_unchecked`, and `get_mut`.
Nutype's `new_unchecked` and `derive_unchecked` features were not enabled, and
no `Deref`, `AsRef`, `From`, or `DerefMut` derive was requested.

The companion audition measured the generated surface in the using crate: the
const-generic forms emitted no vendor unsafe code, while the `bounded_integer!`
macro form emitted 32 unsafe tokens. This audition used the const-generic form,
matching the companion.

## Comparison with the `BufferSize` workload

The two workloads enforce different policies. Wireframe clamps an unsigned
configuration value and never reports a rejection. Cuprum's `BufferSize`
accepts a signed `i64` but rejects non-positive values; it distinguishes that
rejection from conversion overflow and from values above the 1 GiB cap.

_Table 5: Policy fit by workload._

| Requirement                                                           | Deranged | Bounded Integer | Nutype                     | Handwritten    |
| --------------------------------------------------------------------- | -------- | --------------- | -------------------------- | -------------- |
| Explicit clamping (frame length)                                      | yes      | yes             | adapter clamp or sanitizer | yes            |
| Rejection (BufferSize)                                                | yes      | yes             | yes                        | yes            |
| Rejection reason (BufferSize)                                         | no       | no              | yes                        | caller-defined |
| Signed input, rejecting non-positive, checked conversion (BufferSize) | no       | no              | no                         | yes            |
| Checked arithmetic (frame length)                                     | yes      | yes             | no                         | adapter code   |
| Const construction (frame length)                                     | yes      | yes             | opt-in                     | yes            |
| Runtime dependencies (defaults off)                                   | none     | none            | none                       | none           |
| Build-time dependency surface                                         | none     | none            | proc macro                 | none           |

The `Handwritten` column records the existing implementation for each workload:
the `BufferSize` wrapper for the signed-input row, and the frame-length clamp
for the construction and arithmetic rows. The `BufferSize` wrapper accepts an
`i64` but rejects non-positive values, then distinguishes conversion overflow
from values above the 1 GiB cap. A candidate adapter can add the signed-input
and conversion checks before construction; `no` records that the type itself
does not provide them.

The candidates do not remove the `BufferSize` validation policy. An adapter can
run the positivity check, the checked conversion, and the cap check before it
constructs a candidate value, and it can return the same three messages. That
retains the error fidelity, but the adapter still owns the policy and the
mapping; the candidate then adds the representation, const construction, and
checked arithmetic. Deranged and Bounded Integer collapse an unguarded
rejection into `None` unless the adapter checks first, while Nutype preserves a
bound-specific reason but has no arithmetic and needs adapter code to clamp.

The difference is therefore adapter cost and where the policy lives, not an
inherent loss of error fidelity. A shared numeric default is not selected: the
two workloads need different adapter behaviour, and the companion audition
landed with the same retention decision. The absence of a default is not
because one type cannot be wrapped to preserve either policy.

For the frame-length workload alone, Deranged and Bounded Integer are
equivalent on the safe surface: both supply saturating and rejecting
constructors, const construction, and checked arithmetic, with no resolved
features or runtime dependencies. Their unsafe surfaces differ rather than
rank. Deranged exposes `new_unchecked`, `narrow_unchecked`, and unchecked
arithmetic operations; Bounded Integer exposes `new_unchecked`,
`new_ref_unchecked`, `new_mut_unchecked`, and `get_mut`. The first has more
unsafe arithmetic entry points, and the second has a mutable unchecked path.
The audition records those different shapes rather than ranking them, so it
expresses no preference between the two. Nutype has no built-in clamping
constructor; a custom sanitizer can clamp, but it supplies no arithmetic and
its proc-macro build surface is disproportionate for a three-line clamp.

The companion
[BufferSize representation audition](buffer-size-representation-audition.md)
landed with the same decision and supplies the rejection-side detail this
framing workload does not exercise. It found that all three candidates validate
the range but lose the target-dependent conversion detail, so each adapter must
re-derive the three-message precedence that the handwritten wrapper already
states once. It also ran the 32-bit cross-check that this note leaves to the
companion. The combined evidence retains both handwritten policies and selects
no general numeric default.

## Outcome

- Retain the handwritten frame-length clamp. The candidate representations
  preserve behaviour, but none removes the policy, improves error fidelity, or
  simplifies the three-line baseline enough to justify a production dependency.
- Retain the handwritten `BufferSize` rejection, matching the landed
  [companion audition](buffer-size-representation-audition.md). Do not select a
  general numeric default from either workload alone; the two policies diverge
  on clamping versus rejection.
- If a crate is later adopted for a clamping boundary, this audition does not
  prefer Deranged or Bounded Integer: both provide the required safe surface,
  and both expose unsafe unchecked paths. Use Nutype only where bound-specific
  rejection reasons matter more than arithmetic and clamping.
- Leave the client and server consolidation to
  [Wireframe #992](https://github.com/leynos/wireframe/issues/992). This
  audition's boundary table and codec checks can inform that change without
  blocking it.

## Validation evidence

The audition used two disposable crates outside the repository: a standalone
adapter crate and an integration harness that depends on both the adapters and
the pinned Wireframe source. The adapter crate's boundary and arithmetic tables
were executed in debug and release, and the compatibility run used Cuprum's
Rust 1.88.0 toolchain.

The complete harness source, manifests, lockfile, and test implementations are
preserved in the
[audition evidence record](bounded-integer-audition-evidence.md). The commands
below run against those sources.

The adapter commands ran from the standalone adapter crate. The integration
command ran from the integration harness. The Wireframe codec commands ran from
the pinned Wireframe checkout. The Cuprum commands ran from the repository's
`rust/` directory.

_Table 6: Commands and outcomes._

| Workload                     | Command                                                                            | Outcome   |
| ---------------------------- | ---------------------------------------------------------------------------------- | --------- |
| Adapter boundaries, debug    | `cargo +stable test --locked --offline`                                            | 31 passed |
| Adapter boundaries, release  | `cargo +stable test --locked --release --offline`                                  | 31 passed |
| Adapter lint                 | `cargo +stable clippy --locked --all-targets --offline -- -D warnings`             | clean     |
| Adapter on Cuprum's floor    | `cargo +1.88.0 test --locked --offline`                                            | 31 passed |
| Wireframe integration        | `RUSTFLAGS='-D warnings' cargo +stable test --locked --test frame_length_audition` | 12 passed |
| Wireframe codec regression   | `cargo +nightly-2026-12-02 test --locked --lib frame_codec`                        | 11 passed |
| Wireframe codec module       | `cargo +nightly-2026-12-02 test --locked --lib codec::tests`                       | 67 passed |
| Cuprum `BufferSize` baseline | `cargo +1.88.0 test --locked -p cuprum-streams --lib buffer_size_tests`            | 5 passed  |
| Cuprum stream errors         | `cargo +1.88.0 test --locked -p cuprum-rust --lib stream_error_tests`              | 26 passed |

The 31 adapter tests comprise one generated Nutype validation test, 11 checked
arithmetic cases including the inherent-method surface, 12 boundary and
rejection cases, 4 passing doctests, and 3 compile-fail doctests. The 12
integration tests cover the boundary parity, defaults, server encoder and both
decoder paths, the two-byte and three-byte client prefixes, and the below-floor
payload case. The focused Cuprum tests confirm that the handwritten
`BufferSize` boundary and its error classification are unchanged.

## Known gaps

- The companion `BufferSize` audition supplies the target-dependent conversion
  evidence, including a 32-bit Rust cross-check; this frame-length evidence was
  executed on `x86_64-unknown-linux-gnu` only.
- The frame-length evidence uses Wireframe's public APIs at the pinned revision;
  it does not build a 32-bit Wireframe client or server.
- Numeric serialization was not exercised. Neither configuration value has a
  serialization contract; Wireframe's message serializer and length prefix are
  separate from the configuration number. No Serde feature was enabled.
- Wireframe's pinned revision predates any consolidation from #992. The
  boundary table should be rechecked against the consolidated policy when that
  change lands.
