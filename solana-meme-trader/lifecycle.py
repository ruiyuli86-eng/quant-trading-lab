"""Strategy lifecycle with audit. human_approved can never be set automatically."""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")

RESEARCH = "research"
REPLAY = "replay"
PAPER = "paper"
CANDIDATE = "candidate"
PAUSED = "paused"
ELIMINATED = "eliminated"
HUMAN_APPROVED = "human_approved"

ALL = (RESEARCH, REPLAY, PAPER, CANDIDATE, PAUSED, ELIMINATED, HUMAN_APPROVED)

# Automatic transitions allowed for the engine / review job.
AUTO_ALLOWED = {
    RESEARCH: {PAPER, REPLAY, PAUSED, ELIMINATED},
    REPLAY: {PAPER, RESEARCH, PAUSED, ELIMINATED},
    PAPER: {CANDIDATE, PAUSED, ELIMINATED, RESEARCH},
    CANDIDATE: {PAPER, PAUSED, ELIMINATED},
    PAUSED: {PAPER, RESEARCH, ELIMINATED},
    ELIMINATED: {RESEARCH},
    HUMAN_APPROVED: {PAUSED, ELIMINATED, PAPER},  # still cannot be auto-granted
}


class LifecycleError(RuntimeError):
    pass


def _now() -> str:
    return datetime.now(TZ).isoformat()


def get_state(conn, strategy_id: str) -> str:
    row = conn.execute("SELECT lifecycle FROM paper_accounts WHERE strategy_id=?", (strategy_id,)).fetchone()
    return (row["lifecycle"] if row else PAPER) or PAPER


def transition(conn, strategy_id: str, to_state: str, *, actor: str, reason: str = "") -> str:
    if to_state not in ALL:
        raise LifecycleError(f"unknown lifecycle state {to_state}")
    if to_state == HUMAN_APPROVED and actor != "human":
        raise LifecycleError("human_approved 只能由人工操作设置，代码不得自动批准")
    current = get_state(conn, strategy_id)
    if to_state != current:
        allowed = AUTO_ALLOWED.get(current, set())
        if actor != "human" and to_state not in allowed:
            raise LifecycleError(f"自动流程不允许 {current} -> {to_state}")
        if actor != "human" and to_state == HUMAN_APPROVED:
            raise LifecycleError("human_approved 只能由人工操作设置")
    conn.execute(
        "UPDATE paper_accounts SET lifecycle=?, updated_at=? WHERE strategy_id=?",
        (to_state, _now(), strategy_id),
    )
    conn.execute(
        "INSERT INTO lifecycle_audit (strategy_id, from_state, to_state, actor, reason, at) VALUES (?,?,?,?,?,?)",
        (strategy_id, current, to_state, actor, reason, _now()),
    )
    return to_state
