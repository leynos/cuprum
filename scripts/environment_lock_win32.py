"""The Win32 structures and constants the Windows job adapter binds.

Keeping the ctypes layout in its own module leaves the job lifecycle free to
describe ownership and draining. Only the standard library is imported, so the
module is safe to load before the protected project environment exists.
"""

from __future__ import annotations

import ctypes
import typing as typ

#: Create the guarded child suspended so it cannot spawn before assignment.
CREATE_SUSPENDED = 0x00000004

#: Process access rights required by ``AssignProcessToJobObject``.
SET_QUOTA = 0x0100
TERMINATE = 0x0001
SYNCHRONIZE = 0x00100000

#: Thread access required by ``ResumeThread``.
THREAD_SUSPEND_RESUME = 0x0002

#: Snapshot every thread in the system; entries name their owning process.
TH32CS_SNAPTHREAD = 0x00000004

#: ``QueryInformationJobObject`` class returning active-process accounting.
JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION = 1

#: ``QueryInformationJobObject`` class listing the assigned process ids.
JOB_OBJECT_BASIC_PROCESS_ID_LIST = 3

#: ``SetInformationJobObject`` class carrying the extended limits.
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9

#: How many process ids one listing request can carry.
PROCESS_ID_CAPACITY = 64

#: Kill every remaining member when the job's last handle closes.
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

#: Access right that permits reading a process's image name.
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

#: Longest image path read for a drain diagnostic.
IMAGE_NAME_LIMIT = 1024

#: ``ResumeThread`` failure value.
RESUME_FAILED = 0xFFFFFFFF

#: A ``CreateToolhelp32Snapshot`` failure value.
INVALID_HANDLE = ctypes.c_void_p(-1).value


class ThreadEntry(ctypes.Structure):
    """One entry from a system thread snapshot (``THREADENTRY32``)."""

    _fields_ = [
        ("dwSize", ctypes.c_uint32),
        ("cntUsage", ctypes.c_uint32),
        ("th32ThreadID", ctypes.c_uint32),
        ("th32OwnerProcessID", ctypes.c_uint32),
        ("tpBasePri", ctypes.c_long),
        ("tpDeltaPri", ctypes.c_long),
        ("dwFlags", ctypes.c_uint32),
    ]


class BasicLimitInformation(ctypes.Structure):
    """The job's basic limit record (``JOBOBJECT_BASIC_LIMIT_INFORMATION``)."""

    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class ExtendedLimitInformation(ctypes.Structure):
    """The job's extended limit record (``JOBOBJECT_EXTENDED_LIMIT_INFORMATION``)."""

    _fields_ = [
        ("BasicLimitInformation", BasicLimitInformation),
        ("IoInfo", ctypes.c_uint64 * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class ProcessIdList(ctypes.Structure):
    """The job's assigned process ids (``JOBOBJECT_BASIC_PROCESS_ID_LIST``)."""

    _fields_ = [
        ("NumberOfAssignedProcesses", ctypes.c_uint32),
        ("NumberOfProcessIdsInList", ctypes.c_uint32),
        ("ProcessIdList", ctypes.c_size_t * PROCESS_ID_CAPACITY),
    ]


class JobAccounting(ctypes.Structure):
    """The job's accounting record (``JOBOBJECT_BASIC_ACCOUNTING_INFORMATION``)."""

    _fields_ = [
        ("TotalUserTime", ctypes.c_longlong),
        ("TotalKernelTime", ctypes.c_longlong),
        ("ThisPeriodTotalUserTime", ctypes.c_longlong),
        ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
        ("TotalPageFaultCount", ctypes.c_uint32),
        ("TotalProcesses", ctypes.c_uint32),
        ("ActiveProcesses", ctypes.c_uint32),
        ("TotalTerminatedProcesses", ctypes.c_uint32),
    ]


def _describe_process(calls: object, pid: int) -> str:
    """Return ``name(pid)``, or the bare pid when its image cannot be read."""
    api = typ.cast("typ.Any", calls)
    handle = api.OpenProcess(
        PROCESS_QUERY_LIMITED_INFORMATION,
        False,  # ruff: ignore[boolean-positional-value-in-call] - WIN32 flag.
        pid,
    )
    if not handle:
        return str(pid)
    try:
        buffer = ctypes.create_unicode_buffer(IMAGE_NAME_LIMIT)
        size = ctypes.c_uint32(IMAGE_NAME_LIMIT)
        named = api.QueryFullProcessImageNameW(
            handle,
            0,
            buffer,
            ctypes.byref(size),
        )
        # The buffer holds a Windows path; split on both separators so the
        # diagnostic names the image identically on every host.
        image = buffer.value.replace("\\", "/").rsplit("/", 1)[-1]
        return f"{image}({pid})" if named else str(pid)
    finally:
        api.CloseHandle(handle)


def describe_job_processes(api: object, job_handle: int) -> list[str]:
    """Return ``name(pid)`` for each member still assigned to the job.

    The drain diagnostic must say what is still alive, not only how many
    processes remain. A member whose image name cannot be read is reported by
    pid so an unknown process is still visible.

    Returns
    -------
    list of str
        One ``name(pid)`` entry per assigned process; an entry is the bare pid
        when its image name cannot be read, and the list is empty when the
        query fails or the job is empty.
    """
    calls = typ.cast("typ.Any", api)
    listing = ProcessIdList()
    queried = calls.QueryInformationJobObject(
        job_handle,
        JOB_OBJECT_BASIC_PROCESS_ID_LIST,
        ctypes.byref(listing),
        ctypes.sizeof(listing),
        None,
    )
    if not queried:
        return []
    count = min(listing.NumberOfProcessIdsInList, len(listing.ProcessIdList))
    return [
        _describe_process(calls, int(listing.ProcessIdList[index]))
        for index in range(count)
    ]
