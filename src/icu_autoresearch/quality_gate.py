from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def audit_verify(run_dir: Path) -> Dict[str, Any]:
    """
    质量门禁（最小可用版）：
    - reports/audit.json 必须是 JSON
    - numbers[*].source 指向的文件必须存在
    - numbers[*].key 若是 "primary.xxx"/"overall.xxx" 这种形式，尝试在 source json 中解析并校验存在

    注意：我们不做“值是否等于文件中的值”的强一致（因为有些值是派生的），
    但会强制 source/key 可定位，避免论文里出现无法追溯数字。
    """
    audit_path = run_dir / "reports" / "audit.json"
    if not audit_path.exists():
        return {"ok": False, "errors": ["missing reports/audit.json"], "warnings": []}

    errors: List[str] = []
    warnings: List[str] = []
    try:
        audit = _load_json(audit_path)
    except Exception as e:
        return {"ok": False, "errors": [f"audit.json not valid json: {e}"], "warnings": []}

    nums = audit.get("numbers", [])
    if not isinstance(nums, list):
        return {"ok": False, "errors": ["audit.numbers must be a list"], "warnings": []}

    for i, it in enumerate(nums):
        if not isinstance(it, dict):
            errors.append(f"numbers[{i}] not an object")
            continue
        src = it.get("source")
        key = it.get("key")
        if not src:
            errors.append(f"numbers[{i}] missing source")
            continue
        src_path = run_dir / str(src)
        if not src_path.exists():
            errors.append(f"numbers[{i}] source not found: {src}")
            continue

        # best-effort key existence check for json sources
        if key and str(src).endswith(".json"):
            try:
                obj = _load_json(src_path)
                k = str(key)
                cur = obj
                # allow dotted path: primary.xxx
                for part in k.split("."):
                    if isinstance(cur, dict) and part in cur:
                        cur = cur[part]
                    else:
                        raise KeyError(part)
            except KeyError:
                warnings.append(f"numbers[{i}] key not found in source json: {src} :: {key}")
            except Exception as e:
                warnings.append(f"numbers[{i}] cannot verify key in json: {src} :: {key} ({e})")

    return {"ok": len(errors) == 0, "errors": errors, "warnings": warnings}


def guidance_consistency_verify(run_dir: Path) -> Dict[str, Any]:
    """
    检查 stage guidance 覆盖是否进入 effective_config。
    - 如果 stages/<id>/guide.(yaml|json) 存在，则提取 root_key 下的 overrides keys
    - 如果 effective_config.json 存在，则要求 overrides keys 都出现在 effective_config 里
    - 若 guidance.used.json 存在，也检查 overrides keys 是否出现在 used section（best-effort）
    """
    stages_dir = run_dir / "stages"
    if not stages_dir.exists():
        return {"ok": True, "errors": [], "warnings": []}

    errors: List[str] = []
    warnings: List[str] = []

    import yaml
    import json

    for sd in sorted([p for p in stages_dir.iterdir() if p.is_dir()]):
        guide_obj: Dict[str, Any] = {}
        used_obj: Dict[str, Any] = {}
        eff_obj: Dict[str, Any] = {}

        try:
            p = sd / "guide.yaml"
            if p.exists():
                guide_obj = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            p = sd / "guide.yml"
            if not guide_obj and p.exists():
                guide_obj = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            p = sd / "guide.json"
            if not guide_obj and p.exists():
                guide_obj = json.loads(p.read_text(encoding="utf-8")) or {}
        except Exception:
            guide_obj = {}

        if not isinstance(guide_obj, dict) or not guide_obj:
            continue

        # guess root key as the single top-level key
        root_key = None
        if len(guide_obj.keys()) == 1:
            root_key = list(guide_obj.keys())[0]
        if not root_key or not isinstance(guide_obj.get(root_key), dict):
            warnings.append(f"{sd.name}: guide root_key not a mapping")
            continue

        overrides = dict(guide_obj.get(root_key) or {})
        override_keys = sorted(list(overrides.keys()))
        if not override_keys:
            continue

        # load effective
        try:
            p = sd / "effective_config.json"
            if p.exists():
                eff_obj = json.loads(p.read_text(encoding="utf-8")) or {}
        except Exception:
            eff_obj = {}

        if eff_obj:
            missing_eff = [k for k in override_keys if k not in eff_obj]
            if missing_eff:
                warnings.append(f"{sd.name}: overrides not in effective_config: {missing_eff}")
        else:
            warnings.append(f"{sd.name}: guide exists but effective_config.json missing")

        # load used (optional)
        try:
            p = sd / "guidance.used.json"
            if p.exists():
                used_obj = json.loads(p.read_text(encoding="utf-8")) or {}
        except Exception:
            used_obj = {}

        if used_obj and isinstance(used_obj, dict) and root_key in used_obj and isinstance(used_obj[root_key], dict):
            used_section = dict(used_obj[root_key] or {})
            missing_used = [k for k in override_keys if k not in used_section]
            if missing_used:
                warnings.append(f"{sd.name}: overrides not in guidance.used: {missing_used}")

    return {"ok": len(errors) == 0, "errors": errors, "warnings": warnings}


def quality_gate(run_dir: Path, strict: bool = False) -> Dict[str, Any]:
    """
    汇总质量门禁：
    - audit 证据链校验
    - guidance override/used/effective 一致性校验
    strict=true 时，把 warnings 升级为 errors。
    """
    a = audit_verify(run_dir)
    g = guidance_consistency_verify(run_dir)
    errors = list(a.get("errors", [])) + list(g.get("errors", []))
    warnings = list(a.get("warnings", [])) + list(g.get("warnings", []))
    if strict and warnings:
        errors.extend([f"[STRICT] {w}" for w in warnings])
        warnings = []
    return {"ok": len(errors) == 0, "errors": errors, "warnings": warnings}

