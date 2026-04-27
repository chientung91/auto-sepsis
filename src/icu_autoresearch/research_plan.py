from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml


@dataclass(frozen=True)
class ResearchPlan:
    """
    显式研究计划（最小可用版）：
    - stages: 要运行的 stage_id 列表（为空则使用默认 stages + should_run）
    - params: 可选的参数字典（后续逐步下沉到具体 stage）
    """

    stages: List[str]
    params: Dict[str, Any]


def load_plan(run_dir: Path) -> ResearchPlan:
    p = run_dir / "research_plan.yaml"
    if not p.exists():
        return ResearchPlan(stages=[], params={})
    obj = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    if not isinstance(obj, dict):
        return ResearchPlan(stages=[], params={})
    stages = obj.get("stages") or []
    if not isinstance(stages, list):
        stages = []
    stages = [str(s) for s in stages]
    params = obj.get("params") or {}
    if not isinstance(params, dict):
        params = {}
    return ResearchPlan(stages=stages, params=params)


def write_default_plan(run_dir: Path) -> None:
    """
    写一个默认计划模板，供用户/LLM/网页编辑。
    """
    p = run_dir / "research_plan.yaml"
    if p.exists():
        return
    obj = {
        "stages": [],
        "params": {},
    }
    p.write_text(yaml.safe_dump(obj, sort_keys=False, allow_unicode=True), encoding="utf-8")

