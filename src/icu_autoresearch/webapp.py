from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Optional

import yaml
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates

from .config import load_yaml
from .run import execute_minimal, init_run
from .pipeline import approve as approve_run, reject as reject_run
from .hitl_config import get_hitl, load_config_snapshot, save_config_snapshot, set_stage_policy
from .guidance_schema import schemas as guidance_schemas
from .spec import StudySpec, validate_study_spec


def create_app(project_root: Path) -> FastAPI:
    app = FastAPI(title="ICU AutoResearch (Local)")
    templates = Jinja2Templates(directory=str(project_root / "src" / "icu_autoresearch" / "web_templates"))

    artifacts_root = project_root / "artifacts"
    runs_root = artifacts_root / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)

    def _default_spec_text() -> str:
        p = project_root / "configs" / "study_spec.example.yaml"
        if p.exists():
            return p.read_text(encoding="utf-8")
        return yaml.safe_dump(
            {
                "project_name": "icu-local-study",
                "topic": "ICU 脓毒症早期风险分层",
                "data": {"data_dir": "final_data", "tables": []},
            },
            allow_unicode=True,
            sort_keys=False,
        )

    def _list_runs() -> list[dict[str, Any]]:
        out = []
        if runs_root.exists():
            for d in sorted(runs_root.iterdir(), key=lambda p: p.name, reverse=True):
                if not d.is_dir():
                    continue
                paper = d / "reports" / "paper_draft.md"
                audit = d / "reports" / "audit.json"
                out.append(
                    {
                        "run_id": d.name,
                        "path": d.as_posix(),
                        "has_paper": paper.exists(),
                        "has_audit": audit.exists(),
                    }
                )
        return out

    @app.get("/", response_class=HTMLResponse)
    async def home(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            "home.html",
            {
                "request": request,
                "spec_text": _default_spec_text(),
                "runs": _list_runs(),
                "result": None,
            },
        )

    @app.post("/validate", response_class=HTMLResponse)
    async def validate(
        request: Request,
        spec_text: str = Form(...),
        base_dir: str = Form("."),
    ) -> HTMLResponse:
        result: Dict[str, Any]
        try:
            obj = yaml.safe_load(spec_text)
            spec = StudySpec.model_validate(obj)
            result = validate_study_spec(spec, base_dir=(project_root / base_dir).resolve())
        except Exception as e:
            result = {"ok": False, "errors": [str(e)], "warnings": []}

        return templates.TemplateResponse(
            "home.html",
            {
                "request": request,
                "spec_text": spec_text,
                "runs": _list_runs(),
                "result": result,
            },
        )

    @app.post("/run/init")
    async def run_init(
        spec_text: str = Form(...),
        base_dir: str = Form("."),
        config_yaml: Optional[str] = Form(None),
        mode: str = Form("full-auto"),
        gate_stages: str = Form(""),
    ) -> RedirectResponse:
        """
        兼容两条路：
        - 推荐：直接用 spec_text 的 topic + data_dir，生成 run
        - 兼容旧版：如果 config_yaml 提供，则作为 init_run 的 config（沿用现有结构）
        """
        obj = yaml.safe_load(spec_text)
        spec = StudySpec.model_validate(obj)

        # 轻量：把 spec 映射进旧 config 结构，便于复用 init_run
        if config_yaml:
            cfg = yaml.safe_load(config_yaml)
        else:
            cfg = load_yaml(project_root / "configs" / "example.yaml")

        # apply HITL mode from web form
        if isinstance(cfg, dict):
            cfg.setdefault("hitl", {})
            if isinstance(cfg.get("hitl"), dict):
                cfg["hitl"]["mode"] = mode
                if gate_stages.strip():
                    cfg["hitl"]["gate_stages"] = [s.strip() for s in gate_stages.split(",") if s.strip()]

        data_dir = (project_root / (project_root / base_dir / spec.data.data_dir).resolve().relative_to(project_root)).resolve()
        run_dir = init_run(topic=spec.topic, data_dir=data_dir, out_root=runs_root, config=cfg)

        # 保存 spec 快照，便于追溯
        (run_dir / "study_spec.snapshot.yaml").write_text(spec_text, encoding="utf-8")
        return RedirectResponse(url=f"/runs/{run_dir.name}", status_code=303)

    @app.post("/run/execute/{run_id}")
    async def run_execute(run_id: str) -> RedirectResponse:
        run_dir = runs_root / run_id
        execute_minimal(run_dir)
        return RedirectResponse(url=f"/runs/{run_id}", status_code=303)

    @app.post("/run/approve/{run_id}")
    async def run_approve(run_id: str, stage_id: str = Form(...), when: str = Form("post")) -> RedirectResponse:
        run_dir = runs_root / run_id
        approve_run(run_dir, stage_id=stage_id, when=when)
        return RedirectResponse(url=f"/runs/{run_id}", status_code=303)

    @app.post("/run/reject/{run_id}")
    async def run_reject(
        run_id: str,
        stage_id: str = Form(...),
        when: str = Form("post"),
        reason: str = Form(""),
    ) -> RedirectResponse:
        run_dir = runs_root / run_id
        reject_run(run_dir, stage_id=stage_id, when=when, reason=reason)
        return RedirectResponse(url=f"/runs/{run_id}", status_code=303)

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    async def run_detail(request: Request, run_id: str) -> HTMLResponse:
        run_dir = runs_root / run_id
        paper_path = run_dir / "reports" / "paper_draft.md"
        audit_path = run_dir / "reports" / "audit.json"
        manifest_path = run_dir / "manifest.json"
        spec_path = run_dir / "study_spec.snapshot.yaml"

        paper = paper_path.read_text(encoding="utf-8") if paper_path.exists() else ""
        audit = audit_path.read_text(encoding="utf-8") if audit_path.exists() else ""
        manifest = manifest_path.read_text(encoding="utf-8") if manifest_path.exists() else ""
        spec = spec_path.read_text(encoding="utf-8") if spec_path.exists() else ""
        stage_status = {}
        stage_list = []
        paused = None
        hitl = {}
        try:
            mobj = json.loads(manifest) if manifest else {}
            stage_status = (mobj.get("pipeline", {}) or {}).get("stage_status", {}) or {}
            stage_list = (mobj.get("pipeline", {}) or {}).get("stages", []) or []
            paused = (mobj.get("pipeline", {}) or {}).get("paused")
        except Exception:
            stage_status = {}
            stage_list = []
            paused = None
        try:
            hitl = get_hitl(run_dir)
        except Exception:
            hitl = {}
        gschemas = guidance_schemas()

        stage_guidance: dict[str, dict[str, str]] = {}
        stage_guidance_summary: dict[str, dict[str, Any]] = {}
        for s in stage_list:
            sid = s.get("stage_id") if isinstance(s, dict) else None
            if not sid:
                continue
            d = run_dir / "stages" / str(sid)
            items: dict[str, str] = {}
            for name in ["guide.yaml", "guide.yml", "guide.json", "guide.txt", "guidance.used.json", "guidance.used.txt"]:
                p = d / name
                if p.exists():
                    try:
                        items[name] = p.read_text(encoding="utf-8")
                    except Exception:
                        items[name] = "<cannot read>"
            # include effective config if present
            p_eff = d / "effective_config.json"
            if p_eff.exists():
                try:
                    items["effective_config.json"] = p_eff.read_text(encoding="utf-8")
                except Exception:
                    items["effective_config.json"] = "<cannot read>"
            if items:
                stage_guidance[str(sid)] = items

            # build a compact summary ("diff"): which keys are being overridden
            schema = gschemas.get(str(sid))
            if schema:
                overrides: dict[str, Any] = {}
                src_obj: dict[str, Any] = {}
                used_obj: dict[str, Any] = {}
                eff_obj: dict[str, Any] = {}
                # prefer guide.yaml/guide.json as overrides source
                try:
                    if (d / "guide.yaml").exists():
                        src_obj = yaml.safe_load((d / "guide.yaml").read_text(encoding="utf-8")) or {}
                    elif (d / "guide.yml").exists():
                        src_obj = yaml.safe_load((d / "guide.yml").read_text(encoding="utf-8")) or {}
                    elif (d / "guide.json").exists():
                        src_obj = json.loads((d / "guide.json").read_text(encoding="utf-8")) or {}
                except Exception:
                    src_obj = {}
                try:
                    if (d / "guidance.used.json").exists():
                        used_obj = json.loads((d / "guidance.used.json").read_text(encoding="utf-8")) or {}
                except Exception:
                    used_obj = {}
                try:
                    if (d / "effective_config.json").exists():
                        eff_obj = json.loads((d / "effective_config.json").read_text(encoding="utf-8")) or {}
                except Exception:
                    eff_obj = {}

                if isinstance(src_obj, dict) and schema.root_key in src_obj and isinstance(src_obj[schema.root_key], dict):
                    overrides = dict(src_obj[schema.root_key])

                # what was actually used for this stage (root_key section)
                used_section: dict[str, Any] = {}
                if isinstance(used_obj, dict) and schema.root_key in used_obj and isinstance(used_obj[schema.root_key], dict):
                    used_section = dict(used_obj[schema.root_key])

                # mismatch detection
                override_keys = sorted(list(overrides.keys()))
                used_keys = sorted(list(used_section.keys()))
                missing_in_used = sorted([k for k in override_keys if k not in used_section])
                missing_in_effective = sorted([k for k in override_keys if k not in eff_obj])

                stage_guidance_summary[str(sid)] = {
                    "root_key": schema.root_key,
                    "overrides": overrides,
                    "override_keys": override_keys,
                    "used": used_section,
                    "used_keys": used_keys,
                    "effective_keys": sorted(list(eff_obj.keys())) if isinstance(eff_obj, dict) else [],
                    "missing_in_used": missing_in_used,
                    "missing_in_effective": missing_in_effective,
                }

        return templates.TemplateResponse(
            "run_detail.html",
            {
                "request": request,
                "run_id": run_id,
                "paper": paper,
                "audit": audit,
                "manifest": manifest,
                "spec": spec,
                "stage_status": stage_status,
                "stage_list": stage_list,
                "paused": paused,
                "hitl": hitl,
                "guidance_schemas": gschemas,
                "stage_guidance": stage_guidance,
                "stage_guidance_summary": stage_guidance_summary,
            },
        )

    @app.post("/run/policy/{run_id}")
    async def run_policy_update(
        run_id: str,
        stage_id: str = Form(...),
        require_pre: str = Form("0"),
        require_post: str = Form("0"),
        allow_guidance: str = Form("0"),
    ) -> RedirectResponse:
        run_dir = runs_root / run_id
        set_stage_policy(
            run_dir,
            stage_id=stage_id,
            require_pre=(require_pre == "1"),
            require_post=(require_post == "1"),
            allow_guidance=(allow_guidance == "1"),
        )
        return RedirectResponse(url=f"/runs/{run_id}", status_code=303)

    @app.post("/run/guide/{run_id}")
    async def run_guide(
        run_id: str,
        stage_id: str = Form(...),
        format: str = Form("text"),
        message: str = Form(...),
    ) -> RedirectResponse:
        run_dir = runs_root / run_id
        stage_dir = run_dir / "stages" / stage_id
        stage_dir.mkdir(parents=True, exist_ok=True)
        fmt = (format or "text").lower()
        if fmt in ["yaml", "yml"]:
            obj = yaml.safe_load(message) or {}
            if not isinstance(obj, dict):
                obj = {"_raw": obj}
            (stage_dir / "guide.yaml").write_text(yaml.safe_dump(obj, sort_keys=False, allow_unicode=True), encoding="utf-8")
        elif fmt == "json":
            obj = json.loads(message)
            if not isinstance(obj, dict):
                obj = {"_raw": obj}
            (stage_dir / "guide.json").write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
        else:
            (stage_dir / "guide.txt").write_text(message, encoding="utf-8")
        return RedirectResponse(url=f"/runs/{run_id}", status_code=303)

    @app.post("/run/guide_form/{run_id}")
    async def run_guide_form(
        run_id: str,
        stage_id: str = Form(...),
        # common optional numeric fields
        lactate_threshold: str = Form(""),
        map_threshold: str = Form(""),
        tf_grid: str = Form(""),
        tv_grid: str = Form(""),
        min_meet: str = Form(""),
    ) -> RedirectResponse:
        """
        将常用参数以表单方式写入 guide.yaml（减少用户手写 YAML）。
        约定：
        - 10_sepsis_misdx: sepsis_misdx.{lactate_threshold,map_threshold}
        - 20_bundle_timing_v1v2: bundle_timing.{tf_grid,tv_grid}（逗号分隔整数）
        - 30_bundle_target_trial_v3: bundle_v3.{tv_grid,min_meet}
        """
        run_dir = runs_root / run_id
        stage_dir = run_dir / "stages" / stage_id
        stage_dir.mkdir(parents=True, exist_ok=True)

        def parse_int_list(s: str) -> list[int]:
            out: list[int] = []
            for part in (s or "").split(","):
                part = part.strip()
                if not part:
                    continue
                try:
                    out.append(int(part))
                except Exception:
                    continue
            return out

        guide: dict[str, Any] = {}
        if stage_id == "10_sepsis_misdx":
            sd: dict[str, Any] = {}
            if lactate_threshold.strip():
                sd["lactate_threshold"] = float(lactate_threshold)
            if map_threshold.strip():
                sd["map_threshold"] = float(map_threshold)
            if sd:
                guide["sepsis_misdx"] = sd
        elif stage_id == "20_bundle_timing_v1v2":
            bt: dict[str, Any] = {}
            if tf_grid.strip():
                bt["tf_grid"] = parse_int_list(tf_grid)
            if tv_grid.strip():
                bt["tv_grid"] = parse_int_list(tv_grid)
            if bt:
                guide["bundle_timing"] = bt
        elif stage_id == "30_bundle_target_trial_v3":
            b3: dict[str, Any] = {}
            if tv_grid.strip():
                b3["tv_grid"] = parse_int_list(tv_grid)
            if min_meet.strip():
                b3["min_meet"] = int(float(min_meet))
            if b3:
                guide["bundle_v3"] = b3

        if not guide:
            # nothing to save
            return RedirectResponse(url=f"/runs/{run_id}", status_code=303)

        (stage_dir / "guide.yaml").write_text(
            yaml.safe_dump(guide, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
        return RedirectResponse(url=f"/runs/{run_id}", status_code=303)

    @app.post("/run/guide_dynamic/{run_id}")
    async def run_guide_dynamic(request: Request, run_id: str) -> RedirectResponse:
        """
        schema 驱动的表单提交：字段来自 guidance_schema.schemas()
        表单必须包含 stage_id，其余字段按 schema 解析并写入 guide.yaml。
        """
        form = await request.form()
        stage_id = str(form.get("stage_id", ""))
        gschemas = guidance_schemas()
        schema = gschemas.get(stage_id)
        if not schema:
            return RedirectResponse(url=f"/runs/{run_id}", status_code=303)

        def parse_bool(v: str) -> bool:
            return str(v).lower() in ["1", "true", "yes", "on"]

        def parse_int_list(v: str) -> list[int]:
            out: list[int] = []
            raw = (v or "").replace("\n", ",")
            for part in raw.split(","):
                part = part.strip()
                if not part:
                    continue
                try:
                    out.append(int(part))
                except Exception:
                    continue
            return out

        def parse_str_list(v: str) -> list[str]:
            raw = (v or "").replace("\n", ",")
            return [p.strip() for p in raw.split(",") if p.strip()]

        payload: dict[str, Any] = {}
        for f in schema.fields:
            raw_val = form.get(f.name, "")
            raw = str(raw_val or "").strip()
            if raw == "":
                continue
            if f.field_type == "str":
                payload[f.name] = raw
            elif f.field_type == "float":
                payload[f.name] = float(raw)
            elif f.field_type == "int":
                payload[f.name] = int(float(raw))
            elif f.field_type == "bool":
                # checkbox submits "on"; select may submit "1/0"
                payload[f.name] = parse_bool(raw)
            elif f.field_type == "int_list":
                payload[f.name] = parse_int_list(raw)
            elif f.field_type == "str_list":
                payload[f.name] = parse_str_list(raw)

        if not payload:
            return RedirectResponse(url=f"/runs/{run_id}", status_code=303)

        run_dir = runs_root / run_id
        stage_dir = run_dir / "stages" / stage_id
        stage_dir.mkdir(parents=True, exist_ok=True)
        guide = {schema.root_key: payload}
        (stage_dir / "guide.yaml").write_text(
            yaml.safe_dump(guide, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
        return RedirectResponse(url=f"/runs/{run_id}", status_code=303)

    @app.get("/raw/runs/{run_id}/paper", response_class=PlainTextResponse)
    async def raw_paper(run_id: str) -> PlainTextResponse:
        p = runs_root / run_id / "reports" / "paper_draft.md"
        return PlainTextResponse(p.read_text(encoding="utf-8") if p.exists() else "")

    @app.get("/raw/runs/{run_id}/audit", response_class=PlainTextResponse)
    async def raw_audit(run_id: str) -> PlainTextResponse:
        p = runs_root / run_id / "reports" / "audit.json"
        if not p.exists():
            return PlainTextResponse("")
        # pretty print
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
            return PlainTextResponse(json.dumps(obj, ensure_ascii=False, indent=2))
        except Exception:
            return PlainTextResponse(p.read_text(encoding="utf-8"))

    return app


def run_server(host: str = "127.0.0.1", port: int = 8000) -> None:
    import uvicorn

    project_root = Path(__file__).resolve().parents[2]
    app = create_app(project_root)
    uvicorn.run(app, host=host, port=port)

