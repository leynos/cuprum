"""A rescued scenario whose orphaned descendant keeps stdout open.

The scenario spawns an intermediary that spawns a grandchild inheriting the
captured stdout, then the intermediary exits. On Windows the grandchild is no
longer in the scenario's process tree, so the supervisor's tree kill cannot
reach it and the pipe stays open until the grandchild exits. This is the shape
that must not deadlock the supervisor's own exit.
"""

from __future__ import annotations

import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed argv, no shell
import sys
import time

_GRANDCHILD = "import time; time.sleep(15)"
_INTERMEDIARY = (
    "import subprocess, sys\n"
    f"subprocess.Popen([sys.executable, '-c', {_GRANDCHILD!r}],\n"
    "                 stdout=sys.stdout, stderr=sys.stderr)\n"
)


def main() -> int:
    """Spawn the orphan chain, then sleep until the supervisor kills us."""
    with subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv, no shell
        [sys.executable, "-c", _INTERMEDIARY],
        stdout=sys.stdout,
        stderr=sys.stderr,
    ):
        # The intermediary exits as soon as it has spawned the orphan; waiting
        # for it here keeps the resource owned without delaying the scenario.
        pass
    time.sleep(60)
    return 0


if __name__ == "__main__":
    sys.exit(main())
