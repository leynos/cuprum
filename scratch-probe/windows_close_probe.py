"""Observe when a live reader sees end-of-stream after a running child gives up its stdout."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time

from cuprum import Program, ProgramCatalogue, ProjectSettings, sh

PY = Program(sys.executable)
CATALOGUE = ProgramCatalogue(
    projects=(ProjectSettings(name="probe", programs=(PY,), documentation_locations=(), noise_rules=()),)
)
python = sh.make(PY, catalogue=CATALOGUE)
HOLD_S = 3

CLOSERS = {
    "os.close(1)": "os.close(1)",
    "os.dup2(devnull, 1)": "null = os.open(os.devnull, os.O_WRONLY); os.dup2(null, 1)",
    "sys.stdout.close()": "sys.stdout.close()",
    "os.dup2(devnull, 1) then close the spare": "null = os.open(os.devnull, os.O_WRONLY); os.dup2(null, 1); os.close(null)",
}


def child(closer: str) -> str:
    return (
        "import os, sys, time\n"
        "sys.stdout.buffer.write(b'out'); sys.stdout.buffer.flush()\n"
        f"{closer}\n"
        f"time.sleep({HOLD_S})\n"
    )


def report(name: str, **fields: object) -> None:
    print("RESULT " + json.dumps({"probe": name, **fields}, default=repr), flush=True)


async def cuprum_reader(code: str) -> dict[str, object]:
    started = time.monotonic()
    async with await python("-c", code).start_bytes() as handle:
        data = b"".join([chunk.data async for chunk in handle.stdout])
        ended = time.monotonic() - started
        closure = handle.stdout.closure
        child_still_running = handle.result is None
        await handle.wait()
    return {
        "data": data.decode(),
        "stdout_ended_after_s": round(ended, 2),
        "eof_before_child_exit": ended < HOLD_S - 0.5,
        "child_still_running_at_eof": child_still_running,
        "closure": repr(closure),
    }


async def asyncio_reader(code: str) -> dict[str, object]:
    started = time.monotonic()
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", code, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    assert process.stdout is not None
    data = await process.stdout.read()
    ended = time.monotonic() - started
    await process.wait()
    return {"data": data.decode(), "stdout_ended_after_s": round(ended, 2), "eof_before_child_exit": ended < HOLD_S - 0.5}


GUARD_TOOL = """
import sys
import cuprum

if sys.argv[1] == "guarded":
    cuprum.install_exit_status_guard()
print("report")
sys.stdin.readline()
sys.exit(3)
"""


def guard(mode: str) -> dict[str, object]:
    tool = subprocess.Popen(
        [sys.executable, "-c", GUARD_TOOL, mode],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)},
    )
    assert tool.stdin is not None and tool.stdout is not None and tool.stderr is not None
    tool.stdout.close()
    tool.stdin.write(b"\n")
    tool.stdin.close()
    status = tool.wait(timeout=30)
    return {"exit_status": status, "stderr": tool.stderr.read().decode(errors="replace")[-260:]}


def main() -> None:
    report("host", platform=sys.platform, python=sys.version.split()[0], loop=type(asyncio.new_event_loop()).__name__)
    for attempt in (1, 2):
        for label, closer in CLOSERS.items():
            for reader_name, reader in (("cuprum start_bytes", cuprum_reader), ("plain asyncio", asyncio_reader)):
                try:
                    fields = asyncio.run(reader(child(closer)))
                except BaseException as exc:  # noqa: BLE001 - record whatever happens
                    fields = {"raised": type(exc).__name__, "message": str(exc)[:200]}
                report(f"{reader_name}: child runs {label}", attempt=attempt, **fields)
        for mode in ("unguarded", "guarded"):
            report(f"exit-status guard ({mode})", attempt=attempt, **guard(mode))


if __name__ == "__main__":
    main()
