"""Normal-mode batching text in grill.md, worktrees.md and pull-requests.md (T11).

Every check reads the Markdown with its code marks removed and its whitespace collapsed.
"""

from __future__ import annotations

import re

from tests.conftest import REPO_ROOT

REFS = REPO_ROOT / "plugins/research/skills/project/references"


def flat(name: str) -> str:
    text = (REFS / name).read_text(encoding="utf-8").replace("`", "")
    return re.sub(r"\s+", " ", text)


def test_grill_batches_every_question_in_one_alignment_message() -> None:
    text = flat("grill.md")
    assert (
        "The one alignment message presents, with the requirements and design, the delivery "
        "target, the proposed worktree path and branch, the empty seed commit, the push, the "
        "draft MR and the one approval to post replies and resolve threads, and the merge method"
    ) in text
    assert "squash, merge or rebase" in text
    assert "recent merge method" in text
    assert "One reply confirms all." in text
    # Round 6 (T17): the exception to the one message, stated in the text.
    assert "The agent does not ask where a decision already belongs to it." in text
    assert "workflow confirm kind alignment" in text


def test_worktrees_takes_the_batched_reply_as_confirmation_of_steps_2_to_6() -> None:
    text = flat("worktrees.md")
    assert "confirmation of steps 2-6 is the batched alignment reply" in text
    assert (
        "The agent asks again only when the proposal changes (a different path, branch, remote "
        "or target) or the reply did not cover a step."
    ) in text
    assert "explicit authorization" in text


def test_pull_requests_merge_quote_and_its_staleness() -> None:
    text = flat("pull-requests.md")
    assert "The merge record may quote the batched alignment reply for the merge and its method." in text
    assert (
        "The quote is stale when the delivery target changed (retarget) or the reply did not "
        "name the method. Then ask again after readiness."
    ) in text
    assert "This is a prose rule: no tool gate checks it." in text
