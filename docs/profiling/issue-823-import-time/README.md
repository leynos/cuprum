# Issue 823 import-time evidence

Raw measurement records and profiles for [issue 823][issue-823]. The analysis
and the decision they support are in [the ExecPlan][execplan]; this directory
holds the data that argument rests on, so a reader can recalculate the figures
rather than trust them.

[issue-823]: https://github.com/leynos/cuprum/issues/823
[execplan]: ../../execplans/issue-823-investigate-import-time-cost-growth-between-beta2-and-beta3.md

## Layout

- `interpreter.txt`: the interpreter the beta2/beta3 and beta3/candidate
  interleaved samples ran on.
- `beta2-vs-beta3.json`: the reported regression, measured interleaved.
- `beta3-vs-candidate.json`: the delivered change, measured interleaved.
- `candidate-statement-paths.json`: the delivered tree under one statement per
  access path, so a bare import is not confused with a catalogue lookup. **It
  ran on a different interpreter from the two comparisons above** — CPython
  3.15.2 free-threaded — though the driver and sample count are the same. Its
  module counts are comparable with the other records; its timings are not.
- `head-vs-beta3-3.13.json`: beta3 against the published head, 30 interleaved
  samples on the same CPython 3.13.13, so this is the controlled comparison of
  the delivered change.
- `base-vs-head-3.13.json`: the PR's comparison base (`main`) against the
  head, 30 interleaved samples, the base-to-head comparison the coding plan
  asked for.
- `run-sync-base-vs-head-3.13.json`: the same base-to-head pair under the
  one-shot `run_sync` workload.
- `run-sync-3.13.json`, `run_sync_probe.py`, `run_sync_interleave.py`: the
  one-shot `run_sync` workload the issue is actually about — build a catalogue,
  make a command, run it — sampled 30 times per tree on CPython 3.13.13 and
  interleaved by `run_sync_interleave.py`. Every sample records the child's own
  `ok` flag and interpreter version, so the document itself shows that all 60
  commands succeeded on the interpreter it names.
- `attribution_probe.sh`: regenerates the attribution counts below from a
  `git archive` of a release, so the empty-facade and mixin experiments can be
  re-run rather than taken on trust.
- `importtime-beta2.txt`, `importtime-beta3.txt`: `-X importtime` profiles.
- `module-sets/`: the `cuprum.*` module set each statement reached, including
  the `*-attribution-*` sets the probe writes.

## How the numbers were taken

Each release was extracted with `git archive <tag> cuprum` into a scratch
directory, so no wheel and no developer editable install can shadow the tree
under test. Samples were then taken with the command below.

The first sample of each run pays bytecode compilation. The driver creates a
fresh `PYTHONPYCACHEPREFIX` per run, so a `compileall` against the extracted
tree does not warm that cache, and only the later samples reuse the bytecode
the first one wrote. The minimum is therefore the first warm sample, not a
compilation-free one; the raw samples are retained so a reader can see the
spread rather than infer it.

```bash
uv run python -m benchmarks.import_time_benchmark --repeat 20 \
  --compare <beta2-root> --compare <beta3-root>
```

The command interleaves every sample between the roots, so a drifting host load
biases each root equally. The host was loaded by other work throughout, so the
absolute times are indicative and the module counts and the interleaved minimum
are the comparable figures. The minimum is quoted rather than the median
because contention can only make a run slower.

## Attribution counts

`attribution_probe.sh PYTHON TAG_OR_REF OUTPUT_DIR` imports `cuprum.sh` from an
extracted tree and writes a module set per condition. The probe mutates one
tree in place, so the rows are **cumulative**, not independent: each row keeps
every intervention above it. On CPython 3.13.13:

| condition                                          | beta2 | beta3 |
| -------------------------------------------------- | ----- | ----- |
| as shipped                                         | 159   | 221   |
| + emptied `cuprum/__init__.py`                     | 148   | 209   |
| + emptied facade, mixin modules stubbed            | 148   | 206   |
| + emptied facade, mixin bases removed from SafeCmd | n/a   | 204   |

So the 206 row measures stubbing the mixins *with the facade already empty*,
and the 204 row retains both earlier changes. Neither isolates its own
intervention against the shipped tree.

The "183" figure the ExecPlan quotes for the realistic floor belongs to a
combined experiment that also deferred `cuprum/sh/__init__.py` and
`cuprum/sinks/__init__.py`; it is not reproducible from the mixin change alone,
and the probe does not attempt it.
