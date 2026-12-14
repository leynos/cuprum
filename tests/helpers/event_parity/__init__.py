"""Harness for the combinatorial event-parity suite (roadmap item 5.2.3).

The package holds one specification of what a line event must carry, and the
inputs — cell matrix, child workloads, runner, checks, and seeded faults — that
drive it. Everything here is test-only: nothing in it is imported by production
code.

The modules divide one way. ``matrix`` states which combinations exist.
``workload`` states what each child writes and what the literal payload must
therefore be. ``runner`` executes one cell and returns everything it observed.
``checks`` judges that record against the specification. ``faults`` installs a
deliberate defect so the checks can be shown to fail.

The harness must import only names present on every tree it is pointed at,
because the historical validation runs it against old source trees.
"""
