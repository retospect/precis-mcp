"""Job-row SQL, isolated from the workers and domain policy that use it.

This package is the only home for job-row SQL, including the locking queries
used by claims and transitions and reads from every caller layer. Python
store reads by kind and generic SQL accepting jobs or other ref kinds remain
outside. Job-specific statements include reads and writes by row number without
a kind literal. Callers import the operation submodule and, for live and history
reads, the caller layer directly.

Statements retain the present refs/meta layout verbatim so a storage migration
can replace them here. Helpers use the caller's connection or cursor, open no
transactions and commit nothing; callers retain state decisions and transaction
boundaries. Values are typed keyword arguments; helpers build their own SQL
parameters so callers do not depend on placeholder order. Claim query builders
retain the assembler's prepared SQL pieces rather than moving its scheduling
policy here. Read helpers take named SQL fragments and parameter groups where
the caller assembles a variable eligibility or ranking expression.

``live`` reads live work, ``held`` reads a job already held by its caller,
and ``history`` reads finished runs for display or decisions. ``results`` marks
reads that currently use finished jobs as a result store: their docstrings
name the records or state keys that replace those reads after the migration.
Live and history reads are split into layer modules to keep each SQL surface
bounded; callers import their layer directly. Shared predicates stay beside
their complete statements, while policy fragments come from the callers.
"""
