"""cuprum package.

Provides a typed program catalogue system for managing curated, allowlisted
executables. The public names are re-exported here for convenience.

The names are resolved on first access rather than imported eagerly. A one-shot
caller — a command shim, or a script that runs a single quick command — pays
this import once per process, and importing the whole public surface made that
cost grow with every family the package gained. Each name is therefore resolved
through :func:`__getattr__` at the moment a caller asks for it, and cached in
the module globals so later lookups are ordinary attribute reads.

Example:
>>> from cuprum import DEFAULT_CATALOGUE, ECHO
>>> entry = DEFAULT_CATALOGUE.lookup(ECHO)
>>> entry.project_name
'core-ops'

"""

from __future__ import annotations

import importlib
import typing as typ

from cuprum._exports import HOME_BY_NAME, SUBMODULES

if typ.TYPE_CHECKING:
    # The runtime imports are deferred, so the names are re-declared here for
    # static checkers and IDEs. ``cuprum/unittests/test_public_api_lazy_exports``
    # asserts that this block, ``cuprum._exports``, and ``__all__`` agree.
    from cuprum._constants import PACKAGE_NAME
    from cuprum.capture_events import CaptureEvent, CaptureEventCategory
    from cuprum.capture_observation import CaptureHookRegistration, observe_capture
    from cuprum.catalogue import (
        CORE_OPS_PROJECT,
        DEFAULT_CATALOGUE,
        DEFAULT_PROJECTS,
        DOC_TOOL,
        DOCUMENTATION_PROJECT,
        ECHO,
        GIT,
        LS,
        RSYNC,
        TAR,
        ProgramCatalogue,
        ProgramEntry,
        ProjectSettings,
        UnknownProgramError,
    )
    from cuprum.concurrent import (
        ConcurrentConfig,
        ConcurrentResult,
        run_concurrent,
        run_concurrent_sync,
    )
    from cuprum.context import (
        AfterHook,
        AllowRegistration,
        BeforeHook,
        CuprumContext,
        EnvRegistration,
        ExecutableBindingRegistration,
        ForbiddenProgramError,
        HookRegistration,
        ScopeConfig,
        after,
        allow,
        before,
        bind_executable,
        current_context,
        env,
        get_context,
        merge_env_overlays,
        merge_executable_bindings,
        observe,
        resolve_env,
        scoped,
    )
    from cuprum.control_events import (
        ControlEvent,
        ControlHook,
        ControlOperation,
        ControlOutcome,
    )
    from cuprum.control_observation import ControlHookRegistration, observe_control
    from cuprum.echo_events import (
        BrokenPipePolicy,
        EchoErrorCategory,
        EchoEvent,
        EchoHook,
        EchoStream,
        RelayFallback,
    )
    from cuprum.echo_observation import EchoHookRegistration, observe_echo
    from cuprum.events import ExecEvent, ExecHook
    from cuprum.executable_binding import ExecutableResolutionError
    from cuprum.executable_paths import InvalidExecutableBindingError
    from cuprum.exit_status_guard import install_exit_status_guard
    from cuprum.line_stream_events import (
        LineStreamEvent,
        LineStreamHook,
        LineStreamPhase,
        LineStreamSink,
    )
    from cuprum.line_stream_observation import (
        LineStreamHookRegistration,
        observe_line_stream,
    )
    from cuprum.lines import LineEvent, LineHook, LineStreamName
    from cuprum.logging_hooks import LoggingHookRegistration, logging_hook
    from cuprum.program import Program
    from cuprum.pump_events import (
        PumpEvent,
        PumpHook,
        RustPumpDeclineReason,
        RustPumpHandoffOutcome,
    )
    from cuprum.pump_observation import PumpHookRegistration, observe_pump
    from cuprum.pump_span_events import PumpHopOutcome
    from cuprum.pump_span_observation import PumpHopSpanRegistration, observe_pump_span
    from cuprum.rust import is_rust_available
    from cuprum.sh import (
        ArgValue,
        BoundedCapture,
        BoundedDelivery,
        ByteChunk,
        ByteConsumer,
        BytesCommandResult,
        BytesPipelineResult,
        ByteStreamReader,
        CapturedResult,
        CapturedStream,
        CapturePolicy,
        CapturePolicyKind,
        CommandResult,
        ConsumerCancelledError,
        DetachedLaunch,
        ExecutionContext,
        FileBackedCapture,
        FullCapture,
        HeadBoundedCapture,
        IOOptions,
        LineStream,
        LiveStreamError,
        OutputStreams,
        Pipeline,
        PipelineResult,
        ProcessGroupPolicy,
        RunningBytesCommand,
        RunningCommand,
        RunningEventLoopError,
        RunOutputOptions,
        SafeCmd,
        SafeCmdBuilder,
        SignalAfterExitError,
        StdinInput,
        StdinSource,
        StdinSourceError,
        StdinStream,
        StdioTarget,
        StreamClaimedError,
        StreamClosure,
        StreamClosures,
        StreamOutput,
        TextDecoding,
        TimeoutExpired,
        UnsupportedSignalError,
        project_partial_outputs,
    )

    from . import builders as builders
    from . import sh as sh

__all__ = [
    "CORE_OPS_PROJECT",
    "DEFAULT_CATALOGUE",
    "DEFAULT_PROJECTS",
    "DOCUMENTATION_PROJECT",
    "DOC_TOOL",
    "ECHO",
    "GIT",
    "LS",
    "PACKAGE_NAME",
    "RSYNC",
    "TAR",
    "AfterHook",
    "AllowRegistration",
    "ArgValue",
    "BeforeHook",
    "BoundedCapture",
    "BoundedDelivery",
    "BrokenPipePolicy",
    "ByteChunk",
    "ByteConsumer",
    "ByteStreamReader",
    "BytesCommandResult",
    "BytesPipelineResult",
    "CaptureEvent",
    "CaptureEventCategory",
    "CaptureHookRegistration",
    "CapturePolicy",
    "CapturePolicyKind",
    "CapturedResult",
    "CapturedStream",
    "CommandResult",
    "ConcurrentConfig",
    "ConcurrentResult",
    "ConsumerCancelledError",
    "ControlEvent",
    "ControlHook",
    "ControlHookRegistration",
    "ControlOperation",
    "ControlOutcome",
    "CuprumContext",
    "DetachedLaunch",
    "EchoErrorCategory",
    "EchoEvent",
    "EchoHook",
    "EchoHookRegistration",
    "EchoStream",
    "EnvRegistration",
    "ExecEvent",
    "ExecHook",
    "ExecutableBindingRegistration",
    "ExecutableResolutionError",
    "ExecutionContext",
    "FileBackedCapture",
    "ForbiddenProgramError",
    "FullCapture",
    "HeadBoundedCapture",
    "HookRegistration",
    "IOOptions",
    "InvalidExecutableBindingError",
    "LineEvent",
    "LineHook",
    "LineStream",
    "LineStreamEvent",
    "LineStreamHook",
    "LineStreamHookRegistration",
    "LineStreamName",
    "LineStreamPhase",
    "LineStreamSink",
    "LiveStreamError",
    "LoggingHookRegistration",
    "OutputStreams",
    "Pipeline",
    "PipelineResult",
    "ProcessGroupPolicy",
    "Program",
    "ProgramCatalogue",
    "ProgramEntry",
    "ProjectSettings",
    "PumpEvent",
    "PumpHook",
    "PumpHookRegistration",
    "PumpHopOutcome",
    "PumpHopSpanRegistration",
    "RelayFallback",
    "RunOutputOptions",
    "RunningBytesCommand",
    "RunningCommand",
    "RunningEventLoopError",
    "RustPumpDeclineReason",
    "RustPumpHandoffOutcome",
    "SafeCmd",
    "SafeCmdBuilder",
    "ScopeConfig",
    "SignalAfterExitError",
    "StdinInput",
    "StdinSource",
    "StdinSourceError",
    "StdinStream",
    "StdioTarget",
    "StreamClaimedError",
    "StreamClosure",
    "StreamClosures",
    "StreamOutput",
    "TextDecoding",
    "TimeoutExpired",
    "UnknownProgramError",
    "UnsupportedSignalError",
    "after",
    "allow",
    "before",
    "bind_executable",
    "builders",
    "current_context",
    "env",
    "get_context",
    "install_exit_status_guard",
    "is_rust_available",
    "logging_hook",
    "merge_env_overlays",
    "merge_executable_bindings",
    "observe",
    "observe_capture",
    "observe_control",
    "observe_echo",
    "observe_line_stream",
    "observe_pump",
    "observe_pump_span",
    "project_partial_outputs",
    "resolve_env",
    "run_concurrent",
    "run_concurrent_sync",
    "scoped",
    "sh",
]


def __getattr__(name: str) -> object:
    """Resolve a published name on first use.

    A submodule is published by importing it. A re-export is published by
    importing its defining module and reading the attribute; the value is then
    cached in this module's globals so a later lookup is an ordinary attribute
    read. An unknown name raises :exc:`AttributeError`, which is what a module
    without ``__getattr__`` does and what ``hasattr`` and ``from cuprum import
    X`` expect of a name that is not exported.

    Parameters
    ----------
    name : str
        The attribute being resolved.

    Returns
    -------
    object
        The published object *name* refers to.

    Raises
    ------
    AttributeError
        If *name* is not a published name of this package.
    """
    submodule_name = SUBMODULES.get(name)
    if submodule_name is not None:
        value: object = importlib.import_module(submodule_name)
    else:
        module_name = HOME_BY_NAME.get(name)
        if module_name is None:
            msg = f"module {__name__!r} has no attribute {name!r}"
            raise AttributeError(msg)
        value = getattr(importlib.import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """List the package's public and imported names.

    Returns
    -------
    list[str]
        Every name currently bound here plus every name resolvable on demand,
        so ``dir(cuprum)`` and completion see the same surface an eager import
        would have given them.
    """
    return sorted(set(globals()) | set(HOME_BY_NAME) | set(SUBMODULES))
