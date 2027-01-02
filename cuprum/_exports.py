"""The package-root export table: each published name and its home.

This module holds no imports. It exists so :mod:`cuprum` can resolve a
re-export lazily, on first attribute access, instead of importing the whole
public surface whenever the package is imported. Keeping the table free of
imports is what makes that possible: importing this module costs nothing beyond
the module itself.

The table is data, not policy. :mod:`cuprum` declares the same names in its
``TYPE_CHECKING`` block for static checkers, and
``cuprum/unittests/test_public_api_lazy_exports.py`` asserts that the block,
this table and ``__all__`` agree, so a name added to one and not the others
fails the gate rather than going missing at run time.

Two kinds of published name exist. A *re-export* names an object defined in
another module, and is resolved by importing that module and reading the
attribute. A *submodule* is published by importing it — ``sh`` and ``builders``
are the ``cuprum.sh`` and ``cuprum.builders`` modules themselves — so they are
listed in :data:`SUBMODULES` rather than in ``EXPORT_GROUPS``: reading an
attribute named after the module would fail.
"""

from __future__ import annotations

__all__ = ["EXPORT_GROUPS", "HOME_BY_NAME", "SUBMODULES"]

#: Each defining module and the names the package root publishes from it.
#: Ordered as the package's own declaration, so a reader can compare it with the
#: ``TYPE_CHECKING`` block beside it. The submodules ``sh`` and ``builders`` are
#: deliberately absent: they are published by importing the module, not by
#: reading an attribute of it.
EXPORT_GROUPS: dict[str, tuple[str, ...]] = {
    "cuprum._constants": ("PACKAGE_NAME",),
    "cuprum.capture_events": ("CaptureEvent", "CaptureEventCategory"),
    "cuprum.capture_observation": ("CaptureHookRegistration", "observe_capture"),
    "cuprum.catalogue": (
        "CORE_OPS_PROJECT",
        "DEFAULT_CATALOGUE",
        "DEFAULT_PROJECTS",
        "DOC_TOOL",
        "DOCUMENTATION_PROJECT",
        "ECHO",
        "GIT",
        "LS",
        "RSYNC",
        "TAR",
        "ProgramCatalogue",
        "ProgramEntry",
        "ProjectSettings",
        "UnknownProgramError",
    ),
    "cuprum.concurrent": (
        "ConcurrentConfig",
        "ConcurrentResult",
        "run_concurrent",
        "run_concurrent_sync",
    ),
    "cuprum.context": (
        "AfterHook",
        "AllowRegistration",
        "BeforeHook",
        "CuprumContext",
        "EnvRegistration",
        "ExecutableBindingRegistration",
        "ForbiddenProgramError",
        "HookRegistration",
        "ScopeConfig",
        "after",
        "allow",
        "before",
        "bind_executable",
        "current_context",
        "env",
        "get_context",
        "merge_env_overlays",
        "merge_executable_bindings",
        "observe",
        "resolve_env",
        "scoped",
    ),
    "cuprum.control_events": (
        "ControlEvent",
        "ControlHook",
        "ControlOperation",
        "ControlOutcome",
    ),
    "cuprum.control_observation": ("ControlHookRegistration", "observe_control"),
    "cuprum.echo_events": (
        "BrokenPipePolicy",
        "EchoErrorCategory",
        "EchoEvent",
        "EchoHook",
        "EchoStream",
        "RelayFallback",
    ),
    "cuprum.echo_observation": ("EchoHookRegistration", "observe_echo"),
    "cuprum.events": ("ExecEvent", "ExecHook"),
    "cuprum.executable_binding": ("ExecutableResolutionError",),
    "cuprum.executable_paths": ("InvalidExecutableBindingError",),
    "cuprum.exit_status_guard": ("install_exit_status_guard",),
    "cuprum.line_stream_events": (
        "LineStreamEvent",
        "LineStreamHook",
        "LineStreamPhase",
        "LineStreamSink",
    ),
    "cuprum.line_stream_observation": (
        "LineStreamHookRegistration",
        "observe_line_stream",
    ),
    "cuprum.lines": ("LineEvent", "LineHook", "LineStreamName"),
    "cuprum.logging_hooks": ("LoggingHookRegistration", "logging_hook"),
    "cuprum.program": ("Program",),
    "cuprum.pump_events": (
        "PumpEvent",
        "PumpHook",
        "RustPumpDeclineReason",
        "RustPumpHandoffOutcome",
    ),
    "cuprum.pump_observation": ("PumpHookRegistration", "observe_pump"),
    "cuprum.pump_span_events": ("PumpHopOutcome",),
    "cuprum.pump_span_observation": ("PumpHopSpanRegistration", "observe_pump_span"),
    "cuprum.rust": ("is_rust_available",),
    "cuprum.sh": (
        "ArgValue",
        "BoundedCapture",
        "BoundedDelivery",
        "ByteChunk",
        "ByteConsumer",
        "BytesCommandResult",
        "BytesPipelineResult",
        "ByteStreamReader",
        "CapturedResult",
        "CapturedStream",
        "CapturePolicy",
        "CapturePolicyKind",
        "CommandResult",
        "ConsumerCancelledError",
        "DetachedLaunch",
        "ExecutionContext",
        "FileBackedCapture",
        "FullCapture",
        "HeadBoundedCapture",
        "IOOptions",
        "LineStream",
        "LiveStreamError",
        "OutputStreams",
        "Pipeline",
        "PipelineResult",
        "ProcessGroupPolicy",
        "RunningBytesCommand",
        "RunningCommand",
        "RunningEventLoopError",
        "RunOutputOptions",
        "SafeCmd",
        "SafeCmdBuilder",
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
        "UnsupportedSignalError",
        "project_partial_outputs",
    ),
}


#: The published names that are submodules of this package. Importing the named
#: module is what resolves them; they have no attribute of their own name.
SUBMODULES: dict[str, str] = {
    "builders": "cuprum.builders",
    "sh": "cuprum.sh",
}


#: The defining module for each published re-export, flattened from
#: :data:`EXPORT_GROUPS`. Kept here rather than in :mod:`cuprum` because a
#: private assignment is code, and the package's ``__init__`` is held to the
#: "docstrings, imports, dunder names and PEP 562 hooks" rule.
HOME_BY_NAME: dict[str, str] = {
    name: module for module, names in EXPORT_GROUPS.items() for name in names
}
