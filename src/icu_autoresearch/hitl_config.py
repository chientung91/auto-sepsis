from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

import yaml


def load_config_snapshot(run_dir: Path) -> Dict[str, Any]:
    p = run_dir / "config.snapshot.yaml"
    if not p.exists():
        return {}
    obj = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    return obj if isinstance(obj, dict) else {}


def save_config_snapshot(run_dir: Path, obj: Dict[str, Any]) -> None:
    p = run_dir / "config.snapshot.yaml"
    p.write_text(yaml.safe_dump(obj, sort_keys=False, allow_unicode=True), encoding="utf-8")


def get_hitl(run_dir: Path) -> Dict[str, Any]:
    obj = load_config_snapshot(run_dir)
    hitl = obj.get("hitl", {}) if isinstance(obj, dict) else {}
    if not isinstance(hitl, dict):
        hitl = {}
    hitl.setdefault("mode", "full-auto")
    hitl.setdefault("gate_stages", [])
    hitl.setdefault("stage_policies", {})
    if not isinstance(hitl.get("stage_policies"), dict):
        hitl["stage_policies"] = {}
    return hitl


def set_stage_policy(
    run_dir: Path,
    stage_id: str,
    require_pre: Optional[bool] = None,
    require_post: Optional[bool] = None,
    allow_guidance: Optional[bool] = None,
) -> Dict[str, Any]:
    """
    更新 config.snapshot.yaml 的 hitl.stage_policies[stage_id]。
    """
    obj = load_config_snapshot(run_dir)
    obj.setdefault("hitl", {})
    if not isinstance(obj.get("hitl"), dict):
        obj["hitl"] = {}
    hitl = obj["hitl"]
    hitl.setdefault("mode", "custom")
    hitl.setdefault("gate_stages", [])
    hitl.setdefault("stage_policies", {})
    if not isinstance(hitl.get("stage_policies"), dict):
        hitl["stage_policies"] = {}

    pol = dict(hitl["stage_policies"].get(stage_id) or {})
    if require_pre is not None:
        pol["require_approval_pre"] = bool(require_pre)
    if require_post is not None:
        pol["require_approval_post"] = bool(require_post)
    if allow_guidance is not None:
        pol["allow_guidance"] = bool(allow_guidance)

    hitl["stage_policies"][stage_id] = pol
    save_config_snapshot(run_dir, obj)
    return pol

