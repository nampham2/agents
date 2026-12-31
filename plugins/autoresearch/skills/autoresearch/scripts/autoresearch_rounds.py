"""Rounds of the fresh-starts and fork policies (catalogue entry T10, sections 5.5 and 6.9).

A round freezes the leader, the parent commit and an equal allocation per branch when it opens.
Branches work until the submission cutoff; at the cutoff live attempts are fenced and killed, the
pinned submissions are admitted, branches without one are recorded missing, and the admitted
submissions are evaluated on the development stage. The round closes when every admitted
evaluation is terminal or the result deadline passes: a deterministic profile ranks every verified
candidate (best gain first, submission order on a tie); a noisy profile confirms one finalist. The
incumbent is kept when no candidate qualifies, late submissions and unconfirmed evaluations are
recorded, and the winner's commit is where the trunk continues. `run_rounds` drives the whole
schedule (trunk segments and rounds) through the worker pool.
"""

from collections.abc import Generator
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from autoresearch_errors import BudgetError, RefusedError
from autoresearch_state import register

if TYPE_CHECKING:
    from autoresearch_cli import Context
    from autoresearch_decide import Verdict
    from autoresearch_ledger import Ledger, Transaction
    from autoresearch_pool import Pool
    from autoresearch_runner import Progress
    from autoresearch_schedule import Phase

TERMINAL = ("completed", "invalid", "cancelled")
ADMITTED = ("pinned", "evaluating", "decided")
STOPPED_BRANCH = ("paused", "closed", "blocked")
TRUNK = "b01"


def _ledger(ctx: "Context", campaign: str) -> "Ledger":
    from autoresearch_ledger import campaign_ledger

    assert ctx.workspace is not None
    return campaign_ledger(ctx.workspace, campaign, now=ctx.now)


def _timeout(ctx: "Context") -> float:
    from autoresearch_ledger import lock_timeout

    return lock_timeout(ctx.env)


def _read(ledger: "Ledger") -> dict[str, Any]:
    from autoresearch_state import fold

    return fold(ledger.read(), ledger.campaign)


def current_round(state: dict[str, Any]) -> str | None:
    """The round that is open or waiting for results; at most one exists at a time."""
    for name, record in sorted(state["rounds"].items()):
        if record["status"] != "closed":
            return name
    return None


def _round_attempts(state: dict[str, Any], round_id: str) -> dict[str, dict[str, Any]]:
    return {name: record for name, record in state["attempts"].items() if record["round"] == round_id}


def live_in_round(state: dict[str, Any], round_id: str) -> list[str]:
    return sorted(name for name, record in _round_attempts(state, round_id).items() if record["status"] != "ended")


def branch_wants_attempt(state: dict[str, Any], round_id: str, branch: str) -> bool:
    """A branch may start another attempt: not stopped, nothing live, trials of its allocation left."""
    if state["branches"].get(branch, {}).get("status") in STOPPED_BRANCH:
        return False
    attempts = [record for record in _round_attempts(state, round_id).values() if record["branch"] == branch]
    if any(record["status"] != "ended" for record in attempts):
        return False
    return len(attempts) < state["rounds"][round_id]["allocation"]["trials"]


def _evaluation_of(state: dict[str, Any], submission: str) -> dict[str, Any] | None:
    evaluations = state["submissions"][submission]["evaluations"]
    return state["evaluations"][evaluations[0]] if evaluations else None


def round_due(state: dict[str, Any], round_id: str, now: datetime) -> Literal["none", "cutoff", "close"]:
    """`cutoff` once the cutoff time passed or no branch can do more; `close` once every admitted
    evaluation is terminal (or was never admitted to the evaluator) or the result deadline passed."""
    record = state["rounds"][round_id]
    if record["status"] == "open":
        done = not live_in_round(state, round_id) and not any(
            branch_wants_attempt(state, round_id, branch) for branch in record["branches"]
        )
        return "cutoff" if done or now >= datetime.fromisoformat(record["cutoff_at"]) else "none"
    if record["status"] == "cutoff":
        evaluations = [_evaluation_of(state, submission) for submission in record["admitted"]]
        finished = all(item is None or item["status"] in TERMINAL for item in evaluations)
        return "close" if finished or now >= datetime.fromisoformat(record["result_deadline_at"]) else "none"
    return "none"


# Opening.


def _branch_names(state: dict[str, Any], width: int) -> list[str]:
    """New branch ids after every existing one; `b01` stays the trunk's."""
    used = [int(name[1:]) for name in state["branches"]] + [1]
    first = max(used) + 1
    return [f"b{first + offset:02d}" for offset in range(width)]


def _times(ctx: "Context", state: dict[str, Any], resolved: dict[str, Any], seconds: float) -> tuple[str, str]:
    from autoresearch_budget import deadline_remaining
    from autoresearch_files import iso

    now = ctx.now()
    left = deadline_remaining(state, resolved, now)
    window = seconds if left is None else max(0.0, min(seconds, left))
    cutoff = now + timedelta(seconds=window)
    deadline = cutoff + timedelta(minutes=resolved["search"]["round"]["result_grace_minutes"])
    return iso(cutoff), iso(deadline)


def open_round(ctx: "Context", campaign: str, phase: "Phase", *, index: int = 0) -> dict[str, Any]:
    """Freeze the leader and the parent, allocate each branch equally and open the round's branches."""
    from autoresearch_decide import leader_view
    from autoresearch_runner import resolved_contract
    from autoresearch_schedule import ROUND_KINDS, allocation

    assert ctx.workspace is not None
    ledger = _ledger(ctx, campaign)
    with ledger.transaction("supervisor", timeout=_timeout(ctx)) as transaction:
        state = transaction.state
        if state["status"] != "active" or current_round(state) is not None:
            raise RefusedError(
                "round_refused", f"campaign {campaign} cannot open a round now", {"status": state["status"]}
            )
        resolved = resolved_contract(ctx, campaign, state)
        kind = ROUND_KINDS[resolved["search"]["policy"]] if resolved["search"]["policy"] in ROUND_KINDS else "fork"
        round_id = f"r{state['counters']['round'] + 1:03d}"
        leader = leader_view(state)
        baseline = phase.parent == "baseline"
        share = allocation(phase, resolved)
        cutoff_at, deadline_at = _times(ctx, state, resolved, share["seconds"])
        data = {
            "kind": kind,
            "width": phase.width,
            "parent_commit": state["baseline"]["commit"] if baseline else leader["commit"],
            "parent_submission": None if baseline else leader["submission"],
            "allocation": share,
            "cutoff_at": cutoff_at,
            "result_deadline_at": deadline_at,
            "branches": _branch_names(state, phase.width),
            "phase": index,
            "expected_leader": leader,
        }
        transaction.append("round_opened", data, key=f"round:{round_id}", round=round_id)
        origin = "fresh" if kind == "fresh_starts" else "fork"
        for branch in data["branches"]:
            opened = {
                "branch": branch,
                "parent_commit": data["parent_commit"],
                "origin": origin,
                "worktree": str(ctx.workspace / "worktrees" / campaign / branch),
            }
            transaction.append("branch_opened", opened, key=f"branch:{branch}", round=round_id)
    return {"round": round_id, **data}


# Cutoff.


def _fence_live(ctx: "Context", transaction: "Transaction", live: list[str]) -> list[int]:
    """Fence every live attempt of the round; end the interactive ones (nothing else will). The
    process groups of the headless ones, which the supervisor ends once they are killed."""
    from autoresearch_runner import Ending, parse_attempt_usage, record_end

    assert ctx.workspace is not None
    state = transaction.state
    groups = []
    for attempt in live:
        transaction.append("attempt_fenced", {"reason": "round_cutoff"}, key=f"fence:{attempt}", attempt=attempt)
        record = state["attempts"][attempt]
        if record["pgid"]:
            groups.append(record["pgid"])
        elif record["mode"] == "interactive":
            directory = ctx.workspace / "campaigns" / state["campaign"] / "attempts" / attempt
            usage = parse_attempt_usage(state, record, directory)
            record_end(transaction, attempt, Ending("cancelled"), usage, directory)
    return groups


def _admitted(state: dict[str, Any], round_id: str) -> list[str]:
    attempts = _round_attempts(state, round_id)
    return sorted(
        name
        for name, record in state["submissions"].items()
        if record["attempt"] in attempts and record["status"] in ADMITTED
    )


def _evaluate_admitted(ctx: "Context", campaign: str, admitted: list[str]) -> list[str]:
    """Request and start (local: run) each admitted submission's development evaluation."""
    from autoresearch_backend import submit_evaluation
    from autoresearch_evaluate import request_candidate

    evaluations = []
    for submission in admitted:
        try:
            evaluation = request_candidate(ctx, campaign, submission)
        except BudgetError:
            continue  # the evaluator budget is spent: recorded unconfirmed when the round closes
        submit_evaluation(ctx, campaign, evaluation)
        evaluations.append(evaluation)
    return evaluations


def cutoff(ctx: "Context", campaign: str, round: str) -> dict[str, Any]:
    """Fence and kill the round's live attempts, admit the pinned submissions, record the missing
    branches, then evaluate the admitted submissions (section 6.9)."""
    from autoresearch_procs import kill_group
    from autoresearch_runner import resolved_contract

    ledger = _ledger(ctx, campaign)
    with ledger.transaction("supervisor", timeout=_timeout(ctx)) as transaction:
        state = transaction.state
        record = state["rounds"][round]
        if record["status"] != "open":
            return {"round": round, "admitted": record["admitted"], "missing_branches": record["missing"]}
        live = live_in_round(state, round)
        groups = _fence_live(ctx, transaction, live)
        admitted = _admitted(transaction.state, round)
        branches = {state["submissions"][name]["branch"] for name in admitted}
        missing = [branch for branch in record["branches"] if branch not in branches]
        data = {"admitted": admitted, "missing_branches": missing, "fenced_attempts": live}
        transaction.append("round_cutoff", data, key=f"cutoff:{round}", round=round)
        grace = resolved_contract(ctx, campaign, state)["host"]["kill_grace_seconds"]
    for pgid in groups:
        kill_group(pgid, grace)
    evaluations = _evaluate_admitted(ctx, campaign, admitted)
    return {"round": round, **data, "evaluations": evaluations}


# Closing.


def _candidates(state: dict[str, Any], admitted: list[str]) -> tuple[list[dict[str, Any]], list[str]]:
    """The finished development results of the current segment, and the admitted ones not finished."""
    from autoresearch_decide import candidate_view

    candidates, unconfirmed = [], []
    for submission in admitted:
        record = _evaluation_of(state, submission)
        evaluation = state["submissions"][submission]["evaluations"][0] if record else submission
        if record is None or record["status"] not in TERMINAL:
            unconfirmed.append(evaluation)
        elif record["segment"] == state["segment"] and record["status"] != "cancelled":
            candidates.append({**candidate_view(state, evaluation), "evaluation": evaluation})
    return candidates, unconfirmed


def _no_promotion(rule: str, reason: str, stats: dict[str, Any]) -> "Verdict":
    from autoresearch_decide import Verdict

    return Verdict("round_closed_no_promotion", None, rule, reason, stats)


def rank_verdict(state: dict[str, Any], candidates: list[dict[str, Any]], rules: dict) -> tuple["Verdict", list]:
    """Deterministic: rank every verified candidate; the best one that clears the minimum is promoted."""
    from autoresearch_decide import ROUND_RANK, Verdict, rank_round

    ranked = rank_round(candidates, state["leader"], rules)
    evaluations = [item["evaluation"] for item in candidates]
    stats = {"ranked": [item["submission"] for item in ranked], "candidates": len(candidates)}
    if not ranked:
        return _no_promotion(
            ROUND_RANK, "no verified candidate clears the minimum gain; incumbent kept", stats
        ), evaluations
    best = ranked[0]
    stats.update(gain=best["gain"], score=best["score"], incumbent_score=state["leader"]["score"])
    reason = f"best of {len(candidates)} verified candidates, gain {best['gain']:g}"
    return Verdict("promote", best["submission"], ROUND_RANK, reason, stats), evaluations


def finalist(state: dict[str, Any], candidates: list[dict[str, Any]], direction: str) -> dict[str, Any] | None:
    """Noisy: the candidate with the best positive development gain over the incumbent's development
    score (submission order on a tie), or None."""
    from autoresearch_decide import incumbent_dev_score, signed_gain, submission_sequence

    bar = incumbent_dev_score(state)
    scored = [
        {**item, "gain": signed_gain(bar, item["score"], direction)}
        for item in candidates
        if item["valid"] and item["checks_passed"] and item["score"] is not None
    ]
    scored = [item for item in scored if item["gain"] > 0]
    scored.sort(key=lambda item: (-item["gain"], submission_sequence(str(item["submission"]))))
    return scored[0] if scored else None


def paired_verdict(ctx: "Context", campaign: str, state: dict, candidates: list, rules: dict) -> tuple["Verdict", list]:
    """Noisy: confirm one finalist with the paired run; promote only on its confirmed verdict."""
    from autoresearch_confirm import confirm_finalist
    from autoresearch_decide import PAIRED, Verdict, candidate_view, decide_paired

    evaluations = [item["evaluation"] for item in candidates]
    chosen = finalist(state, candidates, rules["direction"])
    if chosen is None:
        return _no_promotion(PAIRED, "no candidate has a positive development gain; incumbent kept", {}), evaluations
    confirmation, after = confirm_finalist(ctx, campaign, chosen["submission"])
    verdict = decide_paired(candidate_view(after, confirmation), rules)
    stats = {**verdict.stats, "finalist": chosen["submission"]}
    if verdict.kind == "promote":
        return Verdict("promote", chosen["submission"], PAIRED, verdict.reason, stats), [*evaluations, confirmation]
    return _no_promotion(PAIRED, f"finalist not confirmed: {verdict.reason}", stats), [*evaluations, confirmation]


def _late(transaction: "Transaction", round_id: str, admitted: list[str]) -> list[str]:
    """Submissions of the round that missed the cutoff: received but never admitted are rejected now;
    the ones refused after the cutoff (`round_closed`) were rejected when they came."""
    state = transaction.state
    attempts = _round_attempts(state, round_id)
    late = []
    for name, record in sorted(state["submissions"].items()):
        if record["attempt"] not in attempts or name in admitted:
            continue
        if record["status"] == "received":
            ids = {"attempt": record["attempt"], "submission": name}
            data = {"code": "round_closed", "violations": []}
            transaction.append("submission_rejected", data, key=f"reject:{name}", **ids)
            late.append(name)
        elif record.get("code") == "round_closed":
            late.append(name)
    return late


def round_decision(state: dict[str, Any], round_id: str, verdict: "Verdict") -> tuple["Verdict | None", dict]:
    """The verdict the round may record and the leader it expects: none while the campaign is not
    active; the incumbent kept (`leader_moved`) when the leader moved since the round opened."""
    from autoresearch_decide import leader_view

    if state["status"] != "active":
        return None, {}
    expected = state["rounds"][round_id]["expected_leader"]
    if leader_view(state) != expected:
        return _no_promotion(verdict.rule, "leader_moved", {}), leader_view(state)
    return verdict, expected


def _decide_round(transaction: "Transaction", round_id: str, verdict: "Verdict", evaluations: list[str]) -> dict:
    """The round's one decision under the lock (key `decide:<round>`)."""
    from autoresearch_decide import append_decision

    state = transaction.state
    decided, expected = round_decision(state, round_id, verdict)
    if decided is None:
        return {"decision": None, "kind": None, "reason": f"fenced: {state['status']}"}
    data = {
        "decision": f"dec-{state['counters']['decision'] + 1:04d}",
        "kind": decided.kind,
        "rule": decided.rule,
        "expected_leader": expected,
        "new_leader": None,
        "evaluations": evaluations,
        "reason": decided.reason,
        "stats": decided.stats,
    }
    append_decision(transaction, decided, data, f"decide:{round_id}", round_id)
    return data


def _record_close(ledger: "Ledger", ctx: "Context", round_id: str, outcome: tuple, unconfirmed: list[str]) -> dict:
    verdict, evaluations = outcome
    with ledger.transaction("supervisor", timeout=_timeout(ctx)) as transaction:
        record = transaction.state["rounds"][round_id]
        if record["status"] == "closed":
            return {"decision": record["decision"], "late_submissions": record["late"], "unconfirmed": unconfirmed}
        decision = _decide_round(transaction, round_id, verdict, evaluations)
        late = _late(transaction, round_id, record["admitted"])
        data = {"decision": decision["decision"], "late_submissions": late, "unconfirmed": unconfirmed}
        transaction.append("round_closed", data, key=f"close:{round_id}", round=round_id)
        for branch in record["branches"]:
            if transaction.state["branches"][branch]["status"] != "closed":
                closed = {"branch": branch, "reason": "round_closed"}
                transaction.append("branch_closed", closed, key=f"branch-close:{branch}")
        leader = transaction.state["leader"]
        if decision.get("kind") == "promote" and TRUNK in transaction.state["branches"]:
            transaction.append("branch_tip_moved", {"branch": TRUNK, "tip": leader["commit"], "reason": "reset"})
    return {**data, "kind": decision.get("kind"), "reason": decision.get("reason")}


def close_round(ctx: "Context", campaign: str, round: str) -> dict[str, Any]:
    """Rank or confirm, decide once, record late and unconfirmed work, close the branches, publish the
    leader and clean the round's worktrees up (a dirty one is kept with its work)."""
    from autoresearch_decide import publish_leader, rules_of
    from autoresearch_runner import cleanup_worktree, resolved_contract
    from autoresearch_workspace import Layout

    assert ctx.workspace is not None
    ledger = _ledger(ctx, campaign)
    state = _read(ledger)
    record = state["rounds"][round]
    rules = rules_of(resolved_contract(ctx, campaign, state))
    candidates, unconfirmed = _candidates(state, record["admitted"])
    if record["status"] == "closed":
        outcome = rank_verdict(state, [], rules)
    elif rules["mode"] == "paired-latency":
        outcome = paired_verdict(ctx, campaign, state, candidates, rules)
    else:
        outcome = rank_verdict(state, candidates, rules)
    result = _record_close(ledger, ctx, round, outcome, unconfirmed)
    state = _read(ledger)
    publish_leader(Path(state["repo"]), Layout(ctx.workspace), state)
    for branch in record["branches"]:
        worktree = state["branches"][branch]["worktree"]
        cleanup_worktree(ctx, ledger, Path(state["repo"]), Path(worktree))
    return {"round": round, **result}


# The schedule driver.


def _next_round_launch(ctx: "Context", ledger: "Ledger", state: dict[str, Any], round_id: str) -> Any:
    """Reserve the next attempt of the round's first branch that wants one; None when none does."""
    from autoresearch_runner import reserve_headless

    for branch in state["rounds"][round_id]["branches"]:
        if branch_wants_attempt(state, round_id, branch):
            worktree = Path(state["branches"][branch]["worktree"])
            return reserve_headless(ctx, ledger, branch, worktree, round_id)
    return None


class Driver:
    """One `run` of a round policy: the schedule steps the pool supervises."""

    def __init__(self, ctx: "Context", ledger: "Ledger", pool: "Pool", progress: "Progress", limit: int | None):
        self.ctx = ctx
        self.ledger = ledger
        self.pool = pool
        self.progress = progress
        self.limit = limit
        self.launched = 0

    def _launch(self, launch: Any) -> dict[str, Any]:
        from autoresearch_runner import pool_launch

        self.launched += 1
        return pool_launch(self.ctx, self.ledger, launch, self.progress)

    def _limited(self) -> bool:
        return self.limit is not None and self.launched >= self.limit

    def round_step(self, state: dict[str, Any], round_id: str) -> tuple[bool, Any]:
        """(acted, launch): a cutoff or close acts; else the next branch attempt, or None to wait."""
        due = round_due(state, round_id, self.ctx.now())
        if due == "cutoff":
            self.progress.rounds.append(cutoff(self.ctx, self.ledger.campaign, round_id))
            return True, None
        if due == "close":
            self.progress.rounds.append(close_round(self.ctx, self.ledger.campaign, round_id))
            return True, None
        if state["rounds"][round_id]["status"] != "open" or self.pool.capacity() <= 0 or self._limited():
            return False, None  # wait: results, a free worker slot, or (at the attempt limit) live attempts
        try:
            launch = _next_round_launch(self.ctx, self.ledger, state, round_id)
        except BudgetError:
            launch = None
            if not live_in_round(state, round_id):  # nothing more can be admitted: cut the round off now
                self.progress.rounds.append(cutoff(self.ctx, self.ledger.campaign, round_id))
                return True, None
        return False, None if launch is None else self._launch(launch)

    def _intents(self, state: dict[str, Any]) -> str | None:
        from autoresearch_runner import _checkpoint

        if state["intents"]["cancel"]:
            return "cancelled"
        if self.pool.live or self.pool.pending:
            return "wait" if state["intents"]["pause"] or state["status"] == "paused" else None
        return _checkpoint(self.ctx, self.ledger, state, TRUNK)

    def schedule_step(self, state: dict[str, Any]) -> tuple[str | None, Any]:
        """(stop, launch) between rounds: open the next round, or the next trunk attempt."""
        from autoresearch_runner import _branch_stop, _exhausted, close_campaign, reserve_headless, resolved_contract
        from autoresearch_schedule import next_phase, plan, spent_fraction

        if state["status"] == "baselining":
            self.progress.refused = {"code": "baseline_pending"}
            return "idle", None
        stop = _exhausted(self.ctx, self.ledger, state)
        if stop is not None:
            return stop, None
        resolved = resolved_contract(self.ctx, self.ledger.campaign, state)
        found = next_phase(
            plan(resolved["search"]["policy"], resolved["search"]), spent_fraction(state, resolved), state
        )
        if found is None:
            close_campaign(self.ctx, self.ledger, "policy_complete")
            return "policy_complete", None
        index, phase = found
        if phase.kind == "round":
            self.progress.rounds.append(open_round(self.ctx, self.ledger.campaign, phase, index=index))
            return None, None
        stop = _branch_stop(state, TRUNK)
        if stop is not None:
            return stop, None
        assert self.ctx.workspace is not None
        worktree = self.ctx.workspace / "worktrees" / self.ledger.campaign / TRUNK
        try:
            return None, self._launch(reserve_headless(self.ctx, self.ledger, TRUNK, worktree))
        except BudgetError as error:
            self.progress.refused = {"code": error.code, **error.details}
            return "idle", None

    def steps(self) -> Generator[dict[str, Any] | None, None, str]:
        """The policy iterator `supervise` drives; it returns the stop reason."""
        from autoresearch_backend import poll_campaign
        from autoresearch_runner import process_queue

        while True:
            state = _read(self.ledger)
            stop = self._intents(state)
            if stop == "wait":
                yield None
                continue
            if stop is not None:
                return stop
            poll_campaign(self.ctx, self.ledger.campaign)
            self.progress.add_queue(process_queue(self.ctx, self.ledger.campaign))
            state = _read(self.ledger)
            if self._limited() and not self.pool.live:
                return "max_attempts"  # an open round goes on at the next `run`
            round_id = current_round(state)
            if round_id is not None:
                acted, launch = self.round_step(state, round_id)
                if not acted:
                    yield launch
                continue
            if self.pool.live:
                yield None
                continue
            stop, launch = self.schedule_step(state)
            if stop is not None:
                return stop
            if launch is not None:
                yield launch


def run_rounds(ctx: "Context", ledger: "Ledger", progress: "Progress", max_attempts: int | None) -> str:
    """`run` for the fresh-starts and fork policies: the schedule through the worker pool."""
    from autoresearch_pool import Pool, supervise
    from autoresearch_runner import finish_cancel, resolved_contract
    from autoresearch_workspace import Layout

    assert ctx.workspace is not None
    budget = resolved_contract(ctx, ledger.campaign, _read(ledger))["budget"]
    lock_dir = Layout(ctx.workspace).timing_lock(0).parent
    pool = Pool(budget["maximum_active_workers"], budget["maximum_active_timing_runs"], lock_dir)
    driver = Driver(ctx, ledger, pool, progress, max_attempts)
    stop = supervise(ctx, ledger.campaign, driver.steps(), pool)["stop_reason"]
    if stop == "cancelled":
        finish_cancel(ctx, ledger)
    return stop


# Fold handlers (section 4.3).


@register("round_opened")
def _on_round_opened(state: dict[str, Any], event: dict[str, Any]) -> None:
    data = event["data"]
    state["rounds"][event["round"]] = {
        "id": event["round"],
        "status": "open",
        "kind": data["kind"],
        "phase": data.get("phase", -1),
        "width": data["width"],
        "parent_commit": data["parent_commit"],
        "parent_submission": data["parent_submission"],
        "expected_leader": data.get("expected_leader"),
        "allocation": data["allocation"],
        "cutoff_at": data["cutoff_at"],
        "result_deadline_at": data["result_deadline_at"],
        "branches": data["branches"],
        "admitted": [],
        "missing": [],
        "late": [],
        "unconfirmed": [],
        "decision": None,
    }
    state["counters"]["round"] += 1


@register("round_cutoff")
def _on_round_cutoff(state: dict[str, Any], event: dict[str, Any]) -> None:
    record = state["rounds"][event["round"]]
    record.update(status="cutoff", admitted=event["data"]["admitted"], missing=event["data"]["missing_branches"])


@register("round_closed")
def _on_round_closed(state: dict[str, Any], event: dict[str, Any]) -> None:
    data = event["data"]
    record = state["rounds"][event["round"]]
    record.update(
        status="closed", decision=data["decision"], late=data["late_submissions"], unconfirmed=data["unconfirmed"]
    )
