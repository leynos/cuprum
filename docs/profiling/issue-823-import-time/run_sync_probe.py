"""Measure a documented one-shot ``run_sync`` workload from a fresh interpreter.

Times the whole workload the users' guide writes: import the run-path names,
build a catalogue and a command, and run it synchronously. Reports the import
and the whole workload separately, so the launch can be seen apart from the
import, plus the module count the workload reached.

Usage: ``run_sync_probe.py IMPORT_ROOT``. Prints one ``key=value`` line.
"""

import sys
import time

_ROOT = sys.argv[1]
sys.path.insert(0, _ROOT)

_STARTED_IMPORT = time.perf_counter()
from cuprum import (  # ruff: ignore[module-import-not-at-top-of-file] - the path insert must precede this import
    Program,
    ProgramCatalogue,
    sh,
)

_IMPORT_MS = (time.perf_counter() - _STARTED_IMPORT) * 1000.0
_STARTED_WORKLOAD = time.perf_counter()
_catalogue = ProgramCatalogue.from_programs(sys.executable, name="probe")
_python = sh.make(Program(sys.executable), catalogue=_catalogue)
_result = _python("-c", "pass").run_sync()
_WORKLOAD_MS = (time.perf_counter() - _STARTED_WORKLOAD) * 1000.0
# Counted after the run, so the field is the whole set the workload reached
# rather than only what the import block loaded.
_MODULES = sum(
    1 for name in sys.modules if name == "cuprum" or name.startswith("cuprum.")
)

print(
    f"import={_IMPORT_MS:.6f} workload={_WORKLOAD_MS:.6f} "
    f"modules={_MODULES} ok={_result.ok} interpreter={sys.version.split()[0]}"
)
