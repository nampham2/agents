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
| --- | --- | --- |
| G0 | `coordinator mode cannot read the worker attempts:` | repair or remove the damaged line in `tasks/<id>.md` by hand |
| G1 | `coordinator mode: attempt ... is still open` | record `stopped` (or the real outcome) with `workflow worker-event` |
| G2 | `coordinator mode needs a completed worker attempt` | dispatch a fresh worker and record its events, or ask the user to turn `coordinator` off |
| R2 | `coordinator mode needs a replan statement` | review the unstarted tasks, then `task finish --replan none` or `changed` with `--replan-reason` |
| K1 | `coordinator mode: effect.kind cannot change from` | skip the task and add a new task for the exempt step |
| C0 | `assignment_counter is written by the tool:` | leave the counter as the tool stamps it |
| A1 | `authorization can change only through 'workflow authorize'` | create the task with its default authorization, then authorize it with the user's words |
| B0 | `task ... cannot finish: --backfill is refused in coordinator mode` | start the task, dispatch a worker, use a plain `task finish` |
| RA | `--replan applies only to task finish` | pass the flags to `task finish` only |
| R0 | `--replan needs coordinator mode` | drop the flags, or have the user turn `coordinator` on |
| R1 | `--replan takes none or changed, with --replan-reason` | give both flags, a reason of one line of at most 200 characters |
| R3 | `--start-next is refused with --replan changed` | finish first, then start the next task |
| valid decision prefix | `automated mode needs a valid decision: ` | every `needs a valid decision` row below starts with this text |
| no decision | `no current '<kind>' decision for` | `workflow decide` with the choice the text names |
| evidence round | `... is at evidence round` | collect evidence, record the same kind and subject again |
| exhausted | `... is exhausted after` | show the options to the user; record the user's answer |
| chose not | `... chose '...', not '...'` | record the needed choice with evidence, or ask the user |
| stale | `the '<kind>' decision for ... is stale` | the judged state changed: record the decision again |
| remove | `worktree close: recording remove is refused while options.automated is on` | record `keep` with the user's words, or stop for the user |
| keep, worktree gone | `the worktree is missing; restore it or record its removal:` | refused on recording `keep`: stop for the user, turn automated off with `workflow settings` and the user's words, then record remove with their confirmation |
| cancel | `workflow <action> needs the user's words while options.automated is on` | send the user's `confirmation` for cancel |
| maintenance | `workflow <action> needs the user's words while options.automated is on` | send the user's `confirmation` for maintenance |
| R-START1 | `start --mode lightweight and --opt-in-text go together` | give both flags, or neither |
| R-OPT1 | `... is blank; it must be non-empty text` | send the prompt that opted in, verbatim; the same text rule covers `action` and `undo` of a ledger entry |
| R-OPT2 | `... contains '<!--', which could forge a record marker` | quote the prompt without the marker text; the same applies to `action` and `undo` |
| R-OPT3 | `... has a line that starts with '#', which would add a heading to the record` | quote the prompt without a heading line; the same applies to `action` and `undo` |
| R-OPT5 | `an opt-in request takes only id, expected_revision, tokens, options and opt_in_text; remove` | send those keys only, as `options` exactly `{"mode": "lightweight"}` |
| R-OPT6 | `an opt-in needs policy_version 6 or later; this project is at policy` | a project below policy 6 cannot opt in; a new project starts at policy 8 |
| R-OPT13 | `the opt-in stopped: the migration to policy 7 was refused:` | fix the named cause and send the same request again; nothing else was written |
| mode needs coordinator | `options.mode lightweight needs options.coordinator; turn coordinator on` | turn `coordinator` on, or turn lightweight off |
| mode needs opt-in | `options.mode lightweight needs an opt_in record` | turn it on with `opt_in_text` through `workflow settings` |
| mode value | `options.mode must be one of ...` | send one of the two values |
| automated at 7 | `... ends at policy_version <n>; this project is at policy_version <n>` | drop `automated`; at policy 7 or later use `options.mode` |
| R-STD1 | `standing consent needs options.mode lightweight; this project is in normal mode` | send the user's words, or turn lightweight on with an opt-in |
| R-STD2 | `standing consent names <id>, but ...; cite the current opt_in id` | send the id that the text names |
| R-STD3 | `the opt-in text no longer matches its sha256; standing consent is refused until a new opt-in is recorded` | end the run `blocked`; a new prompt makes a new opt-in |
| stored opt-in bad | `the stored opt_in is malformed:` | run `validate`; repair the record or record a new opt-in |
| R-STD4 | `a source starting with 'standing:' is written by the tool` | send `{"standing": "<opt-in id>"}` or the user's own words |
| R-STD5 | `standing consent replaces source and response; send` | send the standing form alone where the words go |
| R-STD7 | `a settings change with standing consent is refused; turning lightweight on needs opt_in_text, anything else needs the user's words` | every settings change under standing consent is refused: send `opt_in_text` to turn lightweight on, or the user's words for anything else |
| R-OPT15 | `the migration journaled for revision ... came from another prompt; send that prompt to finish the opt-in, or read the project again` | the tool wrote nothing: send that prompt, or read the project again |
| R-OPT16 | `the opt-in stopped: the migration to policy 7 returned no revision (its journal is from an older tool); read the project again and send the opt-in at its current revision` | read the project again, then send the opt-in at its current revision |
| R-MIG1 | `migrate-policy --to 7 needs policy_version 6; this project is at policy` | only a policy-6 project migrates |
| R-MIG2 | `migrate-policy --to 2 needs --target, the delivery target to record` | give `--target`; `--to 7` takes none |
| R-MIG3 | `--target is read only with --to 2; policy 7 keeps the delivery target` | drop `--target` from `--to 7` |
| R-LW1 | `workflow cancel and maintenance need the user's consent in lightweight mode` | send `confirmation` with the standing form or the user's words |
| R-OPT14 | `turning options.mode lightweight on needs a new opt-in prompt: send workflow settings with opt_in_text` | send `workflow settings` with `opt_in_text`, the prompt that opted in |
| R-DEC1 | `decide at policy 7 or later records the agent's judgment in lightweight mode only` | ask the user, or turn lightweight on with an opt-in |
| R-DEC2 | `lightweight decide records the agent's own judgment: by must be agent` | send `by` `agent` |
| R-DEC3 | `lightweight decide takes kind` | send one of the four kinds |
| R-DEC4 | `lightweight decide takes no assessor` | drop `assessor` |
| R-DEC6 | `an agent record carries no confirmation` | drop `confirmation` |
| lightweight prefix | `lightweight mode needs a valid decision: ` | every row of the `needs a valid decision` kind starts with this text at policy 7 or later |
| R-DNG1 | `workflow dangerous needs policy_version 7 or later; this project is at policy <n>. Run migrate-policy --to 7` | migrate a policy-6 project first |
| R-DNG2 | `category must be one of:` | send a category from the list |
| R-DNG3 | `undo must say how to reverse the action` | send the steps that undo it |
| R-DNG5 | `workflow cancel needs dangerous_id naming a 'scope' entry` | record a `scope` entry with `workflow dangerous`, then send its id |
| ledger by caller | `the ledger is written by the tool:` | remove `continuation.dangerous_actions`; `finalize` renders it |
| follow-up, no source | `follow-up --agreement standing:<id> needs the source project's project.json to check the opt-in, but ... holds none` | send the user's words as the agreement |
| R-GF1 | `lightweight mode refuses a waiver of the <target>; run the review, and let the cap close ...` | run the review; the cap closes a Blocker as `accepted-residual` |
| R-GF2 | `standing consent allows only FIX on a Blocker or Major; finding ...` | fix the finding, or close with the user's own words |
| lightweight remove | `worktree close: recording remove is refused in lightweight mode` | record `keep` with the standing form, or stop for the user |
| R-GATE5 | `a standing confirmation can only waive no-repository; waiving any other check needs the user's words` | approve commands, or ask the user for the waiver |
| R-GATE6 | `a standing confirmation can only approve a command that is one the repository discovery lists for its kind, or the command already approved under its id, plus only quiet or verbose switches, -x, coverage options and existing repository paths; any other command needs the user's words` | the message ends with `; refused: ` and the option or argument that caused it; approve a `gate-discover` command (or the one approved under that id) with at most those extras, or ask the user |
| R-GATE7 | `approval-invalid: the repository discovery could not be read (...); read the project again and send the approval again` | read the project again, then send the approval again |
| R-GATE8 | `a standing confirmation cannot remove an approved command without approving a replacement of its kind that passes the same check; removing a command needs the user's words` | approve a replacement of the same kind in the same call, or ask the user |
| R-GATE1 | `... is scope changed and no other code task is open` | run `gate-run` with `scope` `full`, then finish |
| R-GATE2 | `... scope must be changed or full` | fix the approved command; the same row covers the two texts below |
| R-GATE2 | `... accepts_paths must be true or false` | send a boolean |
| R-GATE2 | `... tests_dir must be a relative directory with no '..' part` | send a relative directory |
| R-GATE3 | `gate-scope: a project at policy 7 or later needs a passing gate run with scope full` | run `gate-run` at `full` on the current tree, then record the merge |
| R-GATE4 | `gate-scope: a project at policy 7 or later needs a passing gate run with scope full` | a change after the last code task needs a new code task whose run is `full` |
