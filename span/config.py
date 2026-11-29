"""Settings: config.json (shared, in git) overlaid with config.local.json (your machine, not in git)."""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_config() -> dict:
    cfg: dict = {}
    for name in ("config.json", "config.local.json"):
        p = ROOT / name
        if p.exists():
            cfg.update(json.loads(p.read_text(encoding="utf-8")))
    return cfg


def raw_dir(cfg: dict | None = None, create: bool = False) -> Path:
    """Folder with SPAN files. Relative paths are relative to the project folder."""
    cfg = cfg if cfg is not None else load_config()
    d = Path(cfg.get("raw_dir") or "raw")
    d = d if d.is_absolute() else (ROOT / d).resolve()
    if create:
        d.mkdir(parents=True, exist_ok=True)
    return d
