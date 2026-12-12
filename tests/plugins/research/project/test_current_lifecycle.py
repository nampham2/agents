"""A whole post-cutoff lifecycle, through each real launcher, as the subprocesses a host runs.

Most of the suite holds the gate cutoff in 2099, so its projects are legacy and the current rules
never run end to end. A launcher process reads the production cutoff, so a project created now is a
current project there: this drives one from init to a validated close, hitting each refusal the
review found with the real command, and executing the repair each message advises.

The full lifecycle runs once through each launcher surface, and the two surfaces are compared step for step.
The variants (a reviewable PR, a legacy project, a research project) are about the commands, not the
launchers, so they call the CLI in process (`InProcessCli`) on the cutoffs a launcher process reads.
"""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import manage_workspace
import pytest
import validate_workspace
import workspace_lib as lib
from workspace_journal import snapshot

from tests.conftest import REPO_ROOT, backdate_project
from tests.plugins.research.project.test_delivery import fetched
from tests.plugins.research.project.test_worktrees import REFLECTION, git, make_repository

SURFACES = ["bin", "skills/project/scripts"]
PLANNING = "# A1\n\nStatus: draft\n\n## Modules\n\nOne parser, one test file.\n"
TASK = {
    "id": "T01", "name": "Do the work", "success_criteria": "The check passes", "verification": "Run the check",
    "effect": {"kind": "none"}, "outputs": [], "spec_refs": ["Objective and audience"],
}


# The lifecycle owes a design round before its code task runs and a diff round before the worktree closes.
CODE_TASK = {
    **TASK, "effect": {"kind": "local_write", "description": "write the module"},
    "outputs": [{"root": "target", "path": "src/app.py", "required": True}],
}
DESIGN = "# Design\n\n## 1. Purpose\n\nA parser.\n\n## 13. Implementation status\n\n| T01 | todo |\n"


class Cli:
    def __init__(self, surface: str) -> None:
        base = REPO_ROOT / "plugins/research" / surface
        self.project_tool = str(base / "research-project")
        self.validator = str(base / "research-validate")

    def run(self, *args: object, stdin: str | None = None, tool: str | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [tool or self.project_tool, *map(str, args)], input=stdin, capture_output=True, text=True, check=False
        )

    def ok(self, *args: object, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        completed = self.run(*args, stdin=stdin)
        assert completed.returncode == 0, f"{args}: {completed.stderr}"
        return completed

    def flow(self, project: Path, action: str, identity: str, **fields: Any) -> subprocess.CompletedProcess[str]:
        state = json.loads((project / "project.json").read_text(encoding="utf-8"))
        tokens = {
            name: snapshot(project / f"{name}.md")[1]
            for name in ("spec", "planning", "handoff", "reflection")
            if (project / f"{name}.md").exists()
        }
        payload = {"id": identity, "expected_revision": state["revision"], "tokens": tokens, **fields}
        return self.run("workflow", project, action, "-", stdin=json.dumps(payload))


class InProcessCli(Cli):
    """`Cli` without the launcher processes: each command calls the script's `main()` in this process.

    For lifecycles whose subject is the commands, not the launcher: the two `Cli` surfaces keep one full
    lifecycle each. Request the `production_constants` fixture with it, so the commands read the cutoffs a
    launcher process reads. Output and exit status come back as a `subprocess.CompletedProcess`, as from `Cli`.
    """

    def __init__(self) -> None:
        self.project_tool = "research-project"
        self.validator = "research-validate"

    def run(self, *args: object, stdin: str | None = None, tool: str | None = None) -> subprocess.CompletedProcess[str]:
        name = tool or self.project_tool
        entry = validate_workspace.main if name == self.validator else manage_workspace.main
        argv = [name, *map(str, args)]
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(sys, "argv", argv),
            patch.object(sys, "stdin", io.StringIO(stdin or "")),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = call_main(entry, err)
        return subprocess.CompletedProcess(argv, code, out.getvalue(), err.getvalue())


def call_main(entry: Callable[[], int], err: io.StringIO) -> int:
    """Run `entry` as a process would: its return value or `SystemExit` is the status; a crash is status 1."""
    try:
        return entry()
    except SystemExit as stop:
        if stop.code is None or isinstance(stop.code, int):
            return stop.code or 0
        print(stop.code, file=err)
        return 1
    except Exception:
        traceback.print_exc(file=err)
        return 1


def state_of(project: Path) -> dict[str, Any]:
    return json.loads((project / "project.json").read_text(encoding="utf-8"))  # type: ignore[no-any-return]


# Coordinator mode (policy 6) finishes a task only on a completed worker attempt and with a replan statement.
REPLAN = ("--replan", "none", "--replan-reason", "the remaining plan still fits")


def worker_completed(cli: Cli, project: Path, task_id: str) -> None:
    """Record a fresh worker's intent and its completion through the launcher, as a coordinator does."""
    attempt: dict[str, Any] = {}
    for event in ("intent", "completed"):
        notes = project / "tasks" / f"{task_id}.md"
        completed = cli.ok("workflow", project, "worker-event", "-", stdin=json.dumps({
            "id": f"worker-{task_id.lower()}-{event}", "expected_revision": state_of(project)["revision"],
            "tokens": {f"tasks/{task_id}": snapshot(notes)[1]}, "task": task_id, "handle": "worker-1",
            "event": event, "scope": "the task's write scope", "observation": f"the worker reported {event}",
            "assignment_revision": state_of(project)["revision"], **attempt,
        }))
        attempt = {"attempt_id": json.loads(completed.stdout)["attempt_id"]} if event == "intent" else attempt


def review(cli: Cli, project: Path, target: str, identity: str, **fields: Any) -> None:
    """Open and close a clean one-reviewer round through the launcher, as a coordinator does."""
    opened = json.loads(cli.ok("workflow", project, "goldfish", "-", stdin=json.dumps({
        "id": f"{identity}-open", "expected_revision": state_of(project)["revision"], "operation": "open",
        "target": target, "stages": ["combined"], **fields})).stdout)
    cli.ok("workflow", project, "goldfish", "-", stdin=json.dumps({
        "id": f"{identity}-close", "expected_revision": state_of(project)["revision"], "operation": "close",
        "round": opened["round"], "tokens": {opened["document"]: opened["token"]},
        "reports": [{"stage": "combined", "summary": "read the target"}], "findings": []}))


def run_lifecycle(
    tmp_path: Path, cli: Cli, *, target: str = "merged", real_pull_request: bool = False
) -> list[tuple[str, bool]]:
    """Drive one current project to DONE; return each step with whether it was refused.

    `real_pull_request` records a host pull request instead of the `no_remote` exemption and, with no merge
    or release owed by its target, no alpha exemption either.
    """
    repository = make_repository(tmp_path)
    if real_pull_request:
        git(repository, "remote", "add", "origin", "https://github.com/o/r.git")
        fetched(repository)
    created = json.loads(cli.ok(
        "init", "--tag", "test", tmp_path / "workspace", "--create-root", "--title", "Current lifecycle",
        "--working-directory", repository, "--json",
    ).stdout)
    project = Path(created["project_directory"])
    steps: list[tuple[str, bool]] = []

    def step(
        name: str, completed: subprocess.CompletedProcess[str], *, refused: bool
    ) -> subprocess.CompletedProcess[str]:
        assert (completed.returncode != 0) is refused, f"{name}: {completed.stdout}{completed.stderr}"
        steps.append((name, refused))
        return completed

    plan = {"status": "PLANNING", "tasks": [CODE_TASK]}
    # F1 gate: a current project cannot plan before it is aligned.
    unaligned = step("plan-before-alignment", cli.run(
        "update", project, "-", "--expected-revision", 0, stdin=json.dumps(plan)), refused=True)
    assert "may not leave ALIGNING for PLANNING" in unaligned.stderr

    sections = {heading: f"Agreed content for {heading}." for heading, _ in lib.SPEC_CANONICAL_SECTIONS}
    step("spec", cli.run("edit", project, "spec", "--sections-json", "-", "--expected-sha256",
                         snapshot(project / "spec.md")[1], stdin=json.dumps(sections)), refused=False)
    step("planning", cli.run("edit", project, "planning", "--body-file", "-", "--expected-sha256",
                             "missing", stdin=PLANNING), refused=False)
    confirmation = {
        "kind": "alignment", "review_id": "A1", "response": "Yes, go ahead", "source": "user reply in the test",
        "scope": "requirements and design", "delivery_target": target,
        "requirements_sha256": snapshot(project / "spec.md")[1],
        "planning_sha256": snapshot(project / "planning.md")[1],
    }
    # The Goldfish gates apply to a confirmation after the 0.31.0 instant: no round, no confirmation.
    ungated = step("confirm-without-round", cli.flow(project, "confirm", "align-0", **confirmation), refused=True)
    assert "goldfish gate 'spec'" in ungated.stderr and "goldfish gate 'planning'" in ungated.stderr
    no_agent = {"source": "user reply in the test", "response": "no fresh subagent here; proceed"}

    def waive(target: str, identity: str) -> None:
        step(f"waive-{target}", cli.flow(
            project, "goldfish", identity, operation="waive", target=target,
            reason="the test host has no fresh subagent", confirmation=no_agent), refused=False)

    waive("spec", "waive-spec-1")
    waive("planning", "waive-planning-1")
    step("confirm-alignment", cli.flow(project, "confirm", "align-1", **confirmation), refused=False)

    # F1: rewriting the agreed design makes the confirmation stale, and the real gate says so.
    planning = (project / "planning.md").read_text(encoding="utf-8")
    step("rewrite-design", cli.run(
        "edit", project, "planning", "--body-file", "-", "--expected-sha256",
        snapshot(project / "planning.md")[1], stdin=planning.replace("One parser", "Three parsers")),
        refused=False)
    stale = step("plan-with-stale-agreement", cli.run(
        "update", project, "-", "--expected-revision", state_of(project)["revision"],
        stdin=json.dumps(plan)), refused=True)
    assert "changed after its planning confirmation" in stale.stderr
    # The repair the message names: review the current text (here, a waiver), then agree to it again.
    waive("planning", "waive-planning-2")
    # The target is already recorded, so the reconfirmation leaves it out; a changed one goes through retarget.
    reconfirm = {key: value for key, value in confirmation.items() if key != "delivery_target"}
    reconfirm.update(planning_sha256=snapshot(project / "planning.md")[1],
                     requirements_sha256=snapshot(project / "spec.md")[1])
    step("reconfirm", cli.flow(project, "confirm", "align-2", **reconfirm), refused=False)
    worktree = (repository.parent / f"{repository.name}.worktrees" / "p1").resolve()
    git(repository, "worktree", "add", "-q", "-b", "feat/p1-current", str(worktree))
    step("record-worktree", cli.flow(
        project, "worktree", "wt-record", operation="record", path=str(worktree), branch="feat/p1-current",
        confirmation={"source": "user reply in the test", "response": "yes"}), refused=False)
    assert state_of(project)["working_directory"] == str(worktree)
    # A current project also owes the delivery records. The repository has no remote and no version
    # file, so both are exemptions; test_delivery.py covers the refusals and the real records.
    user = {"source": "user reply in the test", "response": "no remote, no version"}
    if real_pull_request:
        step("record-pull-request", cli.flow(
            project, "worktree", "wt-pr", operation="pull_request", path=str(worktree), host="github",
            url="https://github.com/o/r/pull/7", number=7, confirmation=user), refused=False)
    else:
        step("record-pull-request", cli.flow(
            project, "worktree", "wt-pr", operation="pull_request", path=str(worktree), exempt="no_remote",
            confirmation=user), refused=False)
        step("record-alpha-exemption", cli.flow(
            project, "worktree", "wt-alpha", operation="alpha", path=str(worktree), exempt=True,
            reason="the repository has no version file", confirmation=user), refused=False)
    # The plan writes to the target, so it comes after the MR record (here an exemption): the c3 gate.
    step("plan", cli.run(
        "update", project, "-", "--expected-revision", state_of(project)["revision"], stdin=json.dumps(plan)
    ), refused=False)

    (project / "artifacts").mkdir(exist_ok=True)
    (project / "artifacts" / "architecture.md").write_text(DESIGN, encoding="utf-8")
    start = ("task", project, "start", "T01")
    unreviewed = step("start-without-design-round", cli.run(
        *start, "--expected-revision", state_of(project)["revision"]), refused=True)
    assert "goldfish gate 'design'" in unreviewed.stderr and state_of(project)["tasks"][0]["status"] == "TODO"
    review(cli, project, "design", "design-1")
    step("start", cli.run(*start, "--expected-revision", state_of(project)["revision"]), refused=False)
    (worktree / "src").mkdir()
    (worktree / "src" / "app.py").write_text("print('ok')\n", encoding="utf-8")

    # F2: the real recorder keeps a failing command's exit code, and `update` may not accept it.
    failing = step("failing-check", cli.run(
        "record-evidence", project, "--task", "T01", "--json", "--", sys.executable, "-c", "raise SystemExit(7)"),
        refused=True)
    failed = json.loads(failing.stdout)
    accept_failed = {"tasks": [{"id": "T01", "status": "DONE", "evidence": [
        {"root": "workspace", "path": "evidence.md", "anchor": f"evidence-{failed['record_id'][3:]}"}]}]}
    refusal = step("update-done-on-failed-record", cli.run(
        "update", project, "-", "--expected-revision", state_of(project)["revision"], stdin=json.dumps(accept_failed)),
        refused=True)
    assert "did not pass" in refusal.stderr and state_of(project)["tasks"][0]["status"] == "RUNNING"
    passing = json.loads(step("passing-check", cli.run(
        "record-evidence", project, "--task", "T01", "--json", "--", sys.executable, "-c", "pass"),
        refused=False).stdout)
    worker_completed(cli, project, "T01")
    step("finish", cli.run("task", project, "finish", "T01", "--evidence", passing["record_id"], *REPLAN,
                           "--expected-revision", state_of(project)["revision"]), refused=False)

    # F3: `close` may not commit DONE over a worktree nobody decided about; the message names the repair.
    (project / "reflection.md").write_text(REFLECTION, encoding="utf-8")
    blocked = step("close-with-undecided-worktree", cli.run(
        "close", project, "--expected-revision", state_of(project)["revision"]), refused=True)
    assert "no closure decision" in blocked.stderr and "worktree" in blocked.stderr
    assert state_of(project)["status"] != "DONE"
    keep = {"operation": "close", "path": str(worktree), "decision": "keep",
            "confirmation": {"source": "user", "response": "keep it"}}
    # The repository has no remote, so closing the worktree is a diff gate: the branch needs a round first.
    git(worktree, "add", "-A")
    git(worktree, "commit", "-q", "-m", "the module")
    unreviewed_diff = step("keep-without-diff-round", cli.flow(project, "worktree", "wt-keep-0", **keep), refused=True)
    assert "goldfish gate 'diff'" in unreviewed_diff.stderr and state_of(project)["worktrees"][0]["status"] == "active"
    review(cli, project, "diff", "diff-1", worktree=str(worktree))
    step("keep-worktree", cli.flow(project, "worktree", "wt-keep", **keep), refused=False)
    step("finalize", cli.flow(project, "finalize", "final-1", reflection=REFLECTION,
                              continuation={"next": "none"}), refused=False)
    assert state_of(project)["status"] == "DONE"
    validated = cli.run(project, "--close", "--check-index", tool=cli.validator)
    step("validate-close", validated, refused=False)
    return steps


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.timeout(70)
def test_a_current_project_runs_from_init_to_a_validated_close(tmp_path: Path, surface: str) -> None:
    steps = run_lifecycle(tmp_path, Cli(surface))
    assert [name for name, refused in steps if refused] == [
        "plan-before-alignment", "confirm-without-round", "plan-with-stale-agreement", "start-without-design-round",
        "failing-check", "update-done-on-failed-record", "close-with-undecided-worktree", "keep-without-diff-round",
    ]


@pytest.mark.timeout(120)
def test_both_launcher_surfaces_agree_step_for_step(tmp_path: Path) -> None:
    outcomes = [run_lifecycle(tmp_path / label, Cli(surface)) for label, surface in zip("ab", SURFACES, strict=True)]
    assert outcomes[0] == outcomes[1]
    assert len(outcomes[0]) == 26, "a shortened run would agree trivially"


@pytest.mark.usefixtures("production_constants")
def test_a_reviewable_pr_completes_at_closure_with_the_merge_deferred(tmp_path: Path) -> None:
    """Target pr: a host pull request, a closure diff round, and no merge, release or alpha record owed."""
    steps = run_lifecycle(tmp_path, InProcessCli(), target="pr", real_pull_request=True)
    assert [name for name, refused in steps if refused] == [
        "plan-before-alignment", "confirm-without-round", "plan-with-stale-agreement", "start-without-design-round",
        "failing-check", "update-done-on-failed-record", "close-with-undecided-worktree", "keep-without-diff-round",
    ]
    assert len(steps) == 25
    project = next(path for path in (tmp_path / "workspace").iterdir() if (path / "project.json").is_file())
    state = state_of(project)
    kept = state["worktrees"][0]
    assert state["status"] == "DONE" and state["delivery_target"] == "pr" and state["policy_version"] == 7
    assert "pull_request" in kept and "merge" not in kept and "version_line" not in kept


@pytest.mark.usefixtures("production_constants")
def test_a_legacy_project_keeps_the_old_permissive_behaviour(tmp_path: Path) -> None:
    """The same `update` that a current project refuses is accepted for one created before the cutoff."""
    assert run_legacy(tmp_path, InProcessCli())["tasks"][0]["status"] == "DONE"


def run_legacy(tmp_path: Path, cli: Cli) -> dict[str, Any]:
    """Init a project, backdate it before the cutoff, and plan, start and finish a task without any gate."""
    target = tmp_path / "target"
    target.mkdir()
    project = Path(json.loads(cli.ok(
        "init", "--tag", "test", tmp_path / "workspace", "--create-root", "--title", "Legacy",
        "--working-directory", target, "--json",
    ).stdout)["project_directory"])
    backdate_project(project)
    sections = {heading: f"Content for {heading}." for heading, _ in lib.SPEC_CANONICAL_SECTIONS}
    cli.ok("edit", project, "spec", "--sections-json", "-", "--expected-sha256", snapshot(project / "spec.md")[1],
           stdin=json.dumps(sections))
    cli.ok("update", project, "-", "--expected-revision", 0,
           stdin=json.dumps({"status": "PLANNING", "tasks": [{k: v for k, v in TASK.items() if k != "spec_refs"}]}))
    cli.ok("task", project, "start", "T01", "--expected-revision", 1)
    done = {"tasks": [{"id": "T01", "status": "DONE", "evidence": [
        {"root": "workspace", "path": "evidence.md", "anchor": "T01"}]}]}
    cli.ok("update", project, "-", "--expected-revision", 2, stdin=json.dumps(done))
    return state_of(project)


def run_research(tmp_path: Path, cli: Cli) -> dict[str, Any]:
    """A research project over a repository target: no worktree, no software gate, closes without one."""
    repository = make_repository(tmp_path)
    created = json.loads(cli.ok(
        "init", "--tag", "test", tmp_path / "workspace", "--create-root", "--title", "Research only",
        "--working-directory", repository, "--json",
    ).stdout)
    project = Path(created["project_directory"])
    sections = {heading: f"Agreed content for {heading}." for heading, _ in lib.SPEC_CANONICAL_SECTIONS}
    cli.ok("edit", project, "spec", "--sections-json", "-", "--expected-sha256", snapshot(project / "spec.md")[1],
           stdin=json.dumps(sections))
    cli.ok("edit", project, "planning", "--body-file", "-", "--expected-sha256", "missing", stdin=PLANNING)
    no_agent = {"source": "user reply in the test", "response": "no fresh subagent here; proceed"}
    for target in ("spec", "planning"):
        cli.ok("workflow", project, "goldfish", "-", stdin=json.dumps({
            "id": f"waive-{target}", "expected_revision": state_of(project)["revision"], "operation": "waive",
            "target": target, "reason": "the test host has no fresh subagent", "confirmation": no_agent}))
    cli.ok("workflow", project, "confirm", "-", stdin=json.dumps({
        "id": "align-1", "expected_revision": state_of(project)["revision"], "kind": "alignment",
        "review_id": "A1", "response": "Yes, research only", "source": "user reply in the test",
        "scope": "requirements and design", "delivery_target": "research",
        "requirements_sha256": snapshot(project / "spec.md")[1],
        "planning_sha256": snapshot(project / "planning.md")[1],
        "tokens": {name: snapshot(project / f"{name}.md")[1] for name in ("spec", "planning")},
    }))
    # A task that writes to the target is refused, naming the decision that changes the target.
    refused = cli.run("update", project, "-", "--expected-revision", state_of(project)["revision"],
                      stdin=json.dumps({"status": "PLANNING", "tasks": [CODE_TASK]}))
    assert refused.returncode != 0 and "retarget" in refused.stderr
    cli.ok("update", project, "-", "--expected-revision", state_of(project)["revision"],
           stdin=json.dumps({"status": "PLANNING", "tasks": [TASK]}))
    started = json.loads(cli.ok(
        "task", project, "start", "T01", "--expected-revision", state_of(project)["revision"]).stdout)
    assert started["worktree"]["warnings"] == [], "a research project gets no worktree warning"
    passing = json.loads(cli.ok(
        "record-evidence", project, "--task", "T01", "--json", "--", sys.executable, "-c", "pass").stdout)
    worker_completed(cli, project, "T01")
    cli.ok("task", project, "finish", "T01", "--evidence", passing["record_id"], *REPLAN,
           "--expected-revision", state_of(project)["revision"])
    (project / "reflection.md").write_text(REFLECTION, encoding="utf-8")
    cli.ok("workflow", project, "finalize", "-", stdin=json.dumps({
        "id": "final-1", "expected_revision": state_of(project)["revision"], "reflection": REFLECTION,
        "continuation": {"next": "none"},
        "tokens": {name: snapshot(project / f"{name}.md")[1]
                   for name in ("spec", "planning", "handoff", "reflection") if (project / f"{name}.md").exists()},
    }))
    validated = cli.run(project, "--close", "--check-index", tool=cli.validator)
    assert validated.returncode == 0, validated.stdout + validated.stderr
    return state_of(project)


@pytest.mark.usefixtures("production_constants")
def test_a_research_project_owes_no_software_delivery_ritual(tmp_path: Path) -> None:
    state = run_research(tmp_path, InProcessCli())
    assert state["status"] == "DONE" and state["delivery_target"] == "research"
    assert not state.get("worktrees"), "no worktree, merge request, release or diff round was ever recorded"
