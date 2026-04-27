from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

from .config import dump_yaml
from .utils import now_run_id, sha256_paths, write_json
from .pipeline import Runner, StageContext, load_hitl_config, read_manifest
from .research_plan import write_default_plan
from .stages import default_stages


def init_run(topic: str, data_dir: Path, out_root: Path, config: Dict[str, Any]) -> Path:
    run_id = now_run_id()
    run_dir = out_root / run_id
    run_dir.mkdir(parents=True, exist_ok=False)

    # snapshot config with topic override
    cfg = dict(config)
    cfg.setdefault("research", {})
    if isinstance(cfg["research"], dict):
        cfg["research"]["topic"] = topic

    # ensure hitl section exists (may be set by CLI/Web before calling init_run)
    if "hitl" not in cfg or not isinstance(cfg.get("hitl"), dict):
        cfg["hitl"] = {"mode": "full-auto", "gate_stages": [], "stage_policies": {}}

    dump_yaml(cfg, run_dir / "config.snapshot.yaml")

    # data fingerprint
    data_files = sorted(data_dir.glob("*.xlsx"))
    manifest = {
        "run_id": run_id,
        "topic": topic,
        "data_dir": data_dir.as_posix(),
        "data_sha256": sha256_paths(data_files),
        "artifacts": {
            "reports_dir": (run_dir / "reports").as_posix(),
        },
    }
    write_json(manifest, run_dir / "manifest.json")
    (run_dir / "reports").mkdir(parents=True, exist_ok=True)
    return run_dir


def execute_minimal(run_dir: Path) -> None:
    """
    统一入口：运行 stage pipeline（可断点续跑）。
    说明：目前 stages 的选择仍然基于 topic 的启发式 should_run；
    后续会升级为由 StudySpec/ResearchPlan 显式选择 stages。
    """
    m = read_manifest(run_dir)
    topic = str(m.get("topic", ""))
    data_dir = Path(m.get("data_dir", "final_data"))
    hitl = load_hitl_config(run_dir)
    write_default_plan(run_dir)
    ctx = StageContext(run_dir=run_dir, data_dir=data_dir, topic=topic, hitl=hitl)
    Runner(default_stages()).run(ctx, resume=True)

