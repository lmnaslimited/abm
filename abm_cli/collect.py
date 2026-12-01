from __future__ import annotations
import json, zipfile
from pathlib import Path
from .contract import load_contract, validate_result, enforce_qualification_limit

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
    crm_assessment = json.loads((package_dir / "crm_assessment.json").read_text(encoding="utf-8"))
    result = read_result(result_path)
    contract = load_contract(crm_assessment)
    validate_result(result, contract)
    enforce_qualification_limit(result, contract)
    out_dir.mkdir(parents=True, exist_ok=True)
    staged = out_dir / "validated_result.json"
    staged.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    report = {
        "status": "VALIDATED_AND_STAGED",
        "assessment_count": len(result["assessments"]),
        "lookup_source_proposals": len(result.get("assessment_lookup_source", [])),
        "crm_writeback_performed": False,
        "note": "Validated and staged only. Import is intentionally not attempted until CRM-specific field mappings and contract schema are verified."
    }
    (out_dir / "validation_report.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8"
    )
    return report
