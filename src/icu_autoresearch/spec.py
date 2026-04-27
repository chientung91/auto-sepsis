from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

import pandas as pd
from pydantic import BaseModel, Field


class TableSpec(BaseModel):
    name: str
    file: str
    sheet: Optional[str] = None
    keys: List[str] = Field(default_factory=list)
    time_cols: List[str] = Field(default_factory=list)
    pii_cols: List[str] = Field(default_factory=list)


class DataSpec(BaseModel):
    data_dir: str = "final_data"
    tables: List[TableSpec]


class CohortSpec(BaseModel):
    index_time: Literal["IN_TIME"] = "IN_TIME"
    require_icu: bool = True
    include_icu_status_values: List[int] = Field(default_factory=lambda: [1])


class OutcomeSpec(BaseModel):
    # 先占位：后续可扩展为 28 天死亡/ICU 死亡/住院死亡/器官功能恶化等
    name: str = "placeholder"
    type: Literal["placeholder"] = "placeholder"


class StudySpec(BaseModel):
    project_name: str = "icu-local-study"
    topic: str
    data: DataSpec
    cohort: CohortSpec = Field(default_factory=CohortSpec)
    outcome: OutcomeSpec = Field(default_factory=OutcomeSpec)
    random_seed: int = 42


def _read_header(path: Path, sheet: Optional[str]) -> List[str]:
    xls = pd.ExcelFile(path)
    s = sheet or xls.sheet_names[0]
    df = pd.read_excel(path, sheet_name=s, nrows=1)
    return [str(c) for c in df.columns]


def validate_study_spec(spec: StudySpec, base_dir: Path) -> Dict[str, Any]:
    """
    强校验（面向本地数据）：
    - 文件存在
    - sheet 存在
    - keys/time_cols/pii_cols 都必须在表头里
    - 至少存在一个“入院/入科表”（包含 IN_TIME/OUT_TIME）
    """
    errors: List[str] = []
    warnings: List[str] = []

    data_dir = (base_dir / spec.data.data_dir).resolve()
    if not data_dir.exists():
        errors.append(f"data_dir 不存在: {data_dir}")
        return {"ok": False, "errors": errors, "warnings": warnings}

    inward_ok = False
    for t in spec.data.tables:
        f = data_dir / t.file
        if not f.exists():
            errors.append(f"表文件不存在: {t.name} -> {f}")
            continue

        try:
            xls = pd.ExcelFile(f)
        except Exception as e:
            errors.append(f"无法读取 xlsx: {t.name} -> {f} ({e})")
            continue

        sheet = t.sheet or xls.sheet_names[0]
        if sheet not in xls.sheet_names:
            errors.append(f"sheet 不存在: {t.name} -> {sheet} (可选: {xls.sheet_names})")
            continue

        cols = _read_header(f, sheet)
        for c in t.keys:
            if c not in cols:
                errors.append(f"keys 字段不存在: {t.name}.{c}")
        for c in t.time_cols:
            if c not in cols:
                errors.append(f"time_cols 字段不存在: {t.name}.{c}")
        for c in t.pii_cols:
            if c not in cols:
                errors.append(f"pii_cols 字段不存在: {t.name}.{c}")

        if {"IN_TIME", "OUT_TIME"}.issubset(set(cols)):
            inward_ok = True

        # 轻量 PII 提醒
        if any("NAME" in c.upper() or "姓名" in c for c in cols) and not t.pii_cols:
            warnings.append(f"表 {t.name} 可能包含姓名字段，但未在 pii_cols 标注")

    if spec.cohort.index_time != "IN_TIME":
        warnings.append("当前仅支持 index_time=IN_TIME（骨架版）；后续可扩展")

    if spec.cohort.require_icu and not inward_ok:
        errors.append("未检测到包含 IN_TIME/OUT_TIME 的入院/入科表，无法定义 index_time")

    return {"ok": len(errors) == 0, "errors": errors, "warnings": warnings}

