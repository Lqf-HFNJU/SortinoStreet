"""Baseline harness package.

Uses one system prompt, core tools, a ReAct loop, and retry with backoff. It has
no memory, skills, sandbox, daily phase structure, or reflection pass.
Importing agent registers the "baseline" harness."""
from __future__ import annotations

from sortinostreet.harness.baseline.agent import BaselineHarness

__all__ = ["BaselineHarness"]
