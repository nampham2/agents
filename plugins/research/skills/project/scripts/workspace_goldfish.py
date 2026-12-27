"""Goldfish review rounds: one fresh-reader review of one target, kept as a managed document.

A round is `reviews/goldfish_NN.md`. Its first line is a JSON marker the tool writes; the rest is
the consolidated report the tool renders from the coordinator's input. The tool computes the
version a round covers and the outcome it reaches. The coordinator supplies reports, findings and
the user's words, never a version or an outcome. A hand-written file at the managed path is trusted
(the tool proves that its own code path ran, as a confirmation does), which is a stated limit.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeAlias

import workspace_lib
from workspace_context import worktree_observation
from workspace_fields import FINDING_FIELDS, FINDING_REQUIRED, NESTED_INPUTS, OPERATION_FIELDS, OPERATION_REQUIRED
from workspace_journal import document_path, list_input, object_input, snapshot, string_input
from workspace_lib import (
    DESIGN_DOCUMENT,
    DESIGN_HEADING,
    DESIGN_STATUS_SECTION,
    PROPOSAL_MARKER,
    WorkspaceError,
    at_or_after,
    document_sha256,
    planning_path,
    proposal_digest,
    read_text,
    recorded_root_paths,
    writes_target_code,
)
from workspace_occupancy import _query
from workspace_optin import STANDING_PREFIX, PreRule

TARGETS = ("spec", "planning", "design", "diff")
STAGES = ("comprehension", "design-critic", "zoom-out", "readiness", "combined")
# Targets whose rounds need only the combined stage and whose outcome turns on Blockers alone.
LIGHT_TARGETS = ("spec", "planning")
# From this policy one round reviews spec and planning: the planning round carries both versions and the
# design round is off the default path (opened only on request). Below it every target keeps its own round.
COMBINED_POLICY = 8
PAIR_SEPARATOR = ":"
OUTCOMES = ("open", "accepted", "accepted-residual", "reaudit-required", "waived")
PASSING = frozenset({"accepted", "accepted-residual", "waived"})
SEVERITIES = ("Blocker", "Major", "Nit")
TRIAGES = ("FIX", "CONTEST", "ESCALATE", "DECLINE")
OPERATIONS = ("open", "close", "waive", "amend")
AMEND_KINDS = ("editorial", "reviewer-requested")
LADDER = ("comprehension", "design-critic", "zoom-out", "readiness")
ROUND_FILE = re.compile(r"goldfish_([0-9]{2}|[1-9][0-9]{2,})\.md")
MARKER = re.compile(r"<!-- research-goldfish (\{.*\}) -->")
COMMIT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
MARKER_KEYS = frozenset(
    {"target", "worktree", "pinned", "reviewed", "resolved", "outcome", "stages", "reaudit_of", "delta_of"}
)
UNIVERSAL = frozenset({"id", "expected_revision", "tokens"})
# What an operation hands back: the documents to write, and the result to return.
Written: TypeAlias = "tuple[dict[str, str], dict[str, Any]]"


@dataclass(frozen=True)
class Round:
    number: int
    target: str
    worktree: "str | None"
    pinned: bool
    reviewed: str
    resolved: "str | None"
    outcome: str
    stages: "tuple[str, ...]"
    reaudit_of: "int | None"
    delta_of: "int | None"

    @property
    def key(self) -> "tuple[str, str | None]":
        return (self.target, self.worktree)


def round_name(number: int) -> str:
    return f"reviews/goldfish_{number:02d}"


def render_marker(round_: Round) -> str:
    data = {
        "target": round_.target,
        "worktree": round_.worktree,
        "pinned": round_.pinned,
        "reviewed": round_.reviewed,
        "resolved": round_.resolved,
        "outcome": round_.outcome,
        "stages": list(round_.stages),
        "reaudit_of": round_.reaudit_of,
        "delta_of": round_.delta_of,
    }
    return f"<!-- research-goldfish {json.dumps(data, separators=(',', ':'))} -->"


def _optional_number(value: object) -> bool:
    return value is None or (type(value) is int and value > 0)


def parse_round(number: int, text: str) -> "Round | None":
    """The round a document records, or None when its first line is not a well-formed marker."""
    match = MARKER.fullmatch(text.split("\n", 1)[0].rstrip("\r"))
    if match is None:
        return None
    try:
        data = json.loads(match.group(1))
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or set(data) != MARKER_KEYS:
        return None
    stages = data["stages"]
    valid = (
        data["target"] in TARGETS
        and data["outcome"] in OUTCOMES
        and type(data["pinned"]) is bool
        and isinstance(data["reviewed"], str)
        and (data["resolved"] is None or isinstance(data["resolved"], str))
        and (data["worktree"] is None or isinstance(data["worktree"], str))
        and isinstance(stages, list)
        and all(stage in STAGES for stage in stages)
        and _optional_number(data["reaudit_of"])
        and _optional_number(data["delta_of"])
    )
    if not valid:
        return None
    return Round(
        number, data["target"], data["worktree"], data["pinned"], data["reviewed"], data["resolved"],
        data["outcome"], tuple(stages), data["reaudit_of"], data["delta_of"],
    )


def _round_numbers(project: Path) -> "list[int]":
    reviews = project / "reviews"
    if not reviews.is_dir():
        return []
    found = (ROUND_FILE.fullmatch(path.name) for path in reviews.iterdir())
    return sorted(int(match.group(1)) for match in found if match is not None)


def round_numbers(project: Path) -> "list[int]":
    """The numbers of the project's round files, ascending; the public form of `_round_numbers`."""
    return _round_numbers(project)


def round_documents(project: Path) -> "list[Round]":
    """Every well-formed round, oldest first. A file whose marker does not parse is not a round."""
    rounds = []
    for number in _round_numbers(project):
        try:
            text, _ = snapshot(document_path(project, round_name(number)))
        except WorkspaceError:
            continue  # a directory or an unreadable file at a round's path is not a round
        parsed = parse_round(number, text)
        if parsed is not None:
            rounds.append(parsed)
    return rounds


def design_digest(text: str) -> str:
    """SHA-256 of the design without its status table and `Reconciled through` line.

    The section is found the way `design_document_warnings` finds it, by a heading that names it, so a
    numbered heading such as `## 13. Implementation status` matches. Code tasks edit that section, and
    editing it must not make a reviewed design stale.
    """
    headings = list(DESIGN_HEADING.finditer(text))
    body = text
    named = re.compile(r"(?:\d+(?:\.\d+)*[.)]?\s+)?" + re.escape(DESIGN_STATUS_SECTION.lower()) + r"\s*:?")
    for index, heading in enumerate(headings):
        if named.fullmatch(heading.group("title").strip().lower()):
            level = len(heading.group("marks"))
            later = (item.start() for item in headings[index + 1 :] if len(item.group("marks")) <= level)
            end = next(later, len(text))
            body = text[: heading.start()] + text[end:]
            break
    lines = [line.rstrip() for line in body.splitlines() if line.strip() and not line.startswith("Reconciled through:")]
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def _objects(value: object) -> "list[dict[str, Any]]":
    """The JSON objects in a list; a record that is hand-edited into anything else is skipped, not a crash."""
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def has_code_task(state: "dict[str, Any]") -> bool:
    """Whether the project has a code task that is not skipped."""
    named_roots = recorded_root_paths(state)
    return any(
        writes_target_code(task, named_roots=named_roots) and task.get("status") != "SKIPPED"
        for task in _objects(state.get("tasks"))
    )


def worktree_entry(state: "dict[str, Any]", path: object) -> "dict[str, Any]":
    resolved = str(Path(string_input(path, "worktree")).resolve())
    for entry in _objects(state.get("worktrees")):
        if entry.get("path") == resolved and entry.get("repository"):
            return entry
    raise WorkspaceError(f"worktree {resolved} is not a recorded repository worktree")


def checked_commit(repository: str, commit: object) -> str:
    """A full lowercase hex commit that exists in `repository`; abbreviations and refs are refused."""
    text = string_input(commit, "commit")
    if COMMIT.fullmatch(text) is None:
        raise WorkspaceError("commit must be a full lowercase hex object name (40 or 64 digits)")
    if _query(Path(repository), "cat-file", "-e", f"{text}^{{commit}}") is None:
        raise WorkspaceError(f"commit {text} is not in repository {repository}")
    return text


def diff_version(entry: "dict[str, Any]", commit: object = None) -> str:
    """The commit a diff round covers: the given one, or the head of the worktree on its recorded branch."""
    if commit is not None:
        return checked_commit(entry["repository"], commit)
    observation = worktree_observation(Path(entry["path"]))
    if not observation["available"]:
        raise WorkspaceError(f"Git could not be consulted for worktree {entry['path']}")
    if not observation["head"]:
        raise WorkspaceError(f"worktree {entry['path']} has no head; review a commit with `commit`")
    if observation["branch"] != entry["branch"]:
        raise WorkspaceError(
            f"worktree {entry['path']} is on branch {observation['branch'] or '(detached)'!r}, "
            f"but records {entry['branch']!r}; review a commit with `commit`"
        )
    if observation["dirty"]:
        shown = ", ".join(observation["dirty"][:5])
        raise WorkspaceError(
            f"worktree {entry['path']} has uncommitted changes ({shown}); commit them first. "
            "Untracked files count; ignored files do not"
        )
    return str(observation["head"])


def _document(path: Path, label: str) -> str:
    if not path.is_file():
        raise WorkspaceError(f"{label} is missing: {path}")
    return read_text(path)


def _combined_policy(state: "dict[str, Any]") -> bool:
    """Whether one round reviews spec and planning: policy 8 or later."""
    return workspace_lib.delivery_rules(state).policy >= COMBINED_POLICY


def _pair(spec_text: str, planning_text: str) -> str:
    """The version one combined round covers: the spec and planning proposal digests, spec first."""
    return f"{proposal_digest('requirements', spec_text)}{PAIR_SEPARATOR}{proposal_digest('planning', planning_text)}"


def _pair_parts(version: object) -> "tuple[str, str] | None":
    """The two digests of a combined round's version, or None for an ordinary one-target version."""
    parts = version.split(PAIR_SEPARATOR) if isinstance(version, str) else []
    return (parts[0], parts[1]) if len(parts) == 2 else None


def _documents_pair(project: Path) -> str:
    return _pair(
        _document(project / "spec.md", "spec.md"),
        _document(planning_path(project), "the planning document"),
    )


def version_for(
    project: Path, state: "dict[str, Any]", target: str, worktree: "str | None" = None, commit: object = None
) -> str:
    """What a round on `target` covers right now: a content digest for a document, a commit for a diff."""
    if target == "spec":
        return proposal_digest("requirements", _document(project / "spec.md", "spec.md"))
    if target == "planning":
        if _combined_policy(state):
            return _documents_pair(project)
        return proposal_digest("planning", _document(planning_path(project), "the planning document"))
    if target == "design":
        return design_digest(_document(project / DESIGN_DOCUMENT, DESIGN_DOCUMENT))
    return diff_version(worktree_entry(state, worktree), commit)


def _choice(value: object, allowed: "tuple[str, ...]", field: str) -> str:
    if value not in allowed:
        raise WorkspaceError(f"{field} must be one of {', '.join(allowed)}")
    return str(value)


def _target_fields(state: "dict[str, Any]", request: "dict[str, Any]") -> "tuple[str, str | None, str | None]":
    """The target, the worktree path a diff round names and the commit it pins; both None for a document."""
    target = _choice(request.get("target"), TARGETS, "target")
    if target != "diff":
        if "worktree" in request or "commit" in request:
            raise WorkspaceError("worktree and commit apply to a diff target only")
        if target == "design" and not has_code_task(state):
            raise WorkspaceError("this project has no code task, so it has no design gate")
        return target, None, None
    # A diff round covers a recorded repository worktree, not a code task: `worktree_entry` refuses a
    # project that records none, which is the only reason an open is refused.
    entry = worktree_entry(state, request.get("worktree"))
    commit = request.get("commit")
    return target, entry["path"], commit


def _confirmation(value: object) -> "dict[str, str]":
    confirmation = object_input(value, *NESTED_INPUTS["confirmation"], where="confirmation")
    return {key: string_input(confirmation[key], f"confirmation.{key}") for key in ("source", "response")}


def _stages(value: object) -> "tuple[str, ...]":
    stages = list_input(value, len(STAGES), "stages")
    for stage in stages:
        _choice(stage, STAGES, "stage")
    if not stages or len(set(stages)) != len(stages):
        raise WorkspaceError("stages must list each stage once and at least one")
    return tuple(stages)


def _risk_of(state: "dict[str, Any]") -> "str | None":
    """The recorded review risk at policy 3 or later; None at policy 0 to 2, where the effort rules stand."""
    rules = workspace_lib.delivery_rules(state)
    return workspace_lib.review_risk(state) if workspace_lib.has_review_rules(rules.policy) else None


def _check_risk_stages(target: str, stages: "tuple[str, ...]", risk: str) -> None:
    """The policy-3 stage table: one combined reviewer, except the ladder for design and diff at `high`."""
    if risk == "high" and target in ("design", "diff"):
        if set(stages) != set(LADDER):
            raise WorkspaceError(
                f"a {target} round at review risk high lists exactly the stages {', '.join(LADDER)}"
            )
    elif stages != ("combined",):
        raise WorkspaceError(f"a {target} round at review risk {risk} lists exactly the combined stage")


def _check_stage_rules(target: str, stages: "tuple[str, ...]", delta: bool, risk: "str | None" = None) -> None:
    if risk is not None:
        _check_risk_stages(target, stages, risk)
        return
    if "combined" not in stages and "design-critic" not in stages:
        raise WorkspaceError("every round lists the combined stage or the design-critic stage")
    if delta and target in ("design", "diff") and not {"comprehension", "combined"} <= set(stages):
        raise WorkspaceError("a delta round on a design or diff target lists the comprehension and combined stages")


def _round_text(directory: Path, number: int) -> "tuple[str, str]":
    """The document name and text of round `number`, or an error naming what is wrong."""
    name = round_name(number)
    text, _ = snapshot(document_path(directory, name))
    return name, text


def _write(number: int, round_: Round, body: str) -> "dict[str, str]":
    return {round_name(number): render_marker(round_) + "\n\n" + body.rstrip("\n") + "\n"}


def _flat(text: object) -> str:
    return " ".join(str(text).split())


def _report_paths(number: int, stages: "tuple[str, ...]") -> "dict[str, str]":
    """One reviews/ path per stage for the agent to write; no tool reads or checks the file."""
    return {stage: f"{round_name(number)}_{stage}.md" for stage in stages}


def head_advisory(entry: "dict[str, Any]", commit: str) -> "list[str]":
    """Advise when a pinned round's worktree is detached or off its recorded branch; never refuses.

    A directory that is missing, or a Git that cannot answer, gives no advice.
    """
    observation = worktree_observation(Path(entry["path"]))
    if not (observation["exists"] and observation["available"] and observation["is_repository"]):
        return []
    branch = observation["branch"]
    if not branch:
        return [f"worktree {entry['path']} is detached"]
    if branch != entry["branch"]:
        return [
            f"worktree {entry['path']} is on branch {branch}, but records {entry['branch']}; "
            f"the reviewed commit is {commit[:12]}, so check that no reviewer moved HEAD"
        ]
    return []


ROUND_ADVICE_LIMITS = {"spec": 5, "planning": 5, "design": 5, "diff": 8}


def round_count_advisory(
    rounds: "list[Round]", target: str, worktree: "str | None", lightweight: bool = False
) -> "list[str]":
    """Advise from the fifth round on a document target and the eighth on a diff; never refuses.

    In lightweight mode the standing consent answers the question the advice would put to the user.
    """
    number = 1 + len([item for item in rounds if item.key == (target, worktree)])
    limit = ROUND_ADVICE_LIMITS[target]
    if number < limit:
        return []
    where = f", worktree {worktree}" if worktree else ""
    if lightweight:
        answer = "the standing consent answers it: stop at accepted-residual and record why; no question to the user"
        return [f"round {number} on {target}{where}: from round {limit} {answer} is needed"]
    return [f"round {number} on {target}{where}: from round {limit} ask the user whether to stop at accepted-residual"]


def _pinned_advisory(state: "dict[str, Any]", current: Round) -> "list[str]":
    if not current.pinned:
        return []
    try:
        entry = worktree_entry(state, current.worktree)
    except WorkspaceError:
        return []  # the worktree left the record since the open; there is nothing to observe
    return head_advisory(entry, current.reviewed)


def _combined_target_refusal(state: "dict[str, Any]", target: str) -> "str | None":
    """Why a spec round is refused at policy 8: the combined round is keyed to planning."""
    if _combined_policy(state) and target == "spec":
        return (
            f"at policy {COMBINED_POLICY} and later one combined round reviews spec and planning; "
            "open it for target 'planning'"
        )
    return None


def open_round(project: Path, state: "dict[str, Any]", request: "dict[str, Any]") -> Written:
    target, worktree, commit = _target_fields(state, request)
    combined_refusal = _combined_target_refusal(state, target)
    if combined_refusal is not None:
        raise WorkspaceError(combined_refusal)
    stages = _stages(request.get("stages"))
    reviewed = version_for(project, state, target, worktree, commit)
    rounds = round_documents(project)
    advice = round_count_advisory(rounds, target, worktree, workspace_lib.project_mode(state) == "lightweight")
    closed = [item for item in rounds if item.key == (target, worktree) and item.outcome != "open"]
    reaudit_of = delta_of = None
    if closed and closed[-1].outcome == "reaudit-required":
        reaudit_of = closed[-1].number
    else:
        passing = [item for item in closed if item.outcome in PASSING]
        if passing and passing[-1].resolved != reviewed:
            delta_of = passing[-1].number
    _check_stage_rules(target, stages, delta_of is not None, _risk_of(state))
    refusal = _stranded_open_refusal(state, rounds, target, worktree, escape=True)
    if refusal is not None:
        raise WorkspaceError(refusal)
    number = max(_round_numbers(project), default=0) + 1
    round_ = Round(number, target, worktree, commit is not None, reviewed, None, "open", stages, reaudit_of, delta_of)
    documents = _write(number, round_, f"# Goldfish round {number:02d}: {target}\n\nOpen. No report yet.")
    head = head_advisory(worktree_entry(state, worktree), reviewed) if commit is not None else []
    document = round_name(number)
    token = document_sha256(documents[document])
    result = {
        "round": number,
        "document": document,
        "token": token,
        "tokens": {document: token},
        "reviewed": reviewed,
        "reaudit_of": reaudit_of,
        "delta_of": delta_of,
        "report_paths": _report_paths(number, stages),
        "warnings": head + advice,
    }
    return documents, result


def _reports(value: object, stages: "tuple[str, ...]") -> "list[dict[str, str]]":
    reports = []
    for item in list_input(value, len(STAGES), "reports"):
        report = object_input(item, {"stage", "summary"}, {"stage", "summary"}, where="report")
        reports.append({"stage": str(report["stage"]), "summary": string_input(report["summary"], "report summary")})
    if sorted(report["stage"] for report in reports) != sorted(stages):
        raise WorkspaceError(f"reports must hold exactly one report for each opened stage: {', '.join(stages)}")
    return reports


def _artifact_exists(project: Path, artifact: str) -> bool:
    candidate = (project / artifact).resolve()
    return candidate.is_relative_to(project.resolve()) and candidate.is_file()


def _artifact_problem(project: Path, artifact: object, reviewed: "str | None") -> bool:
    """Whether `artifact` is neither an existing workspace file nor the commit the round reviewed."""
    if not isinstance(artifact, str):
        return True
    return artifact != reviewed and not _artifact_exists(project, artifact)


def _minor_as_nit(finding: "dict[str, Any]") -> "dict[str, Any]":
    """A reviewer may write Minor; the stored finding says Nit, so later readers see one word."""
    return {**finding, "severity": "Nit"} if finding.get("severity") == "Minor" else finding


def _findings(value: object, project: Path, reviewed: "str | None" = None) -> "list[dict[str, Any]]":
    findings: "list[dict[str, Any]]" = []
    for item in list_input(value, 200, "findings"):
        finding = _minor_as_nit(object_input(item, FINDING_FIELDS, FINDING_REQUIRED, where="finding"))
        for field in ("id", "reviewer", "scope", "summary"):
            string_input(finding[field], f"finding {field}")
        label = f"finding {finding['id']}"
        if any(earlier["id"] == finding["id"] for earlier in findings):
            raise WorkspaceError(f"{label}: duplicate finding id")
        severity = _choice(finding["severity"], SEVERITIES, f"{label} severity")
        triage = _choice(finding["triage"], TRIAGES, f"{label} triage")
        if triage == "DECLINE" and severity != "Nit":
            raise WorkspaceError(f"{label}: only a Nit may be declined")
        if triage == "CONTEST" and not finding.get("evidence"):
            raise WorkspaceError(f"{label}: a CONTEST needs evidence the reviewer could read")
        if triage == "FIX" and not finding.get("resolution"):
            raise WorkspaceError(f"{label}: a FIX needs a resolution")
        artifact = finding.get("artifact")
        if artifact is not None and _artifact_problem(project, artifact, reviewed):
            raise WorkspaceError(
                f"{label}: artifact must be an existing workspace-relative file or the reviewed commit"
            )
        findings.append(finding)
    return findings


def _finding_line(finding: "dict[str, Any]") -> str:
    parts = [
        f"- {finding['id']} ({finding['reviewer']}, {finding['severity']}, {_flat(finding['scope'])}): "
        f"{_flat(finding['summary'])} Triage: {finding['triage']}."
    ]
    for key in ("evidence", "resolution", "artifact"):
        if finding.get(key):
            parts.append(f"{key.title()}: {_flat(finding[key])}.")
    return " ".join(parts)


def _confirmation_lines(confirmation: "dict[str, str]") -> "list[str]":
    source, response = _flat(confirmation["source"]), _flat(confirmation["response"])
    return ["## Confirmation", "", f"Source: {source}", f"Response: {response}"]


def _stranded_open_refusal(
    state: "dict[str, Any]", rounds: "list[Round]", target: str, worktree: "str | None", *, escape: bool
) -> "str | None":
    """Why a new round would strand an open one, or None when it would not.

    A series is `(target, worktree)` (`Round.key`), and `_round_to_close` closes only its latest round, so
    opening or waiving another round of the series makes the open one unreachable. The one exception is
    the documented escape: a design or diff round at review risk high whose stages are not the ladder
    cannot be closed as it stands (`_close_outcome`), so a new ladder round is the way forward. A waiver
    appends a round too, so it takes the same guard without the escape.
    """
    series = [item for item in rounds if item.key == (target, worktree)]
    if target in LIGHT_TARGETS and worktree is None and _combined_policy(state):
        # One combined round reviews both documents, so an open round of either blocks the other.
        series = [item for item in rounds if item.worktree is None and item.target in LIGHT_TARGETS]
    if not series or series[-1].outcome != "open":
        return None
    latest = series[-1]
    if escape and target in ("design", "diff") and _risk_of(state) == "high" and set(latest.stages) != set(LADDER):
        return None
    return f"Goldfish round {latest.number:02d} ({latest.target}) is open; close it first"


def _round_to_close(project: Path, request: "dict[str, Any]") -> Round:
    number = request.get("round")
    if type(number) is not int or number < 1:
        raise WorkspaceError("round must be a round number")
    name, text = _round_text(project, number)
    current = parse_round(number, text) if text else None
    if current is None:
        raise WorkspaceError(f"{name} is not a Goldfish round")
    if current.outcome != "open":
        raise WorkspaceError(f"round {number:02d} is already closed ({current.outcome}); open a new round")
    series = [item for item in round_documents(project) if item.key == current.key]
    if series[-1].number != number:
        raise WorkspaceError(f"round {number:02d} is not the latest round for its target; open a new round")
    return current


def close_round(project: Path, state: "dict[str, Any]", request: "dict[str, Any]") -> Written:
    current = _round_to_close(project, request)
    number = current.number
    reports = _reports(request.get("reports"), current.stages)
    findings = _findings(request.get("findings"), project, current.reviewed if current.pinned else None)
    confirmation = _confirmation(request["confirmation"]) if "confirmation" in request else None
    if current.pinned:
        resolved = current.reviewed
    else:
        resolved = version_for(project, state, current.target, current.worktree)
    changed = resolved != current.reviewed
    outcome = _close_outcome(current, findings, confirmation, changed, _risk_of(state))
    outcome = _capped_outcome(project, state, current, findings, changed, outcome)
    lines = [f"# Goldfish round {number:02d}: {current.target}", "", f"Outcome: {outcome}", "", "## Reports", ""]
    lines += [f"- **{report['stage']}**: {_flat(report['summary'])}" for report in reports]
    lines += ["", "## Findings", ""]
    lines += [_finding_line(item) for item in findings] or ["None."]
    if confirmation is not None:
        lines += ["", *_confirmation_lines(confirmation)]
    closed = Round(
        number, current.target, current.worktree, current.pinned, current.reviewed, resolved, outcome,
        current.stages, current.reaudit_of, current.delta_of,
    )
    result = {
        "round": number, "outcome": outcome, "resolved": resolved, "warnings": _pinned_advisory(state, current),
    }
    return _write(number, closed, "\n".join(lines)), result


def _close_outcome(
    current: Round,
    findings: "list[dict[str, Any]]",
    confirmation: "dict[str, str] | None",
    changed: bool,
    risk: "str | None",
) -> str:
    """The outcome of a close; `risk` is the risk now (None below policy 3), not the risk at `open`."""
    if risk == "high" and current.target not in LIGHT_TARGETS and set(current.stages) != set(LADDER):
        raise WorkspaceError(
            f"the review risk is now high, so a {current.target} round lists the stages {', '.join(LADDER)}; "
            "open a new round"
        )
    important = [item for item in findings if item["severity"] in ("Blocker", "Major")]
    # Only a Blocker forces a re-audit or holds one open for a spec or planning round, and, at review risk `low`
    # (policy 3 or later), for every target. A design or diff round otherwise counts Blockers and Majors alike. At `low`
    # a Major FIX on an unchanged target needs no artifact either: the check follows the decisive findings.
    decisive = important
    if current.target in LIGHT_TARGETS or risk == "low":
        decisive = [item for item in important if item["severity"] == "Blocker"]
    artifact_checked = decisive if risk == "low" else important
    fixed = [item for item in artifact_checked if item["triage"] == "FIX"]
    if changed and not any(item["triage"] == "FIX" for item in findings):
        raise WorkspaceError("the target changed after the review, so at least one finding must be a FIX")
    for item in fixed:
        if not changed and not item.get("artifact"):
            raise WorkspaceError(
                f"finding {item['id']}: a Blocker or Major FIX on an unchanged target must name an artifact"
            )
    if confirmation is None and any(item["triage"] in ("ESCALATE", "CONTEST") for item in important):
        raise WorkspaceError("a Blocker or Major that is contested or escalated needs the user's confirmation")
    fixed_decisive = [item for item in decisive if item["triage"] == "FIX"]
    if current.reaudit_of is not None and decisive:
        if confirmation is None:
            raise WorkspaceError("a re-audit that still holds a Blocker or Major needs the user's confirmation")
        outcome = "accepted-residual"
    elif current.reaudit_of is None and (fixed_decisive or (changed and decisive)):
        outcome = "reaudit-required"
    else:
        outcome = "accepted"
    return outcome


def reaudit_depth(project: Path, current: Round) -> int:
    """How many re-audits stand behind `current`, following `reaudit_of`; a broken chain (a missing or
    looping link) counts as 1, so the diff cap still applies to it."""
    by_number = {item.number: item for item in round_documents(project)}
    depth, seen, link = 0, set(), current.reaudit_of
    while link is not None:
        depth += 1
        if link in seen or link not in by_number:
            return 1
        if depth > 2:
            return 2
        seen.add(link)
        link = by_number[link].reaudit_of
    return depth


def _decisive_move(findings: "list[dict[str, Any]]", changed: bool, risk: "str | None") -> bool:
    """Whether a re-audit still moves the diff: the target changed, or a Blocker or Major was fixed."""
    severities = ("Blocker",) if risk == "low" else ("Blocker", "Major")
    fixed = [item for item in findings if item["severity"] in severities and item["triage"] == "FIX"]
    return changed or bool(fixed)


def _capped_outcome(
    project: Path,
    state: "dict[str, Any]",
    current: Round,
    findings: "list[dict[str, Any]]",
    changed: bool,
    outcome: str,
) -> str:
    """The lightweight diff cap, applied after `_close_outcome` has validated the close.

    A diff gets three rounds: a second round that still moves the diff, with an accepted residual, asks for a
    third, and the third closes as the residual it is. Normal mode, other targets and other depths pass through.
    """
    if outcome != "accepted-residual" or current.target != "diff":
        return outcome
    if workspace_lib.project_mode(state) != "lightweight" or reaudit_depth(project, current) != 1:
        return outcome
    return "reaudit-required" if _decisive_move(findings, changed, _risk_of(state)) else outcome


def waive_round(project: Path, state: "dict[str, Any]", request: "dict[str, Any]") -> Written:
    target, worktree, commit = _target_fields(state, request)
    combined_refusal = _combined_target_refusal(state, target)
    if combined_refusal is not None:
        raise WorkspaceError(combined_refusal)
    standing = _standing_applies(state, request)
    reason = string_input(request.get("reason") if "reason" in request else (
        workspace_lib.review_fallback(state)["reason"] if standing else None), "reason")
    confirmation = None if standing else _confirmation(request.get("confirmation"))
    reused = _reused(project, request, target, worktree) if "reuses" in request else None
    version = version_for(project, state, target, worktree, commit)
    refusal = _stranded_open_refusal(state, round_documents(project), target, worktree, escape=False)
    if refusal is not None:
        raise WorkspaceError(refusal)
    number = max(_round_numbers(project), default=0) + 1
    round_ = Round(number, target, worktree, commit is not None, version, version, "waived", (), None, None)
    lines = [f"# Goldfish round {number:02d}: {target} (waived)", "", "## Waiver", "", f"Reason: {_flat(reason)}", ""]
    if standing:
        lines += [
            "## Standing waiver", "",
            "The coordinator asserted that no fresh agent was available, under the standing review fallback "
            "recorded at alignment. The tool cannot detect this.", "",
        ]
    if reused is not None:
        # In the body, never in the marker: a 0.33.0 reader parses the marker's exact key set.
        shown = f"Reuses: round {reused.number:02d} ({reused.outcome}, resolved {reused.resolved})"
        lines += ["## Reuses", "", shown, ""]
    if confirmation is not None:
        lines += _confirmation_lines(confirmation)
    documents = _write(number, round_, "\n".join(lines))
    result = {"round": number, "document": round_name(number), "outcome": "waived", "resolved": version}
    if reused is not None:
        result["reuses"] = reused.number
    return documents, result


def _standing_applies(state: "dict[str, Any]", request: "dict[str, Any]") -> bool:
    """Whether a waiver rests on the standing fallback: policy 3 or later, a spec or planning target, below `high`, and
    the user's per-round words left out. Design and diff rounds always need them."""
    return (
        workspace_lib.has_review_rules(workspace_lib.delivery_rules(state).policy)
        and request.get("target") in LIGHT_TARGETS
        and "confirmation" not in request
        and workspace_lib.review_fallback(state)["mode"] == "waive-recorded"
        and workspace_lib.review_risk(state) != "high"
    )


def _standing_close(request: "dict[str, Any]") -> bool:
    """Whether the close carries standing consent: the normalizer's `standing:` source, never a caller's."""
    confirmation = request.get("confirmation")
    source = confirmation.get("source") if isinstance(confirmation, dict) else None
    return isinstance(source, str) and source.startswith(STANDING_PREFIX)


def _not_fixed(request: "dict[str, Any]") -> "list[str]":
    """The ids of the Blockers and Majors the request contests or escalates; malformed findings are left alone."""
    findings = request.get("findings")
    items = [item for item in findings if isinstance(item, dict)] if isinstance(findings, list) else []
    return [
        f"{item.get('id')} ({item['triage']})" for item in items
        if item.get("severity") in ("Blocker", "Major") and item.get("triage") in ("CONTEST", "ESCALATE")
    ]


def _fix_only_rule(project: Path, state: "dict[str, Any]", request: "dict[str, Any]") -> "dict[str, Any]":
    """R-GF2: under standing consent every Blocker and Major is FIX; one the agent cannot fix waits for the cap."""
    if request.get("operation") != "close" or workspace_lib.project_mode(state) != "lightweight":
        return request
    refused = _not_fixed(request) if _standing_close(request) else []
    if refused:
        raise WorkspaceError(
            "standing consent allows only FIX on a Blocker or Major; finding " + ", ".join(refused)
            + " must be fixed, or closed with the user's own words"
        )
    return request


def _no_waiver_rule(project: Path, state: "dict[str, Any]", request: "dict[str, Any]") -> "dict[str, Any]":
    """R-GF1: lightweight mode never waives a spec, planning or diff review, with words or without."""
    target = request.get("target")
    if request.get("operation") == "waive" and workspace_lib.project_mode(state) == "lightweight":
        if target in ("spec", "planning", "diff"):
            raise WorkspaceError(
                f"lightweight mode refuses a waiver of the {target}; run the review, and let the cap close a "
                "Blocker that stays as accepted-residual"
            )
    return request


# The `goldfish` rules of lightweight mode, run before the operation on the locked state.
# `workspace_workflows` composes this table into its own.
GOLDFISH_PRE_RULES: dict[str, tuple[PreRule, ...]] = {"goldfish": (_no_waiver_rule, _fix_only_rule)}


def amend_round(project: Path, state: "dict[str, Any]", request: "dict[str, Any]") -> Written:
    """Record an explicit editorial or reviewer-requested edit after a passing close as a bookkeeping round."""
    if not workspace_lib.has_review_rules(workspace_lib.delivery_rules(state).policy):
        raise WorkspaceError(
            "amend needs policy_version 3 or later; policies 0 to 2 record an edit with a round or a waiver"
        )
    target = _choice(request.get("target"), TARGETS, "target")
    if target not in LIGHT_TARGETS:
        raise WorkspaceError("amend applies to spec and planning only; a design or diff change needs a round")
    combined_refusal = _combined_target_refusal(state, target)
    if combined_refusal is not None:
        raise WorkspaceError(combined_refusal)
    kind = _choice(request.get("kind"), AMEND_KINDS, "kind")
    reason = string_input(request.get("reason"), "reason")
    version = version_for(project, state, target, None, None)
    series = [item for item in round_documents(project) if item.key == (target, None)]
    reviewed = [item for item in series if item.outcome != "waived"]
    if not reviewed:
        raise WorkspaceError(f"amend needs a passing review of the {target} to stand on; none exists")
    base = reviewed[-1]
    if base.outcome not in ("accepted", "accepted-residual"):
        raise WorkspaceError(
            f"amend needs a passing review of the {target} to stand on; round {base.number:02d} is {base.outcome}"
        )
    if unamended_waivers(project, target):
        raise WorkspaceError(
            f"amend cannot follow a waiver of the {target}; run a round to review the whole text"
        )
    if series[-1].resolved == version:
        raise WorkspaceError(f"nothing to amend: the {target} matches round {series[-1].number:02d}")
    # The coordinator's own attestation covers one small edit only: at risk high, without a standing fallback,
    # or once an amendment already stands since the last review, the user's words are needed.
    confirmation = None
    standing = amendment_rounds(project, target)
    cause = None
    if workspace_lib.review_risk(state) == "high":
        cause = "the review risk is high"
    elif workspace_lib.review_fallback(state)["mode"] != "waive-recorded":
        cause = "no standing review fallback is recorded"
    elif standing:
        cause = f"an amendment already stands since the last review (round {standing[0]:02d})"
    if cause is not None and "confirmation" not in request:
        raise WorkspaceError(f"amend needs the user's confirmation: {cause}")
    if "confirmation" in request:
        confirmation = _confirmation(request.get("confirmation"))
    number = max(_round_numbers(project), default=0) + 1
    round_ = Round(number, target, None, False, version, version, "waived", (), None, None)
    lines = [
        f"# Goldfish round {number:02d}: {target} (amended)", "", "## Amendment", "",
        f"Kind: {kind}", f"Reason: {_flat(reason)}", f"Previous resolved: {series[-1].resolved}", "",
        "## Reuses", "", f"Reuses: round {base.number:02d} ({base.outcome}, resolved {base.resolved})",
    ]
    if confirmation is not None:
        lines += ["", *_confirmation_lines(confirmation)]
    result = {"round": number, "document": round_name(number), "outcome": "waived", "resolved": version,
              "reuses": base.number, "kind": kind}
    return _write(number, round_, "\n".join(lines)), result


def _section_rounds(project: Path, target: str, heading: str) -> "list[int]":
    """Waived rounds of `target` after its latest passing review that carry the body section `heading`."""
    series = [item for item in round_documents(project) if item.key == (target, None)]
    passed = [item.number for item in series if item.outcome in ("accepted", "accepted-residual")]
    since = passed[-1] if passed else 0
    found: "list[int]" = []
    for item in series:
        if item.number > since and item.outcome == "waived":
            text = read_text(project / f"{round_name(item.number)}.md")  # round_documents just read it
            if any(line.strip() == heading for line in text.splitlines()):
                found.append(item.number)
    return found


def amendment_rounds(project: Path, target: str) -> "list[int]":
    """Amendment rounds of `target` since its latest passing review, oldest first."""
    return _section_rounds(project, target, "## Amendment")


def amendment_details(project: Path) -> "list[dict[str, Any]]":
    """Every amendment since the latest passing review of its target: round, target, kind, reason, previous digest."""
    found: "list[dict[str, Any]]" = []
    for target in LIGHT_TARGETS:
        for number in amendment_rounds(project, target):
            fields = {"round": number, "target": target}
            for line in read_text(project / f"{round_name(number)}.md").splitlines():
                for label, key in (("Kind: ", "kind"), ("Reason: ", "reason"), ("Previous resolved: ", "previous")):
                    if line.startswith(label):
                        fields[key] = line[len(label):]
            found.append(fields)
    return sorted(found, key=lambda item: item["round"])


def unamended_waivers(project: Path, target: str) -> "list[int]":
    """Waived rounds of `target` since its latest passing review that are not amendments, oldest first."""
    series = [item for item in round_documents(project) if item.key == (target, None)]
    passed = [item.number for item in series if item.outcome in ("accepted", "accepted-residual")]
    since = passed[-1] if passed else 0
    amended = set(amendment_rounds(project, target))
    return [item.number for item in series if item.number > since and item.outcome == "waived"
            and item.number not in amended]


def standing_waivers(project: Path, target: str) -> "list[int]":
    """Standing-waiver rounds of `target` since its latest passing review, oldest first."""
    return _section_rounds(project, target, "## Standing waiver")


def _reused(project: Path, request: "dict[str, Any]", target: str, worktree: "str | None") -> Round:
    """The earlier round a waiver reuses: it passed on review (not by a waiver) for the same target and worktree,
    and no later non-waived round reviewed that target and worktree."""
    number = request["reuses"]
    if type(number) is not int or number < 1:
        raise WorkspaceError("reuses must be the positive number of an earlier round")
    found = next((item for item in round_documents(project) if item.number == number), None)
    if found is None:
        raise WorkspaceError(f"reuses: round {number:02d} does not exist")
    if found.outcome not in ("accepted", "accepted-residual"):
        raise WorkspaceError(
            f"reuses: round {number:02d} is {found.outcome}; a waiver reuses only an accepted or accepted-residual "
            "round (a waiver cannot back a waiver)"
        )
    if found.key != (target, worktree):
        shown = found.target + (f" of {found.worktree}" if found.worktree else "")
        raise WorkspaceError(f"reuses: round {number:02d} reviewed {shown}, not this waiver's target and worktree")
    # Only the latest review of the key may be reused: a later open or failed round says the reused
    # verdict no longer stands. Waivers in between review nothing, so they do not supersede it.
    latest = max(
        (item for item in round_documents(project) if item.key == found.key and item.outcome != "waived"),
        key=lambda item: item.number,
    )
    if latest.number != found.number:
        raise WorkspaceError(
            f"reuses: round {latest.number:02d} ({latest.outcome}) is a later review of the same target and "
            f"worktree, so round {number:02d} no longer stands; close or re-run the review, or waive without reuses"
        )
    return found


def goldfish_operation(project: Path, state: "dict[str, Any]", request: "dict[str, Any]") -> Written:
    """Apply one `workflow goldfish` operation: documents to write and the result to return."""
    operation = _choice(request.get("operation"), OPERATIONS, "operation")
    allowed = OPERATION_FIELDS[operation] | UNIVERSAL
    required = OPERATION_REQUIRED[operation] | {"operation"}
    if operation == "waive" and _standing_applies(state, request):
        required = required - {"reason", "confirmation"}
    object_input(request, allowed, required, where=f"workflow goldfish {operation}")
    handler = {"open": open_round, "close": close_round, "waive": waive_round, "amend": amend_round}[operation]
    return handler(project, state, request)


# --- the gates -----------------------------------------------------------------------------------

DIFF_GATE = "goldfish gate 'diff'"
SUBJECT = {"spec": "spec.md", "planning": "the planning document", "design": DESIGN_DOCUMENT, "diff": "the diff"}
ENTRY_HEADING = re.compile(r"^### (?P<stamp>\d{4}-\d{2}-\d{2}T\S+) \u2014 ", re.MULTILINE)


def round_errors(
    project: Path, target: str, worktree: "str | None", version: str, series_target: "str | None" = None
) -> "list[str]":
    """Why no current round covers `version` of the target; empty when the latest round passes and matches.

    The latest round for the target decides, so a later open, unaccepted or stale round closes the gate
    even when an earlier round passed. `series_target` reads another target's rounds when one round
    covers two documents (policy 8), while the messages still name `target`.
    """
    series = [item for item in round_documents(project) if item.key == (series_target or target, worktree)]
    head = f"goldfish gate '{target}'"
    shown = f"{SUBJECT[target]} version {_short_version(version)}"
    if not series:
        return [
            f"{head}: no round covers {shown}; run a round (references/goldfish-review.md) "
            "or record a waiver with 'workflow goldfish' operation waive"
        ]
    latest = series[-1]
    if latest.outcome not in PASSING:
        return [
            f"{head}: the latest round ({latest.number:02d}, {latest.outcome}) is not accepted, so it does not cover "
            f"{shown}; close it, run a new round or record a waiver"
        ]
    if latest.resolved != version:
        return [
            f"{head}: the latest round ({latest.number:02d}) covers version "
            f"{_short_version(str(latest.resolved))}, but {SUBJECT[target]} is now "
            f"{_short_version(version)}; run a new round or record a waiver"
        ]
    return []


def _short_version(version: str) -> str:
    """A version for a message: a combined pair shows both halves, so a changed half is visible."""
    parts = str(version).split(":")
    if len(parts) == 2:
        return f"{parts[0][:8]}:{parts[1][:8]}"
    return str(version)[:12]


def _latest_passing(rounds: "list[Round]", target: str) -> "Round | None":
    """The latest closed round of a document target when it passed; an open round is not closed."""
    closed = [item for item in rounds if item.key == (target, None) and item.outcome != "open"]
    return closed[-1] if closed and closed[-1].outcome in PASSING else None


def _pair_covered(pair: "tuple[str, str]", texts: "dict[str, str]") -> bool:
    """Whether a combined round's digests cover every named document in `texts` (spec and planning)."""
    expected = {"spec": ("requirements", pair[0]), "planning": ("planning", pair[1])}
    return all(
        proposal_digest(kind, text) == digest
        for name, text in texts.items()
        if name in expected
        for kind, digest in (expected[name],)
    )


def _covers_current(project: Path, item: Round, kind: str, path: Path) -> bool:
    """Whether a closed round still covers its document; a combined round covers spec and planning."""
    pair = _pair_parts(item.resolved)
    if pair is None:
        return item.resolved == proposal_digest(kind, read_text(path))
    spec_path, plan_path = project / "spec.md", planning_path(project)
    spec_ok = not spec_path.is_file() or proposal_digest("requirements", read_text(spec_path)) == pair[0]
    plan_ok = not plan_path.is_file() or proposal_digest("planning", read_text(plan_path)) == pair[1]
    return spec_ok and plan_ok


def stale_round_warnings(project: Path, before: "dict[str, str]", after: "dict[str, str]") -> "list[str]":
    """Warnings for each closed passing spec or planning round that a write moves from covering to not covering.

    `before` and `after` map `spec` and `planning` to the text on each side of the write; a target missing from
    either side is not checked. A round already stale before the write, or not passing, gives no warning.
    """
    rounds = round_documents(project)
    found = []
    combined = next(
        (item for item in reversed(rounds) if item.outcome in PASSING and _pair_parts(item.resolved)), None
    )
    if combined is not None:
        pair = _pair_parts(combined.resolved)
        if pair is not None and _pair_covered(pair, before) and not _pair_covered(pair, after):
            found.append(
                f"goldfish round {combined.number:02d} ({combined.outcome}) no longer covers spec.md and the "
                "planning document after this write; the next confirmation needs a delta round. "
                "Edit before closing a round."
            )
    for target, kind in (("spec", "requirements"), ("planning", "planning")):
        latest = _latest_passing(rounds, target) if target in before and target in after else None
        if (
            latest
            and _pair_parts(latest.resolved) is None
            and proposal_digest(kind, before[target]) == latest.resolved != proposal_digest(kind, after[target])
        ):
            found.append(
                f"goldfish round {latest.number:02d} ({latest.outcome}) no longer covers {SUBJECT[target]} after "
                "this write; the next confirmation needs a delta round. Edit before closing a round."
            )
    return found


def confirm_gate_errors(
    project: Path, state: "dict[str, Any]", kinds: "tuple[str, ...]", spec_text: str, planning_text: str
) -> "list[str]":
    """The spec and planning gates: a confirmation needs a current round for each document it confirms."""
    if not workspace_lib.is_goldfish_gated(state):
        return []
    errors: "list[str]" = []
    combined = _combined_policy(state)
    pair = _pair(spec_text, planning_text) if combined else ""
    if "requirements" in kinds:
        if combined:
            errors += round_errors(project, "spec", None, pair, series_target="planning")
        else:
            errors += round_errors(project, "spec", None, proposal_digest("requirements", spec_text))
    if "planning" in kinds:
        version = pair if combined else proposal_digest("planning", planning_text)
        errors += round_errors(project, "planning", None, version)
    return errors


def _code_started(state: "dict[str, Any]") -> bool:
    # A task that ran leaves a status, a start stamp or evidence. An in-flight project from before the
    # stamps may show none of them for a blocked task, and then its resume asks for a design round once.
    named_roots = recorded_root_paths(state)
    return any(
        writes_target_code(task, named_roots=named_roots)
        and (task.get("status") in ("RUNNING", "DONE") or task.get("started_at") or task.get("evidence"))
        for task in _objects(state.get("tasks"))
    )


def design_gate_errors(project: Path, previous: "dict[str, Any]", candidate: "dict[str, Any]") -> "list[str]":
    """The design gate: the first code task to run needs a current round for the design document.

    Each state is classified from its own data, so a task that becomes a code task by an outputs edit
    while running fires the gate, and a started task that resumes (`BLOCKED` to `RUNNING`) does not.
    From policy 8 the design round is off the default path (opened only on request), so the gate does not fire.
    """
    if not workspace_lib.is_goldfish_gated(candidate) or _combined_policy(candidate) or _code_started(previous):
        return []
    named_roots = recorded_root_paths(candidate)
    running = any(
        writes_target_code(task, named_roots=named_roots) and task.get("status") in ("RUNNING", "DONE")
        for task in _objects(candidate.get("tasks"))
    )
    if not running:
        return []
    path = project / DESIGN_DOCUMENT
    if not path.is_file():
        return [f"goldfish gate 'design': {DESIGN_DOCUMENT} is missing; write the design and run a round first"]
    return round_errors(project, "design", None, design_digest(read_text(path)))


def upstream_errors(entry: "dict[str, Any]", head: str) -> "list[str]":
    """The release check on a pushed branch: its upstream tracking ref holds `head`. The tool never fetches."""
    branch, path = entry["branch"], entry["path"]
    name = _query(Path(path), "rev-parse", "--abbrev-ref", "@{upstream}")
    if name is None:
        return [f"{DIFF_GATE}: branch {branch} has no upstream; push it with -u first"]
    if not name.endswith("/" + branch):
        return [f"{DIFF_GATE}: the upstream {name} does not track a branch named {branch}"]
    if _query(Path(path), "rev-parse", "@{upstream}") != head:
        return [f"{DIFF_GATE}: the upstream {name} differs from HEAD; push first (a push updates the tracking ref)"]
    return []


def _descends(repository: Path, ancestor: str, commit: str) -> bool:
    """Whether `commit` is `ancestor` or builds on it; `merge-base --is-ancestor` exits 1 when it does not."""
    return _query(repository, "merge-base", "--is-ancestor", ancestor, commit) is not None


NO_BRANCH_OR_PATH = f"{DIFF_GATE}: the worktree record has no branch or path"
FIX_HINT = "If later commits only fix its findings, list them in fix_commits."
FIX_ROUNDS = ("accepted", "accepted-residual")


def _owes_round(entry: "dict[str, Any]", event: str, rules: "workspace_lib.DeliveryRules") -> bool:
    """Whether `event` owes a diff round for `entry` under `rules.diff_events`."""
    events = rules.diff_events
    if event != "closure":
        return event in events
    # `closure` (a reviewable PR) covers every entry; `closure_exempt` only an entry with a pr_exemption.
    if "closure" not in events and not ("closure_exempt" in events and "pr_exemption" in entry):
        return False
    # The PR is merged, or its work abandoned: the round exists to hand over an open PR.
    return not ("closure" in events and _object(entry.get("merge")).get("state") in ("merged", "declined"))


def _gone_branch_errors(project: Path, entry: "dict[str, Any]", repository: Path) -> "list[str]":
    if _query(repository, "rev-parse", "--git-dir") is None:
        return [f"{DIFF_GATE}: {repository} is not a readable Git repository"]
    # The branch is gone (merged locally and deleted): the last round the worktree passed stands.
    latest = [item for item in round_documents(project) if item.key == ("diff", entry["path"])]
    if latest and latest[-1].outcome in PASSING:
        return []
    shown = "no round exists"
    if latest:
        shown = f"its latest round ({latest[-1].number:02d}, {latest[-1].outcome}) is not accepted"
    return [f"{DIFF_GATE}: branch {entry['branch']} no longer exists in {repository} and {shown}"]


def _closure_gate_errors(
    project: Path, entry: "dict[str, Any]", rules: "workspace_lib.DeliveryRules", repository: Path, ref: str
) -> "list[str]":
    if _object(entry.get("merge")).get("state") == "declined":
        return []  # a declined local merge abandons the work: no round is owed for code that is not delivered
    closed_at = _object(entry.get("closure")).get("observed_at")
    if entry.get("status") == "kept" and not _at_or_after_instant(closed_at, rules.policy):
        return []  # kept before the instant: that closure counts as passed
    head = _query(repository, "rev-parse", ref)
    if head is None:
        return _gone_branch_errors(project, entry, repository)
    return round_errors(project, "diff", entry["path"], head)


def _fix_hint(project: Path, entry: "dict[str, Any]", merged: str, errors: "list[str]") -> "list[str]":
    """The stale-round errors, with the `fix_commits` hint when the latest passing round is an ancestor of `merged`."""
    series = [item for item in round_documents(project) if item.key == ("diff", entry["path"])]
    if not errors or not series or series[-1].outcome not in FIX_ROUNDS:
        return errors
    if not _descends(Path(entry["repository"]), str(series[-1].resolved), merged):
        return errors
    return [*errors[:-1], f"{errors[-1]}. {FIX_HINT}"]


def _listed_errors(repository: Path, reviewed: str, merged: str, listed: "list[Any]", number: int) -> "list[str]":
    """Check 4: each listed commit exists, builds on the reviewed head (and is not it), and is in `merged`."""
    errors: "list[str]" = []
    for item in listed:
        try:
            commit = checked_commit(str(repository), item)
        except WorkspaceError as error:
            errors.append(f"{DIFF_GATE}: {error}")
            continue
        if commit == reviewed or not _descends(repository, reviewed, commit):
            errors.append(
                f"{DIFF_GATE}: commit {commit[:12]} is not a descendant of the reviewed head {reviewed[:12]} "
                f"of round {number:02d}"
            )
        elif not _descends(repository, commit, merged):
            errors.append(f"{DIFF_GATE}: commit {commit[:12]} is not an ancestor of merged_head {merged[:12]}")
    return errors


def _unlisted_errors(repository: Path, reviewed: str, merged: str, listed: "list[Any]") -> "list[str]":
    """Check 5: no commit of `reviewed..merged` is missing from `listed`; the oldest one is named."""
    between = _query(repository, "rev-list", "--reverse", f"{reviewed}..{merged}")
    if between is None:
        return [f"{DIFF_GATE}: git could not list the commits between {reviewed[:12]} and merged_head {merged[:12]}"]
    missing = [commit for commit in between.split() if commit not in listed]
    if not missing:
        return []
    return [
        f"{DIFF_GATE}: commit {missing[0][:12]} lies between {reviewed[:12]} and merged_head {merged[:12]} "
        f"and is not listed in fix_commits ({len(missing)} unlisted)"
    ]


def fix_commit_errors(
    project: Path, entry: "dict[str, Any]", repository: Path, merged: str, listed: object
) -> "list[str]":
    """The merge gate for a merged head ahead of the reviewed head, with the commits between listed.

    The latest diff round of the worktree is the base. Five checks run in order and the first to fail answers.
    The agent attests that each listed commit fixes a finding of that round; the tool checks ancestry only.
    """
    series = [item for item in round_documents(project) if item.key == ("diff", entry["path"])]
    if not series:
        return round_errors(project, "diff", entry["path"], merged)
    latest = series[-1]
    reviewed = str(latest.resolved)
    if latest.outcome not in FIX_ROUNDS:  # a waiver has no findings to fix
        return [
            f"{DIFF_GATE}: fix_commits needs the latest round ({latest.number:02d}) to be accepted or "
            f"accepted-residual, not {latest.outcome}"
        ]
    if reviewed == merged:
        return [f"{DIFF_GATE}: fix_commits needs a merged_head ahead of the reviewed head {reviewed[:12]}"]
    if not _descends(repository, reviewed, merged):
        return [
            f"{DIFF_GATE}: merged_head {merged[:12]} does not descend from the reviewed head {reviewed[:12]} "
            f"of round {latest.number:02d}"
        ]
    if not isinstance(listed, list) or not listed:
        return [f"{DIFF_GATE}: fix_commits is empty; list the commits made after the reviewed head or merge without it"]
    return _listed_errors(repository, reviewed, merged, listed, latest.number) or _unlisted_errors(
        repository, reviewed, merged, listed
    )


def _base_merged_trees(
    entry: "dict[str, Any]", merged: str, repository: Path
) -> "tuple[list[str], str | None, str | None, str | None]":
    """Resolve `base_commit` and read both tree ids; any Git failure is an error, never a pass."""
    try:
        base = checked_commit(entry["repository"], entry.get("base_commit"))
        base_tree = _query(repository, "rev-parse", f"{base}^{{tree}}")
        merged_tree = _query(repository, "rev-parse", f"{merged}^{{tree}}")
    except WorkspaceError as error:
        return [f"{DIFF_GATE}: {error}"], None, None, None
    if base_tree is None or merged_tree is None:
        return [
            f"{DIFF_GATE}: git could not read the tree ids of base_commit {base[:12]} and merged_head {merged[:12]}"
        ], None, None, None
    return [], base, base_tree, merged_tree


def _empty_diff_error(
    base: "str | None", merged: str, base_tree: "str | None", merged_tree: "str | None"
) -> "list[str]":
    """The empty-PR-diff error when both tree ids were read and are equal; empty otherwise."""
    if base is None or base_tree is None or merged_tree is None or base_tree != merged_tree:
        return []
    return [
        f"{DIFF_GATE}: merged PR diff is empty: base_commit {base[:12]} and merged_head {merged[:12]} "
        f"share tree {base_tree[:12]}"
    ]


def _merge_gate_errors(
    project: Path, state: "dict[str, Any]", entry: "dict[str, Any]", request: "dict[str, Any]",
    repository: Path, ref: str,
) -> "list[str]":
    if request.get("merged_head") is None:
        return [f"{DIFF_GATE}: a merged record needs merged_head, the head that was merged"]
    try:
        merged = checked_commit(entry["repository"], request["merged_head"])
    except WorkspaceError as error:
        return [f"{DIFF_GATE}: {error}"]
    base = base_tree = merged_tree = None
    failures: "list[str]" = []
    if has_code_task(state):
        failures, base, base_tree, merged_tree = _base_merged_trees(entry, merged, repository)
        if failures:
            return failures
    branch_head = _query(repository, "rev-parse", ref)
    # The merged head may be ahead of the local branch (a suggestion committed on the host), so a
    # descendant of the branch head is accepted; it still needs a round of its own below.
    if branch_head is not None and branch_head != merged and not _descends(repository, branch_head, merged):
        return [
            f"{DIFF_GATE}: merged_head {merged[:12]} is not the head of branch {entry['branch']} ({branch_head[:12]})"
        ]
    if request.get("fix_commits") is not None:
        errors = fix_commit_errors(project, entry, repository, merged, request["fix_commits"])
    else:
        errors = _fix_hint(project, entry, merged, round_errors(project, "diff", entry["path"], merged))
    if errors:
        return errors
    return _empty_diff_error(base, merged, base_tree, merged_tree)


def delivery_gate_errors(
    project: Path, state: "dict[str, Any]", entry: "dict[str, Any]", event: str, request: "dict[str, Any]"
) -> "list[str]":
    """The diff gate at a release, a merge record, or a closure; which events owe a round is `rules.diff_events`.

    A project with no delivery target (policy 0 and 1, or policy 2 before one is set) keeps the 0.37 order:
    the record check runs first, whatever the event. With a target, an event that owes nothing returns first.
    The obligation keys on a recorded repository worktree, not on a code task: a project that holds no code
    task still owes the round for the branch it delivers.
    A merge request may list `fix_commits`: the commits after the reviewed head, checked by ancestry.
    """
    if not workspace_lib.is_goldfish_gated(state) or not entry.get("repository"):
        return []
    rules = workspace_lib.delivery_rules(state)
    incomplete = not entry.get("branch") or not entry.get("path")
    if incomplete and rules.target is None:
        return [NO_BRANCH_OR_PATH]
    if not _owes_round(entry, event, rules):
        return []
    if incomplete:
        return [NO_BRANCH_OR_PATH]
    repository, ref = Path(entry["repository"]), f"refs/heads/{entry['branch']}"
    if event == "closure":
        return _closure_gate_errors(project, entry, rules, repository, ref)
    if event == "merge":
        return _merge_gate_errors(project, state, entry, request, repository, ref)
    try:
        head = diff_version(entry)
    except WorkspaceError as error:
        return [f"{DIFF_GATE}: {error}"]
    errors = upstream_errors(entry, head) if "pull_request" in entry else []
    return errors + round_errors(project, "diff", entry["path"], head)


# --- reporting -----------------------------------------------------------------------------------


POLICY_THREE_INSTANT = "1970-01-01T00:00:00+00:00"


def _at_or_after_instant(value: object, policy: int) -> bool:
    """Whether a recorded time is at or after the Goldfish instant; a missing or unreadable time is not.

    At policy 3 or later the gates are always on, so any recorded time counts.
    """
    return at_or_after(value, POLICY_THREE_INSTANT if policy >= 3 else workspace_lib.GOLDFISH_FROM)


FINDING_SEVERITY = re.compile(r", (Blocker|Major|Nit), ")
FINDING_TRIAGE = re.compile(r" Triage: (FIX|CONTEST|ESCALATE|DECLINE)\.")


def _standing_closed(text: str) -> bool:
    """Whether a round file's `## Confirmation` section names the standing consent as its source."""
    in_confirmation = False
    for line in text.splitlines():
        if line.startswith("## "):
            in_confirmation = line.strip() == "## Confirmation"
        elif in_confirmation and line.startswith(f"Source: {STANDING_PREFIX}"):
            return True
    return False


def _carries_residual(severity: str, triage: str, text: str) -> bool:
    """Whether a finding line is a residual: a Blocker or Major that was not fixed.

    A round closed with the standing consent carries every Blocker and Major whatever its triage: R-GF2 forces
    them all to FIX, so a Blocker the cap leaves open still reads FIX (decision r3-open-blocker).
    """
    if severity not in ("Blocker", "Major"):
        return False
    return triage != "FIX" or _standing_closed(text)


def _unreadable_residuals(project: Path, rounds: "list[Round]") -> "list[dict[str, str]]":
    """Items for round files that `round_documents` skipped and that may be a damaged accepted-residual round."""
    # `round_documents` skips a round file it cannot read or whose marker does not parse. That may be a damaged
    # accepted-residual round, so a file that is unreadable, or that starts like a round marker, is carried as an
    # item that says so. A file that never was a round (a stub, a legacy review) is left out.
    items: "list[dict[str, str]]" = []
    parsed = {found.number for found in rounds}
    for number in round_numbers(project):
        if number in parsed:
            continue
        document = f"{round_name(number)}.md"
        try:
            damaged = read_text(project / document).startswith("<!-- research-goldfish")
            note = f"{document} could not be read as a round; open it for the findings it holds"
        except WorkspaceError:
            damaged = True
            note = f"{document} could not be read; open it for the findings it holds"
        if damaged:
            items.append({"kind": "residual", "text": note, "pointer": document})
    return items


def _round_residuals(project: Path, round_: "Round") -> "list[dict[str, str]]":
    """The residual items of one accepted-residual round document, in the order its findings are listed."""
    document = f"{round_name(round_.number)}.md"
    try:
        text = read_text(project / document)
    except WorkspaceError:
        note = f"{document} could not be read; open it for the findings it holds"
        return [{"kind": "residual", "text": note, "pointer": document}]
    items: "list[dict[str, str]]" = []
    in_findings = False
    unread = 0  # lines of the findings section that are not finding lines: fail closed, say so once
    for line in text.splitlines():
        if line.startswith("## "):
            in_findings = line.strip() == "## Findings"
            continue
        if not in_findings or not line.strip() or line.strip() == "None.":
            continue
        if not line.startswith("- ") or " (" not in line:
            unread += 1
            continue
        identifier, rest = line[2:].split(" (", 1)
        severities = FINDING_SEVERITY.findall(rest)
        severity = severities[0] if len(severities) == 1 else "Major"
        triages = FINDING_TRIAGE.findall(line)
        triage = triages[0] if len(triages) == 1 else ""
        if _carries_residual(severity, triage, text):
            items.append({"kind": "residual", "text": line[2:], "pointer": f"{document}#{identifier}"})
    if unread:
        plural = "s" if unread != 1 else ""
        note = f"{unread} line{plural} of {document} could not be read as findings; open it"
        items.append({"kind": "residual", "text": note, "pointer": document})
    return items


def residual_findings(project: Path) -> "list[dict[str, str]]":
    """Findings a finished project leaves standing, one item each, for a follow-up to carry over.

    For each series (target and worktree) the latest round whose outcome is `accepted-residual` counts, even
    when a later round passed: a delta round can pass without listing the residual, so this errs toward
    carrying an item. An item is a Blocker or Major whose triage is not FIX, so a finding the user accepted as
    residual risk and not one that was fixed. In a round closed with the standing consent every Blocker and
    Major is an item whatever its triage (`_carries_residual`). Finding lines are free text
    (`_finding_line`), so the parser fails closed: a line with several severity or triage tokens reads as a
    Major with no triage, and is carried.
    """
    latest: "dict[tuple[str, str | None], Round]" = {}
    rounds = round_documents(project)
    for item in rounds:
        if item.outcome == "accepted-residual":
            latest[item.key] = item
    items = _unreadable_residuals(project, rounds)
    for round_ in sorted(latest.values(), key=lambda found: found.number):
        items.extend(_round_residuals(project, round_))
    return items


def goldfish_findings(project: Path) -> "list[str]":
    """Warnings from the round documents alone, for the latest round of each target; no Git is read."""
    latest: "dict[tuple[str, str | None], Round]" = {}
    for item in round_documents(project):
        latest[item.key] = item
    found: "list[str]" = []
    for (target, _), item in latest.items():
        if item.outcome == "open":
            found.append(f"Goldfish round {item.number:02d} ({target}) is open; close it")
        elif item.outcome == "reaudit-required":
            found.append(f"Goldfish round {item.number:02d} ({target}) needs its re-audit; open a round")
        elif target in ("spec", "planning"):
            path = project / "spec.md" if target == "spec" else planning_path(project)
            kind = "requirements" if target == "spec" else "planning"
            if path.is_file() and not _covers_current(project, item, kind, path):
                found.append(
                    f"Goldfish round {item.number:02d} covers an earlier version of {SUBJECT[target]}; "
                    "the next confirmation needs a delta round"
                )
    for target in LIGHT_TARGETS:
        if standing_waivers(project, target):
            found.append(
                f"the {SUBJECT[target]} rests on a standing waiver, not a review; "
                "run a round when a fresh agent is available"
            )
        amended = amendment_rounds(project, target)
        if amended:
            found.append(
                f"the {SUBJECT[target]} was amended after its review (round "
                f"{', '.join(f'{number:02d}' for number in amended)}); run a round to review the whole text"
            )
    return found


def _object(value: object) -> "dict[str, Any]":
    return value if isinstance(value, dict) else {}


def _worktree_event_warnings(
    entry: "dict[str, Any]", passed: "set[Any]", rules: "workspace_lib.DeliveryRules"
) -> "list[str]":
    """Release, merge and closure events of one recorded repository worktree with no diff round.

    A release or merge record stores no commit, so the check is that the worktree has a passing diff round
    at all, not that the round covers the commit that shipped. A `kind: none` entry, or one with no recorded
    repository, has no branch and owes nothing.
    """
    if not entry.get("repository"):
        return []
    path = entry.get("path")
    merge = _object(entry.get("merge"))
    release = _object(_object(entry.get("version_line")).get("release"))
    events = [
        (name, stamp)
        for name, stamp in (
            ("release", release.get("recorded_at")),
            ("merge", merge.get("recorded_at") if merge.get("state") == "merged" else None),
        )
        if name in rules.diff_events
    ]
    found = [
        f"the {name} of {path} at {stamp} has no Goldfish diff round"
        for name, stamp in events
        if _at_or_after_instant(stamp, rules.policy)
        and not any(item[0] == "diff" and item[1] == path for item in passed)
    ]
    closed = _object(entry.get("closure")).get("observed_at")
    if workspace_lib.merge_warned(entry, rules) and not merge and _at_or_after_instant(closed, rules.policy):
        found.append(f"worktree {path} was closed at {closed} with no merge recorded")
    return found


def _passed_versions(rounds: "list[Round]", combined: bool) -> "set[tuple[str, str | None, str | None]]":
    """The passing versions by target; at policy 8 one combined round counts as both spec and planning."""
    passed: "set[tuple[str, str | None, str | None]]" = set()
    for item in rounds:
        if item.outcome not in PASSING:
            continue
        pair = _pair_parts(item.resolved)
        if combined and item.target == "planning" and item.worktree is None and pair is not None:
            # One combined round covers both confirmations: each digest counts as its own target.
            passed.update({("spec", None, pair[0]), ("planning", None, pair[1])})
        else:
            passed.add((item.target, item.worktree, item.resolved))
    return passed


def goldfish_event_warnings(project: Path, state: "dict[str, Any]") -> "list[str]":
    """Gate events at or after the instant that no round covers: what an older launcher leaves behind.

    Confirmations are matched to a round by digest. A task start and a release or merge are matched only to
    the presence of a passing design or diff round, because the project records no version for them.
    """
    if not workspace_lib.is_goldfish_gated(state):
        return []
    policy = workspace_lib.delivery_rules(state).policy
    combined = policy >= COMBINED_POLICY
    rounds = round_documents(project)
    passed = _passed_versions(rounds, combined)
    found: "list[str]" = []
    spec_path = project / "spec.md"
    spec_text = read_text(spec_path) if spec_path.is_file() else ""
    headings = [(match.start(), match.group("stamp")) for match in ENTRY_HEADING.finditer(spec_text)]
    for marker in PROPOSAL_MARKER.finditer(spec_text):
        stamp = next((value for position, value in reversed(headings) if position < marker.start()), None)
        target = "spec" if marker.group("kind") == "requirements" else "planning"
        if _at_or_after_instant(stamp, policy) and not any(
            item[0] == target and item[2] == marker.group("sha") for item in passed
        ):
            found.append(
                f"the {target} confirmation {marker.group('review_id')} was recorded at {stamp} with no Goldfish "
                "round for that version"
            )
    if has_code_task(state) and not combined:
        designed = any(item[0] == "design" for item in passed)
        named_roots = recorded_root_paths(state)
        for task in _objects(state.get("tasks")):
            if (
                writes_target_code(task, named_roots=named_roots)
                and _at_or_after_instant(task.get("started_at"), policy)
                and not designed
            ):
                found.append(f"code task {task.get('id')} started at {task['started_at']} with no design round")
    # The worktree obligation is the recorded repository, so it runs for a project with no code task.
    rules = workspace_lib.delivery_rules(state)
    for entry in _objects(state.get("worktrees")):
        found += _worktree_event_warnings(entry, passed, rules)
    return found


def goldfish_warnings(project: Path, state: "dict[str, Any]") -> "list[str]":
    return goldfish_findings(project) + goldfish_event_warnings(project, state)
