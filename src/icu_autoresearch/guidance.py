from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import yaml


def load_guidance(stage_dir: Path) -> Dict[str, Any]:
    """
    结构化 guidance（优先级）：
    1) guide.yaml / guide.yml
    2) guide.json
    3) guide.txt（作为 {"_text": "..."}）
    """
    y = None
    for name in ["guide.yaml", "guide.yml"]:
        p = stage_dir / name
        if p.exists():
            y = yaml.safe_load(p.read_text(encoding="utf-8"))
            return y if isinstance(y, dict) else {"_raw": y}

    pj = stage_dir / "guide.json"
    if pj.exists():
        obj = json.loads(pj.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else {"_raw": obj}

    pt = stage_dir / "guide.txt"
    if pt.exists():
        return {"_text": pt.read_text(encoding="utf-8")}

    return {}


def dump_guidance_yaml(obj: Dict[str, Any]) -> str:
    return yaml.safe_dump(obj, sort_keys=False, allow_unicode=True)

