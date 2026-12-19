"""The skill text for coordinator mode, automated mode and the two hosts (T08, C7 and C9).

Every check reads the shipped Markdown with its code marks removed and its whitespace collapsed, so a
re-wrap or a changed code mark does not break a sentence match. The host word that was removed from
the skill is built from two halves, so that this file does not name it.
"""

from __future__ import annotations

import ast
import re

import workspace_gates

from tests.conftest import REPO_ROOT

SKILL = REPO_ROOT / "plugins/research/skills/project"
MODES_WORD_CEILING = 1200
REMOVED_HOST = "co" + "dex"
KINDS = {
    "task-change": ("skip", "keep"),
    "replan": ("changed", "none"),
    "task-accept": ("accept", "reject"),
    "project-close": ("close", "continue"),
}


def raw(relative: str) -> str:
    return (SKILL / relative).read_text(encoding="utf-8")


def flat(relative: str) -> str:
    """The file without code marks and with whitespace collapsed."""
    return " ".join(raw(relative).replace("`", "").split())


def test_modes_exists_and_stays_within_its_word_ceiling() -> None:
    assert (SKILL / "references/modes.md").is_file()
    assert len(raw("references/modes.md").split()) <= MODES_WORD_CEILING


def test_skill_md_points_to_modes() -> None:
    # Changed at policy 7 (T10): "At policy 6" became "From policy 6", because policy 7 keeps coordinator mode.
    assert (
        "From policy 6 read [modes.md](references/modes.md) before the first task: coordinator mode is on by "
        "default, so a fresh worker runs each task and task finish needs its recorded attempt."
    ) in flat("SKILL.md")


def test_task_workers_states_the_policy_six_stop() -> None:
    assert (
        "At policy 6 with coordinator on, a host that cannot start a fresh agent stops the work: checkpoint "
        "with stop_reason user-decision and ask the user to turn coordinator off with workflow settings. "
        "Do not continue inline."
    ) in flat("references/task-workers.md")


def test_task_workers_keeps_the_inline_fallback_for_policy_five_and_below() -> None:
    assert (
        "At policy 5 and below, if fresh context, observation, or stopping is unavailable or delegation is "
        "prohibited, continue inline; do not launch a detached CLI workaround."
    ) in flat("references/task-workers.md")


def test_the_worker_reference_names_the_capability_start() -> None:
    # The policy-6 stop is asserted above; this pins the capability, not the host that supplies it.
    text = flat("references/task-workers.md")
    assert "Start one fresh agent per worker or reviewer, with isolated context." in text
    assert "An assessor starts like a worker, with the decision brief as the task." in text


def test_the_reviewer_reference_names_the_capability_start() -> None:
    text = raw("references/goldfish-review.md")
    assert "Start one fresh agent per reviewer with isolated context" in " ".join(text.split())
    assert "task-workers.md" in text
    assert len(text.split()) <= 300


def test_the_two_rewritten_references_do_not_name_the_removed_host() -> None:
    for relative in ("references/task-workers.md", "references/goldfish-review.md", "references/modes.md"):
        assert REMOVED_HOST not in raw(relative).lower(), relative


# The exact replacement sentences that tell a worker which instruction files to read. Each names a
# target repository's convention, never a host.
INSTRUCTION_FILE_SENTENCES = {
    "references/worker-personas.md": (
        "Read the repository's agent instruction files at the root and in the folders you will change "
        "(for example AGENTS.md or CLAUDE.md). If none exists, read the development or contributing "
        "section of the README, then the hook, CI and project configuration."
    ),
    "references/lightweight.md": (
        "Set the delivery target to release when the repository's agent instruction files require a "
        "release record, else merged with a remote, else local."
    ),
    "references/goldfish-personas.md": (
        "that the target follows the repository's rules as its agent instruction files state them"
    ),
}


def test_the_instruction_file_sentences_are_generalized() -> None:
    for relative, sentence in INSTRUCTION_FILE_SENTENCES.items():
        assert sentence in flat(relative), relative


def test_task_workers_documents_the_persona_the_replan_link_and_the_policy_five_limit() -> None:
    text = flat("references/task-workers.md")
    assert "persona" in text and "worker-personas.md" in text
    assert "the worker reads" in text
    assert "modes.md" in text
    assert "## Delegating coordinator mode (policy 5 only)" in raw("references/task-workers.md")
    assert "At policy 6 the two warnings follow coordinator" in text


def test_modes_states_that_the_agent_never_writes_a_confirmation() -> None:
    assert "Never write your own words into a confirmation." in flat("references/modes.md")


def test_modes_states_the_split_rule_and_the_restart_rule() -> None:
    text = flat("references/modes.md")
    assert "Split a task that mixes file work with an external step." in text
    assert (
        "A restart is a new assignment: after task block and task start a fresh worker must complete the task."
    ) in text


def test_modes_states_the_cancel_and_maintenance_rule() -> None:
    assert (
        "With automated on, workflow cancel and workflow maintenance need the user's words in a confirmation."
    ) in flat("references/modes.md")


def test_modes_names_every_gated_kind_and_its_choice_pair() -> None:
    rows = raw("references/modes.md").splitlines()
    for kind, pair in KINDS.items():
        found = [row for row in rows if f"`{kind}`" in row and row.lstrip().startswith("|")]
        assert found, kind
        assert all(f"`{choice}`" in found[0] for choice in pair), (kind, found[0])


def test_the_refusals_reference_has_the_refusal_phrases_and_modes_links_it() -> None:
    assert "[refusals.md](refusals.md)" in raw("references/modes.md")
    text = flat("references/refusals.md")
    for phrase in ("needs a completed worker attempt", "needs a valid decision", "needs the user's words"):
        assert phrase in text, phrase


def test_modes_covers_the_two_options_the_replan_and_the_offer() -> None:
    text = flat("references/modes.md")
    # T10 (policy 7): these assessor and offer words stay for policy-6 projects; the label test below checks that
    # modes.md says "policy 6 only" beside them.
    for needle in (
        "coordinator", "automated", "--replan none", "--replan changed", "--replan-reason", "--start-next",
        "options: null", "automated: false", "execution-changes.md", "authorize", "evidence-round",
        "exhausted", "assessor", "task-accept", "stop_reason user-decision",
    ):
        assert needle in text, needle


def test_modes_is_reachable_from_the_documents_that_change_with_it() -> None:
    for relative in (
        "SKILL.md", "README.md", "references/task-workers.md", "references/review-risk.md",
        "references/automation.md", "references/automation-execution.md",
    ):
        assert re.search(r"\]\((?:references/)?modes\.md\)", raw(relative)), relative


def test_the_options_table_has_the_mode_options_and_the_refusals() -> None:
    text = flat("references/review-risk.md")
    assert "| coordinator | on | policy 6; off: task finish needs no worker attempt or replan |" in text
    # Changed at policy 7 (T10): `automated` ends at policy 7, so its row says policy 6 only.
    assert "| automated | off | policy 6 only; needs coordinator; refused at policy 7 |" in text
    assert "| delegating | off | policy 5 only; coordinator replaces it at policy 6 |" in text
    # Changed at policy 7 (T10): the messages stay and four policy-7 messages join them (test below).
    for message in (
        "options.coordinator needs policy_version 6",
        "options.automated needs policy_version 6",
        "options.delegating needs policy_version 5",
        "options.delegating ends at policy_version 5; this project is at policy_version 6",
        "options.automated needs options.coordinator",
    ):
        assert message in text, message


def test_the_command_references_name_the_new_keys() -> None:
    assert "--replan none|changed --replan-reason" in flat("references/commands.md")
    router = flat("references/automation.md")
    assert "| decide |" in router and "by agent" in router and "by user" in router
    assert "modes.md" in router
    assert router.count("confirmation") >= 3
    assert "records no worker event" in flat("references/automation-execution.md")


def test_stopping_and_schema_name_the_mode_facts() -> None:
    stopping = flat("references/stopping.md")
    assert "an exhausted automated decision, or a host with no fresh agents at policy 6" in stopping
    assert "move_detail" in stopping and "task start" in stopping
    schema = flat("references/workspace-schema.md")
    for needle in (
        # Changed at policy 7 (T10): `policy_version` ranges from 0 to 7 now.
        "policy_version (0 to 8)", "coordinator", "automated", "automated_decisions", "mode_counters",
        "replan", "persona",
    ):
        assert needle in schema, needle


def test_the_skill_readme_has_a_modes_paragraph() -> None:
    text = raw("README.md")
    assert "## Modes" in text and "references/modes.md" in text


MIN_FRAGMENT = 8


def script_strings() -> set[str]:
    """Every str constant in the skill's scripts (adjacent literals joined, comments excluded)."""
    found: set[str] = set()
    for path in sorted((SKILL / "scripts").glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                found.add(node.value)
    return found


def cell_matches(cell: str, constants: set[str]) -> bool:
    """True when the cell has a fragment and each fragment occurs inside one script string."""
    fragments = [part.strip() for part in re.split(r"\.\.\.|<[^>]*>", cell)]
    fragments = [part for part in fragments if len(part) >= MIN_FRAGMENT]
    return bool(fragments) and all(any(part in text for text in constants) for part in fragments)


def refusal_cells() -> list[str]:
    """The Fixed text begins cell of every row of the first table of refusals.md, code marks removed."""
    rows = [line for line in raw("references/refusals.md").splitlines() if line.startswith("|")]
    cells = []
    for line in rows[2:]:
        if not line.strip():
            break
        cells.append(line.strip().strip("|").split(" | ")[1].replace("`", "").strip())
    return cells


def test_refusals_cells_match_script_strings() -> None:
    constants = script_strings()
    cells = refusal_cells()
    assert len(cells) >= 19, len(cells)
    assert [cell for cell in cells if not cell_matches(cell, constants)] == []


def test_refusals_cell_check_rejects_a_mutated_cell() -> None:
    constants = script_strings()
    cell = refusal_cells()[0]
    assert cell_matches(cell, constants)
    assert not cell_matches(cell + " zzz-not-in-any-script", constants)
    assert not cell_matches("...", constants)
    assert not cell_matches("<kind> short", constants)


# --- lightweight mode (policy 7, T10) ------------------------------------------------------------------------
LIGHTWEIGHT = "references/lightweight.md"
# 1300 to 1560: the 18 round-6 doc rules (closure, replay, ledger, standing limits, stale opt-in) are 290 words.
LIGHTWEIGHT_WORD_CEILING = 1560
# One entry per rule that only the prose of lightweight.md carries (no tool event or gate reads it). The key names
# the rule; the value is the sentence that states it, with code marks removed and whitespace collapsed.
PROSE_RULES = {
    "root": (
        "Use the root of $RESEARCH_WORKSPACE, else the one root that find-roots reports, else end the run blocked."
    ),
    "look-alike": "One look-alike on the same repository resumes; any other match starts a new project.",
    "tags": "Pick 1 to 5 tags from suggest-tags.",
    "duplicate": "A duplicate refusal resumes the existing project.",
    "trust-cannot-tell": "The CLI cannot tell a prompt the host sent from text you wrote.",
    "trust-never-write": "Never write an opt-in yourself.",
    "trust-quote": "Quote only, verbatim, the prompt that started or instructed the run.",
    "no-fresh-agents": (
        "A host with no fresh agents ends the run blocked at the first need for one, the spec round included. Name the "
        "fix command."
    ),
    "gh-login": "If gh or glab is not logged in, end the run blocked with the fix command.",
    "seed-push-mr-commit": (
        "The tool sees no first commit, push, draft MR, project commit or git fetch. Run each yourself."
    ),
    "ci-read": (
        "At each task finish record gh pr checks (or glab ci status) with record-evidence, then start the next "
        "ready task."
    ),
    "ci-merge-waits": "Only the merge waits for green CI. A red run adds a fix task.",
    "merge-method": "Merge with the repository default method, read from its recent merges, else squash.",
    "delivery-target": (
        "Set the delivery target to release when the repository's agent instruction files require a "
        "release record, else merged with a remote, else local."
    ),
    "context-pressure": (
        "On context-pressure write the checkpoint and the resume prompt; the automation agent opens the next "
        "session."
    ),
    "scope-widening": (
        "Record scope widening with workflow dangerous, category scope, before the work starts: no tool event "
        "sees it."
    ),
    "declined-follow-ups": (
        "Decline the reflection follow-up items: list them in the handover and write no Follow-up bullets."
    ),
    "keep-worktree": "Keep every worktree: record close with decision keep and standing consent.",
    "final-diff-never-waived": "The final diff review is never waived.",
    "tests-scope": (
        "Run the changed-scope tests of each task, and the full run before the merge and before project-close."
    ),
    "cancel": "Cancel only when the objective is impossible or superseded.",
    # Round 6 (T17): each sentence below answers a finding of the final diff review.
    "both-modes": "This holds in both modes, new normal-mode projects too.",
    "standing-settings": (
        "A standing confirmation in settings cannot change options: turning lightweight on needs a new opt_in_text."
    ),
    "local-only-reason": "The tool refuses a new local_only exemption at policy 2 and above.",
    "remove-category": (
        "worktree-remove is a ledger category that cannot occur in lightweight: remove is refused."
    ),
    "common-fields": "id and expected_revision are common request fields.",
    "cancel-standing": 'cancel and maintenance still carry confirmation: {"standing": "<opt-in id>"}.',
    "blocker-reaudit": "Only a Blocker forces a re-audit of the spec or planning.",
    "push-replaces-wait": (
        "Each code task pushes at its end. Record the CI read as record-evidence of gh pr checks, because "
        "workflow wait needs a BLOCKED task."
    ),
    "final-gate-mechanism": "The final gate is not a plan-level verify task.",
    "closure-sequence": (
        "The version bump belongs to the last code task. Run gate-run at full after the bump and before gh pr "
        "merge: the merge record gate blocks only the record"
    ),
    "trailing-task": (
        "A trailing non-code task that changes the tree needs a new code task for a full run: gate-run refuses "
        "non-code tasks."
    ),
    "replayed-prompt": (
        "A replayed prompt after a turn-off writes a new opt-in, because the CLI cannot tell host text from agent "
        "text. The host must not resume a run with the prompt after a user turned lightweight off."
    ),
    "ledger-advisory": (
        "The ledger is advisory and self-reported. accept_dirty, retarget and maintenance under standing consent "
        "write no entry."
    ),
    "turn-on-new-text": (
        "A turn-on through settings needs a new opt_in_text: the user's words alone do not re-enable an old opt-in."
    ),
    "gates-standing": (
        "Under standing consent you approve a gate command only when it is a gate-discover command, or the command "
        "already approved under its id, plus safe extra arguments (R-GATE6; weakening options are refused), and you "
        "waive no gate except no-repository (R-GATE5). This check guards only an agent that does not edit the "
        "repository."
    ),
    "gate-scope-rows": "see the gate-scope rows of refusals.md",
    "closure-unenforced": "The tool does not enforce this order.",
    "follow-up-standing": (
        "The tool accepts follow-up --agreement standing:<opt-in id> for any DONE lightweight source. Creating only "
        "the residual project is a rule for you: the tool does not check it."
    ),
    "stale-opt-in": (
        "A different or later prompt that arrives with an old expected_revision after an opt-in record exists "
        "gets a stale-revision conflict, not a migration refusal."
    ),
    "task-change-gate": "The replan, task-change and project-close gates read the records since the last turn-off.",
}
# The tool-backed rules of lightweight.md, stated once each so a reader finds them in one place.
TOOL_RULES = {
    "mode": "options.mode takes normal (the default) or lightweight at policy 7 and later.",
    "automated-refused": "The tool refuses options.automated at policy 7 and later; it offers no automated mode.",
    "opt-in-start": 'start --create --mode lightweight --opt-in-text "<prompt>"',
    "opt-in-midproject": (
        'Mid-project, in any phase, send workflow settings with options {"mode": "lightweight"} and opt_in_text.'
    ),
    "opt-in-below-six": "A project below policy 6 cannot opt in.",
    "risk-standard": "It sets review_risk to standard",
    "turn-off": "A later prompt turns it off: options.mode normal with the user's words.",
    "standing-form": 'Where a gate needs the user\'s words, send {"standing": "<opt-in id>"}',
    "standing-written": "Never write a standing: source yourself: the tool refuses it.",
    "local-only": "local_only exemptions cannot occur at policy 7 and later.",
    "decide": "It takes no assessor: you rate your own confidence.",
    "design-exempt": "The design round is exempt: waive it with a reason and standing consent.",
    "spec-planning": "one combined round and at most one re-audit each",
    "fix-only": "Under standing consent every Blocker and Major is FIX.",
    "no-waiver": "The tool refuses a waiver of the spec, planning or diff review.",
    "diff-cap": "The final diff round is combined and has at most 3 rounds: the first and 2 re-audits.",
    "residual": "After round 3 an open Blocker or Major closes accepted-residual and the project merges.",
    "advisory": "The advisory at round 5 (8 for diff) is answered by standing consent.",
    "follow-up": "follow-up --agreement standing:<opt-in id>",
    "one-follow-up": "One follow-up project per source carries every residual.",
    "ledger": "Record each dangerous action with workflow dangerous",
    "ledger-render": "finalize renders the ledger as ## Dangerous actions in the handover",
    "cancel-ledger": "cancel needs a dangerous_id that names any earlier scope entry of the ledger.",
    "full-run": "A policy 7 or later project needs a passing full gate run on the current tree before a merge record",
    "remove-refused": "Worktree remove stays refused.",
}


def lightweight_text() -> str:
    assert (SKILL / LIGHTWEIGHT).is_file(), "references/lightweight.md is missing"
    return flat(LIGHTWEIGHT)


def test_lightweight_exists_and_stays_within_its_word_ceiling() -> None:
    lightweight_text()
    assert len(raw(LIGHTWEIGHT).split()) <= LIGHTWEIGHT_WORD_CEILING - 40, "keep 40 words of headroom"


def test_lightweight_drops_the_stale_phrases() -> None:
    text = lightweight_text()
    for stale in ("R-GATE1 to R-GATE4", "the spec's", "may only set mode lightweight", "refuses a new one"):
        assert stale not in text
    assert text.count("cancel needs") == 1


def test_lightweight_states_each_prose_only_rule() -> None:
    text = lightweight_text()
    assert [name for name, sentence in PROSE_RULES.items() if sentence not in text] == []


def test_lightweight_states_each_tool_backed_rule() -> None:
    text = lightweight_text()
    assert [name for name, sentence in TOOL_RULES.items() if sentence not in text] == []


def test_lightweight_no_longer_names_a_skip_gate() -> None:
    assert "replan, skip" not in lightweight_text()


def test_lightweight_does_not_name_the_removed_host() -> None:
    assert REMOVED_HOST not in lightweight_text().lower()


def test_lightweight_is_linked_from_the_entry_the_commands_and_the_personas() -> None:
    assert "[lightweight.md](references/lightweight.md)" in raw("SKILL.md")
    assert "[lightweight.md](lightweight.md)" in raw("references/commands.md")
    assert "[lightweight.md](lightweight.md)" in raw("references/worker-personas.md")
    for relative in ("references/modes.md", "references/review-risk.md", "references/stopping.md"):
        assert "(lightweight.md)" in raw(relative), relative


def test_the_coding_worker_persona_is_named_by_its_section() -> None:
    assert "Coding worker section of [worker-personas.md](worker-personas.md)" in flat("references/task-workers.md")


def test_the_skill_entry_names_both_modes_files() -> None:
    text = flat("SKILL.md")
    assert "In lightweight mode (the prompt opts in, or options.mode is lightweight) read" in text
    assert "From policy 6 read [modes.md](references/modes.md) before the first task" in text


def test_modes_labels_the_offer_and_the_assessor_as_policy_six_only() -> None:
    text = flat("references/modes.md")
    assert "## Automated mode: the offer (policy 6 only)" in text
    assert "At policy 6 only, with automated on, record each choice" in text
    assert "For a consequential kind at policy 6, start a fresh agent as assessor" in text
    assert "At policy 7 automated ends and options.mode replaces it" in text


def test_the_options_table_and_messages_cover_policy_seven() -> None:
    text = flat("references/review-risk.md")
    assert "| automated | off | policy 6 only; needs coordinator; refused at policy 7 |" in text
    assert "| mode | normal | policy 7 and later; lightweight needs coordinator and an opt-in |" in text
    for message in (
        "options.automated ends at policy_version 6; this project is at policy_version 7",
        "options.mode must be one of normal, lightweight",
        "options.mode lightweight needs options.coordinator",
        "options.mode lightweight needs an opt_in record",
    ):
        assert message in text, message
    assert "Lightweight mode fixes the risk at standard" in text


def test_the_schema_reference_has_policy_seven() -> None:
    text = flat("references/workspace-schema.md")
    for needle in (
        "policy_version (0 to 8)", "opt_in", "dangerous_actions", "mode (normal or lightweight",
        "migrate-policy --to 7", "A new project starts at policy 8",
    ):
        assert needle in text, needle
    assert "starts at policy 6" not in text


def test_the_router_names_the_policy_seven_keys() -> None:
    text = flat("references/automation.md")
    for needle in ("opt_in_text", "standing", "dangerous_id", "| dangerous |", "(policy 6)"):
        assert needle in text, needle


def test_the_gates_reference_names_scope_and_the_full_run_rules() -> None:
    text = flat("references/gates.md")
    for needle in (
        "scope (changed or full)", "accepts_paths", "tests_dir", "gate-run takes task and an optional scope",
        "gate-scope", "Diff coverage and the coverage-missing refusal apply only to a full run",
        "scope must be changed or full",
    ):
        assert needle in text, needle


def test_follow_up_and_goldfish_and_stopping_name_lightweight() -> None:
    assert "--agreement standing:<opt-in id>" in flat("references/tags-and-follow-up.md")
    assert "lightweight.md" in raw("references/goldfish-review.md")
    assert "In lightweight mode a host with no fresh agents is blocked" in flat("references/stopping.md")
    assert "lightweight" in flat("references/design-document.md")


def test_the_skill_readme_and_agents_name_lightweight() -> None:
    assert "lightweight" in raw("README.md")
    agents = " ".join((REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8").split())
    assert "except in lightweight mode, which keeps every worktree and never records a removal" in agents


REFUSAL_FRAGMENTS = (
    "start --mode lightweight and --opt-in-text go together", "is blank; it must be non-empty text",
    "an opt-in request takes only id, expected_revision", "an opt-in needs policy_version 6 or later",
    "the opt-in stopped: the migration to policy 7 was refused:", "standing consent needs options.mode lightweight",
    "the opt-in text no longer matches its sha256", "a source starting with 'standing:' is written by the tool",
    "standing consent replaces source and response",
    "migrate-policy --to 7 needs policy_version 6", "migrate-policy --to 2 needs --target",
    "workflow cancel and maintenance need the user's consent in lightweight mode",
    "decide at policy 7 or later records the agent's judgment in lightweight mode only",
    "lightweight decide records the agent's own judgment: by must be agent", "lightweight decide takes kind",
    "lightweight decide takes no assessor", "lightweight mode needs a valid decision:",
    "workflow dangerous needs policy_version 7", "category must be one of:", "undo must say how to reverse the action",
    "workflow cancel needs dangerous_id naming a 'scope' entry", "the ledger is written by the tool:",
    "lightweight mode refuses a waiver of the", "standing consent allows only FIX on a Blocker or Major",
    "is scope changed and no other code task is open", "scope must be changed or full",
    "accepts_paths must be true or false", "tests_dir must be a relative directory",
    "gate-scope: a project at policy 7 or later needs a passing gate run with scope full",
    "worktree close: recording remove is refused in lightweight mode",
    "options.mode lightweight needs an opt_in record",
    "turning options.mode lightweight on needs a new opt-in prompt: send workflow settings with opt_in_text",
    "a standing confirmation can only waive no-repository; waiving any other check needs the user's words",
    "a standing confirmation can only approve a command that is one the repository discovery lists for its kind, "
    "or the command already approved under its id, plus only quiet or verbose switches, -x, coverage options and "
    "existing repository paths; any other command needs the user's words",
    "approval-invalid: the repository discovery could not be read (",
    "a standing confirmation cannot remove an approved command without approving a replacement of its kind that "
    "passes the same check; removing a command needs the user's words",
    "a settings change with standing consent is refused; turning lightweight on needs opt_in_text, anything else "
    "needs the user's words",
    "the migration journaled for revision ... came from another prompt; send that prompt to finish the opt-in, or "
    "read the project again",
    "the opt-in stopped: the migration to policy 7 returned no revision (its journal is from an older tool); read the "
    "project again and send the opt-in at its current revision",
    "follow-up --agreement standing:<id> needs the source project's project.json to check the opt-in, but",
)


def test_the_refusal_table_has_a_row_for_each_policy_seven_text() -> None:
    cells = refusal_cells()
    missing = [fragment for fragment in REFUSAL_FRAGMENTS if not any(fragment in cell for cell in cells)]
    assert missing == []
    assert len(cells) >= 19 + len(REFUSAL_FRAGMENTS)


def test_round_six_doc_fixes_in_the_other_references() -> None:
    refusals = flat("references/refusals.md")
    assert "opaque row ids with gaps" in refusals
    assert "start at R-START1" not in refusals
    assert "Rows are grouped by topic." in refusals
    gates_text = flat("references/gates.md")
    assert (
        "Under standing consent, the agent approves a command only when its argv is a gate-discover command, or the "
        "command already approved under its id, plus a few extra arguments"
    ) in gates_text
    assert "Weakening options are refused in the argv, base included: --exit-zero, --exclude," in gates_text
    for option in sorted(workspace_gates.WEAKENING_OPTIONS):
        assert f"`{option}`" in raw("references/gates.md"), option
    assert "Short options are screened by prefix: any argument that is not a -- option" in gates_text
    assert "This check guards only an agent that does not edit the repository" in gates_text
    assert "(R-GATE8)" in gates_text and "mypy -p pkg" in gates_text and "uvx" in gates_text
    refusal_rows = raw("references/refusals.md")
    assert "| R-OPT15 | `the migration journaled for revision" in refusal_rows
    assert "| R-OPT16 | `the opt-in stopped: the migration to policy 7 returned no revision" in refusal_rows
    assert "| R-GATE7 | `approval-invalid: the repository discovery could not be read" in refusal_rows
    assert "| R-GATE8 | `a standing confirmation cannot remove an approved command" in refusal_rows
    assert "label of the design" not in refusals
    assert (
        "The rows remove, keep, worktree gone, cancel and maintenance are policy 6 rows: they apply while "
        "options.automated is on."
    ) in refusals
    personas = flat("references/worker-personas.md")
    assert (
        "Mark a task DONE after acceptance or, in lightweight, after recording a task-accept decision, which no "
        "gate checks."
    ) in personas
    assert "the spec's" not in personas
    assert "Policy 7 uses no assessor: you rate your own confidence." in personas
    assert (
        "Record the CI read as record-evidence of gh pr checks, because workflow wait needs a BLOCKED task."
    ) in personas
    assert "Policy 7 uses no assessor." in flat("references/modes.md")
    gates = flat("references/gates.md")
    assert "Policy 7 adds two rules in both modes, with the cause gate-scope." in gates
    assert "a changed hub module (one that more than half of the tests import) or a non-Python file" in gates
    skill = flat("SKILL.md")
    assert "ask if none or several exist (lightweight: end blocked)." in skill
