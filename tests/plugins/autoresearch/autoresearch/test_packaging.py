"""The autoresearch plugin's install surfaces: manifests, launchers and the shared selector.

Claude Code runs `bin/autoresearch` from PATH; Pi runs the launcher beside the loaded `SKILL.md`.
Both must reach the same CLI, and the copied `python_select.sh` must stay byte-identical to the
research plugin's, so the Python floor lives in one text checked twice.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from tests.conftest import AUTORESEARCH_SCRIPTS, REPO_ROOT, SKILL_SCRIPTS

PLUGIN = REPO_ROOT / "plugins/autoresearch"
BIN = PLUGIN / "bin/autoresearch"
LAUNCHER = AUTORESEARCH_SCRIPTS / "autoresearch"
SURFACES = {"claude-wrapper": BIN, "pi-skill-launcher": LAUNCHER}


def _run(*command: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(command), capture_output=True, text=True, check=False)


def test_the_selector_is_byte_identical_to_the_research_copy() -> None:
    copy = (AUTORESEARCH_SCRIPTS / "python_select.sh").read_bytes()
    assert copy != b""
    assert copy == (SKILL_SCRIPTS / "python_select.sh").read_bytes()


def test_the_launchers_are_executable_and_the_selector_is_only_sourced() -> None:
    assert os.access(BIN, os.X_OK)
    assert os.access(LAUNCHER, os.X_OK)
    assert not os.access(AUTORESEARCH_SCRIPTS / "python_select.sh", os.X_OK)


def test_the_wrapper_delegates_to_the_skill_launcher_and_the_launcher_to_the_cli() -> None:
    assert "../skills/autoresearch/scripts/autoresearch" in BIN.read_text(encoding="utf-8")
    assert "autoresearch_cli.py" in LAUNCHER.read_text(encoding="utf-8")


@pytest.mark.parametrize("surface", SURFACES.values(), ids=SURFACES.keys())
def test_help_runs_through_both_surfaces(surface: Path) -> None:
    result = _run(str(surface), "--help")
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("usage: autoresearch")
    for command in ("init", "run", "retro", "pointer", "submit", "optimizer-random"):
        assert command in result.stdout


def test_the_launcher_runs_through_bash_as_pi_calls_it() -> None:
    result = _run("bash", str(LAUNCHER), "--version")
    assert result.returncode == 0, result.stderr
    manifest = json.loads((PLUGIN / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
    assert result.stdout.strip() == f"autoresearch {manifest['version']}"


def test_the_manifest_names_the_plugin_without_a_skills_key() -> None:
    manifest = json.loads((PLUGIN / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "autoresearch"
    assert "skills" not in manifest
    assert manifest["description"]


def test_both_hosts_list_the_plugin() -> None:
    marketplace = json.loads((REPO_ROOT / ".claude-plugin/marketplace.json").read_text(encoding="utf-8"))
    sources = {plugin["name"]: plugin["source"] for plugin in marketplace["plugins"]}
    assert sources == {"research": "./plugins/research", "autoresearch": "./plugins/autoresearch"}
    package = json.loads((REPO_ROOT / "package.json").read_text(encoding="utf-8"))
    assert package["pi"]["skills"] == ["./plugins/research/skills", "./plugins/autoresearch/skills"]


def test_the_skill_names_itself() -> None:
    text = (PLUGIN / "skills/autoresearch/SKILL.md").read_text(encoding="utf-8")
    assert text.startswith("---\nname: autoresearch\n")
