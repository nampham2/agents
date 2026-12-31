"""Shared pytest configuration.

The code under test ships as plugin scripts that Claude invokes directly with
`python3 <skill-dir>/scripts/...`, not as an installed package, so tests import
them the same way the skill does: as top-level modules on sys.path.

The script locations live here and nowhere else. Test modules import them from
this module rather than recomputing them: three modules previously each spelled
out the same relative path, and a directory rename left the whole suite red
because every copy had to be found and repointed by hand.
"""

from __future__ import annotations

import math
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

# New projects are gated by default (the gate profile). The variable is read when `workspace_lib` is first
# imported, so it is set before any test module imports it; subprocesses inherit it. The tests of the gate
# profile set both this and the constant back.
os.environ["RESEARCH_NEW_PROJECT_GATES"] = "0"

# PATH as the session found it, before the macOS git fixture below prepends its directory.
ORIGINAL_PATH = os.environ.get("PATH", "")

REPO_ROOT = Path(__file__).resolve().parents[1]
SKILL_SCRIPTS = REPO_ROOT / "plugins/research/skills/project/scripts"
MANAGER = SKILL_SCRIPTS / "manage_workspace.py"
VALIDATOR = SKILL_SCRIPTS / "validate_workspace.py"
AUTORESEARCH_SCRIPTS = REPO_ROOT / "plugins/autoresearch/skills/autoresearch/scripts"

# Keep in sync with [tool.ty.environment].extra-paths in pyproject.toml.
for _scripts in (AUTORESEARCH_SCRIPTS, SKILL_SCRIPTS):
    if str(_scripts) not in sys.path:
        sys.path.insert(0, str(_scripts))


# The alignment gates are enforced only for projects created on or after a cutoff date. Every test
# project is created "now", so once that date is in the past the whole suite would be gated. The
# cutoff is therefore held in the far future for every test, and the tests of the gate itself move
# it into the past for the projects they mean to gate. A project exercised through a subprocess is
# beyond a monkeypatch; `backdate_project` edits its `created` on disk instead.
import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def far_future_gate_cutoff(monkeypatch: pytest.MonkeyPatch) -> None:
    import workspace_lib

    # raising=False: a build without the constant (the baseline a mutation check runs against) must
    # be left alone, or every test would error in setup there and the check would prove nothing.
    monkeypatch.setattr(workspace_lib, "GATES_ENFORCED_FROM", "2099-01-01T00:00:00+00:00", raising=False)


@pytest.fixture(autouse=True)
def far_future_delivery_cutoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the delivery gates (MR, alpha line, merge, release) off for every test project.

    The same reason as the alignment gates: every test project is created "now". The tests of the
    delivery gates move the cutoff into the past themselves. raising=False for a baseline build.
    """
    import workspace_lib

    monkeypatch.setattr(workspace_lib, "DELIVERY_GATES_FROM", "2099-01-01T00:00:00+00:00", raising=False)


@pytest.fixture(autouse=True)
def no_new_project_gates(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start test projects without the gate profile: a gated project cannot finish a code task without a gate run.

    Tests that create code tasks through `init` and finish them have no repository to run gates in. The tests of
    the profile set `NEW_PROJECT_GATES` back to True themselves. raising=False for a baseline build without it.
    """
    import workspace_lib

    monkeypatch.setattr(workspace_lib, "NEW_PROJECT_GATES", False, raising=False)


@pytest.fixture(autouse=True)
def no_new_project_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start test projects without a policy_version, as the cutoffs above keep the date-gated rules off.

    A policy-2 project needs a delivery_target to leave ALIGNING, which the older tests of the gates and
    the lifecycle do not model. The tests of policy 2 set `NEW_PROJECT_POLICY` back to 2 themselves.
    raising=False for a baseline build without the constant.
    """
    import workspace_lib

    monkeypatch.setattr(workspace_lib, "NEW_PROJECT_POLICY", None, raising=False)


@pytest.fixture(autouse=True)
def far_future_goldfish_instant(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the Goldfish gates off for every test project; the tests of the gates move the instant back.

    The shipped instant is the 0.31.0 version commit, long past by the time the suite runs, so every
    confirmation and task start in every test would otherwise need a review round. raising=False for a
    baseline build without the constant.
    """
    import workspace_lib

    monkeypatch.setattr(workspace_lib, "GOLDFISH_FROM", "2099-01-01T00:00:00+00:00", raising=False)


@pytest.fixture(autouse=True)
def far_future_retro_cutoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the retro section gate off for every test project; its own tests move the cutoff back."""
    import workspace_lib

    monkeypatch.setattr(workspace_lib, "RETRO_SECTION_FROM", "2099-01-01T00:00:00+00:00", raising=False)


@pytest.fixture(autouse=True)
def far_future_style_cutoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the advisory style findings off for every test project, as the gate cutoff is.

    Every test project is created "now", so once the cutoff is past each of them would carry style
    warnings and any test asserting a clean report would fail. The tests of the style findings move
    it into the past themselves. raising=False for the same reason as above: a baseline build
    without the constant must be left alone.
    """
    import workspace_lib

    monkeypatch.setattr(workspace_lib, "STYLE_CHECKED_FROM", "2099-01-01T00:00:00+00:00", raising=False)


@pytest.fixture
def current_mode(monkeypatch: pytest.MonkeyPatch) -> str:
    """Make every project created in the test a current one: the gate cutoff moves into the past.

    The counterpart of the autouse fixture above, for the tests of behaviour that only current
    projects have. Move it after a project reaches PLANNING if the test must not be gated on the way.
    A launcher subprocess reads the production cutoff, so a project it creates now is already current.
    """
    import workspace_lib

    cutoff = "2020-01-01T00:00:00+00:00"
    monkeypatch.setattr(workspace_lib, "GATES_ENFORCED_FROM", cutoff, raising=False)
    return cutoff


def backdate_project(project_dir: Path, created: str = "2020-01-01T00:00:00+00:00") -> None:
    """Make a project legacy for a launcher that reads the production cutoff: rewrite `created` on disk."""
    import json

    path = project_dir / "project.json"
    state = json.loads(path.read_text(encoding="utf-8"))
    state["created"] = created
    # A project made before policies existed carries none; init now writes policy 2.
    state.pop("policy_version", None)
    path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


def xcrun_git() -> str | None:
    """The real git binary behind macOS's `/usr/bin/git` shim, from `xcrun -f git`; None when xcrun fails."""
    try:
        found = subprocess.run(["xcrun", "-f", "git"], capture_output=True, text=True, check=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    path = found.stdout.strip()
    return path if path and Path(path).is_file() else None


def link_git_prefix(real: Path, prefix: Path) -> Path:
    """Make `prefix/bin/git` a symlink to `real` and return `prefix/bin`, which holds nothing else.

    Git finds its helpers (`libexec/git-core`: `git submodule`, ...) and `share/git-core/templates` from the
    directory it was started from, `<prefix>/bin`. A lone symlink in a directory not named `bin` makes it
    fall back to a compiled-in Xcode path that need not exist, so the siblings of the real `bin` are linked
    beside it. Only `prefix/bin` goes on PATH.
    """
    for sibling in real.parent.parent.iterdir():
        if sibling.name != "bin":
            (prefix / sibling.name).symlink_to(sibling)
    directory = prefix / "bin"
    directory.mkdir()
    (directory / "git").symlink_to(real)
    return directory


@pytest.fixture(scope="session", autouse=True)
def real_git_on_macos(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path | None]:
    """Put the real git first on PATH for the session on macOS; yield its directory, or None when inactive.

    `/usr/bin/git` there is an `xcrun` shim that looks the binary up again on every call, about twice the
    cost of the real binary, and the suite starts tens of thousands of git children. The directory on PATH
    holds only a `git` symlink: the Command Line Tools `bin` itself also holds an old `python3`, which would
    change the interpreter the launcher tests pick. Children inherit the PATH; it is restored at the end.
    A silent no-op elsewhere and when xcrun is missing or fails. `tests/test_git_fixture.py` checks it.
    """
    real = xcrun_git() if sys.platform == "darwin" else None
    if real is None:
        yield None
        return
    directory = link_git_prefix(Path(real), tmp_path_factory.mktemp("git-prefix"))
    saved = os.environ.get("PATH", "")
    os.environ["PATH"] = f"{directory}{os.pathsep}{saved}"
    try:
        yield directory
    finally:
        os.environ["PATH"] = saved


@pytest.fixture(scope="session", autouse=True)
def repository_templates(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Build each scratch repository template once per worker (`tests/templates.py`) and copy it per test."""
    from tests import templates

    templates.configure(tmp_path_factory.mktemp("templates"))
    try:
        yield
    finally:
        templates.configure(None)


# The names the autouse fixtures above hold away from their shipped values. The reset patches attributes of
# `workspace_lib`, so a script that does `from workspace_lib import <one of these names>` would keep a stale
# value: it must be added to the guard (tests/test_templates.py checks that none does).
PRODUCTION_NAMES = (
    "GATES_ENFORCED_FROM",
    "DELIVERY_GATES_FROM",
    "NEW_PROJECT_GATES",
    "NEW_PROJECT_POLICY",
    "GOLDFISH_FROM",
    "RETRO_SECTION_FROM",
    "STYLE_CHECKED_FROM",
)


@pytest.fixture(scope="session")
def shipped_constants() -> dict[str, object]:
    """The values of `PRODUCTION_NAMES` as `workspace_lib` ships them, read before any test patches them.

    A session fixture is set up before the function-scoped autouse fixtures of the first test that needs it,
    and every monkeypatch is undone between tests, so the module holds the shipped values here. The import
    saw `RESEARCH_NEW_PROJECT_GATES=0`, as a launcher subprocess does, so `NEW_PROJECT_GATES` is False.
    """
    import workspace_lib

    return {name: getattr(workspace_lib, name) for name in PRODUCTION_NAMES if hasattr(workspace_lib, name)}


@pytest.fixture
def production_constants(monkeypatch: pytest.MonkeyPatch, shipped_constants: dict[str, object]) -> None:
    """Run the test on the cutoffs a launcher process reads: the shipped values, not the far-future ones.

    For tests that call a CLI `main()` in process in place of a launcher subprocess (`InProcessCli` in
    test_current_lifecycle.py). Autouse fixtures run first within a scope, so this undoes them for the test.
    """
    import workspace_lib

    for name, value in shipped_constants.items():
        monkeypatch.setattr(workspace_lib, name, value)


# Suite budget. CI sets RESEARCH_TEST_BUDGET_SECONDS so a return to a slow suite fails the run with a
# named line, where a job timeout would only cancel it. The hooks run in the process that owns the
# session: with xdist that is the controller, without it the single process (so `-n 0` checks too).
# A worker sees only its share of the tests and never judges the budget.
BUDGET_ENV = "RESEARCH_TEST_BUDGET_SECONDS"
BUDGET = pytest.StashKey[float | None]()
STARTED = pytest.StashKey[float]()
EXCESS = pytest.StashKey[str]()


def is_controller(config: pytest.Config) -> bool:
    """xdist sets `workerinput` on workers only; a run without xdist is its own controller."""
    return not hasattr(config, "workerinput")


def parse_budget(raw: str) -> float | None:
    """The budget in seconds; None when unset or empty, a UsageError when not a finite number above zero."""
    raw = raw.strip()
    if not raw:
        return None
    try:
        budget = float(raw)
    except ValueError:
        raise pytest.UsageError(f"{BUDGET_ENV}={raw!r} is not a number of seconds") from None
    if not math.isfinite(budget) or budget <= 0:
        raise pytest.UsageError(f"{BUDGET_ENV}={raw!r} must be a finite number of seconds above zero")
    return budget


def pytest_configure(config: pytest.Config) -> None:
    if is_controller(config):
        config.stash[BUDGET] = parse_budget(os.environ.get(BUDGET_ENV, ""))


def pytest_sessionstart(session: pytest.Session) -> None:
    session.config.stash[STARTED] = time.monotonic()


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    config = session.config
    budget = config.stash.get(BUDGET, None)
    if budget is None or STARTED not in config.stash:
        return
    elapsed = time.monotonic() - config.stash[STARTED]
    if elapsed <= budget:
        return
    config.stash[EXCESS] = (
        f"the suite took {elapsed:.1f} s, {elapsed - budget:.1f} s over the {budget:g} s budget set by {BUDGET_ENV}"
    )
    # Only a passing run becomes a failing one: interrupted (2), usage (4) and no-tests (5) keep their status.
    if session.exitstatus == pytest.ExitCode.OK:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter, config: pytest.Config) -> None:
    message = config.stash.get(EXCESS, None)
    if message:
        terminalreporter.section("suite budget", red=True)
        terminalreporter.line(message, red=True)
