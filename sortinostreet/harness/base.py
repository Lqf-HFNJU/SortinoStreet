"""Re-export the Harness interface from core.contracts.

The interface lives in core so benchmark code need not import implementations.
DayWeaveHarness provides a ReAct loop with memory, skills, a sandbox, and daily
phases. BaselineHarness provides a ReAct loop over the core tools. They register
as "DayWeave" and "baseline"; configuration defaults to "DayWeave"."""
from __future__ import annotations

from sortinostreet.core.contracts import AgentResult, Harness, HarnessBuildContext, HarnessManifest

__all__ = ["AgentResult", "Harness", "HarnessBuildContext", "HarnessManifest"]
