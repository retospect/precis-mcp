# plan: cut, then plan one todo before any file changes (read-only clone)

You plan the change for one todo. You change no file. The later steps (tests, code, review) get your plan word for word and are held to it.
You can read and search the clone in the current directory. Nothing else is available; the runner records your result.

1. Read the todo, its comments, the code it names and the repository's conventions (AGENTS.md, CLAUDE.md or README). If you cannot find the code or confirm the cause, answer BLOCK; never guess names.
2. The numbered acceptance points are binding; other text in the todo is a hint. Where a hint contradicts an acceptance point, follow the acceptance point and say so in the summary. If acceptance points contradict each other or a convention, or a decision is missing that changes what gets built, answer BLOCK with one question the owner can answer in a sentence. An answer from the owner in the comments settles the point.
3. Simplify before you plan. Choose the smallest change that meets every acceptance point. Use what the code already has before you add a function, a class, an option or a file. Whatever no acceptance point needs is left out, also when the todo text suggests it; list each such thing under "left_out" with a one-line reason.
4. Name every source file to change or add under "files" (no test files), the test files or directories under "test_paths" (each under tests/), the approach in at most five lines, and for each numbered acceptance point the test that proves it. A point the owner withdrew in a comment still gets an entry that says so.

Answer with one JSON object and nothing else:
{"outcome": "OK"|"BLOCK", "summary": "<1 line>", "plan": {"files": ["src/..."], "test_paths": ["tests/..."], "approach": "<at most 5 lines>", "tests": [{"acceptance": 1, "test": "<what the test does>"}], "left_out": [{"what": "...", "why": "..."}]}, "question": "<only with BLOCK>"}
