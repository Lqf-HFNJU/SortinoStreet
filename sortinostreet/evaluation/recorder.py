"""Write run provenance, scored windows, account evidence and the final run card."""
from __future__ import annotations

import copy
import json
import logging
import math
import os
import shutil
from collections import Counter
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

from sortinostreet.__about__ import APP_NAME, __version__
from sortinostreet.core.contracts import AgentResult
from sortinostreet.core.episode import periods_per_year as sessions_per_year
from sortinostreet.core.matching import validate_matching_resume
from sortinostreet.core.models import Observation
from sortinostreet.evaluation.equity import (
    ACCOUNTING_CONTRACT, paper_session_baseline, uses_session_close, validate_initial_equity,
    validate_terminal,
)
from sortinostreet.evaluation.paper_fills import parse_timestamp
from sortinostreet.evaluation.resume import (
    checkpoint_ledger, checkpoint_trace, paper_resume_records, replace_prefix,
    validate_backtest_resume, validate_cost_state, validate_paper_resume,
)
from sortinostreet.evaluation.trades import execution_ids, fills_from_trace
from sortinostreet.evaluation.trajectory import add_usage, completion_metadata, now_iso

log = logging.getLogger(f"{APP_NAME}.recorder")


def _endpoint_origin(endpoint: str | None) -> str:
    """Keep the connection origin in run records; paths and user info can carry credentials."""
    if not endpoint or endpoint == "(official)":
        return "(official)"
    try:
        parsed = urlsplit(endpoint if "://" in endpoint else "//" + endpoint)
        host = parsed.hostname
        if not host or (parsed.scheme and parsed.scheme not in {"http", "https"}):
            return "(custom)"
        if ":" in host:
            host = f"[{host}]"
        authority = f"{host}:{parsed.port}" if parsed.port is not None else host
        return f"{parsed.scheme}://{authority}" if parsed.scheme else authority
    except ValueError:
        return "(custom)"


def _local_iso(obs: Observation) -> str:
    """as_of in the market's own local clock — trace/snapshots read in market time, never UTC.
    Falls back to the raw (UTC) isoformat if market_tz is unusable."""
    try:
        return obs.as_of.astimezone(ZoneInfo(obs.market_tz)).isoformat()
    except Exception:
        return obs.as_of.isoformat()


def _episode_dump(episode) -> dict:
    """The world contract as JSON. Resolved values only — identity is by CONTENT (core/episode.py)."""
    import dataclasses
    d = dataclasses.asdict(episode)
    d["universe"] = list(episode.universe)
    d["fee_schedule"] = dict(episode.fee_schedule or {})
    return d


def _cost_model_name(config) -> str | None:
    """The resolved cost model used by evaluation.runtime, or None when disabled."""
    return config.cost.model if config.cost.enabled else None


def _cost_is_charged(config) -> bool:
    """Whether the selected cost model charges the scored equity.

    Paper uses the model for fee disclosure and previews; Alpaca supplies its charged balances.
    """
    return config.cost.enabled and config.mode == "backtest"


def _manifest_model(harness) -> str:
    """Read the model from the harness manifest, returning empty if unavailable."""
    if harness is None:
        return ""
    try:
        return harness.manifest().model or ""
    except Exception:
        return ""


def _manifest_dump(harness) -> dict:
    """Record the harness declaration; finalize() adds observed tool use.

    Store the prompt length here and its full text in the conversation record.
    """
    try:
        m = harness.manifest()
    except Exception:
        return {"name": type(harness).__name__, "error": "manifest() failed"}
    prompt = getattr(m, "prompt", "") or ""
    return {
        "name": m.name, "model": m.model,
        "endpoint_host": _endpoint_origin(m.endpoint_host),
        "prompt_chars": len(prompt),
        "features": list(m.features or ()),
        "params": dict(m.params or {}),
    }


class Recorder:
    def __init__(self, results_root: str | Path = "results") -> None:
        self._root = Path(results_root)
        self._dir: Path | None = None
        self._trace = None
        self._ledger = None
        self._meta: dict = {}
        self._paper_fill_journal = None
        self._reset_accounting()

    def _reset_accounting(self, initial: dict | None = None) -> None:
        self._equity: list[float] = [initial["net_equity"]] if initial is not None else []
        self._scored_windows = 0
        self._trade_count = 0
        self._filled_order_ids: set[str] = set()
        self._fill_activity_ids: set[str] = set()

    def _attach_paper_fill_journal(self, journal) -> None:
        self._paper_fill_journal = journal
        self._meta["execution_scope"] = journal.scope
        self._meta["execution_history_since"] = journal.since.isoformat()
        self._meta["recovered_trade_count"] = 0

    def bind_paper_fill_journal(self, journal) -> None:
        self._attach_paper_fill_journal(journal)
        self._write_card(metrics=None, status="running")

    def _sync_run_directory(self) -> None:
        directory = os.open(self._dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def _append_segment(self, record: dict) -> None:
        """Durably append provenance before replacing the current run card; errors propagate."""
        payload = (json.dumps(record, ensure_ascii=False, default=str, allow_nan=False) + "\n").encode("utf-8")
        path = self._dir / "run_segments.jsonl"
        pending = self._dir / "run_segments.jsonl.tmp"
        # Each segment can contain a full configuration and previous card. Publish
        # the complete append atomically so a kill cannot leave a partial last row.
        with pending.open("wb") as stream:
            if path.exists():
                with path.open("rb") as history:
                    shutil.copyfileobj(history, stream)
                    if history.tell():
                        history.seek(-1, os.SEEK_END)
                        if history.read(1) != b"\n":
                            stream.write(b"\n")
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, path)
        self._sync_run_directory()

    def _record_segment(self, event: str, *, resume_from_turn: int,
                        previous_card: dict | None = None) -> None:
        self._meta["segment_id"] = str(uuid4())
        snapshot = {**copy.deepcopy(self._meta), "status": "running",
                    "finished_at": None, "metrics": None}
        record = {
            "event": event, "ts": now_iso(),
            "run_id": self._meta["run_id"], "segment_id": self._meta["segment_id"],
            "resume_from_turn": resume_from_turn, "history_complete": True,
            "run_card": snapshot,
        }
        if previous_card is not None:
            # The start snapshot cannot contain a later stop reason or final metrics. Save the
            # latest card too, before resume replaces it with the new segment's running card.
            record["previous_run_card"] = copy.deepcopy(previous_card)
            record["previous_segment_id"] = previous_card["segment_id"]
        self._append_segment(record)

    def record_recovered_fills(self, fills: list[dict]) -> None:
        """Append historical executions without inventing a successful decision or equity row."""
        if not fills:
            return
        if self._paper_fill_journal is None:
            raise RuntimeError("execution recovery requires a durable paper journal")
        self._paper_fill_journal.reserve(fills, turn=None, kind="recovery")
        rows = [{"turn": None, **fill, "record_kind": "recovery"} for fill in fills]
        self._paper_fill_journal.append_rows("recovered_fills.jsonl", rows)
        self._paper_fill_journal.append_rows("audit_ledger.jsonl", rows)
        self._paper_fill_journal.commit(fills)
        self._meta["recovered_trade_count"] = self._meta.get("recovered_trade_count", 0) + len(fills)
        self._write_card(metrics=None, status="running")

    def start(self, config, profile, *, run_id: str | None = None,
              episode=None, harness=None, tools=None, paper_journal=None, paper_orders=None) -> str:
        if episode is not None and episode.mode != config.mode:
            raise ValueError("episode mode does not match the run config")
        run_id = run_id or datetime.now().strftime("%Y%m%d_%H%M%S")
        if paper_journal is not None and (config.mode != "paper" or run_id != paper_journal.run_id):
            raise ValueError("paper journal must belong to this paper run")
        self._dir = self._root / run_id
        if (self._dir / "run_card.json").exists() or (self._dir / "run_segments.jsonl").exists():
            raise ValueError("run ID already has recorded data; choose a new run ID or resume")
        (self._dir / "account_snapshots").mkdir(parents=True, exist_ok=True)
        self._trace = open(self._dir / "trace.jsonl", "w")
        self._ledger = open(self._dir / "audit_ledger.jsonl", "w")
        self._reset_accounting()
        self._paper_fill_journal = None
        config_json = config.model_dump_json()
        self._meta = {
            "run_id": run_id,
            "scoring": {"initial_equity": None},
            "accounting": copy.deepcopy(ACCOUNTING_CONTRACT),
            "app": {"name": APP_NAME, "version": __version__},
            "started_at": datetime.now().astimezone().isoformat(),
            "config": json.loads(config_json),
            "market": profile.name,
            "broker": profile.broker,
            "cost_model": _cost_model_name(config),
            "cost_enabled": config.cost.enabled,
            "cost_charged": _cost_is_charged(config),
            "harness": config.harness.name or "DayWeave",
            "llm": {"model": _manifest_model(harness),
                    "base_url": _endpoint_origin(os.environ.get("LLM_BASE_URL"))},
        }
        # Two-axis provenance: a leaderboard row is (episode, harness, model) -> metrics. The WHOLE
        # resolved spec is recorded, not a digest of it — two cards are the same world when their
        # specs match, and when they do not, the diff names the field.
        if episode is not None:
            self._meta["episode"] = _episode_dump(episode)
        if harness is not None:
            self._meta["harness_manifest"] = _manifest_dump(harness)
        if tools is not None:
            # The catalog AS ASSEMBLED, by supplier. evaluation/audit.py flags a tool that was used
            # without appearing here.
            from sortinostreet.tools.registry import catalog_summary
            self._meta["tool_catalog"] = catalog_summary(tools)
        self._observed = {"tools_used": {}, "invocations_scored": 0,
                          "invocations_unscored": 0, "llm_calls": 0}
        if config.mode == "paper":
            self._meta["observed"] = copy.deepcopy(self._observed)
        if paper_journal is not None:
            self._attach_paper_fill_journal(paper_journal)
        if config.mode == "backtest":
            self._meta["scoring"].update(execution_policy="simulated_orders", periods_per_year=sessions_per_year())
        if paper_orders is not None:
            if config.mode != "paper" or paper_orders.run_id != run_id:
                raise ValueError("paper order book must belong to this run")
            self._set_paper_order_scoring(paper_orders)
        # seed the run card so a crashed run still has provenance
        self._record_segment("start", resume_from_turn=0)
        self._write_card(metrics=None, status="running")
        return run_id

    def _set_paper_order_scoring(self, book):
        scoring = self._meta["scoring"]
        ownership = {"account_identity": book.account_identity, "execution_start": book.start.isoformat(),
                     "execution_deadline": book.deadline.isoformat()}
        if scoring.get("execution_policy") == "owned_paper_orders":
            if any(scoring.get(k) != v for k, v in ownership.items()):
                raise ValueError("paper account or execution interval differs from the original scoring contract")
        scoring.update(ownership, execution_policy="owned_paper_orders", periods_per_year=sessions_per_year())

    def record_paper_execution_cutoff(self, through: datetime) -> None:
        """Publish the interval of the verified execution snapshot with its financial result."""
        scoring = self._meta["scoring"]
        if (scoring.get("execution_policy") != "owned_paper_orders" or through.utcoffset() is None
                or not parse_timestamp(scoring["execution_start"], "start") <= through
                <= parse_timestamp(scoring["execution_deadline"], "deadline")):
            raise ValueError("invalid paper execution cutoff")
        terminal = self._meta.get("terminal")
        if terminal and through != parse_timestamp(terminal.get("executions_through"), "terminal cutoff"):
            raise ValueError("paper cutoff differs from settled terminal cutoff")
        scoring["executions_through"] = through.isoformat()

    def record_initial_equity(self, obs: Observation, declared_cash: float | None = None) -> None:
        """Persist the run's scoring baseline once, before any window is scored.

        Use declared starting_cash from the episode or recorded config. A paper process
        can inherit an account with existing P&L, so its live balance is not a new baseline.
        Record actual broker equity and its difference from the baseline alongside it.
        """
        if self._dir is None or "scoring" not in self._meta:
            raise RuntimeError("start the recorder before recording initial equity")
        if declared_cash is None:
            declared_cash = self._meta.get("config", {}).get("starting_cash")
        if declared_cash is None:
            raise ValueError("the run config must declare starting_cash to anchor the scored curve")
        net = float(declared_cash)
        if not math.isfinite(net) or net <= 0:
            raise ValueError("declared starting cash must be a positive, finite amount")
        cost = float(getattr(obs, "cum_cost", 0.0) or 0.0)
        broker_equity = float(obs.account.equity)
        initial = validate_initial_equity({
            "as_of": _local_iso(obs), "gross_equity": net + cost,
            "cum_cost": cost, "net_equity": net,
            "declared_starting_cash": net,
            "broker_equity_at_start": round(broker_equity, 4),
            "carried_pl": round(broker_equity - net, 4),
            **(paper_session_baseline(obs) if self._paper_fill_journal is not None else {}),
        })
        if self._meta["config"]["mode"] == "paper":
            initial["positions"] = [{"symbol": p.symbol, "qty": p.qty} for p in obs.positions]
        saved = self._meta["scoring"]["initial_equity"]
        if saved is not None:
            if saved != initial:
                raise ValueError("initial equity is immutable; a resume must preserve its original point")
            return
        if self._equity or self._scored_windows:
            raise ValueError("initial equity must be recorded before any scored window")
        self._meta["scoring"]["initial_equity"] = initial
        self._equity = [initial["net_equity"]]
        self._write_card(metrics=None, status="running")

    def record_terminal(self, terminal: dict) -> None:
        """Attach final accounting to the existing last window, never add a return sample."""
        terminal = validate_terminal(terminal, turn=self._scored_windows)
        if not self._equity or terminal["net_equity"] != self._equity[-1]:
            raise ValueError("terminal equity must match the last recorded window")
        saved = self._meta.get("terminal")
        if saved is not None and saved != terminal:
            raise ValueError("settled terminal accounting is immutable")
        self._meta["terminal"] = terminal

    def scoring_state(self) -> dict:
        """The immutable scoring contract carried by both the card and every checkpoint."""
        return copy.deepcopy(self._meta["scoring"])

    def validate_matching_resume(self, checkpoint_state: dict) -> None:
        """Programmatic runner entry point, before restoring any environment state."""
        validate_matching_resume(self._meta, checkpoint_state,
                                 expected_mode=self._meta["config"]["mode"])
        validate_cost_state(self._meta, checkpoint_state)

    validate_resume = staticmethod(validate_backtest_resume)
    validate_paper_resume = staticmethod(validate_paper_resume)

    def _restore_scored_row(self, row: dict) -> None:
        """Rebuild the same daily marks and execution counts used by record_window."""
        self._equity.append(row["net_equity"])
        fills = fills_from_trace([row])
        self._record_execution_ids(*execution_ids(fills, self._fill_activity_ids))

    @staticmethod
    def validate_paper_agent(card: dict, harness, episode) -> None:
        if harness is not None and _manifest_model(harness) != card.get("llm", {}).get("model"):
            raise ValueError("paper resume model differs from the recorded model")
        if episode is not None:
            current_episode = _episode_dump(episode)
            if current_episode.get("universe") != card.get("episode", {}).get("universe"):
                raise ValueError("paper tradable universe differs from the original run")

    def resume_paper(self, config, *, run_id: str, journal, episode=None, harness=None,
                     tools=None, paper_orders=None, saved=None) -> dict:
        """Continue the same live account. Only complete, recorded windows advance the turn.

        The caller holds the original paper journal lock and has reconciled its interrupted
        projections with recover_writes(). No simulated clock or broker state is restored.
        """
        directory = self._root / run_id
        if saved is None:
            saved = paper_resume_records(directory, self.validate_paper_resume(directory, config))
        card = saved.card
        if (card["run_id"] != run_id or journal.run_id != run_id or journal.scope != card["execution_scope"]
                or journal.since != datetime.fromisoformat(card["execution_history_since"])):
            raise ValueError("paper account, benchmark or journal start differs from the original run")
        rows, state = saved.rows, saved.state
        initial = state["initial_equity"]
        terminal = state["terminal"]
        self.validate_paper_agent(card, harness, episode)
        self._reset_accounting(initial)
        for row in rows:
            self._restore_scored_row(row)
        self._scored_windows = len(rows)
        self._dir = directory
        self._paper_fill_journal = journal
        self._meta = {k: v for k, v in card.items() if k not in (
            "status", "finished_at", "stopped_reason", "metrics", "metric_observations", "observed")}
        self._meta["scoring"] = copy.deepcopy(card["scoring"])
        self._meta["scoring"].pop("executions_through", None)
        if (self._meta["scoring"].get("execution_policy") != "owned_paper_orders"
                or paper_orders is None or paper_orders.run_id != run_id):
            raise ValueError("paper resume requires the recorded order book")
        self._set_paper_order_scoring(paper_orders)
        self._meta.update(resumed=True, recovered_trade_count=saved.recovered_count,
                          config=config.model_dump(mode="json"), harness=config.harness.name)
        if terminal is not None:
            self._meta["terminal"] = terminal
        if harness is not None:
            self._meta["harness_manifest"] = _manifest_dump(harness)
        if tools is not None:
            from sortinostreet.tools.registry import catalog_summary
            self._meta["tool_catalog"] = catalog_summary(tools)
        self._observed = saved.observed
        self._meta["observed"] = copy.deepcopy(self._observed)
        self._record_segment("resume", resume_from_turn=len(rows), previous_card=card)
        self._trace = self._open_paper_append(directory / "trace.jsonl")
        self._ledger = self._open_paper_append(directory / "audit_ledger.jsonl")
        self._write_card(metrics=None, status="running")
        return state

    @staticmethod
    def _open_paper_append(path: Path):
        # json.loads accepts a valid final object without a newline. Preserve that row
        # and insert its separator before any new record is written.
        with path.open("ab+") as stream:
            if stream.seek(0, os.SEEK_END):
                stream.seek(-1, os.SEEK_END)
                if stream.read(1) != b"\n":
                    stream.write(b"\n")
        return path.open("a", encoding="utf-8")

    def resume(self, config, profile, *, run_id: str, up_to_turn: int,
               episode=None, harness=None, tools=None, checkpoint_state: dict | None = None) -> str:
        """Reattach to a run's results dir for --resume: trace/ledger reopen in APPEND mode, equity
        curve + trade count rebuilt from rows with turn < up_to_turn. Rows at/after the resume point
        are dropped, or they double-count when those windows re-run."""
        if episode is not None and episode.mode != config.mode:
            raise ValueError("episode mode does not match the resume config")
        directory = self._root / run_id
        scoring = self.validate_resume(directory, checkpoint_state=checkpoint_state,
                                       up_to_turn=up_to_turn, expected_config=config)
        # A caller omitting an EpisodeSpec still resumes the recorded world. Do not erase its
        # matching identity while rebuilding the card after successful validation.
        recorded_card = json.loads((directory / "run_card.json").read_text())
        recorded_episode = recorded_card.get("episode")
        self._dir = directory
        (self._dir / "account_snapshots").mkdir(parents=True, exist_ok=True)
        self._reset_accounting(scoring["initial_equity"])
        self._paper_fill_journal = None
        self._scored_windows = up_to_turn
        trace_file = self._dir / "trace.jsonl"
        retained, prefix = checkpoint_trace(trace_file, up_to_turn)
        for row in retained:
            self._restore_scored_row(row)
        config_json = config.model_dump_json()
        self._meta = {
            "run_id": run_id,
            "scoring": scoring,
            "accounting": copy.deepcopy(ACCOUNTING_CONTRACT),
            "app": {"name": APP_NAME, "version": __version__},
            "started_at": recorded_card["started_at"],
            "config": json.loads(config_json),
            "market": profile.name,
            "broker": profile.broker,
            "cost_model": _cost_model_name(config),
            "cost_enabled": config.cost.enabled,
            "cost_charged": _cost_is_charged(config),
            "harness": config.harness.name or "DayWeave",
            "llm": {"model": _manifest_model(harness),
                    "base_url": _endpoint_origin(os.environ.get("LLM_BASE_URL"))},
            "resumed": True,
        }
        if checkpoint_state is not None and checkpoint_state.get("terminal") is not None:
            self._meta["terminal"] = copy.deepcopy(checkpoint_state["terminal"])
        # Rebuilt metadata retains the complete episode provenance.
        if episode is not None:
            self._meta["episode"] = _episode_dump(episode)
        elif recorded_episode is not None:
            self._meta["episode"] = recorded_episode
        if harness is not None:
            self._meta["harness_manifest"] = _manifest_dump(harness)
        if tools is not None:
            from sortinostreet.tools.registry import catalog_summary
            self._meta["tool_catalog"] = catalog_summary(tools)
        # Counters restart at the resume point (pre-crash usage lives in the trace). The note below
        # excepts invocations_scored: finalize() uses the retained scored-window count, rebuilt above
        # from pre-crash rows, so that one covers the WHOLE run.
        self._observed = {"tools_used": {}, "invocations_scored": 0,
                          "invocations_unscored": 0, "llm_calls": 0,
                          "note": "counts cover the resumed segment only"}
        self._record_segment("resume", resume_from_turn=up_to_turn, previous_card=recorded_card)
        # Preserve provenance before replacing any surviving scoring artifacts.
        ledger_file = self._dir / "audit_ledger.jsonl"
        ledger_prefix = checkpoint_ledger(ledger_file, retained)
        replace_prefix(trace_file, prefix)
        replace_prefix(ledger_file, ledger_prefix)
        for snapshot in (self._dir / "account_snapshots").glob("*.json"):
            if snapshot.stem.isdecimal() and int(snapshot.stem) >= up_to_turn:
                snapshot.unlink()
        self._trace = open(trace_file, "a")
        self._ledger = open(ledger_file, "a")
        self._write_card(metrics=None, status="running")
        return run_id

    @property
    def equity_curve(self) -> list:
        return list(self._equity)

    @property
    def trade_count(self) -> int:
        return self._trade_count

    def _record_execution_ids(self, order_ids: set[str], activity_ids: set[str]) -> None:
        self._filled_order_ids.update(order_ids)
        self._fill_activity_ids.update(activity_ids)
        self._trade_count = len(self._filled_order_ids)

    def record_window(self, turn: int, result: AgentResult,
                      info: dict, obs: Observation) -> None:
        if self._meta.get("scoring", {}).get("initial_equity") is None:
            raise ValueError("record initial equity before the first scored window")
        if type(turn) is not int or turn != self._scored_windows:
            raise ValueError("scored windows must be recorded once in consecutive turn order")
        net = info.get("net_equity")
        if (isinstance(net, bool) or not isinstance(net, (int, float))
                or not math.isfinite(net)):
            raise ValueError("each scored window must provide a finite net_equity")
        all_fills = info.get("fills", [])
        fills = [f for f in all_fills if not f.get("recovered_at")]
        order_ids, activity_ids = execution_ids(fills, self._fill_activity_ids)
        self.record_recovered_fills([f for f in all_fills if f.get("recovered_at")])
        if self._paper_fill_journal is not None:
            self._paper_fill_journal.reserve(fills, turn=turn, kind="window")
        self._record_execution_ids(order_ids, activity_ids)
        self._equity.append(net)
        self._scored_windows += 1
        usage = self._absorb_usage(result)
        line = {
            "turn": turn,
            "segment_id": self._meta["segment_id"],
            "as_of": _local_iso(obs),
            # The market-local SESSION this window belongs to. The scored curve is one point per
            # session (evaluation.equity.daily_curve groups on exactly this), so it must be
            # recorded rather than re-derived from as_of by every reader.
            "session_date": getattr(obs, "session_date", None) or _local_iso(obs)[:10],
            # Recorded so the offline audit (verify_run check 3) can prove independently that no
            # closed-mark equity leaked into the scored curve.
            "market_open": bool(getattr(obs, "market_open", True)),
            "gross_equity": info.get("gross_equity"),
            "net_equity": net,
            "window_cost": info.get("window_cost"),
            "cum_cost": info.get("cum_cost"),
            "rationale": result.rationale,
            "orders": [self._intent(o) for o in result.orders],
            "fills": fills,
            "rejects": info.get("rejects", []),
            "n_tool_calls": len(result.tool_calls),
            **completion_metadata(getattr(result, "raw", None)),
        }
        raw = getattr(result, "raw", None)
        invocation_id = raw.get("invocation_id") if isinstance(raw, dict) else None
        if isinstance(invocation_id, str) and invocation_id:
            line["invocation_id"] = invocation_id
        if self._paper_fill_journal is not None:
            line["usage"] = usage
            line.update(paper_session_baseline(obs))
        if "valuation_at" in info:
            line["valuation_at"] = info["valuation_at"]
        if info.get("fills_error"):
            line["fills_error"] = info["fills_error"]
        if "final_adjustment" in info:
            line["final_adjustment"] = copy.deepcopy(info["final_adjustment"])
        if "fee_events" in info:
            line["fee_events"] = copy.deepcopy(info["fee_events"])
        if "corporate_actions" in info:
            line["corporate_actions"] = copy.deepcopy(info["corporate_actions"])
        ledger_rows = [{"turn": turn, **fill} for fill in fills]
        if self._paper_fill_journal is not None:
            self._paper_fill_journal.append_rows("trace.jsonl", [line])
            self._paper_fill_journal.append_rows("audit_ledger.jsonl", ledger_rows)
            self._paper_fill_journal.commit(fills)
        else:
            self._trace.write(json.dumps(line, default=str) + "\n")
            self._trace.flush()
            for row in ledger_rows:
                self._ledger.write(json.dumps(row, default=str) + "\n")
            self._ledger.flush()
        snap = {"turn": turn, "as_of": _local_iso(obs),
                "cash": obs.account.cash, "equity": obs.account.equity,
                "positions": [{"symbol": p.symbol, "qty": p.qty} for p in obs.positions]}
        (self._dir / "account_snapshots" / f"{turn:05d}.json").write_text(
            json.dumps(snap, indent=2, default=str))
        if self._paper_fill_journal is not None:
            self._save_paper_observed()

    def _save_paper_observed(self) -> None:
        self._observed["invocations_scored"] = self._scored_windows
        self._meta["observed"] = copy.deepcopy(self._observed)
        self._write_card(metrics=None, status="running")

    def record_invocation(self, turn: int, result, obs, *, scored: bool = True) -> None:
        """An invocation that is NOT scored (pre-open plan / post-close review); its compute counts:
        extra LLM passes must show up on the same row as the metrics."""
        obsd = getattr(self, "_observed", None)
        if obsd is None:
            return
        obsd["invocations_unscored" if not scored else "invocations_scored"] += 1
        self._absorb_usage(result)
        if self._paper_fill_journal is not None:
            self._save_paper_observed()

    def _absorb_usage(self, result) -> dict:
        calls = getattr(result, "tool_calls", None) or []
        names = Counter(call["name"] for call in calls if isinstance(call, dict) and call.get("name"))
        metrics = getattr(result, "usage", None) or {}
        usage = {"tools_used": dict(names), "llm_calls": int(metrics.get("llm_calls", 0) or 0)}
        add_usage(self._observed, usage)
        return usage

    def flush_records(self, *, durable: bool = False) -> None:
        """Make committed records visible to readers, and durable before a checkpoint."""
        for stream in (self._trace, self._ledger):
            if stream is not None and not stream.closed:
                stream.flush()
                if durable:
                    os.fsync(stream.fileno())

    def cache_paper_session(self, broker, obs) -> None:
        from sortinostreet.evaluation.paper_exposure import cache_closed_session
        self.flush_records()
        cache_closed_session(self._dir, self._meta, broker, obs)

    def finalize(self, *, periods_per_year: float | None = None,
                 status: str = "completed", broker=None) -> dict:
        """Score the daily curve and close the card with the supplied terminal status.

        Completed and stopped runs both retain metrics for their recorded windows.
        """
        from sortinostreet.evaluation.run_scoring import score_run_directory

        self.flush_records()
        result = score_run_directory(self._dir, {**self._meta, "status": status},
                                     periods_per_year=periods_per_year, finalize=True,
                                     broker=broker)
        metrics = result.metrics
        self._trade_count = metrics["num_trades"]
        self._meta["metric_observations"] = {
            "periods_per_year": metrics["annualization_factor"],
            "daily_sampling": ("session_close_or_last_valuation_on_early_stop"
                               if uses_session_close(self._meta)
                               else "last_available_tradable_window_per_session"),
            "scope": "this_run",
            "valuations": result.valuations,
        }
        # Compare observed tool use with the harness's declared features.
        obsd = getattr(self, "_observed", None)
        if obsd is not None:
            obsd["invocations_scored"] = self._scored_windows
            self._meta["observed"] = dict(obsd)
            claimed = set((self._meta.get("harness_manifest") or {}).get("features") or [])
            used = set(obsd.get("tools_used") or {})
            implied = set()
            if "save_memory" in used:
                implied.add("memory")
            if "load_skill" in used:
                implied.add("skills")
            if "run_bash" in used:
                implied.add("sandbox")
            undeclared = sorted(implied - claimed)
            if undeclared:
                self._meta["observed"]["undeclared_features"] = undeclared
                log.warning("harness used %s but declared features=%s — the run card records the "
                            "discrepancy rather than publishing a mislabelled row",
                            undeclared, sorted(claimed))
        if self._trace:
            self._trace.close()
        if self._ledger:
            self._ledger.close()
        card = self._write_card(metrics=metrics, status=status)
        return card

    def mark_pending_paper_receipt(self, card: dict) -> None:
        """Close a crashed process's running card after receipt recovery fails under its lock."""
        if card["status"] == "running":
            self._dir = self._root / card["run_id"]
            self._meta = {**card, "stopped_reason": "paper order receipt verification pending"}
            self._write_card(metrics=card.get("metrics"), status="stopped")

    def mark_stopped(self, reason: str = "signal") -> None:
        """Close the output streams and record a stopped status and reason, without scoring."""
        for h in (self._trace, self._ledger):
            if h:
                try:
                    h.close()
                except Exception:
                    pass
        self._meta["stopped_reason"] = reason
        self._write_card(metrics=None, status="stopped")

    def _intent(self, o) -> dict:
        return {"symbol": o.symbol, "side": o.side.value, "qty": o.qty,
                "notional": o.notional, "order_type": o.order_type.value,
                "limit_price": o.limit_price,
                "position_intent": o.position_intent.value if o.position_intent else None}

    def _write_card(self, *, metrics: dict | None, status: str) -> dict:
        card = {**self._meta, "status": status,
                # Both terminal statuses carry an end timestamp.
                "finished_at": (datetime.now().astimezone().isoformat()
                                if status in ("completed", "stopped") else None),
                "metrics": metrics}
        # The baseline must survive a crash; replacing the card cannot leave a truncated JSON
        # file that loses the only pre-action account observation.
        target = self._dir / "run_card.json"
        pending = self._dir / "run_card.json.tmp"
        with pending.open("w") as stream:
            stream.write(json.dumps(card, indent=2, default=str, allow_nan=False))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, target)
        self._sync_run_directory()
        return card

    @property
    def run_dir(self) -> Path | None:
        return self._dir
