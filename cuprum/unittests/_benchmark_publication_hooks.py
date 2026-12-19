"""Publication seams shared by the benchmark artefact transaction tests.

The transaction is only reachable through the extractor, so a test that must
fail, interrupt, or race a step substitutes the step the extractor actually
calls. The single step that makes a member visible at its destination is
:meth:`benchmarks._archive_publication.Publisher.install`; a test hook receives
the install request and both directory descriptors and decides what happens.

A hook that fails must behave like a rename that failed, not like a rename that
never started: it records which destinations were really installed, so a test
can prove that the transaction rolled back exactly the ones that landed.
"""

from __future__ import annotations

import contextvars
import typing as typ

import benchmarks._archive_publication as publication
from benchmarks._archive_fs import rename_entry

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

    import pytest

#: The request one publication rename carries.
type InstallRequest = publication._InstallRequest
#: A substitute for the publication rename.
type InstallHook = cabc.Callable[[InstallRequest, int, int], None]

#: Sink receiving each destination name immediately after its rename succeeds.
_INSTALLED: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar(
    "benchmark_publication_installed",
    default=None,
)


def real_install(
    request: publication._InstallRequest,
    source_fd: int,
    destination_fd: int,
) -> None:
    """Install one staged payload exactly as publication does.

    Parameters
    ----------
    request : publication._InstallRequest
        Rename request carrying the staged payload and destination names.
    source_fd : int
        Borrowed descriptor for the staged-payload directory.
    destination_fd : int
        Borrowed descriptor for the destination-parent directory.
    """
    rename_entry(
        request.payload_name,
        request.destination.name,
        source_fd=source_fd,
        destination_fd=destination_fd,
    )
    installed = _INSTALLED.get()
    if installed is not None:
        installed.append(request.destination.name)


def fail_on(destination_name: str) -> InstallHook:
    """Return a hook that fails the publication of *destination_name*.

    Returns
    -------
    InstallHook
        A hook that raises for the named destination and installs the rest.
    """

    def install(
        request: publication._InstallRequest,
        source_fd: int,
        destination_fd: int,
    ) -> None:
        """Fail the named destination, then install the others."""
        if request.destination.name == destination_name:
            msg = f"publication failed for {destination_name}"
            raise OSError(msg)
        real_install(request, source_fd, destination_fd)

    return install


def publish_then_fail_after(
    destination_name: str,
    *,
    on_failure: cabc.Callable[[pth.Path], None] | None = None,
) -> InstallHook:
    """Return a hook that installs earlier requests, then fails later ones.

    Requests before *destination_name* install normally, so the transaction
    follows its real order until *destination_name* lands. Every request after
    that raises, leaving the earlier destinations published for rollback.

    Returns
    -------
    InstallHook
        A hook that publishes through the named destination before failing.
    """
    installed_named = False

    def install(
        request: publication._InstallRequest,
        source_fd: int,
        destination_fd: int,
    ) -> None:
        """Install through the named destination, then fail later requests."""
        nonlocal installed_named
        if installed_named:
            msg = f"publication failed after {destination_name}"
            raise OSError(msg)
        real_install(request, source_fd, destination_fd)
        if request.destination.name == destination_name:
            installed_named = True
            if on_failure is not None:
                on_failure(request.destination)

    return install


def patch_install(monkeypatch: pytest.MonkeyPatch, hook: InstallHook) -> list[str]:
    """Route every publication rename through *hook*.

    Parameters
    ----------
    monkeypatch : pytest.MonkeyPatch
        Fixture used to substitute the install step.
    hook : InstallHook
        Behaviour each install attempt should have.

    Returns
    -------
    list[str]
        A list that records each installed destination's basename, in order.
    """
    installed: list[str] = []

    def install(
        request: publication._InstallRequest,
        *,
        source_fd: int,
        destination_fd: int,
    ) -> None:
        """Run *hook* with *installed* receiving successful rename names."""
        token = _INSTALLED.set(installed)
        try:
            hook(request, source_fd, destination_fd)
        finally:
            _INSTALLED.reset(token)

    monkeypatch.setattr(publication.Publisher, "install", staticmethod(install))
    return installed
