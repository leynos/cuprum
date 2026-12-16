"""Interleave fresh-process ``run_sync`` samples across two import roots.

Each sample is a fresh interpreter, and the two roots alternate within every
round, so a drifting host load biases each equally.

Usage: ``run_sync_interleave.py PYTHON REPEAT ROOT_A ROOT_B OUTPUT_JSON``.
Prints one summary line per root and writes the raw samples as JSON.
"""

import json
import os
import pathlib
import statistics
import subprocess  # ruff: ignore[suspicious-subprocess-import] - argv form, fixed probe
import sys
import typing as typ

_PYTHON = sys.argv[1]
_REPEAT = int(sys.argv[2])
# Resolved here: the probe runs with its working directory at "/", so a
# relative root such as "." would otherwise name a different directory.
_ROOTS: dict[str, str] = {
    "baseline": str(pathlib.Path(sys.argv[3]).resolve()),
    "candidate": str(pathlib.Path(sys.argv[4]).resolve()),
}
_OUTPUT = sys.argv[5]
_PROBE = str(pathlib.Path(__file__).resolve().parent / "run_sync_probe.py")
#: The most probe output accepted. The record is one short line, so a tree that
#: prints continuously is broken rather than large. This check runs after the
#: child has been captured, so it classifies a runaway tree as a failed sample
#: rather than letting its output reach the summary; it does not itself bound
#: what `subprocess.run` buffered.
_MAX_PROBE_OUTPUT_BYTES = 256 * 1024

#: How long one probe may run. A module that blocks during import would
#: otherwise hang the whole run with no document written; the timeout turns it
#: into a failed sample instead.
_PROBE_TIMEOUT_S = 120.0
_ENV = {
    "PATH": os.defpath,
    "PYTHONNOUSERSITE": "1",
    "PYTHONDONTWRITEBYTECODE": "1",
}


def sample(root: str) -> dict[str, typ.Any]:
    """Run one fresh-interpreter probe against *root*.

    The probe's ``ok`` field is kept rather than parsed and dropped: a run whose
    command failed still reports a timing, and a record that discarded the flag
    could not establish that every measured workload succeeded.

    Returns
    -------
    dict[str, float | bool]
        The probe's ``import``, ``workload``, ``modules`` and ``ok`` fields.
    """
    completed = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - argv form, fixed probe
        [_PYTHON, "-P", "-S", _PROBE, root],
        capture_output=True,
        text=True,
        env=_ENV,
        cwd="/",
        timeout=_PROBE_TIMEOUT_S,
    )
    if len(completed.stdout) + len(completed.stderr) > _MAX_PROBE_OUTPUT_BYTES:
        return {
            "import_ms": None,
            "workload_ms": None,
            "modules": None,
            "ok": False,
            "interpreter": None,
            "error": "probe output exceeded the byte ceiling",
        }
    if completed.returncode != 0:
        # Record the failed run as a sample rather than aborting: the probe's
        # stderr is the evidence for why the root could not be measured, and
        # the document is written so the other root's samples survive.
        return {
            "import_ms": None,
            "workload_ms": None,
            "modules": None,
            "ok": False,
            "interpreter": None,
            "error": completed.stderr.strip() or f"exit {completed.returncode}",
        }
    fields = _measurement_line(completed.stdout)
    return {
        "import_ms": float(fields["import"]),
        "workload_ms": float(fields["workload"]),
        "modules": float(fields["modules"]),
        "ok": fields["ok"] == "True",
        "interpreter": fields["interpreter"],
    }


def _measurement_line(stdout: str) -> dict[str, str]:
    """Return the probe's own measurement fields from *stdout*.

    A tree that prints during import would otherwise be fed to ``dict`` and
    raise, discarding a run that succeeded.

    Returns
    -------
    dict[str, str]
        The fields on the last line that carries the probe's record.

    Raises
    ------
    ValueError
        If no line carries a complete record.
    """
    required = {"import", "workload", "modules", "ok", "interpreter"}
    for line in reversed(stdout.splitlines()):
        candidate = dict(part.split("=", 1) for part in line.split() if "=" in part)
        if required <= set(candidate):
            return candidate
    msg = f"no measurement record in probe output: {stdout[-400:]!r}"
    raise ValueError(msg)


def summarize(
    label: str, root: str, rows: list[dict[str, typ.Any]]
) -> dict[str, typ.Any]:
    """Build one measurement record and print its summary line.

    Returns
    -------
    dict[str, typing.Any]
        The record written to the JSON document. A root with no successful
        sample yields a record whose timing fields are ``None`` and whose raw
        rows are preserved.
    """
    # A run whose command failed still reports a timing. Such a sample must not
    # reach the minimum or median, or a fast failure would read as a fast
    # workload; the count is reported so an excluded sample is visible.
    good = [row for row in rows if row["ok"]]
    failed = len(rows) - len(good)
    if not good:
        # Still return a record: the raw rows are the evidence for why nothing
        # succeeded, so the document must be written even for a total failure.
        print(f"{label:6} ok=0/{len(rows)} (no successful samples)")
        return {
            "label": label,
            "root": root,
            "modules": [],
            "samples": rows,
            "samples_ok": 0,
            "samples_failed": failed,
            "import_min_ms": None,
            "import_median_ms": None,
            "workload_min_ms": None,
            "workload_median_ms": None,
        }
    imports = [row["import_ms"] for row in good]
    workloads = [row["workload_ms"] for row in good]
    modules = sorted({int(row["modules"]) for row in good})
    print(
        f"{label:6} modules={modules} ok={len(good)}/{len(rows)} "
        f"import min={min(imports):7.1f} med={statistics.median(imports):7.1f} "
        f"workload min={min(workloads):7.2f} med={statistics.median(workloads):7.2f}"
    )
    return {
        "label": label,
        "root": root,
        "modules": modules,
        "samples": rows,
        "samples_ok": len(good),
        "samples_failed": failed,
        "import_min_ms": min(imports),
        "import_median_ms": statistics.median(imports),
        "workload_min_ms": min(workloads),
        "workload_median_ms": statistics.median(workloads),
    }


def _collect() -> dict[str, list[dict[str, typ.Any]]]:
    """Sample every root round by round, returning the rows per root.

    Returns
    -------
    dict[str, list[dict[str, typing.Any]]]
        The raw samples for each root label.
    """
    samples: dict[str, list[dict[str, typ.Any]]] = {name: [] for name in _ROOTS}
    for _ in range(_REPEAT):
        for name, root in _ROOTS.items():
            samples[name].append(sample(root))
    return samples


def _document(
    samples: dict[str, list[dict[str, typ.Any]]], records: list[dict[str, typ.Any]]
) -> dict[str, typ.Any]:
    """Assemble the JSON document from the samples and their summaries.

    Returns
    -------
    dict[str, typing.Any]
        The document written to ``_OUTPUT``.
    """
    return {
        # A failed probe records no interpreter, so only the values that are
        # present are collected.
        "interpreter": sorted({
            row["interpreter"]
            for rows in samples.values()
            for row in rows
            if row["interpreter"] is not None
        }),
        "repeat": _REPEAT,
        "workload": (
            "ProgramCatalogue.from_programs + sh.make + python('-c','pass').run_sync()"
        ),
        "measurements": records,
    }


def main() -> None:
    """Sample both roots round by round and write the document."""
    samples = _collect()
    records = [summarize(name, _ROOTS[name], samples[name]) for name in _ROOTS]
    document = _document(samples, records)
    pathlib.Path(_OUTPUT).write_text(json.dumps(document, indent=2), encoding="utf-8")
    print(f"wrote {_OUTPUT}")
    if any(record["samples_ok"] == 0 for record in records):
        raise SystemExit(1)


main()
