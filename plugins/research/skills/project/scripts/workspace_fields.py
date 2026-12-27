"""The key sets of every closed request object, in one leaf module.

Eleven readers used to keep their own literal copy of these sets, so the checker that refused a request,
the validator that judged saved state and `workflow <action> --schema` could disagree. Each reader now
imports the table here and formats `FieldErrors` in its own words.

This module imports nothing from the workspace, so `workspace_lib` can read it at module level.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# Checkpoint continuation. A request may also carry `import_legacy`; checkpoint metadata may not.
CONTINUATION_FIELDS = frozenset(
    {
        "next", "questions", "pointers", "partial", "ownership", "effects", "lessons", "do_not", "session",
        "stop_reason", "dangerous_actions",
    }
)

FINDING_FIELDS = frozenset(
    {"id", "reviewer", "severity", "scope", "summary", "triage", "evidence", "resolution", "artifact"}
)
FINDING_REQUIRED = frozenset({"id", "reviewer", "severity", "scope", "summary", "triage"})
OPERATION_FIELDS = {
    "open": frozenset({"operation", "target", "worktree", "commit", "stages"}),
    "close": frozenset({"operation", "round", "reports", "findings", "confirmation"}),
    "waive": frozenset({"operation", "target", "worktree", "commit", "reason", "confirmation", "reuses"}),
    "amend": frozenset({"operation", "target", "kind", "reason", "confirmation"}),
}
OPERATION_REQUIRED = {
    "open": frozenset({"target", "stages"}),
    "close": frozenset({"round", "reports", "findings"}),
    "waive": frozenset({"target", "reason", "confirmation"}),
    "amend": frozenset({"target", "kind", "reason"}),
}

_PROMOTION = frozenset({"topic", "body", "description", "kind", "scope", "expected_sha256"})
_PROMOTION_REQUIRED = frozenset({"topic", "body", "expected_sha256"})
_AUTHORIZATION = frozenset({"required", "status", "scope", "source", "authorized_at"})

# The optional delivery records of a worktree entry, and the name that makes it a reference root.
WORKTREE_OPTIONAL_FIELDS = frozenset({
    "name", "pull_request", "pr_exemption", "version_line", "version_exemption", "merge", "version_exemption_replaced",
    "pr_exemption_replaced",
})
# The keys of the record a release leaves when it replaces a version exemption: the old exemption, then the release.
EXEMPTION_REPLACED_FIELDS = frozenset({
    "reason", "source", "response", "replaced_at", "replaced_source", "replaced_response",
})

# Automated mode (policy 6): the keys of a `decide` request and of a stored decision, and the decision constants.
# `workspace_lib` (the record validator), `workspace_session` (the readers) and `workspace_workflows` (the
# builder) all read them here, so no message hard-codes a number.
DECIDE_FIELDS = frozenset({
    "by", "kind", "subject", "options", "choice", "evidence", "confidence", "proposer", "assessor",
    "confirmation",
})
DECIDE_REQUIRED = frozenset({"by", "kind", "subject", "choice"})
DECIDE_AGENT_REQUIRED = frozenset({"evidence", "confidence", "proposer"})
DECISION_RECORD_FIELDS = frozenset({
    "id", "kind", "subject", "options", "choice", "evidence", "confidence", "proposer", "assessor",
    "round", "outcome", "recorded", "confirmation", "revision", "judged", "automated_off",
})
DECISION_OUTCOMES = ("decision", "evidence-round", "exhausted")
# The kinds a gate or a prose rule reads, each with its closed choice pair; any other kind is free.
DECISION_CHOICES = {
    "task-change": ("skip", "keep"), "replan": ("changed", "none"),
    "task-accept": ("accept", "reject"), "project-close": ("close", "continue"),
}
# The kinds that need an independent assessor; every other kind is self-rated.
CONSEQUENTIAL_KINDS = ("task-change", "task-accept", "project-close")
DECISION_THRESHOLD = 0.9
MAX_EVIDENCE_ROUNDS = 3

# The gate profile (`gates` field of project.json): the kinds an approved command may have, the kinds a waiver may
# name (`no-repository` is a scope: a target that is not a repository cannot be gated), and the three kinds every
# gated project needs a command or a waiver for.
GATE_KINDS = ("lint", "types", "tests", "format")
GATE_REQUIRED_KINDS = ("lint", "types", "tests")
GATE_NO_REPOSITORY = "no-repository"
GATE_WAIVER_KINDS = (*GATE_KINDS, GATE_NO_REPOSITORY)
GATES_FIELDS = frozenset({"enabled", "commands", "approval", "waiver", "base_commit", "sources", "worktrees"})
GATES_REQUIRED = frozenset({"enabled", "commands", "approval", "waiver"})

# Lightweight mode (policy 7 or later): the keys of the stored opt-in record and of one
# dangerous-action ledger entry, and the ledger's closed categories. `workspace_lib` validates them;
# the writers build them.
OPT_IN_FIELDS = frozenset({"id", "text", "sha256", "recorded_at", "revision"})
DANGEROUS_ENTRY_FIELDS = frozenset(
    {"id", "category", "action", "evidence", "undo", "recorded_at", "revision", "standing"}
)
DANGEROUS_CATEGORIES = (
    "delete-outside-worktree", "history-rewrite", "worktree-remove", "production-write", "publish-external",
    "money-or-credentials", "scope",
)

# A shape name maps to (allowed, required).
NESTED_INPUTS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "confirmation": (frozenset({"source", "response"}), frozenset({"source", "response"})),
    # The input form where the user's words go: the stored shape, or `{"standing": "<opt-in id>"}` alone, which
    # the normalizer turns into the stored shape before any site reads it. Without `standing` the request is
    # checked against the stored shape, so its refusals are unchanged.
    "confirmation_input": (frozenset({"source", "response", "standing"}), frozenset()),
    "authorization": (_AUTHORIZATION, _AUTHORIZATION),
    "receipt": (
        frozenset({"kind", "value", "destination", "timestamp"}),
        frozenset({"kind", "value", "destination", "timestamp"}),
    ),
    "continuation": (CONTINUATION_FIELDS | {"import_legacy"}, frozenset()),
    "triage_item": (
        frozenset({"section", "disposition", "reason", "promotion"}),
        frozenset({"section", "disposition", "reason"}),
    ),
    "triage_promotion": (_PROMOTION, _PROMOTION_REQUIRED),
    "triage_promotion_journal": (_PROMOTION | {"entry_id"}, _PROMOTION_REQUIRED | {"entry_id"}),
}

# An action maps to its request keys that hold a nested object, in the order they are checked. A key
# ending in `[]` is a list of that shape.
ACTION_NESTED: dict[str, tuple[tuple[str, str], ...]] = {
    "worktree": (("confirmation", "confirmation_input"), ("continuation", "continuation")),
    "authorize": (("authorization", "authorization"), ("continuation", "continuation")),
    "receipt": (("receipt", "receipt"),),
    "checkpoint": (("continuation", "continuation"),),
    "round": (("continuation", "continuation"),),
    "confirm": (("continuation", "continuation"),),
    "retarget": (("confirmation", "confirmation_input"),),
    "settings": (("confirmation", "confirmation_input"),),
    "correct": (("continuation", "continuation"),),
    "reconcile": (("continuation", "continuation"),),
    "finalize": (("continuation", "continuation"),),
    "maintenance": (("continuation", "continuation"), ("confirmation", "confirmation_input")),
    "cancel": (("continuation", "continuation"), ("confirmation", "confirmation_input")),
    "decide": (("confirmation", "confirmation"),),
    "gates": (("confirmation", "confirmation_input"),),
}

# Nested objects an action cannot do without: absent, they are refused as `key: expected a JSON object`.
NESTED_REQUIRED: dict[str, frozenset[str]] = {
    "worktree": frozenset({"confirmation"}),
    "retarget": frozenset({"confirmation"}),
    "settings": frozenset({"confirmation"}),
    "gates": frozenset({"confirmation"}),
}


@dataclass(frozen=True)
class FieldErrors:
    """What is wrong with one object's keys; each caller formats it in its own words."""

    not_object: str | None = None
    unknown: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.not_object or self.unknown or self.missing)


def field_errors(value: Any, allowed: Any, required: Any = frozenset()) -> FieldErrors:
    """Compare an object's keys with the allowed and required sets; sorted, and never raises."""
    if not isinstance(value, dict):
        return FieldErrors(not_object=type(value).__name__)
    return FieldErrors(None, sorted(value.keys() - allowed), sorted(set(required) - value.keys()))
