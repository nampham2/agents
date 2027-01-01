"""Attempt tokens and the operator/worker split (section 9, "Authority split").

A worker command runs inside an attempt whose environment carries `AUTORESEARCH_ATTEMPT`
(`<attempt>.<nonce>`); the ledger stores only the nonce's sha256. Operator commands refuse to run
while that variable is set, so a worker does not promote, cancel or recover by mistake.

The split guards against mistakes; it is not a security boundary. A worker with a shell runs as the
operator's OS user: it can unset the token and call operator commands, write the ledger, evidence
and artifacts in the workspace, and set git configuration shared with the target checkout. An
enforced boundary needs a container or a separate OS user (section 9).
"""

import hmac
import re
import secrets
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from autoresearch_errors import ConfigError, RefusedError
from autoresearch_files import sha256_bytes

ATTEMPT_VARIABLE = "AUTORESEARCH_ATTEMPT"
CAMPAIGN_VARIABLE = "AUTORESEARCH_CAMPAIGN"
TOKEN = re.compile(r"(att-\d{4,})\.([0-9a-f]{32})")


def mint_token() -> tuple[str, str]:
    """A fresh 128-bit nonce and the sha256 the ledger keeps instead of it."""
    nonce = secrets.token_hex(16)
    return nonce, sha256_bytes(nonce.encode())


def format_token(attempt: str, nonce: str) -> str:
    return f"{attempt}.{nonce}"


def require_operator(env: Mapping[str, str]) -> None:
    """Refuse an operator command started from inside an attempt."""
    if env.get(ATTEMPT_VARIABLE):
        raise RefusedError(
            "operator_in_attempt",
            f"operator commands refuse to run inside an attempt ({ATTEMPT_VARIABLE} is set)",
        )


def _refuse(code: str, message: str, attempt: str | None = None) -> RefusedError:
    return RefusedError(code, message, {"attempt": attempt} if attempt else {})


def parse_token(env: Mapping[str, str]) -> tuple[str, str]:
    """The (attempt, nonce) of the environment's token; refuses a missing or malformed one."""
    token = env.get(ATTEMPT_VARIABLE, "")
    if not token:
        raise _refuse("token_missing", f"worker commands run inside an attempt: {ATTEMPT_VARIABLE} is not set")
    match = TOKEN.fullmatch(token)
    if match is None:
        raise _refuse("token_malformed", f"{ATTEMPT_VARIABLE} is not of the form <attempt>.<32 hex>")
    return match.group(1), match.group(2)


def late_for_round(state: dict[str, Any], record: dict[str, Any]) -> bool:
    """A fenced attempt of a round past its cutoff: its submission is recorded as late, not accepted."""
    round_ = state.get("rounds", {}).get(record.get("round") or "")
    return bool(record.get("fenced")) and round_ is not None and round_["status"] != "open"


def require_worker(env: Mapping[str, str], state: dict[str, Any], *, late_ok: bool = False) -> dict[str, Any]:
    """The live attempt record the token names, or a refusal naming why the token is not live.
    `late_ok` lets `submit` through for an attempt fenced at its round's cutoff, so the late
    submission is recorded (and rejected) rather than lost."""
    attempt, nonce = parse_token(env)
    record = state["attempts"].get(attempt)
    if env.get(CAMPAIGN_VARIABLE) != state["campaign"] or record is None:
        raise _refuse("token_foreign", f"{attempt} is not an attempt of campaign {state['campaign']!r}", attempt)
    if not hmac.compare_digest(sha256_bytes(nonce.encode()), str(record.get("token_sha256"))):
        raise _refuse("token_foreign", f"the token does not match {attempt}", attempt)
    if late_ok and late_for_round(state, record):
        return record
    if record.get("fenced"):
        raise _refuse("token_fenced", f"{attempt} was fenced; its work is no longer accepted", attempt)
    if record.get("status") == "ended":
        raise _refuse("token_stale", f"{attempt} has ended", attempt)
    return record


def check_worker(workspace: Path, env: Mapping[str, str], *, late_ok: bool = False) -> dict[str, Any]:
    """The CLI's worker guard: read the attempt's campaign ledger without the lock and verify the token.

    A handler that appends re-checks under the ledger lock; this pre-check refuses early.
    """
    from autoresearch_ledger import campaign_ledger
    from autoresearch_state import fold

    attempt, _ = parse_token(env)
    campaign = env.get(CAMPAIGN_VARIABLE, "")
    try:
        ledger = campaign_ledger(workspace, campaign)
    except ConfigError:
        raise _refuse("token_foreign", f"{attempt} names no campaign in {workspace}", attempt) from None
    return require_worker(env, fold(ledger.read(), campaign), late_ok=late_ok)
