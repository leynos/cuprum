"""Property tests for the session-evidence plugin's collection invariant.

The lane tests in `tests/test_ci_pytest_session_evidence_lanes.py` drive real
pytest sessions, which is the right way to prove the plugin behaves inside a
session. The invariant those sessions rest on is simpler and does not need a
subprocess: however many workers report, and whatever duplicates a collection
holds, the record must equal *one* worker's collection with its multiplicity
intact.

That is a property over an open-ended input space - any number of workers, any
node names, any duplication - so a fixed example cannot establish it. These
tests drive the hooks directly and let Hypothesis search the space. They are not
a replacement for the session tests: a hook-level test cannot show that xdist
really reports identical collections, which the record's correctness depends on
and which was verified separately against `load`, `loadscope` and `loadfile`.
"""

from __future__ import annotations

import collections
import typing as typ

from hypothesis import given
from hypothesis import strategies as st

from tests.helpers.pytest_session_evidence import SessionEvidence

if typ.TYPE_CHECKING:
    from _pytest.config import Config

#: Node IDs as pytest builds them: a path, `::`, a name, and optionally a
#: parametrization suffix. Duplicates are permitted because `--keep-duplicates`
#: produces them.
_NODE_IDS = st.lists(
    st.builds(
        lambda path, name: f"{path}::{name}",
        st.sampled_from(["a.py", "b.py", "pkg/c.py"]),
        st.sampled_from(["test_one", "test_two", "test_three[k=v]"]),
    ),
    min_size=0,
    max_size=12,
)


def _session() -> SessionEvidence:
    """Return a record built against the real pytest configuration object.

    ``SessionEvidence.__init__`` discards its argument, but the signature names
    a ``pytest.Config``, so use the real one rather than a stand-in: a double
    would only be asserting the type annotation is untrue.

    Returns
    -------
    SessionEvidence
        A record that no hook has observed, ready to be fed reports.
    """
    from _pytest.config import get_config

    config: Config = get_config()
    return SessionEvidence(config)


@given(collection=_NODE_IDS, workers=st.integers(min_value=1, max_value=6))
def test_any_number_of_workers_records_one_collection(
    collection: list[str], workers: int
) -> None:
    """Record exactly one worker's collection, whatever the worker count.

    Every worker reports the whole suite, so the record must equal that
    collection once - not once per worker - and must keep any duplicate the
    collection holds.
    """
    session = _session()
    for _ in range(workers):
        session.pytest_xdist_node_collection_finished(object(), list(collection))

    assert session.collected == tuple(sorted(collection)), (
        "the record must equal one worker's collection with multiplicity; "
        f"workers={workers}, collection={collection}, got={session.collected}"
    )
    assert collections.Counter(session.collected) == collections.Counter(collection), (
        "multiplicity must survive for every node; "
        f"collection={collection}, got={session.collected}"
    )


@given(collection=_NODE_IDS)
def test_a_duplicate_is_never_collapsed(collection: list[str]) -> None:
    """Keep every repeated node, so a real duplicate stays visible.

    A set-based record would collapse repeats and hide a duplicate selection the
    fidelity comparison exists to detect.
    """
    session = _session()
    session.pytest_xdist_node_collection_finished(object(), list(collection))

    counts = collections.Counter(collection)
    recorded = collections.Counter(session.collected)
    repeated = {node: n for node, n in counts.items() if n > 1}
    assert recorded == counts, (
        "the recorded multiset must equal the collection's; "
        f"repeated={repeated}, got={recorded}"
    )


@given(collection=_NODE_IDS)
def test_a_worker_collection_replaces_nothing_already_recorded(
    collection: list[str],
) -> None:
    """Ignore every worker report after the first.

    Taking the first report is what keeps the record free of per-worker
    duplication; a later report with a different collection must not be merged
    into it, because then the record would describe no single worker.
    """
    first = list(collection)
    second = list(collection[: len(collection) // 2])
    session = _session()
    session.pytest_xdist_node_collection_finished(object(), first)
    taken = session.collected
    session.pytest_xdist_node_collection_finished(object(), second)

    assert session.collected == taken, (
        "a second worker report must not change the recorded collection; "
        f"first={first}, second={second}, got={session.collected}"
    )
