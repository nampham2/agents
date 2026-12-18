# Refusals of coordinator, automated and lightweight modes

Read this only when a mode refusal needs its next step. Each row gives the leading fixed text; the
tool fills the braces. The codes are opaque row ids with gaps, not text the tool prints. Rows are
grouped by topic. The mode gate's findings may begin
with `task <id>: ` or `task <id> cannot finish: `. The rows `remove`, `keep, worktree gone`,
`cancel` and `maintenance` are policy 6 rows, applying while `options.automated` is on. Modes:
[modes.md](modes.md), [lightweight.md](lightweight.md).

# Refusals of coordinator, automated and lightweight modes

Read this only when a mode refusal needs its next step. Each row gives the leading fixed text; the
tool fills the braces. The codes are opaque row ids with gaps, not text the tool prints. Rows are
grouped by topic. The mode gate's findings may begin
with `task <id>: ` or `task <id> cannot finish: `. The rows `remove`, `keep, worktree gone`,
`cancel` and `maintenance` are policy 6 rows, applying while `options.automated` is on. Modes:
[modes.md](modes.md), [lightweight.md](lightweight.md).

# Refusals of coordinator, automated and lightweight modes

Read this only when a coordinator-mode, automated-mode or lightweight-mode refusal needs its next
step. Each row gives the leading, fixed part of the text; the tool fills the braces. The codes are
this file's own lookup labels, not text the tool prints. They are opaque row ids with gaps: a
missing number is no missing row, and no label points into a design document. The findings of the
mode gate may begin with `task <id>: ` or `task <id> cannot finish: `; the fixed text follows that
prefix. The `cancel` and `maintenance` rows share one text: the tool prints the action name for
`<action>`. Modes are described in [modes.md](modes.md) and [lightweight.md](lightweight.md). Rows
are grouped by topic. The rows `remove`, `keep, worktree gone`, `cancel` and
`maintenance` are policy 6 rows: they apply while `options.automated` is on. A row that shares a
text with another names both causes.

| Code | Fixed text begins | Next step |
| --- | --- | |
| G0 | `coordinator mode cannot read the worker attempts:` | |
| G1 | `coordinator mode: attempt ... is still open` | |
| G2 | `coordinator mode needs a completed worker attempt` | |
| R2 | `coordinator mode needs a replan statement` | |
| K1 | `coordinator mode: effect.kind cannot change from` | |
| C0 | `assignment_counter is written by the tool:` | |
| A1 | `authorization can change only through 'workflow authorize'` | |
| B0 | `task ... cannot finish: --backfill is refused in coordinator mode` | |
| RA | `--replan applies only to task finish` | |
| R0 | `--replan needs coordinator mode` | |
| R1 | `--replan takes none or changed, with --replan-reason` | |
| R3 | `--start-next is refused with --replan changed` | |
| valid decision prefix | `automated mode needs a valid decision: ` | |
| no decision | `no current '<kind>' decision for` | |
| evidence round | `... is at evidence round` | |
| exhausted | `... is exhausted after` | |
| chose not | `... chose '...', not '...'` | |
| stale | `the '<kind>' decision for ... is stale` | |
| remove | `worktree close: recording remove is refused while options.automated is on` | |
| keep, worktree gone | `the worktree is missing; restore it or record its removal:` | |
| cancel | `workflow <action> needs the user's words while options.automated is on` | |
| maintenance | `workflow <action> needs the user's words while options.automated is on` | |
| R-START1 | `start --mode lightweight and --opt-in-text go together` | |
| R-OPT1 | `... is blank; it must be non-empty text` | |
| R-OPT2 | `... contains '<!--', which could forge a record marker` | |
| R-OPT3 | `... has a line that starts with '#', which would add a heading to the record` | |
| R-OPT5 | `an opt-in request takes only id, expected_revision, tokens, options and opt_in_text; remove` | |
| R-OPT6 | `an opt-in needs policy_version 6 or 7; this project is at policy` | |
| R-OPT13 | `the opt-in stopped: the migration to policy 7 was refused:` | |
| mode needs coordinator | `options.mode lightweight needs options.coordinator; turn coordinator on` | |
| mode needs opt-in | `options.mode lightweight needs an opt_in record` | |
| mode value | `options.mode must be one of ...` | |
| automated at 7 | `... ends at policy_version <n>; this project is at policy_version <n>` | |
| R-STD1 | `standing consent needs options.mode lightweight; this project is in normal mode` | |
| R-STD2 | `standing consent names <id>, but ...; cite the current opt_in id` | |
| R-STD3 | `the opt-in text no longer matches its sha256; standing consent is refused until a new opt-in is recorded` | |
| stored opt-in bad | `the stored opt_in is malformed:` | |
| R-STD4 | `a source starting with 'standing:' is written by the tool` | |
| R-STD5 | `standing consent replaces source and response; send` | |
| R-STD7 | `a settings change with standing consent is refused; turning lightweight on needs opt_in_text, anything else needs the user's words` | |
| R-OPT15 | `the migration journaled for revision ... came from another prompt; send that prompt to finish the opt-in, or read the project again` | |
| R-OPT16 | `the opt-in stopped: the migration to policy 7 returned no revision (its journal is from an older tool); read the project again and send the opt-in at its current revision` | |
| R-MIG1 | `migrate-policy --to 7 needs policy_version 6; this project is at policy` | |
| R-MIG2 | `migrate-policy --to 2 needs --target, the delivery target to record` | |
| R-MIG3 | `--target is read only with --to 2; policy 7 keeps the delivery target` | |
| R-LW1 | `workflow cancel and maintenance need the user's consent in lightweight mode` | |
| R-OPT14 | `turning options.mode lightweight on needs a new opt-in prompt: send workflow settings with opt_in_text` | |
| R-DEC1 | `decide at policy 7 records the agent's judgment in lightweight mode only` | |
| R-DEC2 | `lightweight decide records the agent's own judgment: by must be agent` | |
| R-DEC3 | `lightweight decide takes kind` | |
| R-DEC4 | `lightweight decide takes no assessor` | |
| R-DEC6 | `an agent record carries no confirmation` | |
| lightweight prefix | `lightweight mode needs a valid decision: ` | |
| R-DNG1 | `workflow dangerous needs policy_version 7; this project is at policy <n>. Run migrate-policy --to 7` | |
| R-DNG2 | `category must be one of:` | |
| R-DNG3 | `undo must say how to reverse the action` | |
| R-DNG5 | `workflow cancel needs dangerous_id naming a 'scope' entry` | |
| ledger by caller | `the ledger is written by the tool:` | |
| follow-up, no source | `follow-up --agreement standing:<id> needs the source project's project.json to check the opt-in, but ... holds none` | |
| R-GF1 | `lightweight mode refuses a waiver of the <target>; run the review, and let the cap close ...` | |
| R-GF2 | `standing consent allows only FIX on a Blocker or Major; finding ...` | |
| lightweight remove | `worktree close: recording remove is refused in lightweight mode` | |
| R-GATE5 | `a standing confirmation can only waive no-repository; waiving any other check needs the user's words` | |
| R-GATE6 | `a standing confirmation can only approve a command that is one the repository discovery lists for its kind, or the command already approved under its id, plus only quiet or verbose switches, -x, coverage options and existing repository paths; any other command needs the user's words` | |
| R-GATE7 | `approval-invalid: the repository discovery could not be read (...); read the project again and send the approval again` | |
| R-GATE8 | `a standing confirmation cannot remove an approved command without approving a replacement of its kind that passes the same check; removing a command needs the user's words` | |
| R-GATE1 | `... is scope changed and no other code task is open` | |
| R-GATE2 | `... scope must be changed or full` | |
| R-GATE2 | `... accepts_paths must be true or false` | |
| R-GATE2 | `... tests_dir must be a relative directory with no '..' part` | |
| R-GATE3 | `gate-scope: a policy 7 project needs a passing gate run with scope full` | |
| R-GATE4 | `gate-scope: a policy 7 project needs a passing gate run with scope full` | |
