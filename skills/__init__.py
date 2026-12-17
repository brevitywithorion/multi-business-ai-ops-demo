"""Reusable skills registry.

Each skill is a pair: a Claude SKILL.md prompt (claude-project/skills/<dir>/SKILL.md, for Claude Projects)
and a runnable Python module here (used by agent_pipeline.py and run_demo.py).

  run(ctx)          batch mode: produce the skill's full artifacts
  plan(signal, ctx) per-signal mode: return the tool calls the agent should execute
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent.parent
SKILL_MD_DIR = ROOT / "claude-project" / "skills"


@dataclass(frozen=True)
class Skill:
    name: str
    title: str
    description: str
    handles: tuple[str, ...]
    md_dir: str
    run: Callable[[dict], dict]
    plan: Callable[[dict, dict], list[dict]]

    @property
    def md_path(self) -> Path:
        return SKILL_MD_DIR / self.md_dir / "SKILL.md"


def registry() -> dict[str, Skill]:
    from . import crm_hygiene, ops_triage, weekly_ops_reporting
    return {m.SKILL.name: m.SKILL for m in (ops_triage, crm_hygiene, weekly_ops_reporting)}


def describe() -> list[dict]:
    """Registry metadata for reports, the dashboard and the review page."""
    return [{
        "name": s.name, "title": s.title, "description": s.description, "handles": list(s.handles),
        "skill_md": str(s.md_path.relative_to(ROOT)), "python_module": f"skills/{s.name}.py",
        "skill_md_exists": s.md_path.exists(),
    } for s in registry().values()]
