from __future__ import annotations

import argparse
from pathlib import Path

from .config import load_yaml
from .data_profile import profile_data_dir
from .run import execute_minimal, init_run
from .spec import StudySpec, validate_study_spec
import yaml
from .webapp import run_server
from .pipeline import approve as approve_run, read_manifest, reject as reject_run
from .hitl_config import get_hitl, set_stage_policy


def _cmd_data_profile(args: argparse.Namespace) -> int:
    data_dir = Path(args.data_dir).resolve()
    out_dir = Path(args.out).resolve()
    profile_data_dir(data_dir=data_dir, out_dir=out_dir, nrows=args.nrows)
    print(f"OK: wrote data profile to {out_dir}")
    return 0


def _cmd_run_init(args: argparse.Namespace) -> int:
    out_root = Path(args.out).resolve()
    data_dir = Path(args.data_dir).resolve()
    cfg_path = Path(args.config).resolve()
    cfg = load_yaml(cfg_path)
    cfg.setdefault("hitl", {})
    if isinstance(cfg.get("hitl"), dict):
        if args.mode:
            cfg["hitl"]["mode"] = args.mode
        if args.gate_stages:
            # comma-separated stage ids
            cfg["hitl"]["gate_stages"] = [s.strip() for s in args.gate_stages.split(",") if s.strip()]
    run_dir = init_run(topic=args.topic, data_dir=data_dir, out_root=out_root, config=cfg)
    print(run_dir.as_posix())
    return 0


def _cmd_run_execute(args: argparse.Namespace) -> int:
    run_dir = Path(args.run_dir).resolve()
    execute_minimal(run_dir)
    print(f"OK: wrote reports to {(run_dir / 'reports').as_posix()}")
    return 0


def _cmd_spec_validate(args: argparse.Namespace) -> int:
    spec_path = Path(args.spec).resolve()
    with spec_path.open("r", encoding="utf-8") as f:
        obj = yaml.safe_load(f)
    spec = StudySpec.model_validate(obj)
    base_dir = Path(args.base_dir).resolve()
    res = validate_study_spec(spec, base_dir=base_dir)
    if res["warnings"]:
        for w in res["warnings"]:
            print(f"WARN: {w}")
    if not res["ok"]:
        for e in res["errors"]:
            print(f"ERROR: {e}")
        return 2
    print("OK: spec is valid")
    return 0


def _cmd_run_status(args: argparse.Namespace) -> int:
    run_dir = Path(args.run_dir).resolve()
    m = read_manifest(run_dir)
    pause_path = run_dir / "PAUSE.json"
    if pause_path.exists():
        print("PAUSED:", pause_path.read_text(encoding="utf-8"))
    else:
        print("NOT PAUSED")
    ps = (m.get("pipeline", {}) or {}).get("stage_status", {}) or {}
    if ps:
        print("STAGE_STATUS:")
        for k, v in ps.items():
            print("-", k, "OK" if v.get("ok") else "FAIL", v.get("error") or "")
    return 0


def _cmd_run_approve(args: argparse.Namespace) -> int:
    run_dir = Path(args.run_dir).resolve()
    approve_run(run_dir, stage_id=args.stage_id, when=args.when, message=args.message or "")
    print("OK: approved")
    return 0


def _cmd_run_reject(args: argparse.Namespace) -> int:
    run_dir = Path(args.run_dir).resolve()
    reject_run(run_dir, stage_id=args.stage_id, when=args.when, reason=args.reason or "")
    print("OK: rejected")
    return 0


def _cmd_run_set_policy(args: argparse.Namespace) -> int:
    run_dir = Path(args.run_dir).resolve()
    pol = set_stage_policy(
        run_dir,
        stage_id=args.stage_id,
        require_pre=(None if args.pre is None else bool(args.pre)),
        require_post=(None if args.post is None else bool(args.post)),
        allow_guidance=(None if args.guidance is None else bool(args.guidance)),
    )
    print("OK: policy updated:", pol)
    return 0


def _cmd_run_show_policy(args: argparse.Namespace) -> int:
    run_dir = Path(args.run_dir).resolve()
    hitl = get_hitl(run_dir)
    print(yaml.safe_dump(hitl, sort_keys=False, allow_unicode=True))
    return 0


def _cmd_run_guide(args: argparse.Namespace) -> int:
    run_dir = Path(args.run_dir).resolve()
    stage_dir = run_dir / "stages" / args.stage_id
    stage_dir.mkdir(parents=True, exist_ok=True)
    fmt = (args.format or "text").lower()
    if fmt in ["yaml", "yml"]:
        # message is yaml
        obj = yaml.safe_load(args.message) or {}
        if not isinstance(obj, dict):
            raise SystemExit("YAML guidance must be a mapping at top-level.")
        p = stage_dir / "guide.yaml"
        p.write_text(yaml.safe_dump(obj, sort_keys=False, allow_unicode=True), encoding="utf-8")
        print("OK: wrote guidance to", p.as_posix())
    elif fmt == "json":
        import json

        obj = json.loads(args.message)
        if not isinstance(obj, dict):
            raise SystemExit("JSON guidance must be an object at top-level.")
        p = stage_dir / "guide.json"
        p.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
        print("OK: wrote guidance to", p.as_posix())
    else:
        p = stage_dir / "guide.txt"
        p.write_text(args.message, encoding="utf-8")
        print("OK: wrote guidance to", p.as_posix())
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="icu-research")
    sub = p.add_subparsers(dest="cmd", required=True)

    data = sub.add_parser("data", help="Local data tools")
    data_sub = data.add_subparsers(dest="data_cmd", required=True)
    prof = data_sub.add_parser("profile", help="Profile tables/columns from xlsx")
    prof.add_argument("--data-dir", required=True)
    prof.add_argument("--out", required=True)
    prof.add_argument("--nrows", type=int, default=200)
    prof.set_defaults(func=_cmd_data_profile)

    run = sub.add_parser("run", help="Research runs")
    run_sub = run.add_subparsers(dest="run_cmd", required=True)

    rinit = run_sub.add_parser("init", help="Initialize a new run directory")
    rinit.add_argument("--topic", required=True)
    rinit.add_argument("--data-dir", required=True)
    rinit.add_argument("--out", required=True)
    rinit.add_argument("--config", default="configs/example.yaml")
    rinit.add_argument("--mode", default=None, help="HITL mode: full-auto|gate-only|checkpoint|step-by-step|co-pilot|custom")
    rinit.add_argument("--gate-stages", default=None, help="Comma-separated stage ids for gate-only/co-pilot")
    rinit.set_defaults(func=_cmd_run_init)

    rex = run_sub.add_parser("execute", help="Execute minimal pipeline for a run")
    rex.add_argument("--run-dir", required=True)
    rex.set_defaults(func=_cmd_run_execute)

    rstatus = run_sub.add_parser("status", help="Show run pause/stage status")
    rstatus.add_argument("--run-dir", required=True)
    rstatus.set_defaults(func=_cmd_run_status)

    rapprove = run_sub.add_parser("approve", help="Approve a paused stage")
    rapprove.add_argument("--run-dir", required=True)
    rapprove.add_argument("--stage-id", required=True)
    rapprove.add_argument("--when", choices=["pre", "post"], default="post")
    rapprove.add_argument("--message", default="")
    rapprove.set_defaults(func=_cmd_run_approve)

    rreject = run_sub.add_parser("reject", help="Reject a paused stage")
    rreject.add_argument("--run-dir", required=True)
    rreject.add_argument("--stage-id", required=True)
    rreject.add_argument("--when", choices=["pre", "post"], default="post")
    rreject.add_argument("--reason", default="")
    rreject.set_defaults(func=_cmd_run_reject)

    rpolicy = run_sub.add_parser("set-policy", help="Set per-stage HITL policy (custom mode)")
    rpolicy.add_argument("--run-dir", required=True)
    rpolicy.add_argument("--stage-id", required=True)
    rpolicy.add_argument("--pre", type=int, choices=[0, 1], default=None, help="Require pre-approval (1/0)")
    rpolicy.add_argument("--post", type=int, choices=[0, 1], default=None, help="Require post-approval (1/0)")
    rpolicy.add_argument("--guidance", type=int, choices=[0, 1], default=None, help="Allow guidance injection (1/0)")
    rpolicy.set_defaults(func=_cmd_run_set_policy)

    rshow = run_sub.add_parser("show-policy", help="Show HITL policy for a run")
    rshow.add_argument("--run-dir", required=True)
    rshow.set_defaults(func=_cmd_run_show_policy)

    rguide = run_sub.add_parser("guide", help="Inject guidance text for a stage")
    rguide.add_argument("--run-dir", required=True)
    rguide.add_argument("--stage-id", required=True)
    rguide.add_argument("--format", default="text", help="text|yaml|json")
    rguide.add_argument("--message", required=True)
    rguide.set_defaults(func=_cmd_run_guide)

    spec = sub.add_parser("spec", help="Study spec (DSL) tools")
    spec_sub = spec.add_subparsers(dest="spec_cmd", required=True)
    sval = spec_sub.add_parser("validate", help="Validate a study_spec yaml against local data")
    sval.add_argument("--spec", required=True, help="Path to study_spec.yaml")
    sval.add_argument("--base-dir", default=".", help="Project root for resolving data_dir")
    sval.set_defaults(func=_cmd_spec_validate)

    web = sub.add_parser("web", help="Local web UI")
    web.add_argument("--host", default="127.0.0.1")
    web.add_argument("--port", type=int, default=8000)
    web.set_defaults(func=lambda a: (run_server(host=a.host, port=a.port) or 0))

    return p


def main() -> None:
    p = build_parser()
    args = p.parse_args()
    raise SystemExit(args.func(args))

