"""Store DayWeave memory under one directory per benchmark ID.

    memory/<benchmark_id>/
        global.md              # the durable cross-day doc (long-horizon memory)
        daily.md               # today's rolling plan/notes
        turn_notes.json        # ring buffer of the last N intraday notes
        _day_meta.json         # current session date for memory rotation
        archive/daily_<date>.md # past days' notes, archived on roll
        history/global.jsonl   # every global write, journaled (audit/training)
        history/daily.jsonl    # every daily write, journaled

Runs with the same benchmark_id share global memory across sessions.
Backtest checkpoints restore the four active files together. Daily and
global notes use atomic replacement with a separate best-effort journal.
The turn-note buffer keeps only the most recent intraday windows.
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import date, datetime
from pathlib import Path

from sortinostreet.harness.dayweave.memory.base import MemoryStore

log = logging.getLogger(__name__)


class FileMemoryStore(MemoryStore):
    def __init__(self, benchmark_id: str = "default", *, root: str | Path = "memory",
                 turn_notes_keep: int = 5) -> None:
        self._benchmark_id = benchmark_id
        self._dir = Path(root) / benchmark_id
        self._keep = max(1, int(turn_notes_keep))
        self._archive = self._dir / "archive"
        self._history = self._dir / "history"
        self._dir.mkdir(parents=True, exist_ok=True)
        self._pending_turn: str | None = None   # staged turn_note for the current window

    @property
    def turn_notes_keep(self) -> int:
        return self._keep

    # ── paths ────────────────────────────────────────────────────────────────
    @property
    def _global(self) -> Path:
        return self._dir / "global.md"

    @property
    def _daily(self) -> Path:
        return self._dir / "daily.md"

    @property
    def _turns(self) -> Path:
        return self._dir / "turn_notes.json"

    @property
    def _meta(self) -> Path:
        return self._dir / "_day_meta.json"

    # ── backtest checkpoints ──────────────────────────────────────────────────
    def _active_files(self) -> tuple[Path, ...]:
        return self._global, self._daily, self._turns, self._meta

    def snapshot(self, *, current_day: str | None = None) -> dict:
        """Capture only prompt inputs and the day marker. Keep missing files distinct
        from empty ones, including at the initial checkpoint before the first roll."""
        files = {}
        for path in self._active_files():
            try:
                files[path.name] = path.read_text()
            except FileNotFoundError:
                files[path.name] = None
        snapshot = {"version": 1, "benchmark_id": self._benchmark_id, "files": files}
        self.validate_snapshot(snapshot, current_day=current_day)
        return snapshot

    def validate_snapshot(self, snapshot: dict | None, *, current_day: str | None = None) -> None:
        """Validate the complete snapshot before replacing any active file."""
        if snapshot is None:
            raise ValueError("checkpoint has no DayWeave memory snapshot. Start a new run "
                             "or resume with --no-memory to continue without memory.")
        if (not isinstance(snapshot, dict) or type(snapshot.get("version")) is not int
                or snapshot["version"] != 1):
            raise ValueError("invalid DayWeave memory snapshot version")
        if snapshot.get("benchmark_id") != self._benchmark_id:
            raise ValueError("memory checkpoint requires the original --benchmark-id")
        files = snapshot.get("files")
        if (not isinstance(files, dict) or set(files) != {p.name for p in self._active_files()}
                or any(v is not None and not isinstance(v, str) for v in files.values())):
            raise ValueError("invalid or incomplete DayWeave memory files in checkpoint")
        meta = files[self._meta.name]
        turns = files[self._turns.name]
        try:
            day = json.loads(meta)["market_date"] if meta is not None else None
            if meta is not None and date.fromisoformat(day).isoformat() != day:
                raise ValueError
            notes = json.loads(turns) if turns is not None else []
        except (ValueError, TypeError, KeyError) as exc:
            raise ValueError("invalid day or turn notes in memory checkpoint") from exc
        if current_day is not None:
            if day != current_day:
                raise ValueError("memory checkpoint day disagrees with the harness")
            # roll_day creates both files, even if no notes have been written.
            if turns is None or files[self._daily.name] is None:
                raise ValueError("incomplete active day in memory checkpoint")
        if not isinstance(notes, list) or any(
                not isinstance(n, dict) or type(n.get("seq")) is not int
                or not isinstance(n.get("as_of"), (str, type(None)))
                or not isinstance(n.get("note"), (str, type(None))) for n in notes):
            raise ValueError("invalid turn notes in memory checkpoint")

    def restore(self, snapshot: dict | None, *, current_day: str | None = None) -> None:
        """Replayable after an interrupted restore. Leave the audit history and archive alone."""
        self.validate_snapshot(snapshot, current_day=current_day)
        self._pending_turn = None
        for path in self._active_files():
            text = snapshot["files"][path.name]
            if text is None:
                path.unlink(missing_ok=True)
            else:
                self._write_text(path, text)

    # ── low-level IO ─────────────────────────────────────────────────────────
    @staticmethod
    def _read_text(p: Path) -> str:
        try:
            return p.read_text() if p.exists() else ""
        except Exception:
            return ""

    @staticmethod
    def _write_text(p: Path, text: str) -> None:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + f".{os.getpid()}.tmp")
        try:
            tmp.write_text(text)
            os.replace(tmp, p)                       # atomic
        except OSError as e:
            # Propagate write failures so save_memory cannot report an unsaved layer as saved.
            tmp.unlink(missing_ok=True)
            log.error("memory write failed for %s: %s", p, e)
            raise

    def _read_turns(self) -> list[dict]:
        try:
            return json.loads(self._turns.read_text()) if self._turns.exists() else []
        except Exception:
            return []

    def _journal(self, layer: str, text: str, ctx: dict | None = None) -> None:
        """Append a versioned record to history/<layer>.jsonl on a best-effort basis.

        ctx supplies session_date, turn, and phase from the harness. These locate the
        write in the evaluated episode; ts separately records wall-clock time."""
        self._history.mkdir(parents=True, exist_ok=True)
        rec = {"ts": time.time(), "layer": layer}
        rec.update({k: v for k, v in (ctx or {}).items() if v is not None})
        rec["text"] = text                       # last, so a human tailing the file sees keys first
        line = json.dumps(rec, ensure_ascii=False)
        try:
            with open(self._history / f"{layer}.jsonl", "a") as f:
                f.write(line + "\n")
        except OSError as e:
            log.warning("memory history append failed for %s: %s", layer, e)

    # ── MemoryStore API ──────────────────────────────────────────────────────
    def read(self) -> dict:
        return {
            "turn_notes": self._read_turns(),
            "daily_note": self._read_text(self._daily),
            "global_doc": self._read_text(self._global),
        }

    def save(self, *, turn_note: str | None = None, daily_note: str | None = None,
             global_doc: str | None = None, ctx: dict | None = None) -> dict:
        wrote: list[str] = []
        # turn_note is STAGED, not written yet: the harness seals every intraday window with
        # commit_turn() (DayWeaveHarness._commit_turn), so the note lands as that window's slot —
        # and a window where nothing was staged still gets an explicit empty slot, so a skipped
        # window is shown rather than dropped.
        if turn_note is not None and str(turn_note).strip():
            self._pending_turn = str(turn_note).strip()
            wrote.append("turn")
        if daily_note is not None and str(daily_note).strip():
            self._write_text(self._daily, str(daily_note))
            self._journal("daily", str(daily_note), ctx)
            wrote.append("daily")
        if global_doc is not None and str(global_doc).strip():
            self._write_text(self._global, str(global_doc))
            self._journal("global", str(global_doc), ctx)
            wrote.append("global")
        cur = self.read()
        return {
            "wrote": wrote,
            "sizes": {
                # Include the staged turn note in the reported count; it is not committed
                # to the ring until the harness seals the window.
                "turn_notes": len(cur["turn_notes"]) + (1 if self._pending_turn else 0),
                "daily_chars": len(cur["daily_note"]),
                "global_chars": len(cur["global_doc"]),
            },
        }

    def commit_turn(self, *, seq: int, as_of: str | None = None) -> None:
        """Seal one intraday decision window into the turn-note ring: the staged note (or None for an
        empty window) with its sequence number + market time. Called once per intraday window by
        DayWeaveHarness._commit_turn, whether or not the agent wrote anything."""
        notes = self._read_turns()
        notes.append({"seq": seq, "as_of": as_of, "note": self._pending_turn})
        notes = notes[-self._keep:]
        self._write_text(self._turns, json.dumps(notes, ensure_ascii=False, indent=2))
        self._pending_turn = None

    def current_day(self) -> str | None:
        try:
            return json.loads(self._meta.read_text()).get("market_date") if self._meta.exists() else None
        except Exception:
            return None

    def roll_day(self, market_date: str) -> None:
        if self.current_day() == market_date:
            return                                   # already on this day — idempotent
        prev = self.current_day()
        daily = self._read_text(self._daily)
        if prev and daily.strip():                   # archive the day we're leaving
            self._archive.mkdir(parents=True, exist_ok=True)
            self._write_text(self._archive / f"daily_{prev}.md", daily)
        # clear daily + turn notes; global persists across days
        self._write_text(self._daily, "")
        self._write_text(self._turns, "[]")
        self._pending_turn = None
        self._write_text(self._meta, json.dumps({"market_date": market_date}, ensure_ascii=False))

    @staticmethod
    def _hhmm(as_of):
        """Extract HH:MM and the UTC offset from a market-local ISO string.

        Use the timestamp's own offset because this store does not resolve timezones."""
        if not as_of:
            return "?"
        try:
            stamp = datetime.fromisoformat(str(as_of).replace("Z", "+00:00").replace("z", "+00:00"))
            hhmm, offset = stamp.strftime("%H:%M"), stamp.utcoffset()
            if offset is None:
                return hhmm
            seconds = int(offset.total_seconds())
            if seconds == 0:
                return f"{hhmm} UTC"
            hours, remainder = divmod(abs(seconds), 3600)
            minutes, seconds_tail = divmod(remainder, 60)
            tail = f":{minutes:02d}" if minutes or seconds_tail else ""
            if seconds_tail:
                tail += f":{seconds_tail:02d}"
            return f"{hhmm} UTC{'+' if seconds > 0 else '-'}{hours}{tail}"
        except Exception:
            return "?"

    def render(self, phase: str = "intraday", now_seq: int | None = None) -> str:
        m = self.read()
        g, d, turns = m["global_doc"].strip(), m["daily_note"].strip(), m["turn_notes"]
        # Each layer is wrapped in an XML-style tag whose `note` attribute states HOW/WHEN to
        # write it, so the layer's own markdown (`#`/`##`) never collides with a framework heading.
        out = ["## Your memory", ""]
        out += self._layer(
            "global_experience",
            "durable cross-day · save_memory(global_doc=…), post-market only",
            g, "(empty — no durable cross-day experience recorded yet)")
        out += self._layer(
            "daily_plan",
            "today's plan/watchlist · save_memory(daily_note=…), pre-market, revisable intraday",
            d, "(empty — no plan written for today yet)")
        # Show turn notes intraday and postmarket so reflection can review the day.
        # Omit them premarket, after roll_day has cleared the ring.
        if phase in ("intraday", "postmarket"):
            out += self._layer(
                "recent_turn_notes",
                f"your last {self.turn_notes_keep} decision windows · save_memory(turn_note=…), intraday · "
                f"oldest first · cleared at each day roll",
                self._turn_body(turns, now_seq),
                "(none — no decision windows recorded yet today)")
        return "\n".join(out).rstrip()

    @staticmethod
    def _layer(tag: str, note: str, body: str, empty_placeholder: str) -> list[str]:
        inner = body if body else empty_placeholder
        return [f'<{tag} note="{note}">', inner, f"</{tag}>", ""]

    def _turn_body(self, turns, now_seq) -> str:
        lines = []
        for index, n in enumerate(turns):
            seq = n.get("seq")
            if now_seq is not None:
                # Compute relative ages from the chronological ring of completed windows,
                # including empty slots. Keep persisted seq values for audit; process-local
                # window indices may restart at zero.
                ago = len(turns) - index
                when = "last window" if ago == 1 else f"{ago} decisions ago"
            else:
                when = f"window {seq}" if seq is not None else "earlier"
            tag = f"[{when} · {self._hhmm(n.get('as_of'))}]"
            note = n.get("note")
            lines.append(f"- {tag} {note}" if note else f"- {tag} (no note left this window)")
        return "\n".join(lines)
