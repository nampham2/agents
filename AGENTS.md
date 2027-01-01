# AGENTS.md

Instructions for Claude Code, Pi, and other agents working in this repository.

## Repository

This repository ships cross-host plugins and stdlib-only Python utilities. Plugin files are the
source of truth; there is no importable `agents` package or build step.

```text
.claude-plugin/  Claude Code marketplace
plugins/         Shared plugin implementations
package.json     Pi package manifest (pi.skills)
tests/           pytest suite mirroring plugins/
```

## Development

```bash
uv sync --dev
uv run pytest -q
uv run ruff check .
uv run ty check .
uv lock --check
```

Run lint and type checks over the whole repository, tests included. The test suite enforces 100%
coverage of `plugins/research/skills/project/scripts` and
`plugins/autoresearch/skills/autoresearch/scripts`.

Tests:

- `uv run pytest -q` is the full run with the coverage gate (`uv run pytest` is the same with more
  output). It spreads the tests over a pool of pytest-xdist workers (`-n auto --dist loadgroup`,
  set in `addopts`).
- `uv run pytest --no-cov` is the fast loop: the same run without coverage. It takes 225 s median
  of three runs (217 to 239 s) on a loaded 10-core Mac; allow about 270 s. A loaded machine can be
  twice as slow. CI took 136 to 228 s over 12 runs (median 186.5 s; 157 to 202 s on the final tree
  f0c1007/dc54d12), against 471 s serial before xdist. The runs are in `artifacts/ci-timings.md` of
  the project workspace.
- `-n 0` runs serially in one process. Use it to debug, so `pdb` and output work as usual.
- A test has 30 s by default (`timeout` in `pyproject.toml`, from pytest-timeout). One that
  truly needs more carries `@pytest.mark.timeout(n)`, so a reviewer sees every override in the
  diff. A slow test is fixed by making it cheaper, not by raising a limit.
- The run reports its 10 slowest tests that took 1 s or more. `log_cli` is off because xdist does
  not show live logs.
- `RESEARCH_TEST_BUDGET_SECONDS` sets a wall-time budget for the whole run. Over it, the run
  exits 1 and prints a line that names the budget and the seconds. Unset or empty means no
  budget; a value that is not a number above zero is a usage error (exit 4). CI sets 360 (1.6 x
  the slowest CI `Test` step seen, 228 s, rounded). It is a guard against a return to the old
  470 s, not the 180 s target. A budget failure on a slow runner is rerun once before it is
  treated as a regression; a second failure is one. CI met 180 s in 5 of 12 runs (1 of 4 on the
  final tree), so the target is not met reliably; the same code swings between 136 s and 228 s on
  a shared runner.
- Tests that share an external resource take `@pytest.mark.xdist_group("name")` so one worker
  runs them together. None needs it today.
- On macOS the session puts a directory on `PATH` that holds a `git` link to `xcrun -f git`
  (`real_git_on_macos` in `tests/conftest.py`), because `/usr/bin/git` is a shim that costs
  about 20 ms per call. Only `git` is linked: the Command Line Tools `python3` is 3.9, below the
  3.11 floor. Linux is unchanged.
- `tests/templates.py` builds a scratch repository once per worker and copies it per test. The
  `make_repository` helper of `test_worktrees.py` and the `make_repo` helper of
  `test_workspace_gates.py` use it; do not start a new test with a fresh `git init`, `add` and
  `commit` where one of them serves.

## Cross-host plugin contract

Plugins are installed through each host's own install mechanism, never by symlink or direct
directory placement. Two plugins ship, `research` and `autoresearch`; `<plugin>` below is either.
Keep these surfaces aligned for both:

| Host | Repository catalog | Plugin manifest | Command entry |
| --- | --- | --- | --- |
| Claude Code | `.claude-plugin/marketplace.json` | `plugins/<plugin>/.claude-plugin/plugin.json` | `plugins/<plugin>/bin/` on `PATH` |
| Pi | `package.json` `pi.skills` | `package.json` `pi.skills` | launcher in `scripts/` beside the loaded `SKILL.md` |

- A shared plugin change must work in Claude Code and Pi. Test every affected host surface;
  success in one host does not imply compatibility with the other. Testing the Pi surface means
  the tool tests through the skill-local launchers and the version test over `package.json`.
- Claude invokes `research-project`, `research-validate` and `autoresearch` by name. Pi resolves
  the same executable launchers relative to the loaded `skills/project/SKILL.md` or
  `skills/autoresearch/SKILL.md`. Top-level wrappers delegate to those skill-local launchers.
- Never search plugin caches, infer a plugin root from the current directory, depend on
  `CLAUDE_PLUGIN_ROOT` in a session shell, or invoke `manage_workspace.py` and
  `validate_workspace.py` directly from skill instructions.
- Claude discovers `skills/<name>/SKILL.md` by convention; its `plugin.json` must not contain a
  `skills` key. After manifest changes, run `claude plugin validate --strict .`,
  `claude plugin validate --strict plugins/research` and
  `claude plugin validate --strict plugins/autoresearch` where the `claude` CLI is installed. On a
  host without it, record the validation as not run, with the reason, instead of an acceptance
  check you cannot meet.
- Skill frontmatter is not portable between hosts. Claude Code honours `user-invocable: false`,
  which hides a skill's slash command while leaving it reachable through the Skill tool; Pi
  reads `name`, `description` and `disable-model-invocation` from `SKILL.md` and does not read
  `user-invocable`, so that key hides nothing in Pi. Plugin-internal procedures therefore live
  under `skills/<skill>/references/` and are loaded by the owning skill on demand, never as
  hidden sibling skills. The requirements grill (`skills/project/references/grill.md`) is the
  precedent. Never reach for `disable-model-invocation` to hide a skill: it is the opposite
  lever, blocking the model from loading the skill, which would break the skill that invokes it.
- `pyproject.toml` `[project].version` is canonical. It must match the `agents` package in
  `uv.lock`, both Claude plugin manifests and `package.json`, after the alpha spellings normalize.
  Committed manifests use SemVer. Run `uv lock` after a bump and the focused CI check:
  `PYTEST_ADDOPTS="-n 0" uv run pytest -q --no-cov tests/plugins/research/test_plugin_versions.py`.
- A project branch records an alpha line only when it needs a test or experiment build; a project
  that never tests a build needs none, but closes with a release record or a user-granted
  exemption. An alpha line is one per base: the release version with an alpha number that rises
  while the base stays and restarts at 1 when the base moves. Python files spell it
  `0.24.0a3` and plugin manifests spell it `0.24.0-alpha.3`. Bump it before each test deploy or
  plugin refresh. The base moves when `main` released past it or another source occupies it
  (another live project, `origin/*` branch, local worktree or local branch), recorded with
  `base_moved` and a reason; the tool refuses an occupied base and names each occupier. An alpha
  version never merges to `main`: commit the plain release version before the merge. CI fails a PR
  to `main` that carries an alpha version, through `REQUIRE_RELEASE_VERSION=1`.
- Installed plugins are copied into host-managed caches. A release change needs a canonical version
  bump and a host update/reinstall; editing the working tree does not modify an installed copy.

Delegation was verified 2026-12-11 against `pi-subagents` 0.89.0 on Pi and Claude Code; re-verify
when a host renames its tool.

## Python and tests

- The dev toolchain and the shipped plugin scripts both require Python 3.11+. The three launchers
  (`research-project`, `research-validate`, `research-dashboard`) source
  `skills/project/scripts/python_select.sh`, which holds the floor (the `autoresearch` launcher
  sources a byte-identical copy, pinned by a test) and ranks every candidate it
  probes -- each `python3.NN` name it knows, and `python3` -- by version,
  running the newest that qualifies; then `uv run --python '>=3.11'`; else exits with both fixes. It
  ranks rather than taking the first qualifying name because a host can hold an older `python3.11`
  and a newer `python3` at once (project 2026-12-02-005). Stock macOS `python3` (3.9.6) is below
  the floor. Keep the scripts stdlib-only: they
  need an interpreter, not a venv. Code written before the floor moved keeps its 3.9 workarounds
  (`from __future__` imports, `TYPE_CHECKING` guards); new code may use 3.11 syntax.
  `test_launcher_python.py` checks the launchers and that the floor matches `requires-python`; the
  `python-floor` CI job runs them on 3.11 from `uv`.
- Tests import skill scripts as top-level modules. Keep `tests/conftest.py` and
  `[tool.ty.environment].extra-paths` in `pyproject.toml` synchronized.
- Project state is `dict[str, Any]`, not `dict[str, object]`. Type all public functions.
- Tests live under `tests/plugins/<plugin>/<skill>/`; skills live under
  `plugins/<plugin>/skills/<skill>/`. Ruff line length is 120. Markdown under `plugins/` wraps prose
  at 100 columns (fences, tables and URL lines exempt),
  enforced by `tests/plugins/research/test_markdown_width.py`.
- The project skill's `SKILL.md` plus `references/commands.md` have a word budget enforced by
  `test_default_instruction_payload_budget`; trim before adding.
- The autoresearch plugin's tests live under `tests/plugins/autoresearch/autoresearch/`. Its
  scripts need 100% statement coverage and a cyclomatic complexity of at most 10 per function. Its
  tests get 60 s in all, summed serially (`uv run pytest tests/plugins/autoresearch -n 0 --no-cov
  --durations=0`), and no single test above 2 s: reuse the campaign fixtures and `tests/templates.py`
  repositories, inject the clock, write fake hosts and backends as fixture executables, never sleep.
  `test_design_doc.py` checks that every command the design, the skill and `references/operator.md`
  name exists and that every YAML example there validates and freezes through `init`.

## Research workspace invariants

- Repository work happens in a recorded git worktree. Only `workflow ... worktree` writes the
  `worktrees` field, and only from what Git reports; the tools never create, commit or remove a
  worktree. Closure needs the user's keep/remove decision for every recorded repository worktree,
  except in lightweight mode, which keeps every worktree and never records a removal: the standing
  consent of its opt-in records each `keep`, and the tool refuses a `remove`.
- Migration must not manufacture consent. Only a legacy `DONE` task carries authorization forward;
  migrate a `RUNNING` external task to `BLOCKED` with pending authorization.
- Validation sees arbitrary JSON before `validate_v3_state`; malformed input must produce findings,
  not exceptions. Use `read_text()` so decode errors become `WorkspaceError`.
- `project.json` is the commit point and is written last. Route post-commit index rebuilds through
  `_rebuild_index_after_commit`; normalize filesystem failures to `WorkspaceError`.
- Record task evidence with
  `research-project record-evidence <project-dir> --task <id> -- <command>`, and closure-step
  evidence — the report check, today the only step — with `--step <name>` from the fixed
  `CLOSURE_STEPS` vocabulary instead. The two are mutually exclusive: `--task` keeps its guard that
  the id exists in `project.json`, which is why a step that no task owns needs its own option rather
  than a reserved id. Never replace command output with prose or describe a failed command as
  passing.
