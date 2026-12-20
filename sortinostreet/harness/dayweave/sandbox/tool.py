"""Execute commands in the run's Docker container.

DayWeave starts the sandbox on the first run_bash call and stops it when
the run ends. Commands share /workspace for the lifetime of the container.
The run mode and sandbox settings determine network access.
"""
from __future__ import annotations

_MAX_OUT = 8000   # chars per stream returned to the model (truncate noisy output)


def run_bash(ctx, command: str) -> dict:
    """Run `command` in the sandbox container; return stdout/stderr/exit_code."""
    sandbox = getattr(ctx, "sandbox", None)
    if sandbox is None:
        return {"error": "sandbox not available in this run"}
    try:
        sandbox.ensure_started()
    except Exception as e:
        return {"error": f"sandbox failed to start: {e}"}

    timeout = getattr(sandbox, "exec_timeout", 120)
    r = sandbox.exec(command, timeout=timeout)
    out = _clip(r.stdout)
    err = _clip(r.stderr)
    result = {
        "exit_code": r.return_code,
        "stdout": out["text"],
        "stderr": err["text"],
    }
    if out["truncated"] or err["truncated"]:
        result["note"] = (f"output truncated to {_MAX_OUT} chars/stream; write large "
                          "results to a file in /workspace and read it back in chunks.")
    if r.return_code != 0 and not r.stderr and not r.stdout:
        result["note"] = "command produced no output and a non-zero exit (or timed out)."
    return result


def _clip(s: str | None) -> dict:
    s = s or ""
    if len(s) > _MAX_OUT:
        return {"text": s[:_MAX_OUT], "truncated": True}
    return {"text": s, "truncated": False}
