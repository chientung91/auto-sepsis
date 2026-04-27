from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd

from .utils import sha256_paths, write_json


@dataclass(frozen=True)
class TableProfile:
    file: str
    sheet: str
    n_rows_preview: int
    columns: List[str]
    key_candidates: List[str]
    time_candidates: List[str]
    missing_rate_preview: Dict[str, float]


def _guess_key_candidates(cols: List[str]) -> List[str]:
    # 基于你这批数据的现实字段命名做启发式：
    # INWARD_VISIT_ID / INPATIENT_VISIT_ID / PATIENT_ID + 某些表还有 ID(检验单号/uuid)
    priority = [
        "INWARD_VISIT_ID",
        "INPATIENT_VISIT_ID",
        "PATIENT_ID",
        "ID",
        "ORDER_NO",
        "TEST_NO",
    ]
    out = [c for c in priority if c in cols]
    for c in cols:
        cl = c.lower()
        if c not in out and (cl.endswith("_id") or "visit" in cl):
            out.append(c)
    return out[:12]


def _guess_time_candidates(cols: List[str]) -> List[str]:
    priority = [
        "TIME_POINT",
        "EMR_TIME",
        "IN_TIME",
        "OUT_TIME",
        "ENTER_TIME",
        "START_TIME",
        "STOP_TIME",
        "LAB_RESULT_TIME",
        "REQUESTED_DATE_TIME",
        "SPECIMEN_SAMPLE_TIME",
        "SPECIMEN_RECEIVED_TIME",
        "SPECIMEN_EXECUTE_TIME",
        "CREATE_TIME",
        "MODIFY_TIME",
        "INSERT_TIME",
        "QUERY_TIME",
    ]
    out = [c for c in priority if c in cols]
    for c in cols:
        cl = c.lower()
        if c not in out and ("time" in cl or "date" in cl):
            out.append(c)
    return out[:20]


def profile_data_dir(data_dir: Path, out_dir: Path, nrows: int = 200) -> Dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    xlsx_files = sorted(data_dir.glob("*.xlsx"))
    manifest = {
        "data_dir": data_dir.as_posix(),
        "file_sha256": sha256_paths(xlsx_files),
        "tables": [],
    }

    profiles: List[Dict[str, Any]] = []
    for f in xlsx_files:
        xls = pd.ExcelFile(f)
        sheet = xls.sheet_names[0]
        df = pd.read_excel(f, sheet_name=sheet, nrows=nrows)
        cols = [str(c) for c in df.columns]
        key_cand = _guess_key_candidates(cols)
        time_cand = _guess_time_candidates(cols)
        miss = {c: float(df[c].isna().mean()) for c in cols}
        tp = TableProfile(
            file=f.name,
            sheet=sheet,
            n_rows_preview=min(nrows, len(df)),
            columns=cols,
            key_candidates=key_cand,
            time_candidates=time_cand,
            missing_rate_preview=miss,
        )
        profiles.append(tp.__dict__)
        manifest["tables"].append({"file": f.name, "sheet": sheet})

    write_json(manifest, out_dir / "manifest.json")
    write_json({"profiles": profiles}, out_dir / "tables.profile.json")
    return {"manifest": manifest, "profiles": profiles}

