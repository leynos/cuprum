"""Observe, on the running host, the behaviours the users' guide states for Windows.

Every probe is independent and never fails the job: the point is to record what
actually happens, so each prints one RESULT line.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

from cuprum import (
    ExecutionContext,
    ProcessGroupPolicy,
    Program,
    ProgramCatalogue,
    ProjectSettings,
    RunOutputOptions,
    StdioTarget,
    TimeoutExpired,
    sh,
)
from cuprum.builders import safe_path

PY = Program(sys.executable)
CATALOGUE = ProgramCatalogue(
    projects=(ProjectSettings(name="probe", programs=(PY,), documentation_locations=(), noise_rules=()),)
)
python = sh.make(PY, catalogue=CATALOGUE)


def report(name: str, **fields: object) -> None:
    print("RESULT " + json.dumps({"probe": name, **fields}, default=repr), flush=True)


def outcome(call) -> dict[str, object]:
    try:
        value = call()
    except BaseException as exc:  # noqa: BLE001 - the probe records whatever happens
        return {"raised": type(exc).__name__, "message": str(exc)[:300]}
    return {"returned": repr(value)[:300]}


def probe_redirection() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        log = Path(tmp) / "out.log"
        cmd = python("-c", "print('to file')")
        res = outcome(lambda: cmd.run_sync(output=RunOutputOptions(capture=False, stdout=StdioTarget.path(log))))
        report("stdout=StdioTarget.path()", **res, file_text=log.read_text() if log.exists() else None)
        with (Path(tmp) / "fd.log").open("wb") as handle:
            res = outcome(lambda: cmd.run_sync(output=RunOutputOptions(capture=False, stdout=StdioTarget.fd(handle))))
        report("stdout=StdioTarget.fd()", **res, file_text=(Path(tmp) / "fd.log").read_text())
        res = outcome(lambda: cmd.run_sync(output=RunOutputOptions(stdout=StdioTarget.pipe())).stdout)
        report("stdout=StdioTarget.pipe()", **res)
        res = outcome(lambda: cmd.run_sync(output=RunOutputOptions(capture=False, stdout=StdioTarget.inherit())).exit_code)
        report("stdout=StdioTarget.inherit()", **res)


def probe_own_group() -> None:
    ctx = ExecutionContext(process_group=ProcessGroupPolicy.OWN_GROUP)
    report("OWN_GROUP run", **outcome(lambda: python("-c", "print('x')").run_sync(context=ctx).exit_code))


def probe_detached() -> None:
    report("launch_detached_sync", **outcome(lambda: python("-c", "pass").launch_detached_sync()))


def probe_timeout_exit_code() -> None:
    async def held() -> dict[str, object]:
        async with await python("-c", "import time; time.sleep(30)").start() as handle:
            try:
                await handle.wait(timeout=0.5)
            except TimeoutExpired:
                pass
            result = await handle.wait()
            return {"exit_code_after_wait_timeout": result.exit_code}

    async def terminated() -> dict[str, object]:
        async with await python("-c", "import time; time.sleep(30)").start() as handle:
            await asyncio.sleep(0.5)
            result = await handle.terminate()
            return {"exit_code_after_terminate": result.exit_code}

    report("handle wait(timeout) exit code", **outcome(lambda: asyncio.run(held())))
    report("handle terminate() exit code", **outcome(lambda: asyncio.run(terminated())))
    try:
        python("-c", "import time; time.sleep(30)").run_sync(timeout=0.5)
        report("run_sync(timeout)", returned="no expiry")
    except TimeoutExpired as exc:
        report("run_sync(timeout)", raised="TimeoutExpired", message=str(exc)[:200])


EARLY_CLOSE = """
import os, sys, time
sys.stdout.write("before close\\n"); sys.stdout.flush()
os.close(1)
time.sleep(3)
"""


def probe_early_close() -> None:
    async def run() -> dict[str, object]:
        started = time.monotonic()
        async with await python("-c", EARLY_CLOSE).start_bytes() as handle:
            chunks = [chunk.data async for chunk in handle.stdout]
            eof_at = time.monotonic() - started
            closure = handle.stdout.closure
            result = await handle.wait()
        return {
            "stdout": b"".join(chunks).decode(),
            "seconds_until_stdout_ended": round(eof_at, 2),
            "child_slept_s": 3,
            "closure": repr(closure),
            "exit_code": result.exit_code,
        }

    report("live child closes its own stdout (start_bytes)", **outcome(lambda: asyncio.run(run())))


def descendant_code(marker: Path) -> str:
    grandchild = f"import time, pathlib; time.sleep(4); pathlib.Path({str(marker)!r}).write_text('survived')"
    return (
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {grandchild!r}])\n"
        "print('child up', flush=True)\n"
        "time.sleep(30)\n"
    )


def probe_descendant_after_timeout() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        marker = Path(tmp) / "marker"

        async def run() -> dict[str, object]:
            started = time.monotonic()
            fields: dict[str, object] = {}
            async with await python("-c", descendant_code(marker)).start_bytes() as handle:
                try:
                    await handle.wait(timeout=1.0)
                    fields["wait"] = "returned"
                except TimeoutExpired:
                    fields["wait"] = "TimeoutExpired"
                fields["seconds_until_wait_ended"] = round(time.monotonic() - started, 2)
                result = await handle.wait()
                fields["exit_code"] = result.exit_code
                fields["stdout_closure"] = repr(handle.stdout.closure)
            fields["seconds_until_context_exit"] = round(time.monotonic() - started, 2)
            return fields

        res = outcome(lambda: asyncio.run(run()))
        time.sleep(6)
        report(
            "timed-out start_bytes run with a pipe-holding descendant",
            **res,
            descendant_survived_and_wrote_marker=marker.exists(),
        )


GUARD_TOOL = """
import sys
import cuprum

if sys.argv[1] == "guarded":
    cuprum.install_exit_status_guard()
print("report")
sys.stdin.readline()
sys.exit(3)
"""


def probe_exit_status_guard() -> None:
    for mode in ("unguarded", "guarded"):
        tool = subprocess.Popen(
            [sys.executable, "-c", GUARD_TOOL, mode],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        )
        assert tool.stdin is not None and tool.stdout is not None and tool.stderr is not None
        tool.stdout.close()
        tool.stdin.write(b"\n")
        tool.stdin.close()
        status = tool.wait(timeout=30)
        report(f"exit status through a closed stdout pipe ({mode})", exit_status=status,
               stderr=tool.stderr.read().decode(errors="replace")[-300:])


def probe_safe_path() -> None:
    report("safe_path('C:/file')", **outcome(lambda: safe_path("C:/file")))
    report("safe_path('/tmp/file')", **outcome(lambda: safe_path("/tmp/file")))


def main() -> None:
    report("host", platform=sys.platform, os_name=os.name, python=sys.version.split()[0])
    for probe in (
        probe_redirection,
        probe_own_group,
        probe_detached,
        probe_timeout_exit_code,
        probe_early_close,
        probe_descendant_after_timeout,
        probe_exit_status_guard,
        probe_safe_path,
    ):
        try:
            probe()
        except BaseException:  # noqa: BLE001 - keep going so every probe reports
            report(probe.__name__, probe_crashed=traceback.format_exc()[-600:])


if __name__ == "__main__":
    main()
