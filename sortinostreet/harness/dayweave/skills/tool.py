"""Skill tool core — load a playbook body on demand (progressive disclosure).

Only skill names+descriptions sit in context (injected into the system prompt); the agent calls
load_skill(name) to pull the full SKILL.md body before following it. Skills belong to the harness
that ships them (agent.skills, name -> Skill), mode-filtered at load time.
"""
from __future__ import annotations

def load_skill(agent, name: str) -> dict:
    """HARNESS-owned: `agent` is the reference harness, which holds its own skill pack."""
    skills = getattr(agent, "skills", None) or {}
    s = skills.get(name)
    if s is None:
        return {"error": f"unknown skill {name!r}; available: {list(skills)}"}
    return {"name": s.name, "description": s.description, "body": s.body}
