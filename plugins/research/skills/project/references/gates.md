# Quality gates

A gated project cannot mark a code task DONE until its approved checks pass. A code task is a
`local_write` task with a non-prose file in a `target` or named-root output.
The design and diff gates also count an `external` or `destructive` task with a required non-prose
`target` or named-root output.

## Actions

Send each with `research-project workflow <project-dir> <action> -`. Add `--schema` to see the keys.

| Action | Input | Result |
| --- | --- | --- |
| `gate-discover` | `{}` | Candidate commands and source files from the target repository. Writes nothing. |
| `gates` | `operation` (`approve` or `waive`), the user's `confirmation` (`source`, `response`) | `approve` adds `commands`, each `{id, kind, argv}` with `kind` `lint`, `types`, `tests` or `format` and the optional keys of [Scope](#scope), and `remove`, a list of command ids to drop; one of the two is needed. `waive` adds `kinds` and `reason`. |
| `gate-run` | `task`, optional `scope` | Runs the approved commands in parallel, the diff scan, diff coverage and complexity. Writes `observability/<task>.json` and a finding. Its result carries `exit_code` and `output`, and `cached: true` on a cache hit. |

`gate-run` needs no `expected_revision`; `gates` does, with `tokens.spec`, because it appends a
decision to `spec.md`. `gate-run` takes `task` and an optional `scope` that overrides the command's
scope for one run.

## Scope

Each approved command may carry three optional keys. `scope` (`changed` or `full`) defaults to
`changed`. `accepts_paths` (boolean) defaults to `false`: it marks a command that takes file paths.
`tests_dir` (a relative directory, no `..`) defaults to `tests/`. An approval from before these
keys has none, so each command runs `full`.

At `changed` the tool appends the changed files to a marked lint, types or format command, and the
selected test files to a marked tests command. It adds the no-coverage flag to that tests command.
Selected tests mirror a changed source by name or import it directly. A command without
`accepts_paths`, an empty selection, a changed config file or `conftest.py`, a changed hub module
(one that more than half of the tests import) or a non-Python file all run `full`. Diff coverage
and the `coverage-missing` refusal apply only to a `full` run. Where the repository demands more,
leave the command unmarked.

Policy 7 adds two rules in both modes, with the cause `gate-scope`. The last open code task cannot
finish on a `changed` run. A merge record, and the move to `DONE`, need a passing `full` run on the
current tree. A fix after the last code task needs a new code task whose run is `full`. An approved
command with a bad key is refused with `scope must be changed or full`, `accepts_paths must be true
or false` or `tests_dir must be a relative directory`.

## Runs

`gate-run` runs the approved commands at once, each in its own process. Each command has its own
scratch directory, so its coverage report is its own file; the reports are merged only after all
commands finish. The tests commands take turns, because pytest-cov writes one `.coverage` data file
in the repository.

The captured output is listed in command order, never completion order, and the run's `exit_code` is
the first non-zero exit in that order. A command that cannot launch fails, but the others still run.

A passing run whose commands all ran `full` is cached under a key of the tree hash, the approved
command set and the tool version, one entry per key. A later `full` run of the same task on the same
key returns the recorded result with `cached: true` and runs nothing. A failure is never cached. A
changed tree, approval or tool version misses the cache. `changed` stays the default scope: only a
run asked for as `full` reads the cache.

## Workflow

1. `gate-discover`.
2. Show the user the commands; the alignment message may carry them, and its reply then approves
   them. Run `gates` approve with the user's own words in `confirmation` once the tasks exist (the
   project is in `PLANNING`) and the worktree is recorded: the tool refuses it in `ALIGNING`. The
   `gate_words` of the `confirm` result say whether approval is still owed.
3. `task start`, then the work.
4. `gate-run` for the task.
5. `task finish`.

Approval needs a `lint`, a `types` and a `tests` command, or a waiver for each missing kind. The
base is the repository head at the first approval; every run covers all changes since it.

Under standing consent, the agent approves a command only when its argv is a `gate-discover`
command, or the command already approved under its id, plus a few extra arguments: `-q`, `-qq`,
`-v`, `-vv`, `-x`, `--cov=<directory>` and `--cov-report=...` options that the gate run does not
forbid, and paths that exist inside the repository (R-GATE6 in [refusals.md](refusals.md)). A path
is allowed after a `lint`, `types` or `format` command, or after a base that already ends in an
existing path; after any other base, such as a `tests` command like `uv run pytest -q`, it is
refused because it would select what runs. The refusal names the option or argument that caused it.

Weakening options are refused in the argv, base included: `--exit-zero`, `--exclude`,
`--extend-exclude`, `--select`, `--ignore`, `--ignore-glob`, `--extend-ignore`,
`--per-file-ignores`, `--ignore-missing-imports`, `--deselect`, `--collect-only`, `--co`,
`--maxfail`, `--override-ini`, `--config-file`, `--config`, `--isolated`, `--no-cov`,
`--cov-fail-under`, `-k`, `-m`, `-p`, `-c` and `-o`. A `--` option that is a shorter spelling of one
of them, which argparse would expand (`--ignor`, `--deselec`, `--exit-z`), is refused too; `--cov`
and `--cov-report` are not. Short options are screened by prefix: any argument that is not a `--`
option and starts with `-k`, `-m`, `-p`, `-c` or `-o` is refused, `-kexpr` included. So an honest
base that holds one of them, such as `mypy -p pkg`, `pytest -m "not slow"` or `pytest -p
no:cacheprovider` from CI, is refused under standing consent: approve it with the user's words.

A `remove` under standing consent is refused unless the same call approves a replacement of the same
kind that passes the same check (R-GATE8); otherwise it needs the user's words. This check guards
only an agent that does not edit the repository: one that does can still edit the tool it runs. The
agent waives no gate except `no-repository` (R-GATE5). The codes are row ids of refusals.md.

Gates run in the recorded worktree that holds the task's changes, else the `target` entry. With
neither, the run refuses with `gates-ambiguous-worktree`, naming the candidates. A task whose
required code outputs sit in two recorded worktrees is refused the same way, naming both worktrees:
split it into one task per
worktree, because one approval gates one repository and the other is never left ungated. A
`target` worktree may be recorded from a repository
subdirectory.

`research-project` runs the plugin copy in the project's recorded `target` worktree when
`manage_workspace.py` there is readable and `python_select.sh` is present beside it, so a
project's own gate fix is the code its gates run. The executable bit does not matter: the
launcher runs the copy through the selected interpreter, not directly. With no such copy it
runs the copy beside the launcher and prints which one on stderr. Set
`RESEARCH_PROJECT_INSTALLED_COPY` (any non-empty value) to skip the worktree copy and run the
copy beside the launcher, for a gate run that must use the installed code.

## Refusal

`task finish` is refused on every path that could mark the task DONE (`update`, `reconcile`,
`correct`, backfill). The message names the cause: `gates-not-approved`,
`gate-not-run`, `gate-failed`, `gates-stale`, `gates-source-changed`, `bypass-added`,
`floor-lowered`, `gate-scope`, `coverage-missing`, `gates-subdirectory`, `gates-no-repository`,
`gates-snapshot`, `gates-not-code-task`, `gates-missing-worktree`, `gates-ambiguous-worktree`
or `gates-no-base`. A change to
the tree after a run makes it stale. Floors: diff coverage 90%, complexity 10 per touched function.

- `gates-missing-worktree`: the recorded `target` worktree is missing on disk while another
  candidate exists. The missing entry is removed first; then restore the worktree or record another
  target.
- `gates-no-base`: no recorded worktree holds the approved base commit. Approve the gates again in
  the worktree that holds the work.
- `gates-ambiguous-worktree`: the task's required code outputs sit in two recorded worktrees, or no
  recorded worktree can be picked and none has role `target`. Split a spanning task per worktree.

`gate-run` refuses a task that is not a code task: no non-prose file under `target` or a recorded
name. Once a task has started, its outputs and effect are locked, even after it goes back to TODO.
To change them, skip the task and add a new one.

## Waivers

`gates` waive needs the user's words. A kind of `lint`, `types`, `tests` or `format` waives that
command kind; the diff scan still runs. `no-repository` is for a target that is not a repository
and skips the whole run.

## Validation warnings

`validate` and `research-validate` warn, never fail, when a DONE code task of a gated project has
no valid record, and name the fix. They warn once when a record lists no Python file. A task
finished before approval and a `no-repository` project are exempt.

## Cautions

- A repository whose `addopts` has `--cov` needs an explicit `--cov=<dir>` in the approved
  command; otherwise the run adds `--cov=.`.
- The diff scan reads string literals, so fixture lines holding `noqa` or `type: ignore` trip
  `bypass-added`. A changed `.gitattributes` trips it too. Only `typing.cast` and `cast` imported
  from `typing` or `typing_extensions` are caught. `cast (x, y)` and re-exports pass.
- `remove` drops approved commands by id and replaces `approval`. Earlier runs read `gates-stale`.
  An unknown or repeated id, an id also in `commands`, or `remove` on `waive` is refused. A removal
  that leaves `lint`, `types` or `tests` with no command is refused unless a waiver covers the
  kind; replace the command in the same call instead. A remove-only call keeps `base_commit` and
  `sources`. An empty `commands` list is refused, also beside `remove`: to only remove, leave
  `commands` out.
- An approved `--no-cov`, `-p no:cov` or own `--cov-report=json` is refused.
- A `tests` command must have `pytest` (or `py.test`) as its program, directly or behind a
  launcher: `uv`, `poetry`, `pipenv`, `pdm`, `hatch` or `rye` followed by `run` and its options,
  `uvx` and its options, or `python -m` (any `python3.N`). A word `pytest` elsewhere on the line
  (`echo pytest`) does not count. The launcher options that take a value are `--with`,
  `--with-editable`, `--with-requirements`, `--python`, `-p`, `--project`, `--directory`, `--group`,
  `--extra`, `--package`, `--env-file`, `--index-url`, `--index`, `--config-file` and `--cache-dir`;
  any other option is taken to have no value. `gate-discover` classifies a command by the same rule.
- The runner measures branches and adds its own `--cov-fail-under=0` after the approved arguments,
  so pytest-cov never fails on its branch-inclusive total. It judges the repository's own floor
  afterwards on line coverage: covered lines over statements, branches not counted. No floor
  anywhere means no coverage failure.
- The floor is the maximum of every `fail_under` and `--cov-fail-under` it finds: the coverage
  tables, pytest `addopts`, the approved command, and files named by `-c`, `-o` or `--cov-config`.
  An approved `--cov-fail-under=N` can raise the floor and never lowers it. This is stricter than
  pytest and coverage, which read one file and let a command-line value win. A floor that cannot be
  read, or is not a number from 0 to 100, fails the run.
- The configuration the command uses governs, read at two places. pytest searches upward from the
  command's directory for its config, so `addopts` (and the `--cov` and `--cov-config` names in
  them) come from the nearest directory from the command's own up to the repository root that
  declares pytest configuration by presence, per file: a present `pytest.ini` or `.pytest.ini`
  declares by file presence, even when empty or zero-byte, matching pytest's own file selection;
  `tox.ini` declares when its `[pytest]` section is present, even empty, and `setup.cfg` when its
  `[tool:pytest]` section is present, even empty; `pytest.toml` and `.pytest.toml` declare when
  `[pytest]` is present, even empty; and `pyproject.toml` declares when `[tool.pytest]` or
  `[tool.pytest.ini_options]` is present, even empty, while a `pyproject.toml` with no pytest table
  is bare and declares nothing. A member that declares none inherits the root's `addopts` wholesale
  — pytest uses the one selected file's `addopts`, never merged across bases — while an empty
  present config is the member's own, stops the search, and contributes no `addopts`, so the root's
  are not added to it. coverage reads its config at the command's working directory only, so
  `fail_under` and the default coverage files come from the command's own directory: a member that
  declares coverage configuration but no floor has none, a member with no coverage config has no
  floor either, and the root command still reads the root floor. The maximum over both reads wins.
  Files named by `-c`, `-o` or `--cov-config` stay resolved at the command's own directory.
- Where the floor is read from. At the command's directory: `fail_under` of `.coveragerc`,
  `.coveragerc.toml`, `setup.cfg`, `tox.ini` and `pyproject.toml`, and every file named by
  `--cov-config`. At the pytest base: `addopts` of `pyproject.toml`, `pytest.toml`, `.pytest.toml`,
  `pytest.ini`, `.pytest.ini`, `tox.ini` and `setup.cfg`. Also read at the command's directory:
  `-c` or `--config-file`, `--cov-config` and `-o addopts=...` in the approved command, and
  `--cov-config` in any `addopts`. Coverage's own `COVERAGE_RCFILE` counts only when no
  `--cov-config` names another file; the gate reads neither it nor `PYTEST_ADDOPTS`, because a
  recorded command's environment carries neither, so a value in the caller's shell never reaches
  the command. An absolute `--directory`, or one that escapes the repository, including through an
  interior `..`, names no directory of its own: that command reads at the root.
- Section spelling follows the role of the coverage file. A file coverage is told to use is its own
  and takes both spellings: `.coveragerc`, `.coveragerc.toml` and a `--cov-config` file, even one
  named `pyproject.toml`, `setup.cfg` or `tox.ini`. They take `[report]` or `[coverage:report]`, and
  a TOML file `[report]` or `[tool.coverage.report]`. A file coverage only probes (`pyproject.toml`,
  `setup.cfg`, `tox.ini`) takes the prefixed table alone. For pytest, `pyproject.toml` and any other
  TOML file named by `-c` take `[tool.pytest]` and `[tool.pytest.ini_options]`; `pytest.toml` and
  `.pytest.toml` take `[pytest]`; any `.cfg` file takes `[tool:pytest]`; other files take
  `[pytest]`. A named file that is missing or unreadable fails the run.
- Where the *report's* keys are rooted, and where they are not. A command that names its project
  with `--directory <dir>` or `-C <dir>` writes its coverage keys from that directory, so the gate
  prefixes the first `tests` command's report keys with it before comparing them with the change
  set, and a key that already carries the prefix still matches. The *floor* readers above read the
  command's directory for coverage and the pytest base for `addopts`, so a project directory with
  its own coverage floor is measured and enforced — unless the directory names no base of its own,
  as an absolute or escaping one does. The `cd <dir> &&` form is not read at all, because
  approval refuses a tests argv whose program is not `pytest`, directly or behind a launcher.
- Not read: a pytest config in a child directory chosen by a positional path argument (pytest
  searches upward from that path, this reader opens only the pytest base); a coverage config above
  the command's directory (coverage reads at the command's working directory only); a `-c` or `-o`
  inside a config file's own `addopts` (pytest has picked its file by then); a
  floor in a config the test code loads at runtime (a `conftest.py` or plugin that changes the
  options, `pytest.main` arguments in code); the `--cov-fail-under` of a `-p` plugin; and a config
  file in a directory the base search does not reach (above the pytest base, or beside the
  command's path). Such a floor is neither enforced nor refused.

## Timing fields

A gate record may hold `durations_ms`: an object of command id to whole milliseconds, written by a
`gate-run` that timed at least one command (the key is absent otherwise, and never `{}`). Every
`verify` batch also stores `ms`, the milliseconds of one attempt, in its run journal under
`.operations/`. An older plugin copy rejects both. It reports a record holding `durations_ms` as
malformed, and it refuses a journal holding `ms` when you retry the same operation ID. Do not edit
either file by hand: the record is hashed. For a record the old copy rejects, finish the task with
the new launcher. For a journal it refuses on a same-ID retry, retry the same operation ID and
input with the new launcher, which returns the stored attempts.

## Limits

- The gate guards against honest mistakes, not a worker who can write the project folder.
- The base is set at the first approval and nothing moves it. After a rebase or a merge of main,
  start a new project.
- A finish takes more than one snapshot of the tree, under the project lock. Ignore large
  generated folders.
- Paths ignored by `.gitignore` or a global ignore file and never staged are invisible to the
  scan and the hash.
- Only Python is scanned. A finish judges the task's declared outputs.
- The outputs lock reads `started_at` and falls back to the status where no stamp exists. A task
  that reached RUNNING without a stamp and was then sent back to TODO is not locked.
- `# pragma: no cover` on an `if __name__` or `TYPE_CHECKING` line is information, not a finding.
  Logic under that guard escapes diff coverage.
- A changed file over 8 MiB is not read; a Python or config one is a `bypass-added` finding.
- New projects are gated unless `RESEARCH_NEW_PROJECT_GATES` is exactly `0`.
- A `no-repository` waiver is not rechecked once a repository is recorded.
- The `tests` kind must be pytest; other runners can only be waived.
- The target must be the repository root.
- A gitlink (a submodule or nested repository) is one changed path, never read. A new commit in it
  changes the hash. Uncommitted edits inside it are invisible. A nested repository with no commit
  stops the run with `git add failed ... adding files failed`; commit in it or move it out.
