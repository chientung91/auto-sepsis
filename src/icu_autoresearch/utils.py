from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, Iterable, Tuple


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            b = f.read(chunk_size)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def sha256_paths(paths: Iterable[Path]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for p in sorted(paths, key=lambda x: x.as_posix()):
        out[p.as_posix()] = sha256_file(p)
    return out


def write_json(obj: Any, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def now_run_id() -> str:
    # 时间戳 + 8 位哈希，便于排序与去重
    import datetime

    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    h = hashlib.sha256(ts.encode("utf-8")).hexdigest()[:8]
    return f"run-{ts}-{h}"

