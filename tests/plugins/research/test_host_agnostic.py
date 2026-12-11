"""The skill names a capability, never the agent host that supplies it.

Two guards -- one over the shipped Markdown, one over the scripts and the dashboard page -- plus the
maintenance line that keeps the subagent package fact in `AGENTS.md`, and the README allowlist: the
host-specific install commands stay in their own sections, the narrative names no host.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SKILLS = REPO_ROOT / "plugins/research/skills"
SCRIPTS = SKILLS / "project/scripts"

# The removed host is built from two parts, so that this file does not name it.
REMOVED_HOST = "co" + "dex"
# A target repository's instruction-file names are a convention, not a host: they are stripped first.
INSTRUCTION_FILES = ("AGENTS.md", "CLAUDE.md")

MARKDOWN_HOSTS = re.compile(
    rf'(?i)claude|\bpi\b|{REMOVED_HOST}|pi-subagents|subagents_enable|context: "fresh"|subagent\('
)
SCRIPT_HOSTS = re.compile(
    r'PI_SESSION_ID|CLAUDE_CODE_SESSION_ID|CLAUDE_CONFIG_DIR|~/.claude|~/.pi|\.claude\b|\.pi\b'
    r'|claude --resume|pi --session|pi-subagents|"claude"|"pi"'
)
ALLOWED_SCRIPT = "hosts.py"
MARKETPLACE = "## Install through a marketplace"
CLONE = "## Development from a clone"
VERSIONING = "## Versioning and updates"
MAINTENANCE = (
    "Delegation was verified 2026-12-11 against `pi-subagents` 0.89.0 on Pi and Claude Code; "
    "re-verify when a host renames its tool."
)


def strip_names(line: str, names: tuple[str, ...]) -> str:
    for name in names:
        line = line.replace(name, "")
    return line


def strip_instructions(line: str) -> str:
    return strip_names(line, INSTRUCTION_FILES)


def strip_manifest_and_instructions(line: str) -> str:
    return strip_names(line, (*INSTRUCTION_FILES, ".claude-plugin"))


def hits(pattern: re.Pattern[str], path: Path, strip: Callable[[str], str]) -> list[str]:
    """Every line of the file that matches after the strip, as file:line: text."""
    text = path.read_text(encoding="utf-8")
    return [
        f"{path.relative_to(REPO_ROOT)}:{number}: {line.strip()}"
        for number, line in enumerate(text.splitlines(), 1)
        if pattern.search(strip(line))
    ]


def markdown_files() -> list[Path]:
    return sorted(SKILLS.rglob("*.md"))


def script_files() -> list[Path]:
    return sorted([*SCRIPTS.glob("*.py"), *SCRIPTS.glob("*.html")])


@pytest.mark.parametrize("path", markdown_files(), ids=lambda path: str(path.relative_to(SKILLS)))
def test_the_shipped_markdown_names_no_host(path: Path) -> None:
    assert hits(MARKDOWN_HOSTS, path, strip_instructions) == []


@pytest.mark.parametrize("path", script_files(), ids=lambda path: path.name)
def test_the_scripts_name_no_host_outside_the_adapter(path: Path) -> None:
    if path.name == ALLOWED_SCRIPT:
        pytest.skip("the adapter is the one module where a host's layout is spelled")
    assert hits(SCRIPT_HOSTS, path, strip_manifest_and_instructions) == []


def test_the_maintenance_line_is_in_agents_md() -> None:
    text = " ".join((REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8").split())
    assert " ".join(MAINTENANCE.split()) in text


def test_the_readme_names_a_host_only_in_the_install_sections() -> None:
    allowed = (MARKETPLACE, CLONE, VERSIONING)
    section = ""
    outside: list[str] = []
    for number, line in enumerate((REPO_ROOT / "README.md").read_text(encoding="utf-8").splitlines(), 1):
        if line.startswith("## "):
            section = line.strip()
        if MARKDOWN_HOSTS.search(strip_instructions(line)) and section not in allowed:
            outside.append(f"{number}: {line.strip()}")
    assert outside == []
