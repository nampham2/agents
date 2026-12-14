"""A lightweight project from `start --create --mode lightweight --opt-in-text` to DONE (T12).

One prompt opts in. After it the agent records every decision itself: each place that would ask the user takes
`{"standing": "optin-1"}`, the tool stores an ordinary record whose source is `standing:optin-1`, and no step stops
for the user's words. The run covers the alignment (spec and planning rounds, `confirm`), the delivery records
(worktree, pull request, version exemption, merge, worktree close), the gates (approve, `gate-run` changed and full),
the tasks (worker events, `decide`, finish with a CI read through a stub `gh`), the diff round, the dangerous-action
ledger and `finalize`. Per-gate controls repeat a step in a normal-mode copy and after a turn-off and expect a
refusal, so each gate is shown to be what let the lightweight run through.

The module drives the scripts in process (a launcher subprocess cannot be patched), through `manage_workspace.main`
for `start` and `follow-up`, over a real scratch repository with a bare `origin` and stub `gh` and `glab` scripts
first on PATH. Nothing reaches the network or the real workspace.
"""

from __future__ import annotations

import atexit
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import manage_workspace
import pytest
import workspace_lib as lib
from workspace_lib import WorkspaceError
from workspace_operations import task_operation
from workspace_session import update_project_data
from workspace_workflows import workflow

from tests.plugins.research.project.test_delivery import fetched
from tests.plugins.research.project.test_gate_scope import FILES as CODE_FILES
from tests.plugins.research.project.test_gate_scope import MARKED as PATH_MARKED
from tests.plugins.research.project.test_lifecycle_commands import request
from tests.plugins.research.project.test_lightweight_opt_in import PROMPT
from tests.plugins.research.project.test_workflow_automation import fill_spec
from tests.plugins.research.project.test_workspace_gates import make_repo
from tests.plugins.research.project.test_worktrees import REFLECTION, add_worktree, git

STANDING = {"standing": "optin-1"}
SOURCE = "standing:optin-1"
USER = {"source": "user reply in the test", "response": "Yes, go ahead"}
PLANNING = "# A1\n\nStatus: draft\n\n## Modules\n\nTwo modules, each with a test.\n"
DESIGN = "# Design\n\n## 1. Purpose\n\nTwo modules.\n\n## 13. Implementation status\n\n| T01 | todo |\n| T02 | todo |\n"
URL = "https://github.com/o/r/pull/7"
NORMAL_MODE = r"standing consent needs options\.mode lightweight"
GH = """#!/bin/sh
# Stub gh: no network. `pr checks` reads green, `pr view` names the merge, `pr merge` advances the bare main.
case "$1 $2" in
  "pr checks") echo "lint  pass  1m"; echo "test  pass  2m"; exit 0 ;;
  "pr view") oid=$(git --git-dir="$STUB_BARE" rev-parse refs/heads/main)
             echo '{"state":"MERGED","mergeCommit":{"oid":"'"$oid"'"}}'; exit 0 ;;
  "pr merge") git --git-dir="$STUB_BARE" update-ref refs/heads/main "refs/heads/$STUB_BRANCH"; echo "merged"; exit 0 ;;
esac
echo "stub gh: unexpected $*" >&2
exit 2
"""
GLAB = """#!/bin/sh
# Stub glab: no network. `ci status` reads green.
case "$1 $2" in
  "ci status") echo "Pipeline passed"; exit 0 ;;
esac
echo "stub glab: unexpected $*" >&2
exit 2
"""
NIT = {"id": "N1", "reviewer": "combined", "severity": "Nit", "scope": "Modules", "summary": "Wording.",
       "triage": "DECLINE", "resolution": "style only"}
MAJOR = {"id": "F1", "reviewer": "combined", "severity": "Major", "scope": "Modules", "summary": "A gap.",
         "triage": "FIX", "resolution": "added the detail", "artifact": "planning.md"}


def stored(project: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((project / "project.json").read_text(encoding="utf-8"))
    return data


def sources(project: Path) -> dict[str, bytes]:
    """The files a refused request must leave alone."""
    return {name: (project / name).read_bytes() for name in ("project.json", "spec.md", "planning.md")
            if (project / name).exists()}


# Under standing consent a gate command must be one the repository names, and the discovery classifies a command
# only when the tool is its program, so the stubs (which run and pass) are executables named after the tool. They
# live outside any repository, in a directory that is removed when the interpreter exits.
STUBS = Path(tempfile.mkdtemp(prefix="gate-stubs-"))
atexit.register(shutil.rmtree, STUBS, ignore_errors=True)


def _stub(name: str) -> str:
    program = STUBS / name
    program.write_text(f"#!{sys.executable}\n", encoding="utf-8")
    program.chmod(0o755)
    return str(program)


LINT = {"id": "lint", "kind": "lint", "argv": [_stub("flake8")]}
TYPES = {"id": "types", "kind": "types", "argv": [_stub("mypy")]}
# `-p` is a weakening option under standing consent, so the documented tests command carries none.
PYTEST = [sys.executable, "-m", "pytest", "-q"]
MARKED = {**PATH_MARKED, "argv": PYTEST}
AGENTS = "```bash\n" + "\n".join(shlex.join(command) for command in (LINT["argv"], TYPES["argv"], PYTEST)) + "\n```\n"


class World:
    """One scratch repository with a bare `origin`, stub `gh` and `glab` first on PATH, and one project.

    `words` is what a step puts where the user's words would go: the user's own words in normal mode, the standing
    form once lightweight is on. Each step method below is one request of the run; `CHAIN` lists them in order.
    """

    def __init__(
        self, root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *, policy: int = 7
    ) -> None:
        self.root, self.capsys, self.counter = root, capsys, 0
        monkeypatch.setattr(lib, "NEW_PROJECT_POLICY", policy)
        monkeypatch.setattr(lib, "NEW_PROJECT_GATES", True)
        monkeypatch.setattr(lib, "GATES_ENFORCED_FROM", "2000-01-01T00:00:00+00:00")
        monkeypatch.setattr(lib, "DELIVERY_GATES_FROM", "2000-01-01T00:00:00+00:00")
        (root / "workspace").mkdir(parents=True)
        self.bin = root / "bin"
        self.bin.mkdir()
        for name, text in (("gh", GH), ("glab", GLAB)):
            (self.bin / name).write_text(text, encoding="utf-8")
            (self.bin / name).chmod(stat.S_IRWXU)
        self.repo = make_repo(root, {**CODE_FILES, "AGENTS.md": AGENTS})
        self.bare = root / "origin.git"
        git(root, "init", "-q", "--bare", "-b", "main", str(self.bare))
        git(self.repo, "remote", "add", "origin", "https://github.com/o/r.git")
        git(self.repo, "config", "remote.origin.pushurl", str(self.bare))
        git(self.repo, "push", "-q", "origin", "main")
        fetched(self.repo)
        self.branch = "npham/2026-12-04-001-lightweight"
        self.worktree = add_worktree(self.repo, "2026-12-04-001", self.branch)
        monkeypatch.setenv("PATH", f"{self.bin}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv("STUB_BARE", str(self.bare))
        monkeypatch.setenv("STUB_BRANCH", self.branch)
        self.project = Path()
        self.words: dict[str, Any] = USER

    # -- entry points ---------------------------------------------------------------------------------------

    def cli(self, *arguments: object) -> tuple[int, Any, str]:
        with patch.object(sys, "argv", ["research-project", *map(str, arguments)]):
            code = manage_workspace.main()
        out, err = self.capsys.readouterr()
        return code, json.loads(out) if out.strip().startswith("{") else out, err

    def start(self, *extra: str) -> dict[str, Any]:
        """`start --create` over the scratch repository; `extra` adds `--mode lightweight --opt-in-text <prompt>`."""
        code, result, err = self.cli(
            "start", "--workspace-root", self.root / "workspace", "--title", "Lightweight run",
            "--working-directory", self.repo, "--tag", "test", "--create", *extra,
        )
        assert code == 0, err
        self.project = Path(result["project_dir"])
        if extra:
            self.words = STANDING
        return dict(result)

    def start_light(self) -> dict[str, Any]:
        return self.start("--mode", "lightweight", "--opt-in-text", PROMPT)

    def flow(self, name: str, /, **fields: Any) -> dict[str, Any]:
        self.counter += 1
        return workflow(self.project, name, request(self.project, f"{name}-{self.counter}", **fields))

    def state(self) -> dict[str, Any]:
        return stored(self.project)

    def lightweight(self) -> bool:
        return lib.project_mode(self.state()) == "lightweight"

    def light(self) -> dict[str, Any]:
        """Turn lightweight on with the prompt (settings with `opt_in_text`) and stand on it from now."""
        result = self.flow("settings", options={"mode": "lightweight"}, opt_in_text=PROMPT)
        self.words = STANDING
        return result

    def turn_off(self) -> dict[str, Any]:
        """Turn the mode off with the user's own words: the next gate needs words again."""
        result = self.flow("settings", options={"mode": "normal"}, confirmation=USER)
        self.words = USER
        return result

    def confirmation(self, **fields: Any) -> dict[str, Any]:
        return {"confirmation": self.words, **fields}

    def digests(self) -> dict[str, str]:
        return {
            "requirements_sha256": lib.document_sha256((self.project / "spec.md").read_text(encoding="utf-8")),
            "planning_sha256": lib.document_sha256((self.project / "planning.md").read_text(encoding="utf-8")),
        }

    # -- goldfish -------------------------------------------------------------------------------------------

    def review(self, target: str, findings: "list[dict[str, Any]] | None" = None, **fields: Any) -> dict[str, Any]:
        opened = self.flow("goldfish", operation="open", target=target, stages=["combined"], **fields)
        close: dict[str, Any] = {
            "operation": "close", "round": opened["round"], "tokens": {opened["document"]: opened["token"]},
            "reports": [{"stage": "combined", "summary": f"read the {target}"}], "findings": findings or [],
        }
        if findings:
            close["confirmation"] = self.words
        return self.flow("goldfish", **close)

    # -- the steps of the run, in order ---------------------------------------------------------------------

    def spec_round(self) -> None:
        fill_spec(self.project)
        (self.project / "planning.md").write_text(PLANNING, encoding="utf-8")
        assert self.review("spec", [NIT])["outcome"] == "accepted"

    def planning_round(self) -> None:
        assert self.review("planning", [MAJOR])["outcome"] == "accepted"

    def confirm(self) -> None:
        """The alignment: the user's words in normal mode (`source`, `response`), `standing` in lightweight."""
        words = dict(self.words)
        self.flow(
            "confirm", kind="alignment", review_id="A1", scope="requirements and design", delivery_target="merged",
            **self.digests(), **words,
        )

    def record_worktree(self) -> None:
        self.flow("worktree", operation="record", path=str(self.worktree), branch=self.branch, **self.confirmation())

    def pull_request(self) -> None:
        self.flow("worktree", operation="pull_request", path=str(self.worktree), host="github", url=URL, number=7,
                  **self.confirmation())

    def version_exemption(self) -> None:
        self.flow("worktree", operation="alpha", path=str(self.worktree), exempt=True,
                  reason="the repository has no version file", **self.confirmation())

    def plan_tasks(self) -> None:
        tasks = [
            {"id": identifier, "name": f"Change {name}", "success_criteria": "the module works",
             "verification": "run the tests", "effect": {"kind": "local_write", "description": f"edit {name}"},
             "outputs": [
                 {"root": "target", "path": f"{name}.py", "required": True},
                 {"root": "target", "path": f"tests/test_{name}.py", "required": True},
             ],
             "spec_refs": ["Objective and audience"]}
            for identifier, name in (("T01", "alpha"), ("T02", "beta"))
        ]
        update_project_data(
            self.project, {"status": "PLANNING", "tasks": tasks}, expected_revision=self.state()["revision"]
        )

    def approve_gates(self) -> None:
        self.flow("gates", operation="approve", commands=[LINT, TYPES, MARKED], **self.confirmation())

    def design_round(self) -> None:
        (self.project / "artifacts").mkdir(exist_ok=True)
        (self.project / "artifacts" / "architecture.md").write_text(DESIGN, encoding="utf-8")
        assert self.review("design")["outcome"] == "accepted"

    def start_task(self, task: str, name: str) -> None:
        """Start a code task and write the worker's change: one covered function in `<name>.py` of the worktree."""
        if git(self.worktree, "status", "--porcelain"):
            # A shared worktree keeps the finished task's work; commit it, so the next task starts from it.
            self.commit("the finished task")
        task_operation(self.project, "start", task, expected_revision=self.state()["revision"])
        code = self.worktree / f"{name}.py"
        code.write_text(code.read_text(encoding="utf-8") + "\n\ndef more():\n    return 3\n", encoding="utf-8")
        test = self.worktree / f"tests/test_{name}.py"
        text = test.read_text(encoding="utf-8").replace(f"import {name[0]}", f"import {name[0]}, more")
        test.write_text(text + "\n\ndef test_more():\n    assert more() == 3\n", encoding="utf-8")

    def gate_run(self, task: str, scope: str) -> dict[str, Any]:
        return workflow(self.project, "gate-run", {"task": task, "scope": scope})

    def ci_read(self, task: str) -> str:
        """The CI read at `task finish`: `gh pr checks` through `record-evidence`, as the persona says."""
        record = lib.record_evidence_result(self.project, task, ["gh", "pr", "checks"])
        assert record.exit_code == 0
        return str(record.record_id)

    def worker(self, task: str) -> None:
        revision = self.state()["revision"]
        intent = self.flow("worker-event", task=task, handle="w1", event="intent", scope="the write scope",
                           observation="started", assignment_revision=revision)
        self.flow("worker-event", task=task, handle="w1", event="completed", scope="the write scope",
                  observation="done", assignment_revision=self.state()["revision"], attempt_id=intent["attempt_id"])

    def decide(self, kind: str, subject: str, choice: str) -> dict[str, Any]:
        return self.flow("decide", by="agent", kind=kind, subject=subject, choice=choice, evidence=["spec.md"],
                         confidence=0.8, proposer="coordinator")

    def finish_task(self, task: str, scope: str) -> dict[str, Any]:
        gate = self.gate_run(task, scope)
        assert gate["passed"] is True and gate["scope"] == scope, gate
        ci = self.ci_read(task)
        self.worker(task)
        if self.lightweight():
            self.decide("task-accept", task, "accept")
        return self.finish_call(task, ci)

    def finish_call(self, task: str, ci: str) -> dict[str, Any]:
        return task_operation(
            self.project, "finish", task, expected_revision=self.state()["revision"], evidence_record_ids=[ci],
            replan="none", replan_reason="the plan still fits",
        )

    def commit(self, message: str = "the modules") -> None:
        git(self.worktree, "add", "-A")
        git(self.worktree, "commit", "-q", "-m", message)

    def diff_round(self) -> dict[str, Any]:
        self.commit()
        return self.review("diff", worktree=str(self.worktree))

    def publish(self) -> str:
        """Push the branch, merge through the stub `gh`, read the PR with `gh pr view`; the merge commit."""
        git(self.worktree, "push", "-q", "origin", self.branch)
        merged = subprocess.run(["gh", "pr", "merge", "7", "--squash"], check=True, capture_output=True, text=True)
        assert "merged" in merged.stdout
        view = subprocess.run(["gh", "pr", "view", "7", "--json", "state,mergeCommit"], check=True,
                              capture_output=True, text=True)
        return str(json.loads(view.stdout)["mergeCommit"]["oid"])

    def record_merge(self, oid: str = "abc123") -> dict[str, Any]:
        return self.flow("worktree", operation="merge", path=str(self.worktree), merge_state="merged",
                         method="squash", evidence=f"gh pr view 7: merged as {oid}",
                         merged_head=git(self.worktree, "rev-parse", "HEAD"), **self.confirmation())

    def merge(self) -> dict[str, Any]:
        return self.record_merge(self.publish())

    def close_worktree(self) -> dict[str, Any]:
        return self.flow("worktree", operation="close", path=str(self.worktree), decision="keep",
                         **self.confirmation())

    def dangerous(self, category: str, action: str, undo: str, evidence: str) -> dict[str, Any]:
        return self.flow("dangerous", category=category, action=action, evidence=evidence, undo=undo)

    def finalize(self) -> dict[str, Any]:
        if self.lightweight():
            self.decide("project-close", "project", "close")
        return self.flow("finalize", reflection=REFLECTION, continuation={"next": "none"})

    def advance(self, until: str) -> None:
        """Run the steps of `CHAIN` before `until`."""
        for name, step in CHAIN:
            if name == until:
                return
            step(self)
        raise AssertionError(f"no step named {until}")

    def finish_run(self, after: str) -> dict[str, Any]:
        """Run every step from `after` on; the last step's result."""
        names = [name for name, _ in CHAIN]
        result: dict[str, Any] = {}
        for _, step in CHAIN[names.index(after) :]:
            result = step(self) or {}
        return result


CHAIN: list[tuple[str, Callable[[World], Any]]] = [
    ("spec-round", World.spec_round),
    ("planning-round", World.planning_round),
    ("confirm", World.confirm),
    ("worktree-record", World.record_worktree),
    ("pull-request", World.pull_request),
    ("version-exemption", World.version_exemption),
    ("plan", World.plan_tasks),
    ("gates-approve", World.approve_gates),
    ("design-round", World.design_round),
    ("t01-start", lambda w: w.start_task("T01", "alpha")),
    ("t01-finish", lambda w: w.finish_task("T01", "changed")),
    ("t02-start", lambda w: w.start_task("T02", "beta")),
    ("t02-finish", lambda w: w.finish_task("T02", "full")),
    ("diff-round", World.diff_round),
    ("merge", World.merge),
    ("worktree-close", World.close_worktree),
    ("finalize", World.finalize),
]
# The steps that carry the user's words (or the standing form) into a record. The two review closes have a test of
# their own: a refused close leaves its round open.
WORD_STEPS = [
    "confirm", "worktree-record", "pull-request", "version-exemption", "gates-approve", "merge", "worktree-close",
]
# Where a project of each status sits in the chain: the step that has not run yet.
PHASES = [("ALIGNING", "confirm"), ("PLANNING", "gates-approve"), ("EXECUTING", "t01-finish"), ("REVIEW", "diff-round")]


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> World:
    return World(tmp_path, monkeypatch, capsys)


def call(world: World, name: str) -> Any:
    return dict(CHAIN)[name](world)


def citations(project: Path) -> tuple[list[str], list[str]]:
    """Every stored confirmation source, from `project.json` and the history documents: (standing, user's own)."""
    found: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            if isinstance(value.get("source"), str) and isinstance(value.get("response"), str):
                found.append(value["source"])
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(stored(project))
    for document in [project / "spec.md", *sorted((project / "reviews").glob("*.md"))]:
        found += re.findall(r"^[Ss]ource: (.+)$", document.read_text(encoding="utf-8"), flags=re.MULTILINE)
    return [item for item in found if item == SOURCE], [item for item in found if item != SOURCE]


@pytest.mark.timeout(50)
def test_a_lightweight_project_runs_from_start_to_done_without_a_stop_for_the_user(world: World) -> None:
    started = world.start_light()
    assert started["opt_in"] == {"opt_in": "optin-1", "replayed": False}
    state = world.state()
    assert (state["status"], state["policy_version"], state["review_risk"]) == ("ALIGNING", 7, "standard")
    assert state["opt_in"]["text"] == PROMPT and lib.project_mode(state) == "lightweight"

    world.advance("t02-start")
    assert world.state()["status"] == "EXECUTING"
    # Last open code task: a `changed` run does not let it finish (R-GATE1); the `full` run does.
    world.start_task("T02", "beta")
    ci = world.ci_read("T02")
    assert world.gate_run("T02", "changed")["scope"] == "changed"
    world.worker("T02")
    world.decide("task-accept", "T02", "accept")
    with pytest.raises(WorkspaceError, match="gate-scope"):
        world.finish_call("T02", ci)
    assert world.gate_run("T02", "full")["scope"] == "full"
    world.finish_call("T02", ci)
    assert [task["status"] for task in world.state()["tasks"]] == ["DONE", "DONE"]

    # No merge before the diff round, and none over a tree the full run did not see.
    with pytest.raises(WorkspaceError, match="goldfish gate 'diff'"):
        world.record_merge()
    assert world.diff_round()["outcome"] == "accepted"
    stray = world.worktree / "stray.py"
    stray.write_text("x = 1\n", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="gate-scope"):
        world.record_merge()
    stray.unlink()
    oid = world.publish()
    push = lib.record_evidence_result(world.project, "T02", ["git", "-C", str(world.worktree), "status", "--short"])
    world.dangerous("publish-external", "Pushed the branch to origin", "git push origin --delete the branch",
                    str(push.record_id))
    world.dangerous("publish-external", "Merged pull request 7 into main with a squash", "Revert the squash commit",
                    world.ci_read("T02"))
    world.record_merge(oid)
    world.close_worktree()
    # No handover before the agent's own project-close decision.
    with pytest.raises(WorkspaceError, match="lightweight mode needs a valid decision"):
        world.flow("finalize", reflection=REFLECTION, continuation={"next": "none"})
    result = world.finalize()

    state = world.state()
    assert state["status"] == "DONE" and lib.validate_project(world.project).valid
    assert len(result["dangerous_actions"]) == 2
    handover = (world.project / "handoff.md").read_text(encoding="utf-8")
    assert "## Dangerous actions" in handover and "Pushed the branch to origin" in handover
    assert "standing optin-1" in handover
    entry = state["worktrees"][0]
    assert entry["merge"]["source"] == SOURCE and entry["closure"]["source"] == SOURCE
    assert entry["pull_request"]["number"] == 7 and entry["version_exemption"]["source"] == SOURCE
    assert state["gates"]["approval"]["source"] == SOURCE
    decisions = state["automated_decisions"]
    assert [item["kind"] for item in decisions] == ["task-accept", "task-accept", "project-close"]
    assert all(item["judged"]["standing"] == "optin-1" and item["confirmation"] is None for item in decisions)
    standing, own = citations(world.project)
    assert own == [] and len(standing) >= 9, "every automatic record cites the opt-in; none holds the user's words"


# --- per-gate controls: the same step without the opt-in is refused --------------------------------------------


@pytest.mark.parametrize("step", WORD_STEPS)
def test_each_gate_refuses_the_standing_form_in_a_normal_copy_and_takes_the_users_words(
    world: World, step: str
) -> None:
    world.start()
    world.advance(step)
    before = sources(world.project)
    world.words = STANDING
    with pytest.raises(WorkspaceError, match=NORMAL_MODE):
        call(world, step)
    assert sources(world.project) == before
    world.words = USER
    call(world, step)
    assert sources(world.project) != before, "the users' own words pass the same gate"


@pytest.mark.parametrize("step", ["confirm", "worktree-record", "gates-approve", "merge", "worktree-close"])
def test_each_gate_needs_the_users_words_again_after_a_turn_off(world: World, step: str) -> None:
    world.start_light()
    world.advance(step)
    turned = world.turn_off()
    assert turned["options"] == {"mode": "normal"}
    state = world.state()
    assert state["mode_counters"]["automated_off"] == 1 and state["opt_in"]["id"] == "optin-1"
    before = sources(world.project)
    world.words = STANDING
    with pytest.raises(WorkspaceError, match=NORMAL_MODE):
        call(world, step)
    assert sources(world.project) == before
    world.words = USER
    call(world, step)
    assert sources(world.project) != before


@pytest.mark.parametrize("light", [False, True], ids=["normal", "turned-off"])
def test_a_goldfish_close_needs_the_users_words_once_the_opt_in_is_gone(world: World, light: bool) -> None:
    (world.start_light if light else world.start)()
    if light:
        world.turn_off()
    fill_spec(world.project)
    opened = world.flow("goldfish", operation="open", target="spec", stages=["combined"])
    close: dict[str, Any] = {
        "operation": "close", "round": opened["round"], "tokens": {opened["document"]: opened["token"]},
        "reports": [{"stage": "combined", "summary": "read the spec"}], "findings": [NIT],
    }
    with pytest.raises(WorkspaceError, match=NORMAL_MODE):
        world.flow("goldfish", **close, confirmation=STANDING)
    assert world.flow("goldfish", **close, confirmation=USER)["outcome"] == "accepted"


@pytest.mark.parametrize("light", [False, True], ids=["normal", "turned-off"])
def test_the_agent_records_no_decision_without_the_opt_in(world: World, light: bool) -> None:
    (world.start_light if light else world.start)()
    if light:
        world.turn_off()
    with pytest.raises(WorkspaceError, match="records the agent's judgment in lightweight mode only"):
        world.decide("project-close", "project", "close")
    assert "automated_decisions" not in world.state()


def test_the_standing_form_is_what_a_lightweight_gate_reads_not_the_prompt_text(world: World) -> None:
    """A lightweight project still refuses a hand-written citation and the wrong opt-in id."""
    world.start_light()
    world.advance("worktree-record")
    forged = {"source": SOURCE, "response": "I stand by the opt-in"}
    with pytest.raises(WorkspaceError, match="a source starting with 'standing:' is written by the tool"):
        world.flow("worktree", operation="record", path=str(world.worktree), branch=world.branch, confirmation=forged)
    with pytest.raises(WorkspaceError, match="standing consent names 'optin-2'"):
        world.flow("worktree", operation="record", path=str(world.worktree), branch=world.branch,
                   confirmation={"standing": "optin-2"})


# --- turn-on in each phase, on a policy-6 project, on a resumed look-alike; turn-off ----------------------------


@pytest.mark.parametrize(("status", "cut"), PHASES, ids=[cut for _, cut in PHASES])
def test_lightweight_turned_on_in_a_phase_finishes_the_project(world: World, status: str, cut: str) -> None:
    world.start()
    world.advance(cut)
    if status == "REVIEW":  # every task is done: the coordinator moves the project to review
        update_project_data(world.project, {"status": "REVIEW"}, expected_revision=world.state()["revision"])
    assert world.state()["status"] == status
    assert world.light()["opt_in"] == "optin-1"
    assert world.lightweight() and world.state()["review_risk"] == "standard"
    world.finish_run(cut)
    state = world.state()
    assert state["status"] == "DONE"
    entry = state["worktrees"][0]
    assert entry["merge"]["source"] == SOURCE and entry["closure"]["source"] == SOURCE
    assert [item["kind"] for item in state["automated_decisions"]][-1] == "project-close"


def test_lightweight_turned_on_for_a_policy_six_project_migrates_it_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = World(tmp_path, monkeypatch, capsys, policy=6)
    world.start()
    assert world.state()["policy_version"] == 6
    world.advance("confirm")
    world.light()
    state = world.state()
    assert (state["policy_version"], lib.project_mode(state)) == (7, "lightweight")
    assert "automated" not in state["options"]
    spec = (world.project / "spec.md").read_text(encoding="utf-8")
    assert "migrate-policy" in spec and f"source: {SOURCE}" in spec
    world.finish_run("confirm")
    assert world.state()["status"] == "DONE"


def test_lightweight_turned_on_by_a_start_that_resumes_a_look_alike(world: World) -> None:
    first = world.start()
    assert lib.project_mode(world.state()) == "normal"
    resumed = world.start_light()
    assert resumed["project_dir"] == first["project_dir"] and resumed["matched"]["project"] == world.project.name
    assert resumed["opt_in"] == {"opt_in": "optin-1", "replayed": False} and world.lightweight()
    assert world.start_light()["opt_in"] == {"opt_in": "optin-1", "replayed": True}
    world.finish_run("spec-round")
    assert world.state()["status"] == "DONE"


def test_a_turn_off_in_the_middle_of_a_run_hands_the_rest_back_to_the_user(world: World) -> None:
    world.start_light()
    world.advance("t01-finish")
    world.turn_off()
    assert not world.lightweight()
    world.finish_run("t01-finish")
    state = world.state()
    assert state["status"] == "DONE"
    entry = state["worktrees"][0]
    assert entry["merge"]["source"] == USER["source"] and entry["closure"]["source"] == USER["source"]
    assert state["mode_counters"]["automated_off"] == 1


# --- the open-Blocker path and the cancel path ----------------------------------------------------------------


@pytest.mark.timeout(40)
def test_a_blocker_still_open_after_the_third_diff_round_merges_and_leaves_one_follow_up(world: World) -> None:
    world.start_light()
    world.advance("diff-round")
    blocker = {"id": "B1", "reviewer": "combined", "severity": "Blocker", "scope": "alpha.py", "summary": "Edge case.",
               "triage": "FIX", "resolution": "tried a fix"}
    world.commit()
    outcomes = []
    for number in range(3):
        opened = world.flow("goldfish", operation="open", target="diff", stages=["combined"],
                            worktree=str(world.worktree))
        git(world.worktree, "commit", "-q", "--allow-empty", "-m", f"attempt {number}")
        outcomes.append(world.flow(
            "goldfish", operation="close", round=opened["round"], tokens={opened["document"]: opened["token"]},
            reports=[{"stage": "combined", "summary": "read the diff"}], findings=[blocker], confirmation=STANDING,
        )["outcome"])
    assert outcomes == ["reaudit-required", "reaudit-required", "accepted-residual"]
    finalized = world.finish_run("merge")
    residuals = [item for item in finalized["follow_up"] if item["kind"] == "residual"]
    assert [item["pointer"].split("#")[-1] for item in residuals] == ["B1"] and "Edge case." in residuals[0]["text"]
    state = world.state()
    assert state["status"] == "DONE" and state["worktrees"][0]["merge"]["source"] == SOURCE
    code, followed, err = world.cli(
        "follow-up", world.project, "--title", "Residual work", "--agreement", "standing:optin-1", "--json"
    )
    assert code == 0, err
    created = Path(followed["project_directory"])
    successor = stored(created)
    assert successor["status"] == "ALIGNING" and successor["predecessor"] == world.project.name
    briefing = (created / "briefing.md").read_text(encoding="utf-8")
    assert f"Follow-up of: {world.project.name}" in briefing and "Edge case." in briefing and "B1" in briefing
    code, _, err = world.cli("follow-up", world.project, "--title", "Again", "--agreement", "standing:optin-1")
    assert code == 1 and "already a follow-up" in err


def test_a_lightweight_cancel_records_a_scope_entry_first_and_sends_its_id(world: World) -> None:
    world.start_light()
    body: dict[str, Any] = {"reason": "the objective is superseded", "continuation": {"next": "none"}}
    with pytest.raises(WorkspaceError, match="needs dangerous_id naming a 'scope' entry"):
        world.flow("cancel", confirmation=STANDING, **body)
    entry = world.dangerous("scope", "Cancel the project: the objective is superseded", "Start a new project",
                            "spec.md")["dangerous"]
    world.flow("cancel", confirmation=STANDING, dangerous_id=entry["id"], **body)
    assert world.state()["status"] == "CANCELLED"


def test_a_cancel_in_a_normal_copy_refuses_the_standing_form(world: World) -> None:
    world.start()
    with pytest.raises(WorkspaceError, match=NORMAL_MODE):
        world.flow("cancel", confirmation=STANDING, reason="the objective is superseded",
                   continuation={"next": "none"})
    assert world.state()["status"] == "ALIGNING"
