"""Worker packets (catalogue entry T08, design section 5): what a host session is told.

The fresh branch packet supplies the objective, the checkpoint, its verified artifact manifest, the
constraints, the evaluator contract, the score stage, the budget and the submission interface. It
omits any previous transcript, recommended next move or assigned strategy. The recovery packet
resumes the same branch: its own working tip, session id, artifacts, remaining budget and, after a
question, the operator's answer. The round packet (T10) is the fresh packet of a round's branch: it
names the round, not the attempt or branch, and gives the round's equal per-branch allocation, so
every branch of a round starts from the same text (`packet-v2` added it). The active overlay may
append text and choose the handoff format.
"""

from typing import Any

# Bumped whenever the fresh or recovery packet text changes, so a frozen contract names its packet.
PROMPT_VERSION = "packet-v2"

INTERFACE = """\
## Submission interface

Work only in this directory and commit your change. Use only these commands:

- `"$AUTORESEARCH_BIN" status`: your attempt, the leader and your budget.
- `"$AUTORESEARCH_BIN" dev-score`: score the working tree on development inputs (not authoritative).
- `"$AUTORESEARCH_BIN" submit --hypothesis "<why it should help>"`: submit the committed HEAD.
- `"$AUTORESEARCH_BIN" ask --question "<question>"`: stop and ask the operator.

A successful exit is not a submission: only `submit` hands work to the evaluator, which decides."""


def _checkpoint(state: dict[str, Any], attempt: dict[str, Any]) -> list[str]:
    leader = state.get("leader")
    source = "baseline" if leader is None or leader.get("submission") is None else leader["submission"]
    lines = [f"- Checkpoint: `{attempt['parent_commit']}` (leader: {source})"]
    if leader is not None:
        lines.append(f"- Leader score: {leader.get('score')} ({leader.get('stage')})")
    return lines


def _manifest(state: dict[str, Any]) -> list[str]:
    leader = state.get("leader") or {}
    submission = state["submissions"].get(leader.get("submission") or "", {})
    artifacts = submission.get("artifacts") or []
    if not artifacts:
        return ["- Verified artifacts: no artifacts beyond the commit"]
    return ["- Verified artifacts:", *(f"  - `{item['path']}` sha256 `{item['sha256']}`" for item in artifacts)]


def _constraints(resolved: dict[str, Any], full: bool) -> list[str]:
    paths = ", ".join(f"`{path}`" for path in resolved["mutable_paths"])
    protected = ", ".join(f"`{path}`" for path in resolved["resolution"]["protected_paths"])
    lines = [
        f"- Change only: {paths}",
        f"- Never change: {protected}",
        f"- Submissions per attempt: {resolved['search']['max_submissions_per_attempt']}",
    ]
    if full:
        lines.append(f"- allow_symlinks: {resolved['allow_symlinks']}")
        lines.append(f"- allow_mode_changes: {resolved['allow_mode_changes']}")
    return lines


def _evaluator(resolved: dict[str, Any]) -> list[str]:
    evaluation = resolved["evaluation"]
    stage = "development, then paired confirmation" if evaluation["mode"] == "paired-latency" else "development"
    return [
        f"- Profile: {resolved['resolution']['profile']['name']} ({evaluation['mode']})",
        f"- Metric: {evaluation['metric']} ({evaluation['direction']} is better), minimum gain"
        f" {evaluation['minimum_gain']}",
        f"- Required checks: {', '.join(resolved['required_checks']) or 'none'}",
        f"- Workload: {evaluation['search_workload']}",
        f"- Score stage: {stage}",
    ]


def _budget(state: dict[str, Any], resolved: dict[str, Any], attempt: dict[str, Any]) -> list[str]:
    reservation = attempt["reservation"]
    trials = resolved["budget"]["max_trials"]
    used = state["budget"]["reserved"]["trials"]
    return [
        f"- This attempt: {reservation['tokens']} tokens, {reservation['seconds']:g} seconds",
        f"- Trials: {'unlimited' if trials is None else f'{used} of {trials}'} reserved",
    ]


def _render(title: str, sections: list[tuple[str, list[str]]], overlay: dict[str, Any]) -> str:
    parts = [title, ""]
    for heading, lines in sections:
        parts += [f"## {heading}", "", *lines, ""]
    parts.append(INTERFACE)
    append = (overlay.get("prompt") or {}).get("append")
    if append:
        parts += ["", append]
    return "\n".join(parts) + "\n"


def _sections(state: dict[str, Any], resolved: dict[str, Any], attempt: dict[str, Any], overlay: dict) -> list:
    full = (overlay.get("handoff") or {}).get("format") == "full"
    return [
        ("Objective", [resolved["objective"]]),
        ("Checkpoint", _checkpoint(state, attempt) + _manifest(state)),
        ("Constraints", _constraints(resolved, full)),
        ("Evaluator contract", _evaluator(resolved)),
        ("Budget", _budget(state, resolved, attempt)),
    ]


def fresh_packet(state: dict[str, Any], resolved: dict[str, Any], attempt: dict[str, Any], overlay: dict) -> str:
    """The fresh branch packet: no transcript, no recommended move, no strategy."""
    title = f"# Autoresearch attempt {attempt['attempt']} on branch {attempt['branch']}"
    return _render(title, _sections(state, resolved, attempt, overlay), overlay)


def recovery_packet(
    state: dict[str, Any], resolved: dict[str, Any], attempt: dict[str, Any], overlay: dict, *, answer: str | None
) -> str:
    """The recovery packet: the same branch resumes from its own tip and session."""
    branch = state["branches"].get(attempt["branch"], {})
    recovery = [
        f"- Working tip: `{branch.get('blocked_tip') or branch.get('tip') or attempt['parent_commit']}`",
        f"- Session: {attempt.get('session_id')}",
    ]
    if answer is not None:
        recovery += [f"- Your question: {branch.get('question')}", f"- Operator answer: {answer}"]
    title = f"# Autoresearch attempt {attempt['attempt']} on branch {attempt['branch']} (Recovery)"
    return _render(title, [("Recovery", recovery), *_sections(state, resolved, attempt, overlay)], overlay)


def round_packet(
    state: dict[str, Any], resolved: dict[str, Any], attempt: dict[str, Any], overlay: dict, round: dict[str, Any]
) -> str:
    """The round's branch packet: identical for every branch that starts from the round's parent."""
    allocation = round["allocation"]
    budget = [
        f"- Each branch of this round: {allocation['tokens']} tokens, {allocation['trials']} trial(s),"
        f" {allocation['seconds']:g} seconds",
        f"- Branches: {round['width']}, from the same checkpoint; submit before the cutoff",
    ]
    sections = [*_sections(state, resolved, attempt, overlay)[:-1], ("Budget", budget)]
    return _render(f"# Autoresearch round {round['id']} branch", sections, overlay)
