from __future__ import annotations
import hashlib, json, os, tempfile, zipfile
from datetime import datetime, timezone
from pathlib import Path
from .contract import load_contract, prepared_candidate_indices, result_assessment_id, validate_result

PACKAGE_ARTIFACTS = ("crm_assessment.json", "organization_exclusion.json", "assessment_categories.json")


def package_hashes(package_dir: Path):
    package_dir = Path(package_dir)
    present = {path.name for path in package_dir.iterdir() if path.is_file()}
    assessment_path = package_dir / "crm_assessment.json"
    if not assessment_path.is_file():
        raise ValueError("Prepared package is missing crm_assessment.json.")
    assessment = json.loads(assessment_path.read_text(encoding="utf-8"))
    config = assessment.get("abm_configuration") or {}
    lead_package = assessment.get("document_type") == "CRM Lead"
    package_only_lead = lead_package and bool(int(config.get("lead_package_only") or 0))
    required = {"crm_assessment.json", "assessment_categories.json"}
    allowed = (required | {"organization_exclusion.json"}) if lead_package else set(PACKAGE_ARTIFACTS)
    valid_sets = {frozenset(allowed), frozenset(required)} if lead_package else {frozenset(allowed)}
    if frozenset(present) not in valid_sets:
        expected = [sorted(required), sorted(allowed)] if lead_package else sorted(allowed)
        raise ValueError(f"Prepared package files changed; expected exactly {expected}, found {sorted(present)}.")
    unexpected_directories = {path.name for path in package_dir.iterdir() if path.is_dir()} - {"collected"}
    if unexpected_directories:
        raise ValueError(f"Unexpected prepared package directories: {sorted(unexpected_directories)}.")
    hashes = {}
    for filename in sorted(present):
        path = package_dir / filename
        if not path.is_file():
            raise ValueError(f"Prepared package is missing {filename}.")
        hashes[filename] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes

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
    try:
        prepared_package_hashes = package_hashes(package_dir)
        crm_assessment = json.loads((package_dir / "crm_assessment.json").read_text(encoding="utf-8"))
        result = read_result(result_path)
        contract = load_contract(crm_assessment)
        categories = json.loads((package_dir / "assessment_categories.json").read_text(encoding="utf-8"))
        validation = validate_result(
            result, contract, crm_assessment,
            category_values={r.get("category_name") for r in categories.get("categories", []) if r.get("category_name")},
        )
        prepared_id = crm_assessment.get("name")
        if crm_assessment.get("document_type") == "CRM Product":
            expected_ids = {row.get("name") for row in crm_assessment.get("prepared_assessments", [])}
            result_ids = {result_assessment_id(item) for item in result.get("assessments", [])}
            if not expected_ids:
                expected_ids = {prepared_id}
            if result_ids != expected_ids:
                raise ValueError("Product results do not exactly map to the prepared CRM Assessment IDs.")
            mapped_candidates = list(range(len(result.get("assessments", []))))
            mapping_type = "prepared_crm_assessment_id"
        else:
            mapped_candidates = prepared_candidate_indices(result, crm_assessment)
            config = crm_assessment.get("abm_configuration") or {}
            package_only_lead = (crm_assessment.get("document_type") == "CRM Lead"
                                 and bool(int(config.get("lead_package_only") or 0)))
            if package_only_lead:
                if mapped_candidates:
                    raise ValueError("Package-only Lead preparation has no existing CRM Assessment to route to.")
                if any(result_assessment_id(item) for item in result.get("assessments", [])):
                    raise ValueError("Package-only Lead results must not contain crm_assessment_id values.")
                mapping_type = "package_only_new_lead_assessments"
            elif len(mapped_candidates) > 1:
                raise ValueError(f"Multiple result candidates claim prepared CRM Assessment {prepared_id}.")
            elif crm_assessment.get("document_type") == "CRM Lead" and len(mapped_candidates) != 1:
                raise ValueError("Lead results must identify exactly one candidate with the prepared crm_assessment_id.")
            else:
                unknown_ids = [result_assessment_id(item) for item in result.get("assessments", [])
                               if result_assessment_id(item) and result_assessment_id(item) != prepared_id]
                if unknown_ids:
                    raise ValueError(f"Result contains CRM Assessment IDs not present in this package: {unknown_ids}.")
                mapping_type = "prepared_assessment_document" if (
                    mapped_candidates and result_assessment_id(result["assessments"][mapped_candidates[0]]) != prepared_id
                ) else ("explicit_id" if mapped_candidates else "missing_explicit_id")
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
        "prepared_candidate_index": mapped_candidates[0] if mapped_candidates else None,
        "prepared_candidate_mapping": mapping_type,
        "package_artifact_sha256": prepared_package_hashes,
        "validated_at": datetime.now(timezone.utc).isoformat(),
        **validation,
        "crm_writeback_performed": False,
        "note": "Validated and staged only; no CRM write was performed.",
    }
    report_path.write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8"
    )
    return report
