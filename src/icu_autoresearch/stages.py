from __future__ import annotations

import time
from pathlib import Path
from typing import Dict, List

from .data_profile import profile_data_dir
from .pipeline import Stage, StageContext, StageResult
from .quality_gate import quality_gate
from .sepsis_bundle_timing import run_bundle_timing_study
from .sepsis_bundle_v3_target_trial import run_target_trial_v3
from .sepsis_misdx import MisDxConfig, run_sepsis_misdx_study
from .sepsis_bundle_timing import BundleTimingConfig
from .sepsis_bundle_v3_target_trial import TargetTrialConfig


class StageBootstrapReport(Stage):
    stage_id = "00_bootstrap_report"
    title = "Bootstrap report + audit"

    def run(self, ctx: StageContext) -> StageResult:
        started = time.time()
        reports = ctx.run_dir / "reports"
        reports.mkdir(parents=True, exist_ok=True)

        paper_path = reports / "paper_draft.md"
        if not paper_path.exists():
            paper_path.write_text(
                """## 标题
基于本地 ICU 结构化数据的自动化研究框架：从研究意图到可审计实验与论文草稿

## 摘要
（自动生成占位：后续将由 cohort/特征/基线结果填充；所有数字必须可追溯到产物文件）
""",
                encoding="utf-8",
            )

        audit_path = reports / "audit.json"
        if not audit_path.exists():
            audit_path.write_text(
                """{
  "policy": "no_fabrication",
  "numbers": [],
  "notes": ["自动生成占位：后续会把结果写入 numbers，并绑定到具体产物文件与 key。"]
}
""",
                encoding="utf-8",
            )

        return StageResult(
            ok=True,
            stage_id=self.stage_id,
            started_at=started,
            finished_at=time.time(),
            artifacts={
                "paper_draft": "reports/paper_draft.md",
                "audit": "reports/audit.json",
            },
        )


class StageDataProfile(Stage):
    stage_id = "01_data_profile"
    title = "Data profile (tables/columns/missing)"

    def run(self, ctx: StageContext) -> StageResult:
        started = time.time()
        out_dir = ctx.stage_dir(self.stage_id) / "artifacts"
        profile_data_dir(ctx.data_dir, out_dir=out_dir, nrows=500)
        return StageResult(
            ok=True,
            stage_id=self.stage_id,
            started_at=started,
            finished_at=time.time(),
            artifacts={
                "manifest": f"stages/{self.stage_id}/artifacts/manifest.json",
                "tables_profile": f"stages/{self.stage_id}/artifacts/tables.profile.json",
            },
        )


class StageSepsisMisDx(Stage):
    stage_id = "10_sepsis_misdx"
    title = "Sepsis missed/wrong diagnosis"

    def should_run(self, ctx: StageContext) -> bool:
        t = ctx.topic.lower()
        return ("脓毒" in ctx.topic) or ("sepsis" in t) or ("漏诊" in ctx.topic) or ("误诊" in ctx.topic)

    def run(self, ctx: StageContext) -> StageResult:
        started = time.time()
        g_text = ctx.read_guidance(self.stage_id)
        g_obj = ctx.read_guidance_obj(self.stage_id)
        if g_text:
            (ctx.stage_dir(self.stage_id) / "guidance.used.txt").write_text(g_text, encoding="utf-8")
        if g_obj:
            (ctx.stage_dir(self.stage_id) / "guidance.used.json").write_text(
                __import__("json").dumps(g_obj, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        # effective config snapshot (defaults + overrides)
        eff = MisDxConfig.from_guidance(g_obj or {}).to_dict()
        (ctx.stage_dir(self.stage_id) / "effective_config.json").write_text(
            __import__("json").dumps(eff, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        run_sepsis_misdx_study(run_dir=ctx.run_dir, data_dir=ctx.data_dir, guidance=g_obj)
        return StageResult(
            ok=True,
            stage_id=self.stage_id,
            started_at=started,
            finished_at=time.time(),
            artifacts={
                "rates": "results/sepsis_misdx/rates.json",
                "dataset": "results/sepsis_misdx/dataset.csv",
                "model_metrics": "results/sepsis_misdx/model_metrics.json",
                "effective_config": f"stages/{self.stage_id}/effective_config.json",
                **({"guidance_used": f"stages/{self.stage_id}/guidance.used.txt"} if g_text else {}),
                **({"guidance_used_obj": f"stages/{self.stage_id}/guidance.used.json"} if g_obj else {}),
            },
        )


class StageBundleTiming(Stage):
    stage_id = "20_bundle_timing_v1v2"
    title = "Sepsis bundle timing (v1/v2 IPTW)"

    def should_run(self, ctx: StageContext) -> bool:
        t = ctx.topic.lower()
        return ("bundle" in t) or ("补液" in ctx.topic) or ("升压" in ctx.topic) or ("血管活性" in ctx.topic)

    def run(self, ctx: StageContext) -> StageResult:
        started = time.time()
        g_text = ctx.read_guidance(self.stage_id)
        g_obj = ctx.read_guidance_obj(self.stage_id)
        if g_text:
            (ctx.stage_dir(self.stage_id) / "guidance.used.txt").write_text(g_text, encoding="utf-8")
        if g_obj:
            (ctx.stage_dir(self.stage_id) / "guidance.used.json").write_text(
                __import__("json").dumps(g_obj, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        eff = BundleTimingConfig.from_guidance(g_obj or {}).to_dict()
        (ctx.stage_dir(self.stage_id) / "effective_config.json").write_text(
            __import__("json").dumps(eff, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        run_bundle_timing_study(run_dir=ctx.run_dir, data_dir=ctx.data_dir, guidance=g_obj)
        return StageResult(
            ok=True,
            stage_id=self.stage_id,
            started_at=started,
            finished_at=time.time(),
            artifacts={
                "bundle_dataset": "results/bundle_timing/bundle_dataset.csv",
                "strategy_v1": "results/bundle_timing/strategy_compare.json",
                "strategy_v2_iptw": "results/bundle_timing/strategy_compare_v2_iptw.json",
                "effective_config": f"stages/{self.stage_id}/effective_config.json",
                **({"guidance_used": f"stages/{self.stage_id}/guidance.used.txt"} if g_text else {}),
                **({"guidance_used_obj": f"stages/{self.stage_id}/guidance.used.json"} if g_obj else {}),
            },
        )


class StageBundleTargetTrialV3(Stage):
    stage_id = "30_bundle_target_trial_v3"
    title = "Sepsis bundle target trial (v3 CCW)"

    def should_run(self, ctx: StageContext) -> bool:
        t = ctx.topic.lower()
        return ("目标试验" in ctx.topic) or ("target trial" in t) or ("v3" in t)

    def run(self, ctx: StageContext) -> StageResult:
        started = time.time()
        g_text = ctx.read_guidance(self.stage_id)
        g_obj = ctx.read_guidance_obj(self.stage_id)
        if g_text:
            (ctx.stage_dir(self.stage_id) / "guidance.used.txt").write_text(g_text, encoding="utf-8")
        if g_obj:
            (ctx.stage_dir(self.stage_id) / "guidance.used.json").write_text(
                __import__("json").dumps(g_obj, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        eff = TargetTrialConfig.from_guidance(g_obj or {}).to_dict()
        (ctx.stage_dir(self.stage_id) / "effective_config.json").write_text(
            __import__("json").dumps(eff, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        run_target_trial_v3(run_dir=ctx.run_dir, data_dir=ctx.data_dir, guidance=g_obj)
        return StageResult(
            ok=True,
            stage_id=self.stage_id,
            started_at=started,
            finished_at=time.time(),
            artifacts={
                "v3_summary": "results/bundle_v3_target_trial/v3_summary.json",
                "cohort_index_times": "results/bundle_v3_target_trial/cohort_index_times.csv",
                "effective_config": f"stages/{self.stage_id}/effective_config.json",
                **({"guidance_used": f"stages/{self.stage_id}/guidance.used.txt"} if g_text else {}),
                **({"guidance_used_obj": f"stages/{self.stage_id}/guidance.used.json"} if g_obj else {}),
            },
        )


def default_stages() -> List[Stage]:
    # 顺序即 pipeline 顺序
    return [
        StageBootstrapReport(),
        StageDataProfile(),
        StageSepsisMisDx(),
        StageBundleTiming(),
        StageBundleTargetTrialV3(),
        StageQualityGate(),
    ]


class StageQualityGate(Stage):
    stage_id = "90_quality_gate"
    title = "Quality gate (audit/evidence checks)"

    def run(self, ctx: StageContext) -> StageResult:
        started = time.time()
        out_dir = ctx.stage_dir(self.stage_id)
        out_dir.mkdir(parents=True, exist_ok=True)
        # strict mode can be enabled via hitl/stage guidance later; default false
        res = quality_gate(ctx.run_dir, strict=False)
        (out_dir / "quality_gate.json").write_text(
            __import__("json").dumps(res, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return StageResult(
            ok=bool(res.get("ok")),
            stage_id=self.stage_id,
            started_at=started,
            finished_at=time.time(),
            artifacts={"quality_gate": f"stages/{self.stage_id}/quality_gate.json"},
            error=None if res.get("ok") else "quality gate failed",
        )

