"""Read shared SKILL.md playbooks and their YAML frontmatter.

Each skills/ subdirectory contains a name, description, optional modes, and a
Markdown body. Harnesses choose which playbooks to load and whether to expose
their descriptions or full bodies. This reader does not fetch market data or
execute trades.

Absent or empty modes means all run modes. For example, modes: [paper] restricts
a playbook to paper runs, while modes: [paper, backtest] permits both."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

from sortinostreet.resources import resource_path

import yaml

log = logging.getLogger(__name__)


# The run modes a skill may declare. Empty/absent => every mode.
KNOWN_MODES = ("paper", "backtest")


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    modes: tuple[str, ...]          # which run modes load this skill; () => all
    body: str
    path: Path

    def applies_to(self, mode: str) -> bool:
        return not self.modes or mode in self.modes


def _parse_frontmatter(text: str) -> tuple[dict, str]:
    """Split a SKILL.md into (frontmatter dict, body). Frontmatter is the block
    between the leading `---` fences; absent fences => empty meta, whole text body."""
    text = text.lstrip()
    if not text.startswith("---"):
        return {}, text.strip()
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}, text.strip()
    meta = yaml.safe_load(parts[1]) or {}
    return (meta if isinstance(meta, dict) else {}), parts[2].strip()


def _norm_tags(v) -> tuple[str, ...]:
    """Accept a yaml list OR a comma/space separated string."""
    if not v:
        return ()
    if isinstance(v, str):
        return tuple(t.strip() for t in re.split(r"[,\s]+", v) if t.strip())
    if isinstance(v, (list, tuple)):
        return tuple(str(t).strip() for t in v if str(t).strip())
    return ()


def _resolve_modes(meta: dict, where: Path) -> tuple[str, ...]:
    """The skill's `modes`, or () for "every mode".

    An unknown mode name is a typo that would silently hide the skill everywhere, so warn instead
    of failing quietly."""
    modes = _norm_tags(meta.get("modes"))
    if not modes:
        return ()
    unknown = [m for m in modes if m not in KNOWN_MODES]
    if unknown:
        log.warning("%s: unknown mode(s) %s in `modes:` (known: %s) — the skill will not load "
                    "in those", where, unknown, list(KNOWN_MODES))
    return modes


def _resolve_dir(skills_dir: str | Path) -> Path | None:
    """Locate playbooks relative to the working directory or installed packages.

    Warn and return None if neither location exists."""
    p = Path(skills_dir)
    if p.exists():
        return p
    packaged = resource_path("skills")
    if p == Path("skills") and packaged.is_dir():
        return packaged
    log.warning("skills directory %s does not exist; skipping playbooks", p)
    return None


def load_skills(skills_dir: str | Path = "skills", mode: str = "paper") -> list[Skill]:
    """All skills under `skills_dir` that apply to `mode` (see the module docstring)."""
    root = _resolve_dir(skills_dir)
    if root is None:
        return []
    out: list[Skill] = []
    for md in sorted(root.glob("*/SKILL.md")):
        meta, body = _parse_frontmatter(md.read_text(encoding="utf-8"))
        skill = Skill(
            name=str(meta.get("name") or md.parent.name),
            description=str(meta.get("description", "")),
            modes=_resolve_modes(meta, md),
            body=body,
            path=md,
        )
        if not skill.applies_to(mode):
            continue
        out.append(skill)
    return out


def all_skill_names(skills_dir: str | Path = "skills") -> set[str]:
    """List skill names on disk without applying the run-mode filter.

    This distinguishes unknown names from valid skills unavailable in the current mode."""
    root = _resolve_dir(skills_dir)
    if root is None:
        return set()
    names: set[str] = set()
    for md in sorted(root.glob("*/SKILL.md")):
        meta, _ = _parse_frontmatter(md.read_text(encoding="utf-8"))
        names.add(str(meta.get("name") or md.parent.name))
    return names
