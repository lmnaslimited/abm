
from __future__ import annotations

import os
import tomllib
from pathlib import Path


def load_config(path: str | None) -> dict:
    config_path = Path(
        path or os.getenv("ABM_CONFIG", "config/abm.toml")
    )

    if not config_path.exists():
        raise FileNotFoundError(
            f"Config not found: {config_path}. "
            "Copy config/abm.example.toml to config/abm.toml."
        )

    with config_path.open("rb") as f:
        cfg = tomllib.load(f)

    crm = cfg.setdefault("crm", {})
    crm.setdefault("fr_executable", "fr")
    crm.setdefault("timeout_seconds", 60)

    return cfg
