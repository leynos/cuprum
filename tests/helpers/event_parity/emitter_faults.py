"""The emitter-field fault installers.

Split from :mod:`tests.helpers.event_parity.faults` when that module passed the
repository's 400-line limit. Each fault here replaces one field of the
production emitter, so the line event differs from the generic emission in
exactly that field — which is what the per-field parity rules compare.

Mixed into the faults context manager, which supplies ``counter`` and
``_patch``.
"""

from __future__ import annotations

import dataclasses as dc

from tests.helpers.event_parity.faults_support import (
    EmitterFactory,
    EmitterTransform,
    FaultCounter,
    _emitter_factory,
    _emitter_module,
    _EmitterFault,
    _flip_capture,
)


class _EmitterFaults:
    """The emitter-field fault installers."""

    counter: FaultCounter

    def _patch(self, module: object, attribute: str, value: object) -> None:
        """Replace one module attribute; supplied by the context manager."""
        raise NotImplementedError

    def _install_emitter_field(self, field: str, value: object) -> None:
        """Replace one field of every composed emitter."""
        self._install_emitter_transform(
            lambda emitter: dc.replace(emitter, **{field: value})
        )

    def _install_cwd_cleared_when_env_absent(self) -> None:
        """Clear ``cwd`` only when ``env`` is also absent.

        This is the partial hoist the independent-metadata strategy exists to
        reach: a wholly-absent observation looks the same either way, so a
        fixture that only ever draws all-present or all-absent cannot see it.
        The transform reads the emitter's own fields, so it fires exactly on
        the combination the defect is about.
        """
        self._install_emitter_transform(
            lambda emitter: (
                dc.replace(emitter, cwd=None)
                if emitter.env is None and emitter.cwd is not None
                else emitter
            )
        )

    def _install_emitter_transform(self, transform: EmitterTransform) -> None:
        """Apply an arbitrary transform to every composed emitter."""
        module = _emitter_module()
        fault = _EmitterFault(self.counter, transform)
        fault.bind(_emitter_factory())
        self._patch(module, "_line_event_emitter", fault)

    def _install_emitter_factory(self, factory: EmitterFactory) -> None:
        """Install a factory that decides per call whether to break the emitter."""
        self._patch(_emitter_module(), "_line_event_emitter", factory)

    # Emitter-field faults ---------------------------------------------------

    def _install_cwd(self) -> None:
        """Replace every line event's ``cwd`` with ``None``."""
        self._install_emitter_field("cwd", None)

    def _install_env(self) -> None:
        """Replace every line event's ``env`` with ``None``."""
        self._install_emitter_field("env", None)

    def _install_program(self) -> None:
        """Replace every line event's ``program`` with a wrong programme."""
        self._install_emitter_field("program", "wrong-program")

    def _install_argv(self) -> None:
        """Replace every line event's ``argv`` with one missing the programme."""
        self._install_emitter_field("argv", ("wrong-program",))

    def _install_pid(self) -> None:
        """Replace every line event's ``pid`` with a pid no child had."""
        self._install_emitter_field("pid", -4242)

    def _install_exec_id(self) -> None:
        """Replace every line event's correlation token with a fresh one."""
        from cuprum.events import new_exec_id

        self._install_emitter_field("exec_id", new_exec_id())

    def _install_tags(self) -> None:
        """Invert the ``capture`` tag on every line event."""
        self._install_emitter_transform(_flip_capture)

    def _install_project(self) -> None:
        """Replace every line event's trusted project name."""
        self._install_emitter_field("project", "wrong-project")

    def _install_env_mode(self) -> None:
        """Clear every line event's environment-mode field."""
        self._install_emitter_field("env_mode", None)

    def _install_capture_mode(self) -> None:
        """Clear every line event's capture-mode field."""
        self._install_emitter_field("capture_mode", None)
