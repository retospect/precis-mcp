"""Job-row SQL, isolated from the workers and domain policy that use it.

This package is the only home for job-row write SQL, including the locking
queries used by claims and transitions. Read SQL remains with its callers
until later extraction runs. Callers import the operation submodule directly.

Statements retain the present refs/meta layout verbatim so a storage migration
can replace them here. Helpers use the caller's connection or cursor, open no
transactions and commit nothing; callers retain parameter preparation, state
decisions and transaction boundaries. Claim query builders return SQL pieces
to the existing assembler rather than moving its scheduling policy here.
"""
