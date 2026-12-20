"""Durable paper decision boundaries. Broker balances always come from the live paper account."""
from __future__ import annotations

from datetime import datetime
import json
import logging
from pathlib import Path

from sortinostreet.__about__ import APP_NAME
from sortinostreet.evaluation.checkpoint import load_checkpoint, save_checkpoint
from sortinostreet.evaluation.equity import paper_session_baseline

log = logging.getLogger(f"{APP_NAME}.paper_progress")


def _instant(value: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError("paper progress requires an ISO timestamp")
    instant = datetime.fromisoformat(value)
    if instant.utcoffset() is None:
        raise ValueError("paper progress requires a timestamp with a UTC offset")
    return instant


class PaperProgress:
    """Reserve a live decision before its first tool call, under the paper account journal lock."""

    def __init__(self, directory: Path):
        self.path = directory / "paper_progress.json"
        self.run_id = directory.name
        self.start = None
        self.last = None
        self.harness_state = None
        self.pending = False
        if self.path.exists():
            data = load_checkpoint(self.path)
            if not isinstance(data, dict) or data.get("run_id") != self.run_id:
                raise ValueError("invalid paper progress file or run ID")
            self.start = _instant(data.get("start"))
            self.last = data.get("last")
            if self.last is not None:
                if not isinstance(self.last, dict) or self.last.get("mark") not in ("regular", "pre_open", "post_close"):
                    raise ValueError("invalid last paper decision mark")
                _instant(self.last.get("as_of"))
                if not isinstance(self.last.get("date"), str):
                    raise ValueError("missing paper decision session date")
            self.harness_state = data.get("harness")
            self.pending = data.get("pending")
            if (not {"harness", "last"} <= data.keys()
                    or (self.harness_state is not None and not isinstance(self.harness_state, dict))
                    or type(self.pending) is not bool or (self.pending and self.last is None)):
                raise ValueError("invalid saved paper decision state")

    def _save(self):
        save_checkpoint(self.path, {
            "run_id": self.run_id, "start": self.start.isoformat(), "last": self.last,
            "harness": self.harness_state, "pending": self.pending,
        })

    def start_run(self, clock):
        self.start = clock.run_start
        self._save()

    def restore(self, clock, harness, state, conversation_path, calls_path):
        # Replay logs only when startup or the last decision was interrupted.
        recover_window = self.start is None or self.pending
        self.start = clock.run_start
        if self.harness_state is not None:
            harness.restore(self.harness_state)
        if recover_window:
            latest = None
            for path in (calls_path, conversation_path):
                meta = self._last_logged_window(path)
                if meta and (latest is None or _instant(meta["as_of"]) >= _instant(latest["as_of"])):
                    latest = meta
            if latest:
                restore_window = getattr(harness, "restore_paper_window", None)
                if callable(restore_window):
                    restore_window(latest)
                kind = {"premarket": "pre_open", "postmarket": "post_close"}.get(latest.get("phase"), "regular")
                self._remember(latest["as_of"], latest.get("session_date"), kind)
            if state.get("last_as_of"):
                self._remember(state["last_as_of"], state.get("session_date"), "regular")
            self.harness_state = harness.state()
            self.pending = False
            self._save()
        # The first decision of a new session may have been interrupted before its
        # first scored row. Preserve the opening values the model actually saw.
        if self.last and "day_start_equity" in self.last:
            state.update(session_date=self.last["date"], day_start_equity=self.last["day_start_equity"],
                         day_start_realized=self.last.get("day_start_realized"))

    def _last_logged_window(self, path):
        if not path.is_file():
            return None
        latest = None
        with path.open("rb+") as stream:
            line = b""
            for number, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                    meta = row.get("meta_info", row) if isinstance(row, dict) else None
                    if not isinstance(meta, dict) or meta.get("run_id") != self.run_id or not meta.get("as_of"):
                        continue
                    stamp = _instant(meta["as_of"])
                except ValueError:
                    # Preserve even a torn UTF-8 model response for the run exporter.
                    # The pre-invocation reservation already covers in-flight orders.
                    log.warning("incomplete paper interaction at %s:%d", path, number)
                    continue
                if latest is None or stamp >= _instant(latest["as_of"]):
                    latest = meta
            if line and not line.endswith(b"\n"):
                stream.write(b"\n")
        return latest

    def _remember(self, as_of, day, mark):
        if self.last is None or _instant(as_of) > _instant(self.last["as_of"]):
            self.last = {"as_of": as_of, "date": day or as_of[:10], "mark": mark}

    def claim(self, clock, obs):
        """An interrupted order can already be at Alpaca. Never dispatch its slot again."""
        kind = obs.mark_kind
        if self.last is not None:
            earlier = _instant(self.last["as_of"])
            if obs.as_of <= earlier:
                return False
            if self.last["mark"] == kind and self.last["date"] == obs.session_date:
                if kind != "regular" or clock.same_regular_window(earlier, obs.as_of):
                    return False
        self.last = {"as_of": obs.as_of.isoformat(), "date": obs.session_date, "mark": kind,
                     **paper_session_baseline(obs)}
        self.pending = True
        self._save()
        return True

    def finished(self, harness):
        self.harness_state = harness.state()
        self.pending = False
        self._save()
