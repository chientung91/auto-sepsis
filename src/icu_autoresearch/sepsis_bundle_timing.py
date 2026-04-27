from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

from .sepsis_misdx import MisDxConfig, _agg_labs, _agg_vitals, _diagnosed_proxy, _infection_proxy, _to_datetime, _to_float
from .utils import write_json


@dataclass(frozen=True)
class BundleTimingConfig:
    # 暂用 ICU 入科时间作为 index time；后续可升级为“脓毒症识别时间/休克发生时间”
    index_time_col: str = "IN_TIME"
    feature_window_hours: int = 6
    dx_window_hours: int = 48

    # 现行“6小时 bundle”在本地化实现里需要明确阈值。这里先提供可扫描的阈值网格。
    fluid_threshold_hours_grid: Tuple[int, ...] = (1, 2, 3, 4, 6)
    vaso_threshold_hours_grid: Tuple[int, ...] = (1, 2, 3, 4, 6)

    # 补液/升压药关键词（从你本地 ORDER_TEXT 里已验证能命中）
    # 关键设计点：补液的“操作化定义”本身就是需要探索/敏感性分析的对象。
    # 我们内置两套：仅晶体液 vs 晶体液+白蛋白（可扩展更多，如胶体/血制品等）。
    crystalloid_terms: Tuple[str, ...] = (
        "0.9%氯化钠",
        "生理盐水",
        "林格",
        "乳酸林格",
        "平衡液",
    )
    albumin_terms: Tuple[str, ...] = ("白蛋白",)

    vaso_terms: Tuple[str, ...] = (
        "去甲肾上腺素",
        "肾上腺素",
        "多巴酚丁胺",
        "间羟胺",
        "多巴胺",
        "血管加压素",
        "去氧肾上腺素",
    )

    @staticmethod
    def from_guidance(g: Dict[str, Any]) -> "BundleTimingConfig":
        """
        支持从结构化 guidance 覆盖关键参数（最小可用版）。
        约定：
        guide.yaml:
          bundle_timing:
            tf_grid: [1,2,3,4,6]
            tv_grid: [1,2,3,4,6,12,24]
            crystalloid_terms: [...]
            albumin_terms: [...]
            vaso_terms: [...]
        """
        bt = (g or {}).get("bundle_timing", {}) if isinstance(g, dict) else {}
        if not isinstance(bt, dict):
            return BundleTimingConfig()

        base = BundleTimingConfig()

        def tup(name: str, default: Tuple[Any, ...]) -> Tuple[Any, ...]:
            v = bt.get(name)
            if isinstance(v, list) and v:
                return tuple(v)
            return default

        def grid_int(name: str, default: Tuple[int, ...]) -> Tuple[int, ...]:
            v = bt.get(name)
            if isinstance(v, list) and v:
                out = []
                for x in v:
                    try:
                        out.append(int(x))
                    except Exception:
                        continue
                return tuple(out) if out else default
            return default

        return BundleTimingConfig(
            index_time_col=base.index_time_col,
            feature_window_hours=int(bt.get("feature_window_hours", base.feature_window_hours)),
            dx_window_hours=int(bt.get("dx_window_hours", base.dx_window_hours)),
            fluid_threshold_hours_grid=grid_int("tf_grid", base.fluid_threshold_hours_grid),
            vaso_threshold_hours_grid=grid_int("tv_grid", base.vaso_threshold_hours_grid),
            crystalloid_terms=tup("crystalloid_terms", base.crystalloid_terms),
            albumin_terms=tup("albumin_terms", base.albumin_terms),
            vaso_terms=tup("vaso_terms", base.vaso_terms),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "index_time_col": self.index_time_col,
            "feature_window_hours": self.feature_window_hours,
            "dx_window_hours": self.dx_window_hours,
            "fluid_threshold_hours_grid": list(self.fluid_threshold_hours_grid),
            "vaso_threshold_hours_grid": list(self.vaso_threshold_hours_grid),
            "crystalloid_terms": list(self.crystalloid_terms),
            "albumin_terms": list(self.albumin_terms),
            "vaso_terms": list(self.vaso_terms),
        }


def _match_any(text: str, terms: Tuple[str, ...]) -> bool:
    t = str(text)
    for s in terms:
        if s and s in t:
            return True
    return False


def _first_time(order: pd.DataFrame, terms: Tuple[str, ...]) -> Optional[pd.Timestamp]:
    if order.empty:
        return None
    mask = order["ORDER_TEXT"].astype(str).apply(lambda x: _match_any(x, terms))
    if not mask.any():
        return None
    sub = order.loc[mask].copy()
    # START_TIME 有时更贴近执行开始；缺失则退回 ENTER_TIME
    t = sub["START_TIME"].combine_first(sub["ENTER_TIME"])
    t = pd.to_datetime(t, errors="coerce").dropna()
    if t.empty:
        return None
    return t.min()


def _death_flag(inward_row: pd.Series) -> int:
    # 以出科/出院结局字段做院内死亡代理（你数据里 OUT_TYPE 和 TURN_OVER 都出现“死亡”）
    for c in ["OUT_TYPE", "TURN_OVER", "ICU_STATUS"]:
        if c in inward_row.index:
            v = str(inward_row.get(c, ""))
            if "死亡" in v:
                return 1
    return 0


def build_bundle_dataset(data_dir: Path, cfg: BundleTimingConfig) -> pd.DataFrame:
    inward = pd.read_excel(data_dir / "v_qh_patient_inward.xlsx", sheet_name="Sheet1")
    inward["IN_TIME"] = _to_datetime(inward["IN_TIME"])
    inward = inward.dropna(subset=["INWARD_VISIT_ID", "IN_TIME"]).sort_values("IN_TIME").drop_duplicates("INWARD_VISIT_ID")

    # 诊断记录（主口径：有诊断记录）
    diagnose = pd.read_excel(data_dir / "v_patient_emr_diagnose.xlsx", sheet_name="SQL Results")
    diagnose["TIME_POINT"] = _to_datetime(diagnose["TIME_POINT"])
    diagnose_vids = set(diagnose["INWARD_VISIT_ID"].dropna().tolist())

    emr = pd.read_excel(data_dir / "v_qh_patient_emr.xlsx", sheet_name="Sheet1")
    emr["EMR_TIME"] = _to_datetime(emr["EMR_TIME"])

    nursing = pd.read_excel(data_dir / "v_qh_patient_nursing_meno.xlsx", sheet_name="SQL Results")
    nursing["TIME_POINT"] = _to_datetime(nursing["TIME_POINT"])

    sign = pd.read_excel(data_dir / "v_qh_patient_sign.xlsx", sheet_name="Sheet1")
    sign["TIME_POINT"] = _to_datetime(sign["TIME_POINT"])

    lab_result = pd.read_excel(data_dir / "v_qh_patient_lab_result.xlsx", sheet_name="Sheet1")
    lab_result["LAB_RESULT_TIME"] = _to_datetime(lab_result["LAB_RESULT_TIME"])

    order = pd.read_excel(data_dir / "v_qh_patient_order.xlsx", sheet_name="Sheet1")
    for c in ["ENTER_TIME", "START_TIME", "STOP_TIME"]:
        if c in order.columns:
            order[c] = _to_datetime(order[c])

    # 复用 v1 的规则参考标准（感染代理 + 乳酸/MAP）
    rule_cfg = MisDxConfig(feature_window_hours=24, diagnosis_window_hours=48)

    rows: List[Dict[str, Any]] = []
    for _, r in inward.iterrows():
        vid = r["INWARD_VISIT_ID"]
        t0 = r["IN_TIME"]
        if pd.isna(t0):
            continue

        has_diagnose_record = int(vid in diagnose_vids)
        if has_diagnose_record != 1:
            continue  # 主口径：仅有诊断记录

        t_feat_end = t0 + pd.Timedelta(hours=cfg.feature_window_hours)
        t_dx_end = t0 + pd.Timedelta(hours=cfg.dx_window_hours)
        t_rule_end = t0 + pd.Timedelta(hours=rule_cfg.feature_window_hours)

        s_sub = sign[(sign["INWARD_VISIT_ID"] == vid) & (sign["TIME_POINT"] >= t0) & (sign["TIME_POINT"] <= t_feat_end)]
        l_sub = lab_result[(lab_result["INWARD_VISIT_ID"] == vid) & (lab_result["LAB_RESULT_TIME"] >= t0) & (lab_result["LAB_RESULT_TIME"] <= t_feat_end)]
        o_sub = order[(order["INWARD_VISIT_ID"] == vid) & (order["ENTER_TIME"] >= (t0 - pd.Timedelta(hours=6))) & (order["ENTER_TIME"] <= t_rule_end)]
        d_sub = diagnose[(diagnose["INWARD_VISIT_ID"] == vid) & (diagnose["TIME_POINT"] >= t0) & (diagnose["TIME_POINT"] <= t_dx_end)]
        e_sub = emr[(emr["INWARD_VISIT_ID"] == vid) & (emr["EMR_TIME"] >= t0) & (emr["EMR_TIME"] <= t_dx_end)]
        n_sub = nursing[(nursing["INWARD_VISIT_ID"] == vid) & (nursing["TIME_POINT"] >= t0) & (nursing["TIME_POINT"] <= t_dx_end)]

        vit = _agg_vitals(s_sub) if not s_sub.empty else {"hr_max": None, "rr_max": None, "spo2_min": None, "temp_max": None, "map_min": None}
        lab = _agg_labs(l_sub, rule_cfg) if not l_sub.empty else {"lactate_max": None}

        infection = _infection_proxy(o_sub)
        lact_ok = (lab["lactate_max"] is not None) and (lab["lactate_max"] >= rule_cfg.lactate_threshold)
        map_ok = (vit["map_min"] is not None) and (vit["map_min"] < rule_cfg.map_threshold)
        true_sepsis = int(bool(infection and (lact_ok or map_ok)))

        diagnosed = int(_diagnosed_proxy(d_sub, e_sub, n_sub))
        death = _death_flag(r)

        # 暴露：补液/升压药启动时间（相对 t0）
        # 同时计算两种“补液”定义，便于框架自动对比
        fluid_crys_t = _first_time(o_sub, cfg.crystalloid_terms)
        fluid_plus_alb_t = _first_time(o_sub, cfg.crystalloid_terms + cfg.albumin_terms)
        vaso_t = _first_time(o_sub, cfg.vaso_terms)

        def dt_hours(t: Optional[pd.Timestamp]) -> Optional[float]:
            if t is None or pd.isna(t):
                return None
            return float((t - t0).total_seconds() / 3600.0)

        fluid_crys_h = dt_hours(fluid_crys_t)
        fluid_plus_alb_h = dt_hours(fluid_plus_alb_t)
        vaso_h = dt_hours(vaso_t)

        rows.append(
            {
                "INWARD_VISIT_ID": vid,
                "IN_TIME": t0,
                "true_sepsis_rule": true_sepsis,
                "diagnosed_text": diagnosed,
                "death_in_hospital_proxy": int(death),
                "lactate_max_6h": lab["lactate_max"],
                "map_min_6h": vit["map_min"],
                "hr_max_6h": vit["hr_max"],
                "rr_max_6h": vit["rr_max"],
                "spo2_min_6h": vit["spo2_min"],
                "temp_max_6h": vit["temp_max"],
                "fluid_start_h_crystalloid": fluid_crys_h,
                "fluid_start_h_plus_albumin": fluid_plus_alb_h,
                "vaso_start_h": vaso_h,
                "has_diagnose_record": 1,
                "infection_proxy": int(infection),
            }
        )

    return pd.DataFrame(rows)


def evaluate_strategies(
    df: pd.DataFrame,
    cfg: BundleTimingConfig,
    out_dir: Path,
    fluid_time_col: str,
    fluid_def_name: str,
) -> Dict[str, Any]:
    """
    v1：先做“描述性 + 简单调整”的策略对比（可审计、可落地）。
    - 子人群：true_sepsis_rule==1 且 diagnosed_text==1（已明确脓毒症/相关诊断）
    - 策略：fluid_start_h <= tf 与 vaso_start_h <= tv（两者都满足）
    - 输出：未调整死亡率 + 调整后（逻辑回归）OR（非常初步）

    说明：这不是最终因果结论；后续 v2 升级 MSM / g-formula / time-varying confounding。
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    sub = df[(df["true_sepsis_rule"] == 1) & (df["diagnosed_text"] == 1)].copy()
    if sub.empty:
        return {"ok": False, "reason": "empty sepsis+diagnosed subset"}

    y = sub["death_in_hospital_proxy"].astype(int).to_numpy()
    cov = sub[["lactate_max_6h", "map_min_6h", "hr_max_6h", "rr_max_6h", "spo2_min_6h", "temp_max_6h"]].copy()

    results: List[Dict[str, Any]] = []
    for tf in cfg.fluid_threshold_hours_grid:
        for tv in cfg.vaso_threshold_hours_grid:
            eligible = sub.copy()
            eligible["meet"] = (
                eligible[fluid_time_col].notna()
                & eligible["vaso_start_h"].notna()
                & (eligible[fluid_time_col] <= tf)
                & (eligible["vaso_start_h"] <= tv)
            ).astype(int)

            meet = eligible[eligible["meet"] == 1]
            not_meet = eligible[eligible["meet"] == 0]
            if len(meet) < 10 or len(not_meet) < 10:
                continue

            death_meet = float(meet["death_in_hospital_proxy"].mean())
            death_not = float(not_meet["death_in_hospital_proxy"].mean())

            # 简单调整：death ~ meet + baseline covariates（注意：仍有时间依赖混杂风险）
            X = pd.concat([eligible[["meet"]], cov.loc[eligible.index]], axis=1)
            pipe = Pipeline(
                steps=[
                    ("imp", SimpleImputer(strategy="median")),
                    ("lr", LogisticRegression(max_iter=3000)),
                ]
            )
            pipe.fit(X, eligible["death_in_hospital_proxy"].astype(int))
            coef = float(pipe.named_steps["lr"].coef_[0][0])
            adj_or = float(np.exp(coef))

            results.append(
                {
                    "fluid_def": fluid_def_name,
                    "tf_hours": tf,
                    "tv_hours": tv,
                    "n": int(len(eligible)),
                    "n_meet": int(len(meet)),
                    "n_not_meet": int(len(not_meet)),
                    "death_rate_meet": death_meet,
                    "death_rate_not_meet": death_not,
                    "adj_or_meet": adj_or,
                }
            )

    out = {
        "ok": True,
        "subset": "true_sepsis_rule==1 & diagnosed_text==1 (primary denominator already has diagnose records)",
        "n_subset": int(len(sub)),
        "fluid_def": fluid_def_name,
        "fluid_time_col": fluid_time_col,
        "results": results,
    }
    return out


def _iptw_effect(
    eligible: pd.DataFrame,
    treat_col: str,
    outcome_col: str,
    cov_cols: List[str],
    weight_trim_q: float = 0.99,
) -> Dict[str, Any]:
    """
    IPTW（稳定化权重）估计 treat 对 outcome 的边际效应。
    说明：这里使用“基线/早期 6h 协变量”做初步混杂调整；更严格的时间依赖混杂处理留到 v3。
    """
    df = eligible[[treat_col, outcome_col] + cov_cols].copy()
    df = df.dropna(subset=[treat_col, outcome_col])
    if df.empty:
        return {"ok": False, "reason": "empty after dropna"}

    a = df[treat_col].astype(int).to_numpy()
    y = df[outcome_col].astype(int).to_numpy()
    if len(np.unique(a)) < 2 or len(np.unique(y)) < 2:
        return {"ok": False, "reason": "treat/outcome has <2 classes", "n": int(len(df))}

    X = df[cov_cols].to_numpy()
    # 简单处理缺失：中位数填充 + 标准化（对 LR 更稳）
    imp = SimpleImputer(strategy="median")
    X = imp.fit_transform(X)
    scaler = StandardScaler()
    X = scaler.fit_transform(X)

    ps_model = LogisticRegression(max_iter=4000)
    ps_model.fit(X, a)
    ps = ps_model.predict_proba(X)[:, 1]
    ps = np.clip(ps, 1e-4, 1 - 1e-4)

    p_a = float(a.mean())
    # stabilized weights
    w = np.where(a == 1, p_a / ps, (1 - p_a) / (1 - ps))
    # trim extreme weights
    cap = float(np.quantile(w, weight_trim_q))
    w = np.minimum(w, cap)

    # weighted risks by group
    def wmean(mask: np.ndarray) -> float:
        ww = w[mask]
        yy = y[mask]
        return float((ww * yy).sum() / ww.sum())

    r1 = wmean(a == 1)
    r0 = wmean(a == 0)
    rd = float(r1 - r0)
    rr = float(r1 / r0) if r0 > 0 else None

    return {
        "ok": True,
        "n": int(len(df)),
        "p_treat": p_a,
        "w_cap_q": weight_trim_q,
        "w_cap_value": cap,
        "risk_treat_w": r1,
        "risk_control_w": r0,
        "rd_w": rd,
        "rr_w": rr,
    }


def evaluate_strategies_v2_iptw(
    df: pd.DataFrame,
    cfg: BundleTimingConfig,
    out_dir: Path,
    fluid_time_col: str,
    fluid_def_name: str,
    bootstrap_n: int = 200,
    seed: int = 42,
) -> Dict[str, Any]:
    """
    v2：对每个策略阈值组合，用 IPTW 估计 meet vs not_meet 的边际死亡率差，并给 bootstrap CI。
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    sub = df[(df["true_sepsis_rule"] == 1) & (df["diagnosed_text"] == 1)].copy()
    if sub.empty:
        return {"ok": False, "reason": "empty sepsis+diagnosed subset"}

    cov_cols = ["lactate_max_6h", "map_min_6h", "hr_max_6h", "rr_max_6h", "spo2_min_6h", "temp_max_6h"]
    rng = np.random.default_rng(seed)

    results: List[Dict[str, Any]] = []
    for tf in cfg.fluid_threshold_hours_grid:
        for tv in cfg.vaso_threshold_hours_grid:
            eligible = sub.copy()
            eligible["meet"] = (
                eligible[fluid_time_col].notna()
                & eligible["vaso_start_h"].notna()
                & (eligible[fluid_time_col] <= tf)
                & (eligible["vaso_start_h"] <= tv)
            ).astype(int)

            # 最小样本要求
            n_meet = int((eligible["meet"] == 1).sum())
            n_not = int((eligible["meet"] == 0).sum())
            if n_meet < 20 or n_not < 20:
                continue

            est = _iptw_effect(
                eligible=eligible,
                treat_col="meet",
                outcome_col="death_in_hospital_proxy",
                cov_cols=cov_cols,
                weight_trim_q=0.99,
            )
            if not est.get("ok"):
                continue

            # bootstrap CI on RD (very lightweight)
            rds: List[float] = []
            idx = eligible.index.to_numpy()
            for _ in range(bootstrap_n):
                bs_idx = rng.choice(idx, size=len(idx), replace=True)
                bs = eligible.loc[bs_idx]
                bs_est = _iptw_effect(
                    eligible=bs,
                    treat_col="meet",
                    outcome_col="death_in_hospital_proxy",
                    cov_cols=cov_cols,
                    weight_trim_q=0.99,
                )
                if bs_est.get("ok") and bs_est.get("rd_w") is not None:
                    rds.append(float(bs_est["rd_w"]))
            if len(rds) >= max(30, bootstrap_n // 4):
                lo, hi = np.quantile(np.array(rds), [0.025, 0.975]).tolist()
            else:
                lo, hi = None, None

            results.append(
                {
                    "fluid_def": fluid_def_name,
                    "tf_hours": tf,
                    "tv_hours": tv,
                    "n": int(len(eligible)),
                    "n_meet": n_meet,
                    "n_not_meet": n_not,
                    "iptw": est,
                    "rd_bootstrap_ci95": [lo, hi],
                    "bootstrap_n": bootstrap_n,
                }
            )

    out = {
        "ok": True,
        "method": "IPTW (stabilized) + bootstrap CI on RD; baseline/6h covariates only",
        "subset": "true_sepsis_rule==1 & diagnosed_text==1",
        "n_subset": int(len(sub)),
        "fluid_def": fluid_def_name,
        "fluid_time_col": fluid_time_col,
        "results": results,
    }
    return out


def run_bundle_timing_study(run_dir: Path, data_dir: Path, guidance: Dict[str, Any] | None = None) -> None:
    cfg = BundleTimingConfig.from_guidance(guidance or {})
    out_dir = run_dir / "results" / "bundle_timing"
    out_dir.mkdir(parents=True, exist_ok=True)
    reports = run_dir / "reports"
    reports.mkdir(parents=True, exist_ok=True)

    df = build_bundle_dataset(data_dir=data_dir, cfg=cfg)
    if df.empty:
        write_json({"ok": False, "reason": "empty dataset"}, out_dir / "bundle_dataset.json")
        return

    df.to_csv(out_dir / "bundle_dataset.csv", index=False)
    summary = {
        "n_all_primary": int(len(df)),
        "n_sepsis_rule": int((df["true_sepsis_rule"] == 1).sum()),
        "n_diagnosed_text": int((df["diagnosed_text"] == 1).sum()),
        "death_rate_overall": float(df["death_in_hospital_proxy"].mean()),
        "fluid_start_h_crystalloid_nonnull": int(df["fluid_start_h_crystalloid"].notna().sum()),
        "fluid_start_h_plus_albumin_nonnull": int(df["fluid_start_h_plus_albumin"].notna().sum()),
        "vaso_start_h_nonnull": int(df["vaso_start_h"].notna().sum()),
    }
    write_json(summary, out_dir / "summary.json")

    comps = []
    comps.append(
        evaluate_strategies(
            df,
            cfg=cfg,
            out_dir=out_dir,
            fluid_time_col="fluid_start_h_crystalloid",
            fluid_def_name="crystalloid_only",
        )
    )
    comps.append(
        evaluate_strategies(
            df,
            cfg=cfg,
            out_dir=out_dir,
            fluid_time_col="fluid_start_h_plus_albumin",
            fluid_def_name="crystalloid_plus_albumin",
        )
    )
    comp = {
        "ok": True,
        "strategy_sets": comps,
    }
    write_json(comp, out_dir / "strategy_compare.json")

    # v2：IPTW（两套补液定义并行）
    v2_sets = []
    bt = (guidance or {}).get("bundle_timing", {}) if isinstance(guidance, dict) else {}
    bootstrap_n = 200
    if isinstance(bt, dict) and "bootstrap_n" in bt:
        try:
            bootstrap_n = int(bt["bootstrap_n"])
        except Exception:
            bootstrap_n = 200

    v2_sets.append(
        evaluate_strategies_v2_iptw(
            df,
            cfg=cfg,
            out_dir=out_dir,
            fluid_time_col="fluid_start_h_crystalloid",
            fluid_def_name="crystalloid_only",
            bootstrap_n=bootstrap_n,
            seed=42,
        )
    )
    v2_sets.append(
        evaluate_strategies_v2_iptw(
            df,
            cfg=cfg,
            out_dir=out_dir,
            fluid_time_col="fluid_start_h_plus_albumin",
            fluid_def_name="crystalloid_plus_albumin",
            bootstrap_n=bootstrap_n,
            seed=43,
        )
    )
    write_json({"ok": True, "strategy_sets_v2_iptw": v2_sets}, out_dir / "strategy_compare_v2_iptw.json")

    # 报告附录（只写高层摘要，细节在 json/csv 里）
    paper_path = reports / "paper_draft.md"
    base = paper_path.read_text(encoding="utf-8") if paper_path.exists() else ""
    appendix = f"""

## 5 6小时 bundle 时序优化（探索性，v1）

### 5.1 数据与结局口径
- 主口径：仅包含有诊断记录的入科（`v_patient_emr_diagnose.xlsx` 覆盖的 `INWARD_VISIT_ID`）
- 结局（院内死亡代理）：`OUT_TYPE`/`TURN_OVER`/`ICU_STATUS` 出现“死亡”

### 5.2 暴露定义（从医嘱提取启动时间）
- 补液启动（两套定义，框架自动对比）：
  - 仅晶体液：命中 {list(cfg.crystalloid_terms)}
  - 晶体液+白蛋白：命中 {list(cfg.crystalloid_terms + cfg.albumin_terms)}
- 血管活性药启动：医嘱 `ORDER_TEXT` 命中 {list(cfg.vaso_terms)} 的最早 `START_TIME`（缺失则用 `ENTER_TIME`）

### 5.3 探索性策略对比
- 数据概览：{summary}
- 策略对比结果：见 `results/bundle_timing/strategy_compare.json`（包含不同阈值组合下的未调整死亡率与初步调整 OR）

（说明：该部分为探索性分析，后续将升级为 target trial emulation + 时间依赖混杂处理，以更接近因果解释。）

### 5.4 v2（更接近因果的初步升级：IPTW）
- 结果：`results/bundle_timing/strategy_compare_v2_iptw.json`
- 方法要点：对每个阈值组合，把“满足策略(meet)”视作暴露，用 6h 内指标做混杂调整，采用稳定化 IPTW 估计边际死亡率差，并用 bootstrap 给出 RD 的 95% 区间。
"""
    paper_path.write_text(base + appendix, encoding="utf-8")

