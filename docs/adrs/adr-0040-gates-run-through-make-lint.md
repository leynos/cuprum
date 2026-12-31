# Architectural decision record (ADR) 0040: Run the gates in CI through `make lint`

## Status

Accepted, 2026-12-31. CI runs the df12 gates once, through `make lint`. Amends
[ADR-0022](adr-0022-adopt-nose-duplication-gate.md).

## Date

2026-12-31.

## Context and problem statement

The CI job ran the gates twice: once inside `make lint`, and again in a
shared-actions step that pinned its own version of df12-python-lints. The two
runs could disagree, and the second added time to every build.

## Decision outcome

CI runs `make lint` and no separate shared-actions gate step. The decisions to
run the gates, their scope and their exceptions are unchanged.

## Known risks and limitations

- A CI job that stops calling `make lint` also stops running the gates.
