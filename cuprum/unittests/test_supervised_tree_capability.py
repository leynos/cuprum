"""Check tree fixture capabilities before a worker can be created."""

from __future__ import annotations

import errno
import typing as typ
from unittest import mock

import pytest

from cuprum.unittests import _supervised_tree_source as source

if typ.TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize("ci", [False, True])
@pytest.mark.parametrize("code", [errno.ENOSYS, errno.EPERM])
def test_missing_kernel_capability_has_a_direct_diagnostic(ci: bool, code: int) -> None:
    """Local absence skips while CI cannot silently lose lifecycle coverage."""
    with (
        mock.patch.object(
            source.os, "pidfd_open", side_effect=OSError(code, "probe"), create=True
        ),
        mock.patch.object(source.signal, "pidfd_send_signal", create=True),
        pytest.raises(
            pytest.fail.Exception if ci else pytest.skip.Exception,
            match=f"pidfd.*errno={code}",
        ),
    ):
        source.require_tree_capability({"CI": "true"} if ci else {})


def test_available_capability_is_closed_after_signal_probe() -> None:
    """The preflight proves signalling through a handle and releases its handle."""
    with (
        mock.patch.object(
            source.os, "pidfd_open", return_value=42, create=True
        ) as opened,
        mock.patch.object(source.os, "close") as closed,
        mock.patch.object(source.signal, "pidfd_send_signal", create=True) as sent,
    ):
        source.require_tree_capability({})
    opened.assert_called_once_with(source.os.getpid())
    sent.assert_called_once_with(42, 0)
    closed.assert_called_once_with(42)


def test_signal_probe_failure_closes_the_handle() -> None:
    """A refused signalling operation must skip without leaking its handle."""
    with (
        mock.patch.object(source.os, "pidfd_open", return_value=42, create=True),
        mock.patch.object(source.os, "close") as closed,
        mock.patch.object(
            source.signal,
            "pidfd_send_signal",
            side_effect=PermissionError(errno.EPERM, "probe"),
            create=True,
        ),
        pytest.raises(pytest.skip.Exception, match="pidfd"),
    ):
        source.require_tree_capability({})
    closed.assert_called_once_with(42)


def test_tree_command_refuses_before_creating_a_command(tmp_path: Path) -> None:
    """The public fixture boundary must run preflight before starting work."""
    from cuprum.unittests import _supervised_descendants_support as support

    with (
        mock.patch.object(
            support,
            "require_tree_capability",
            side_effect=RuntimeError("capability refused"),
        ),
        mock.patch.object(support, "_PYTHON") as command,
        pytest.raises(RuntimeError, match="capability refused"),
    ):
        support.tree_command(tmp_path / "worker.pid", "sleep")
    command.assert_not_called()


def test_resource_exhaustion_remains_a_failure() -> None:
    """A broken test host must not turn resource exhaustion into missing coverage."""
    with (
        mock.patch.object(
            source.os,
            "pidfd_open",
            side_effect=OSError(errno.EMFILE, "probe"),
            create=True,
        ),
        mock.patch.object(source.signal, "pidfd_send_signal", create=True),
        pytest.raises(OSError, match="probe"),
    ):
        source.require_tree_capability({})


def test_missing_python_api_is_rejected_on_github_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An incomplete interpreter must fail the hosted acceptance run."""
    monkeypatch.delattr(source.os, "pidfd_open", raising=False)
    with pytest.raises(pytest.fail.Exception, match="Python lacks the pidfd APIs"):
        source.require_tree_capability({"GITHUB_ACTIONS": "true"})
