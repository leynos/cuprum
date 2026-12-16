"""Typed bindings from a logical program identity to an executable path.

A :class:`~cuprum.program.Program` names an executable for catalogue and policy
purposes, and the same value is handed to the operating system as ``argv[0]``.
Those two jobs usually coincide, but not always: a tool may live at a
version-pinned absolute path, inside a virtual environment, or be replaced by a
controlled stub during tests. This module carries the second job as its own
value so the first can stay a bounded logical label.

The path vocabulary this module builds on — :data:`ExecutablePath`,
:class:`~cuprum.executable_paths.PathBindingRejection`,
:func:`~cuprum.executable_paths.executable_path`, and
:func:`~cuprum.executable_paths.advisory_path_rejection` — lives in
:mod:`cuprum.executable_paths` and is re-exported here, so callers reach the
whole feature through one import.

Both modules are pure: neither reads or writes
:class:`~cuprum.context.CuprumContext`, and neither imports the context package
at runtime. That keeps the dependency direction acyclic, so the context package
and the execution layer can both depend on them.

Resolution and its limits
-------------------------

:func:`resolve_binding` turns a binding plus a working directory into the string
to execute. It is pure and total for every binding the constructors accept.

Checking a path and then executing it is not atomic. Between the advisory check
and the child's ``exec``, another process with write access to the directory can
replace, rename, or re-link the file, and the child will run whatever is there
at that moment. Cuprum cannot close that window from inside the process: it
would need an ``O_PATH`` descriptor plus ``fexecve``, which is not available
portably or from ``asyncio``. Operators who need the guarantee that the checked
path is the executed binary must supply it from the filesystem, by owning the
directory, restricting write permission to a trusted account, and deploying the
tree read-only.
"""

from __future__ import annotations

import collections.abc as cabc
import dataclasses as dc
import os
from pathlib import Path

from cuprum.executable_intent import (
    carries_host_separator,
    names_explicit_path,
)
from cuprum.executable_paths import (
    ExecutablePath,
    InvalidExecutableBindingError,
    PathBindingRejection,
    advisory_path_rejection,
    classify_executable_path,
    coerce_path_string,
    executable_path,
)
from cuprum.program import (  # ruff: ignore[typing-only-first-party-import] - public annotations must resolve at runtime,
    Program,
)

type ExecutableResolver = cabc.Callable[[], str]
"""A zero-argument callable producing the executable to run.

Evaluated once per execution, at spawn time. It exists for callers whose
executable is only knowable late: a virtual environment concretized during the
run, a toolchain selected from configuration, or a test double chosen by the
test's own fixtures. Its result is used verbatim, so a resolver that wants its
result anchored must return an absolute path itself.
"""


class ExecutableResolutionError(RuntimeError):
    """Raised when a bound program's resolver fails to produce an executable.

    A resolver is caller-supplied and typically consults state that may be
    absent — a virtual environment that was never created, a toolchain that is
    not installed. Each of those is a recognizable failure of the *binding*,
    so it is reported as one rather than escaping as whichever exception the
    resolver happened to raise: an escaping ``FileNotFoundError`` names a path
    the caller never configured, and gives no hint that a binding was
    involved. The original exception is chained as ``__cause__``.

    Parameters
    ----------
    program : Program
        The logical program whose resolver failed.
    cause : BaseException
        The exception the resolver raised.

    Attributes
    ----------
    program : Program
        The logical program whose resolver failed.
    cause : BaseException
        The exception the resolver raised.

    Examples
    --------
    >>> from cuprum.context import CuprumContext
    >>> def missing() -> str:
    ...     raise FileNotFoundError("no venv")
    >>> binding = executable_binding("echo", missing)
    >>> ctx = CuprumContext().with_executable_binding("echo", binding)
    >>> try:
    ...     ctx.resolve_executable("echo", cwd=None)
    ... except ExecutableResolutionError as err:
    ...     print(err)
    Program 'echo' cannot resolve its executable: FileNotFoundError
    """

    def __init__(self, program: Program, cause: BaseException) -> None:
        """Record the logical program and the resolver's own failure."""
        self.program = program
        self.cause = cause
        super().__init__(
            f"Program '{program}' cannot resolve its executable: {type(cause).__name__}"
        )


@dc.dataclass(frozen=True, slots=True)
class ExecutableBinding:
    """The executable a logical program should run.

    Exactly one of ``path`` and ``resolver`` must be set. A ``path`` binding is
    a fixed, already-validated string; a ``resolver`` binding is evaluated once
    per execution, so it can consult state that is only available at spawn
    time.

    Construct through :func:`executable_binding`, which applies validation and
    reports the logical program in its errors; constructing directly is
    supported for callers that already hold a validated :data:`ExecutablePath`
    or a trusted resolver.

    Parameters
    ----------
    path : ExecutablePath | None, optional
        The fixed executable path.
    resolver : ExecutableResolver | None, optional
        The callable producing the executable at spawn time.

    Raises
    ------
    ValueError
        Neither or both of ``path`` and ``resolver`` were supplied.
    """

    path: ExecutablePath | None = None
    resolver: ExecutableResolver | None = None

    def __post_init__(self) -> None:
        """Reject a binding that does not name exactly one source."""
        if (self.path is None) == (self.resolver is None):
            supplied = "neither" if self.path is None else "both"
            msg = (
                "ExecutableBinding requires exactly one of 'path' or 'resolver'; "
                f"got {supplied}"
            )
            raise ValueError(msg)

    @property
    def is_lazy(self) -> bool:
        """Whether the executable is computed at spawn time."""
        return self.resolver is not None


def _refuse_non_path_non_resolver(value: object) -> None:
    """Reject a value that is neither a path-like nor a callable resolver.

    Reading the *type* name rather than the value is deliberate: this is the
    branch that also rejects a genuine resolver that merely failed to be
    callable, and presenting it in a message would call the caller's own
    ``__repr__`` on a value this function has just refused to trust.

    Raises
    ------
    TypeError
        Always: the value is neither a string, a path-like object, nor a
        zero-argument callable.
    """
    msg = (
        "executable_binding expects a str, a path-like object, or a "
        f"zero-argument callable; got {type(value).__name__}"
    )
    raise TypeError(msg)


def executable_binding(
    program: Program,
    path_or_resolver: str | os.PathLike[str] | ExecutableResolver,
    *,
    allow_relative: bool = False,
) -> ExecutableBinding:
    """Bind a logical *program* to an executable path or resolver.

    A callable is stored as a resolver and used verbatim; a string or any
    other path-like value is validated through
    :func:`~cuprum.executable_paths.executable_path` and stored as a normalized
    path.

    Parameters
    ----------
    program : Program
        The logical identity the binding is for. It is used only for error
        reporting; the binding does not itself restrict which program may use
        it.
    path_or_resolver : str | os.PathLike[str] | ExecutableResolver
        The executable path, or a zero-argument callable returning one. A
        path is validated and stored as a ``str``; a callable is stored
        unchanged and evaluated at spawn time.
    allow_relative : bool, optional
        When True, a relative path is permitted. Ignored for a resolver, whose
        result Cuprum does not inspect. Defaults to False.

    Returns
    -------
    ExecutableBinding
        The binding.

    Raises
    ------
    InvalidExecutableBindingError
        A supplied path failed validation. The error names the program, quotes
        the path, and carries the classified reason.

    Examples
    --------
    >>> binding = executable_binding("tool", "/opt/tools/tool")
    >>> binding.path
    '/opt/tools/tool'
    >>> binding.is_lazy
    False
    """
    # Discriminate on ``os.PathLike`` rather than on ``Path`` so the union
    # matches what ``coerce_path_string`` accepts: a bare ``PurePosixPath`` is
    # a path to this function by the same right it is one to
    # ``executable_path``, and sending it to the resolver branch stored a
    # non-callable that only failed at spawn time, reported against a resolver
    # the caller never supplied.
    if not isinstance(path_or_resolver, (str, os.PathLike)):
        if not callable(path_or_resolver):
            _refuse_non_path_non_resolver(path_or_resolver)
        return ExecutableBinding(resolver=path_or_resolver)
    raw_value = coerce_path_string(path_or_resolver)
    rejection = classify_executable_path(raw_value, allow_relative=allow_relative)
    if rejection is not None:
        raise InvalidExecutableBindingError(program, raw_value, rejection)
    return ExecutableBinding(
        path=executable_path(raw_value, allow_relative=allow_relative)
    )


def _checked_resolver_result(result: object) -> str:
    """Return *result* when it is the string the resolver contract requires.

    A resolver is typed as returning ``str``, but nothing enforces that at run
    time, and the failure mode is silent rather than loud: ``None`` is the
    sentinel the execution layer reads as "unbound", so a resolver that
    returned it would send the child to the catalogued name instead of the
    executable the caller chose. That is precisely the substitution
    :mod:`cuprum.executable_binding` exists to make deliberate, so an
    accidental one must not be indistinguishable from a deliberate fallback.

    Parameters
    ----------
    result : object
        Whatever the resolver returned.

    Returns
    -------
    str
        The same string, unchanged.

    Raises
    ------
    TypeError
        The resolver returned something other than a ``str``.
    """
    if not isinstance(result, str):
        msg = f"ExecutableResolver must return str; got {type(result).__name__}"
        raise TypeError(msg)
    return result


def resolve_binding(binding: ExecutableBinding, *, cwd: str | None) -> str:
    """Evaluate *binding* into the executable string to run.

    A resolver is called once and its result is used verbatim. A static path is
    classified by the namespace it names:

    - An **absolute** path is returned unchanged; a working directory never
      displaces it.
    - An **explicit relative** path (one carrying a directory component) is
      anchored at ``cwd`` when supplied, and otherwise returned verbatim: its
      separator is what stops the operating system from treating it as a bare
      name, so the child resolves it against its inherited directory and never
      on ``PATH``. That is what keeps an explicit ``"./tool"`` from becoming a
      lookup for a different ``tool``.
    - A **bare name** (``"tool"``) is an intentional lookup: anchored at ``cwd``
      when supplied, and otherwise returned unchanged so the platform resolves
      it, including on ``PATH``.

    The one foreign spelling without a host separator — a Windows drive-letter
    path on a POSIX host — is anchored against the working directory instead of
    being passed through, so it fails closed rather than becoming a searchable
    bare name. Likewise a ``cwd`` of ``"."`` would compose an explicit path down
    to a bare name; the helper keeps the explicit spelling instead, so the
    invariant holds even off the execution path, which always supplies an
    absolute anchor.

    Parameters
    ----------
    binding : ExecutableBinding
        The binding to evaluate.
    cwd : str | None
        The working directory the execution will run in, or ``None``.

    Returns
    -------
    str
        The executable string.

    Examples
    --------
    >>> resolve_binding(
    ...     executable_binding("tool", "bin/tool", allow_relative=True),
    ...     cwd="/srv/project",
    ... )
    '/srv/project/bin/tool'
    >>> resolve_binding(
    ...     executable_binding("tool", "./tool", allow_relative=True),
    ...     cwd="/srv/project",
    ... )
    '/srv/project/tool'
    >>> resolve_binding(
    ...     executable_binding("tool", "./tool", allow_relative=True),
    ...     cwd=None,
    ... )
    './tool'
    """
    if binding.resolver is not None:
        return _checked_resolver_result(binding.resolver())
    stored = str(binding.path)
    resolved = Path(stored)
    if resolved.is_absolute():
        return str(resolved)
    if cwd is not None:
        return _anchor_at_cwd(stored, resolved, cwd)
    if names_explicit_path(stored):
        return _anchor_explicit_without_cwd(stored, resolved)
    return str(resolved)


def _anchor_at_cwd(stored: str, resolved: Path, cwd: str) -> str:
    """Compose an explicit path with *cwd*, never reducing it to a bare name.

    A ``"."``-like directory composes ``"./tool"`` to the bare ``"tool"``, which
    the platform would then search for on ``PATH``. The execution boundary
    always passes an absolute anchor, so this is only reachable through a direct
    call — but the invariant belongs to the helper too: an explicit path never
    resolves to a bare name.

    Returns
    -------
    str
        The composed path, or the stored spelling when composing would drop the
        explicit marker.
    """
    composed = str(Path(cwd) / resolved)
    if names_explicit_path(stored) and not carries_host_separator(composed):
        return stored
    return composed


def _anchor_explicit_without_cwd(stored: str, resolved: Path) -> str:
    """Resolve an explicit relative path with no directory, keeping it explicit.

    A spelling that already carries a separator is returned verbatim: the child
    resolves it against its inherited directory and never consults ``PATH``, and
    round-tripping it through ``Path`` would strip a leading ``./`` and turn it
    back into a bare name. A drive-letter spelling on a POSIX host carries no
    POSIX separator, so it is anchored against the working directory instead,
    which makes the lookup fail closed rather than finding an unrelated
    executable.

    Returns
    -------
    str
        The verbatim stored spelling, or an anchored path for a foreign
        separator-less drive spelling.
    """
    if carries_host_separator(stored):
        return stored
    return str(Path.cwd() / resolved)


__all__ = [
    "ExecutableBinding",
    "ExecutablePath",
    "ExecutableResolutionError",
    "ExecutableResolver",
    "InvalidExecutableBindingError",
    "PathBindingRejection",
    "advisory_path_rejection",
    "classify_executable_path",
    "executable_binding",
    "executable_path",
    "resolve_binding",
]
