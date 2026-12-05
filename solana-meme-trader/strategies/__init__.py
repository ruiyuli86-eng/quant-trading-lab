"""Independent strategy runners. No forced multi-strategy voting.

Hard risk veto always wins. Resonance may only adjust confidence, never override a veto.
Strategy D is paper/simulate only.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

BASELINE = "baseline"
STRATEGY_A = "A"
STRATEGY_B = "B"
STRATEGY_C = "C"
STRATEGY_D = "D"
ALL_NAMES = (BASELINE, STRATEGY_A, STRATEGY_B, STRATEGY_C, STRATEGY_D)


@dataclass
class Signal:
    name: str
    action: str  # hold / buy / sell / none
    confidence: float
    reason: str
    paper_only: bool = False
    payload: dict = field(default_factory=dict)


class Strategy:
    name = "unnamed"
    paper_only = False

    def evaluate(self, context: dict) -> Signal:
        return Signal(name=self.name, action="hold", confidence=0.0, reason="stub", paper_only=self.paper_only)


class BaselineStrategy(Strategy):
    """Original TP/SL ladder, kept as the benchmark exit policy."""

    name = BASELINE

    def evaluate(self, context: dict) -> Signal:
        plan = context.get("exit_plan")
        if plan and getattr(plan, "sells", None):
            reasons = ",".join(s.reason for s in plan.sells)
            return Signal(name=self.name, action="sell", confidence=1.0, reason=f"baseline ladder: {reasons}")
        return Signal(name=self.name, action="hold", confidence=1.0, reason="baseline: no exit")


class StrategyA(Strategy):
    name = STRATEGY_A

    def evaluate(self, context: dict) -> Signal:
        return Signal(name=self.name, action="none", confidence=0.0, reason="strategy A stub, paper only")


class StrategyB(Strategy):
    name = STRATEGY_B

    def evaluate(self, context: dict) -> Signal:
        return Signal(name=self.name, action="none", confidence=0.0, reason="strategy B stub, paper only")


class StrategyC(Strategy):
    name = STRATEGY_C

    def evaluate(self, context: dict) -> Signal:
        return Signal(name=self.name, action="none", confidence=0.0, reason="strategy C stub, paper only")


class StrategyD(Strategy):
    name = STRATEGY_D
    paper_only = True

    def evaluate(self, context: dict) -> Signal:
        return Signal(
            name=self.name,
            action="none",
            confidence=0.0,
            reason="experimental strategy D, paper/simulate only",
            paper_only=True,
        )


REGISTRY: dict[str, Callable[[], Strategy]] = {
    BASELINE: BaselineStrategy,
    STRATEGY_A: StrategyA,
    STRATEGY_B: StrategyB,
    STRATEGY_C: StrategyC,
    STRATEGY_D: StrategyD,
}


def build_all() -> dict[str, Strategy]:
    return {name: cls() for name, cls in REGISTRY.items()}


def risk_veto(context: dict) -> tuple[bool, str]:
    """Hard risk veto: one 'no' blocks any buy signal, regardless of strategy votes."""
    if context.get("circuit_breaker"):
        return True, "daily_loss_limit"
    if context.get("exposure_ok") is False:
        return True, context.get("exposure_reason") or "exposure_blocked"
    if context.get("pause_new_buys"):
        return True, "pause_new_buys"
    if context.get("mode") not in ("PAPER", "LIVE"):
        return True, f"mode {context.get('mode')} does not allow new buys"
    if context.get("mode") == "LIVE" and not context.get("live_authorized"):
        return True, "LIVE not authorized"
    return False, "ok"


def collect_signals(context: dict, strategies: dict[str, Strategy] | None = None) -> dict:
    """Run each strategy independently. No majority vote is required or applied.

    Resonance (agreement) is reported only as a confidence hint.
    """
    strategies = strategies or build_all()
    veto, veto_reason = risk_veto(context)
    signals = [s.evaluate(context) for s in strategies.values()]
    buy_names = [s.name for s in signals if s.action == "buy" and not s.paper_only]
    resonance = len(buy_names)
    return {
        "veto": veto,
        "veto_reason": veto_reason,
        "signals": signals,
        "resonance_buy_count": resonance,
        "resonance_names": buy_names,
        "note": "resonance is informational; it cannot override a hard risk veto or force a trade",
    }
