"""Test unsafe-probe classification and byte-safe source restoration."""

from __future__ import annotations

import typing as typ

import pytest

from scripts import boundary_probe
from scripts.boundary_probe import probe_appended, unsafe_was_forbidden
from scripts.tests.boundary_harness_support import FORBID_NOTE, UNSAFE_BLOCK_REJECTION

if typ.TYPE_CHECKING:
    from pathlib import Path


SUMMARY = "error: could not compile `cuprum-streams` (lib) due to 1 previous error\n"


@pytest.mark.parametrize(
    "output",
    [
        pytest.param(UNSAFE_BLOCK_REJECTION + SUMMARY, id="block"),
        pytest.param(
            f"error: declaration of an `unsafe` function\n{FORBID_NOTE}{SUMMARY}",
            id="function",
        ),
        pytest.param(
            f"error: declaration of an `unsafe` trait\n{FORBID_NOTE}"
            f"error: implementation of an `unsafe` trait\n{SUMMARY}",
            id="trait",
        ),
        pytest.param(
            "error: usage of an `unsafe` block\n"
            "  = note: requested on the command line with `-F unsafe-code`\n"
            "error: aborting due to 1 previous error; 1 warning emitted\n",
            id="command-line",
        ),
        pytest.param(
            "\x1b[1m\x1b[91merror\x1b[0m\x1b[1m: usage of an `unsafe` block\x1b[0m\n"
            + FORBID_NOTE,
            id="coloured",
        ),
    ],
)
def test_the_unsafe_prohibition_is_recognized(output: str) -> None:
    """Each form of rejected unsafe code counts, but only on a failed exit."""
    assert unsafe_was_forbidden(1, output), "the prohibition was not recognized"
    assert not unsafe_was_forbidden(0, output), (
        "a diagnostic without a failure exit is not a rejection"
    )


@pytest.mark.parametrize(
    "unrelated",
    [
        pytest.param("error[E0308]: mismatched types\n", id="type-error"),
        pytest.param("error: unused variable: `x`\n", id="denied-lint"),
        pytest.param(
            "error: rustc 1.88.0 is not supported by the following package:\n",
            id="msrv",
        ),
        pytest.param(
            "error: the lock file Cargo.lock needs to be updated but --locked was "
            "passed to prevent this\n",
            id="lockfile",
        ),
    ],
)
def test_an_unrelated_error_is_never_a_rejection(unrelated: str) -> None:
    """An unrelated failure proves nothing, even beside the prohibition."""
    assert not unsafe_was_forbidden(1, unrelated + SUMMARY), (
        "an unrelated failure is not a rejection"
    )
    assert not unsafe_was_forbidden(1, UNSAFE_BLOCK_REJECTION + unrelated + SUMMARY), (
        "an unrelated failure beside the prohibition is not a rejection"
    )


def test_a_probe_is_removed_even_when_compilation_fails(tmp_path: Path) -> None:
    """The context manager restores the source on both exit paths."""
    target = tmp_path / "lib.rs"
    target.write_text("pub fn production() {}\n", encoding="utf-8")
    original = target.read_text(encoding="utf-8")
    probe = "pub fn unsafe_probe() { unsafe {} }"
    with probe_appended(target, probe):
        assert probe in target.read_text(encoding="utf-8"), "the probe was not applied"
    assert target.read_text(encoding="utf-8") == original, (
        "the probe was not removed on the normal path"
    )
    msg = "boom"
    with (
        pytest.raises(ValueError, match=msg),
        probe_appended(target, probe),
    ):
        raise ValueError(msg)
    assert target.read_text(encoding="utf-8") == original, (
        "the probe was not removed when the body raised"
    )


def test_check_target_rejects_an_unrelated_failure_and_restores_source(
    tmp_path: Path,
) -> None:
    """The integrated probe check requires its diagnostic and restores source."""
    target = tmp_path / "lib.rs"
    original = b"pub fn production() {}\n"
    target.write_bytes(original)
    logs = tmp_path / "logs"
    logs.mkdir()
    compiled_source: list[bytes] = []

    def compile_workspace(_workspace: Path) -> tuple[int, str]:
        """Record the temporary source and return an unrelated failure."""
        compiled_source.append(target.read_bytes())
        return 1, "error: unexpected compiler failure"

    configuration = boundary_probe._ProbeConfiguration(
        probes=("pub fn unsafe_probe() { unsafe {} }",),
        compile_workspace=compile_workspace,
    )
    with pytest.raises(RuntimeError, match="did not reject unsafe probe"):
        boundary_probe.check_target(
            workspace=tmp_path,
            path=target,
            logs=logs,
            configuration=configuration,
        )

    assert len(compiled_source) == 1, "the unsafe probe must reach the compiler"
    assert b"unsafe_probe" in compiled_source[0], "the temporary probe was not applied"
    assert target.read_bytes() == original, (
        "the rejected probe must restore original bytes"
    )
    assert len(list(logs.iterdir())) == 1, "the rejection diagnostic must be retained"
