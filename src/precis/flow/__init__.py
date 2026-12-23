"""Step chains on the job queue.

A template is an immutable tuple of steps. Each step is one ``job.run`` row:
it runs one model session, the runner checks the result against git, and the
row finishes and puts its successor in one transaction. Nothing ticks.

``template`` holds the step type and its import-time checks, ``rules`` the
pure rules of failure, escalation and bounds, ``engine`` the queue writes.
"""
