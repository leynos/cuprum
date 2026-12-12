"""Command-line surface tests for the benchmark baseline fetch helper."""

from __future__ import annotations

import io
import typing as typ
import zipfile
import zlib

import pytest

from benchmarks.fetch_main_benchmark_baseline import (
    GITHUB_TOKEN_ENV_VAR,
    MAIN_BASELINE_NOT_FOUND_EXIT_CODE,
    ArtefactQuery,
    _parse_args,
    main,
)
from cuprum.unittests._artefact_archive_support import (
    deflate_member_archive,
    published_names,
)
from cuprum.unittests._fetch_baseline_cli_support import ARTEFACT_NAME, main_cli_args

if typ.TYPE_CHECKING:
    import pathlib as pth
    from collections import abc as cabc

# The help text is asserted semantically rather than by snapshot: argparse
# rewrapped ``--artifact-name ARTEFACT_NAME`` between Python 3.12 and 3.13, so a
# stored transcript pins formatter behaviour rather than the CLI's contract.
# This literal pins the parser's own ``description``, which is deliberately
# decoupled from the module docstring so ``--help`` stays a single line.
EXPECTED_HELP_DESCRIPTION = (
    "Download the latest `main` benchmark baseline artefact matching --run-status."
)
EXPECTED_CLI_OPTIONS = (
    ("--repository", "GitHub repository in owner/name form."),
    ("--workflow", "Workflow file name or workflow identifier."),
    (
        "--artifact-name",
        "Artefact name to download from the latest run matching --run-status.",
    ),
    ("--output-dir", "Directory that receives the extracted artefact files."),
    ("--branch", "Branch to query for workflow runs matching --run-status."),
    ("--event", "Workflow event to query for runs matching --run-status."),
    (
        "--run-status",
        "GitHub run-status filter; use 'completed' for measurement artefacts.",
    ),
    ("--token-env", "Environment variable containing the GitHub token."),
)
REQUIRED_CLI_OPTIONS = ("--repository", "--workflow", "--artifact-name", "--output-dir")
ARGUMENT_ERROR_EXIT_CODE = 2
#: The colour controls CPython and pytest read. Every case starts with all of
#: them removed, so its name describes the environment it exercises even though
#: `make test` exports the gate's policy into this process.
_COLOUR_VARIABLES = ("FORCE_COLOR", "PYTHON_COLORS", "PY_COLORS", "NO_COLOR")
#: Ambient colour settings the help case must be immune to. CPython 3.14 and
#: later colour ``argparse`` help whenever the environment asks for it, and the
#: coloured renderer consumes the backticks around ``main`` as markup, so the
#: plain-text expectations below can only be asserted against a pinned renderer.
_AMBIENT_COLOUR_ENVIRONMENTS = (
    pytest.param({"FORCE_COLOR": "1"}, id="force-colour"),
    pytest.param(
        {"PYTHON_COLORS": "1", "FORCE_COLOR": "1"},
        id="python-colour-over-force-colour",
    ),
    pytest.param(
        {"PY_COLORS": "1", "FORCE_COLOR": "1", "NO_COLOR": ""},
        id="py-colour-with-empty-no-colour",
    ),
    pytest.param({}, id="colour-variables-absent"),
)


def _unwrapped(text: str) -> str:
    """Normalize argparse wrapping, including a split long-option spelling."""
    return " ".join(text.split()).replace("--run- status", "--run-status")


def _pin_plain_help(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin ``argparse`` help to plain text whatever the caller exported."""
    monkeypatch.setenv("PYTHON_COLORS", "0")
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.delenv("FORCE_COLOR", raising=False)


def _stub_baseline_download(
    monkeypatch: pytest.MonkeyPatch,
    archive_bytes: bytes,
) -> None:
    """Point the CLI at a stub artefact download returning *archive_bytes*."""
    monkeypatch.setenv(GITHUB_TOKEN_ENV_VAR, "token")
    monkeypatch.setattr(
        "benchmarks.fetch_main_benchmark_baseline.find_latest_artefact_download_url",
        lambda **_: "https://example.invalid/baseline.zip",
    )
    monkeypatch.setattr(
        "benchmarks.fetch_main_benchmark_baseline._download_bytes",
        lambda **_: archive_bytes,
    )


@pytest.mark.parametrize("ambient_colour", _AMBIENT_COLOUR_ENVIRONMENTS)
def test_cli_help_documents_every_option(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    ambient_colour: cabc.Mapping[str, str],
) -> None:
    """``--help`` should exit cleanly and describe each supported option."""
    for variable in _COLOUR_VARIABLES:
        monkeypatch.delenv(variable, raising=False)
    for variable, value in ambient_colour.items():
        monkeypatch.setenv(variable, value)
    _pin_plain_help(monkeypatch)

    with pytest.raises(SystemExit) as help_exit:
        main(["--help"])
    captured = capsys.readouterr().out
    assert "\x1b" not in captured, (
        "--help must render plain text once the colour environment is pinned, "
        f"got: {captured!r}"
    )
    help_text = _unwrapped(captured)

    assert help_exit.value.code == 0, (
        f"--help must exit successfully, got {help_exit.value.code}"
    )
    assert "fetch_main_benchmark_baseline.py" in help_text, (
        "the usage line must identify the program"
    )
    assert _unwrapped(EXPECTED_HELP_DESCRIPTION) in help_text, (
        f"--help must carry the short CLI description, got: {help_text}"
    )
    for option, description in EXPECTED_CLI_OPTIONS:
        assert option in help_text, f"--help must list {option}, got: {help_text}"
        assert _unwrapped(description) in help_text, (
            f"--help must describe {option} as {description!r}, got: {help_text}"
        )


def test_cli_applies_optional_argument_defaults(tmp_path: pth.Path) -> None:
    """Optional arguments should keep their documented defaults."""
    arguments = _parse_args(main_cli_args(tmp_path))

    assert arguments.branch == "main", (
        f"--branch must default to 'main', got {arguments.branch!r}"
    )
    assert arguments.event == "push", (
        f"--event must default to 'push', got {arguments.event!r}"
    )
    assert arguments.run_status == "success", (
        f"--run-status must default to 'success', got {arguments.run_status!r}"
    )
    assert arguments.token_env == GITHUB_TOKEN_ENV_VAR, (
        f"--token-env must default to {GITHUB_TOKEN_ENV_VAR!r}, "
        f"got {arguments.token_env!r}"
    )
    assert arguments.artefact_name == ARTEFACT_NAME, (
        f"--artifact-name must bind to artefact_name as {ARTEFACT_NAME!r}, "
        f"got {arguments.artefact_name!r}"
    )


@pytest.mark.parametrize("omitted", REQUIRED_CLI_OPTIONS)
def test_cli_rejects_missing_required_option(
    omitted: str,
    tmp_path: pth.Path,
) -> None:
    """Each required option should be enforced by the parser."""
    argv = main_cli_args(tmp_path)
    index = argv.index(omitted)
    del argv[index : index + 2]

    with pytest.raises(SystemExit) as parse_exit:
        _parse_args(argv)

    assert parse_exit.value.code == ARGUMENT_ERROR_EXIT_CODE, (
        f"omitting {omitted} must exit with {ARGUMENT_ERROR_EXIT_CODE}, "
        f"got {parse_exit.value.code}"
    )


def test_main_requires_github_token(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """CLI should fail fast, and name the variable, when the token is unset."""
    monkeypatch.delenv(GITHUB_TOKEN_ENV_VAR, raising=False)

    with pytest.raises(SystemExit) as token_exit:
        main(main_cli_args(tmp_path))

    assert str(token_exit.value) == (
        f"missing GitHub token in environment variable {GITHUB_TOKEN_ENV_VAR}"
    ), (
        f"a missing token must name {GITHUB_TOKEN_ENV_VAR}, "
        f"got {str(token_exit.value)!r}"
    )


def test_main_returns_not_found_when_no_baseline_available(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """CLI should return the bootstrap exit code when no baseline is found."""
    monkeypatch.setenv(GITHUB_TOKEN_ENV_VAR, "token")
    monkeypatch.setattr(
        "benchmarks.fetch_main_benchmark_baseline.find_latest_artefact_download_url",
        lambda **_: None,
    )

    exit_code = main(main_cli_args(tmp_path))

    assert exit_code == MAIN_BASELINE_NOT_FOUND_EXIT_CODE, (
        f"a missing baseline must exit {MAIN_BASELINE_NOT_FOUND_EXIT_CODE} "
        f"so CI can bootstrap, got {exit_code}"
    )


def test_main_forwards_the_requested_run_status(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """An explicit status filter must reach the artefact query unchanged."""
    monkeypatch.setenv(GITHUB_TOKEN_ENV_VAR, "token")
    captured: list[ArtefactQuery] = []

    def _no_baseline(*, query: ArtefactQuery, token: str) -> None:
        """Record the artefact query while pretending no baseline exists."""
        captured.append(query)
        _ = token

    monkeypatch.setattr(
        "benchmarks.fetch_main_benchmark_baseline.find_latest_artefact_download_url",
        _no_baseline,
    )

    exit_code = main([*main_cli_args(tmp_path), "--run-status", "completed"])

    assert exit_code == MAIN_BASELINE_NOT_FOUND_EXIT_CODE, (
        "a completed-run query without an artefact must keep the bootstrap exit code"
    )
    assert captured, "the CLI must construct an artefact query before returning"
    assert captured[0].run_status == "completed", (
        "--run-status must reach ArtefactQuery unchanged; observed "
        f"{captured[0].run_status!r}"
    )


def test_main_downloads_and_extracts_latest_baseline(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """CLI should download the selected archive and extract it into output_dir."""
    monkeypatch.setenv(GITHUB_TOKEN_ENV_VAR, "token")
    monkeypatch.setattr(
        "benchmarks.fetch_main_benchmark_baseline.find_latest_artefact_download_url",
        lambda **_: "https://example.invalid/baseline.zip",
    )

    archive_buffer = io.BytesIO()
    with zipfile.ZipFile(archive_buffer, mode="w") as archive:
        archive.writestr("main-plan.json", '{"dry_run": true}')
        archive.writestr("main-throughput.json", '{"results": []}')

    monkeypatch.setattr(
        "benchmarks.fetch_main_benchmark_baseline._download_bytes",
        lambda **_: archive_buffer.getvalue(),
    )

    exit_code = main(main_cli_args(tmp_path))

    assert exit_code == 0, f"a successful download must exit 0, got {exit_code}"
    assert (tmp_path / "main-plan.json").read_text(encoding="utf-8") == (
        '{"dry_run": true}'
    ), "main-plan.json must be extracted verbatim from the downloaded archive"
    assert (tmp_path / "main-throughput.json").read_text(encoding="utf-8") == (
        '{"results": []}'
    ), "main-throughput.json must be extracted verbatim from the downloaded archive"


def test_main_rejects_a_member_over_the_default_expansion_limit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """The CLI rejects an over-limit declaration and publishes nothing."""
    archive_bytes = deflate_member_archive(
        name=b"oversized.json",
        compressed=b"",
        content_size=64 * 1024 * 1024 + 1,
        checksum=0,
    )
    _stub_baseline_download(monkeypatch, archive_bytes)

    with pytest.raises(ValueError, match="exceeding the limit of 67108864"):
        main(main_cli_args(tmp_path))

    assert published_names(tmp_path) == [], (
        "a rejected over-limit archive must not publish any output"
    )


def test_main_rejects_a_corrupt_member_without_publishing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """The CLI surfaces a bad member CRC and leaves no partial output."""
    payload = b'{"results": []}'
    compressor = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
    compressed = compressor.compress(payload) + compressor.flush()
    archive_bytes = deflate_member_archive(
        name=b"main-throughput.json",
        compressed=compressed,
        content_size=len(payload),
        checksum=0,
    )
    _stub_baseline_download(monkeypatch, archive_bytes)

    with pytest.raises(zipfile.BadZipFile, match="bad CRC"):
        main(main_cli_args(tmp_path))

    assert published_names(tmp_path) == [], (
        "a corrupt archive must not leave a staged or published file"
    )
