"""Contracts for the rule that each suite executes once per event.

A suite that runs twice costs runner minutes twice and gates nothing extra. The
rule this module pins is that the coverage job is the *only* place the Rust
suite runs, and that no interpreter runs the Python suite both there and in the
matrix.

None of it is visible from a green run: a workflow that runs the Rust tests
twice, or that stops running them at all because the coverage lane silently
detected a Python-only project, still reports success. The reasoning behind
each assertion is recorded under "One execution per suite" in the developers'
guide.
"""

from __future__ import annotations

import re
import typing as typ

import pytest

from tests.helpers.ci_env_precedence import vcpu_budget_defects
from tests.helpers.ci_runners import (
    GENERATE_COVERAGE,
    ROOT,
    UBICLOUD_LABEL,
    UBICLOUD_VCPUS,
    expand,
    job,
    job_env,
    step_inputs,
    steps,
    workflow_env,
)

if typ.TYPE_CHECKING:
    from tests.helpers.workflow_types import Step

#: The jobs that run the shared coverage action, one per event type.
COVERAGE_JOBS = (("ci.yml", "coverage"), ("coverage-main.yml", "coverage-upload"))
#: Inputs that make the shared action execute the Rust suite. Detection alone
#: would not: Cuprum's workspace lives under `rust/`, so the repository root has
#: no `Cargo.toml` and the action would classify the project as Python-only and
#: skip the Rust tests entirely.
RUST_EXECUTION_INPUTS: typ.Final = {
    "language": "mixed",
    "cargo-manifest": "rust/Cargo.toml",
    "all-targets": "true",
    "all-features": "true",
    "doctests": "true",
}
#: The interpreter the coverage job runs pytest on. The matrix leg for this
#: version must not run the Python suite as well.
COVERED_PYTHON_VERSION = "3.12"
#: The exact expression a runner-bounded env value must carry.
VCPU_EXPRESSION = "${{ env.LINUX_RUNNER_VCPUS }}"
#: Commands that execute the Rust suite. `make test-python` and
#: `make test-extension` are absent by construction: `\btest\b(?!-)` does not
#: match a hyphenated target, so the allowed ones need no special case.
FORBIDDEN_TEST_COMMANDS = (
    re.compile(r"\bmake\s+test\b(?!-)"),
    re.compile(r"\bmake\s+test-rust\b"),
    re.compile(r"\bnextest\s+run\b"),
    re.compile(r"\bcargo\s+test\b"),
)


def _coverage_step(workflow_name: str, job_name: str) -> Step:
    """Return the shared coverage action step declared by one job.

    Parameters
    ----------
    workflow_name : str
        File name of the workflow under ``.github/workflows``.
    job_name : str
        Identifier of the coverage job.

    Returns
    -------
    Step
        The step invoking the shared coverage action.
    """
    matches = [
        step
        for step in steps(workflow_name, job_name)
        if step.get("uses") == GENERATE_COVERAGE
    ]
    # Exactly one, not merely a first. A second invocation would run the whole
    # suite again, and checking only the first would report that as clean.
    assert len(matches) == 1, (
        f"{workflow_name}:{job_name} must invoke the coverage action exactly "
        f"once, found {len(matches)}"
    )
    return matches[0]


def _serialized_targets(makefile: str) -> tuple[str, ...]:
    """Return `.NOTPARALLEL` targets after collapsing Make continuations."""
    joined_makefile = makefile.replace("\\\n", " ")
    notparallel = next(
        (
            line
            for line in joined_makefile.splitlines()
            if line.startswith(".NOTPARALLEL:")
        ),
        None,
    )
    assert notparallel is not None, "the Makefile must declare .NOTPARALLEL"
    return tuple(notparallel.partition(":")[2].split())


@pytest.mark.parametrize(("workflow_name", "job_name"), COVERAGE_JOBS)
def test_coverage_executes_the_rust_suite(workflow_name: str, job_name: str) -> None:
    """Keep the Rust suite running, and running under instrumentation."""
    inputs = step_inputs(
        _coverage_step(workflow_name, job_name),
        f"{workflow_name}:{job_name} coverage must declare inputs",
    )
    wrong = {
        name: inputs.get(name)
        for name, expected in RUST_EXECUTION_INPUTS.items()
        if inputs.get(name) != expected
    }
    assert not wrong, (
        f"{workflow_name}:{job_name} is the only execution of the Rust suite, "
        f"so it must pass {RUST_EXECUTION_INPUTS}; got {wrong}"
    )


@pytest.mark.parametrize(("workflow_name", "job_name"), COVERAGE_JOBS)
def test_coverage_keeps_the_warnings_posture_and_core_budget(
    workflow_name: str, job_name: str
) -> None:
    """Carry the flags the uninstrumented run enforced into the surviving one."""
    environment = _coverage_step(workflow_name, job_name).get("env")
    assert isinstance(environment, dict), (
        f"{workflow_name}:{job_name} coverage must declare env"
    )
    assert environment.get("RUSTFLAGS") == "-D warnings", (
        f"{workflow_name}:{job_name} must keep denying warnings now that this "
        "is the only Rust execution"
    )
    for name in ("CARGO_BUILD_JOBS", "NEXTEST_TEST_THREADS"):
        # The whole expression, not a substring of it: `NOT_LINUX_RUNNER_VCPUS`
        # contains the constant's name and would satisfy a containment check
        # while binding something else entirely.
        assert environment.get(name) == VCPU_EXPRESSION, (
            f"{workflow_name}:{job_name} must bound {name} by {VCPU_EXPRESSION}, "
            f"got {environment.get(name)!r}"
        )


@pytest.mark.parametrize(("workflow_name", "job_name"), COVERAGE_JOBS)
def test_the_coverage_thread_budget_is_the_billed_vcpu_count(
    workflow_name: str, job_name: str
) -> None:
    """Tie the coverage thread budget to the runner shape it is billed for.

    Both coverage jobs derive `CARGO_BUILD_JOBS` and `NEXTEST_TEST_THREADS`
    from `LINUX_RUNNER_VCPUS`, so that binding is only meaningful while the
    inherited value states the runner's real core count. A job-level
    declaration is visible to the expressions and must equal the billed count;
    a step-level declaration is evaluated after them and is refused outright.
    `ci.yml`'s workflow value is pinned by `test_ci_worker_bounds.py`, which
    does not read `coverage-main.yml`.
    """
    step_env = _coverage_step(workflow_name, job_name).get("env")
    assert isinstance(step_env, dict), (
        f"{workflow_name}:{job_name} coverage must declare step env"
    )
    defects = vcpu_budget_defects(
        workflow_env(workflow_name),
        job_env(workflow_name, job_name),
        step_env,
        str(UBICLOUD_VCPUS),
    )
    assert not defects, (
        f"{workflow_name}:{job_name} must derive its thread budget from the "
        f"{UBICLOUD_VCPUS} vCPU of {UBICLOUD_LABEL}; got {defects}"
    )


@pytest.mark.parametrize(
    ("workflow", "job", "step", "expected"),
    [
        pytest.param({"LINUX_RUNNER_VCPUS": "2"}, {}, {}, [], id="workflow-only"),
        pytest.param(
            {"LINUX_RUNNER_VCPUS": "2"},
            {"LINUX_RUNNER_VCPUS": "2"},
            {},
            [],
            id="job-equal",
        ),
        pytest.param(
            {"LINUX_RUNNER_VCPUS": "2"},
            {"LINUX_RUNNER_VCPUS": "4"},
            {},
            ["inherited-value"],
            id="job-shadows-workflow",
        ),
        pytest.param(
            {"LINUX_RUNNER_VCPUS": "2"},
            {"LINUX_RUNNER_VCPUS": "4"},
            {"LINUX_RUNNER_VCPUS": "2"},
            ["step-declaration", "inherited-value"],
            id="step-declaration-cannot-shadow",
        ),
        pytest.param({}, {}, {}, ["inherited-value"], id="undeclared"),
    ],
)
def test_the_vcpu_budget_scanner_reports_each_defect(
    *,
    workflow: dict[str, object],
    job: dict[str, object],
    step: dict[str, object],
    expected: list[str],
) -> None:
    """Each defect must be seen, or the live assertion proves nothing.

    `job-shadows-workflow` is the row a workflow-only reader gets wrong.
    `step-declaration-cannot-shadow` is the counterexample from the review: a
    step declaring the billed value still leaves the expressions reading the
    job's value, so both defects must be reported.
    """
    found = vcpu_budget_defects(workflow, job, step, "2")
    assert found == expected, (
        f"the scanner reported {found} for workflow {workflow}, job {job} "
        f"and step {step}, not {expected}"
    )


def test_no_other_job_executes_the_rust_suite() -> None:
    """Fail if an uninstrumented Rust run reappears anywhere.

    `make test` still runs both suites, which is what a contributor wants
    locally. CI must call `make test-python`, never `make test`, outside the
    coverage jobs.
    """
    offenders: list[str] = []
    for workflow_name, job_name in expand({
        "ci.yml": ("lint-test", "typecheck-test", "extension-tests"),
        "coverage-main.yml": (),
    }):
        for step in steps(workflow_name, job_name):
            script = str(step.get("run", ""))
            # Each forbidden command is matched on its own. Skipping the rest
            # of a script because it also contains an allowed target would let
            # `make test-python && make test` through.
            hits = [
                pattern.pattern
                for pattern in FORBIDDEN_TEST_COMMANDS
                if pattern.search(script)
            ]
            if hits:
                offenders.append(
                    f"{workflow_name}:{job_name}:{step.get('name')} {hits}"
                )
    assert not offenders, (
        "the coverage job is the only execution of the Rust suite; these run "
        f"it again uninstrumented: {offenders}"
    )


def test_the_covered_interpreter_does_not_repeat_the_python_suite() -> None:
    """Run pytest once per interpreter, counting the coverage job's run.

    The matrix has no leg on the interpreter the coverage job runs, so its
    test step can be unconditional. That interpreter is still typechecked:
    the `coverage` job runs `make typecheck`.
    """
    matrix_job = job("ci.yml", "typecheck-test")
    strategy = matrix_job.get("strategy")
    assert isinstance(strategy, dict), "typecheck-test must declare a strategy"
    matrix = strategy.get("matrix")
    assert isinstance(matrix, dict), "typecheck-test must declare a matrix"
    include = matrix.get("include")
    assert isinstance(include, list), "typecheck-test must list its legs"
    # Every leg, not a mapping keyed by version: two legs naming the same
    # interpreter would collapse and hide one of them.
    covered = [
        leg for leg in include if leg["python-version"] == COVERED_PYTHON_VERSION
    ]
    assert not covered, (
        f"no matrix leg may run {COVERED_PYTHON_VERSION}: the coverage job runs "
        f"its suite and its typechecker; found {covered}"
    )
    typecheck = [
        step
        for step in steps("ci.yml", "coverage")
        if " ".join(str(step.get("run", "")).split()) == "make typecheck"
    ]
    assert len(typecheck) == 1, (
        f"coverage must run `make typecheck` once for "
        f"{COVERED_PYTHON_VERSION}, found {len(typecheck)}"
    )
    assert "if" not in typecheck[0], "the covered typecheck must not be guarded"


def test_the_extension_gate_is_not_a_duplicate_run() -> None:
    """Record why `extension-tests` survives the deduplication.

    It runs the same interpreter as the coverage job, but with the compiled
    extension present. Coverage runs without it and the gated modules skip
    there; run 33752095108 logged its `rust-backend` cases as SKIPPED. The two
    runs therefore execute different code.

    Selection is by what the steps run, not by what they are called. A step
    labelled "Build the native extension" that no longer builds it would
    otherwise satisfy this contract.
    """
    scripts = [str(step.get("run", "")) for step in steps("ci.yml", "extension-tests")]
    builds = [index for index, run in enumerate(scripts) if "make develop" in run]
    gated = [index for index, run in enumerate(scripts) if "make test-extension" in run]
    assert len(builds) == 1, (
        "ci.yml:extension-tests must build the extension exactly once, "
        f"found {len(builds)} steps running `make develop`"
    )
    assert len(gated) == 1, (
        "ci.yml:extension-tests must run the gated modules exactly once, "
        f"found {len(gated)} steps running `make test-extension`"
    )
    assert builds[0] < gated[0], (
        "the extension must be built before the gated modules run, or they "
        "skip exactly as they do under coverage"
    )
    coverage_scripts = [
        str(step.get("run", "")) for step in steps("ci.yml", "coverage")
    ]
    assert not any("make develop" in run for run in coverage_scripts), (
        "if the coverage job ever builds the extension it starts covering the "
        "boundary, and `extension-tests` becomes a duplicate run"
    )


def test_make_keeps_both_suites_available_locally() -> None:
    """Keep local suites available while serializing their heavy builds."""
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    test_target = makefile.split("\ntest:", 1)[1].split("\n\n", 1)[0]
    serialized_targets = _serialized_targets(makefile)
    assert "test" in serialized_targets, (
        "the test aggregate must serialize its direct prerequisites under parallel Make"
    )
    assert re.search(
        r"^test:\s+test-selection\s+test-python\s+test-rust\b",
        makefile,
        re.MULTILINE,
    ), "the aggregate must order selection, Python, then Rust"
    assert "test-python" in test_target, (
        "`make test` must still run the Python suite for contributors"
    )
    assert "test-rust" in test_target, (
        "`make test` must still run the Rust suite for contributors"
    )
    rust_target = makefile.split("\ntest-rust:", 1)[1].split("\n\n", 1)[0]
    assert "nextest run" in rust_target, (
        "`make test-rust` must keep running the Rust suite"
    )


def test_test_rust_cleans_its_run_home_after_interrupt_or_termination() -> None:
    """Remove the private Cargo home when a Rust test run is interrupted."""
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    rust_target = makefile.split("\ntest-rust:", 1)[1].split("\n\n", 1)[0]

    signal_cleanup_contract = (
        r"(?s)"
        r"(?=.*trap cleanup EXIT)"
        r"(?=.*trap 'handle_signal 130' INT)"
        r"(?=.*trap 'handle_signal 143' TERM)"
        r'(?=.*trap - EXIT INT TERM; cleanup; exit "\$\$1")'
    )
    assert re.search(signal_cleanup_contract, rust_target), (
        "normal exit, interrupt, and termination must remove the run-local "
        "Cargo home and preserve the signal exit status"
    )


def test_notparallel_target_reader_joins_continued_declarations() -> None:
    """Keep targets on continued `.NOTPARALLEL` lines in the result."""
    assert _serialized_targets(".NOTPARALLEL: lint \\\n  test rust-lint\n") == (
        "lint",
        "test",
        "rust-lint",
    ), "the target reader must collapse Make continuations before splitting"
