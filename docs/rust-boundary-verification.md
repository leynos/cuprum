# Rust boundary verification and unsafe inventory

## Status and scope

This document records the initial unsafe-code audit for issue [issue 379]. The
inventory is anchored to baseline commit
[`34a59eac4cd13de82c3730d4b569eeaefbb5ee61`](https://github.com/leynos/cuprum/tree/34a59eac4cd13de82c3730d4b569eeaefbb5ee61)
and covers Unix, Linux, and Windows conditional code, test targets, and
PyO3-generated foreign-function interface (FFI) paths. It concerns Rust
unsafety only; the separately named `cuprum.unsafe` command namespace is out of
scope.

The implemented architecture has two Rust libraries behind the original
extension crate. `cuprum-streams` owns safe stream policy, pump state
transitions, error classification, and the policy wrapper around the
`encoding_rs` incremental UTF-8 replacement decoder, and enforces
`unsafe_code = "forbid"` for library and test targets. `cuprum-native-io` owns
the smallest necessary descriptor/handle and syscall surface. The existing
`cuprum-rust` crate remains the thin PyO3/maturin integration crate and is the
only caller of the raw-resource constructors. The approved unsafe-bearing crate
set is therefore `cuprum-native-io` and the PyO3 integration boundary in
`cuprum-rust`; `cuprum-streams` is the safe crate. Since issue [#758], that
crate delegates incremental UTF-8 replacement to `encoding_rs` 0.8.44, which
sets the workspace's Rust 1.88.0 floor.

No row below is proof that the target architecture or its verification is
complete. “Existing coverage” describes baseline tests or models; “gap” is work
required by issue #379.

The baseline scan found no `unsafe fn`, `unsafe impl`, or unsafe trait
implementation. Every explicit unsafe block is represented in Table 1; the
generated PyO3 operations are recorded separately because their expansion is
not visible in the source scan.

## Baseline inventory

Table 1. Rust unsafe operations and their proposed boundary.

| Baseline location                              | Operation and obligations                                                                                                                                                                                                                                                                      | Caller or entry point                                                                                  | Proposed destination                                                                                                                     | Existing coverage and gap                                                                                                                                                                                                                      |
| ---------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `rust/cuprum-rust/src/lib.rs:224-228`          | `OwnedFd::from_raw_fd` reconstructs an owning Unix descriptor. The integer must identify a live descriptor, remain valid during the operation, and not be closed or reused concurrently. The borrow path must suppress the reconstructed owner's drop on normal, error, and real unwind paths. | `rust_pump_stream` and `rust_consume_stream`, ultimately called by Python with a transport descriptor. | `cuprum-native-io` borrowed-reader constructor with a lifetime-bearing safe API; raw validity stays at the audited integration boundary. | `lib_tests.rs` checks borrowed-reader success and panic paths and checks the descriptor remains open. The Kani model checks drop counts only; it does not execute `close(2)` or a real panic unwind.                                           |
| `rust/cuprum-rust/src/lib.rs:246-250`          | `ManuallyDrop` is the ownership guard around the reconstructed reader. Any replacement must preserve caller ownership without a trailing `mem::forget` that is skipped during unwind. The consumed writer must still drop exactly once.                                                        | `pump_stream` and `consume_stream`.                                                                    | `cuprum-native-io` typed borrowed/owned resource handles, with safe stream callers unable to confuse the two.                            | Real descriptor regression tests exist. The historical trailing-`mem::forget` unwind error must remain a deliberate fault in verification or test harnesses.                                                                                   |
| `rust/cuprum-rust/src/lib.rs:253-260`          | `File::from_raw_handle` reconstructs an owning Windows handle. The handle must be a valid, uniquely transferred, pointer-sized native handle and must not be closed or reused concurrently; drop must close it once.                                                                           | Python's Windows handoff, after CRT descriptor conversion and duplication.                             | `cuprum-native-io` Windows ownership boundary.                                                                                           | Baseline source has no equivalent real Windows lifetime/unwind evidence in this crate. Add native handle tests and document Win32/CRT assumptions.                                                                                             |
| `rust/cuprum-rust/src/io_utils/mod.rs:222-228` | `libc::read` receives a live descriptor and a mutable, initialized buffer valid for `buffer.len()` writes. A non-negative result must fit the returned type; `EINTR`, EOF, and errors must preserve valid state.                                                                               | `read_stream` and the pump/consume loops.                                                              | `cuprum-native-io` checked read primitive returning only initialized, in-bounds bytes.                                                   | Baseline pipe, EOF, unreadable-descriptor, and injected-`EINTR` tests exist. Symbolic bounds, pointer/initialization proof, and native short/error tests remain pending.                                                                       |
| `rust/cuprum-rust/src/io_utils/mod.rs:265-277` | `libc::write` receives a live descriptor and an immutable, initialized slice. Partial writes, zero progress, `EINTR`, broken pipes, and byte conversion must not invalidate the slice or overflow accounting.                                                                                  | `classify_write` and the read/write pump fallback.                                                     | `cuprum-native-io` checked write primitive; safe `cuprum-streams` retains policy classification.                                         | Baseline injected partial-write, zero-progress, `EINTR`, broken-pipe, fatal-error, and overflow-adjacent tests exist. Native short writes and verifier witnesses for all accounting branches remain pending.                                   |
| `rust/cuprum-rust/src/splice/mod.rs:69-89`     | `libc::splice` uses two live descriptors, a valid length, and null offsets for pipe endpoints. `EINTR`, unsupported `EINVAL`, partial transfer, broken-pipe drain, and checked byte accumulation must preserve state.                                                                          | Linux pump path, selected before read/write fallback.                                                  | `cuprum-native-io` Linux-only syscall adapter with a safe result contract; policy and fallback remain in `cuprum-streams`.               | Baseline Linux pipe, regular-file fallback, broken-pipe drain, `EINTR`, generated sequence, and overflow tests exist. Verus cannot model the syscall directly; Kani/seam proof, Miri seam coverage, and native kernel evidence remain pending. |
| `rust/cuprum-rust/src/utf8.rs:78-89`           | `str::from_utf8_unchecked` requires that the `valid_up_to` prefix is both in bounds and valid UTF-8. An invalid prefix would create undefined behaviour.                                                                                                                                       | Incremental replacement decoder.                                                                       | Remove this avoidable unsafe operation; use checked conversion in safe `cuprum-streams`.                                                 | Baseline decoder, chunk-boundary, invalid-byte, and Kani model tests exist. The unchecked operation must not be carried into a boundary crate; update or remove its proof target after checked conversion.                                     |
| `rust/cuprum-rust/src/test_support.rs:8-15`    | `libc::pipe` fills a two-element buffer; after success both descriptors are fresh and exclusively owned before `OwnedFd::from_raw_fd`. Failure must not leak a partial result.                                                                                                                 | Unix unit and integration fixtures.                                                                    | Native boundary test support or a safe test seam in `cuprum-native-io`; safe crates must not import this helper.                         | Real descriptor tests depend on it. Move the unsafe setup with its failure contract and keep the tests as external-effect regressions.                                                                                                         |
| `rust/cuprum-rust/src/test_support.rs:18-29`   | `libc::dup` must return a valid new descriptor before `File::from_raw_fd` takes unique ownership; failure and drop must not leak or double-close.                                                                                                                                              | Read/write test helpers.                                                                               | Native boundary test support.                                                                                                            | Existing tests exercise duplicated reads and writes but do not constitute a verifier proof of all setup-failure paths. Add deliberate duplicate/setup faults.                                                                                  |
| `rust/cuprum-rust/src/test_support.rs:56-68`   | `fcntl(F_GETFD)` reads descriptor status without dereferencing memory; `EINTR` must retry and any other failure means closed.                                                                                                                                                                  | `fd_is_open` assertions in Unix tests.                                                                 | Native boundary test support: test-only, crate-private `fd_is_open` helper.                                                              | Useful real-close oracle exists. It must not create an unsafe loophole in `cuprum-streams`; retain it beside native descriptor tests.                                                                                                          |
| `rust/cuprum-rust/src/lib_tests.rs:217-220`    | Test-only `File::from_raw_fd` wraps a borrowed descriptor in `ManuallyDrop`; the test must not accidentally close the caller-owned descriptor.                                                                                                                                                 | Borrowed-reader panic/success regression.                                                              | Native boundary test support with the same borrowed contract.                                                                            | Existing real descriptor test is required evidence and must move with the boundary, rather than being deleted or made safe-looking through an unverified wrapper.                                                                              |

The baseline workspace had only `cuprum-rust` as a Cargo member and declared no
`unsafe_code = "forbid"` lint in `rust/Cargo.toml`. That was the inventory
conflict: abstract stream policy and native operations shared one crate, so
forbidding unsafe code there would reject valid native work. The current split
keeps the lint on `cuprum-streams`, including its test and helper targets, and
confines raw-resource construction to the two approved boundaries.

The baseline `str::from_utf8_unchecked` row was retired when the decoder moved
to a checked conversion. The checked decoder was itself replaced by
`encoding_rs` 0.8.44 for issue [#758]; the current decoder has no Cuprum-owned
unsafe operations. The dependency's internal unsafe is recorded in
[Dependency boundary: `encoding_rs`](#dependency-boundary-encoding_rs).

[#758]: https://github.com/leynos/cuprum/issues/758

## Current split

Table 2. Current crate responsibilities and safe/unsafe surfaces.

| Crate                   | Current responsibility                                                                                                                                                                                            | Unsafe policy and boundary                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| ----------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `rust/cuprum-streams`   | Safe stream orchestration, read/write and Linux `splice` policy, pump state machine, errors, and the policy wrapper around `encoding_rs` UTF-8 replacement decoding.                                              | `#![forbid(unsafe_code)]` at the crate root and in compile-contract tests. Unix receives `AsStream`/`OwnedStream`; Windows pump receives synchronous-stream capabilities and consume receives a borrowed CRT descriptor from the native boundary. The `encoding_rs` engine contains internal unsafe for its SIMD paths; that code is a trusted third-party dependency, not part of Cuprum's audited source surface.                                                                                                                                                                       |
| `rust/cuprum-native-io` | Lifetime-bound OS borrows, unique writer adoption, single read/write/splice and Windows CRT `_read` calls, checked native progress, Unix and Windows pipe fixtures, and close observation for native regressions. | Approved unsafe-bearing crate. Windows `SynchronousBorrowedStream` distinguishes a live borrow from a handle established as non-overlapped and synchronous. `adopt_writer` and `borrow_reader` are unsafe integration constructors with caller obligations. The CRT reader has no unsafe constructor: `duplicate_crt_reader` establishes owned, binary-mode descriptor state behind a safe signature, and `OwnedCrtFileDescriptor::as_borrowed` lends it under a lifetime. Every unsafe block has a local safety comment, and the crate denies unsafe operations inside unsafe functions. |
| `rust/cuprum-rust`      | Original `cdylib`/PyO3 module, argument validation, GIL release, error conversion, and the raw Python hand-off.                                                                                                   | Approved integration boundary. Unix calls `adopt_writer` and `borrow_reader`; Windows pump rejects raw handles, while consume duplicates its CRT descriptor into an owned binary-mode resource and lends that to the detached operation.                                                                                                                                                                                                                                                                                                                                                  |

The safe writer path is `cuprum_native_io::with_owned_writer`: generic drop
elaboration owns the transferred writer on normal return, error, and real
unwind, while the reader is borrowed for the operation. After a normal callback
return, the scope explicitly drops the writer; unwind relies on automatic RAII.
`fd_ownership_model.rs` now lives under `cuprum-native-io` as historical model
code; it is not the current implementation and does not observe OS close
effects. The production retention kernel used by the Windows adapter and its
real-unwind regression is `memory::with_retained_owner`.

Windows borrowed I/O carries a second, operational precondition beyond owner
lifetime. `rust/cuprum-native-io/src/windows.rs:19-45` makes
`SynchronousBorrowedStream` the capability consumed by `read_once`,
`write_once`, and `with_file` at
`rust/cuprum-native-io/src/windows.rs:207-262`. It represents a handle suitable
for blocking `ReadFile`/`WriteFile` semantics, not merely a live
`BorrowedHandle`. `synchronous_pipe` establishes that property at
`rust/cuprum-native-io/src/windows.rs:76-107` by forwarding to
`cuprum_native_io::pipe`, which now delegates anonymous-pipe creation to
`std::io::pipe`. Foreign integrations can use the unsafe constructors at
`rust/cuprum-native-io/src/lib.rs:76-113` or establish the capability at an
audited hand-off with `SynchronousBorrowedStream::new_unchecked` at
`rust/cuprum-native-io/src/windows.rs:30-39`. A bare Win32 handle has no
documented runtime mode query, so the property is established at creation,
duplication, or the audited hand-off rather than inferred from liveness.

### Pipe construction: standard library versus the removed constructors

Table 2b. Semantic audit of replacing the handwritten anonymous-pipe
constructors with `std::io::pipe`.

| Property                          | Previous constructor                                                  | `std::io::pipe` at Rust 1.87.0                                                         | Evidence class                                                                                                                               |
| --------------------------------- | --------------------------------------------------------------------- | -------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------- |
| Unix creation call                | `libc::pipe`, then two `OwnedFd::from_raw_fd` unsafe adoptions        | `pipe2(O_CLOEXEC)` on Linux/BSD-class targets; `pipe()` plus `set_cloexec()` elsewhere | Public std behaviour for the *call*; implementation evidence for the flags used                                                              |
| Unix close-on-exec                | Not set by the constructor, so endpoints were inheritable             | Both endpoints created close-on-exec                                                   | Implementation evidence, pinned at runtime by `pipe_tests::unix_endpoints_are_close_on_exec`                                                 |
| Windows creation call             | `CreatePipe` plus two `OwnedHandle::from_raw_handle` unsafe adoptions | `CreatePipe(..., null SECURITY_ATTRIBUTES, 0)`                                         | Public std behaviour for the *call*; implementation evidence for the argument values                                                         |
| Windows inheritance               | Not specified by the constructor                                      | Null security attributes mean the handles are non-inheritable                          | Microsoft `CreatePipe` contract, not a public `std` guarantee; pinned by `pipe_tests::windows_endpoints_are_non_inheritable_and_synchronous` |
| Windows synchronous I/O mode      | Not specified by the constructor                                      | Anonymous pipes support no asynchronous I/O, so every operation is synchronous         | Microsoft "Anonymous Pipe Operations"; **no runtime query exists**, so the nightly Windows lane is the only execution evidence               |
| Blocking behaviour                | Blocking `read`/`write`                                               | Blocking `ReadFile`/`WriteFile`, blocking `read`/`write`                               | Unchanged; covered by the runtime tests, which bound the write as well as the read                                                           |
| Error propagation                 | `io::Error::last_os_error()` from the raw call                        | `io::Result` returned by the standard library unchanged                                | Public `std` behaviour; `PumpError::Io` classification already tested                                                                        |
| Construction-failure cleanup      | Two unsafe adoptions had to agree, or an endpoint leaked              | No owner exists until `io::pipe` returns `Ok`, so a failure leaves nothing to clean up | Structural; the constructor holds no intermediate state                                                                                      |
| Cuprum-owned unsafe sites removed | Two per platform in the constructor                                   | None in the constructor                                                                | `pipe()` at `rust/cuprum-native-io/src/lib.rs:209-212` contains no unsafe block                                                              |

The synchronous-I/O row rests on docs rather than on a runtime observation.
Microsoft's "Anonymous Pipe Operations" states that asynchronous read and write
operations "are not supported by anonymous pipes", and that `lpOverlapped` is
"ignored when these functions are used with anonymous pipes", so every
operation on a `CreatePipe` end is synchronous whatever its handles carry.
Win32 still exposes no `GetHandleInformation`-style query for an overlapped
mode, so `pipe_tests::windows_endpoints_are_non_inheritable_and_synchronous`
can prove only the observable half: a real `write_once`/`read_once` round trip
through the capability wrapper. Executing the Windows lane is the only way to
exercise the creation mode itself, and a compiler bump requires re-checking
`library/std/src/sys/anonymous_pipe/windows.rs` and
`library/std/src/sys/pal/unix/pipe.rs`. Issue #428 tracks the wider
synchronous-compatible handle work; nothing here closes it, and the
`ProactorEventLoop` fallback described below is unchanged.

Two properties of the seam are stated over generated inputs in
`pipe_property_tests`: any bounded payload round trips byte-for-byte and is
followed by EOF, and EOF arrives only after the last writer owner closes,
whatever order the owners close in. Payload sizes cover the empty case, a
single byte, and both sides of one pipe buffer's capacity, so a reader that
stopped after its first chunk is caught rather than passing on a payload small
enough to arrive in one call. The write runs on its own thread under the same
deadline as the read, because a payload past the pipe buffer blocks `write`
until the reader drains it: bounding only the read would leave a stalled
transfer to wait out the CI job's limit instead of failing here. Writer-owner
sequences are generated per case and each intermediate close is followed by an
EOF probe, so an EOF reported while an owner is still live fails the case.
Failure persistence is disabled: a shrinking seed for a generated payload would
land a multi-kilobyte file inside the crate, and the bounded sizes the
strategies name are the interesting inputs anyway. These tests add no evidence
for the Windows synchronous-I/O row above; that row still rests on the
Microsoft contract plus the Windows lane's round-trip execution, and
`new_unchecked` at `rust/cuprum-native-io/src/pipe_tests.rs` remains an audited
external platform assumption rather than a proven lemma.

The Python dispatch continues to decline native pumping on Windows because
`ProactorEventLoop` subprocess pipes are overlapped. The cross-reference at
`cuprum/_pipeline_streams.py:65-78` keeps the production pump fallback tied to
the Rust capability rather than treating it as a lifetime-only decision.
Windows PyO3 pump still rejects raw handles; Windows consume accepts a borrowed
CRT descriptor and uses `_read`, while the Python wrapper duplicates it and
sets the duplicate to binary mode. Neither path turns an overlapped asyncio
handle into a synchronous resource.

## Current-operation inventory

Table 2a. Remaining unsafe operations and their current callers.

| Responsibility and source                                       | Raw operation and local obligation                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              | Caller and validation                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| --------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `cuprum-native-io::adopt_writer` (`src/lib.rs:63,77`)           | Unix `OwnedFd::from_raw_fd` (`:65`) and Windows `OwnedHandle::from_raw_handle` (`:80`) require a valid, open, uniquely transferred resource that is never concurrently closed or reused. Drop closes once on normal, error, and real-unwind paths.                                                                                                                                                                                                                                                                                                              | Unix PyO3 call at `rust/cuprum-rust/src/stream_pyfunctions.rs:72`; native tests `ownership_tests::{transferred_writer_closes_and_delivers_eof,owned_descriptor_reads_and_closes}` exercise adoption. Kani checks typed drop counts; native tests check close and EOF.                                                                                                                                                                                                                                                                                                                                              |
| `cuprum-native-io::borrow_reader` (`src/lib.rs:92,107`)         | Unix `BorrowedStream::borrow_raw` (`:94`) and Windows `BorrowedStream::borrow_raw` (`:110`) plus `SynchronousBorrowedStream::new_unchecked` (`:112`) require the owner to keep the same resource live for the returned lifetime and prevent close/reuse during GIL release, cancellation, and the callback.                                                                                                                                                                                                                                                     | Unix PyO3 calls at `rust/cuprum-rust/src/stream_pyfunctions.rs:77,109`; native regression `ownership_tests::borrowed_reader_survives` exercises the raw borrow contract. Safe `borrow` uses an existing `AsStream` lifetime.                                                                                                                                                                                                                                                                                                                                                                                       |
| Unix single-call I/O (`src/lib.rs:120,133`)                     | `libc::read` (`:124`) requires live descriptors and writable initialized storage; `libc::write` (`:136`) requires live descriptors and initialized readable storage. Checked conversion rejects out-of-bounds counts.                                                                                                                                                                                                                                                                                                                                           | `cuprum-streams` owns retry, short-I/O, classification, and accounting policy. Syscall and OS guarantees remain trusted.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| Linux `splice_once` (`src/lib.rs:158`)                          | `libc::splice` (`:166-173`) requires live pipe endpoints, valid length, and null offsets; partial results, `EINTR`, `EINVAL`, and broken-pipe drain must preserve state.                                                                                                                                                                                                                                                                                                                                                                                        | `cuprum-streams` selects fallback and drives the loop. Miri excludes unshimmed `libc::splice`; Linux native tests cover kernel effects.                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| Unix fixtures and observation (`src/lib.rs:209,225,255`)        | `pipe` (`:209-212`) delegates to `std::io::pipe` and converts each endpoint with the safe `From<PipeReader> for OwnedFd`; it contains no raw constructor. `fcntl(F_GETFD)` (`:225-242`) observes close state, and `F_GETFD` (`:255-270`) observes `FD_CLOEXEC`; both retry `EINTR` without granting ownership.                                                                                                                                                                                                                                                  | Native fixtures only. The fallible `descriptor_guard` `LockResult<MutexGuard>` serializes close observations in `ownership_tests.rs:22-32`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| Windows fixtures (`src/windows.rs:100,120,152`)                 | `pipe` is the cross-platform constructor above: `std`, not a Windows binding. `synchronous_pipe` (`:100-107`) records the non-overlapped creation contract `std` supplies. `fd_is_open` (`:120-137`) and `handle_is_inheritable` (`:152-160`) call `GetHandleInformation` to observe liveness and `HANDLE_FLAG_INHERIT` without ownership.                                                                                                                                                                                                                      | Windows tests use `synchronous_pipe` for the accepted path; the Windows CI lane executes `pipe_tests` and `cuprum-streams`' Windows regressions.                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| Windows borrowed I/O (`src/windows.rs:19-262`)                  | `SynchronousBorrowedStream` (`:19-45`) records blocking, non-overlapped suitability; `cap_std::fs::File::from_raw_handle` (`:259-262`) temporarily reconstructs a file, while `with_retained_owner` prevents closing the borrowed handle on return or unwind.                                                                                                                                                                                                                                                                                                   | Private adapter used only by `read_once`/`write_once` (`:207-248`). Generic `BorrowedHandle` cannot reach this safe API; `new_unchecked` is the documented audited boundary. Locked dependency is `cap-std 4.0.3`; `rust/dylint.toml` has no filesystem exclusion.                                                                                                                                                                                                                                                                                                                                                 |
| `cuprum-native-io::duplicate_crt_reader` (`src/windows_crt.rs`) | `libc::dup` duplicates the caller's CRT descriptor, and `_setmode` sets the duplicate to `O_BINARY`; the duplicate becomes an `OwnedCrtFileDescriptor` whose `Drop` closes it once. No unsafe constructor exists: the caller supplies a bare integer to a safe function that establishes ownership itself.                                                                                                                                                                                                                                                      | The only route to a `BorrowedCrtFileDescriptor`, which `as_borrowed` lends under a lifetime tied to its owner. Both the Python wrapper and a direct caller of `rust_consume_stream` get owned, binary-mode state before the GIL is released. The caller must still keep the source descriptor bound to its intended resource until `duplicate_crt_reader` returns, because `libc::dup` reads the number it is handed: a descriptor closed and reused before the duplicate exists would yield a duplicate of a different resource. Duplication does not modify the caller's own descriptor or its translation mode. |
| Windows CRT consume (`src/windows_crt.rs`)                      | `libc::read` links to CRT `_read`; the descriptor must remain open and synchronous, the output slice must be writable, and binary mode is established by `duplicate_crt_reader` rather than by the caller. `_set_errno`, `_set_doserrno`, `SetLastError`, `_get_doserrno`, `_get_errno`, and `GetLastError` access thread-local error slots; capture occurs immediately after failed `_read`. `read_crt_once` installs a thread-local invalid parameter handler for the call so `_read`'s own descriptor rejection returns rather than terminating the process. | `read_crt_once` is called only through the safe `cuprum-streams` adapter and the safe PyO3 hand-off, both of which can reach it only via an owned duplicate. Tests use CRT pipes for the accepted path and closed or write-only descriptors for the rejection path; the error mapping is a separately testable pure function. The closed-descriptor case runs in a child process, since the hazard is a process abort.                                                                                                                                                                                             |
| Windows rejected writer (`stream_pyfunctions_windows.rs:16-19`) | `OwnedStream::from_raw_handle` (`:48`) requires a valid, exclusively transferred handle. `drop(writer)` (`:17`) closes it, including if constructing the `OSError` unwinds, without asserting synchronous-I/O suitability.                                                                                                                                                                                                                                                                                                                                      | Windows `rust_pump_stream` adopts the transferred writer before validating the remaining arguments, then returns the raw-handle rejection. `test_rust_errno_windows::test_pump_rejects_raw_windows_handles` covers this safe Python boundary.                                                                                                                                                                                                                                                                                                                                                                      |
| PyO3 generated ABI                                              | `#[pyfunction]`, `#[pyo3(signature = ...)]`, `#[pymodule]`, and `wrap_pyfunction!` generate/register wrappers. Unix `Python::detach` (`stream_pyfunctions.rs:43`) requires `Send`, no Python-state access, and valid resource lifetimes through completion.                                                                                                                                                                                                                                                                                                     | Unix raw calls (`adopt_writer`, `borrow_reader`) and ABI: `stream_pyfunctions.rs:59-60,72,77,98-99,109`; Windows ABI, duplication, and rejection: `stream_pyfunctions_windows.rs:36-52,66-76`; module: `src/lib.rs:169-177`. PyO3/CPython/asyncio/GIL behaviour remains trusted.                                                                                                                                                                                                                                                                                                                                   |

There are no unsafe `Send`/`Sync` implementations or unsafe trait
implementations. Auto-trait results for typed handles and private `FnOnce`
callbacks, callback re-entrancy, panic/drop behaviour, and GIL release remain
explicit trust assumptions.

### Windows CRT compile-time contracts

ADR-027 keeps compile-time boundary contracts in the ordinary build graph, so
the Windows CRT capability is pinned by doctests rather than by `trybuild`.
Both contracts sit beside a positive control in the same doc comment.

The two are guarded differently.
`cuprum/unittests/test_compile_contracts_build_graph.py` pins the workspace's
`compile_fail` inventory, so deleting the first contract fails
`test_the_compile_fail_inventory_is_pinned`. The second contract is a
compile-pass doctest, which that inventory does not count, so deleting it would
not fail that test; it surfaces only as the Windows doctest lane losing a case.

| Contract                                      | Location                                            | What it pins                                                                                                                                                             |
| --------------------------------------------- | --------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Forging a borrowed CRT descriptor is refused  | `rust/cuprum-native-io/src/windows_crt.rs:27`       | `compile_fail,E0451`. `BorrowedCrtFileDescriptor` has private fields, so callers cannot assert ownership they do not hold; `as_borrowed` is the only constructor.        |
| `consume_crt_stream`'s public signature holds | `rust/cuprum-streams/src/windows_crt_consume.rs:34` | A compiling doctest binds the `cfg(windows)` re-export to a `for<'a> fn(BorrowedCrtFileDescriptor<'a>, BufferSize)` pointer, so a renamed or re-signatured export fails. |

Table 2b. The Windows CRT compile-time contracts and their positive controls.

The `cfg(windows)` gating itself has no `compile_fail` contract. A negative
case that names a name absent from the target cannot satisfy ADR-0027's control
requirement: the control has to import everything the negative case imports,
and on a host where the item does not exist there is no value for it to bind.
The gating is instead witnessed by the compiling doctest, which is compiled
only on Windows, and by the `Native contracts (windows-2022)` job: that job's
`--doc` step in `.github/workflows/rust-boundaries.yml` is the only lane that
compiles it, and the workflow comment there says so.

## Generated FFI and cross-language handoff

The following operations contain no explicit `unsafe` token in the baseline,
but are part of the trusted boundary and must be audited with the explicit
operations above. The Windows CRT consume adapter added for M3 is covered by
the current-operation inventory, while the baseline inventory above remains a
historical record.

- `#[pyfunction]` and `#[pyo3(signature = ...)]` on
  `rust/cuprum-rust/src/stream_pyfunctions.rs:59-60,98-99` generate Unix Python
  ABI wrappers. The Windows attributes are at
  `rust/cuprum-rust/src/stream_pyfunctions_windows.rs:36-37,66-67`. The Windows
  module is selected by `#[cfg(windows)]` at
  `rust/cuprum-rust/src/lib.rs:87-94`, so Linux coverage excludes those lines.
  `#[pymodule]` at `rust/cuprum-rust/src/lib.rs:169-177`, its compile-fail
  doctest, and the compile-pass doctests beside it cover macro shape and
  return-type contracts; they do not prove descriptor validity, ownership, or
  generated-wrapper unwind behaviour.
- `Python::detach` at `rust/cuprum-rust/src/stream_pyfunctions.rs:43` releases
  the Global Interpreter Lock (GIL) while native I/O runs. The detached
  operation must be `Send`, must not access Python state, and must keep every
  borrowed resource valid until completion. PyO3, CPython, and the
  operating-system ABI remain trusted dependencies; Miri should exclude the
  interpreter path and test the Rust seam separately.
- `cuprum/_pipeline_stream_fds.py` extracts transport descriptors, pauses the
  reader, and restores it after native completion (`:28-79`, `:111-142`). It
  changes both descriptors to blocking mode and records their previous modes
  (`:145-208`). These steps establish the conditions for a blocking native
  worker and must be undone even when setup or the worker fails.
- `cuprum/_pipeline_streams.py` duplicates the writer before executor
  submission (`:209-252`), passes the reader and duplicate to Rust, and waits
  for cleanup after cancellation (`:176-206`, `:277-312`). A duplicate that
  fails setup or submission must be closed exactly once. Once submitted, Rust
  owns the duplicate and the completion callback must wait for Rust's drop
  rather than close a possibly released or reused descriptor.
- `cuprum/_streams_rs.py` applies one order on both entry points: load the
  native module, validate `buffer_size`, validate the raw reader descriptor,
  apply the platform step, then call native. The shared helpers in
  `cuprum/_stream_argument_policy.py` normalize with `operator.index` and then
  check the `i64` extraction range, non-negativity, and the signed 32-bit
  descriptor range, matching the native boundary. The pump converts the reader
  before it transfers the writer, and Windows consume does not call `os.dup` or
  `msvcrt.setmode` until both checks pass. The Windows pump duplicates a native
  handle before closing its transferred CRT writer; Windows consume duplicates
  the borrowed CRT reader, sets only that duplicate to binary mode, and closes
  it after the detached call. A Python integer's range is not proof of
  validity, lifetime, or exclusivity. The caller must keep the reader open and
  prevent descriptor reuse until the native call returns: both entry points
  borrow the reader for that call, and only the pump's writer is adopted.

  `_prepare_native_reader` checks the platform ABI representation before writer
  ownership is transferred.
  `cuprum/unittests/test_streams_rs_reader_validation.py` pins that check for
  invalid readers: the reader is rejected before the writer duplicate is
  transferred, and nothing in `scripts/tests` enforces the order. This check
  establishes only that the integer can be represented and is non-negative. It
  does not establish that the resource is valid, remains alive, or is
  exclusively owned. Round 22's extension-required suite then passed 80 tests
  with 1 skip after buffer validation was restored before reader preparation;
  the round 21 property test caught that precedence regression. It preserves
  POSIX invalid-buffer error precedence and closes the duplicate on validation
  failure.

  Issue #659 extended that precedence to consume. Unix consume previously
  delegated descriptor validation to the native entry, and Windows consume
  validated after choosing to duplicate, so the class and message of a
  competing failure depended on the platform. Both wrappers now report the
  buffer first and apply the same raw-reader policy; the Windows duplication is
  downstream of both checks. `test_streams_rs_adapter_contract.py` and
  `test_streams_rs_helper_properties.py` pin the policy without the extension,
  and the extension-gated native-order and behavioural suites exercise the same
  order through the compiled boundary.

These Python functions are not Rust unsafe sites, but their tests are part of
the Rust boundary contract. In particular, preserve pause/block/duplicate/
submit/await-cleanup cancellation regressions, native-load and setup-failure
rollback tests, Windows duplicate-handle cleanup tests, and the consume
duplicate's binary-mode and close-on-setup-failure checks.

### Pinned PyO3 trust inventory

`rust/Cargo.lock` pins `pyo3`, `pyo3-ffi`, `pyo3-macros`, and
`pyo3-macros-backend` at 0.29.2. The following is an audit of the pinned local
sources and declarations. `cargo-expand` is unavailable, so actual macro
expansion was not executed; the macro rows use the pinned code-generation
sources. Cuprum's compile-contract tests and Python ABI tests exercise the
wrapper surface, but do not prove PyO3 internals or the CPython ABI.

| Trusted operation (pinned source)                                                                                                                                                                                                                                                                                             | Obligation, caller, and current evidence                                                                                                                                                                                                                                                                                                                    |
| ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Raw argument arrays and extraction: `pyo3/src/impl_/extract_argument.rs::{extract_arguments_fastcall,extract_arguments_tuple_dict,cast_function_argument,unwrap_required_argument}`; `pyo3-ffi/src/modsupport.rs::{PyArg_ParseTuple,PyArg_UnpackTuple}`; `core::hint::unreachable_unchecked` at the required-argument paths.  | PyO3 macros must establish non-null, valid argument arrays and required-argument presence before the unsafe casts/unreachable branch. Cuprum's compile-pass and compile-fail doctests on the `#[pymodule]` cover signatures and error shapes; pointer validity and the macro invariant remain assumed.                                                      |
| Borrowed and owned `PyObject` pointers: `pyo3/src/instance.rs::{Bound::from_borrowed_ptr,Bound::from_owned_ptr,Py::clone_ref,Py::drop_ref}` and `pyo3/src/internal/state.rs::{register_decref,ReferencePool}`.                                                                                                                | The GIL-attached caller must supply a live borrowed pointer or exactly one owned reference; each transfer must balance INCREF/DECREF, including deferred decref and finalization. Cuprum import/error tests exercise the integration, not PyO3's refcount implementation.                                                                                   |
| Method/module C ABI registration and static definitions: `pyo3/src/pyclass/create_type_object.rs::PyClassTypeBuilder::finalize_methods_and_properties`; `pyo3/src/impl_/pymodule.rs::{ModuleDef::init_multi_phase,__pyo3_pymodexport,__pyo3_pyinit}`; `pyo3-ffi/src/modsupport.rs::{PyModule_AddFunctions,PyModule_Create2}`. | Generated `PyMethodDef`/slot arrays, callback signatures, NUL-terminated names, and `PyInit_*`/Python 3.15 `PyModExport_*` symbols must match the selected CPython ABI and remain valid for module lifetime. Cuprum UI/import/build tests cover generated registration; ABI and loader guarantees are dependency assumptions.                               |
| Return, error, and null sentinels: `pyo3/src/impl_/callback.rs::{PyCallbackOutput,IntoPyCallbackOutput::convert}` and `pyo3/src/err/mod.rs::{PyErr::occurred,PyErr::take,PyErr::fetch}`.                                                                                                                                      | A callback must return the sentinel required by its C signature exactly when the Python error indicator is set, and must never dereference a null result. Cuprum error-mapping tests cover observed wrapper behaviour; the C ABI's sentinel contract is assumed.                                                                                            |
| Panic trampoline and attach guard: `pyo3/src/impl_/trampoline.rs::{trampoline,trampoline_unraisable}`, `pyo3/src/impl_/panic.rs::PanicTrap`, and `pyo3/src/internal/state.rs::{AttachGuard::attach,AttachGuard::drop}`.                                                                                                       | No Rust unwind may cross C; panic conversion, double-panic abort, attachment counts, and re-entrancy/finalization rules must hold. Cuprum real-unwind tests cover native resource cleanup only; PyO3's trampoline remains outside Cuprum proofs.                                                                                                            |
| Detach and finalization: `pyo3/src/marker.rs::{Ungil,Python::detach}`, `pyo3/src/internal/state.rs::SuspendAttach`, `pyo3-ffi/src/ceval.rs::{PyEval_SaveThread,PyEval_RestoreThread}`, and `pyo3-ffi/src/pylifecycle.rs::Py_IsFinalizing`.                                                                                    | The detached closure and result must satisfy `Ungil`, use no Python state, restore the same thread state, and avoid attach/decref after finalization. `rust/cuprum-rust/src/stream_pyfunctions.rs:43` plus Python cancellation tests cover Cuprum's hand-off; thread-state, GIL, and interpreter-lifecycle guarantees are trusted PyO3/CPython assumptions. |

## Verification matrix

Table 3. Verification evidence by boundary.

Historical Round 35 integrated local checks are green: the Python suite
recorded 1,568 passes and one skip in `/tmp/issue379-round35-test.log`, the
Rust suite recorded 115/115 tests with no skips, and the extension-required
suite recorded 80 passes and one skip. That historical run included nine
unsafe-code compiler probes, Windows cross-Clippy, and the development build.
The cached Kani setup check had already passed in Round 33, which remains
retained in the preceding reports. Hosted Windows/macOS runtime execution
passed on 2026-09-15: the `Rust boundary verification` run 35004943625
succeeded with its `Native contracts (windows-2022)`,
`Native contracts (macos-latest)`, and `Native contracts (ubuntu-latest)` jobs,
and the `CI` run 35004943782 succeeded with its
`Extension-gated tests (Windows Python/Rust boundary)` and
`Extension-gated tests (Python/Rust boundary)` jobs. The boundary workflow's
`extended` Kani/Miri job is skipped on pull requests by design, so these hosted
runs add no Kani/Miri coverage.

The current boundary contract is distinct from Round 35's historical nine-probe
run. It discovers all automatic and explicitly configured Cargo target roots,
requiring a source-level unsafe prohibition on each. Its current measured run
found the library and compile-contract target, compiled six unsafe probes, and
separately rejected unannotated future binary, build-script, example,
integration-test, and benchmark targets. A probe counts as rejected only when
every error the compiler reports is about unsafe code. A probe that also fails
for another reason, such as a type error or an unsupported compiler version,
fails the contract.
[ADR-011's 2026-09-20 addendum](adrs/adr-0011-audited-rust-boundaries.md#addendum-2026-09-20-lint-baseline-and-target-discovery)
records the implementation evolution, including Cargo's automatic-target
switches and the I/O boundary around discovery.

| Boundary and production surface                            | Property                                                                                                                                                                                                                                                                                     | Selected tool and executed subject                                                                                                                                                                                                                                                                                   | Assumptions and bounds                                                                                                                                                                                                                                                                                | Native or integration evidence                                                                                                                                                                  | Status and limitation                                                                                                                                                                                                                                                                                                                                                           |
| ---------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `cuprum-native-io` borrowed and owned Unix/Windows handles | Borrowed readers remain caller-owned; transferred writers close once on normal, error, and real unwind; no released/reused descriptor is touched. Windows synchronous I/O additionally requires `SynchronousBorrowedStream`, so a live generic handle cannot enter `read_once`/`write_once`. | Kani exercises the production `with_owned_writer` drop counter where Verus cannot represent OS handles or destructors. Miri also interprets the stream crate's safe `with_owned_writer` crossing with an in-memory writer. The direct Verus resource assessment is recorded below.                                   | Valid-live-resource, unique-transfer, no-concurrent-close, and Windows non-overlapped I/O remain caller contracts. Kani's symbolic exit is bounded and has coverage witnesses. The writer callback receives an immutable reference, so it cannot replace or move the owned resource out of the scope. | Native Windows tests cover the accepted synchronous-pipe path and real unwind. The compile-fail contract rejects a generic borrowed handle. Hosted runtime execution remains separate evidence. | Round 27 Kani passed 7 native harnesses; the latest `make boundary-miri` run passed 13 `cuprum-native-io` tests and 94 `cuprum-streams` tests, all with 0 ignored; the fault harness detected all 4 mutations. No runtime overlapped-handle fixture is retained because it is cumbersome and unstable in CI; the compile-time capability boundary remains the regression guard. |
| `cuprum-native-io` read/write kernels                      | Buffers expose only initialized in-bounds bytes; short reads/writes, `EINTR`, zero progress, and checked byte accounting preserve valid state.                                                                                                                                               | Verus verifies the exact production `progress.rs` bodies rendered by `scripts/render_boundary_proofs.py`; Kani checks the production progress kernels and ownership seam.                                                                                                                                            | `checked_progress` rejects overflow and oversized lengths; `record_write_progress` commits tail/count only after both checks. Aggregate pump/consume tracing counts retain saturating-add semantics, so they are not exact beyond `u64::MAX`.                                                         | Round 35 Rust checks covered 115/115 tests with no skips. Hosted Windows/macOS runtime execution was green in CI.                                                                               | Verus passed 2 functions with 0 errors; Kani/Miri and native tests remain scoped as recorded above. Neither verifier proves syscall effects.                                                                                                                                                                                                                                    |
| Linux `splice` adapter and fallback policy                 | Unsupported descriptors fall back; partial/interrupted transfers and broken-pipe drain preserve bytes and termination.                                                                                                                                                                       | Kani/Verus cover the typed decision, progress, and accumulation seams; the kernel call itself is external. Miri interprets the closure-driven fallback and accumulation seams but excludes unshimmed `libc::splice`.                                                                                                 | Syscall return/error guarantees, symbolic chunk and trace bounds, and non-vacuity witnesses are explicit assumptions or bounds.                                                                                                                                                                       | Round 35 local Rust and native checks passed; hosted Windows/macOS runtime execution was green in CI.                                                                                           | The syscall is not directly verified or Miri-interpreted because `libc::splice` has no supported shim. The latest `make boundary-miri` run passed 13 `cuprum-native-io` tests and 94 `cuprum-streams` tests, all with 0 ignored.                                                                                                                                                |
| `cuprum-streams` safe policy and decoder                   | Every automatic or explicit Cargo target root rejects unsafe Rust; state machine never writes after closure, stops on EOF, and `encoding_rs` replacement preserves valid prefixes while deferring an incomplete tail to EOF.                                                                 | Compiler contract discovers safe roots, compiles deliberate probes against current roots, and rejects a future unannotated root. Kani covers pure pump policy only. Miri interprets selected fallback, decoder-wrapper, accounting, and ownership-crossing paths; the decoder engine itself is a trusted dependency. | No raw resource integers or pointers enter the safe crate; lifetime-bound typed native handles do enter through `AsStream`. Aggregate tracing counts retain saturating-add semantics; per-chunk checked progress is verified separately.                                                              | Historical Round 35 Rust checks covered 115/115 tests with no skips. The later current contract run found two roots, compiled six probes, and rejected all dynamic target cases.                | Six pump-machine Kani harnesses remain current. The six decoder harnesses that formerly checked the removed custom decoder are historical evidence, not proofs of `encoding_rs`. Miri and differential tests cover the wrapper contract; exact current counts are recorded below.                                                                                               |
| `cuprum-rust` PyO3 integration                             | Generated wrappers expose stable signatures, map errors, release the GIL safely, and preserve the native resource contract.                                                                                                                                                                  | PyO3 compile-contract tests and doctests, and Python integration tests. Verus/Miri exclude interpreter-generated ABI code; typed Rust seams are verified separately.                                                                                                                                                 | PyO3/CPython ABI, `Send`, interpreter lifecycle, and Python transport hand-off are trusted assumptions.                                                                                                                                                                                               | Round 35 Python checks recorded 1,568 passes and one skip; the extension-required suite recorded 80 passes and one skip.                                                                        | Local integration checks are green; Python lifetime establishment remains outside this evidence. Hosted Windows/macOS runs pass.                                                                                                                                                                                                                                                |

Round 22 also found a packaging boundary omission. A real `uv build --sdist`
archive initially omitted the Rust workspace, and
`uv run maturin sdist --manifest-path rust/cuprum-rust/Cargo.toml` initially
omitted `rust/rust-toolchain.toml`; the red evidence is in
`/tmp/issue379-native-sdist-before2.log`. The source include entries and the
parametrized `tests/test_native_sdist.py` regression now cover all three
workspace manifests, source trees, lock/toolchain metadata, and the absence of
`target` output. Round 24 ran both parametrized cases successfully in 26.25
seconds (`2 passed`), and the extracted maturin source archive built a CPython
3.13 native wheel with all three crates compiling; see
`/tmp/issue379-round24-extracted-wheel.log`. The optional pure-Python wheel
backend is unchanged.

The writer callback contract was tightened after an API audit found that an
`&mut` callback could use `mem::replace` to move the actual owned writer out of
its scope. The callback now takes `&OwnedStream`, and the normal path
explicitly drops the writer after the callback while unwind relies on automatic
RAII. The deliberate `replace_scoped_writer.rs` fixture reproduced the old
defect before the fix in `/tmp/issue379-writer-replace-before.log`; the
corrected compile regression passed with the expected `&W` versus `&mut W`
diagnostic in `/tmp/issue379-round25-trybuild-normal.log`.

The tool records must include exact Rust, Verus, Kani, and Miri versions and
reproducible commands. A missing compatible binary is a dependency blocker, not
a passing skip. Miri runs should cover applicable isolated native targets and
in-memory seams; they must name every excluded PyO3, syscall, platform, or
unsupported-representation test and must not disable undefined-behaviour checks.

Issue #427 extends the pinned Miri command to two separately logged invocations:

```bash
cargo +nightly-2026-08-07 miri test --manifest-path rust/Cargo.toml --package cuprum-native-io --lib
RUSTFLAGS="-C target-feature=-sse,-sse2,-sse3,-ssse3,-sse4.1,-sse4.2,-avx,-avx2" \
  cargo +nightly-2026-08-07 miri test \
  --manifest-path rust/Cargo.toml --package cuprum-streams --lib
```

Miri cannot execute the `cpuid` inline assembly that `encoding_rs` uses to
dispatch to SIMD UTF-8 validation. The stream invocation therefore compiles for
`encoding_rs`'s scalar validation path. It is the same decoder implementation
with a different validation routine; no undefined-behaviour check is disabled,
and no `-Zmiri-*` flag is passed.

The observed result was 13 native tests passed with 0 ignored and 94 stream
tests passed with 0 ignored. No Miri UB check is disabled, and the command uses
no `-Zmiri-*` flags. The stream tests use 16 generated cases under Miri and
disable proptest failure persistence only because Miri isolation has no usable
current directory; both settings bound runtime and do not weaken interpretation.

The Miri-compatible stream inventory covers production fallback read/write
progress and short-I/O policy, deterministic retry and error classification, the
`encoding_rs` decoder wrapper's chunk handling, byte-count accounting, and the
`with_owned_writer` normal/error drop crossing through an in-memory writer. The
decoder-wrapper tests include every named replacement category, every one-split
and two-split partition of the bounded rows, single-byte chunks, and the capped
output-full retry path. Miri interprets the dependency code those wrapper tests
reach, so undefined behaviour detected inside `encoding_rs` on those paths
fails the run; an unsupported operation or a finding there is a blocker rather
than a skip. The following `cuprum-streams` tests are compiled out under Miri
because they require real descriptors or pipes:

- `consume_snapshot_tests`: `pure_ascii_decodes_verbatim`,
  `multibyte_sequences_split_across_buffer_boundaries`,
  `invalid_bytes_become_replacement_characters`,
  `incomplete_trailing_sequence_is_replaced_at_eof`,
  `properties::decodes_exactly_like_from_utf8_lossy`, and
  `properties::decoding_is_independent_of_the_buffer_size`.
- `io_utils/tests.rs`: `read_stream_reads_pipe_bytes`,
  `read_stream_reports_unreadable_descriptor`, `read_raw_fd_reports_eof`,
  `handle_write_returns_complete_outcome`, and
  `handle_write_reports_unwritable_descriptor`.
- `lib_tests.rs`: `consume_records_total_bytes_and_retries_on_span`,
  `pump_records_span_fields_under_error_filter`,
  `allocation_failure_inside_the_pump_span_keeps_its_context`,
  `classify_write_reports_a_completed_write`,
  `classify_write_propagates_a_fatal_error`, and
  `pump_stops_the_reader_after_the_writer_breaks`.
- `test_support_tests.rs`: `dup_as_file_preserves_the_original_owner`,
  `write_all_to_returns_an_error_for_a_pipe_read_end`, and
  `read_all_from_returns_an_error_for_a_pipe_write_end`.

The three real-descriptor splice tests,
`splice_transfers_all_bytes_between_pipes`,
`unsupported_descriptors_signal_fallback`, and
`broken_pipe_stops_reader_and_reports_the_close`, are excluded because Miri has
no unshimmed `libc::splice` support. PyO3/CPython remains excluded at the
`cuprum-rust` boundary; `cuprum-streams` contains no PyO3 tests.

The correspondence test in `scripts/tests/test_boundary_proof_render.py` checks
that the rendered proof bodies still match the production kernels. The current
Verus run used Verus `0.2026.09.06.8dea4a2`, Rust `1.98.0`, and external
prebuilt Z3 `4.16.0`. `make boundary-verus` first regenerates the input from
the exact production `progress.rs` bodies, then runs the pinned Verus binary.
The default `make test` suite includes `tests/test_native_sdist.py` and the
`scripts/tests/test_boundary_*.py` contract tests. `make boundary-test` runs
all four boundary script contracts together with the native tests. The current
final-source result is `2 verified, 0 errors` in
`/tmp/issue379-round24-verus.log`. The Verus archive does not contain the
solver, so CI installs Verus, Z3 and Kani through the shared
`install-prover-tools` action, pinned by full SHA; Cuprum keeps no installer
and no installer tests. Z3 lands at `.cache/boundary-z3/z3` for
`VERUS_Z3_PATH`, and the Kani binary and cached archive stay under
`.cache/boundary-kani`. The Makefile invokes the Verus binary directly for
proofs rather than through the shared wrapper, whose version parser rejects the
annotation `(overridden by environment variable RUSTUP_TOOLCHAIN)`.

`make boundary-download-integration` exercises the PyPy installer's bounded
transfer against a controlled loopback HTTPS server instead of the public
release endpoints. It is opt-in because every scenario binds a socket, so
`make test` collects the module and skips it, while the `verus` job runs it.
The shared prover downloader's own transport tests live upstream in
`leynos/rust-prover-tools`.

The pinned Z3 asset targets x86-64 Linux with glibc 2.39. Hosted execution
assumes that GitHub's `ubuntu-latest` image currently resolves to Ubuntu 24.04
([runner-images README](https://github.com/actions/runner-images/blob/main/README.md)).
The installer and workflow must fail closed when the architecture, libc, or
image is incompatible; an unavailable compatible binary is a dependency
blocker, never a passing skip.

The direct Verus assessment of the unchanged production `adopt_writer` body
failed because `OwnedFd` and `FromRawFd::from_raw_fd` are unsupported
representations in this Verus version. The exact diagnostic is recorded in
`/tmp/issue379-verus-resource-assessment.log`. This is a representation blocker
for direct resource-boundary verification, not a proof of the unsafe
constructor. A separate generic memory assessment also lacks callback
preconditions; that incompleteness is not the sole reason for the Kani
fallback. Kani covers the typed Rust-owned drop seam, while native tests cover
OS effects and real unwind.

The reproducible resource assessment is:

```bash
uv run python scripts/render_boundary_proofs.py
VERUS_Z3_PATH="$PWD/.cache/boundary-z3/z3" \
  RUSTUP_TOOLCHAIN=1.98.0 \
  "$HOME/.local/share/cuprum-verus-0.2026.09.06.8dea4a2/verus/verus" \
  rust/target/boundary-verification/resource-assessment.rs --crate-type=lib
```

The renderer creates `resource-assessment.rs` from the unchanged production
`adopt_writer` body. Its expected unsupported `OwnedFd`/`FromRawFd` diagnostic
is an assessment limitation, neither a proof nor a successful skip.

Kani is pinned to `0.67.0` with compiler
`rustc 1.93.0-nightly (53732d5e0 2025-11-20)` and CBMC `6.8.0`. The current
safe-policy harness set is the six pump-machine harnesses in
`rust/cuprum-streams/src/pump_machine_kani_proofs.rs`. The current
`make boundary-kani` run verified those 6 harnesses and the 7 native harnesses,
all with 0 failures, and compiled `encoding_rs` 0.8.44 with the bundled Kani
toolchain. The historical native boundary run is recorded in
`/tmp/issue379-round27-kani-native.log`. The six decoder harnesses in the
deleted `utf8_kani_proofs.rs` were bounded evidence for Cuprum's former custom
decoder. They are historical evidence for code that no longer exists and are
not proofs of `encoding_rs`; they are not counted in the current harness set.
The native ownership proofs enumerate `Normal` and `Error` exits; only
`repeated_borrows_never_close_the_reader` loops, with `borrows <= 3` and
`#[kani::unwind(4)]`. Production progress proofs use symbolic `usize`
`count`/`capacity` and `u64` `total`, `remaining`, and `written`, and cover
EOF, short progress, invalid lengths, and overflow. Safe pump proofs use
symbolic `PumpState`, `usize` read lengths, and `u64` write counts; their
three-step proof has `#[kani::unwind(4)]`. These are bounded results, not an
unbounded proof, and they do not establish algorithmic complexity: the native
scaling regression in `rust/cuprum-streams/src/utf8_scaling_tests.rs` protects
the linear-time contract by comparing malformed 32 KiB and 256 KiB decode
times. Its clock now excludes the input copy the old decoder required: the
input slice is passed directly and the output `String` is created outside the
timed region. Verus is pinned to `0.2026.09.06.8dea4a2` with Rust `1.98.0` and
prebuilt Z3 `4.16.0`; the production progress proof passed 2 functions with 0
errors in `/tmp/issue379-round24-verus.log`. Miri is pinned to
`nightly-2026-08-07` with `rustc 1.99.0-nightly (84b36a78a 2026-08-06)` and
`miri 0.1.0 (84b36a78a2 2026-08-06)`; the latest `make boundary-miri` run
passed 13 `cuprum-native-io` tests and 94 `cuprum-streams` tests, all with 0
ignored. Its two commands are kept separate in the workflow log. PyO3/CPython,
unshimmed `libc::splice`, unsupported syscall representations, and other
excluded targets remain outside that Miri run. No UB check is disabled, and the
Miri-only proptest case bound is a runtime limit only.

### Supervised Kani execution

The scheduled `extended (kani)` job has been killed with exit 143 (SIGTERM)
mid-proof since 26 October 2026. Run
[43870644304](https://github.com/leynos/cuprum/actions/runs/43870644304) on
`main` (16 November) ran from 12:56:31Z to 13:09:29Z and ended with "The runner
has received a shutdown signal" while Kani converted SSA. Branch dispatch
[44031508836](https://github.com/leynos/cuprum/actions/runs/44031508836) (17
November) ran from 06:28:52Z to 06:41:51Z and died at the same stage. The job's
`timeout-minutes` is 45, so a job timeout does not explain either failure, and
Kani installed and began proving, so an installer fault is not indicated. The
original kill mechanism remains unproven. Before the `encoding_rs` replacement,
the first supervised run reproduced memory pressure in the old fixed UTF-8
harness; that proof module has since been removed. No kernel OOM was observed,
and runner reclamation is not supported by the supervised heartbeats.

`make boundary-kani` therefore runs each reviewed harness as its own exact Kani
invocation through the pinned `rust-prover-tools` supervisor:

1. `prover-tools kani check-version` confirms Kani `0.67.0`.
2. `prover-tools kani harnesses list` discovers the proofs in
   `cuprum-native-io` and `cuprum-streams` and writes the version-1 inventory to
   `rust/target/boundary-verification/kani-harnesses.json`.
3. `scripts/check_kani_inventory.py` compares that document with
   `tools/kani/HARNESSES` as a multiset and fails, naming each missing,
   duplicate, or unexpected identity.
4. `prover-tools kani harnesses run` executes the checked inventory with
   `--installation "$HOME/.kani/kani-0.67.0"` and `--cwd rust`. Each harness
   runs in its own process group with a 1,200-second budget, 0.1-second
   resource sampling, a 15-second silent-prover heartbeat, and a 1,024 MiB host
   available-memory watchdog. The sampling interval is shorter than the
   supervisor's five-second default because the 13 current proofs finish in
   under five seconds (the longest observed is 4.17 seconds); at five seconds
   the sampler would take no measurement for any of them. The Makefile exposes
   the policy as `KANI_HARNESS_TIMEOUT`, `KANI_SAMPLE_INTERVAL`,
   `KANI_HEARTBEAT`, and `KANI_WATCHDOG_MIB`.

The reviewed inventory contains 13 package-qualified identities: seven in
`cuprum-native-io` and six in `cuprum-streams`. A missing identity, a renamed
proof, or a new proof fails the check before any verification starts. The
inventory is part of the verification surface: it lives under `tools/kani/`,
which the extended job's cache key hashes, and the static contract test
resolves the three `cfg(kani)` modules through their `#[path]` registrations so
the checked list cannot drift from the proof sources. The six UTF-8 decoder
harnesses were removed with the `encoding_rs` adoption; the safe-policy proof
set is the six pump-machine harnesses.

#### Historical measurements before the `encoding_rs` replacement

The four dispatches below ran before the `encoding_rs` decoder replaced the
custom UTF-8 implementation, when the inventory held 19 identities. The six
UTF-8 decoder harnesses no longer exist. These records are historical evidence
for that removed proof set, not claims about the current 13-identity inventory.

The first supervised hosted run, `46793561881` on 2 December 2026, checked all
19 identities. Eighteen passed. The fixed
`single_chunk_matches_from_utf8_lossy` harness was stopped by the memory
watchdog after 72.7 s: its process group peaked at 14.61 GiB and host
`MemAvailable` fell to 209.5 MiB, below the 1,024 MiB floor, with a zero
`oom_kill` delta. The symbolic `pending_tail_stays_bounded_for_symbolic_input`
passed in 521.8 s with a 10.75 GiB peak and 3.93 GiB minimum host availability.
The fixed harness now uses the smallest sound bound, `#[kani::unwind(2)]`:
`#[kani::unwind(1)]` fails the `run_utf8_validation` unwinding assertion at
`validations.rs:241`, while bound 2 passes locally in 61.2 s with all 849
checks and the cover satisfied. The symbolic harness keeps its
`#[kani::unwind(5)]` bound because it passed within the runner's budget.

The second supervised hosted run, `46808381613` on 2 December 2026, passed all
19 identities with empty accounting. The fixed harness completed in 49.2 s with
a 4.73 GiB peak and 9.90 GiB minimum host availability; the symbolic harness
completed in 556.2 s with a 10.92 GiB peak and 3.52 GiB minimum host
availability. Every harness reported a zero `oom_kill` delta. The
classification is memory pressure in `single_chunk_matches_from_utf8_lossy`:
host memory was available when it started, its own process-group RSS grew to
14.61 GiB, and the watchdog stopped it before the kernel OOM counter changed.
The original exit 143 is consistent with that pressure but is not proved to be
a kernel OOM.

The `a283fca85` dispatch, `46823825118` on 2 December 2026, ran the
then-current inventory checker and Makefile. Its `extended (kani)` job passed
from 06:20:13Z to 06:31:52Z. The fixed harness completed in 45.35 s with a 4.54
GiB peak and 10.00 GiB minimum host availability; the symbolic harness
completed in 521.60 s with an 11.01 GiB peak and 3.65 GiB minimum host
availability. Every harness reported a zero `oom_kill` delta, and the report
accounting was empty. The later head changes `Makefile`,
`docs/rust-boundary-verification.md`,
`scripts/tests/kani_inventory_support.py`, the inventory tests, and the
boundary recipe tests; the proof source changes only in the fixed harness's
unwind bound.

The assessed-head dispatch, `46944079346` on 2 December 2026, ran at commit
`b9ab54a99` with the fixed harness at bound 2. Its `extended (kani)` job passed
from 18:48:10Z to 19:00:22Z. The fixed harness completed in 36.36 s with a 1.52
GiB peak and 13.15 GiB minimum host availability; the symbolic harness
completed in 547.44 s with an 11.18 GiB peak and 3.36 GiB minimum host
availability. Every harness reported a zero `oom_kill` delta, and the report
accounting was empty. The final documentation commit differs only in this file.

The verification step itself ran 02:24:07Z–02:34:53Z (10m46s) for the first
dispatch, 04:20:25Z–04:31:22Z (10m57s) for the second, 06:20:37Z–06:30:52Z
(10m15s) for the `a283fca85` dispatch, and 18:48:39Z–18:59:14Z (10m35s) for the
assessed-head dispatch. The corresponding job durations were 11m18s, 12m24s,
11m39s, and 12m12s. All four dispatches ran on the GitHub-hosted
`ubuntu-latest` label; the job logs identify the actual runner image as
`ubuntu-26.04` (`20261122.9.1`). The installer's `ubuntu2404` argument is its
archive-cache image label, not the runner image. The first dispatch's failing
harness last recorded `converting SSA` (`Runtime Convert SSA: 5.06925s`) before
the watchdog stopped it.

Table 4. Per-harness supervised Kani measurements from the four dispatches.

Each run cell is
`status, duration, peak process-group RSS, minimum host
MemAvailable, oom_kill delta`.
Memory is MiB. `n/a` means the five-second sampler took no sample before the
harness finished. The shared cgroup `memory.peak` reached 15,207 MiB in the
first dispatch, 14,808 MiB in the second, 14,938 MiB in the `a283fca85`
dispatch, and 14,743 MiB in the assessed-head dispatch; it is shared with the
rest of the job and is not a per-harness peak.

| Harness                                                                                | Run 46793561881 (first, bound 5)                                 | Run 46808381613 (second, bound 3)                        | Run 46823825118 (a283fca85, bound 3)                     | Run 46944079346 (assessed head, bound 2)                 |
| -------------------------------------------------------------------------------------- | ---------------------------------------------------------------- | -------------------------------------------------------- | -------------------------------------------------------- | -------------------------------------------------------- |
| `cuprum-native-io::fd_ownership_kani_proofs::an_unsuppressed_owning_handle_closes`     | passed, 2.3s, peak n/a MiB, min n/a MiB, oom_kill 0              | passed, 2.0s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 2.6s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 2.3s, peak n/a MiB, min n/a MiB, oom_kill 0      |
| `cuprum-native-io::fd_ownership_kani_proofs::consume_borrows_its_only_reader`          | passed, 0.4s, peak n/a MiB, min n/a MiB, oom_kill 0              | passed, 0.5s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 0.4s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 0.5s, peak n/a MiB, min n/a MiB, oom_kill 0      |
| `cuprum-native-io::fd_ownership_kani_proofs::pump_borrows_reader_and_consumes_writer`  | passed, 0.4s, peak n/a MiB, min n/a MiB, oom_kill 0              | passed, 0.5s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 0.4s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 0.5s, peak n/a MiB, min n/a MiB, oom_kill 0      |
| `cuprum-native-io::fd_ownership_kani_proofs::repeated_borrows_never_close_the_reader`  | passed, 0.5s, peak n/a MiB, min n/a MiB, oom_kill 0              | passed, 0.6s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 0.7s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 0.6s, peak n/a MiB, min n/a MiB, oom_kill 0      |
| `cuprum-native-io::kani_proofs::counts_stay_in_bounds`                                 | passed, 0.4s, peak n/a MiB, min n/a MiB, oom_kill 0              | passed, 1.3s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 0.5s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 0.4s, peak n/a MiB, min n/a MiB, oom_kill 0      |
| `cuprum-native-io::kani_proofs::production_scope_preserves_reader_and_drops_writer`    | passed, 0.5s, peak n/a MiB, min n/a MiB, oom_kill 0              | passed, 0.6s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 0.4s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 0.5s, peak n/a MiB, min n/a MiB, oom_kill 0      |
| `cuprum-native-io::kani_proofs::progress_is_exact_or_rejected`                         | passed, 0.6s, peak n/a MiB, min n/a MiB, oom_kill 0              | passed, 0.7s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 0.6s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 0.7s, peak n/a MiB, min n/a MiB, oom_kill 0      |
| `cuprum-streams::pump_machine::kani_proofs::closed_writer_drains_without_writing`      | passed, 2.6s, peak n/a MiB, min n/a MiB, oom_kill 0              | passed, 3.1s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 2.5s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 3.1s, peak n/a MiB, min n/a MiB, oom_kill 0      |
| `cuprum-streams::pump_machine::kani_proofs::eof_never_writes`                          | passed, 0.5s, peak n/a MiB, min n/a MiB, oom_kill 0              | passed, 0.6s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 0.5s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 0.6s, peak n/a MiB, min n/a MiB, oom_kill 0      |
| `cuprum-streams::pump_machine::kani_proofs::loop_stops_exactly_on_eof`                 | passed, 0.5s, peak n/a MiB, min n/a MiB, oom_kill 0              | passed, 0.6s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 0.5s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 0.6s, peak n/a MiB, min n/a MiB, oom_kill 0      |
| `cuprum-streams::pump_machine::kani_proofs::total_is_monotonic_across_a_step`          | passed, 0.5s, peak n/a MiB, min n/a MiB, oom_kill 0              | passed, 0.7s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 0.6s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 0.6s, peak n/a MiB, min n/a MiB, oom_kill 0      |
| `cuprum-streams::pump_machine::kani_proofs::total_stays_monotonic_over_three_steps`    | passed, 0.7s, peak n/a MiB, min n/a MiB, oom_kill 0              | passed, 0.9s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 2.2s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 0.9s, peak n/a MiB, min n/a MiB, oom_kill 0      |
| `cuprum-streams::pump_machine::kani_proofs::write_counts_bytes_and_latches_by_variant` | passed, 0.7s, peak n/a MiB, min n/a MiB, oom_kill 0              | passed, 0.8s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 0.9s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 0.8s, peak n/a MiB, min n/a MiB, oom_kill 0      |
| `cuprum-streams::utf8::kani_proofs::append_valid_prefix_matches_checked_decode`        | passed, 10.5s, peak 341 MiB, min 14525 MiB, oom_kill 0           | passed, 11.6s, peak 328 MiB, min 14585 MiB, oom_kill 0   | passed, 9.9s, peak 190 MiB, min 14719 MiB, oom_kill 0    | passed, 10.9s, peak 320 MiB, min 14456 MiB, oom_kill 0   |
| `cuprum-streams::utf8::kani_proofs::pending_state_is_valid_incomplete_utf8`            | passed, 2.8s, peak n/a MiB, min n/a MiB, oom_kill 0              | passed, 3.6s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 3.4s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 3.3s, peak n/a MiB, min n/a MiB, oom_kill 0      |
| `cuprum-streams::utf8::kani_proofs::pending_tail_stays_bounded_for_symbolic_input`     | passed, 521.8s, peak 11005 MiB, min 4023 MiB, oom_kill 0         | passed, 556.2s, peak 11183 MiB, min 3602 MiB, oom_kill 0 | passed, 521.6s, peak 11269 MiB, min 3736 MiB, oom_kill 0 | passed, 547.4s, peak 11443 MiB, min 3435 MiB, oom_kill 0 |
| `cuprum-streams::utf8::kani_proofs::single_chunk_matches_from_utf8_lossy`              | memory-exhausted, 72.7s, peak 14961 MiB, min 210 MiB, oom_kill 0 | passed, 49.2s, peak 4844 MiB, min 10135 MiB, oom_kill 0  | passed, 45.4s, peak 4649 MiB, min 10236 MiB, oom_kill 0  | passed, 36.4s, peak 1556 MiB, min 13462 MiB, oom_kill 0  |
| `cuprum-streams::utf8::kani_proofs::two_chunk_boundaries_match_from_utf8_lossy`        | passed, 7.5s, peak 26 MiB, min 14992 MiB, oom_kill 0             | passed, 4.7s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 3.8s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 4.5s, peak n/a MiB, min n/a MiB, oom_kill 0      |
| `cuprum-streams::utf8::kani_proofs::utf8_error_step_stays_in_range_and_advances`       | passed, 3.7s, peak n/a MiB, min n/a MiB, oom_kill 0              | passed, 3.5s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 2.8s, peak n/a MiB, min n/a MiB, oom_kill 0      | passed, 3.5s, peak n/a MiB, min n/a MiB, oom_kill 0      |

#### Current 13-identity dispatch

The current measurement runs, `47137505016` and `47138570802` on
3 December 2026, ran at commit `231f39259` with `KANI_SAMPLE_INTERVAL=0.1`. All
13 identities passed in both runs with empty accounting and zero `oom_kill`
deltas. Run `47137505016`'s verification step took 29 s (job 1m59s); run
`47138570802`'s took 25 s (job 1m36s). Run `47137505016` used the GitHub-hosted
`ubuntu-26.04` image version `20261129.15.1`; run `47138570802` used
`20261122.9.1`. The installer's `ubuntu2404` argument is its archive-cache
label, not the runner image. The 0.1-second sampler recorded a process-group
RSS peak and minimum host availability for every harness in both runs; the
values are consistent within runner noise. Periodic samples can still miss a
spike between samples. The earlier 13-identity dispatch `47118085439` used the
five-second default and recorded no samples; these two runs supersede it.

Table 5. Current 13-identity supervised Kani measurements.

The harness names recorded in Tables 4 and 5 are those reported at the measured
commits. `closed_writer_drains_without_writing` and `loop_stops_exactly_on_eof`
were later renamed to `closed_writer_stops_without_writing` and
`loop_stops_on_eof_or_a_downstream_close`; the live inventory is
`tools/kani/HARNESSES`, and each candidate's own `make boundary-kani` report is
the evidence for that candidate.

| Harness                                                                                | Run 47137505016 (0.1 s)                     | Run 47138570802 (0.1 s)                     |
| -------------------------------------------------------------------------------------- | ------------------------------------------- | ------------------------------------------- |
| `cuprum-native-io::fd_ownership_kani_proofs::an_unsuppressed_owning_handle_closes`     | passed, 3.09 s, 270 MiB peak, 14669 MiB min | passed, 4.17 s, 269 MiB peak, 14455 MiB min |
| `cuprum-native-io::fd_ownership_kani_proofs::consume_borrows_its_only_reader`          | passed, 0.47 s, 189 MiB peak, 14723 MiB min | passed, 0.30 s, 90 MiB peak, 14507 MiB min  |
| `cuprum-native-io::fd_ownership_kani_proofs::pump_borrows_reader_and_consumes_writer`  | passed, 0.52 s, 201 MiB peak, 14745 MiB min | passed, 0.32 s, 138 MiB peak, 14511 MiB min |
| `cuprum-native-io::fd_ownership_kani_proofs::repeated_borrows_never_close_the_reader`  | passed, 1.18 s, 193 MiB peak, 14778 MiB min | passed, 0.35 s, 126 MiB peak, 14517 MiB min |
| `cuprum-native-io::kani_proofs::counts_stay_in_bounds`                                 | passed, 0.54 s, 187 MiB peak, 14810 MiB min | passed, 0.28 s, 139 MiB peak, 14551 MiB min |
| `cuprum-native-io::kani_proofs::production_scope_preserves_reader_and_drops_writer`    | passed, 0.50 s, 197 MiB peak, 14825 MiB min | passed, 0.31 s, 139 MiB peak, 14569 MiB min |
| `cuprum-native-io::kani_proofs::progress_is_exact_or_rejected`                         | passed, 0.74 s, 197 MiB peak, 14864 MiB min | passed, 0.45 s, 130 MiB peak, 14577 MiB min |
| `cuprum-streams::pump_machine::kani_proofs::closed_writer_drains_without_writing`      | passed, 3.48 s, 806 MiB peak, 14699 MiB min | passed, 2.12 s, 826 MiB peak, 14478 MiB min |
| `cuprum-streams::pump_machine::kani_proofs::eof_never_writes`                          | passed, 0.66 s, 221 MiB peak, 14771 MiB min | passed, 0.41 s, 223 MiB peak, 14607 MiB min |
| `cuprum-streams::pump_machine::kani_proofs::loop_stops_exactly_on_eof`                 | passed, 0.65 s, 219 MiB peak, 14810 MiB min | passed, 0.40 s, 222 MiB peak, 14611 MiB min |
| `cuprum-streams::pump_machine::kani_proofs::total_is_monotonic_across_a_step`          | passed, 0.64 s, 221 MiB peak, 14784 MiB min | passed, 0.40 s, 223 MiB peak, 14635 MiB min |
| `cuprum-streams::pump_machine::kani_proofs::total_stays_monotonic_over_three_steps`    | passed, 0.87 s, 222 MiB peak, 14763 MiB min | passed, 0.53 s, 223 MiB peak, 14625 MiB min |
| `cuprum-streams::pump_machine::kani_proofs::write_counts_bytes_and_latches_by_variant` | passed, 0.77 s, 218 MiB peak, 14771 MiB min | passed, 0.47 s, 223 MiB peak, 14626 MiB min |

Evidence lands under `rust/target/boundary-verification/` and is archived by
the workflow:

- `kani-harnesses.json` is the discovered, checked inventory.
- `kani-evidence.jsonl` is the versioned live evidence, including every
  sample, heartbeat, harness start and finish, and the run summary. It is
  written locally and retained only when the archive step uploads it.
- `kani-report.json` is the final report with each harness's status, stop
  reason, proof verdict, duration, sampled peak process-group RSS, minimum host
  `MemAvailable`, cgroup values, and any `oom_kill` counter delta.
- `kani.log`, written by the workflow's `tee`, carries the human evidence that
  the supervisor streams to standard output. Because it is transmitted as it is
  produced, it is the diagnostic source that survives a runner that disappears
  before the archive step runs.

The measurements are bounded by their method, not just by the harness:

- a peak is the largest periodic sample, so a spike between samples can be
  missed;
- summed process-group RSS counts a shared page once per process that maps it,
  so it is an upper bound on unique resident memory;
- sampling brackets the whole invocation and therefore includes compilation,
  not only the solver;
- cgroup values belong to the supervisor's cgroup, which is normally shared
  with the rest of the job, so `memory.peak` is not an exclusive per-harness
  peak, and an `oom_kill` delta is cgroup-level evidence for the interval
  rather than a process-specific record.

A `memory-exhausted` status is a supervisor policy stop: the watchdog observed
host available memory fall below its floor and stopped the harness. It is not
proof that the kernel killed the process for memory. A readable `oom_kill`
delta that exceeds zero during the harness interval is recorded as cgroup
evidence for that interval. It does not identify which process the kernel
killed; attributing a kill to the harness requires process-specific evidence. A
harness lost with the runner produces no finish record and may leave no
uploaded artefact. If the archive step did not run, the human job log already
streamed through `tee` is the available diagnostic source, and JSONL evidence
is retained only when the upload succeeds. In that streamed log, a falling
`MemAvailable` in the last heartbeat is evidence of memory pressure, while a
high `MemAvailable` points to runner loss that memory does not explain.

Round 28 unit and round 29 behavioural runs still report unexplained native
payload mismatches. The isolated diagnostics pass, but no production fix is
claimed while the baseline comparison runs; see the
[issue 379 parity debugging plan](debugging/debugging-plan-20260908-issue379-parity.md).
An archived H7 baseline also produced empty `HELLO` output with a two-stage
exit status of zero, so the symptom predates the boundary extraction.
Separately, the H9 regression showed that an asyncio transport can silently
accept `pause_reading()` while closing; `_pause_reader_transport` now declines
with `READER_PAUSE_FAILED` before raw borrowing, preserving the buffered prefix
in the Python fall-back. This closes the transport race but does not prove that
it caused the historical payload mismatch; the real-EOF regression is recorded
in `/tmp/issue379-reader-lease-before.log` and `after.log`.

## Dependency boundary: `encoding_rs`

`cuprum-streams` delegates incremental UTF-8 replacement to `encoding_rs`
0.8.44, used with its default features: `alloc` is enabled and `simd-accel` and
`serde` are not. The crate is licensed `(Apache-2.0 OR MIT) AND BSD-3-Clause`;
those licences are compatible with Cuprum's ISC licence because they permit use
and distribution provided their notices are retained. The decoder retains
incomplete tails and emits U+FFFD according to the Encoding Standard. Cuprum's
wrapper creates it with `new_decoder_without_bom_handling`, so a leading BOM is
preserved as U+FEFF to match Python's `utf-8` codec; `utf-8-sig` semantics are
not used.

The dependency contains internal unsafe code in its SIMD and string-handling
paths. Cuprum does not audit that source as its own unsafe surface; it is
covered by the differential tests and by Miri interpreting the paths the
wrapper tests reach. A finding inside the dependency is a blocker, not a reason
to disable a check. The wrapper itself remains inside the
`#![forbid(unsafe_code)]` crate.

Native consume is not yet on the production dispatch path:
`rust_consume_stream` is reachable through the extension and the parity
harnesses, while issue [#314] tracks native-consume dispatch and issue [#233]
tracks broader verification coverage. The decoder evidence below therefore
describes the native boundary as exercised, not as the default Python path.

[#314]: https://github.com/leynos/cuprum/issues/314
[#233]: https://github.com/leynos/cuprum/issues/233

## Current decoder evidence (2026-12-02)

Issue [#758] replaced Cuprum's custom decoder with `encoding_rs` 0.8.44. The
current tree's decoder evidence is recorded here; historical Round 27/35
results elsewhere in this document describe earlier revisions.

| Check                        | Command                              | Result                                                                                                                     |
| ---------------------------- | ------------------------------------ | -------------------------------------------------------------------------------------------------------------------------- |
| Published MSRV               | `make msrv-check`                    | Passed on `rustc 1.88.0 (6b00bc388 2025-06-23)` and `cargo 1.88.0 (873a06493 2025-05-10)`.                                 |
| Stream unit and differential | `cargo test -p cuprum-streams --lib` | 221 passed, 0 failed, 0 ignored.                                                                                           |
| Extension suite              | `make test-extension`                | 414 passed, 11 skipped.                                                                                                    |
| Boundary parity              | `make test-boundary-parity`          | 40 passed, 0 failed; the run reported exactly 40 selected ignored cases.                                                   |
| Kani                         | `make boundary-kani`                 | Kani 0.67.0 / CBMC 6.8.0: 7 native and 6 pump harnesses verified, 0 failures; `encoding_rs` compiled.                      |
| Miri                         | `make boundary-miri`                 | 13 native and 94 stream tests passed, 0 failed or ignored; scalar UTF-8 validation path; no UB checks disabled.            |
| Verus                        | `make boundary-verus`                | Verus 0.2026.09.06.8dea4a2 / Z3 4.16.0: 2 functions verified, 0 errors.                                                    |
| Windows cfg lint             | `make lint-windows`                  | Windows target cross-linted with `-D warnings`; passed.                                                                    |
| Modern stable                | `make modern-stable`                 | Rust/Cargo 1.99.1: check, Clippy, 311 tests (40 skipped), docs, doctests, 414 extension tests, and 40 parity cases passed. |

The stream tests pin CPython `errors="replace"` output for valid scalars, lone
continuations, `C2 7F`, overlong encodings, surrogates, above-maximum scalars,
truncated leads, and leading, mid-stream and split BOMs. They also exercise
every one-split and two-split partition, single-byte chunks, and capped
`OutputFull` retries through both the decoder and the shared consume loop. A
stalled retry emits a bounded `decoder_stalled` error event carrying
`input_bytes`, `output_bytes`, and `last`; the tracing capture tests exercise
it. Each decoder call exposes a bounded 64 KiB output scratch and appends only
the produced text, rather than exposing the whole spare `String` capacity to
`encoding_rs`'s per-page initialization; a repeated one-byte-read scaling case
guards that path. Under Miri the scratch is 1 KiB so the split matrices do not
spend the run on large allocations; this is a runtime bound and disables no UB
check. The local host covers Linux runtime and the Windows configuration
cross-lint; the Windows and macOS runtime gates remain CI-owned.

### Microbenchmark evidence

`make benchmark-micro` ran against release builds of the baseline commit
`ae3530b34` (Rust 1.87.0) and the candidate (Rust 1.88.0) on the same host.
Both extensions were installed with `maturin develop --release`, and the
baseline ran first. `ae3530b34` differs from the PR comparison base `8fde6bf9b`
only by the exec-plan document added in #764, so the baseline extension sources
are identical. The measured candidate extension was built from the production
sources at `c22654f12`; later commits change tests, documentation, and test-only
`cfg` gates, not the release decoding path. Medians from
`dist/benchmarks/microbenchmarks.json`:

| Scenario                       | Baseline | Candidate | Candidate / baseline |
| ------------------------------ | -------- | --------- | -------------------- |
| `consume-invalid-utf8[64KiB]`  | 0.77 ms  | 2.74 ms   | 3.56x                |
| `consume-invalid-utf8[256KiB]` | 2.27 ms  | 11.06 ms  | 4.87x                |
| `consume-invalid-utf8[1MiB]`   | 9.16 ms  | 41.61 ms  | 4.54x                |
| `consume-throughput`           | 19.86 ms | 23.62 ms  | 1.19x                |
| `pump-latency`                 | 15.98 ms | 23.31 ms  | 1.46x                |
| `observe-dispatch[sync]`       | 0.15 ms  | 0.16 ms   | 1.06x                |
| `observe-dispatch[async]`      | 4.54 ms  | 4.62 ms   | 1.02x                |

The all-invalid path is slower because `encoding_rs` performs its replacement
decoding through a per-malformed-sequence loop, whereas the removed decoder
handled the same bytes in one custom scan. The cost remains linear: the 64 KiB,
256 KiB, and 1 MiB rows scale by 4.04x and 3.76x for four times the input. The
host was shared with unrelated builds, and the `pump-latency` control, which
does not touch the decoder, moved by 1.46x; the all-invalid ratio nevertheless
stayed between 3.56x and 4.87x. The ratchet's gating measurement is the 64 MiB
pipeline throughput ratio on a controlled CI runner; the microbenchmark rows
document the trade-off rather than acting as a pass/fail threshold.

A local single-sample end-to-end ratchet comparison was not usable as a
verdict. The candidate run followed the release build on a host shared with
unrelated jobs, and the pure-Python control scenarios moved by 1.1x to 2.2x
between the baseline and candidate runs even though their code is unchanged.
The CI ratchet instead uses a seven-run history window and a three-sigma noise
band; that job records the definitive comparison.

## Trusted assumptions and fault sensitivity

The trusted-code inventory currently includes the Rust standard-library drop
implementations for `OwnedFd` and Windows `File`, libc and OS syscall
contracts, the Windows Kernel32 handle API, PyO3's generated ABI glue,
CPython's GIL/thread contract, and Python asyncio transport behaviour. Native
tests can observe some of these effects; Verus and Kani must not present those
assumptions as proofs. The historical Kani ownership model is valuable evidence
for the Rust drop structure and now calls the production
`memory::with_retained_owner` kernel, but it covers only `Normal` and `Error`
outcomes. It makes no simulated panic-unwind claim, and its close log is not an
OS close. The real `catch_unwind` native tests remain authoritative for panic
unwind and resource effects.

The fault harness exercises invalid bounds, incorrect accounting, leaked
writers, and the historical trailing-`mem::forget` unwind defect. The final run
detected all four mutations while its controls passed; see
`/tmp/issue379-round27-faults.log`. `make boundary-faults` regenerates a
disposable copy, runs controls before the mutations, and archives the results
for the scheduled Kani job. Real-descriptor tests remain authoritative for
descriptor state, close effects, EOF delivery, and actual panic unwind; models
and proof seams must identify exactly which production kernel they exercise.

The deleted decoder `Vec`/`String` harnesses also relied on Kani's allocator
and intrinsic models: their logs abstracted allocation failure through
`assume(false)` in `alloc::raw_vec::handle_error`/`reserve` and
`intrinsics::ToISize`, while the successful bounded allocations were the
exercised domain. Their symbolic three-byte harnesses allocated only a
three-byte `Vec` and `String`, so they stayed inside that domain. Those
harnesses bounded the former custom decoder, not `encoding_rs`; the current
wrapper surfaces scratch-allocation failure through `try_reserve` and its
tests, and Kani does not model the dependency's replacement state machine.
Neither covers out-of-memory behaviour or process abort.

Existing verification provenance must be retained:

- [issue 80]
- [issue 81]
- [issue 84]
- [issue 89]
- [issue 125]
- [issue 233]

The scheduled Loom interleaving harness remains a separate deliverable.

[issue 379]: https://github.com/leynos/cuprum/issues/379
[issue 80]: https://github.com/leynos/cuprum/issues/80
[issue 81]: https://github.com/leynos/cuprum/issues/81
[issue 84]: https://github.com/leynos/cuprum/issues/84
[issue 89]: https://github.com/leynos/cuprum/issues/89
[issue 125]: https://github.com/leynos/cuprum/issues/125
[issue 233]: https://github.com/leynos/cuprum/issues/233

## Hosted installation and code-health follow-up

The first hosted boundary run, `34247183097`, passed Ubuntu and Windows native
contracts. Its Verus installation failed because `UV_PYTHON=3.13` selected an
interpreter incompatible with the pinned `rust-prover-tools` package, which
requires Python 3.14. The Makefile now selects that installer runtime
explicitly; `test_prover_tools_selects_its_required_python` failed before this
correction. The failure log is `/tmp/issue379-hosted-verus-failure.log`. A
fresh hosted proof run remains required; a successful cached local installation
is not its substitute.

CodeScene identified duplicated platform dispatch and complex verification
orchestration. Windows I/O now lives beside its handle adapter, and the scripts
separate response classification, redirect traversal, progress faults,
ownership faults, and unsafe-probe classification. All five affected files
scored 10.0 without findings in `/tmp/issue379-codescene-after-*.json`. The
underlying ownership and progress kernels, symbolic domains, and unsafe
contracts are unchanged. Fresh deterministic gates and a further CodeRabbit
review remain required before publishing these follow-up changes.
