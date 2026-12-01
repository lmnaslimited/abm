from __future__ import annotations

import hashlib
import json
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

from .collect import read_result
from .contract import AI_FIELDS, CONFIG_FIELDS, canonical_url, load_contract, validate_result


def _normalized(value):
    value = unicodedata.normalize("NFKC", value or "").casefold()
    return "".join(char for char in value if char.isalnum())


def _domain(value):
    value = value or ""
    host = urlsplit(value if "://" in value else "https://" + value).hostname or ""
    host = host.casefold().removeprefix("www.")
    return host


def _fields(meta):
    excluded = {"name", "owner", "creation", "modified", "modified_by", "docstatus", "idx"}
    return {f["fieldname"] for f in meta.get("fields", [])
            if f.get("fieldname") and not f.get("read_only") and not f.get("hidden")
            and f.get("fieldtype") not in {"Section Break", "Column Break", "Tab Break", "HTML", "Button"}
            and f["fieldname"] not in excluded}


def _fieldmap(meta):
    return {field.get("fieldname"): field for field in meta.get("fields", []) if field.get("fieldname")}


def _load_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _write_manifest(path, manifest):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _organization_match(api, doctype, doc, name_field, website_field):
    name = doc.get(name_field)
    for row in api.get_list(doctype, fields=["name", name_field, website_field],
                            filters=[[doctype, name_field, "=", name]], limit=100):
        if _normalized(row.get(name_field)) == _normalized(name):
            return row
    target_domain = _domain(doc.get(website_field, ""))
    if target_domain:
        rows = api.get_list(doctype, fields=["name", name_field, website_field], limit=1000)
        for row in rows:
            if target_domain and _domain(row.get(website_field, "")) == target_domain:
                return row
    return None


def _source_match(api, doctype, source):
    rows = api.get_list(doctype, fields=["name", "source_name", "url"],
                        filters=[[doctype, "source_name", "=", source["source_name"]]], limit=100)
    for row in rows:
        if _normalized(row.get("source_name")) == _normalized(source["source_name"]):
            return row
    start = 0
    while True:
        rows = api.get_list(doctype, fields=["name", "source_name", "url"], limit=500, start=start)
        for row in rows:
            if row.get("url") and canonical_url(row["url"]) == canonical_url(source["url"]):
                return row
        if len(rows) < 500:
            break
        start += len(rows)
    return None


def _confirm(package_dir: Path, api, *, apply=False):
    package_dir = Path(package_dir)
    collected = package_dir / "collected"
    staged_path, report_path = collected / "validated_result.json", collected / "validation_report.json"
    if not staged_path.is_file() or not report_path.is_file():
        raise ValueError("No validated staged result exists. Run collect first.")
    report = _load_json(report_path)
    if report.get("status") != "VALIDATED_AND_STAGED_NOT_IMPORTED":
        raise ValueError("The staged result does not have a valid collect status.")
    assessment = _load_json(package_dir / "crm_assessment.json")
    result = read_result(staged_path)
    contract = load_contract(assessment)
    categories = _load_json(package_dir / "assessment_categories.json")
    validation = validate_result(
        result, contract, assessment,
        category_values={r.get("category_name") for r in categories.get("categories", []) if r.get("category_name")},
    )
    raw = staged_path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if report.get("prepared_assessment") != assessment.get("name") or report.get("result_sha256") != digest:
        raise ValueError("Staged result hash or prepared assessment identity does not match its validation report.")
    if report.get("candidate_count") != validation["candidate_count"]:
        raise ValueError("Staged candidate count does not match the validation report.")

    doctypes = {"organization": "CRM Organization", "assessment": "CRM Assessment",
                "assessment_questions": "Assessment Questions", "source": "Assessment Lookup Source",
                "assessment_source_rows": "Assessment Lookup Sources", "territories": "Territories",
                "assessment_categories": "Assessment Categories"}
    live = {key: api.get_doc("DocType", value) for key, value in doctypes.items()}
    org_fields = _fields(live["organization"])
    source_fields = _fields(live["source"])
    question_fields = _fields(live["assessment_questions"])
    association_fields = _fields(live["assessment_source_rows"])
    assessment_fields = _fields(live["assessment"])
    source_meta = _fieldmap(live["source"])
    assessment_meta = _fieldmap(live["assessment"])
    if live["organization"].get("autoname") != "field:organization_name":
        raise ValueError("CRM Organization autoname metadata no longer matches the configured organization_name mapping.")
    if source_meta.get("applicable_territories", {}).get("options") != doctypes["territories"] or source_meta.get("applicable_assessment_categories", {}).get("options") != doctypes["assessment_categories"]:
        raise ValueError("Assessment Lookup Source association tables do not match live child DocType metadata.")
    if assessment_meta.get("assessment_questions", {}).get("options") != doctypes["assessment_questions"] or assessment_meta.get("lookup_sources", {}).get("options") != doctypes["assessment_source_rows"]:
        raise ValueError("CRM Assessment child tables do not match live DocType metadata.")
    if not {"territory"}.issubset(_fields(live["territories"])) or not {"assessment_category"}.issubset(_fields(live["assessment_categories"])):
        raise ValueError("Assessment Lookup Source child fields do not match live DocType metadata.")
    for i, item in enumerate(result["assessments"]):
        unknown = set(item["document"]) - org_fields
        if unknown:
            raise ValueError(f"Candidate {i + 1} has fields absent from writable CRM Organization metadata: {sorted(unknown)}")
        for qi, question in enumerate(item["assessment"]["assessment_questions"]):
            unknown_question = set(question) - question_fields
            if unknown_question:
                raise ValueError(f"Candidate {i + 1} question {qi + 1} has fields absent from writable Assessment Questions metadata: {sorted(unknown_question)}")
        unknown_assessment = set(item["assessment"]) - assessment_fields
        if unknown_assessment:
            raise ValueError(f"Candidate {i + 1} assessment has fields absent from writable CRM Assessment metadata: {sorted(unknown_assessment)}")
    source_allowed = source_fields | {"applicable_territories", "applicable_assessment_categories"}
    for i, src in enumerate(result["assessment_lookup_source"]):
        if set(src) - source_allowed:
            raise ValueError(f"Lookup source {i + 1} has fields absent from CRM metadata.")
        for row in src.get("applicable_territories", []):
            if set(row) - _fields(live["territories"]):
                raise ValueError(f"Lookup source {i + 1} territory row does not match live metadata.")
        for row in src.get("applicable_assessment_categories", []):
            if set(row) - _fields(live["assessment_categories"]):
                raise ValueError(f"Lookup source {i + 1} category row does not match live metadata.")
    if not {"lookup_source", "url"}.issubset(association_fields):
        raise ValueError("Assessment Lookup Sources fields do not match live DocType metadata.")

    manifest_path = collected / "import_manifest.json"
    manifest = _load_json(manifest_path) if manifest_path.exists() else {
        "prepared_assessment": assessment.get("name"), "result_sha256": digest,
        "status": "pending", "candidates": {}, "lookup_sources": {},
    }
    if manifest.get("prepared_assessment") != assessment.get("name") or manifest.get("result_sha256") != digest:
        raise ValueError("Import manifest conflicts with this prepared assessment or staged result.")
    was_completed = manifest.get("status") == "verified"

    name_field, website_field = "organization_name", "website"
    plan = []
    source_map = {}
    for i, source in enumerate(result["assessment_lookup_source"]):
        key = str(i)
        saved = manifest["lookup_sources"].get(key, {})
        found = api.get_doc(doctypes["source"], saved["name"]) if saved.get("name") else _source_match(api, doctypes["source"], source)
        source_map[(source["source_name"], source["url"])] = (found.get("name") if found else None)
        plan.append({"kind": "lookup_source", "proposal": source["source_name"], "action": "reuse" if found else "create"})

    org_matches = []
    for i, item in enumerate(result["assessments"]):
        key = str(i)
        saved = manifest["candidates"].get(key, {})
        doc = item["document"]
        if saved.get("organization"):
            org = api.get_doc(doctypes["organization"], saved["organization"])
        else:
            org = _organization_match(api, doctypes["organization"], doc, name_field, website_field)
        org_matches.append(org)
        plan.append({"kind": "candidate", "organization": doc.get(name_field),
                     "organization_action": "reuse" if org else "create", "assessment_action": "reuse" if saved.get("assessment") else "create"})
    if not apply:
        return {"status": "DRY_RUN_NO_WRITES", "prepared_assessment": assessment.get("name"),
                "result_sha256": digest, "planned_operations": plan,
                "note": "Preview completed using live metadata; no CRM records were written."}

    manifest["status"] = "importing"
    _write_manifest(manifest_path, manifest)
    created_sources = {}
    for i, source in enumerate(result["assessment_lookup_source"]):
        key = str(i)
        saved = manifest["lookup_sources"].setdefault(key, {"status": "pending"})
        existing = api.get_doc(doctypes["source"], saved["name"]) if saved.get("name") else _source_match(api, doctypes["source"], source)
        if existing:
            created_sources[(source["source_name"], source["url"])] = existing
            saved.update({"status": "verified", "name": existing["name"]})
            continue
        payload = {k: v for k, v in source.items() if k in source_fields}
        payload["doctype"] = doctypes["source"]
        created = api.insert(payload)
        saved.update({"status": "created", "name": created["name"]})
        _write_manifest(manifest_path, manifest)
        actual = api.get_doc(doctypes["source"], created["name"])
        for field in ("source_name", "url", "disabled"):
            if field in payload and actual.get(field) != payload[field]:
                raise RuntimeError(f"Read-back verification failed for lookup source {created['name']}.{field}.")
        for field in ("applicable_territories", "applicable_assessment_categories"):
            if field in payload:
                child_field = "territory" if field == "applicable_territories" else "assessment_category"
                expected_values = sorted(row.get(child_field) for row in payload[field])
                actual_values = sorted(row.get(child_field) for row in (actual.get(field) or []))
                if actual_values != expected_values:
                    raise RuntimeError(f"Read-back verification failed for lookup source {created['name']}.{field}.")
        created_sources[(source["source_name"], source["url"])] = actual
        saved.update({"status": "verified", "name": actual["name"]})
        _write_manifest(manifest_path, manifest)

    for i, item in enumerate(result["assessments"]):
        key = str(i)
        state = manifest["candidates"].setdefault(key, {"status": "pending"})
        doc = item["document"]
        org = api.get_doc(doctypes["organization"], state["organization"]) if state.get("organization") else org_matches[i]
        if not org:
            org = _organization_match(api, doctypes["organization"], doc, name_field, website_field)
        if not org:
            org_payload = {"doctype": doctypes["organization"], **doc}
            org = api.insert(org_payload)
        org_name = org.get("name")
        if not org_name:
            raise RuntimeError("CRM did not return an Organization document name.")
        state.update({"status": "organization_created", "organization": org_name})
        _write_manifest(manifest_path, manifest)
        org = api.get_doc(doctypes["organization"], org_name)
        for field, value in doc.items():
            if org.get(field) != value:
                raise RuntimeError(f"Organization read-back mismatch for {org_name}.{field}.")
        assessment_name = state.get("assessment")
        source_rows = [{"lookup_source": src.get("lookup_source"), "url": src.get("url")}
                       for src in assessment.get("lookup_sources", []) if src.get("lookup_source")]
        for source in result["assessment_lookup_source"]:
            actual = created_sources[(source["source_name"], source["url"])]
            source_rows.append({"lookup_source": actual["name"], "url": source["url"]})
        if assessment_name:
            persisted = api.get_doc(doctypes["assessment"], assessment_name)
        else:
            rows = item["assessment"]["assessment_questions"]
            assessment_fields = {f.get("fieldname") for f in live["assessment"].get("fields", []) if f.get("fieldname")}
            # Prepared CRM contract defines the child configuration and AI fields.
            payload = {"doctype": doctypes["assessment"], **item["assessment"], "document": org_name}
            payload["assessment_questions"] = rows
            payload["lookup_sources"] = source_rows
            # Strip fields the live parent DocType does not expose.
            payload = {k: v for k, v in payload.items() if k == "doctype" or k in assessment_fields}
            persisted = api.insert(payload)
            assessment_name = persisted.get("name")
            if not assessment_name:
                raise RuntimeError("CRM did not return a CRM Assessment name.")
            state.update({"status": "assessment_created", "assessment": assessment_name})
            _write_manifest(manifest_path, manifest)
        persisted = api.get_doc(doctypes["assessment"], assessment_name)
        if persisted.get("document") != org_name or persisted.get("territory") != item["assessment"].get("territory") or persisted.get("assessment_template") != item["assessment"].get("assessment_template"):
            raise RuntimeError(f"Assessment read-back identity mismatch for {assessment_name}.")
        actual_qs = persisted.get("assessment_questions") or []
        if len(actual_qs) != len(item["assessment"]["assessment_questions"]):
            raise RuntimeError(f"Assessment read-back question count mismatch for {assessment_name}.")
        for expected, actual in zip(item["assessment"]["assessment_questions"], actual_qs):
            for field in (*CONFIG_FIELDS, *AI_FIELDS):
                if actual.get(field) != expected.get(field):
                    raise RuntimeError(f"Assessment read-back mismatch for {assessment_name}.{field}.")
            if any(actual.get(field) for field in ("rating", "confidence", "supporting_evidence", "score", "ai_score", "accept_ai")):
                raise RuntimeError("CRM Assessment read-back shows CRM-owned or human evaluation fields were populated.")
        actual_sources = {(row.get("lookup_source"), row.get("url")) for row in persisted.get("lookup_sources", [])}
        expected_sources = {(row.get("lookup_source"), row.get("url")) for row in source_rows}
        if actual_sources != expected_sources:
            raise RuntimeError(f"Assessment lookup-source associations did not read back for {assessment_name}.")
        state.update({"status": "verified", "assessment": assessment_name})
        _write_manifest(manifest_path, manifest)

    manifest["status"] = "verified"
    _write_manifest(manifest_path, manifest)
    return {"status": "ALREADY_IMPORTED_AND_VERIFIED" if was_completed else "IMPORTED_AND_READ_BACK_VERIFIED",
            "manifest": str(manifest_path),
            "candidate_count": len(result["assessments"]), "lookup_source_count": len(result["assessment_lookup_source"])}


def confirm(package_dir: Path, api, *, apply=False):
    try:
        return _confirm(package_dir, api, apply=apply)
    except Exception as exc:
        manifest_path = Path(package_dir) / "collected" / "import_manifest.json"
        if apply and manifest_path.is_file():
            try:
                manifest = _load_json(manifest_path)
                manifest["status"] = "failed"
                manifest["last_error"] = str(exc)
                for group in ("candidates", "lookup_sources"):
                    for row in manifest.get(group, {}).values():
                        if row.get("status") != "verified":
                            row["status"] = "failed"
                _write_manifest(manifest_path, manifest)
            except Exception:
                pass
        raise
