"""Exercise missing stream backends under the shared subprocess supervisor."""

from __future__ import annotations

from cuprum import ScopeConfig, scoped
from cuprum._backend import set_rust_availability_for_testing
from tests.helpers.catalogue import build_python_catalogue_env


def _main() -> None:
    """Run an EOF-reading pipeline with no pipeline deadline."""
    environment = build_python_catalogue_env()
    python = environment.builder
    pipeline = python("-c", "import sys; sys.stdout.write('OK')") | python(
        "-c", "import sys; sys.stdout.write(sys.stdin.read())"
    )
    set_rust_availability_for_testing(is_available=False)
    with scoped(ScopeConfig(allowlist=frozenset([environment.program]))):
        try:
            result = pipeline.run_sync()
        except ImportError as error:
            if "CUPRUM_STREAM_BACKEND" not in str(error):
                raise
            print(type(error).__name__)
        else:
            print(result.stdout)


if __name__ == "__main__":
    _main()
