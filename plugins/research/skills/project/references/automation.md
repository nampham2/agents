# Lifecycle automation

Use launchers beside the loaded skill, else `PATH`. Examples use
`research-project`; substitute the resolved executable, never a Python module.

```sh
research-project workflow <project-dir> <action> -
```

Send one JSON object on stdin (`-`) or a file path. Unknown fields fail. Named commands do
bookkeeping; decisions, confirmations, chosen checks and acceptance stay agent-authored. They expand
no permission.

Other references:

- [Context](automation-context.md): `resume`, `packet`, conditional/exact `read`, `freshness`,
  `preview`, `impact`, `fingerprint`, `readiness`, `memory-health`, and `recover`.
- [Execution and memory](automation-execution.md): native `worker-event` observations,
  durable `verify` check batches, retry-safe `triage`.
- [Durability](durability.md): `effect`, `wait`, crash loops, `unlock`.
- [Gates](gates.md): `gates`, `gate-discover`, `gate-run`.

`workflow <project-dir> <action> --schema` prints allowed, required, nested and variant keys. Writes
return tokens, revisions and partial outcomes. A new ID is for new work, not bypassing a
conflict; inspect unknown outcomes, never replay one. A known idempotent replay (the document
already holds the operation's output and the state already holds its patch) is accepted, and the
result names the documents in `replayed_documents`. A draft or passing check does not establish
agreement, effect authorization, task acceptance or stopped workers.

## Guarded records

Every metadata write requires `id` (lowercase letters/digits/hyphens, at most 64 characters) and
`expected_revision`, plus `tokens` mapping each existing document it changes to its SHA-256; new
documents default to `missing`. A supplied token that is stale is accepted when the document
already holds exactly the text the operation would write, every journaled document is in that
state, and the state patch changes nothing; otherwise the write is refused with the document
conflict and its retry payload. An omitted token never replays. Retain input for retries: the same
ID/input completes; changed input conflicts.

```json
{"id":"round-2","expected_revision":0,"tokens":{"spec":"<sha256>"},
 "sections":{"In scope":"Keep compatibility."},
 "decisions":[{"id":"format-decision","body":"Source: current reply."}],
 "planning":"# <review id>\n\nStatus: draft\n\n<complete current proposal>",
 "continuation":{"next":"Ask for the planning confirmation","questions":"Confirm the planning?"}}
```

| Action | Additional input and behavior |
| --- | --- |
| `checkpoint` | `continuation`; derives phase, revision, tokens and Git observations; returns tokens and resume prompt. |
| `round` | Saves optional `sections` (spec heading to body), `decisions` (`{id,body}`), `planning`, `continuation`; existing planning/handoff need tokens; `architecture` writes the design. The returned `tokens` map holds the post-write token of every journaled document; a replay returns them without writing. |
| `confirm` | `kind` (`requirements`, `planning`, `alignment`; old `architecture`), `proposal_sha256` (`alignment`: `requirements_sha256`, `planning_sha256`), `review_id` (required for `requirements`, `alignment`, `architecture`; `planning` defaults to the latest passing round's id; an explicit id wins; the latest planning round must be current for the digest; the id must be in `planning.md`; else refused), `response`, `source`, `scope`; optional `continuation`; policy-2 `alignment`: `delivery_target`; lightweight: `standing` replaces `source`/`response`. Appends a confirmation; planning updates status and spec link. |
| `retarget` | `delivery_target`, `reason`, `confirmation` (`source`, `response`); policy 2+. Records the change and obligations gained and dropped; refuses when a record would be dropped. |
| `settings` | Policy 3: `review_risk`, `review_fallback`, `options`, `confirmation` (`source`, `response`), policy 7 `opt_in_text`; the one writer of those fields; see [review-risk.md](review-risk.md), [lightweight.md](lightweight.md). |
| `correct` | Terminal `task`, `reason`, `replacement` (new task fields except ID/status/evidence/authorization/receipts); optional `continuation`. Allocates a new ID without copying consent or acceptance. |
| `reconcile` | Explicit `patch`, `decision`, `continuation`; saves dispositions, rewiring and pointers through commit guards. |
| `authorize` | `task`, full `authorization`: `required`, `status`, `scope`, `source` (lightweight: `{"standing": id}`), `authorized_at`. |
| `receipt` | `task`, `receipt` (`kind`, `value`, `destination`, `timestamp`); `value` is an HTTP(S) URL or an id prefixed `receipt:`, `deployment:`, `message:`, `purchase:`, `publish:` or `commit:`; exact duplicates are skipped. |
| `review` | `reviewer`, `version`, `scope`, `findings`, actual `status`; optional `evidence`, `required`. Allocates next cycle/file, preserving history. `pending` reopens acceptance. |
| `goldfish` | `operation` `open` (`target`, `stages`; diff adds `worktree`, optional `commit`) returns `round`, `token`, `reviewed`; `close` (`round`; `tokens` `{"reviews/goldfish_NN": token}`; `reports` `[{stage, summary}]`; `findings` `[{id, reviewer, severity, scope, summary, triage, evidence, resolution, artifact}]`; optional `confirmation` `{source, response}`) computes the outcome; `amend` (`target`, `kind`, `reason`; `confirmation` when required; see review-risk.md); `waive` (`target`, `reason`, `confirmation`; diff adds `worktree`, optional `commit`). A changed target needs a `FIX` finding; a Blocker or Major `FIX` on an unchanged target names an existing `artifact` file; one `reports` entry per opened stage; `commit` is full hex. Writes only `reviews/goldfish_NN.md`; see [goldfish-review.md](goldfish-review.md). |
| `finalize` | `reflection` (200+ characters, a heading, `## Retro`: what got in the way with pointers, unused references, one plugin change or `none`; required after the cutoff), `continuation`; `tokens` include `memory-staging`; commits DONE, saves the handoff; returns `reflected_lessons` (`staged`, `skipped`), retro and control warnings. |
| `maintenance` | `reason`, optional `tasks`, `continuation`, `confirmation` (required while `automated` is on, or in lightweight); reopens DONE as PLANNING. |
| `cancel` | `reason`, `tasks` patch array, `continuation`, `confirmation` (required while `automated` is on, or in lightweight), `dangerous_id` (lightweight: a `scope` entry); commits CANCELLED, deleting nothing and claiming no stopped workers. |
| `decide` | Needs `automated` on (policy 6); at policy 7 lightweight only, no `assessor`. `by` `agent`: `kind`, `subject`, `choice`, `evidence`, `confidence`, `proposer`, `assessor` for a consequential kind, `options` for a free kind. `by` `user`: `kind`, `subject`, `choice`, `confirmation`, `spec` token. See [modes.md](modes.md). |
| `dangerous` | Policy 7: `category`, `action`, `evidence`, `undo`; one ledger entry. See [lightweight.md](lightweight.md). |
| `assess` | `topic`, `disposition` (`apply`, `reject`, `defer`), `reason`, `application`; saves the lesson assessment with its topic token. |
| `worktree` | `operation` `record` (`path`, `branch`, optional `repository`, `kind`, `role`) or `close` (`path`, `decision` `keep`/`accept_dirty`/`remove`), or a delivery record (`path` each): `pull_request`, `alpha`, `release`, `merge` (also `merged_head`); plus `confirmation`; Git-verified; see [worktrees.md](worktrees.md). |
| `report` | Optional `sections` and boolean `graph`; generates the Markdown scaffold/accounting and checks citations. |

Continuation fields are strings: `next` (required on first checkpoint), `questions`, `pointers`,
`partial`, `ownership`, `effects`, `lessons`, `do_not`, `session`. Only supplied fields change;
empty text resolves a prior field. Session labels: `working`, `waiting`, `blocked`, `ready for
handoff`; all but `working` need `stop_reason` ([stopping.md](stopping.md)). Claim readiness only
after validation; see [session-handoff.md](session-handoff.md). Put
verifier status in `next`/`partial`, sourced
observations in `ownership`/`effects`, prohibitions in `do_not`; headings in values are refused.
Existing free-form handoffs require `import_legacy: true`; their text is preserved.

Requirements confirmation does not approve planning; only `alignment` records both. A planning
confirmation never authorizes effects or accepts delivery review. A later edit makes it stale
(`edit`/`round` return `stale_confirmations`); the gate refuses until reconfirmed.

Reports are opt-in; missing sections stay unwritten. Citations check file/anchor integrity only.
