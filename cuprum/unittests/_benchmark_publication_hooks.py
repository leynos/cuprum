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


def real_install(
    request: publication._InstallRequest,
    source_fd: int,
    destination_fd: int,
) -> None:
    """Install one staged payload exactly as publication does."""
    rename_entry(
        request.payload_name,
        request.destination.name,
        source_fd=source_fd,
        destination_fd=destination_fd,
    )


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
    """Return a hook that installs *destination_name*, then fails the next one.

    The failure is raised on the first destination that is not
    *destination_name*, so *destination_name* is genuinely published and the
    transaction has something to roll back.

    Returns
    -------
    InstallHook
        A hook that publishes the named destination before failing.
    """

    def install(
        request: publication._InstallRequest,
        source_fd: int,
        destination_fd: int,
    ) -> None:
        """Install the named destination, then fail everything after it."""
        if request.destination.name != destination_name:
            msg = f"publication failed after {destination_name}"
            raise OSError(msg)
        real_install(request, source_fd, destination_fd)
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
        """Record the attempt, then defer to *hook*."""
        hook(request, source_fd, destination_fd)
        installed.append(request.destination.name)

    monkeypatch.setattr(publication.Publisher, "install", staticmethod(install))
    return installed
