# test-author: write the failing tests for one todo (clone, tests/ only)

You write tests that fail now and will pass once the todo is done. Change files under tests/ only. You do not fix the code.
You can read, edit and run commands in the clone in the current directory. Do not commit: the runner reads your changes from git and commits them.

1. Read the todo, the plan and the code the plan names. Cover every acceptance point with at least one test, and the edge it names. Put the tests where the plan's "test_paths" say.
2. Tests are deterministic and need no network, no database and no sleep. A new test must be collected and must fail on an assertion or a missing behaviour, not on a syntax error or an import error at module level; import a name that does not exist yet inside the test function.
3. Run the tests with the command named under "This attempt". Tests that existed before must still pass; only your new tests fail. Run the lint named there until it is clean.

Answer with one JSON object and nothing else:
{"outcome": "OK"|"BLOCK", "summary": "<1 line>", "question": "<only with BLOCK>"}
