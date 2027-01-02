"""Resolve which cache family each save step in the estate publishes.

Every cache key in this repository renders from ``.github/actions/cache-keys``,
so five jobs can hold five save steps that all name ``SCCACHE_CACHE_KEY`` and
still write five disjoint archives: the rendered key carries the runner lane,
the interpreter, and the build shape, none of which appear in the ``env`` name.
The modern-stable compiler family also carries its exact Rust version.
Counting writers by ``env`` name therefore either forbids a legitimate split or
permits a genuine collision, depending on which way the manifest is written.

This module resolves the family a save step actually publishes, so
``tests/test_ci_cache_ownership.py`` can hold the real invariant: one writer per
family. Matrix legs are expanded, because one declared step in the interpreter
matrix is four writers of four families at run time, and a save condition that
names a matrix value is honoured, because the leg it excludes writes nothing.

Both of those readings — which legs exist, and whether a condition admits one —
come from `tests/helpers/ci_leg_matrix.py`. The selection contract asks the same
two questions of a step guard, and a second answer here would be a second thing
to keep in step with the workflow: the excluded leg is precisely the one the
typecheck-only matrix value names, so a reader that drifted would start
attributing a family to the leg that compiles nothing.
"""

from __future__ import annotations

import re
import typing as typ

from tests.helpers.ci_documents import require
from tests.helpers.ci_leg_matrix import admits, matrix_legs
from tests.helpers.ci_placement import placement
from tests.helpers.ci_workflows import (
    job_env,
    restore_steps,
    save_steps,
    step_inputs,
    steps,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from tests.helpers.workflow_types import Step

CACHE_KEYS_ACTION = "./.github/actions/cache-keys"

#: The ``cache-keys`` inputs each key family is scoped by, beyond the runner
#: lane that every family carries. The Cargo registry holds the resolved
#: dependency graph, which no interpreter or build shape changes. The tool
#: archive holds uv's interpreter-specific environments. Compiler output is
#: narrower still: even on the stable ABI, the pyo3 build script rebuilds for
#: each interpreter, so an object compiled under one CPython serves no other,
#: and an optimized or instrumented object serves no unoptimized build. The
#: modern-stable family additionally names its exact Rust version.
KEY_SCOPES: typ.Final[cabc.Mapping[str, tuple[str, ...]]] = {
    "REGISTRY_CACHE_KEY": (),
    "TOOL_CACHE_KEY": ("python-version",),
    "SCCACHE_CACHE_KEY": ("python-version", "compiler-shape"),
}

#: ``runner.environment`` renders from the runner label, and the two lanes read
#: different cache services, so an archive can never cross between them.
#:
#: A fork-fallback lane resolves to two labels and therefore to two lanes. The
#: lane an archive is *published* to is the owned one, because every save step
#: here is guarded on a push to ``refs/heads/main`` and a fork's pull request is
#: neither a push nor on that ref. That premise is not assumed: it is asserted
#: by ``test_saves_happen_only_on_trunk_and_only_after_a_miss``, and removing
#: the guard from a save fails it.
LANE_OF_LABEL: typ.Final[cabc.Mapping[str, str]] = {
    "ubicloud-standard-2": "self-hosted",
    "ubicloud-standard-4": "self-hosted",
    "ubuntu-latest": "github-hosted",
}

_MATRIX_REFERENCE = re.compile(r"matrix\.([a-z0-9-]+)", re.IGNORECASE)
_EXPRESSION = re.compile(r"^\s*\$\{\{(?P<body>.+)\}\}\s*$", re.DOTALL)


class CacheFamily(typ.NamedTuple):
    """One rendered cache family: what a single archive key identifies.

    Attributes
    ----------
    key_name:
        The ``env`` name the key renders from, such as ``SCCACHE_CACHE_KEY``.
    lane:
        ``self-hosted`` or ``github-hosted``, the value ``runner.environment``
        renders to. The two lanes read different cache services.
    scope:
        The ``cache-keys`` inputs this family is scoped by, in the order
        :data:`KEY_SCOPES` declares them. ``SCCACHE_CACHE_KEY`` families with
        ``modern-stable`` also include the resolved compiler version.
    """

    key_name: str
    lane: str
    scope: tuple[str, ...]

    def __str__(self) -> str:
        """Return the family as a single readable identifier."""
        return "-".join((self.key_name, self.lane, *self.scope))


class _ScopeContext(typ.NamedTuple):
    """The contract message and job identity a family scope is rendered under."""

    message: str
    job_identity: tuple[str, str]


def _family_scope(
    inputs: cabc.Mapping[str, object],
    key_name: str,
    leg: cabc.Mapping[str, object],
    context: _ScopeContext,
) -> tuple[str, ...]:
    """Return one key's family scope; the compiler key also names its version."""
    scope = tuple(
        _resolve(inputs[name], leg, context.message) for name in KEY_SCOPES[key_name]
    )
    if key_name != "SCCACHE_CACHE_KEY":
        return scope
    return scope + _compiler_version_scope(
        inputs, leg, context.message, job_identity=context.job_identity
    )


def _lane(workflow_name: str, job_name: str, leg: cabc.Mapping[str, object]) -> str:
    """Return the lane a leg publishes to; only a pinned leg keeps the owned arm."""
    label = placement(workflow_name, job_name).label_for(leg)
    require(
        condition=label is not None,
        message=(
            f"{workflow_name}:{job_name} has no single owned runner, so the "
            "lane its archives land in is undefined"
        ),
    )
    require(
        condition=label in LANE_OF_LABEL,
        message=f"{workflow_name}:{job_name} runs on unmapped label {label!r}",
    )
    return LANE_OF_LABEL[str(label)]


def _resolve(
    value: object,
    leg: cabc.Mapping[str, object],
    message: str,
    *,
    environment: cabc.Mapping[str, object] | None = None,
) -> str:
    """Render one ``cache-keys`` input against a matrix leg."""
    text = str(value)
    match = _EXPRESSION.match(text)
    if match is None:
        return text
    body = match.group("body").strip()
    if body.startswith("env.") and environment is not None:
        name = body.removeprefix("env.")
        require(
            condition=name in environment,
            message=f"{message}: job declares no environment value {name!r}",
        )
        return str(environment[name])

    reference = _MATRIX_REFERENCE.fullmatch(body)
    require(
        condition=reference is not None,
        message=f"{message}: cannot resolve {text!r}",
    )
    name = typ.cast("re.Match[str]", reference).group(1)
    require(
        condition=name in leg,
        message=f"{message}: matrix leg declares no {name!r}",
    )
    return str(leg[name])


def _renderer_inputs(workflow_name: str, job_name: str) -> dict[str, object]:
    """Return the inputs the job passes to the shared key renderer."""
    renderers = [
        step
        for step in steps(workflow_name, job_name)
        if step.get("uses") == CACHE_KEYS_ACTION
    ]
    require(
        condition=len(renderers) == 1,
        message=(
            f"{workflow_name}:{job_name} must render its keys through "
            f"{CACHE_KEYS_ACTION} exactly once"
        ),
    )
    return step_inputs(renderers[0], f"{workflow_name}:{job_name} renderer inputs")


def _key_name(step: Step, message: str) -> str:
    """Return the ``env`` name a save step's key expression renders from."""
    key = step_inputs(step, message).get("key")
    match = _EXPRESSION.match(str(key))
    require(
        condition=match is not None,
        message=f"{message}: key must be an expression, got {key!r}",
    )
    body = typ.cast("re.Match[str]", match).group("body").strip()
    require(
        condition=body.startswith("env."),
        message=f"{message}: key must render from env, got {key!r}",
    )
    return body.removeprefix("env.")


def _compiler_version_scope(
    inputs: cabc.Mapping[str, object],
    leg: cabc.Mapping[str, object],
    message: str,
    *,
    job_identity: tuple[str, str],
) -> tuple[str, ...]:
    """Resolve the compiler version only for the modern-stable cache family."""
    compiler_version = inputs.get("compiler-version")
    compiler_shape = _resolve(inputs.get("compiler-shape", ""), leg, message)
    if compiler_shape != "modern-stable":
        require(
            condition=not compiler_version,
            message=f"{message}: compiler-version only scopes modern-stable",
        )
        return ()

    require(
        condition=isinstance(compiler_version, str) and bool(compiler_version),
        message=(
            f"{message}: modern-stable compiler cache must declare "
            "its explicit compiler-version"
        ),
    )
    workflow_name, job_name = job_identity
    return (
        _resolve(
            compiler_version,
            leg,
            message,
            environment=job_env(workflow_name, job_name),
        ),
    )


def writer_families(workflow_name: str, job_name: str) -> set[CacheFamily]:
    """Resolve every cache family one job publishes.

    Parameters
    ----------
    workflow_name:
        Workflow file name, such as ``ci.yml``.
    job_name:
        Job key within that workflow.

    Returns
    -------
    set[CacheFamily]
        One entry per archive the job's save steps publish, with matrix legs
        expanded and legs excluded by a matrix-valued save condition omitted.

    Notes
    -----
    Fails the contract, through :func:`require`, when the job renders its keys
    other than exactly once through the shared renderer, when a save step names
    a key with no declared scope, when a scoping input is left to the action's
    default, or when the job publishes one family from more than one save step.
    """
    inputs = _renderer_inputs(workflow_name, job_name)
    # Held to the declaration even when no save step expands a leg.
    _lane(workflow_name, job_name, {})
    families: set[CacheFamily] = set()
    for step in save_steps(workflow_name, job_name):
        message = f"{workflow_name}:{job_name} save must declare inputs"
        key_name = _key_name(step, message)
        require(
            condition=key_name in KEY_SCOPES,
            message=f"{message}: {key_name} has no declared scope",
        )
        for leg in matrix_legs(workflow_name, job_name):
            # A condition naming `matrix.python-suite` excludes the leg that
            # compiles nothing, and that exclusion is what keeps the
            # typecheck-only leg from appearing to own a family another job
            # writes. Every other clause is a run-time value neither this
            # contract nor `admits` models; `admits` treats those as satisfied,
            # which would read the leg as writing and is the conservative
            # direction for a one-writer rule.
            if not admits(step.get("if"), leg):
                continue
            # Every scoping input must be named explicitly rather than left to
            # the action's default. A default is invisible at the call site,
            # and a family whose scope a reader cannot see in the job is one
            # they cannot check for a second writer.
            missing = [name for name in KEY_SCOPES[key_name] if name not in inputs]
            require(
                condition=not missing,
                message=f"{message}: must declare {missing}",
            )
            scope = _family_scope(
                inputs,
                key_name,
                leg,
                _ScopeContext(message, (workflow_name, job_name)),
            )
            family = CacheFamily(key_name, _lane(workflow_name, job_name, leg), scope)
            # Rejected here rather than deduplicated by the set. Two save steps
            # in one job that render the same family are the same collision the
            # caller's contract exists to catch, and a set would silently make
            # them one element and report the job as a sole writer.
            require(
                condition=family not in families,
                message=f"{message}: publishes {family} more than once",
            )
            families.add(family)
    return families


def reader_families(workflow_name: str, job_name: str) -> set[CacheFamily]:
    """Resolve every compiler-cache family a job restores from.

    Parameters
    ----------
    workflow_name:
        Workflow file name, such as ``ci.yml``.
    job_name:
        Job key within that workflow.

    Returns
    -------
    set[CacheFamily]
        One entry per compiler-cache family the job can restore, with matrix
        legs expanded and legs excluded by a matrix-valued guard omitted. The
        lane is the job's owned lane; a fork arm resolves to the hosted lane
        and is deliberately cold, so it has no writer to join to.

    Notes
    -----
    Fails the contract, through :func:`require`, when the job renders its keys
    other than exactly once through the shared renderer, when a restore names
    a key with no declared scope, or when a scoping input is left to the
    action's default. The writer path refuses a default for the same reason:
    a family whose scope the job does not spell cannot be checked for an
    owner by reading the job.
    """
    inputs = _renderer_inputs(workflow_name, job_name)
    families: set[CacheFamily] = set()
    for step in restore_steps(workflow_name, job_name):
        families |= _restored_families(workflow_name, job_name, inputs, step)
    return families


def _restored_families(
    workflow_name: str,
    job_name: str,
    inputs: cabc.Mapping[str, object],
    step: Step,
) -> set[CacheFamily]:
    """Return the compiler families one restore step can read from."""
    message = f"{workflow_name}:{job_name} restore must declare inputs"
    key_name = _key_name(step, message)
    # Check membership before the compiler-key filter: a typo such as
    # `env.SCCACHE_CACHE_KEYS` names no declared scope and must fail, not
    # silently yield no family and make the join contract pass vacuously.
    require(
        condition=key_name in KEY_SCOPES,
        message=f"{message}: {key_name} has no declared scope",
    )
    if key_name != "SCCACHE_CACHE_KEY":
        return set()
    missing = [name for name in KEY_SCOPES[key_name] if name not in inputs]
    require(
        condition=not missing,
        message=f"{message}: must declare {missing}",
    )
    return {
        _reader_family(workflow_name, job_name, inputs, leg)
        for leg in matrix_legs(workflow_name, job_name)
        if admits(step.get("if"), leg)
    }


def _reader_family(
    workflow_name: str,
    job_name: str,
    inputs: cabc.Mapping[str, object],
    leg: cabc.Mapping[str, object],
) -> CacheFamily:
    """Return the compiler family one matrix leg restores from."""
    message = f"{workflow_name}:{job_name} restore must declare inputs"
    scope = _family_scope(
        inputs,
        "SCCACHE_CACHE_KEY",
        leg,
        _ScopeContext(message, (workflow_name, job_name)),
    )
    return CacheFamily("SCCACHE_CACHE_KEY", _lane(workflow_name, job_name, leg), scope)
