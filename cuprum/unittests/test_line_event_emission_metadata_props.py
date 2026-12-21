"""The hoisted-metadata strategy for the per-line emission property tests.

Split from :mod:`cuprum.unittests.test_line_event_emission_support_props` when
that module passed the repository's 400-line limit. The five fields roadmap
item 5.2.1 hoists out of the per-line callback live here, together with the
strategy that draws them, because they are one concern: what a generated
observation carries beyond its lines.

Each field is drawn independently. Drawing them all absent or all present
together would leave a *partial* hoist unreachable — one that clears ``cwd``
only when ``env`` is absent — and the property exists to catch exactly that
kind of slip.
"""

from __future__ import annotations

import dataclasses as dc
import types
import typing as typ
from pathlib import Path

from hypothesis import strategies as st

from cuprum.context.env_overlay import EnvMode
from cuprum.events import CaptureMode

if typ.TYPE_CHECKING:
    import collections.abc as cabc

# The populated metadata these properties carry. Distinct from the shared
# fixture's values so a test that accidentally reads the wrong observation
# cannot pass by coincidence.
_PROP_CWD = Path("/prop/workdir")
_PROP_ENV = types.MappingProxyType({"PARITY": "prop"})
_PROP_RESOLVED_PATH = "/prop/bin/program"


@dc.dataclass(frozen=True, slots=True)
class _Metadata:
    """The hoisted metadata a generated observation carries.

    These are the five fields roadmap item 5.2.1 hoists out of the per-line
    callback. Drawing them — rather than leaving them ``None`` — is what makes
    the oracle parity comparison able to see a field the emitter empties.

    Attributes
    ----------
    cwd:
        The observation's working directory, or ``None`` when absent.
    env:
        The observation's environment overlay, or ``None`` when absent.
    env_mode:
        The effective environment policy, or ``None`` for a hand-built event.
    resolved_path:
        The executable the run resolved to, or ``None`` when unbound.
    capture_mode:
        Whether captures are reported as text or bytes, or ``None``.

    """

    cwd: Path | None
    env: cabc.Mapping[str, object] | None
    env_mode: EnvMode | None
    resolved_path: str | None
    capture_mode: CaptureMode | None


_DEFAULT_METADATA = _Metadata(
    cwd=_PROP_CWD,
    env=_PROP_ENV,
    env_mode=EnvMode.REPLACE,
    resolved_path=_PROP_RESOLVED_PATH,
    capture_mode=CaptureMode.BYTES,
)


@st.composite
def _metadata(draw: st.DrawFn) -> _Metadata:
    """Draw one combination of the five hoisted fields.

    ``None`` is reachable for every field because a hand-built observation can
    carry it and the line event must then report ``None`` rather than a
    substitute. The mixed shapes are the ones a partial hoist would get wrong.

    Returns
    -------
    _Metadata
        One drawable combination of the five hoisted fields.
    """
    # Each field is drawn independently. Drawing them all present together
    # would make a partial hoist unreachable and the property unable to see it.
    return _Metadata(
        cwd=draw(
            st.one_of(
                st.none(),
                st.builds(
                    lambda name: Path(name).joinpath("wd"),
                    st.text(min_size=1, max_size=20),
                ),
            )
        ),
        env=draw(
            st.one_of(
                st.none(),
                st.builds(
                    types.MappingProxyType,
                    st.dictionaries(st.text(max_size=8), st.text(max_size=8)),
                ),
            )
        ),
        env_mode=draw(st.one_of(st.none(), st.sampled_from(list(EnvMode)))),
        resolved_path=draw(st.one_of(st.none(), st.text(max_size=20))),
        capture_mode=draw(st.one_of(st.none(), st.sampled_from(list(CaptureMode)))),
    )


__all__ = [
    "_DEFAULT_METADATA",
    "_PROP_CWD",
    "_PROP_ENV",
    "_PROP_RESOLVED_PATH",
    "_Metadata",
    "_metadata",
]
