# Worker brief

The coordinator writes one brief per worker from the template below, then passes it as the worker's
assignment ([task-workers.md](task-workers.md)). Fill every field; write `none` where one is empty.

```text
Task: <id>, <name>. Outcome: <one sentence>.
Role: <persona of worker-personas.md, for example Coding worker or Verifier>.
Roots: worktree <path>; workspace <path>; read git only through origin/main and the worktree.
Write scope: <files the worker may edit>. Everything else is read-only.
Read first: <design sections and planning decisions by number, with file:line pointers>.
Failing-first tests: <test paths and names; run them against the unchanged code and keep the output>.
Rules: the complexity rule, the scope rule and the line width rule of worker-brief.md.
Do not: commit, push, stash, check out in another checkout, run research-project commands, edit the
design file unless it is a task output, delegate.
Checks: <changed-scope tests and the lint and type commands; full suite only on the last code task>.
Report: changed paths, actual exit codes, the complexity of every touched function, unresolved
issues.
```

## Rules to state in every brief

Complexity. The gate fails any touched function whose complexity is above 10 (ruff C901, isolated
config, `noqa` ignored). A function is touched when the change adds a line inside it or removes the
line after one, so a parent that only gained a call line fails too. Measure before editing:

```sh
uv run ruff check --isolated --select C901 --config 'lint.mccabe.max-complexity=10' --ignore-noqa <file>
```

A function already above 10 is not edited: add a new function and call it from a line in a function
that is at or below 10. At `origin/main`, `task_operation` is 30, `_build` 76,
`verification_order_warnings` 12 and `_measure_tests` 9. The worker reports the measured
complexity of each function it touched or added.

Scope. Run the tests for what changed, not only the worker's own: the tests that mirror or name a
changed module, the tests that import a changed module that is not a hub, and every delivery,
worktree, schema and document test that touches what changed. `git grep` each changed name and
string under `tests/`, then run each file with `uv run pytest -q --no-cov <file>`. The document
tests include `test_markdown_width.py`, `test_skill_docs.py` and the word budget in
`test_lifecycle_payloads.py`. Run lint and types as the repository demands. Run the full suite
only on the last code task; it also runs in CI.

Width. Markdown under `plugins/` wraps prose at 100 columns.
