from __future__ import annotations
import json, re, zipfile
from pathlib import Path
from datetime import datetime, timezone

TRACKING_FIELDS = {
    "name", "parent", "parentfield", "parenttype", "idx", "creation",
    "modified", "modified_by", "owner", "docstatus"
}

def parse_json(value, label):
    if isinstance(value, (dict, list)):
        return value
    if not value:
        return {}
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{label} is not valid JSON: {exc}") from exc

def clean_child(row):
    return {k: v for k, v in row.items() if k not in TRACKING_FIELDS}

def write_json(path: Path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

def safe_id(value):
    return re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-") or "run"

def timestamp_utc():
    """Return a filesystem-safe, sortable UTC timestamp with microsecond precision."""
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")

def build_package(out_dir: Path, crm_assessment: dict, exclusions: list | None, categories: list):
    out_dir.mkdir(parents=True, exist_ok=False)
    # The CRM-generated contract is preserved as supplied; the CLI does not author it.
    assessment = dict(crm_assessment)
    # Preserve CRM child-row identity, metadata, and embedded lookup mappings.
    assessment["assessment_questions"] = assessment.get("assessment_questions") or []
    assessment["lookup_sources"] = assessment.get("lookup_sources") or []
    write_json(out_dir / "crm_assessment.json", assessment)
    if exclusions is not None:
        write_json(out_dir / "organization_exclusion.json", {"organizations": exclusions})
    write_json(out_dir / "assessment_categories.json", {"categories": categories})
    return out_dir

def zip_package(folder: Path, zip_path: Path):
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(folder.iterdir()):
            if p.is_file():
                z.write(p, p.name)
    return zip_path
