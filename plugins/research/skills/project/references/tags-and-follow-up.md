# Tags and follow-up projects

Read this when you create a project, change its tags or close it. Every new project has 1 to 5
tags; the dashboard shows and filters by them.

## What a tag is

A tag names the kind of work, not its status. It is
lowercase words joined by single hyphens, at most 24 characters. The tools lowercase a tag and turn
spaces and underscores into hyphens (`My Tag` becomes `my-tag`), refuse one still not in that
form, a
duplicate or a sixth, and never truncate.

## Ask for tags when you create a project

1. Run `start` without `--create`. If it lists candidates, resume one or ask the user which; ask for
   no tags, because a resumed project keeps its own. In lightweight mode the agent picks the tags
   from `suggest-tags` ([lightweight.md](lightweight.md)).
2. If it finds nothing, get suggestions:

   ```sh
   research-project suggest-tags [root] --title "<objective>" --working-directory <target>
   ```

   Each suggestion has a `tag`, a `source` and up to 5 `projects`; sources are `repository`,
   `title-similar` and `title-word`. `--limit` is 1 to 50, default 10. A tag the user picks from a
   suggestion is the user's own choice.
3. Ask the user for 1 to 5 tags. Offer the suggestions as a pick-list and accept other words. Do
   not choose the tags yourself.
4. Create the project with the answer:

   ```sh
   research-project start --create --workspace-root <root> --title "<objective>" \
     --working-directory <target> --tag <tag> --tag <tag>
   ```

   A title is one line and cannot contain `<!--`; creation strips a trailing newline. `update`
   refuses any line break, and `research-validate` reports one in a v3 or v4 `project.json`. A bad
   title in `project.json` by hand makes every state command refuse the project, and blocks v1/v2
   migration; fix it there (or in the v1 plan heading). `init <root> ... --tag <tag>` takes the same
   flag. With 0 tags, more than 5, a duplicate or a bad tag it prints `init created nothing` and
   writes nothing.

## Change tags later

```sh
research-project tag <project-dir> add|remove <tag>... --expected-revision <revision> [--json]
```

It goes through the normal commit path, bumping `revision` and `updated`. Every refusal
starts with `tag refused:` and writes nothing. The causes are:

- a schema v3 project (run `research-project migrate <project-dir>` first);
- a recorded `coordinator_run` or non-empty `attempts`: legacy executor ownership, see
  `references/legacy-executor.md`;
- a stale `--expected-revision`;
- a tag already present, a tag not present, a sixth tag, or removing the last tag;
- a stored `tags` field that is not a valid list (fix `project.json` by hand).

Projects from before tags stay valid and show as untagged; `tag add` gives one its first tag, and
nothing adds tags automatically. `update` and `reconcile` refuse a `tags` patch: `tag` is the only
way to change them.

## Reading tags

`research-project list-projects` rows carry `tags` (empty for a project without any) and, when
named, `predecessor`; `suggest-tags` reads those rows.

## Follow-up projects

A follow-up continues a finished project's open work. You suggest it, the user agrees or
declines, and you never start work in it: it stays in `ALIGNING` until the user runs it.

### Before you close

Write a `## Follow-up` section in the reflection: one bullet per piece of work, risk or open
question left behind, and why it matters; never list work that is done. A bullet starts with `-`,
`*`, `+`, or a number followed by `.` or `)`, at the line start, and may wrap; an indented line or
nested bullet joins it, and a marker alone is skipped. Text with no bullet warns; no bullets gives
no items. The section is never stored as a lesson, whatever its title says.

Bullets inside a fenced block are not items; a fence may start up to three spaces in, or sit
under a bullet's text. These cases are limits:
- A fence indented more than three columns past the text of the top-level bullet, for example
  under a nested bullet, is not tracked: its lines join the bullet as text.
- Under a bullet with five or more spaces after its marker, a fence at four or five spaces is not
  tracked either, for the same reason.
- A fence opened on the bullet line itself, as in `` - ``` ``, is not tracked; its closing line
  then opens a fence that hides what follows, and `finalize` warns that it is never closed.

Name the section `Follow-up` or `Follow-ups`: `Follow-up work` or `Follow up` is not read, and
`finalize` warns about it, or about an unclosed fenced block that hides the bullets below.

### After `finalize`

`finalize` returns `follow_up`, a list of items, and `follow_up_warnings`. Show the warnings to the
user. Each item has a `kind`, a `text` and a `pointer`:

- `reflection`: a bullet of the `## Follow-up` section. The pointer is `reflection.md`.
- `residual`: a Blocker or Major finding of a Goldfish round that closed `accepted-residual`, and
  that was not fixed. The pointer is `reviews/goldfish_NN.md#<finding id>`. Per series, only the
  latest such round counts, even after a later round passed, so a list may carry an item a later
  round already fixed: say so when you suggest it. An unreadable round file, one whose first line
  looks like a marker (`<!-- research-goldfish`) but does not parse, or non-finding lines in a
  findings section each give one `residual` item that says so. A file with no first-line marker is
  not a round and is left out.

If the list is empty, say no follow-up is needed and ask nothing. Otherwise:

1. Show the items and suggest a follow-up project with a proposed title. Show the warnings too.
2. Wait for the user's answer. A decline stores nothing and ends the matter. Never create it
   without an agreeing answer.
3. If the source has no tags, ask for 1 to 5 as for any new project (`suggest-tags`, then the
   user's choice). Otherwise its tags are the default, and `--tag` replaces them.
4. Create it, with the user's own words as the agreement:

   ```sh
   research-project follow-up <source-project-dir> --title "<title>" --agreement "<the user's words>" \
     [--tag <tag>]... [--working-directory <dir>] [--json]
   ```

   In lightweight mode send `--agreement standing:<opt-in id>` and ask nobody. The tool checks the
   standing consent and stores a citation, not words ([lightweight.md](lightweight.md)).

5. Report the new project's path and `Use the project skill to resume <path>.` Then stop. Do not
   resume it, plan it or write in it.

It only reads the source, and refuses with `follow-up refused:` when:

- the source is not `DONE`, its `project.json` is unreadable, or its `project` field does not match
  its directory name;
- the title has more than one line or contains `<!--` (a new project's title is one heading line,
  and a marker in it could forge a record marker);
- the agreement is blank, has a line that starts with `#`, or contains `<!--` (ask the user to
  rephrase: these could add a heading or forge a record marker);
- the working directory is gone or missing (pass `--working-directory`);
- the source has no tags and no `--tag` is given, or the tags are bad;
- a follow-up of this source already exists (one per source; the message names it).

A `standing:` agreement is checked first: an off mode or a changed opt-in is refused with the texts
of [refusals.md](refusals.md).

### What it creates

A project beside the source, in `ALIGNING`, with no tasks and no worktree. `predecessor` names the
source; `tags` are the source's or the given ones; `working_directory` is the given directory, or
the source's mapped to its repository. `spec.md` records the agreement word for word in a fenced
block of the decision history. `briefing.md` starts with `Follow-up of: <source-id>` and lists each
carried item under `Open questions for grill`, read first by the requirements interview. Nothing in
the source changes.

The existing-follow-up check reads `predecessor` and that first line under a root lock
(`.follow-up-<source-id>.lock`), so two commands for one source cannot both pass, and nothing is
written into the finished project.
A crashed run can leave that directory: later follow-ups wait `--lock-timeout` seconds and then
refuse; `research-project unlock <that directory>` clears it when its owner is gone. The check is
best effort: it cannot see a project whose `project.json` is unreadable (it warns with a count),
an unreadable briefing or reflection is a warning, and an edited briefing no longer carries the
marker. A path with no `project.json` is refused before any lock is taken.

Two failures can come after the project exists: a lock release says `the follow-up project <path>
was created, but then: ...` and repeats the warnings, and a failed index rebuild names the project
and says to run `rebuild-index`. The project is there either way: do not run the command again.

## In the dashboard

Tags show on cards, rows and the drawer. The tag bar filters: each chosen tag narrows the list
(a project must carry all of them), and each count says how many would remain if it were added.
`untagged` lists the projects with none.
