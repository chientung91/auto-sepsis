from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline

from .sepsis_bundle_timing import BundleTimingConfig, _first_time, _match_any, _death_flag
from .sepsis_misdx import ABX_TERMS, CULTURE_TERMS, MisDxConfig, _agg_labs, _agg_vitals, _diagnosed_proxy, _to_datetime, _to_float
from .utils import write_json


@dataclass(frozen=True)
class TargetTrialConfig:
    """
    v3：目标试验模拟（非常简化的第一版）
    - index_time：数据驱动“识别/休克触发时刻”
    - regimes：不同 tf/tv 组合（补液/升压在 tf/tv 小时内启动）
    - 方法：cloning + censoring + IPCW（先基线协变量；后续再上时间依赖协变量）
    """

    # 主口径：仅有诊断记录
    require_diagnose_record: bool = True

    # index_time 搜索窗口：从入 ICU 起多久内尝试识别（避免出科后事件）
    search_window_hours: int = 48

    # regime 评估窗口（在 index_time 后多久内必须完成，超出视为不满足）
    horizon_hours: int = 6

    # bootstrap
    bootstrap_n: int = 200
    seed: int = 42

    tv_grid: Tuple[int, ...] = (1, 2, 3, 4, 6, 12, 24)
    min_meet: int = 10

    @staticmethod
    def from_guidance(g: Dict[str, Any]) -> "TargetTrialConfig":
        """
        guide.yaml:
          bundle_v3:
            require_diagnose_record: true
            search_window_hours: 48
            horizon_hours: 6
            tv_grid: [1,2,3,4,6,12,24]
            min_meet: 10
        """
        b = (g or {}).get("bundle_v3", {}) if isinstance(g, dict) else {}
        if not isinstance(b, dict):
            return TargetTrialConfig()
        base = TargetTrialConfig()
        tv = b.get("tv_grid")
        tv_grid = base.tv_grid
        if isinstance(tv, list) and tv:
            out = []
            for x in tv:
                try:
                    out.append(int(x))
                except Exception:
                    continue
            if out:
                tv_grid = tuple(out)
        return TargetTrialConfig(
            require_diagnose_record=bool(b.get("require_diagnose_record", base.require_diagnose_record)),
            search_window_hours=int(b.get("search_window_hours", base.search_window_hours)),
            horizon_hours=int(b.get("horizon_hours", base.horizon_hours)),
            bootstrap_n=int(b.get("bootstrap_n", base.bootstrap_n)),
            seed=int(b.get("seed", base.seed)),
            tv_grid=tv_grid,
            min_meet=int(b.get("min_meet", base.min_meet)),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "require_diagnose_record": self.require_diagnose_record,
            "search_window_hours": self.search_window_hours,
            "horizon_hours": self.horizon_hours,
            "bootstrap_n": self.bootstrap_n,
            "seed": self.seed,
            "tv_grid": list(self.tv_grid),
            "min_meet": self.min_meet,
        }


def _extract_map_time(sign: pd.DataFrame, t_in: pd.Timestamp, t_end: pd.Timestamp, map_threshold: float) -> Optional[pd.Timestamp]:
    if sign.empty:
        return None
    s = sign[(sign["TIME_POINT"] >= t_in) & (sign["TIME_POINT"] <= t_end)].copy()
    if s.empty:
        return None
    # compute MAP from ibp/nibp
    def to_f(x):
        return _to_float(x)

    ibp_sys = s.loc[s["SIGN_NAME"] == "有创收缩压", "VALUE"].map(to_f).to_numpy()
    ibp_dia = s.loc[s["SIGN_NAME"] == "有创舒张压", "VALUE"].map(to_f).to_numpy()
    nibp_sys = s.loc[s["SIGN_NAME"] == "无创收缩压", "VALUE"].map(to_f).to_numpy()
    nibp_dia = s.loc[s["SIGN_NAME"] == "无创舒张压", "VALUE"].map(to_f).to_numpy()

    times = []
    # align by row order within each subset (good-enough for first pass)
    for name_sys, name_dia in [("有创收缩压", "有创舒张压"), ("无创收缩压", "无创舒张压")]:
        sys_df = s[s["SIGN_NAME"] == name_sys][["TIME_POINT", "VALUE"]].copy()
        dia_df = s[s["SIGN_NAME"] == name_dia][["TIME_POINT", "VALUE"]].copy()
        if sys_df.empty or dia_df.empty:
            continue
        m = min(len(sys_df), len(dia_df))
        sys_v = sys_df["VALUE"].head(m).map(to_f).to_numpy()
        dia_v = dia_df["VALUE"].head(m).map(to_f).to_numpy()
        tt = sys_df["TIME_POINT"].head(m).to_numpy()
        map_v = (sys_v + 2 * dia_v) / 3.0
        for t, mv in zip(tt, map_v):
            if mv is None or np.isnan(mv):
                continue
            if float(mv) < map_threshold:
                times.append(pd.Timestamp(t))
    return min(times) if times else None


def _extract_lactate_time(lab: pd.DataFrame, t_in: pd.Timestamp, t_end: pd.Timestamp, lactate_threshold: float) -> Optional[pd.Timestamp]:
    if lab.empty:
        return None
    l = lab[(lab["LAB_RESULT_TIME"] >= t_in) & (lab["LAB_RESULT_TIME"] <= t_end)].copy()
    if l.empty:
        return None
    names = l["REPORT_ITEM_NAME"].astype(str)
    mask = names.str.contains("Lac", case=False, na=False) | names.str.contains("乳酸", case=False, na=False)
    if not mask.any():
        return None
    sub = l.loc[mask].copy()
    sub["RESULT_F"] = sub["RESULT"].map(_to_float)
    sub = sub.dropna(subset=["RESULT_F", "LAB_RESULT_TIME"])
    sub = sub[sub["RESULT_F"] >= lactate_threshold]
    if sub.empty:
        return None
    return pd.Timestamp(sub["LAB_RESULT_TIME"].min())


def infer_index_time(
    vid: Any,
    t_in: pd.Timestamp,
    inward_row: pd.Series,
    diagnose: pd.DataFrame,
    emr: pd.DataFrame,
    nursing: pd.DataFrame,
    sign: pd.DataFrame,
    lab_result: pd.DataFrame,
    order: pd.DataFrame,
    cfg_bundle: BundleTimingConfig,
    cfg_rule: MisDxConfig,
    cfg_trial: TargetTrialConfig,
) -> Dict[str, Any]:
    """
    index_time（v3.1）：
    - infection_time：第一次“疑似感染证据”（培养/抗菌药关键词）出现的医嘱时间
    - shock_time：第一次 MAP<阈值 或 乳酸>=阈值 的时间
    - index_time：识别时刻（尽量早）= min(infection_time, shock_time)（任一缺失则取另一者）
    """
    t_end = t_in + pd.Timedelta(hours=cfg_trial.search_window_hours)

    o = order[(order["INWARD_VISIT_ID"] == vid) & (order["ENTER_TIME"] >= (t_in - pd.Timedelta(hours=6))) & (order["ENTER_TIME"] <= t_end)].copy()
    s = sign[(sign["INWARD_VISIT_ID"] == vid)].copy()
    l = lab_result[(lab_result["INWARD_VISIT_ID"] == vid)].copy()

    infection_time = None
    if not o.empty:
        def is_infection_order(txt: str) -> bool:
            t = str(txt)
            return any(s in t for s in ABX_TERMS) or any(s in t for s in CULTURE_TERMS)

        mask = o["ORDER_TEXT"].astype(str).apply(is_infection_order)
        if mask.any():
            sub = o.loc[mask].copy()
            tt = sub["START_TIME"].combine_first(sub["ENTER_TIME"])
            tt = pd.to_datetime(tt, errors="coerce").dropna()
            infection_time = pd.Timestamp(tt.min()) if not tt.empty else None

    map_time = _extract_map_time(s, t_in=t_in, t_end=t_end, map_threshold=cfg_rule.map_threshold)
    lac_time = _extract_lactate_time(l, t_in=t_in, t_end=t_end, lactate_threshold=cfg_rule.lactate_threshold)
    shock_time = None
    times = [t for t in [map_time, lac_time] if t is not None]
    if times:
        shock_time = min(times)

    # 识别时刻：越早越能减少“治疗先于index”的问题
    index_time = None
    candidates = [t for t in [infection_time, shock_time] if t is not None]
    if candidates:
        index_time = min(candidates)

    # diagnosis flag (for later subgrouping)
    t_dx_end = t_in + pd.Timedelta(hours=cfg_bundle.dx_window_hours)
    d_sub = diagnose[(diagnose["INWARD_VISIT_ID"] == vid) & (diagnose["TIME_POINT"] >= t_in) & (diagnose["TIME_POINT"] <= t_dx_end)]
    e_sub = emr[(emr["INWARD_VISIT_ID"] == vid) & (emr["EMR_TIME"] >= t_in) & (emr["EMR_TIME"] <= t_dx_end)]
    n_sub = nursing[(nursing["INWARD_VISIT_ID"] == vid) & (nursing["TIME_POINT"] >= t_in) & (nursing["TIME_POINT"] <= t_dx_end)]
    diagnosed = int(_diagnosed_proxy(d_sub, e_sub, n_sub))

    return {
        "INWARD_VISIT_ID": vid,
        "in_time": t_in,
        "infection_time": infection_time,
        "shock_time": shock_time,
        "index_time": index_time,
        "diagnosed_text": diagnosed,
        "death_in_hospital_proxy": int(_death_flag(inward_row)),
    }


def build_target_trial_cohort(data_dir: Path, cfg_trial: TargetTrialConfig) -> pd.DataFrame:
    inward = pd.read_excel(data_dir / "v_qh_patient_inward.xlsx", sheet_name="Sheet1")
    inward["IN_TIME"] = _to_datetime(inward["IN_TIME"])
    inward = inward.dropna(subset=["INWARD_VISIT_ID", "IN_TIME"]).sort_values("IN_TIME").drop_duplicates("INWARD_VISIT_ID")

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

    cfg_bundle = BundleTimingConfig()
    cfg_rule = MisDxConfig()

    rows: List[Dict[str, Any]] = []
    for _, r in inward.iterrows():
        vid = r["INWARD_VISIT_ID"]
        t_in = r["IN_TIME"]
        if cfg_trial.require_diagnose_record and (vid not in diagnose_vids):
            continue
        out = infer_index_time(
            vid=vid,
            t_in=t_in,
            inward_row=r,
            diagnose=diagnose,
            emr=emr,
            nursing=nursing,
            sign=sign,
            lab_result=lab_result,
            order=order,
            cfg_bundle=cfg_bundle,
            cfg_rule=cfg_rule,
            cfg_trial=cfg_trial,
        )
        rows.append(out)

    df = pd.DataFrame(rows)
    return df


def _regime_meet(
    row: pd.Series,
    tf: int,
    tv: int,
    fluid_time: Optional[pd.Timestamp],
    vaso_time: Optional[pd.Timestamp],
    index_time: pd.Timestamp,
) -> Optional[int]:
    if index_time is None or pd.isna(index_time):
        return None
    if fluid_time is None or vaso_time is None or pd.isna(fluid_time) or pd.isna(vaso_time):
        return 0
    hf = (fluid_time - index_time).total_seconds() / 3600.0
    hv = (vaso_time - index_time).total_seconds() / 3600.0
    return int((hf <= tf) and (hv <= tv) and (hf >= 0) and (hv >= 0))


def run_target_trial_v3(run_dir: Path, data_dir: Path, guidance: Dict[str, Any] | None = None) -> None:
    out_dir = run_dir / "results" / "bundle_v3_target_trial"
    out_dir.mkdir(parents=True, exist_ok=True)

    cfg_trial = TargetTrialConfig.from_guidance(guidance or {})
    cfg_bundle = BundleTimingConfig()

    cohort = build_target_trial_cohort(data_dir=data_dir, cfg_trial=cfg_trial)
    cohort.to_csv(out_dir / "cohort_index_times.csv", index=False)

    # Join order to get fluid/vaso start time relative to index
    order = pd.read_excel(data_dir / "v_qh_patient_order.xlsx", sheet_name="Sheet1")
    for c in ["ENTER_TIME", "START_TIME", "STOP_TIME"]:
        if c in order.columns:
            order[c] = _to_datetime(order[c])

    def get_first(vid, terms):
        o = order[order["INWARD_VISIT_ID"] == vid].copy()
        return _first_time(o, terms)

    rows = []
    for _, r in cohort.iterrows():
        vid = r["INWARD_VISIT_ID"]
        idx = r["index_time"]
        if pd.isna(idx):
            continue
        idx = pd.Timestamp(idx)
        # fluid times by definition
        fluid_crys = get_first(vid, cfg_bundle.crystalloid_terms)
        fluid_plus = get_first(vid, cfg_bundle.crystalloid_terms + cfg_bundle.albumin_terms)
        vaso = get_first(vid, cfg_bundle.vaso_terms)

        rows.append(
            {
                "INWARD_VISIT_ID": vid,
                "index_time": idx,
                "death_in_hospital_proxy": int(r["death_in_hospital_proxy"]),
                "diagnosed_text": int(r.get("diagnosed_text", 0)),
                "fluid_time_crystalloid": fluid_crys,
                "fluid_time_plus_albumin": fluid_plus,
                "vaso_time": vaso,
            }
        )

    exp = pd.DataFrame(rows)
    exp.to_csv(out_dir / "exposure_times.csv", index=False)

    # Baseline covariates (very simplified): lactate/max + MAP min in first 6h after index
    sign = pd.read_excel(data_dir / "v_qh_patient_sign.xlsx", sheet_name="Sheet1")
    sign["TIME_POINT"] = _to_datetime(sign["TIME_POINT"])
    lab = pd.read_excel(data_dir / "v_qh_patient_lab_result.xlsx", sheet_name="Sheet1")
    lab["LAB_RESULT_TIME"] = _to_datetime(lab["LAB_RESULT_TIME"])
    rule_cfg = MisDxConfig(feature_window_hours=6)

    cov_rows = []
    for _, r in exp.iterrows():
        vid = r["INWARD_VISIT_ID"]
        idx = pd.Timestamp(r["index_time"])
        end = idx + pd.Timedelta(hours=cfg_trial.horizon_hours)
        s_sub = sign[(sign["INWARD_VISIT_ID"] == vid) & (sign["TIME_POINT"] >= idx) & (sign["TIME_POINT"] <= end)]
        l_sub = lab[(lab["INWARD_VISIT_ID"] == vid) & (lab["LAB_RESULT_TIME"] >= idx) & (lab["LAB_RESULT_TIME"] <= end)]
        vit = _agg_vitals(s_sub) if not s_sub.empty else {"hr_max": None, "rr_max": None, "spo2_min": None, "temp_max": None, "map_min": None}
        labs = _agg_labs(l_sub, rule_cfg) if not l_sub.empty else {"lactate_max": None}
        cov_rows.append(
            {
                "INWARD_VISIT_ID": vid,
                "lactate_max_6h": labs["lactate_max"],
                "map_min_6h": vit["map_min"],
                "hr_max_6h": vit["hr_max"],
                "rr_max_6h": vit["rr_max"],
                "spo2_min_6h": vit["spo2_min"],
                "temp_max_6h": vit["temp_max"],
            }
        )
    cov = pd.DataFrame(cov_rows)
    df = exp.merge(cov, on="INWARD_VISIT_ID", how="left")
    df.to_csv(out_dir / "analysis_dataset.csv", index=False)

    # Clone-censor-weight: here we implement a baseline IPCW proxy:
    # - clone per regime
    # - censor if not meet by horizon (meet==0)
    # - model censoring ~ baseline covariates to weight remaining
    # This is still simplified but closer to target trial than raw comparisons.
    cov_cols = ["lactate_max_6h", "map_min_6h", "hr_max_6h", "rr_max_6h", "spo2_min_6h", "temp_max_6h"]
    # v3 的阈值网格：保留 6h（对标现行 bundle），同时加入更宽松阈值以保证估计稳定性/可识别性
    tf_grid = tuple(cfg_bundle.fluid_threshold_hours_grid)
    tv_grid = tuple(cfg_trial.tv_grid)
    regimes = [(tf, tv) for tf in tf_grid for tv in tv_grid]

    def run_one_fluid(fluid_def: str, fluid_col: str) -> Dict[str, Any]:
        clones = []
        for tf, tv in regimes:
            for _, r in df.iterrows():
                meet = _regime_meet(
                    row=r,
                    tf=tf,
                    tv=tv,
                    fluid_time=r[fluid_col],
                    vaso_time=r["vaso_time"],
                    index_time=r["index_time"],
                )
                if meet is None:
                    continue
                clones.append(
                    {
                        "fluid_def": fluid_def,
                        "tf": tf,
                        "tv": tv,
                        "INWARD_VISIT_ID": r["INWARD_VISIT_ID"],
                        "meet": int(meet),
                        "death": int(r["death_in_hospital_proxy"]),
                        **{c: r.get(c) for c in cov_cols},
                    }
                )
        cd = pd.DataFrame(clones)
        if cd.empty:
            return {"ok": False, "reason": "empty clone dataset"}
        cd.to_csv(out_dir / f"clone_dataset_{fluid_def}.csv", index=False)

        results = []
        for (tf, tv), g in cd.groupby(["tf", "tv"]):
            g = g.copy()
            # censoring indicator: censored if not meet
            cens = (g["meet"] == 0).astype(int).to_numpy()
            if cens.mean() in [0.0, 1.0]:
                continue

            X = g[cov_cols].to_numpy()
            imp = SimpleImputer(strategy="median")
            X = imp.fit_transform(X)
            model = LogisticRegression(max_iter=4000)
            model.fit(X, cens)
            p_cens = model.predict_proba(X)[:, 1]
            p_cens = np.clip(p_cens, 1e-4, 1 - 1e-4)
            p_bar = float(cens.mean())
            # stabilized weight for "not censored" individuals
            w = np.where(cens == 1, p_bar / p_cens, (1 - p_bar) / (1 - p_cens))
            # keep only not censored (meet==1)
            keep = (g["meet"] == 1).to_numpy()
            # 6h 方案在本地数据里 meet 可能很少；v3 初版先允许较小样本输出（并在结果里显式给出 n_meet）
            if keep.sum() < int(cfg_trial.min_meet):
                continue
            ww = w[keep]
            yy = g["death"].to_numpy()[keep]
            risk = float((ww * yy).sum() / ww.sum())

            # naive (unweighted) for reference
            risk_naive = float(g.loc[g["meet"] == 1, "death"].mean())
            results.append(
                {
                    "tf": int(tf),
                    "tv": int(tv),
                    "n": int(len(g)),
                    "n_meet": int(keep.sum()),
                    "risk_weighted": risk,
                    "risk_naive_meet": risk_naive,
                }
            )

        out = {"ok": True, "fluid_def": fluid_def, "results": results}
        write_json(out, out_dir / f"v3_ccw_{fluid_def}.json")
        return out

    out1 = run_one_fluid("crystalloid_only", "fluid_time_crystalloid")
    out2 = run_one_fluid("crystalloid_plus_albumin", "fluid_time_plus_albumin")

    write_json({"ok": True, "sets": [out1, out2]}, out_dir / "v3_summary.json")

