"""The documents agree with the CLI and the schemas (section 10.2, doc test).

Every `autoresearch <command>` (or `"$AUTORESEARCH_BIN" <command>`) that the design, the skill or
its operator reference names in code is a command of the parser, and the skill plus its reference
name every command, so an agent that reads only those two files meets the whole CLI. Every YAML
example of the operator reference carries a `# file: PATH` header; the plugin's own parser and
schema accept it, and every contract example freezes through `init` against the profiles the
reference shows.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from typing import Any

import autoresearch_cli as cli
import pytest
from autoresearch_contract import validate_contract
from autoresearch_profiles import validate_profile, validate_retro_profile
from autoresearch_yaml import load

from tests.conftest import REPO_ROOT

from .conftest import git, run_cli

PLUGIN = REPO_ROOT / "plugins/autoresearch/skills/autoresearch"
DESIGN = REPO_ROOT / "docs/autoresearch/design.md"
SKILL = PLUGIN / "SKILL.md"
OPERATOR = PLUGIN / "references/operator.md"
DOCUMENTS = (DESIGN, SKILL, OPERATOR)

FENCE = re.compile(r"^```[^\n]*\n(.*?)^```", re.DOTALL | re.MULTILINE)
INLINE = re.compile(r"`([^`\n]+)`")
COMMAND = re.compile(
    r'(?<![\w/:.@$-])(?:autoresearch|"\$AUTORESEARCH_BIN")(?:\s+--workspace(?:=|\s+)\S+)?\s+([a-z][a-z-]*)'
)
YAML_BLOCK = re.compile(r"^```yaml\n(.*?)^```", re.DOTALL | re.MULTILINE)
HEADER = re.compile(r"\A# file: (\S+)\n")


def parser_commands() -> set[str]:
    action = next(a for a in cli.build_parser()._actions if isinstance(a, argparse._SubParsersAction))
    return set(action.choices)


def code_spans(text: str) -> list[str]:
    """Fenced blocks and inline code spans: the only places a command is written to be typed."""
    blocks = FENCE.findall(text)
    prose = FENCE.sub("", text)
    return [*blocks, *INLINE.findall(prose)]


def named_commands(text: str) -> set[str]:
    return {match for span in code_spans(text) for match in COMMAND.findall(span)}


def yaml_examples(text: str) -> list[tuple[str, str]]:
    """Every YAML example as (header path, text); an example without a header fails the test."""
    examples = []
    for block in YAML_BLOCK.findall(text):
        header = HEADER.match(block)
        assert header is not None, f"YAML example without a '# file: PATH' header:\n{block}"
        examples.append((header.group(1), block))
    return examples


def kind_of(path: str) -> str:
    if ".autoresearch/profiles/" in path:
        return "profile"
    if "retro/profiles/" in path:
        return "retro"
    return "contract"


def examples_of(kind: str) -> list[tuple[str, str]]:
    return [(path, text) for path, text in yaml_examples(OPERATOR.read_text(encoding="utf-8")) if kind_of(path) == kind]


def test_the_command_scan_finds_code_and_ignores_prose() -> None:
    text = (
        "The autoresearch plugin runs `autoresearch run --campaign C` and\n"
        '```bash\nautoresearch --workspace WS poll\n"$AUTORESEARCH_BIN" submit\n'
        "scripts/autoresearch --help\n```\n"
        "`/autoresearch:autoresearch` `autoresearch_retro` `autoresearch frobnicate`\n"
    )
    assert named_commands(text) == {"run", "poll", "submit", "frobnicate"}


@pytest.mark.parametrize("document", DOCUMENTS, ids=lambda path: path.name)
def test_every_command_a_document_names_is_a_parser_command(document: Path) -> None:
    named = named_commands(document.read_text(encoding="utf-8"))
    assert named, f"{document.name} names no command; the scan found nothing to check"
    assert named - parser_commands() == set()


def test_the_skill_and_its_reference_name_every_command() -> None:
    named = named_commands(SKILL.read_text(encoding="utf-8")) | named_commands(OPERATOR.read_text(encoding="utf-8"))
    assert parser_commands() - named == set()


def test_every_yaml_example_validates_with_the_plugin_schema(tmp_path: Path) -> None:
    examples = yaml_examples(OPERATOR.read_text(encoding="utf-8"))
    kinds = [kind_of(path) for path, _ in examples]
    assert {"contract", "profile", "retro"} <= set(kinds), kinds
    contracts = {Path(path).name: text for path, text in examples if kind_of(path) == "contract"}
    for path, text in examples:
        document = load(text, source=path)
        if kind_of(path) == "contract":
            validate_contract(document)
        elif kind_of(path) == "profile":
            validate_profile(document, mutable_paths=[], name=Path(path).stem)
        else:
            validate_retro_profile(_with_contract_files(document, contracts, tmp_path), name=Path(path).stem)


def _with_contract_files(document: dict[str, Any], contracts: dict[str, str], directory: Path) -> dict[str, Any]:
    """The retro profile with each task contract written from the reference example of that file name."""
    for part in ("discovery", "confirmation"):
        for task in document["task_set"].get(part) or []:
            name = Path(task["contract"]).name
            assert name in contracts, f"retro task contract {name} is not an example of the reference"
            task["contract"] = str(directory / name)
            Path(task["contract"]).write_text(contracts[name], encoding="utf-8")
    return document


@pytest.mark.usefixtures("host_probe")
def test_every_contract_example_freezes_against_the_reference_profiles(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path
) -> None:
    for path, text in examples_of("profile"):
        text = _commit_workloads(toy_repo, tmp_path, load(text, source=path), text)
        (toy_repo / path).parent.mkdir(parents=True, exist_ok=True)
        (toy_repo / path).write_text(text, encoding="utf-8")
    git(toy_repo, "add", "-A")
    git(toy_repo, "commit", "-q", "-m", "reference profiles")
    contracts = examples_of("contract")
    assert contracts
    for index, (path, text) in enumerate(contracts):
        contract = tmp_path / f"{index}-{Path(path).name}"
        contract.write_text(text, encoding="utf-8")
        argv = ["--workspace", str(ws), "init", "--contract", str(contract), "--repo", str(toy_repo)]
        code, payload = run_cli(capsys, [*argv, "--campaign-id", f"doc-{index}", "--no-baseline"])
        assert code == 0, (path, payload)


def _commit_workloads(repo: Path, directory: Path, profile: dict[str, Any], text: str) -> str:
    """Create the in-repo workload files a profile names; point its absolute ones at scratch files."""
    for entry in (profile.get("workloads") or {}).values():
        target = Path(entry["path"])
        if target.is_absolute():
            scratch = directory / target.name
            scratch.write_text('{"request": 0}\n', encoding="utf-8")
            text = text.replace(entry["path"], str(scratch))
        elif not (repo / target).exists():
            (repo / target).parent.mkdir(parents=True, exist_ok=True)
            (repo / target).write_text('{"request": 0}\n', encoding="utf-8")
    return text
