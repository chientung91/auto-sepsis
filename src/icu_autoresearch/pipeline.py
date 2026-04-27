from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import yaml
from .guidance import load_guidance


@dataclass(frozen=True)
class StageContext:
    run_dir: Path
    data_dir: Path
    topic: str
    hitl: Dict[str, Any]

    @property
    def stages_dir(self) -> Path:
        return self.run_dir / "stages"

    def stage_dir(self, stage_id: str) -> Path:
        return self.stages_dir / stage_id

    def guidance_path(self, stage_id: str) -> Path:
        return self.stage_dir(stage_id) / "guide.txt"

    def read_guidance(self, stage_id: str) -> str:
        p = self.guidance_path(stage_id)
        if not p.exists():
            return ""
        return p.read_text(encoding="utf-8")

    def read_guidance_obj(self, stage_id: str) -> Dict[str, Any]:
        return load_guidance(self.stage_dir(stage_id))


@dataclass(frozen=True)
class StageResult:
    ok: bool
    stage_id: str
    started_at: float
    finished_at: float
    artifacts: Dict[str, str]
    error: Optional[str] = None


class Stage:
    """
    每个 Stage 必须：
    - 有稳定的 stage_id（用于目录与断点续跑）
    - 在自己的 stage_dir 下产出结构化产物
    - 返回 StageResult（写入 manifest）
    """

    stage_id: str
    title: str

    def should_run(self, ctx: StageContext) -> bool:
        return True

    def run(self, ctx: StageContext) -> StageResult:  # pragma: no cover
        raise NotImplementedError


def _load_json(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(obj: Any, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def read_manifest(run_dir: Path) -> Dict[str, Any]:
    p = run_dir / "manifest.json"
    if not p.exists():
        return {}
    return _load_json(p)


def update_manifest(run_dir: Path, patch: Dict[str, Any]) -> None:
    m = read_manifest(run_dir)

    def deep_merge(dst: Dict[str, Any], src: Dict[str, Any]) -> Dict[str, Any]:
        for k, v in src.items():
            if isinstance(v, dict) and isinstance(dst.get(k), dict):
                dst[k] = deep_merge(dict(dst[k]), v)
            else:
                dst[k] = v
        return dst

    m = deep_merge(m, patch)
    _write_json(m, run_dir / "manifest.json")


class Runner:
    def __init__(self, stages: List[Stage]) -> None:
        self.stages = stages

    def _stage_policy(self, ctx: StageContext, stage_id: str) -> Dict[str, Any]:
        mode = str((ctx.hitl or {}).get("mode", "full-auto"))
        gate_stages = set((ctx.hitl or {}).get("gate_stages", []) or [])
        custom = (ctx.hitl or {}).get("stage_policies", {}) or {}
        if mode == "custom" and stage_id in custom:
            return dict(custom.get(stage_id) or {})

        if mode == "full-auto":
            return {}
        if mode == "gate-only":
            return {"require_approval_post": stage_id in gate_stages}
        if mode == "checkpoint":
            return {"require_approval_post": True}
        if mode == "step-by-step":
            return {"require_approval_pre": True, "require_approval_post": True}
        if mode == "co-pilot":
            # 轻量 co-pilot：在 gate_stages 停；并允许写 guidance（由 guide 命令写入 stage_dir/guide.txt）
            return {"require_approval_post": stage_id in gate_stages, "allow_guidance": True}
        return {}

    def _pause(self, ctx: StageContext, stage_id: str, when: str, message: str) -> None:
        pause = {
            "paused": True,
            "stage_id": stage_id,
            "when": when,  # pre/post
            "message": message,
        }
        _write_json(pause, ctx.run_dir / "PAUSE.json")
        update_manifest(ctx.run_dir, {"pipeline": {"paused": pause}})

    def _is_paused(self, ctx: StageContext) -> bool:
        return (ctx.run_dir / "PAUSE.json").exists()

    def _load_approvals(self, ctx: StageContext) -> Dict[str, Any]:
        p = ctx.run_dir / "approvals.json"
        if not p.exists():
            return {"approved": {}, "rejected": {}}
        return _load_json(p)

    def _is_approved(self, ctx: StageContext, stage_id: str, when: str) -> bool:
        a = self._load_approvals(ctx)
        return bool((a.get("approved", {}) or {}).get(f"{stage_id}:{when}", False))

    def run(self, ctx: StageContext, resume: bool = True) -> List[StageResult]:
        ctx.stages_dir.mkdir(parents=True, exist_ok=True)
        results: List[StageResult] = []

        update_manifest(
            ctx.run_dir,
            {
                "pipeline": {
                    "stages": [
                        {"stage_id": s.stage_id, "title": getattr(s, "title", s.stage_id)}
                        for s in self.stages
                    ]
                }
            },
        )

        # optional explicit stage allow-list via research_plan.yaml
        plan_path = ctx.run_dir / "research_plan.yaml"
        allow: Optional[set[str]] = None
        if plan_path.exists():
            try:
                pobj = yaml.safe_load(plan_path.read_text(encoding="utf-8")) or {}
                if isinstance(pobj, dict) and isinstance(pobj.get("stages"), list) and pobj["stages"]:
                    allow = set(str(x) for x in pobj["stages"])
                    update_manifest(ctx.run_dir, {"pipeline": {"plan_stages": sorted(list(allow))}})
            except Exception:
                allow = None

        for s in self.stages:
            if allow is not None and s.stage_id not in allow:
                continue
            if not s.should_run(ctx):
                continue

            if self._is_paused(ctx):
                break

            stage_dir = ctx.stage_dir(s.stage_id)
            stage_dir.mkdir(parents=True, exist_ok=True)
            done_flag = stage_dir / "_DONE.json"

            policy = self._stage_policy(ctx, s.stage_id)

            # pre-approval gate
            if policy.get("require_approval_pre") and not self._is_approved(ctx, s.stage_id, "pre"):
                self._pause(ctx, s.stage_id, "pre", "Stage requires pre-approval")
                break

            if resume and done_flag.exists():
                # load prior result
                prev = _load_json(done_flag)
                results.append(
                    StageResult(
                        ok=bool(prev.get("ok", True)),
                        stage_id=s.stage_id,
                        started_at=float(prev.get("started_at", 0.0)),
                        finished_at=float(prev.get("finished_at", 0.0)),
                        artifacts=dict(prev.get("artifacts", {})),
                        error=prev.get("error"),
                    )
                )
                continue

            started = time.time()
            try:
                r = s.run(ctx)
            except Exception as e:
                r = StageResult(
                    ok=False,
                    stage_id=s.stage_id,
                    started_at=started,
                    finished_at=time.time(),
                    artifacts={},
                    error=str(e),
                )

            # persist stage completion marker
            _write_json(
                {
                    "ok": r.ok,
                    "stage_id": r.stage_id,
                    "started_at": r.started_at,
                    "finished_at": r.finished_at,
                    "artifacts": r.artifacts,
                    "error": r.error,
                },
                done_flag,
            )

            # update manifest stage status
            update_manifest(
                ctx.run_dir,
                {
                    "pipeline": {
                        "stage_status": {
                            s.stage_id: {
                                "ok": r.ok,
                                "error": r.error,
                                "artifacts": r.artifacts,
                                "started_at": r.started_at,
                                "finished_at": r.finished_at,
                            }
                        }
                    }
                },
            )

            results.append(r)
            if not r.ok:
                break  # fail-fast, can be changed later

            # post-approval gate
            if policy.get("require_approval_post") and not self._is_approved(ctx, s.stage_id, "post"):
                self._pause(ctx, s.stage_id, "post", "Stage requires post-approval")
                break

        return results


def load_hitl_config(run_dir: Path) -> Dict[str, Any]:
    """
    从 config.snapshot.yaml 读取 hitl 配置（如果不存在则默认 full-auto）。
    """
    p = run_dir / "config.snapshot.yaml"
    if not p.exists():
        return {"mode": "full-auto", "gate_stages": [], "stage_policies": {}}
    obj = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    hitl = obj.get("hitl", {}) if isinstance(obj, dict) else {}
    if not isinstance(hitl, dict):
        hitl = {}
    hitl.setdefault("mode", "full-auto")
    hitl.setdefault("gate_stages", [])
    hitl.setdefault("stage_policies", {})
    return hitl


def approve(run_dir: Path, stage_id: str, when: str, message: str = "") -> None:
    p = run_dir / "approvals.json"
    if p.exists():
        obj = _load_json(p)
    else:
        obj = {"approved": {}, "rejected": {}}
    obj.setdefault("approved", {})
    obj["approved"][f"{stage_id}:{when}"] = True
    _write_json(obj, p)
    # clear pause if it matches
    pause = run_dir / "PAUSE.json"
    if pause.exists():
        try:
            po = _load_json(pause)
            if po.get("stage_id") == stage_id and po.get("when") == when:
                pause.unlink()
                update_manifest(run_dir, {"pipeline": {"paused": None}})
        except Exception:
            pass


def reject(run_dir: Path, stage_id: str, when: str, reason: str = "") -> None:
    p = run_dir / "approvals.json"
    if p.exists():
        obj = _load_json(p)
    else:
        obj = {"approved": {}, "rejected": {}}
    obj.setdefault("rejected", {})
    obj["rejected"][f"{stage_id}:{when}"] = {"reason": reason}
    _write_json(obj, p)
    # keep pause as-is

