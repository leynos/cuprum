# Issue 823 import-time evidence

Raw measurement records and profiles for [issue 823][issue-823]. The analysis
and the decision they support are in [the ExecPlan][execplan]; this directory
holds the data that argument rests on, so a reader can recalculate the figures
rather than trust them.

[issue-823]: https://github.com/leynos/cuprum/issues/823
[execplan]: ../../execplans/issue-823-investigate-import-time-cost-growth-between-beta2-and-beta3.md

## Layout

- `interpreter.txt`: the exact interpreter every timing sample ran on.
- `beta2-vs-beta3.json`: the reported regression, measured interleaved.
- `beta3-vs-candidate.json`: the delivered change, measured interleaved.
- `candidate-statement-paths.json`: the delivered tree under one statement per
  access path, so a bare import is not confused with a catalogue lookup.
- `importtime-beta2.txt`, `importtime-beta3.txt`: `-X importtime` profiles.
- `module-sets/`: the `cuprum.*` module set each statement reached.

## How the numbers were taken

Each release was extracted with `git archive <tag> cuprum` into a scratch
directory, so no wheel and no developer editable install can shadow the tree
under test, and compiled with `compileall` so the timing does not include
first-run bytecode compilation. Samples were then taken with the command below.

```bash
uv run python -m benchmarks.import_time_benchmark --repeat 20 \
  --compare <beta2-root> --compare <beta3-root>
```

The command interleaves every sample between the roots, so a drifting host load
biases each root equally. The host was loaded by other work throughout, so the
absolute times are indicative and the module counts and the interleaved minimum
are the comparable figures. The minimum is quoted rather than the median
because contention can only make a run slower.
