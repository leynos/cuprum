# Tee hot-path profiling harness

This directory contains a deterministic profiling harness for the parent-side
tee and capture path used by `echo=True` and `capture=True`. It is separate from
`pipeline_worker.py`, which measures end-to-end pipeline throughput with a
subprocess sink and therefore bypasses the final parent consume loop.

## Prerequisites

Linux is the reference platform for profiler artefacts. Build Cuprum with debug
information and frame pointers before collecting samples:

```bash
export RUSTFLAGS="-C force-frame-pointers=yes"
export PYTHONPERFSUPPORT=1
maturin develop --release
```

Install `perf` and `inferno-collapse-perf` for the primary profiler workflow.
`py-spy` is optional and is only intended as a Python-first corroborating view.

## Fixture generation

Generate fixtures once and reuse them across all profiling runs. Fixture
generation is intentionally outside the profiled workload.

Unwrapped fixture:

```bash
uv run python benchmarks/deterministic_b64_fixture.py \
  --seed 12345 \
  --raw-bytes 1610612736 \
  --wrap 0 \
  --output dist/fixtures/seed12345-nowrap.b64 \
  --manifest dist/fixtures/seed12345-nowrap.json
```

Line-oriented fixture for callback scenarios:

```bash
uv run python benchmarks/deterministic_b64_fixture.py \
  --seed 12345 \
  --raw-bytes 1610612736 \
  --wrap 76 \
  --output dist/fixtures/seed12345-wrap76.b64 \
  --manifest dist/fixtures/seed12345-wrap76.json
```

Recommended raw fixture sizes are:

- smoke: 64 MiB (mebibytes);
- medium: 512 MiB (mebibytes);
- heavy: 1.5 GiB (gibibytes), producing roughly 2 GiB of base64 text.

The manifest records the seed, raw size, wrapping mode, output byte count,
output SHA-256, and generator algorithm identifier.

## Planning

Generate a serial plan without executing scenarios:

```bash
uv run python benchmarks/profile_tee_hotpath.py plan > dist/profiles/plan.json
```

The default matrix is fixed:

- `echo-devnull-nocb-s1`
- `echo-textblackhole-nocb-s1`
- `echo-pty-nocb-s1`
- `tee-devnull-nocb-s1`
- `echo-devnull-cb-s1`
- `echo-devnull-nocb-s4-python`
- `echo-devnull-nocb-s4-rust`

The pure-Python stream read-size default is 65536 bytes, selected by the
15-round interleaved sweep recorded in
[`docs/tee-hotpath-read-size-sweep-2026-08-29.md`](../docs/tee-hotpath-read-size-sweep-2026-08-29.md).
The sweep used the private `--read-sizes` control to compare 4096 bytes with
the candidate values; this option is for measurement and does not add a user
configuration surface.

## Running scenarios

Run one unprofiled scenario to validate the workload and write `scenario.json`,
`worker-result.json`, and `notes.txt`:

```bash
uv run python benchmarks/profile_tee_hotpath.py run-scenario \
  --scenario echo-devnull-nocb-s1
```

Run one scenario with `perf` and generate all primary artefacts:

```bash
uv run python benchmarks/profile_tee_hotpath.py \
  --profiler perf \
  run-scenario \
  --scenario echo-devnull-nocb-s1
```

The `perf` sampling defaults match
`perf record -F 999 -g --call-graph dwarf,16384`. Tune them without editing the
harness by passing `--perf-frequency` or `--perf-call-graph` before the
subcommand.

Run the full matrix serially:

```bash
uv run python benchmarks/profile_tee_hotpath.py --profiler perf run
```

Serial execution is deliberate. It reduces noise and avoids cross-profile
contamination.

## Artefacts

Each scenario writes under `dist/profiles/<scenario-name>/`.

Primary profiled runs produce:

- `scenario.json`: full resolved scenario configuration;
- `worker-result.json`: machine-readable workload status and timing;
- `perf.data`: raw `perf record` capture;
- `perf.report.txt`: text call tree from `perf report --stdio`;
- `stacks.folded`: folded stacks from `perf script` and
  `inferno-collapse-perf`;
- `summary.json`: ranked inclusive frames, leaf frames, and stacks.

`worker-result.json` includes selector metrics alongside timing and throughput
fields:

- `lock_wait_seconds`: total time spent waiting for backend selection lock;
- `reentrant_rejection_count`: count of rejected nested selector activations.

It also includes `stream_telemetry`, an aggregate of completed stream-operation
events. Its `groups` mapping is keyed first by the closed operation
(`stream_drain`, `pipeline_transfer`, or `native_hop_settle`) and then by the
closed outcome. Every group, and the `totals` aggregate, contains:

- `bytes_consumed`: total bytes returned by readers;
- `read_operations`: completed reader calls, including EOF reads;
- `operation_count`: completed stream operations; and
- `duration_seconds`: sum of monotonic operation durations.

The telemetry observes every completed stream-operation event, including the
bounded post-close settle that follows a native Rust pipeline hop. Consequently,
`pipeline_transfer` may be absent when the Rust backend handles a pipeline
hop, and `native_hop_settle` appears only when that settle runs.

Read-size sweeps additionally write `read-size-sweep.json`. Its additive
`stream_telemetry_summary` key combines the `stream_telemetry` groups from all
samples, using the same closed operation and outcome structure and the same
`bytes_consumed`, `read_operations`, `operation_count`, and `duration_seconds`
fields.

Optional `py-spy` runs write `pyspy.raw`.

## Interpretation

Use the scenario comparisons to separate likely sources of cost:

- compare `echo-devnull-nocb-s1`, `echo-textblackhole-nocb-s1`, and
  `echo-pty-nocb-s1` to isolate bytes, text, and terminal-like sink behaviour;
- compare `tee-devnull-nocb-s1` with `echo-devnull-nocb-s1` to estimate capture
  accumulation and final decode cost;
- compare `echo-devnull-cb-s1` with `echo-devnull-nocb-s1` to estimate
  incremental decode and line splitting overhead;
- compare `echo-devnull-nocb-s4-python` with
  `echo-devnull-nocb-s4-rust` to distinguish inter-stage pumping cost from the
  constant final tee path.

Treat `_READ_SIZE = 65536`, per-chunk flush, `bytearray.extend` plus final
decode, and callback line splitting as hypotheses. The harness exists to test
them, not to assume them.

## Bounded presentation delivery

Run the serial queue, worker memory and public command sweep with
`make delivery-bench > dist/delivery-bench.json` after creating `dist/`. The
target uses the pure Python backend by default. Repeat with
`DELIVERY_BENCH_BACKEND=rust` when the optional extension is installed. A
forced backend that is unavailable fails instead of producing fallback data.

The default sweep uses three trials, 16 KiB and 64 KiB chunks, 64 KiB, 256 KiB
and 1 MiB queue capacities, 10 ms, 50 ms and 250 ms settlement allowances, and
1, 4, 16 and 32 blocked workers. A controlled event holds one write or flush
before 32 more chunks are offered. The report separates queued source bytes,
the active payload, refused bytes and unconfirmed bytes. After measurement the
harness releases each operation and joins its thread. Real `run_sync()` trials
emit 1 MiB with full capture and compare silent capture, explicit inline echo
and explicit bounded echo at each requested grace. Output reports actual chunk
sizes, captured and delivered bytes, and completion through loop shutdown.

The JSON schema version is 1. Each report records host, Python version,
resolved backend, inputs, individual trials and observed settlement median,
95th percentile and maximum. The first command trial in each scenario is
labelled cold and later trials warm. These labels describe this interpreter's
first invocation and do not claim a cold operating-system cache. Worker memory
reports Linux resident and virtual deltas and traced Python allocations.
Allocator reuse can reduce later deltas, so repeat the entire command in a
fresh interpreter when comparing concurrency limits. Virtual memory includes
stack and allocator reservations and is distinct from resident memory.

Controlled sinks retain no adapter data. Adapter retention is explicitly zero
in those trials. The measurements exclude caller destination buffers and
child-process memory. Arbitrary destination allocation cannot be bounded by a
presentation queue. The separate `adapters` rows measure partial-line
retention, completed line size and escaping expansion for each capacity and
chunk size. Each trial feeds 32 chunks without a terminator to the production
limiter, finishes the line and escapes a title of percent signs. All queue
values refer to original source bytes. The controlled ASCII workload has equal
source and encoded payload sizes.

Use `DELIVERY_BENCH_ARGS` to narrow or extend the sweep, for example
`make delivery-bench DELIVERY_BENCH_ARGS='--trials 1 --workers 1 4'`. Finite,
nonnegative grace values and positive integer dimensions are required. Every
capacity must fit the largest chunk. The watchdog allows ten seconds beyond the
grace, and their sum must fit within `threading.TIMEOUT_MAX`.

## Import-time measurement

`import_time_benchmark.py` measures the fixed cost a process pays to import
Cuprum, which the throughput harnesses deliberately amortize away. Each sample
runs in a fresh interpreter started with `-P` and `-S` and a cleared
environment, so a warm interpreter or a developer's editable install cannot
stand in for the tree under test. The harness reports the fastest (`min`) and
median sample beside the number of `cuprum.*` modules the statement loaded; the
minimum is the figure to quote on a loaded host, because contention can only
make a run slower.

The import root reaches the child as an argument inserted into `sys.path`, not
through `PYTHONPATH`: that variable is a path-separated list, so a legitimate
directory name containing the separator would silently measure a different
tree. The harness drains the child's pipes with `selectors`, which watches
pipes on POSIX only, so it is POSIX-only and refuses other platforms with
`PumpUnsupportedError`.

Measure the default entry points of the working tree:

```bash
uv run python -m benchmarks.import_time_benchmark --repeat 20 \
  --output dist/benchmarks/import-time.json
```

Compare two import roots — directories that *contain* a `cuprum` package, such
as two `git archive` extractions of different revisions:

```bash
uv run python -m benchmarks.import_time_benchmark --repeat 30 \
  --compare /tmp/trees/beta2 --compare /tmp/trees/beta3
```

`--compare` interleaves the roots' samples round by round, which reduces each
root's exposure to slow drift in the host's load. It does not make the
conditions equal: a load change between two adjacent child executions still
affects them differently, so treat a small delta as noise rather than as a
result. The harness asserts no threshold. It produces the samples and the
summary; whether a delta justifies a code change is a decision for the reader,
and should rest on a profile (`-X importtime`) that attributes the delta to
specific modules rather than on module counts alone.
