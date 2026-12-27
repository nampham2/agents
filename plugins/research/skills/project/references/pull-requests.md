# Merge requests and delivery

Read before a review ask, test deploy and closure. MR means GitHub pull
request or GitLab merge request.

## Before asking for review or deploying a test

1. Read every unresolved thread, human and bot, on each recorded MR. GitHub: `gh api
   graphql` with `reviewThreads` and `gh pr view --comments`. GitLab: `glab mr view --comments`.
2. Fix or answer each thread. Commit and push fixes only as the user approved; post
   replies and resolve threads under that approval.
3. Save one finding listing each thread and outcome. Sweep again before the next ask.
4. If a thread cannot be read, mark the sweep `UNVERIFIED` with its re-check command. Do not ask
   or deploy; say so.

## Release and merge

Target `merged` or `release` (and policy 1) closes in this order: release, merge on the host,
record the merge, close/remove. Other targets follow worktrees.md's table.

1. Sweep the threads.
2. Commit the plain release version `X.Y.Z` into each version file, push, then run the diff
   Goldfish round ([goldfish-review.md](goldfish-review.md)). Record `"operation":"release"`
   with `version` ([versioning.md](versioning.md)). If main
   released past the base, ask, then add `"base_moved":true` and a `reason`.
3. Run `readiness` with `required_checks` (host-required) as advisory: `gh pr checks` is the CI
   check; `checks.missing` is a hint. `merge_requirements` lists what the merge checks.
   The merge record may quote the batched alignment reply for the merge and its method. The quote
   is stale when the delivery target changed (`retarget`) or the reply did not name the method.
   Then ask again after `readiness`. Ask for `squash`, `merge` or `rebase`. This is a prose rule:
   no tool gate checks it.
4. After a yes, merge on the host; a legacy `local_only` worktree merges in the main checkout, with
   main's new commit as `evidence`. Record `"operation":"merge"` with
   `"merge_state":"merged"`, `method`, `evidence` (merge commit or URL), `merged_head` (the reviewed
   branch head, full hex), `merged_commit` (host merge commit) and the user's words. A PR merged
   without a diff round: open one at its head (`commit`). Fix commits after the reviewed
   round go in `fix_commits`: full hex, each fixing one of its findings, none left out. A code
   task's gated merge record (targets `merged`/`release`, or a policy before 2) refuses an empty PR
   diff or an unreadable `base_commit` or tree id.
5. After a no, record `"merge_state":"declined"` with the user's words; the worktree stays.

An alpha version never merges to main.

## Clean up

1. Ask only after the merge is recorded, where the target owes one.
2. Run `workflow ... readiness`; record each worktree's `missing` delivery records. Show
   `git status --short --branch`; ask whether to commit (only when asked), keep or remove.
3. The diff Goldfish round before the first closure and every remove follows worktrees.md's table. A
   declined local merge needs none; with its branch gone the latest passed round
   stands. Record the answer:

   ```json
   {"id":"worktree-close","expected_revision":N,
    "operation":"close","path":"<path>","decision":"keep",
    "confirmation":{"source":"user reply <date>","response":"<quoted>"}}
   ```

   `keep` requires a clean tree. `accept_dirty` covers only the dirty paths stored with the
   user's acceptance. `remove` is destructive: with the user's authorization run `git worktree
   remove <path>` first (`git branch -d <branch>` only if asked). Order: delivery records, the
   user's words, git worktree remove, this record; a missing directory is tolerated. A kept entry
   can be decided again with the `spec` token; removal is final.
4. `finalize` refuses an undecided or dirty worktree; closure refuses a branch head moved past
   `merged_head`; finalize and validation enforce it. Without Git, mark the worktree `UNVERIFIED`.
5. If a project is cancelled with an open MR, ask whether to close it.

## Commit the project

Do this after `finalize` and its report, except under `research` or `local`, which need
none.

1. Run `git -C <workspace-root> status --short`. Stop if a path outside the project folder
   changed or the workspace root is no repository.
2. Show the file list and message; wait for a yes.
3. Run `git -C <workspace-root> add -- <project-dir>`, then `git -C <workspace-root> commit -m
   "<message>" -- <project-dir>`. No push unless asked.
4. Report the commit hash. Do not edit the closed project.
