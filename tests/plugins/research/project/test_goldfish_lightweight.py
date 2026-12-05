"""Lightweight reviews and the residual follow-up (T06, design 4.7).

Under standing consent the goldfish close takes only FIX on a Blocker or Major (R-GF2), a waiver of spec,
planning or diff is refused (R-GF1), a diff gets three rounds and a re-audit cap of 2, and the residual
follow-up is created with `--agreement standing:<id>` in ALIGNING.
"""

from __future__ import annotations

import itertools
import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import manage_workspace
import pytest
import workspace_goldfish as goldfish
import workspace_lib as lib
from workspace_goldfish import Round, render_marker
from workspace_journal import snapshot
from workspace_lib import WorkspaceError, atomic_write_json, load_json
from workspace_session import update_project_data
from workspace_workflows import workflow

# `ready` is the fixture `done_project` uses; the alias marks the import as a deliberate re-export.
from tests.plugins.research.project.test_follow_up import (
    FOLLOW_UP,
    finalize,
    names,
    reflection,
    tree,
    write_round,
)
from tests.plugins.research.project.test_follow_up import (
    finding as residual,
)
from tests.plugins.research.project.test_follow_up import ready as ready
from tests.plugins.research.project.test_goldfish import (
    CODE_TASK,
    DESIGN_BODY,
    PLANNING_BODY,
    close,
    finding,
    gold,
    open_round,
    refuses,
    report,
    rounds,
)
from tests.plugins.research.project.test_workflow_automation import fill_spec
from tests.plugins.research.project.test_worktrees import (
    add_worktree,
    git,
    load_state,
    make_project,
    make_repository,
    record,
)

PROMPT = "Run this project in lightweight mode, from start to finish, with no questions.\nUse standing consent."
STANDING = {"standing": "optin-1"}
ONE = ("combined",)
LADDER = ("comprehension", "design-critic", "zoom-out", "readiness")
FILES = itertools.count(1)
USER = {"source": "user reply in the test", "response": "Go on"}


def _stored(project: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((project / "project.json").read_text(encoding="utf-8"))
    return data


def opt_in(project: Path) -> None:
    workflow(
        project,
        "settings",
        {
            "id": "opt-in",
            "expected_revision": _stored(project)["revision"],
            "tokens": {"spec": snapshot(project / "spec.md")[1]},
            "options": {"mode": "lightweight"},
            "opt_in_text": PROMPT,
        },
    )


@pytest.fixture
def normal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A policy-7 project in normal mode with a code task, a worktree and the three documents."""
    monkeypatch.setattr(lib, "NEW_PROJECT_POLICY", 7)
    repository = make_repository(tmp_path)
    path = make_project(tmp_path, repository)
    stored = _stored(path)
    assert stored["policy_version"] == 7
    (path / "project.json").write_text(json.dumps({**stored, "delivery_target": "local"}), encoding="utf-8")
    record(path, add_worktree(repository))
    fill_spec(path)
    update_project_data(
        path,
        {"tasks": [{**CODE_TASK, "spec_refs": ["Objective and audience"]}]},
        expected_revision=load_state(path)["revision"],
    )
    (path / "planning.md").write_text(PLANNING_BODY, encoding="utf-8")
    (path / "artifacts").mkdir(exist_ok=True)
    (path / "artifacts" / "architecture.md").write_text(DESIGN_BODY, encoding="utf-8")
    return path


@pytest.fixture
def light(normal: Path) -> Path:
    opt_in(normal)
    assert lib.project_mode(_stored(normal)) == "lightweight"
    return normal


@pytest.fixture
def worktree(normal: Path) -> Path:
    return Path(load_state(normal)["worktrees"][0]["path"])


def commit(worktree: Path) -> None:
    (worktree / f"change-{next(FILES)}.txt").write_text("x\n", encoding="utf-8")
    git(worktree, "add", ".")
    git(worktree, "commit", "-q", "-m", "fix")


def open_diff(project: Path, worktree: Path) -> dict[str, Any]:
    return open_round(project, "diff", ONE, worktree=str(worktree))


# --- R-GF2: under standing consent only FIX on a Blocker or Major -----------------------------------------


@pytest.mark.parametrize("target", ["spec", "planning"])
@pytest.mark.parametrize("severity", ["Blocker", "Major"])
@pytest.mark.parametrize("triage", ["CONTEST", "ESCALATE"])
def test_standing_consent_refuses_contest_and_escalate_on_a_blocker_or_major(
    light: Path, target: str, severity: str, triage: str
) -> None:
    opened = open_round(light, target, ONE)
    before = [item.outcome for item in rounds(light)]
    with pytest.raises(WorkspaceError, match=r"standing consent.*only FIX"):
        close(light, opened, [finding("F1", severity, triage)], reports=report(ONE), confirmation=STANDING)
    assert [item.outcome for item in rounds(light)] == before == ["open"]


def test_the_refusal_names_the_finding(light: Path) -> None:
    opened = open_round(light, "spec", ONE)
    with pytest.raises(WorkspaceError, match="finding F7"):
        close(light, opened, [finding("F7", "Major", "CONTEST")], reports=report(ONE), confirmation=STANDING)


def test_standing_consent_still_takes_a_fix_and_a_declined_nit(light: Path) -> None:
    opened = open_round(light, "spec", ONE)
    nit = finding("N1", "Nit", "DECLINE")
    closed = close(light, opened, [nit], reports=report(ONE), confirmation=STANDING)
    assert closed["outcome"] == "accepted"
    again = open_round(light, "planning", ONE)
    contested_nit = finding("N2", "Nit", "CONTEST")
    assert close(light, again, [contested_nit], reports=report(ONE), confirmation=STANDING)["outcome"] == "accepted"


def test_the_user_s_own_words_still_allow_a_contest(light: Path) -> None:
    opened = open_round(light, "spec", ONE)
    closed = close(light, opened, [finding("F1", "Major", "CONTEST")], reports=report(ONE), confirmation=USER)
    assert closed["outcome"] == "accepted"


def test_a_contest_in_normal_mode_is_not_touched(normal: Path) -> None:
    opened = open_round(normal, "spec", ONE)
    closed = close(normal, opened, [finding("F1", "Major", "CONTEST")], reports=report(ONE), confirmation=USER)
    assert closed["outcome"] == "accepted"


def test_findings_that_are_not_a_list_fall_through_to_the_usual_refusal(light: Path) -> None:
    opened = open_round(light, "spec", ONE)
    with pytest.raises(WorkspaceError, match="finding"):
        close(light, opened, "nonsense", reports=report(ONE), confirmation=STANDING)
    with pytest.raises(WorkspaceError, match="finding"):
        close(light, opened, ["nonsense"], reports=report(ONE), confirmation=STANDING)


# --- R-GF1: no waiver of spec, planning or diff ---------------------------------------------------------------


@pytest.mark.parametrize("target", ["spec", "planning", "diff"])
def test_a_waiver_of_spec_planning_or_diff_is_refused_in_lightweight(light: Path, worktree: Path, target: str) -> None:
    extra = {"worktree": str(worktree)} if target == "diff" else {}
    for confirmation in (STANDING, USER, None):
        fields: dict[str, Any] = {"operation": "waive", "target": target, "reason": "no fresh agent", **extra}
        if confirmation is not None:
            fields["confirmation"] = confirmation
        refuses(light, "lightweight mode refuses a waiver", **fields)


def test_a_design_waiver_with_a_reason_and_standing_consent_is_allowed(light: Path) -> None:
    result = gold(light, operation="waive", target="design", reason="the user's own design", confirmation=STANDING)
    assert result["outcome"] == "waived"
    text = (light / f"{result['document']}.md").read_text(encoding="utf-8")
    assert "Source: standing:optin-1" in text


def test_a_waiver_in_normal_mode_is_not_touched(normal: Path) -> None:
    result = gold(normal, operation="waive", target="spec", reason="no agent", confirmation=USER)
    assert result["outcome"] == "waived"


def test_other_operations_are_not_waivers(light: Path) -> None:
    assert open_round(light, "spec", ONE)["round"] == 1


# --- the diff cap -----------------------------------------------------------------------------------------------


def reaudit_chain(project: Path, worktree: Path, depth: int) -> dict[str, Any]:
    """Close diff rounds with a Major FIX on a changed target until the round at `depth`; the last close."""
    last: dict[str, Any] = {}
    for _ in range(depth + 1):
        opened = open_diff(project, worktree)
        commit(worktree)
        last = close(project, opened, [finding("F1", "Major", "FIX")], reports=report(ONE), confirmation=STANDING)
    return last


def test_a_first_diff_round_asks_for_a_re_audit(light: Path, worktree: Path) -> None:
    assert reaudit_chain(light, worktree, 0)["outcome"] == "reaudit-required"


def test_the_second_diff_round_with_a_decisive_fix_is_capped_to_another_re_audit(light: Path, worktree: Path) -> None:
    assert reaudit_chain(light, worktree, 1)["outcome"] == "reaudit-required"
    assert [item.outcome for item in rounds(light)] == ["reaudit-required", "reaudit-required"]


def test_the_third_diff_round_closes_accepted_residual(light: Path, worktree: Path) -> None:
    closed = reaudit_chain(light, worktree, 2)
    assert closed["outcome"] == "accepted-residual"
    assert [item.reaudit_of for item in rounds(light)] == [None, 1, 2]
    with pytest.raises(WorkspaceError, match="already closed"):
        close(light, {"round": 3, "document": "reviews/goldfish_03", "token": "x"}, [], reports=report(ONE))


def test_the_cap_follows_a_changed_target_with_a_decisive_finding_that_was_contested(
    light: Path, worktree: Path
) -> None:
    reaudit_chain(light, worktree, 0)
    opened = open_diff(light, worktree)
    commit(worktree)
    findings = [finding("F1", "Major", "CONTEST"), finding("N1", "Nit", "FIX")]
    closed = close(light, opened, findings, reports=report(ONE), confirmation=USER)
    assert closed["outcome"] == "reaudit-required"


def test_a_second_round_without_a_decisive_finding_is_accepted(light: Path, worktree: Path) -> None:
    reaudit_chain(light, worktree, 0)
    opened = open_diff(light, worktree)
    closed = close(light, opened, [finding("N1", "Nit", "DECLINE")], reports=report(ONE), confirmation=STANDING)
    assert closed["outcome"] == "accepted"


def test_the_validation_refusal_comes_before_the_cap(light: Path, worktree: Path) -> None:
    reaudit_chain(light, worktree, 0)
    opened = open_diff(light, worktree)
    commit(worktree)
    with pytest.raises(WorkspaceError, match="needs the user's confirmation"):
        close(light, opened, [finding("F1", "Major", "FIX")], reports=report(ONE))
    assert rounds(light)[-1].outcome == "open"
    with pytest.raises(WorkspaceError, match="at least one finding must be a FIX"):
        close(light, opened, [finding("N1", "Nit", "DECLINE")], reports=report(ONE), confirmation=STANDING)
    assert rounds(light)[-1].outcome == "open"


def test_normal_mode_keeps_the_re_audit_cap_of_one(normal: Path, worktree: Path) -> None:
    opened = open_diff(normal, worktree)
    commit(worktree)
    first = close(normal, opened, [finding("F1", "Major", "FIX")], reports=report(ONE), confirmation=USER)
    assert first["outcome"] == "reaudit-required"
    opened = open_diff(normal, worktree)
    commit(worktree)
    second = close(normal, opened, [finding("F1", "Major", "FIX")], reports=report(ONE), confirmation=USER)
    assert second["outcome"] == "accepted-residual"


def test_a_lightweight_spec_round_keeps_the_cap_of_one(light: Path) -> None:
    opened = open_round(light, "spec", ONE)
    first = close(light, opened, [finding("F1", "Blocker", "FIX", artifact="spec.md")], reports=report(ONE))
    assert first["outcome"] == "reaudit-required"
    opened = open_round(light, "spec", ONE)
    second = close(
        light,
        opened,
        [finding("F1", "Blocker", "FIX", artifact="spec.md")],
        reports=report(ONE),
        confirmation=STANDING,
    )
    assert second["outcome"] == "accepted-residual"


def write_chain(project: Path, links: "list[int | None]") -> Round:
    """Round files 1..n of one diff series whose `reaudit_of` values are `links`; the last round."""
    (project / "reviews").mkdir(exist_ok=True)
    last = None
    for number, link in enumerate(links, start=1):
        last = Round(number, "diff", "/w", False, "a" * 64, "b" * 64, "reaudit-required", ONE, link, None)
        (project / f"reviews/goldfish_{number:02d}.md").write_text(render_marker(last) + "\n", encoding="utf-8")
    assert last is not None
    return last


@pytest.mark.parametrize(
    ("links", "depth"),
    [([None], 0), ([None, 1], 1), ([None, 1, 2], 2), ([None, 7], 1), ([5], 1), ([None, 2, 2], 1), ([None, 1, 2, 3], 2)],
)
def test_the_depth_follows_reaudit_of_and_a_broken_chain_counts_as_one(
    tmp_path: Path, links: "list[int | None]", depth: int
) -> None:
    project = tmp_path / "p"
    project.mkdir()
    assert goldfish.reaudit_depth(project, write_chain(project, links)) == depth


# --- a round open at turn-on --------------------------------------------------------------------------------------


def test_a_round_open_at_turn_on_closes_under_the_rules_at_its_close(normal: Path, worktree: Path) -> None:
    token = snapshot(normal / "spec.md")[1]
    workflow(
        normal,
        "settings",
        {
            "id": "high",
            "expected_revision": _stored(normal)["revision"],
            "tokens": {"spec": token},
            "confirmation": USER,
            "review_risk": "high",
        },
    )
    opened = open_round(normal, "diff", LADDER, worktree=str(worktree))
    opt_in(normal)
    assert _stored(normal)["review_risk"] == "standard"
    commit(worktree)
    closed = close(normal, opened, [finding("F1", "Major", "FIX")], reports=report(LADDER), confirmation=STANDING)
    assert closed["outcome"] == "reaudit-required"
    opened = open_diff(normal, worktree)
    commit(worktree)
    second = close(normal, opened, [finding("F1", "Major", "FIX")], reports=report(ONE), confirmation=STANDING)
    assert second["outcome"] == "reaudit-required", "the cap counts the round opened before the turn-on"
    assert [item.reaudit_of for item in rounds(normal)] == [None, 1]


# --- the advisory ------------------------------------------------------------------------------------------------


def fake_rounds(count: int, target: str = "spec") -> "list[Round]":
    return [Round(n, target, None, False, "a" * 64, "b" * 64, "accepted", ONE, None, None) for n in range(1, count + 1)]


def test_the_advisory_says_the_standing_consent_answers_it_in_lightweight() -> None:
    plain = goldfish.round_count_advisory(fake_rounds(4), "spec", None)
    light = goldfish.round_count_advisory(fake_rounds(4), "spec", None, lightweight=True)
    assert plain == ["round 5 on spec: from round 5 ask the user whether to stop at accepted-residual"]
    assert len(light) == 1 and light[0].startswith("round 5 on spec: from round 5 ")
    assert "standing consent" in light[0] and "ask the user" not in light[0]
    assert goldfish.round_count_advisory(fake_rounds(3), "spec", None, lightweight=True) == []


def test_the_advisory_names_the_worktree_in_lightweight() -> None:
    rounds_ = [Round(n, "diff", "/w", False, "a" * 64, "b" * 64, "accepted", ONE, None, None) for n in range(1, 8)]
    [text] = goldfish.round_count_advisory(rounds_, "diff", "/w", lightweight=True)
    assert text.startswith("round 8 on diff, worktree /w:") and "standing consent" in text


def test_open_round_warns_in_lightweight_from_the_fifth_spec_round(light: Path) -> None:
    for _ in range(4):
        close(light, open_round(light, "spec", ONE), [], reports=report(ONE))
    fifth = open_round(light, "spec", ONE)
    assert len(fifth["warnings"]) == 1 and "standing consent" in fifth["warnings"][0]


# --- the residual follow-up ---------------------------------------------------------------------------------------


@pytest.fixture
def done_project(request: pytest.FixtureRequest) -> Path:
    """A finished project with one residual Major, as `finalize` leaves it."""
    finished: Path = request.getfixturevalue("ready")
    write_round(finished, 1, "accepted-residual", [residual("r1", "Major", "ESCALATE", summary="Left standing.")])
    finalize(finished, reflection(FOLLOW_UP))
    assert load_json(finished / "project.json")["status"] == "DONE"
    return finished


def lightweight_source(project: Path) -> Path:
    state = load_json(project / "project.json")
    state["policy_version"] = 7
    state["options"] = {"mode": "lightweight"}
    text = PROMPT
    import hashlib

    state["opt_in"] = {
        "id": "optin-1",
        "text": text,
        "sha256": hashlib.sha256(text.encode()).hexdigest(),
        "recorded_at": "2026-12-04T10:00:00+01:00",
        "revision": 0,
    }
    atomic_write_json(project / "project.json", state)
    return project


def sources(project: Path) -> "dict[str, bytes]":
    """The project's files, leaving out the command's own invocation log."""
    return {name: data for name, data in tree(project).items() if name != "invocations.jsonl"}


def _manage(*arguments: Any) -> int:
    with patch.object(sys, "argv", ["manage", *[str(argument) for argument in arguments]]):
        return manage_workspace.main()


def test_a_standing_follow_up_starts_in_aligning_and_carries_the_residual(
    done_project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lightweight_source(done_project)
    before = sources(done_project)
    code = _manage("follow-up", done_project, "--title", "Residual work", "--agreement", "standing:optin-1", "--json")
    assert code == 0
    result = json.loads(capsys.readouterr().out)
    created = Path(result["project_directory"])
    state = load_json(created / "project.json")
    assert state["status"] == "ALIGNING" and state["tasks"] == [] and state["predecessor"] == done_project.name
    assert sources(done_project) == before
    briefing = (created / "briefing.md").read_text(encoding="utf-8")
    assert "Left standing." in briefing and f"Follow-up of: {done_project.name}" in briefing
    spec = (created / "spec.md").read_text(encoding="utf-8")
    assert "standing consent of opt-in optin-1" in spec and "no new user words" in spec


def test_a_second_standing_follow_up_is_refused(done_project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    lightweight_source(done_project)
    assert _manage("follow-up", done_project, "--title", "First", "--agreement", "standing:optin-1") == 0
    capsys.readouterr()
    code = _manage("follow-up", done_project, "--title", "Second", "--agreement", "standing:optin-1")
    assert code == 1 and "already a follow-up" in capsys.readouterr().err
    assert len(names(done_project.parent)) == 2


@pytest.mark.parametrize(
    ("agreement", "message"),
    [
        ("standing:optin-2", "names 'optin-2', but its opt-in is 'optin-1'"),
        ("standing:", "names ''"),
    ],
)
def test_a_standing_follow_up_cites_the_current_opt_in(
    done_project: Path, capsys: pytest.CaptureFixture[str], agreement: str, message: str
) -> None:
    lightweight_source(done_project)
    assert _manage("follow-up", done_project, "--title", "Wrong id", "--agreement", agreement) == 1
    assert message in capsys.readouterr().err
    assert names(done_project.parent) == [done_project.name]


def test_a_standing_follow_up_of_a_normal_project_is_refused(
    done_project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _manage("follow-up", done_project, "--title", "Normal", "--agreement", "standing:optin-1") == 1
    assert "standing consent needs options.mode lightweight" in capsys.readouterr().err
    assert names(done_project.parent) == [done_project.name]


def test_a_standing_follow_up_of_a_project_without_a_project_file_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "2026-01-01-001"
    assert _manage("follow-up", source, "--title", "Gone", "--agreement", "standing:optin-1") == 1
    assert "needs the source project's project.json to check the opt-in" in capsys.readouterr().err
    assert not (tmp_path / "2026-01-01-002").exists() and not source.exists()


def test_a_follow_up_with_words_of_a_missing_project_keeps_the_usual_refusal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _manage("follow-up", tmp_path / "2026-01-01-001", "--title", "Gone", "--agreement", "Yes") == 1
    assert "follow-up refused:" in capsys.readouterr().err


def test_words_that_only_mention_standing_are_an_ordinary_agreement(
    done_project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        _manage("follow-up", done_project, "--title", "Words", "--agreement", "Yes, with standing:optin-1 in mind") == 0
    )
    assert capsys.readouterr().out.strip().startswith(str(done_project.parent))


# --- the standing-closed accepted-residual round (T15, decision r3-open-blocker) ----------------------------------


STANDING_SOURCE = "standing:optin-1"


def confirmed_round(project: Path, lines: "list[str]", source: str = STANDING_SOURCE, number: int = 1) -> None:
    """A round file whose close carried a confirmation, as `close_round` writes it."""
    write_round(project, number, "accepted-residual", lines)
    path = project / f"reviews/goldfish_{number:02d}.md"
    section = goldfish._confirmation_lines({"source": source, "response": "Go on"})
    path.write_text(path.read_text(encoding="utf-8") + "\n".join(["", *section, ""]), encoding="utf-8")


def test_a_standing_closed_round_carries_every_blocker_and_major_whatever_its_triage(light: Path) -> None:
    confirmed_round(light, [
        residual("b1", "Blocker", "FIX", summary="Still open after the cap."),
        residual("m1", "Major", "FIX", summary="Also open."),
        residual("m2", "Major", "ESCALATE", summary="Escalated."),
    ])
    items = goldfish.residual_findings(light)
    assert [item["pointer"] for item in items] == [f"reviews/goldfish_01.md#{name}" for name in ("b1", "m1", "m2")]
    assert all(item["kind"] == "residual" for item in items)
    assert "Still open after the cap." in items[0]["text"] and "b1" in items[0]["text"]


def test_a_standing_closed_round_does_not_carry_nits(light: Path) -> None:
    confirmed_round(light, [
        residual("n1", "Nit", "FIX"),
        residual("n2", "Nit", "DECLINE"),
        residual("b1", "Blocker", "FIX"),
    ])
    assert [item["pointer"] for item in goldfish.residual_findings(light)] == ["reviews/goldfish_01.md#b1"]


def test_a_round_closed_with_the_users_words_keeps_the_old_rule(light: Path) -> None:
    confirmed_round(light, [
        residual("b1", "Blocker", "FIX"),
        residual("m1", "Major", "ESCALATE"),
    ], source="user reply in the test")
    assert [item["pointer"] for item in goldfish.residual_findings(light)] == ["reviews/goldfish_01.md#m1"]


def test_a_round_without_a_confirmation_keeps_the_old_rule(light: Path) -> None:
    write_round(light, 1, "accepted-residual", [residual("b1", "Blocker", "FIX"), residual("m1", "Major", "CONTEST")])
    assert [item["pointer"] for item in goldfish.residual_findings(light)] == ["reviews/goldfish_01.md#m1"]


def test_a_summary_that_quotes_the_standing_source_does_not_make_a_round_standing(light: Path) -> None:
    confirmed_round(
        light,
        [residual("b1", "Blocker", "FIX", summary="Source: standing:optin-1 ## Confirmation")],
        source="user reply in the test",
    )
    assert goldfish.residual_findings(light) == []


def test_a_standing_source_only_counts_inside_the_confirmation_section(light: Path) -> None:
    confirmed_round(light, [residual("b1", "Blocker", "FIX")], source="user reply in the test")
    path = light / "reviews/goldfish_01.md"
    path.write_text(path.read_text(encoding="utf-8") + "\n## Notes\n\nSource: standing:optin-1\n", encoding="utf-8")
    assert goldfish.residual_findings(light) == []


def test_a_standing_closed_round_still_fails_closed_on_lines_it_cannot_read(light: Path) -> None:
    confirmed_round(light, [
        residual("b1", "Blocker", "FIX"),
        "A paragraph that is not a finding line.",
    ])
    items = goldfish.residual_findings(light)
    assert [item["pointer"] for item in items] == ["reviews/goldfish_01.md#b1", "reviews/goldfish_01.md"]
    assert "1 line" in items[1]["text"]


def test_a_standing_closed_round_with_hostile_text_is_still_carried(light: Path) -> None:
    confirmed_round(light, [
        residual("quote", "Major", "FIX", summary="It said Triage: ESCALATE. here."),
        residual("amb", "Nit", "DECLINE", scope="has, Blocker, inside"),
    ])
    pointers = [item["pointer"] for item in goldfish.residual_findings(light)]
    assert pointers == ["reviews/goldfish_01.md#quote", "reviews/goldfish_01.md#amb"]


def test_the_follow_up_briefing_holds_the_text_of_a_standing_closed_fix_blocker(
    done_project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    confirmed_round(done_project, [residual("b9", "Blocker", "FIX", summary="Blocker left at the cap.")], number=2)
    lightweight_source(done_project)
    code = _manage("follow-up", done_project, "--title", "Residual work", "--agreement", "standing:optin-1", "--json")
    assert code == 0
    created = Path(json.loads(capsys.readouterr().out)["project_directory"])
    briefing = (created / "briefing.md").read_text(encoding="utf-8")
    assert "Blocker left at the cap." in briefing and "b9" in briefing
