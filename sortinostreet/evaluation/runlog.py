"""Run logging — a human-readable .log + an appendable conversation .jsonl.

Three artifacts per run, named by model + mode + run timestamp:

  logs/<app>_<model>_<mode>_<run_id>.log                     # human-readable detailed trace
  outputs/conversations/<app>_<model>_<mode>_<run_id>.jsonl  # one WINDOW record per decision
  outputs/llm_calls/<app>_<model>_<mode>_<run_id>.jsonl      # one line per LLM API call

The .log records each model interaction: the observation it received, every tool call
(name/args/output), and the final decision. The .jsonl schema lives in evaluation/trajectory.py. All
three are append-only, so a long run is trackable line by line.
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from sortinostreet.__about__ import APP_NAME

LOGGER_NAME = APP_NAME


def make_slug(app: str, model: str, mode: str, run_id: str) -> str:
    """Self-describing run slug, filesystem-safe (model may contain '/' or spaces)."""
    safe_model = re.sub(r"[^A-Za-z0-9._-]", "-", model or "model")
    return f"{app}_{safe_model}_{mode}_{run_id}"


def setup_file_logging(slug: str, logs_dir: str | Path = "logs",
                       level: int = logging.DEBUG) -> Path:
    """Attach a file handler to the project logger (LOGGER_NAME, not Python's root — hence
    propagate=False). File-only: a console handler would double up with the runner's per-window
    stdout progress (evaluation/runner.py::_log_window)."""
    Path(logs_dir).mkdir(parents=True, exist_ok=True)
    path = Path(logs_dir) / f"{slug}.log"
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(level)
    logger.propagate = False
    for h in list(logger.handlers):          # avoid duplicate handlers on re-setup
        if isinstance(h, logging.FileHandler):
            logger.removeHandler(h)
            h.close()
    fh = logging.FileHandler(path, encoding="utf-8")
    fh.setLevel(level)
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)-5s %(name)s: %(message)s"))
    logger.addHandler(fh)
    return path


class ConversationLog:
    """Append-only JSONL writer. Flushes per line, so a background run is tail-able in real time."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._f = open(self._path, "a", encoding="utf-8")

    def append(self, record: dict) -> None:
        self._f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        self._f.flush()

    def close(self) -> None:
        try:
            self._f.close()
        except Exception:
            pass

    @property
    def path(self) -> Path:
        return self._path


def open_conversation_log(slug: str, conv_dir: str | Path = "outputs/conversations") -> ConversationLog:
    return ConversationLog(Path(conv_dir) / f"{slug}.jsonl")


def open_llmcall_log(slug: str, calls_dir: str | Path = "outputs/llm_calls") -> ConversationLog:
    return ConversationLog(Path(calls_dir) / f"{slug}.jsonl")
