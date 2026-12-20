"""Network policy for the run_bash sandbox — mode mapping + tinyproxy allowlist.

  open      (paper):    default bridge — code may reach the internet (pip, web).
  isolated  (backtest): `--internal` network, which removes the container's default route: no
                        egress at all, so no time-travel via curl. An optional dual-homed egress
                        proxy with a tinyproxy allowlist can permit specific hosts; an empty
                        allowlist reaches nothing.

No host filesystem is mounted in either mode, so every market fact must come through the
as_of-gated tools and future bars stay unreachable.
"""
from __future__ import annotations


def network_mode_for(mode: str) -> str:
    """paper → 'open' (internet allowed), backtest → 'isolated' (no egress)."""
    return "isolated" if mode == "backtest" else "open"


# Path the conf points its Filter at — harness/dayweave/sandbox/manager.py::_configure_proxy
# hard-codes this same literal when it writes the file into the proxy container; the two
# MUST stay in sync (a mismatch + FilterDefaultDeny = silent total blackout, no error).
ALLOWLIST_PATH = "/etc/tinyproxy/allow.txt"


def tinyproxy_conf(allowlist: list[str] | None) -> str:
    """Render a tinyproxy config. Empty/None allowlist = allow all (paper); a non-empty one =
    a Filter permitting ONLY those hosts (backtest). LogFile + PidFile are required for daemon
    mode: without them tinyproxy can exit silently right after forking."""
    lines = [
        "Port 8888",
        "Listen 0.0.0.0",
        "Timeout 600",
        "MaxClients 50",
        "LogFile \"/var/log/tinyproxy.log\"",
        "PidFile \"/run/tinyproxy.pid\"",
    ]
    if allowlist:
        # FilterDefaultDeny: anything NOT matched by the allowlist is rejected.
        lines += [
            "FilterDefaultDeny Yes",
            f"Filter \"{ALLOWLIST_PATH}\"",
        ]
    return "\n".join(lines) + "\n"


def tinyproxy_allowlist(allowlist: list[str]) -> str:
    """One regex per allowed host (tinyproxy filter matches the host)."""
    import re
    return "\n".join(re.escape(h) for h in allowlist) + "\n"
