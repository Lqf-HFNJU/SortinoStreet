"""Structural validation for simulator checkpoints.

Check the fields required by brokers.sim_broker before restoring state.
Checkpoints from incompatible matching engines are rejected; their recorded
results remain readable."""
from __future__ import annotations


def validate_sim_broker_state(state: dict) -> None:
    """Validate before changing any broker field. Reads only the supplied state."""
    if not isinstance(state, dict):
        raise ValueError("simulator broker state must be an object")
    # The fields SimBroker.restore() dereferences. A blob missing any of them is not
    # this engine's state, and finding that out mid-restore leaves a half-built ledger.
    for field in ("cash", "pos", "orders", "cost_ledger"):
        if field not in state:
            raise ValueError(f"simulator broker state is missing {field!r}; "
                             "it did not come from this matching engine")


def validate_sim_checkpoint(state: dict) -> None:
    """Validate both copies before a programmatic restore changes the clock or broker."""
    if not isinstance(state, dict):
        raise ValueError("checkpoint must be an object")
    validate_sim_broker_state(state.get("broker"))


def validate_matching_resume(card: dict, checkpoint_state: dict | None = None,
                             *, expected_mode: str | None = None) -> None:
    """Check run/episode/checkpoint mode agreement without changing any artifact.

    Paper has no simulator checkpoint to validate. An explicit target mode still prevents
    a backtest caller from treating a paper-labelled card as an exemption.
    """
    if not isinstance(card, dict):
        raise ValueError("run card must be an object")
    config, episode = card.get("config", {}), card.get("episode", {})
    if not isinstance(config, dict) or not isinstance(episode, dict):
        raise ValueError("run config and episode must be objects")
    declared = [obj["mode"] for obj in (config, episode) if "mode" in obj]
    if expected_mode is None:
        if not declared:
            raise ValueError("run card has no mode for resume validation")
        expected_mode = declared[0]
    if expected_mode not in ("paper", "backtest"):
        raise ValueError(f"unknown matching mode: {expected_mode!r}")
    if any(mode != expected_mode for mode in declared):
        raise ValueError("run config/episode mode does not match the requested resume mode")
    if expected_mode == "paper":
        return
    if checkpoint_state is not None:
        validate_sim_checkpoint(checkpoint_state)
