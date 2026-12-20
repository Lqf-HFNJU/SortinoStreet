"""Trading environment interface for paper and simulated execution.

The injected clock, broker, and market-data provider determine the mode.
ObservationBuilder reads broker state at clock.now(); the environment advances
and measures the account, and the scorer derives metrics from the recorded curve.
step() returns (next_observation, done, info), without a per-step reward."""
from __future__ import annotations

from abc import ABC, abstractmethod

from sortinostreet.core.models import Observation, OrderIntent


class TradingEnvironment(ABC):
    def reconcile(self) -> dict:
        """Refresh broker state through the current decision time without advancing or scoring.

        Concrete environments retain newly observed events until their real window is recorded;
        building or delivering an Observation must not consume those accounting events.
        """
        return {}

    def clear_fill_feedback(self) -> None:
        """A successful invocation consumed the last snapshot's execution feedback."""

    @abstractmethod
    def reset(self) -> Observation:
        """Start an episode; return the first observation (PIT-safe)."""

    @abstractmethod
    def step(
        self, actions: list[OrderIntent]
    ) -> tuple[Observation, bool, dict]:
        """Advance the clock, settle the window, and return (next_observation, done, info).

        Order tools submit directly to the broker, so actions is ignored. Settlement
        collects fills and fees before measuring the account. done indicates the clock
        horizon or an account circuit-breaker; info contains equity, cost, fills,
        rejections, and window diagnostics."""
