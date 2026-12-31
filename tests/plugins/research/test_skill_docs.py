"""Consistency tests between what the shipped skill documents say and what the tools require.

Two kinds of drift have already happened in this plugin and neither was caught by anything: the
grill skill told users to invoke it as `/grill` when a plugin skill is only reachable as
`/<plugin>:<skill>`, and the specification headings grill wrote were never compared with the
headings the validator looks for. Both are contracts between two files, so both belong in a test
rather than in a reviewer's memory.

A third followed from hiding `grill` while it was still a skill: the frontmatter reader below only
matched `[a-z_]+` keys, so a hyphenated key like `user-invocable` was not merely ignored, it was
folded into the preceding key's value. `name: grill` followed by `user-invocable: false` parsed as
the name `'grill user-invocable: false'`. A skill that is deliberately not user-invocable must also
not claim an invocation users cannot type, so the invocation rule is conditional on that key rather
than unconditional. Grill has since become a reference document under the project skill, which is
why the section check also sweeps `references/`: the heading contract moved with it and would
otherwise have left the test's reach.

The checks are functions over a directory of plugins, so the same code runs against the real tree
and against a deliberately broken fixture. A consistency test that cannot be made to fail proves
nothing.
"""

from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

from workspace_delivery import CONFIRM_HINTS
from workspace_lib import SPEC_CANONICAL_SECTIONS, spec_section_warnings

from tests.conftest import REPO_ROOT

PLUGINS_DIR = REPO_ROOT / "plugins"
FRONTMATTER_PATTERN = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)
INVOCATION_PATTERN = re.compile(r"^Invoke with `(?P<invocation>/[^`\s]+)", re.MULTILINE)
FENCED_MARKDOWN_PATTERN = re.compile(r"```markdown\n(.*?)^\s*```", re.DOTALL | re.MULTILINE)


def skill_documents(plugins_dir: Path) -> "list[Path]":
    """Every shipped SKILL.md, discovered from the layout rather than from a hand-kept list."""
    return sorted(plugins_dir.glob("*/skills/*/SKILL.md"))


def reference_documents(plugins_dir: Path) -> "list[Path]":
    """Every skill-internal reference document; these have no frontmatter or invocation to check."""
    return sorted(plugins_dir.glob("*/skills/*/references/*.md"))


def parse_frontmatter(text: str) -> "dict[str, str]":
    """Read the top-level scalar keys of a skill's YAML frontmatter.

    Deliberately not a YAML parser: the repository ships no runtime dependencies, and the only
    structure asserted here is `key: value` with optional folded continuation lines. Keys may contain
    hyphens: `user-invocable` and `allowed-tools` are real skill frontmatter fields, and a reader
    that cannot see them silently appends them to the value above instead.
    """
    match = FRONTMATTER_PATTERN.match(text)
    if not match:
        return {}
    fields: "dict[str, str]" = {}
    key: "str | None" = None
    for line in match.group(1).splitlines():
        header = re.match(r"^([a-z][a-z0-9_-]*):\s*(.*)$", line)
        if header:
            key = header.group(1)
            value = header.group(2).strip()
            fields[key] = "" if value == ">" else value
            continue
        if key is not None and line.strip():
            fields[key] = f"{fields[key]} {line.strip()}".strip()
    return fields


def documented_spec_sections(text: str) -> "list[str]":
    """The `###` headings a skill document lists inside a fenced markdown block."""
    sections: "list[str]" = []
    for block in FENCED_MARKDOWN_PATTERN.findall(text):
        dedented = "\n".join(line.strip() for line in block.splitlines())
        sections.extend(re.findall(r"^### (.+)$", dedented, re.MULTILINE))
    return sections


def documentation_problems(plugins_dir: Path) -> "list[str]":
    """Every inconsistency found across the shipped skill documents, as readable sentences."""
    problems: "list[str]" = []

    for document in skill_documents(plugins_dir):
        skill_name = document.parent.name
        plugin_name = document.parents[2].name
        expected = f"/{plugin_name}:{skill_name}"
        relative = document.relative_to(plugins_dir)
        text = document.read_text(encoding="utf-8")

        fields = parse_frontmatter(text)
        if not fields:
            problems.append(f"{relative} has no parseable frontmatter")
            continue
        for required_field in ("name", "description"):
            if not fields.get(required_field):
                problems.append(f"{relative} frontmatter has no non-empty '{required_field}'")
        if fields.get("name") not in (None, skill_name):
            problems.append(f"{relative} frontmatter name {fields['name']!r} is not its directory name {skill_name!r}")

        # `user-invocable: false` hides the slash command from users while leaving the skill
        # available to the model, so such a skill must not tell anyone to type one.
        user_invocable = fields.get("user-invocable", "true").strip().lower() != "false"
        invocation = INVOCATION_PATTERN.search(text)
        if not user_invocable:
            if invocation:
                problems.append(
                    f"{relative} is not user-invocable but says "
                    f"'Invoke with `{invocation.group('invocation')}`'"
                )
        elif not invocation:
            problems.append(f"{relative} has no 'Invoke with `/...`' line")
        elif not invocation.group("invocation").startswith(expected):
            problems.append(f"{relative} says {invocation.group('invocation')!r}, not {expected!r}")

        # A bare `/<skill>` does not resolve for a plugin skill, and it is exactly what the
        # invocation line said before this was checked. A following `:` makes it the plugin prefix
        # of a skill named like its plugin (`/autoresearch:autoresearch`), not a bare name.
        for bare in re.finditer(rf"(?<!:)\B/{re.escape(skill_name)}\b(?!:)", text):
            line = text[: bare.start()].count("\n") + 1
            problems.append(f"{relative}:{line} names a bare /{skill_name} instead of {expected}")

        problems.extend(section_problems(relative, text))

    for document in reference_documents(plugins_dir):
        problems.extend(section_problems(document.relative_to(plugins_dir), document.read_text(encoding="utf-8")))

    return problems


def section_problems(relative: Path, text: str) -> "list[str]":
    """The specification-heading contract, shared by skill and reference documents."""
    required = [name for name, _ in SPEC_CANONICAL_SECTIONS]
    documented = documented_spec_sections(text)
    if not documented:
        return []
    if documented != required:
        return [f"{relative} documents specification sections {documented}, tools require {required}"]
    spec = "# T\n\n## Current specification\n\n" + "".join(f"### {name}\n\nx\n\n" for name in documented)
    warnings = spec_section_warnings(spec)
    if warnings:
        return [f"{relative} documents sections the validator still warns about: {warnings}"]
    return []


class ShippedSkillDocumentTests(unittest.TestCase):
    def test_every_shipped_skill_document_is_consistent(self) -> None:
        self.assertEqual([], documentation_problems(PLUGINS_DIR))

    def test_the_layout_actually_yields_documents(self) -> None:
        # An empty sweep would make every assertion above vacuously true.
        found = {document.parent.name for document in skill_documents(PLUGINS_DIR)}
        self.assertIn("project", found)
        references = {document.name for document in reference_documents(PLUGINS_DIR)}
        self.assertIn("grill.md", references)

    def test_the_project_skill_and_grill_document_the_specification_headings(self) -> None:
        required = [name for name, _ in SPEC_CANONICAL_SECTIONS]
        documents = [
            PLUGINS_DIR / "research" / "skills" / "project" / "SKILL.md",
            PLUGINS_DIR / "research" / "skills" / "project" / "references" / "grill.md",
        ]
        for document in documents:
            with self.subTest(document=document.name):
                self.assertEqual(required, documented_spec_sections(document.read_text(encoding="utf-8")))


class BrokenFixtureTests(unittest.TestCase):
    """The same checks over deliberately wrong documents, so the assertions are known to have teeth."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.plugins = Path(self.tmp.name)
        self.skill_dir = self.plugins / "demo" / "skills" / "widget"
        self.skill_dir.mkdir(parents=True)

    def _write(self, body: str) -> "list[str]":
        (self.skill_dir / "SKILL.md").write_text(body, encoding="utf-8")
        return documentation_problems(self.plugins)

    def _document(
        self,
        *,
        invocation: "str | None" = "/demo:widget",
        name: str = "widget",
        sections: "list[str] | None" = None,
        user_invocable: "bool | None" = None,
    ) -> str:
        listing = "".join(f"### {section}\n" for section in (sections or [name for name, _ in SPEC_CANONICAL_SECTIONS]))
        flag = "" if user_invocable is None else f"user-invocable: {str(user_invocable).lower()}\n"
        invoke = "" if invocation is None else f"Invoke with `{invocation} [subject]`.\n\n"
        return (
            "---\n"
            f"name: {name}\n"
            f"{flag}"
            "description: >\n"
            "  Use when a fixture is needed.\n"
            "---\n"
            "\n"
            "# Widget\n"
            "\n"
            f"{invoke}"
            "```markdown\n"
            f"{listing}"
            "```\n"
        )

    def test_a_correct_fixture_reports_nothing(self) -> None:
        self.assertEqual([], self._write(self._document()))

    def test_a_bare_invocation_is_caught(self) -> None:
        problems = self._write(self._document(invocation="/widget"))
        self.assertTrue(any("/demo:widget" in problem for problem in problems), problems)

    def test_a_bare_mention_elsewhere_is_caught(self) -> None:
        problems = self._write(self._document() + "\nRun `/widget` whenever you like.\n")
        self.assertTrue(any("bare /widget" in problem for problem in problems), problems)

    def test_a_skill_named_like_its_plugin_may_name_its_qualified_invocation(self) -> None:
        # plugins/autoresearch/skills/autoresearch: `/autoresearch:autoresearch` is not a bare name.
        self.skill_dir = self.plugins / "widget" / "skills" / "widget"
        self.skill_dir.mkdir(parents=True)
        (self.plugins / "demo" / "skills" / "widget").rmdir()
        self.assertEqual([], self._write(self._document(invocation="/widget:widget")))
        problems = self._write(self._document(invocation="/widget:widget") + "\nRun `/widget` now.\n")
        self.assertTrue(any("bare /widget" in problem for problem in problems), problems)

    def test_a_missing_invocation_line_is_caught(self) -> None:
        body = self._document().replace("Invoke with `/demo:widget [subject]`.", "Just start talking.")
        self.assertIn("demo/skills/widget/SKILL.md has no 'Invoke with `/...`' line", self._write(body))

    def test_missing_frontmatter_is_caught(self) -> None:
        body = self._document().split("---\n", 2)[-1]
        self.assertIn("demo/skills/widget/SKILL.md has no parseable frontmatter", self._write(body))

    def test_an_empty_description_is_caught(self) -> None:
        body = self._document().replace("description: >\n  Use when a fixture is needed.\n", "description:\n")
        problems = self._write(body)
        self.assertIn("demo/skills/widget/SKILL.md frontmatter has no non-empty 'description'", problems)

    def test_a_frontmatter_name_that_is_not_the_directory_is_caught(self) -> None:
        body = self._document(name="gadget").replace("Invoke with `/demo:gadget", "Invoke with `/demo:widget")
        problems = self._write(body)
        self.assertTrue(any("is not its directory name" in problem for problem in problems), problems)

    def test_a_renamed_specification_section_is_caught(self) -> None:
        sections = [name for name, _ in SPEC_CANONICAL_SECTIONS]
        sections[0] = "Goal and readers"
        problems = self._write(self._document(sections=sections))
        self.assertTrue(any("documents specification sections" in problem for problem in problems), problems)

    def test_a_reordered_specification_section_list_is_caught(self) -> None:
        sections = list(reversed([name for name, _ in SPEC_CANONICAL_SECTIONS]))
        problems = self._write(self._document(sections=sections))
        self.assertTrue(any("documents specification sections" in problem for problem in problems), problems)

    def test_a_hidden_skill_that_still_claims_an_invocation_is_caught(self) -> None:
        problems = self._write(self._document(user_invocable=False))
        self.assertIn(
            "demo/skills/widget/SKILL.md is not user-invocable but says 'Invoke with `/demo:widget`'",
            problems,
        )

    def test_a_hidden_skill_with_no_invocation_line_reports_nothing(self) -> None:
        # The inverse of the rule above has to hold, or hiding a skill would be impossible.
        self.assertEqual([], self._write(self._document(invocation=None, user_invocable=False)))

    def test_a_visible_skill_still_needs_its_invocation_line(self) -> None:
        problems = self._write(self._document(invocation=None, user_invocable=True))
        self.assertIn("demo/skills/widget/SKILL.md has no 'Invoke with `/...`' line", problems)

    def test_a_hyphenated_key_does_not_corrupt_the_key_above_it(self) -> None:
        # The bug this guards: `[a-z_]+` did not match `user-invocable`, so the line was treated as a
        # folded continuation of `name` and the parsed name became "widget user-invocable: false".
        fields = parse_frontmatter(self._document(invocation=None, user_invocable=False))
        self.assertEqual("widget", fields["name"])
        self.assertEqual("false", fields["user-invocable"])

    def test_a_renamed_section_in_a_reference_document_is_caught(self) -> None:
        # References carry no frontmatter and claim no invocation, so only the heading contract
        # applies to them; it must still apply, or moving a listing there would silence the check.
        (self.skill_dir / "SKILL.md").write_text(self._document(), encoding="utf-8")
        references = self.skill_dir / "references"
        references.mkdir()
        sections = [name for name, _ in SPEC_CANONICAL_SECTIONS]
        sections[-1] = "Dangerous actions"
        listing = "".join(f"### {section}\n" for section in sections)
        (references / "interview.md").write_text(f"# Interview\n\n```markdown\n{listing}```\n", encoding="utf-8")
        problems = documentation_problems(self.plugins)
        self.assertTrue(
            any(problem.startswith("demo/skills/widget/references/interview.md documents") for problem in problems),
            problems,
        )

    def test_a_document_without_a_section_listing_is_not_forced_to_have_one(self) -> None:
        # Only a skill that documents the headings has to document them correctly; a future skill
        # with nothing to say about spec.md is not in breach.
        body = self._document().split("```markdown")[0]
        self.assertEqual([], self._write(body))


class ShellPortabilityNoteTests(unittest.TestCase):
    """c6: the routine commands document names the zsh and BSD pitfalls agents keep hitting."""

    def setUp(self) -> None:
        path = PLUGINS_DIR / "research" / "skills" / "project" / "references" / "commands.md"
        self.text = path.read_text(encoding="utf-8")

    def test_the_protected_zsh_names_are_listed(self) -> None:
        self.assertIn("`GID`", self.text)
        self.assertIn("`path`", self.text)

    def test_zsh_word_splitting_is_named(self) -> None:
        self.assertRegex(self.text, r"(?i)zsh[^\n]*word-split|word-split[^\n]*zsh")

    def test_the_bsd_sed_suffix_and_grep_dash_pattern_are_named(self) -> None:
        self.assertIn("sed -i ''", self.text)
        self.assertIn("grep -e", self.text)


class RetroFollowUpWordingTests(unittest.TestCase):
    """T03: the gates refusal list holds every cause, and the planning review points to the change procedure."""

    references = PLUGINS_DIR / "research" / "skills" / "project" / "references"

    def test_the_gates_refusal_cause_list_holds_the_worktree_causes(self) -> None:
        text = (self.references / "gates.md").read_text(encoding="utf-8")
        refusal = text.split("## Refusal", 1)[1].split("\n## ", 1)[0]
        for cause in ("gates-missing-worktree", "gates-no-base"):
            self.assertIn(f"`{cause}`", refusal)
        self.assertIn("removed first", refusal)

    def test_the_gates_cautions_state_the_line_coverage_rule(self) -> None:
        text = (self.references / "gates.md").read_text(encoding="utf-8")
        cautions = " ".join(text.split("## Cautions", 1)[1].split("\n## ", 1)[0].split())
        for phrase in (
            "`--cov-fail-under=0`",
            "line coverage",
            "branches not counted",
            "the maximum of every `fail_under` and `--cov-fail-under`",
            "can raise the floor and never lowers it",
            "stricter than pytest and coverage",
        ):
            self.assertIn(phrase, cautions)

    def test_the_gates_cautions_name_the_floor_sources_and_the_gaps(self) -> None:
        text = (self.references / "gates.md").read_text(encoding="utf-8")
        cautions = " ".join(text.split("## Cautions", 1)[1].split("\n## ", 1)[0].split())
        for phrase in (
            "`.coveragerc`, `.coveragerc.toml`",
            "`.pytest.ini`",
            "`PYTEST_ADDOPTS`",
            "`COVERAGE_RCFILE`",
            "`[tool.pytest.ini_options]`",
            "`--cov-config` in any `addopts`",
            "`COVERAGE_RCFILE` counts only when no `--cov-config` names another file",
            "A file coverage is told to use is its own and takes both spellings",
            "A file coverage only probes (`pyproject.toml`, `setup.cfg`, `tox.ini`) takes the prefixed table alone",
            "any `.cfg` file takes `[tool:pytest]`",
            "Not read:",
            "a pytest config in a child directory chosen by a positional path argument",
            "pytest searches upward from that path",
            "inside a config file's own `addopts`",
            "loads at runtime",
            "to only remove, leave `commands` out",
        ):
            self.assertIn(phrase, cautions)

    def test_the_gates_doc_documents_remove(self) -> None:
        text = (self.references / "gates.md").read_text(encoding="utf-8")
        row = next(line for line in text.splitlines() if line.startswith("| `gates` |"))
        self.assertIn("`remove`", row)
        cautions = " ".join(text.split("## Cautions", 1)[1].split("\n## ", 1)[0].split())
        for phrase in (
            "`remove` drops approved commands by id",
            "Earlier runs read `gates-stale`",
            "unless a waiver covers the kind",
            "keeps `base_commit` and `sources`",
        ):
            self.assertIn(phrase, cautions)

    def test_the_planning_review_restores_the_execution_changes_sentence(self) -> None:
        text = " ".join((self.references / "planning-review.md").read_text(encoding="utf-8").split())
        self.assertIn(
            "For changes during execution follow [execution-changes.md](execution-changes.md): "
            "revised agreement does not itself update assignments or make old evidence applicable.",
            text,
        )
        self.assertTrue((self.references / "execution-changes.md").is_file())


class ChangesReleaseEntryTests(unittest.TestCase):
    """CHANGES.md carries a 0.44.0 entry directly above 0.43.0 that names each retro candidate once."""

    def changes(self) -> str:
        return (REPO_ROOT / "CHANGES.md").read_text(encoding="utf-8")

    def test_the_044_entry_sits_directly_above_043_inside_releases(self) -> None:
        text = self.changes()
        self.assertEqual(text.count("\n## Releases\n"), 1)
        releases = text[text.index("\n## Releases\n"):]
        headings = re.findall(r"^### (\d+\.\d+\.\d+) .+$", releases, re.MULTILINE)
        # A later release may sit above 0.44.0, so the pin is the neighbour, not the top of the list.
        self.assertIn("0.44.0", headings)
        self.assertEqual(headings[headings.index("0.44.0") + 1], "0.43.0")
        self.assertEqual(headings.count("0.44.0"), 1)
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        sections = re.findall(r"^## (.+)$", readme, re.MULTILINE)
        self.assertEqual(
            sections,
            [
                "Install through a marketplace",
                "Python",
                "Development from a clone",
                "Versioning and updates",
                "Checks",
            ],
            "the entry adds no section",
        )

    def test_the_044_entry_names_c1_to_c12_once_each(self) -> None:
        text = self.changes()
        start = text.index("### 0.44.0 ")
        end = text.index("### 0.43.0 ")
        self.assertLess(start, end)
        self.assertEqual(text[start:end].count("\n### "), 0)
        tags = re.findall(r"\(c(\d+)\)", text[start:end])
        self.assertEqual(sorted(tags, key=int), [str(n) for n in range(1, 13)])

    def test_the_046_compatibility_bullet_states_what_0450_does(self) -> None:
        text = self.changes()
        start = text.index("### 0.46.0 ")
        end = text.index("### 0.44.0 ")
        entry = " ".join(text[start:end].split())
        self.assertIn(
            "project: policy_version must be one of 0, 1, 2, 3, 4, 5, 6 (an integer), found 7", entry
        )
        self.assertIn("opt_in", entry)
        self.assertNotIn("maps an unknown policy to 1", entry)
        self.assertIn("Update every machine before opening a policy 7 project", entry)
        self.assertNotIn("0.45.x hint release", entry)

    def test_the_048_compatibility_bullet_states_what_an_older_copy_refuses(self) -> None:
        text = self.changes()
        start = text.index("### 0.48.0 ")
        end = text.index("### 0.47.2 ")
        entry = " ".join(text[start:end].split())
        self.assertIn(
            "an older plugin copy refuses a project record whose worktree entry carries `name`", entry
        )
        self.assertIn("unexpected fields: name; allowed: ...", entry)
        self.assertIn("with the newer-plugin hint", entry)
        self.assertIn("That is why this release is a minor, not a patch", entry)


if __name__ == "__main__":
    unittest.main()


class WorkerBriefTests(unittest.TestCase):
    """The worker brief template exists, is linked from both documents that send a coordinator to it."""

    project = PLUGINS_DIR / "research" / "skills" / "project"

    def test_the_brief_exists_and_states_its_rules(self) -> None:
        text = (self.project / "references" / "worker-brief.md").read_text(encoding="utf-8")
        flat = " ".join(text.split())
        self.assertIn("```text", text)
        for field in ("Task:", "Roots:", "Write scope:", "Read first:", "Failing-first tests:", "Rules:",
                      "Do not:", "Checks:", "Report:"):
            self.assertIn(field, text)
        measure = "uv run ruff check --isolated --select C901 --config 'lint.mccabe.max-complexity=10'"
        self.assertIn(f"{measure} --ignore-noqa <file>", flat)
        self.assertIn("`task_operation` is 30", flat)
        self.assertIn("git grep", flat)
        self.assertIn("uv run pytest -q", flat)

    def test_task_workers_and_skill_link_the_brief(self) -> None:
        workers = (self.project / "references" / "task-workers.md").read_text(encoding="utf-8")
        skill = (self.project / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("Write the brief from [worker-brief.md](worker-brief.md).", " ".join(workers.split()))
        self.assertIn("[worker-brief.md](references/worker-brief.md)", skill)
        self.assertIn("[task-workers.md](references/task-workers.md), [worker-brief.md](references/worker-brief.md))",
                      " ".join(skill.split()))


class ReviewIdAndWorktreeBaseWordingTests(unittest.TestCase):
    """T06: the shipped documents agree with the code on the review id and the worktree base.

    The planning confirmation's `review_id` is the Goldfish round id the gate requires in
    `planning.md`, and a worktree is created from `origin/main` with its base recorded.
    """

    references = PLUGINS_DIR / "research" / "skills" / "project" / "references"

    def flat(self, name: str) -> str:
        text = (self.references / name).read_text(encoding="utf-8")
        return " ".join(text.replace("`", "").split())

    def test_the_planning_header_carries_the_goldfish_round_id(self) -> None:
        text = self.flat("planning-review.md")
        self.assertIn("review identifier (goldfish_NN, the Goldfish round id)", text)
        self.assertNotIn("A1, A2", text)

    def test_the_planning_confirmation_defaults_to_the_round_id_or_takes_one(self) -> None:
        hint = CONFIRM_HINTS["review_id"]
        text = self.flat("planning-review.md")
        self.assertIn("Goldfish round id", hint)
        self.assertIn("goldfish_NN", hint)
        self.assertNotIn("A1, A2", hint)
        self.assertIn("for planning it defaults to the latest passing planning round's id", hint)
        self.assertIn("defaults to the latest passing planning round's id", text)
        self.assertIn("an explicit id wins", text)

    def test_the_worktree_is_created_from_origin_main_and_its_base_recorded(self) -> None:
        text = self.flat("worktrees.md")
        self.assertIn("worktree add -b <branch> <path> origin/main", text)
        self.assertIn("after a fetch; the base commit is recorded in step 4", text)
