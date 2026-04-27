from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score
from sklearn.model_selection import StratifiedKFold, cross_val_predict
from sklearn.pipeline import Pipeline

from .utils import write_json


SEPSIS_TERMS = [
    r"脓毒",
    r"败血",
    r"\bsepsis\b",
    r"感染性休克",
    r"脓毒性休克",
]

ABX_TERMS = [
    # 常见中文抗菌药片段（尽量宽松；后续可用药品字典增强）
    "头孢",
    "哌拉西林",
    "他唑巴坦",
    "美罗培南",
    "亚胺培南",
    "万古霉素",
    "利奈唑胺",
    "左氧氟沙星",
    "莫西沙星",
    "阿奇霉素",
    "氟康唑",
    "伏立康唑",
    "两性霉素",
    "替加环素",
    "阿米卡星",
    "庆大霉素",
    "抗生素",
]

CULTURE_TERMS = [
    "血培养",
    "痰培养",
    "尿培养",
    "培养",
]


@dataclass(frozen=True)
class MisDxConfig:
    feature_window_hours: int = 24
    diagnosis_window_hours: int = 48

    # 规则参考标准阈值（v1：可解释、可落地；后续再升级为更严格的 Sepsis-3 / SOFA）
    lactate_name_patterns: Tuple[str, ...] = ("Lac", "乳酸")
    lactate_threshold: float = 2.0
    map_threshold: float = 65.0
    abx_terms: Tuple[str, ...] = tuple(ABX_TERMS)
    culture_terms: Tuple[str, ...] = tuple(CULTURE_TERMS)
    sepsis_terms: Tuple[str, ...] = tuple(SEPSIS_TERMS)

    @staticmethod
    def from_guidance(g: Dict[str, Any]) -> "MisDxConfig":
        """
        guide.yaml:
          sepsis_misdx:
            feature_window_hours: 24
            diagnosis_window_hours: 48
            lactate_threshold: 2.0
            map_threshold: 65
            abx_terms: [...]
            culture_terms: [...]
            sepsis_terms: [...]
        """
        sd = (g or {}).get("sepsis_misdx", {}) if isinstance(g, dict) else {}
        if not isinstance(sd, dict):
            return MisDxConfig()
        base = MisDxConfig()

        def tup(name: str, default: Tuple[str, ...]) -> Tuple[str, ...]:
            v = sd.get(name)
            if isinstance(v, list) and v:
                return tuple(str(x) for x in v)
            return default

        return MisDxConfig(
            feature_window_hours=int(sd.get("feature_window_hours", base.feature_window_hours)),
            diagnosis_window_hours=int(sd.get("diagnosis_window_hours", base.diagnosis_window_hours)),
            lactate_name_patterns=tuple(base.lactate_name_patterns),
            lactate_threshold=float(sd.get("lactate_threshold", base.lactate_threshold)),
            map_threshold=float(sd.get("map_threshold", base.map_threshold)),
            abx_terms=tup("abx_terms", base.abx_terms),
            culture_terms=tup("culture_terms", base.culture_terms),
            sepsis_terms=tup("sepsis_terms", base.sepsis_terms),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "feature_window_hours": self.feature_window_hours,
            "diagnosis_window_hours": self.diagnosis_window_hours,
            "lactate_name_patterns": list(self.lactate_name_patterns),
            "lactate_threshold": self.lactate_threshold,
            "map_threshold": self.map_threshold,
            "abx_terms": list(self.abx_terms),
            "culture_terms": list(self.culture_terms),
            "sepsis_terms": list(self.sepsis_terms),
        }


def _contains_terms(text: str, patterns: Iterable[str]) -> bool:
    t = str(text)
    for p in patterns:
        if re.search(p, t, flags=re.IGNORECASE):
            return True
    return False


def _to_datetime(s: pd.Series) -> pd.Series:
    return pd.to_datetime(s, errors="coerce")


def _to_float(x: Any) -> Optional[float]:
    if x is None or (isinstance(x, float) and np.isnan(x)):
        return None
    if isinstance(x, (int, float, np.integer, np.floating)):
        return float(x)
    s = str(x).strip()
    if not s:
        return None
    m = re.search(r"(-?\d+(\.\d+)?)", s)
    if not m:
        return None
    try:
        return float(m.group(1))
    except Exception:
        return None


def _compute_map(sys: Optional[float], dia: Optional[float]) -> Optional[float]:
    if sys is None or dia is None:
        return None
    return (sys + 2 * dia) / 3.0


def _agg_vitals(sign: pd.DataFrame) -> Dict[str, Optional[float]]:
    """
    sign columns: SIGN_NAME, VALUE
    """
    def pick(name: str) -> pd.Series:
        s = sign.loc[sign["SIGN_NAME"] == name, "VALUE"]
        return s

    hr = pick("心率").map(_to_float)
    rr = pick("呼吸频率").map(_to_float)
    spo2 = pick("脉搏血氧饱和度").map(_to_float)
    temp = pick("体温").map(_to_float)

    ibp_sys = pick("有创收缩压").map(_to_float)
    ibp_dia = pick("有创舒张压").map(_to_float)
    nibp_sys = pick("无创收缩压").map(_to_float)
    nibp_dia = pick("无创舒张压").map(_to_float)

    maps: List[float] = []
    for a, b in zip(ibp_sys.tolist(), ibp_dia.tolist()):
        m = _compute_map(a, b)
        if m is not None:
            maps.append(m)
    for a, b in zip(nibp_sys.tolist(), nibp_dia.tolist()):
        m = _compute_map(a, b)
        if m is not None:
            maps.append(m)

    out = {
        "hr_max": float(np.nanmax(hr)) if hr.notna().any() else None,
        "rr_max": float(np.nanmax(rr)) if rr.notna().any() else None,
        "spo2_min": float(np.nanmin(spo2)) if spo2.notna().any() else None,
        "temp_max": float(np.nanmax(temp)) if temp.notna().any() else None,
        "map_min": float(np.min(maps)) if maps else None,
    }
    return out


def _agg_labs(lab_result: pd.DataFrame, cfg: MisDxConfig) -> Dict[str, Optional[float]]:
    """
    lab_result columns: REPORT_ITEM_NAME, RESULT, UNIT
    """
    names = lab_result["REPORT_ITEM_NAME"].astype(str)
    res = lab_result["RESULT"].map(_to_float)

    lact = None
    mask = np.zeros(len(lab_result), dtype=bool)
    for pat in cfg.lactate_name_patterns:
        mask |= names.str.contains(pat, case=False, na=False).to_numpy()
    if mask.any():
        v = res[mask]
        if v.notna().any():
            lact = float(np.nanmax(v))

    # 可扩展：肌酐/血小板/胆红素等（需要确认你表里的 item 命名）
    out = {
        "lactate_max": lact,
    }
    return out


def _infection_proxy(order: pd.DataFrame, cfg: MisDxConfig | None = None) -> bool:
    if order.empty:
        return False
    s = order["ORDER_TEXT"].astype(str)
    abx = (cfg.abx_terms if cfg is not None else ABX_TERMS)
    cul = (cfg.culture_terms if cfg is not None else CULTURE_TERMS)
    return bool(
        s.apply(lambda x: _contains_terms(x, abx) or _contains_terms(x, cul)).any()
    )


def _diagnosed_proxy(
    diagnose: pd.DataFrame, emr: pd.DataFrame, nursing: pd.DataFrame, cfg: MisDxConfig | None = None
) -> bool:
    frames = []
    if not diagnose.empty and "CONTENT" in diagnose.columns:
        frames.append(diagnose["CONTENT"].astype(str))
    if not emr.empty:
        for c in ["ARTICLE_NAME", "PARAGRAPH_CONTENT"]:
            if c in emr.columns:
                frames.append(emr[c].astype(str))
    if not nursing.empty and "CONTENT" in nursing.columns:
        frames.append(nursing["CONTENT"].astype(str))
    if not frames:
        return False
    all_text = pd.concat(frames, ignore_index=True)
    terms = (cfg.sepsis_terms if cfg is not None else SEPSIS_TERMS)
    return bool(all_text.apply(lambda x: _contains_terms(x, terms)).any())


def build_dataset(data_dir: Path, cfg: MisDxConfig) -> pd.DataFrame:
    inward = pd.read_excel(data_dir / "v_qh_patient_inward.xlsx", sheet_name="Sheet1")
    inward["IN_TIME"] = _to_datetime(inward["IN_TIME"])
    inward["OUT_TIME"] = _to_datetime(inward["OUT_TIME"])
    inward = inward.dropna(subset=["INWARD_VISIT_ID", "IN_TIME"]).copy()
    # 关键：同一次入科（INWARD_VISIT_ID）在原始表里会重复出现，必须去重，否则分母被重复计数
    inward = inward.sort_values("IN_TIME").drop_duplicates(subset=["INWARD_VISIT_ID"], keep="first")

    sign = pd.read_excel(data_dir / "v_qh_patient_sign.xlsx", sheet_name="Sheet1")
    sign["TIME_POINT"] = _to_datetime(sign["TIME_POINT"])

    lab_result = pd.read_excel(data_dir / "v_qh_patient_lab_result.xlsx", sheet_name="Sheet1")
    lab_result["LAB_RESULT_TIME"] = _to_datetime(lab_result["LAB_RESULT_TIME"])

    order = pd.read_excel(data_dir / "v_qh_patient_order.xlsx", sheet_name="Sheet1")
    for c in ["ENTER_TIME", "START_TIME", "STOP_TIME"]:
        if c in order.columns:
            order[c] = _to_datetime(order[c])

    emr = pd.read_excel(data_dir / "v_qh_patient_emr.xlsx", sheet_name="Sheet1")
    emr["EMR_TIME"] = _to_datetime(emr["EMR_TIME"])

    diagnose = pd.read_excel(data_dir / "v_patient_emr_diagnose.xlsx", sheet_name="SQL Results")
    diagnose["TIME_POINT"] = _to_datetime(diagnose["TIME_POINT"])
    diagnose_vids = set(diagnose["INWARD_VISIT_ID"].dropna().tolist())

    nursing = pd.read_excel(data_dir / "v_qh_patient_nursing_meno.xlsx", sheet_name="SQL Results")
    nursing["TIME_POINT"] = _to_datetime(nursing["TIME_POINT"])

    rows: List[Dict[str, Any]] = []
    for _, r in inward.iterrows():
        vid = r["INWARD_VISIT_ID"]
        t0 = r["IN_TIME"]
        if pd.isna(t0):
            continue
        t_feat_end = t0 + pd.Timedelta(hours=cfg.feature_window_hours)
        t_dx_end = t0 + pd.Timedelta(hours=cfg.diagnosis_window_hours)

        s_sub = sign[(sign["INWARD_VISIT_ID"] == vid) & (sign["TIME_POINT"] >= t0) & (sign["TIME_POINT"] <= t_feat_end)]
        l_sub = lab_result[(lab_result["INWARD_VISIT_ID"] == vid) & (lab_result["LAB_RESULT_TIME"] >= t0) & (lab_result["LAB_RESULT_TIME"] <= t_feat_end)]
        o_sub = order[(order["INWARD_VISIT_ID"] == vid) & (order["ENTER_TIME"] >= (t0 - pd.Timedelta(hours=6))) & (order["ENTER_TIME"] <= t_feat_end)]
        d_sub = diagnose[(diagnose["INWARD_VISIT_ID"] == vid) & (diagnose["TIME_POINT"] >= t0) & (diagnose["TIME_POINT"] <= t_dx_end)]
        e_sub = emr[(emr["INWARD_VISIT_ID"] == vid) & (emr["EMR_TIME"] >= t0) & (emr["EMR_TIME"] <= t_dx_end)]
        n_sub = nursing[(nursing["INWARD_VISIT_ID"] == vid) & (nursing["TIME_POINT"] >= t0) & (nursing["TIME_POINT"] <= t_dx_end)]

        vit = _agg_vitals(s_sub) if not s_sub.empty else {"hr_max": None, "rr_max": None, "spo2_min": None, "temp_max": None, "map_min": None}
        lab = _agg_labs(l_sub, cfg) if not l_sub.empty else {"lactate_max": None}

        infection = _infection_proxy(o_sub, cfg=cfg)
        diagnosed = _diagnosed_proxy(d_sub, e_sub, n_sub, cfg=cfg)
        has_diagnose_record = int(vid in diagnose_vids)

        # 规则参考标准：疑似感染 +（乳酸升高 或 低灌注/低血压）
        lact_ok = (lab["lactate_max"] is not None) and (lab["lactate_max"] >= cfg.lactate_threshold)
        map_ok = (vit["map_min"] is not None) and (vit["map_min"] < cfg.map_threshold)
        true_sepsis = bool(infection and (lact_ok or map_ok))

        rows.append(
            {
                "INWARD_VISIT_ID": vid,
                "IN_TIME": t0,
                "true_sepsis_rule": int(true_sepsis),
                "diagnosed_text": int(diagnosed),
                "has_diagnose_record": has_diagnose_record,
                "infection_proxy": int(infection),
                "lactate_max": lab["lactate_max"],
                "map_min": vit["map_min"],
                "hr_max": vit["hr_max"],
                "rr_max": vit["rr_max"],
                "spo2_min": vit["spo2_min"],
                "temp_max": vit["temp_max"],
            }
        )

    df = pd.DataFrame(rows)
    if df.empty:
        return df

    df["missed"] = ((df["true_sepsis_rule"] == 1) & (df["diagnosed_text"] == 0)).astype(int)
    df["wrong"] = ((df["true_sepsis_rule"] == 0) & (df["diagnosed_text"] == 1)).astype(int)
    return df


def compute_rates(df: pd.DataFrame) -> Dict[str, Any]:
    n_all = int(len(df))
    n_true = int((df["true_sepsis_rule"] == 1).sum())
    n_dx = int((df["diagnosed_text"] == 1).sum())
    n_missed = int(df["missed"].sum())
    n_wrong = int(df["wrong"].sum())
    rates = {
        "n_all": n_all,
        "n_true_sepsis_rule": n_true,
        "n_diagnosed_text": n_dx,
        "n_missed": n_missed,
        "n_wrong": n_wrong,
        "miss_rate_among_true": (n_missed / n_true) if n_true else None,
        "wrong_rate_among_dx": (n_wrong / n_dx) if n_dx else None,
        "miss_rate_overall": (n_missed / n_all) if n_all else None,
        "wrong_rate_overall": (n_wrong / n_all) if n_all else None,
    }
    return rates


def compute_rates_with_denominators(df: pd.DataFrame) -> Dict[str, Any]:
    """
    输出两套口径：
    - primary: 仅包含有诊断记录的入科（has_diagnose_record==1）
    - overall: 全入科（已按 INWARD_VISIT_ID 去重）
    """
    overall = compute_rates(df)
    if "has_diagnose_record" in df.columns:
        primary_df = df[df["has_diagnose_record"] == 1].copy()
    else:
        primary_df = df.copy()
    primary = compute_rates(primary_df)
    return {
        "primary_denominator": "has_diagnose_record==1",
        "primary": primary,
        "overall_denominator": "all_unique_inward_visit",
        "overall": overall,
    }


def train_baseline_models(df: pd.DataFrame, out_dir: Path) -> Dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    features = ["lactate_max", "map_min", "hr_max", "rr_max", "spo2_min", "temp_max"]

    metrics: Dict[str, Any] = {}

    def fit_eval(task: str, mask: pd.Series, y_col: str) -> None:
        sub = df.loc[mask].copy()
        if sub.empty:
            metrics[task] = {"ok": False, "reason": "empty subset"}
            return
        y = sub[y_col].astype(int).to_numpy()
        X = sub[features]
        if len(np.unique(y)) < 2:
            metrics[task] = {"ok": False, "reason": "label has <2 classes", "n": int(len(sub))}
            return

        pipe = Pipeline(
            steps=[
                ("imp", SimpleImputer(strategy="median")),
                ("lr", LogisticRegression(max_iter=2000, class_weight="balanced")),
            ]
        )
        cv = StratifiedKFold(n_splits=5, shuffle=True, random_state=42)
        p = cross_val_predict(pipe, X, y, cv=cv, method="predict_proba")[:, 1]
        auc = float(roc_auc_score(y, p))
        metrics[task] = {"ok": True, "auc": auc, "n": int(len(sub)), "pos": int(y.sum())}

        # 训练全量模型并保存系数（可解释）
        pipe.fit(X, y)
        coef = pipe.named_steps["lr"].coef_[0].tolist()
        intercept = float(pipe.named_steps["lr"].intercept_[0])
        write_json(
            {"features": features, "coef": coef, "intercept": intercept},
            out_dir / f"model_{task}_logreg.json",
        )

    # 漏诊模型：只在 true_sepsis_rule=1 的人群里预测 missed
    fit_eval("missed", mask=(df["true_sepsis_rule"] == 1), y_col="missed")
    # 误诊模型：只在 diagnosed_text=1 的人群里预测 wrong
    fit_eval("wrong", mask=(df["diagnosed_text"] == 1), y_col="wrong")

    write_json(metrics, out_dir / "model_metrics.json")
    return metrics


def run_sepsis_misdx_study(run_dir: Path, data_dir: Path, guidance: Dict[str, Any] | None = None) -> None:
    cfg = MisDxConfig.from_guidance(guidance or {})
    reports = run_dir / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    out_dir = run_dir / "results" / "sepsis_misdx"
    out_dir.mkdir(parents=True, exist_ok=True)

    df = build_dataset(data_dir=data_dir, cfg=cfg)
    if df.empty:
        write_json({"ok": False, "reason": "empty dataset"}, out_dir / "rates.json")
        return

    df.to_csv(out_dir / "dataset.csv", index=False)
    rates = compute_rates_with_denominators(df)
    write_json(rates, out_dir / "rates.json")
    metrics = train_baseline_models(df, out_dir=out_dir)

    # 生成可审计报告片段（数字来自 rates.json）
    paper_path = reports / "paper_draft.md"
    base = paper_path.read_text(encoding="utf-8") if paper_path.exists() else ""
    appendix = f"""

## 4 脓毒症漏诊与误诊（本地数据，规则参考标准 v1）

### 4.1 标签定义（v1）
- **规则参考标准（true_sepsis_rule）**：入 ICU 后 {cfg.feature_window_hours}h 内满足“疑似感染（医嘱文本包含抗菌药/培养等关键词）”且（乳酸 (>= {cfg.lactate_threshold}) 或 MAP (< {cfg.map_threshold})）。
- **临床诊断（diagnosed_text）**：入 ICU 后 {cfg.diagnosis_window_hours}h 内，在诊断/病历/护理文本中出现“脓毒/败血/sepsis/感染性休克/脓毒性休克”等关键词。

### 4.2 漏诊率与误诊率（主口径：有诊断记录）
- 总样本数：{rates['primary']['n_all']}
- 规则参考标准阳性：{rates['primary']['n_true_sepsis_rule']}
- 文本诊断阳性：{rates['primary']['n_diagnosed_text']}
- 漏诊（规则阳性但未被文本诊断）：{rates['primary']['n_missed']}；**漏诊率（在规则阳性中）**：{rates['primary']['miss_rate_among_true']}
- 误诊（文本诊断阳性但规则阴性）：{rates['primary']['n_wrong']}；**误诊率（在文本诊断中）**：{rates['primary']['wrong_rate_among_dx']}

### 4.2b 敏感性分析（全入科口径）
- 总样本数：{rates['overall']['n_all']}
- 漏诊率（在规则阳性中）：{rates['overall']['miss_rate_among_true']}
- 误诊率（在文本诊断中）：{rates['overall']['wrong_rate_among_dx']}

### 4.3 基线模型（用于提示高风险漏诊/误诊）
使用入 ICU 后 {cfg.feature_window_hours}h 的生命体征与乳酸等简化特征训练逻辑回归：
- 漏诊预测（限定规则阳性人群）：{metrics.get('missed')}
- 误诊预测（限定文本诊断阳性人群）：{metrics.get('wrong')}

（以上所有数字均可追溯：`results/sepsis_misdx/rates.json` 与 `results/sepsis_misdx/model_metrics.json`）
"""
    paper_path.write_text(base + appendix, encoding="utf-8")

    # audit 绑定：把关键数字指向 rates.json
    audit_path = reports / "audit.json"
    if audit_path.exists():
        audit = json_load(audit_path)
    else:
        audit = {"policy": "no_fabrication", "numbers": [], "notes": []}

    audit["numbers"] = audit.get("numbers", [])
    # 主口径（有诊断）
    for k in [
        "n_all",
        "n_true_sepsis_rule",
        "n_diagnosed_text",
        "n_missed",
        "n_wrong",
        "miss_rate_among_true",
        "wrong_rate_among_dx",
    ]:
        audit["numbers"].append(
            {
                "name": f"sepsis_misdx.primary.{k}",
                "value": rates["primary"].get(k),
                "source": "results/sepsis_misdx/rates.json",
                "key": f"primary.{k}",
            }
        )
    # 敏感性：全入科
    for k in ["n_all", "miss_rate_among_true", "wrong_rate_among_dx"]:
        audit["numbers"].append(
            {
                "name": f"sepsis_misdx.overall.{k}",
                "value": rates["overall"].get(k),
                "source": "results/sepsis_misdx/rates.json",
                "key": f"overall.{k}",
            }
        )
    audit.setdefault("notes", []).append(
        "sepsis_misdx v1: 规则参考标准基于关键词+乳酸/MAP，仅用于本地数据初筛与流程验证；正式研究建议引入更严格的临床定义与人工抽样核对。"
    )
    write_json(audit, audit_path)


def json_load(path: Path) -> Dict[str, Any]:
    import json

    return json.loads(path.read_text(encoding="utf-8"))
