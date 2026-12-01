from __future__ import annotations
import hashlib, json, os, tempfile, zipfile
from datetime import datetime, timezone
from pathlib import Path
from .contract import load_contract, validate_result

def read_result(path: Path):
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as z:
            candidates = [n for n in z.namelist() if n.lower().endswith(".json")
                          and Path(n).name in {"result.json", "research_result.json"}]
            if len(candidates) != 1:
                raise ValueError("Result ZIP must contain exactly one result.json or research_result.json.")
            return json.loads(z.read(candidates[0]))
    return json.loads(path.read_text(encoding="utf-8"))

def collect(result_path: Path, package_dir: Path, out_dir: Path):
    out_dir = Path(out_dir)
    staged = out_dir / "validated_result.json"
    report_path = out_dir / "validation_report.json"
    crm_assessment = json.loads((package_dir / "crm_assessment.json").read_text(encoding="utf-8"))
    try:
        result = read_result(result_path)
        contract = load_contract(crm_assessment)
        categories = json.loads((package_dir / "assessment_categories.json").read_text(encoding="utf-8"))
        validation = validate_result(
            result, contract, crm_assessment,
            category_values={r.get("category_name") for r in categories.get("categories", []) if r.get("category_name")},
        )
    except Exception:
        staged.unlink(missing_ok=True)
        report_path.unlink(missing_ok=True)
        raise
    result_bytes = json.dumps(result, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
    result_hash = hashlib.sha256(result_bytes).hexdigest()
    out_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".validated_result.", dir=out_dir)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(result_bytes)
        os.replace(tmp_name, staged)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    report = {
        "status": "VALIDATED_AND_STAGED_NOT_IMPORTED",
        "result_sha256": result_hash,
        "prepared_assessment": crm_assessment.get("name"),
        "validated_at": datetime.now(timezone.utc).isoformat(),
        **validation,
        "crm_writeback_performed": False,
        "note": "Validated and staged only; no CRM write was performed.",
    }
    report_path.write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8"
    )
    return report
