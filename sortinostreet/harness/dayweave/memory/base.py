"""Interface for harness-owned memory across windows and days.

The harness drives each layer's lifecycle:
- turn: the last N intraday notes in a ring buffer, cleared at the day boundary.
- daily: one plan/notes document, archived and cleared at the day boundary.
- global: one document of cross-day experience, retained across runs sharing
  the benchmark_id.

Memory contains agent-authored prose from its available context. The daily and
global layers use full-document replacement and journal each write. Size budgets
are advisory: save_memory reports them without truncating the stored text."""
from __future__ import annotations

from abc import ABC, abstractmethod


class MemoryStore(ABC):
    @abstractmethod
    def read(self) -> dict:
        """Current memory across all layers:
        `{turn_notes: [{seq, as_of, note}, ...], daily_note: str, global_doc: str}`."""

    @abstractmethod
    def save(self, *, turn_note: str | None = None, daily_note: str | None = None,
             global_doc: str | None = None) -> dict:
        """Write any subset of layers. `turn_note` is STAGED for the current decision window and only
        enters the ring buffer when commit_turn() seals that window (oldest dropped past N), so a
        save() followed by read() will NOT show it yet; `daily_note` / `global_doc` REPLACE the
        current doc. daily/global writes are journaled. Returns `{wrote: [...], sizes: {...}}` so the
        tool can tell the agent what landed."""

    @abstractmethod
    def roll_day(self, market_date: str) -> None:
        """Day boundary: archive the current daily note, then clear daily + turn
        notes (global is untouched). Idempotent if already on `market_date`."""

    @abstractmethod
    def commit_turn(self, *, seq: int, as_of: str | None = None) -> None:
        """Seal one intraday decision window into the turn-note ring: the staged turn_note (or an
        explicit empty slot) with its sequence number + market time. Called once per intraday
        window, so skipped windows still appear."""

    @property
    def turn_notes_keep(self) -> int:
        """Size of the turn-note ring, 0 if the store keeps none. Public because the PROMPT states
        it: an agent that cannot see the cap does not know that its earliest notes of the day have
        already been evicted."""
        return 0

    @abstractmethod
    def render(self, phase: str = "intraday", now_seq: int | None = None) -> str:
        """Render the layers into a markdown block for prompt injection. Every layer is shown even
        when empty (an explicit placeholder), so the agent always sees that the layer exists and can
        write it. `phase` selects which layers appear — turn notes intraday and POST-MARKET (the
        review is asked to read them), not pre-market, where the day roll has already cleared the
        ring. A non-None `now_seq` requests relative labels from the order of completed windows,
        rather than persisted run-local indices (which can reset on a paper restart)."""

    @abstractmethod
    def current_day(self) -> str | None:
        """The market date the store currently holds. `roll_day()` reads it to stay idempotent when
        the same day is announced twice, and to name the archive file for the day being left."""
