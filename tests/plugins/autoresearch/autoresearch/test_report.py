"""Status, the completion report's pure parts and the repository pointer."""

from __future__ import annotations

from pathlib import Path

import autoresearch_report as report
import pytest

from .conftest import run_cli


def test_pointer_text_names_the_file_and_no_host(capsys: pytest.CaptureFixture[str]) -> None:
    kinds = ("CLAUDE.md", "AGENTS.md")
    for name in kinds:
        text = report.pointer_text(name.removesuffix(".md").lower())
        assert text.startswith(f"<!-- autoresearch pointer for {name} -->\n## Optimization campaigns\n")
        assert '"$AUTORESEARCH_BIN" status' in text
    first, second = (report.pointer_text(name.removesuffix(".md").lower()) for name in kinds)
    assert first.splitlines()[1:] == second.splitlines()[1:]
    code, payload = run_cli(capsys, ["pointer", "--for", "agents"])
    assert (code, payload["text"]) == (0, report.pointer_text("agents"))


def test_the_summary_of_a_campaign_before_its_freeze(tmp_path: Path) -> None:
    from autoresearch_state import empty_state

    text = report.summary_markdown(report.build_report(empty_state("c1"), None, [], tmp_path, None))
    assert text.startswith("# Campaign c1")
    assert "not frozen" in text


def test_report_of_an_unknown_campaign_is_refused(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    code, payload = run_cli(capsys, ["--workspace", str(tmp_path), "report", "--campaign", "nope"])
    assert (code, payload["error"]["code"]) == (4, "campaign_missing")
