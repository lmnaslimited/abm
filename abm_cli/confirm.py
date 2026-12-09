from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from html import unescape
from html.parser import HTMLParser
from pathlib import Path

from .collect import package_hashes, read_result
from .contract import (
    AI_FIELDS, CONFIG_FIELDS, canonical_domain, canonical_url, load_contract,
    normalized_legal_name, prepared_candidate_indices, result_assessment_id, validate_result,
)


def _normalized(value):
    value = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return "".join(char for char in value if char.isalnum())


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


def _checkpoint(path, manifest, *, kind, index, step):
    manifest["current_operation"] = {"kind": kind, "index": str(index), "step": step}
    _write_manifest(path, manifest)


def _all_documents(api, doctype, fields):
    rows, start = [], 0
    while True:
        page = api.get_list(doctype, fields=fields, limit=500, start=start)
        rows.extend(page)
        if len(page) < 500:
            return rows
        start += len(page)


def _organization_matches(api, doctype, doc, name_field, website_field):
    wanted_name = normalized_legal_name(doc.get(name_field))
    wanted_domain = canonical_domain(doc.get(website_field))
    if not wanted_name and not wanted_domain:
        raise ValueError("Candidate has no usable Organization name or website for duplicate detection.")
    rows = _all_documents(api, doctype, ["name", name_field, website_field])
    matches = []
    for row in rows:
        same_name = bool(wanted_name and normalized_legal_name(row.get(name_field)) == wanted_name)
        same_domain = bool(wanted_domain and canonical_domain(row.get(website_field)) == wanted_domain)
        if same_name or same_domain:
            matches.append(row)
    return matches


def _lead_matches(api, doc):
    wanted_email = _normalized(doc.get("email"))
    wanted_name = _normalized(" ".join(
        str(part) for part in (doc.get("first_name"), doc.get("last_name")) if part
    ) or doc.get("lead_name"))
    wanted_org = _normalized(doc.get("organization"))
    if not wanted_email and not (wanted_name and wanted_org):
        raise ValueError("Candidate Lead requires an email or a name scoped to an Organization for duplicate detection.")
    rows = _all_documents(api, "CRM Lead", ["name", "first_name", "last_name", "lead_name", "email", "organization"])
    matches = []
    for row in rows:
        same_email = bool(wanted_email and _normalized(row.get("email")) == wanted_email)
        row_name = _normalized(" ".join(
            str(part) for part in (row.get("first_name"), row.get("last_name")) if part
        ) or row.get("lead_name"))
        same_person_at_org = bool(wanted_name and wanted_org and row_name == wanted_name
                                  and _normalized(row.get("organization")) == wanted_org)
        if same_email or same_person_at_org:
            matches.append(row)
    return matches


def _single_match(matches, label):
    unique = {row.get("name"): row for row in matches if row.get("name")}
    if len(unique) > 1:
        raise ValueError(f"Ambiguous {label} match: {sorted(unique)}. Resolve the CRM records before confirming.")
    return next(iter(unique.values()), None)


def _identity_fields(meta):
    fields = []
    autoname = (meta.get("autoname") or "").strip()
    if autoname.startswith("field:"):
        fields.append(autoname.split(":", 1)[1])
    fields.extend(field.get("fieldname") for field in meta.get("fields", [])
                  if field.get("unique") and field.get("fieldname"))
    return list(dict.fromkeys(fields))


def _target_matches(api, doctype, doc, meta):
    if doctype == "CRM Organization":
        return _organization_matches(api, doctype, doc, "organization_name", "website")
    if doctype == "CRM Lead":
        return _lead_matches(api, doc)
    identity = [field for field in _identity_fields(meta) if doc.get(field) not in (None, "")]
    if not identity:
        raise ValueError(f"Cannot safely deduplicate {doctype}: no populated unique/autoname fields are present.")
    fields = list(dict.fromkeys(["name", *identity]))
    rows = _all_documents(api, doctype, fields)
    return [row for row in rows if any(_normalized(row.get(field)) == _normalized(doc.get(field))
                                       for field in identity)]


def _same_rows(expected, actual, fields):
    if len(expected) != len(actual):
        return False
    return all(all(left.get(field) == right.get(field) for field in fields)
               for left, right in zip(expected, actual))


def _association_signature(rows):
    return sorted((str(row.get("lookup_source") or ""), str(row.get("url") or "")) for row in rows)


class _HTMLSignature(HTMLParser):
    """Compare Text Editor HTML independent of entity escaping and whitespace."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_starttag(self, tag, attrs):
        # Frappe adds rel="noopener noreferrer" while saving Text Editor links.
        attrs = tuple(sorted((key.casefold(), re.sub(r"\s+", " ", unescape(value or "")).strip())
                             for key, value in attrs if key.casefold() != "rel"))
        self.parts.append(("start", tag.casefold(), attrs))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        self.parts.append(("end", tag.casefold()))

    def handle_data(self, data):
        text = re.sub(r"\s+", " ", data).strip()
        if text:
            self.parts.append(("text", text))

    def handle_entityref(self, name):
        self.handle_data(unescape(f"&{name};"))

    def handle_charref(self, name):
        self.handle_data(unescape(f"&#{name};"))


def _html_signature(value):
    parser = _HTMLSignature()
    parser.feed(str(value or ""))
    parser.close()
    return tuple(parser.parts)


def _same_value(field, expected, actual):
    if field == "ai_supporting_evidence":
        return _html_signature(expected) == _html_signature(actual)
    return expected == actual


def _same_question_rows(expected, actual, fields):
    if len(expected) != len(actual):
        return False
    return all(all(_same_value(field, left.get(field), right.get(field)) for field in fields)
               for left, right in zip(expected, actual))


def _preflight_candidate_identities(result):
    seen_names, seen_domains, seen_emails, seen_people = {}, {}, {}, {}
    for index, item in enumerate(result.get("assessments", [])):
        doc = item.get("document") or {}
        name = normalized_legal_name(doc.get("organization_name") or doc.get("company_name")
                                     or doc.get("lead_name") or doc.get("product_name"))
        domain = canonical_domain(doc.get("website") or doc.get("website_url"))
        for identity, seen, label in ((name, seen_names, "normalized legal name"),
                                      (domain, seen_domains, "canonical domain")):
            if identity and identity in seen:
                raise ValueError(f"Candidate {index + 1} duplicates candidate {seen[identity] + 1} by {label}; refusing import.")
            if identity:
                seen[identity] = index
        email = _normalized(doc.get("email"))
        person_name = _normalized(" ".join(
            str(part) for part in (doc.get("first_name"), doc.get("last_name")) if part
        ) or doc.get("lead_name"))
        organization = _normalized(doc.get("organization"))
        if email and email in seen_emails:
            raise ValueError(f"Candidate {index + 1} duplicates candidate {seen_emails[email] + 1} by email; refusing import.")
        if email:
            seen_emails[email] = index
        person_key = (person_name, organization)
        if person_name and organization and person_key in seen_people:
            raise ValueError(f"Candidate {index + 1} duplicates candidate {seen_people[person_key] + 1} by organization-scoped Lead name; refusing import.")
        if person_name and organization:
            seen_people[person_key] = index


def _assessment_identity_matches(api, doctype, item, document_name, references):
    assessment = item["assessment"]
    filters = [[doctype, "document_type", "=", assessment["document_type"]],
               [doctype, "document", "=", document_name],
               [doctype, "territory", "=", assessment["territory"]],
               [doctype, "assessment_template", "=", assessment["assessment_template"]]]
    matches, rows, start = [], [], 0
    while True:
        page = api.get_list(doctype, fields=["name"], filters=filters, limit=500, start=start)
        rows.extend(page)
        if len(page) < 500:
            break
        start += len(page)
    for row in rows:
        name = row.get("name")
        if not name:
            continue
        persisted = api.get_doc(doctype, name)
        if any(persisted.get(field) != value for field, value in (
            ("document_type", assessment["document_type"]), ("document", document_name),
            ("territory", assessment["territory"]), ("assessment_template", assessment["assessment_template"]),
            *references.items(),
        )):
            continue
        matches.append(persisted)
    unique = {row.get("name"): row for row in matches if row.get("name")}
    if len(unique) > 1:
        raise ValueError(f"Ambiguous existing CRM Assessment identities: {sorted(unique)}.")
    return list(unique.values())


def _find_existing_assessment(api, doctype, item, document_name, source_rows, references):
    assessment = item["assessment"]
    matches = []
    for persisted in _assessment_identity_matches(api, doctype, item, document_name, references):
        actual_questions = persisted.get("assessment_questions") or []
        expected_questions = assessment["assessment_questions"]
        if not _same_question_rows(expected_questions, actual_questions, (*CONFIG_FIELDS, *AI_FIELDS)):
            continue
        if _association_signature(persisted.get("lookup_sources", [])) != _association_signature(source_rows):
            continue
        matches.append(persisted)
    unique = {row.get("name"): row for row in matches if row.get("name")}
    if len(unique) > 1:
        raise ValueError(f"Ambiguous existing CRM Assessment matches: {sorted(unique)}.")
    return next(iter(unique.values()), None)


def _verify_document(actual, proposal, *, doctype, created, expected_name=None, meta=None):
    if not actual or actual.get("name") != expected_name:
        raise RuntimeError(f"{doctype} read-back identity mismatch.")
    if created:
        for field, expected in proposal.items():
            found = actual.get(field)
            if field == "website" and canonical_domain(found) == canonical_domain(expected):
                continue
            if found != expected:
                raise RuntimeError(f"{doctype} read-back mismatch for {actual['name']}.{field}.")
    else:
        if doctype == "CRM Organization":
            same_name = (normalized_legal_name(actual.get("organization_name"))
                         == normalized_legal_name(proposal.get("organization_name")))
            same_domain = (bool(canonical_domain(actual.get("website")))
                           and canonical_domain(actual.get("website")) == canonical_domain(proposal.get("website")))
            if same_name or same_domain:
                return
        elif doctype == "CRM Lead":
            same_email = bool(actual.get("email") and proposal.get("email")
                              and _normalized(actual.get("email")) == _normalized(proposal.get("email")))
            actual_name = _normalized(" ".join(str(part) for part in
                (actual.get("first_name"), actual.get("last_name")) if part) or actual.get("lead_name"))
            proposed_name = _normalized(" ".join(str(part) for part in
                (proposal.get("first_name"), proposal.get("last_name")) if part) or proposal.get("lead_name"))
            same_org = _normalized(actual.get("organization")) == _normalized(proposal.get("organization"))
            if same_email or (actual_name and actual_name == proposed_name and same_org):
                return
        identity_fields = _identity_fields(meta or {})
        matched = False
        for field in identity_fields:
            expected = proposal.get(field)
            found = actual.get(field)
            if expected in (None, "") or found in (None, ""):
                continue
            if field == "organization_name":
                matched = normalized_legal_name(found) == normalized_legal_name(expected)
            elif field == "website":
                matched = canonical_domain(found) == canonical_domain(expected)
            else:
                matched = _normalized(found) == _normalized(expected)
            if matched:
                break
        if not matched:
            raise RuntimeError(f"Existing {doctype} {actual['name']} no longer matches the candidate identity.")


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


def _confirm_products(api, assessment, result, manifest_path, manifest, *, apply,
                      live, assessment_fields,
                      source_creation_enabled):
    prepared = assessment.get("prepared_assessments") or [assessment]
    by_product = {row.get("document"): row for row in prepared}
    if not prepared or len(by_product) != len(prepared) or None in by_product:
        raise ValueError("Product package must identify each prepared assessment by its Product document.")
    items = {result_assessment_id(item): item for item in result["assessments"]}
    prepared_ids = {row.get("name") for row in prepared}
    if len(items) != len(result["assessments"]) or set(items) != prepared_ids:
        raise ValueError("Product results must represent every prepared CRM Assessment ID exactly once.")
    plan = []
    for product_name, parent in by_product.items():
        if not parent.get("name"):
            raise ValueError(f"Prepared Product {product_name} has no CRM Assessment identity.")
        product = api.get_doc("CRM Product", product_name)
        if product.get("name") != product_name:
            raise ValueError(f"Prepared Product {product_name} does not read back with the same identity.")
        current = api.get_doc("CRM Assessment", parent["name"])
        for field in ("document_type", "document", "territory", "assessment_template",
                      "reference_doctype", "reference_document"):
            if current.get(field) != parent.get(field):
                raise ValueError(f"Prepared CRM Assessment {parent['name']} no longer matches packaged {field}.")
        plan.append({"kind":"product_assessment", "target_doctype":"CRM Product",
                     "target":product_name, "assessment":parent["name"], "action":"update_prepared"})
    for source in result["assessment_lookup_source"] if source_creation_enabled else []:
        found = _source_match(api, "Assessment Lookup Source", source)
        plan.append({"kind":"lookup_source", "proposal":source["source_name"],
                     "action":"reuse" if found else "create"})
    if not apply:
        return {"status":"DRY_RUN_NO_WRITES", "prepared_assessment_count":len(prepared),
                "planned_operations":plan,
                "note":"Preview completed using live metadata; no CRM records were written."}

    manifest["status"] = "importing"
    _write_manifest(manifest_path, manifest)
    resolved_sources = {}
    for index, source in enumerate(result["assessment_lookup_source"] if source_creation_enabled else []):
        existing = _source_match(api, "Assessment Lookup Source", source)
        if existing:
            actual = api.get_doc("Assessment Lookup Source", existing["name"])
            if canonical_url(actual.get("url")) != canonical_url(source["url"]):
                raise ValueError(f"Existing lookup source {actual['name']} has a conflicting URL.")
        else:
            payload = {key:value for key,value in source.items()
                       if key in _fields(live["source"]) | {"applicable_territories", "applicable_assessment_categories"}}
            created = api.insert({"doctype":"Assessment Lookup Source", **payload})
            actual = api.get_doc("Assessment Lookup Source", created["name"])
            for field in ("source_name", "url", "disabled"):
                if field in payload and actual.get(field) != payload[field]:
                    raise RuntimeError(f"Read-back verification failed for lookup source {created['name']}.{field}.")
        resolved_sources[(source["source_name"], source["url"])] = actual
        manifest.setdefault("lookup_sources", {})[str(index)] = {"status":"verified", "name":actual["name"]}
        _write_manifest(manifest_path, manifest)

    for product_name, prepared_parent in by_product.items():
        assessment_name = prepared_parent["name"]
        item = items[prepared_parent["name"]]
        proposed = item["assessment"]
        if proposed.get("document") != product_name:
            raise ValueError(f"Product result does not match prepared CRM Assessment {prepared_parent['name']}.")
        current = api.get_doc("CRM Assessment", assessment_name)
        source_rows = [{"lookup_source":row.get("lookup_source"), "url":row.get("url")}
                       for row in prepared_parent.get("lookup_sources", []) if row.get("lookup_source")]
        if source_creation_enabled:
            source_rows.extend({"lookup_source":resolved_sources[(source["source_name"], source["url"])]["name"],
                                "url":source["url"]} for source in result["assessment_lookup_source"])
        payload = dict(proposed)
        payload["lookup_sources"] = source_rows
        payload = {key:value for key,value in payload.items() if key in assessment_fields}
        api.update("CRM Assessment", assessment_name, payload)
        saved = api.get_doc("CRM Assessment", assessment_name)
        for field, value in proposed.items():
            if field == "assessment_questions":
                continue
            if not _same_value(field, value, saved.get(field)):
                raise RuntimeError(f"Assessment read-back mismatch for {assessment_name}.{field}.")
        for field in ("reference_doctype", "reference_document", "prepared_from_template"):
            if prepared_parent.get(field) is not None and saved.get(field) != prepared_parent[field]:
                raise RuntimeError(f"Prepared CRM Assessment {assessment_name} lost {field} during update.")
        questions = saved.get("assessment_questions") or []
        expected_questions = proposed["assessment_questions"]
        if not _same_question_rows(expected_questions, questions, (*CONFIG_FIELDS, *AI_FIELDS)):
            raise RuntimeError(f"Assessment read-back question mismatch for {assessment_name}.")
        if _association_signature(saved.get("lookup_sources", [])) != _association_signature(source_rows):
            raise RuntimeError(f"Assessment lookup-source associations did not read back for {assessment_name}.")
        candidate_state = manifest.setdefault("candidates", {}).setdefault(str(assessment_name), {})
        candidate_state.update({"status":"verified", "assessment":assessment_name,
                                "document":product_name, "document_type":"CRM Product"})
        _write_manifest(manifest_path, manifest)

    manifest["status"] = "verified"
    _write_manifest(manifest_path, manifest)
    return {"status":"IMPORTED_AND_READ_BACK_VERIFIED", "manifest":str(manifest_path),
            "candidate_count":len(prepared), "lookup_source_count":len(result["assessment_lookup_source"])}


def _confirm(package_dir: Path, api, *, apply=False):
    package_dir = Path(package_dir)
    collected = package_dir / "collected"
    staged_path, report_path = collected / "validated_result.json", collected / "validation_report.json"
    if not staged_path.is_file() or not report_path.is_file():
        raise ValueError("No validated staged result exists. Run collect first.")
    report = _load_json(report_path)
    if report.get("status") != "VALIDATED_AND_STAGED_NOT_IMPORTED":
        raise ValueError("The staged result does not have a valid collect status.")
    current_package_hashes = package_hashes(package_dir)
    if report.get("package_artifact_sha256") != current_package_hashes:
        raise ValueError("Prepared package artifacts changed since collection; collect the result again.")
    assessment = _load_json(package_dir / "crm_assessment.json")
    result = read_result(staged_path)
    contract = load_contract(assessment)
    categories = _load_json(package_dir / "assessment_categories.json")
    validation = validate_result(
        result, contract, assessment,
        category_values={r.get("category_name") for r in categories.get("categories", []) if r.get("category_name")},
    )
    _preflight_candidate_identities(result)
    raw = staged_path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if report.get("prepared_assessment") != assessment.get("name") or report.get("result_sha256") != digest:
        raise ValueError("Staged result hash or prepared assessment identity does not match its validation report.")
    if report.get("candidate_count") != validation["candidate_count"]:
        raise ValueError("Staged candidate count does not match the validation report.")

    config = assessment.get("abm_configuration") or {}
    if (assessment.get("document_type") and config.get("document_type")
            and assessment["document_type"] != config["document_type"]):
        raise ValueError("Prepared assessment document_type conflicts with abm_configuration.document_type.")
    target_doctype = assessment.get("document_type") or config.get("document_type")
    if not target_doctype:
        raise ValueError("Prepared assessment does not specify its target DocType.")
    package_document = assessment.get("document")
    configured_document = config.get("document")
    if ("document" in assessment and "document" in config
            and (package_document or None) != (configured_document or None)):
        raise ValueError("Prepared assessment document conflicts with abm_configuration.document.")
    configured_document = package_document or configured_document
    document_creation_setting = config.get("disable_document_creation")
    if document_creation_setting is None:
        document_creation_enabled = bool(contract.get("document_creation_enabled", False))
    else:
        document_creation_enabled = not bool(int(document_creation_setting or 0))
    source_creation_setting = config.get("enable_abm_source_creation")
    if source_creation_setting is None:
        source_creation_enabled = bool(contract.get("source_creation_enabled", False))
    else:
        source_creation_enabled = bool(int(source_creation_setting or 0))

    doctypes = {"target": target_doctype, "assessment": "CRM Assessment",
                "assessment_questions": "Assessment Questions",
                "assessment_source_rows": "Assessment Lookup Sources"}
    if source_creation_enabled:
        doctypes.update({"source": "Assessment Lookup Source", "assessment_source_rows": "Assessment Lookup Sources",
                         "territories": "Territories", "assessment_categories": "Assessment Categories"})
    live = {key: api.get_doc("DocType", value) for key, value in doctypes.items()}
    target_fields = _fields(live["target"])
    question_fields = _fields(live["assessment_questions"])
    assessment_fields = _fields(live["assessment"])
    assessment_meta = _fieldmap(live["assessment"])
    prepared_references = {field: assessment.get(field) for field in ("reference_doctype", "reference_document")}
    lead_reference_value = None
    if target_doctype == "CRM Lead":
        if (prepared_references.get("reference_doctype") != "CRM Organization"
                or not prepared_references.get("reference_document")):
            raise ValueError("Lead assessment requires a prepared Organization reference.")
        organization = api.get_doc("CRM Organization", prepared_references["reference_document"])
        organization_field = _fieldmap(live["target"]).get("organization")
        if not organization_field or organization_field.get("fieldtype") not in {"Data", "Link"}:
            raise ValueError("CRM Lead metadata must expose an Organization identity field.")
        if organization_field.get("fieldtype") == "Link":
            if organization_field.get("options") != "CRM Organization":
                raise ValueError("CRM Lead organization Link must target CRM Organization.")
            lead_reference_value = prepared_references["reference_document"]
        else:
            lead_reference_value = (organization.get("organization_name")
                                    or organization.get("name"))
        for index, item in enumerate(result["assessments"]):
            if item["document"].get("organization") != lead_reference_value:
                raise ValueError(f"Candidate {index + 1} Lead does not preserve its prepared Organization reference.")
    if target_doctype == "CRM Organization" and live["target"].get("autoname") != "field:organization_name":
        raise ValueError("CRM Organization autoname metadata no longer matches the configured organization_name mapping.")
    if assessment_meta.get("assessment_questions", {}).get("options") != doctypes["assessment_questions"]:
        raise ValueError("CRM Assessment question table does not match live DocType metadata.")
    if source_creation_enabled:
        source_fields = _fields(live["source"])
        association_fields = _fields(live["assessment_source_rows"])
        source_meta = _fieldmap(live["source"])
        if source_meta.get("applicable_territories", {}).get("options") != doctypes["territories"] or source_meta.get("applicable_assessment_categories", {}).get("options") != doctypes["assessment_categories"]:
            raise ValueError("Assessment Lookup Source association tables do not match live child DocType metadata.")
        if not {"territory"}.issubset(_fields(live["territories"])) or not {"assessment_category"}.issubset(_fields(live["assessment_categories"])):
            raise ValueError("Assessment Lookup Source child fields do not match live DocType metadata.")
    association_fields = _fields(live["assessment_source_rows"])
    if (assessment_meta.get("lookup_sources", {}).get("options") != doctypes["assessment_source_rows"]
            or not {"lookup_source", "url"}.issubset(association_fields)):
        raise ValueError("CRM Assessment lookup-source table does not match live DocType metadata.")
    product_mode = target_doctype == "CRM Product"
    for i, item in enumerate(result["assessments"]):
        unknown = set() if product_mode else set(item["document"]) - target_fields
        if unknown:
            raise ValueError(f"Candidate {i + 1} has fields absent from writable {target_doctype} metadata: {sorted(unknown)}")
        for qi, question in enumerate(item["assessment"]["assessment_questions"]):
            unknown_question = set(question) - question_fields
            if unknown_question:
                raise ValueError(f"Candidate {i + 1} question {qi + 1} has fields absent from writable Assessment Questions metadata: {sorted(unknown_question)}")
        unknown_assessment = set(item["assessment"]) - assessment_fields - {"crm_assessment_id"}
        if unknown_assessment:
            raise ValueError(f"Candidate {i + 1} assessment has fields absent from writable CRM Assessment metadata: {sorted(unknown_assessment)}")
    if source_creation_enabled:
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

    manifest_path = collected / "import_manifest.json"
    manifest = _load_json(manifest_path) if manifest_path.exists() else {
        "prepared_assessment": assessment.get("name"), "result_sha256": digest,
        "package_artifact_sha256": current_package_hashes,
        "status": "pending", "candidates": {}, "lookup_sources": {},
    }
    if (manifest.get("prepared_assessment") != assessment.get("name")
            or manifest.get("result_sha256") != digest
            or manifest.get("package_artifact_sha256") != current_package_hashes):
        raise ValueError("Import manifest conflicts with this prepared assessment or staged result.")
    was_completed = manifest.get("status") == "verified"
    if apply and was_completed:
        return {"status": "ALREADY_IMPORTED_AND_VERIFIED", "manifest": str(manifest_path),
                "candidate_count": len(result["assessments"]),
                "lookup_source_count": len(result["assessment_lookup_source"])}
    if product_mode:
        return _confirm_products(
            api, assessment, result, manifest_path, manifest, apply=apply, live=live,
            assessment_fields=assessment_fields,
            source_creation_enabled=source_creation_enabled,
        )
    prepared_id = assessment.get("name")
    package_only_lead = (target_doctype == "CRM Lead"
                         and bool(int(config.get("lead_package_only") or 0)))
    if not package_only_lead:
        prepared_rows = api.get_list("CRM Assessment", fields=["name"],
                                     filters=[["CRM Assessment", "name", "=", prepared_id]], limit=2)
        if len(prepared_rows) != 1 or prepared_rows[0].get("name") != prepared_id:
            raise ValueError(f"Prepared CRM Assessment {prepared_id} is missing or ambiguous in CRM.")
    mapped_prepared = prepared_candidate_indices(result, assessment)
    if package_only_lead:
        if mapped_prepared or any(result_assessment_id(item) for item in result["assessments"]):
            raise ValueError("Package-only Lead results must not route any candidate to a prepared CRM Assessment.")
        prepared_candidate_index = None
    elif len(mapped_prepared) != 1:
        raise ValueError("Result must identify exactly one candidate with crm_assessment_id matching the prepared CRM Assessment.")
    else:
        prepared_candidate_index = mapped_prepared[0]
    plan = []
    if source_creation_enabled:
        for i, source in enumerate(result["assessment_lookup_source"]):
            key = str(i)
            saved = manifest["lookup_sources"].get(key, {})
            found = api.get_doc(doctypes["source"], saved["name"]) if saved.get("name") else _source_match(api, doctypes["source"], source)
            plan.append({"kind": "lookup_source", "proposal": source["source_name"], "action": "reuse" if found else "create"})

    if configured_document:
        configured_record = api.get_doc(target_doctype, configured_document)
        target_matches = [configured_record for _ in result["assessments"]]
        if len(target_matches) > 1:
            raise ValueError("A single configured target document cannot receive multiple candidate assessments in one run.")
    else:
        target_meta = live["target"]
        target_matches = []
        for i, item in enumerate(result["assessments"]):
            state = manifest["candidates"].get(str(i), {})
            if state.get("document"):
                found = api.get_doc(target_doctype, state["document"])
            else:
                found = _single_match(_target_matches(api, target_doctype, item["document"], target_meta),
                                      f"{target_doctype} for candidate {i + 1}")
            if not found and not document_creation_enabled:
                raise ValueError(f"Document creation is disabled and no existing {target_doctype} matches candidate {i + 1}.")
            target_matches.append(found)

    processed_targets = {}
    for index, target in enumerate(target_matches):
        if target:
            target_name = target.get("name")
            if target_name in processed_targets:
                raise ValueError(f"Candidates {processed_targets[target_name] + 1} and {index + 1} resolve to the same {target_doctype} {target_name}; refusing duplicate assessments.")
            processed_targets[target_name] = index

    for i, item in enumerate(result["assessments"]):
        key = str(i)
        saved = manifest["candidates"].get(key, {})
        target = target_matches[i]
        plan.append({"kind": "candidate", "target_doctype": target_doctype,
                     "target": target.get("name") if target else item["document"],
                     "document_action": "reuse" if target else "create",
                     "assessment_action": "reconcile_or_create" if not saved.get("assessment") else "reuse"})
    if not apply:
        return {"status": "DRY_RUN_NO_WRITES", "prepared_assessment": assessment.get("name"),
                "result_sha256": digest, "planned_operations": plan,
                "note": "Preview completed using live metadata; no CRM records were written."}

    manifest["status"] = "importing"
    _write_manifest(manifest_path, manifest)
    created_sources = {}
    for i, source in enumerate(result["assessment_lookup_source"] if source_creation_enabled else []):
        key = str(i)
        saved = manifest["lookup_sources"].setdefault(key, {"status": "pending"})
        existing = api.get_doc(doctypes["source"], saved["name"]) if saved.get("name") else _source_match(api, doctypes["source"], source)
        if existing:
            actual = api.get_doc(doctypes["source"], existing["name"])
            if canonical_url(actual.get("url")) != canonical_url(source["url"]):
                raise ValueError(f"Existing lookup source {actual['name']} has a conflicting URL.")
            created_sources[(source["source_name"], source["url"])] = actual
            saved.update({"status": "verified", "name": actual["name"]})
            _write_manifest(manifest_path, manifest)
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

    refs = {field: assessment.get(field) for field in ("reference_doctype", "reference_document", "prepared_from_template")
            if assessment.get(field) is not None}
    created_assessments = set()
    processed_target_names = {}
    for i, item in enumerate(result["assessments"]):
        key = str(i)
        state = manifest["candidates"].setdefault(key, {"status": "pending"})
        if state.get("status") == "verified":
            continue
        doc = item["document"]
        target = api.get_doc(target_doctype, state["document"]) if state.get("document") else target_matches[i]
        document_created = False
        if not target:
            matches = _target_matches(api, target_doctype, doc, live["target"])
            target = _single_match(matches, f"{target_doctype} for candidate {i + 1}")
        if not target:
            if not document_creation_enabled:
                raise ValueError(f"Document creation is disabled; no existing {target_doctype} matches candidate {i + 1}.")
            target = api.insert({"doctype": target_doctype, **doc})
            document_created = True
        target_name = target.get("name")
        if not target_name:
            raise RuntimeError(f"CRM did not return a {target_doctype} document name.")
        if target_name in processed_target_names:
            raise ValueError(f"Candidates {processed_target_names[target_name] + 1} and {i + 1} resolve to the same {target_doctype} {target_name}; refusing duplicate assessments.")
        processed_target_names[target_name] = i
        state.update({"status": "organization_created" if target_doctype == "CRM Organization" else "document_created",
                      "document": target_name, "document_type": target_doctype})
        _write_manifest(manifest_path, manifest)
        target = api.get_doc(target_doctype, target_name)
        _verify_document(target, doc, doctype=target_doctype, created=document_created,
                         expected_name=target_name, meta=live["target"])
        is_prepared_candidate = i == prepared_candidate_index
        assessment_name = (prepared_id if is_prepared_candidate
                           else state.get("assessment"))
        source_rows = [{"lookup_source": src.get("lookup_source"), "url": src.get("url")}
                       for src in assessment.get("lookup_sources", []) if src.get("lookup_source")]
        if source_creation_enabled:
            for source in result["assessment_lookup_source"]:
                actual = created_sources[(source["source_name"], source["url"])]
                source_rows.append({"lookup_source": actual["name"], "url": source["url"]})
        expected_parent = {key: value for key, value in item["assessment"].items()
                           if key != "crm_assessment_id"}
        expected_parent["document"] = target_name
        if not assessment_name:
            recovery = state.get("assessment_recovery")
            if recovery:
                _checkpoint(manifest_path, manifest, kind="candidate", index=i,
                            step="reconciling_assessment_insert")
                identities = _assessment_identity_matches(
                    api, doctypes["assessment"], item, target_name, refs)
                baseline = set(recovery.get("baseline_names", []))
                accepted = [row for row in identities if row.get("name") not in baseline]
                if len(accepted) > 1:
                    raise ValueError(
                        f"Multiple CRM Assessments appeared after candidate {i + 1} insert was checkpointed: "
                        f"{sorted(row['name'] for row in accepted)}. Resolve them before retrying."
                    )
                if accepted:
                    assessment_name = accepted[0]["name"]
                    state.update({"status": "assessment_created", "assessment": assessment_name,
                                  "assessment_step": "insert_recovered"})
                    _write_manifest(manifest_path, manifest)
            else:
                existing_assessment = _find_existing_assessment(
                    api, doctypes["assessment"], item, target_name, source_rows, refs)
                if existing_assessment:
                    assessment_name = existing_assessment["name"]
                    state.update({"status": "assessment_created", "assessment": assessment_name,
                                  "assessment_step": "existing_result_matched"})
                    _write_manifest(manifest_path, manifest)
                else:
                    _checkpoint(manifest_path, manifest, kind="candidate", index=i,
                                step="assessment_insert_pending")
                    identities = _assessment_identity_matches(
                        api, doctypes["assessment"], item, target_name, refs)
                    state["assessment_recovery"] = {
                        "baseline_names": sorted(row["name"] for row in identities),
                    }
                    state["assessment_step"] = "assessment_insert_pending"
                    _write_manifest(manifest_path, manifest)
        if assessment_name:
            persisted = api.get_doc(doctypes["assessment"], assessment_name)
            if is_prepared_candidate:
                for field in ("document_type", "territory", "assessment_template",
                              "reference_doctype", "reference_document"):
                    if field in refs:
                        expected_value = refs[field]
                    else:
                        expected_value = item["assessment"].get(field)
                    if persisted.get(field) != expected_value:
                        raise ValueError(f"Prepared CRM Assessment {assessment_name} no longer matches its packaged {field}.")
                if persisted.get("document") not in (None, "", target_name):
                    raise ValueError(f"Prepared CRM Assessment {assessment_name} is linked to a different target document.")
            else:
                for field, expected_value in {
                    "document_type": expected_parent["document_type"],
                    "document": target_name,
                    "territory": expected_parent["territory"],
                    "assessment_template": expected_parent["assessment_template"],
                    **refs,
                }.items():
                    if persisted.get(field) != expected_value:
                        raise ValueError(f"CRM Assessment {assessment_name} does not match candidate {i + 1} {field}.")
        else:
            _checkpoint(manifest_path, manifest, kind="candidate", index=i,
                        step="assessment_insert_pending")
            state["assessment_step"] = "assessment_insert_pending"
            _write_manifest(manifest_path, manifest)
            payload = {"doctype": doctypes["assessment"], **expected_parent, **refs}
            payload["lookup_sources"] = source_rows
            payload = {k: v for k, v in payload.items() if k == "doctype" or k in assessment_fields}
            persisted = api.insert(payload)
            assessment_name = persisted.get("name")
            if not assessment_name:
                raise RuntimeError("CRM did not return a CRM Assessment name.")
            state.update({"status": "assessment_created", "assessment": assessment_name})
            state["assessment_step"] = "assessment_inserted"
            _write_manifest(manifest_path, manifest)
        # Frappe may populate template question rows in the assessment insert
        # hook and discard submitted child values. Apply the full candidate
        # payload after insert as well; this is also the retry path after a
        # failed read-back of a previously created assessment.
        payload = {**expected_parent, **refs, "lookup_sources":source_rows}
        payload = {key:value for key,value in payload.items()
                   if key in assessment_fields}
        _checkpoint(manifest_path, manifest, kind="candidate", index=i,
                    step="assessment_update_pending")
        state["assessment_step"] = "assessment_update_pending"
        _write_manifest(manifest_path, manifest)
        api.update(doctypes["assessment"], assessment_name, payload)
        _checkpoint(manifest_path, manifest, kind="candidate", index=i,
                    step="assessment_readback_pending")
        state["assessment_step"] = "assessment_readback_pending"
        _write_manifest(manifest_path, manifest)
        persisted = api.get_doc(doctypes["assessment"], assessment_name)
        if assessment_name in created_assessments:
            raise ValueError(f"Duplicate CRM Assessment {assessment_name} resolved twice in one run.")
        created_assessments.add(assessment_name)
        for field, value in {**{k: v for k, v in expected_parent.items() if k != "assessment_questions"}, **refs}.items():
            if persisted.get(field) != value:
                raise RuntimeError(f"Assessment read-back mismatch for {assessment_name}.{field}.")
        actual_qs = persisted.get("assessment_questions") or []
        if len(actual_qs) != len(item["assessment"]["assessment_questions"]):
            raise RuntimeError(f"Assessment read-back question count mismatch for {assessment_name}.")
        for expected, actual in zip(item["assessment"]["assessment_questions"], actual_qs):
            for field in (*CONFIG_FIELDS, *AI_FIELDS):
                if not _same_value(field, expected.get(field), actual.get(field)):
                    raise RuntimeError(f"Assessment read-back mismatch for {assessment_name}.{field}.")
        actual_sources = _association_signature(persisted.get("lookup_sources", []))
        expected_sources = _association_signature(source_rows)
        if actual_sources != expected_sources:
            raise RuntimeError(f"Assessment lookup-source associations did not read back for {assessment_name}.")
        state.update({"status": "verified", "assessment": assessment_name,
                      "assessment_step": "verified"})
        manifest.pop("current_operation", None)
        _write_manifest(manifest_path, manifest)

    manifest["status"] = "verified"
    manifest.pop("current_operation", None)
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
                operation = manifest.get("current_operation") or {}
                group = "lookup_sources" if operation.get("kind") == "lookup_source" else "candidates"
                row = manifest.get(group, {}).get(str(operation.get("index")))
                if row is not None and row.get("status") != "verified":
                    row["status"] = "failed"
                    row["failed_step"] = operation.get("step")
                _write_manifest(manifest_path, manifest)
            except Exception:
                pass
        raise
