from __future__ import annotations
import json
from .package import parse_json

class CRMService:
    def __init__(self, api, cfg):
        self.api, self.cfg = api, cfg
        self.doctypes = cfg.get("doctypes", {})
        self.fields = cfg.get("fields", {})

    def settings(self):
        return self.api.get_doc(self.doctypes["settings"], self.doctypes["settings"])

    def resolve_template(self, target_doctype: str, override: str | None, document: str | None = None):
        settings = self.settings()
        rows = settings.get("assessment_templates") or []
        matches = [r for r in rows if r.get("document_type") == target_doctype
                   and r.get("document") == document]
        if override:
            row = matches[0] if len(matches) == 1 else {}
            return override, row
        if len(matches) != 1:
            raise ValueError(
                f"Expected exactly one ABM Settings template row for "
                f"document_type={target_doctype}, document={document!r}; found {len(matches)}. "
                "Pass --template to override."
            )
        row = matches[0]
        return row["assessment_template"], row

    def prepare_assessment(self, template: str, territory: str, target_mode: str,
                           organization: str | None = None, product: str | None = None,
                           template_config: dict | None = None):
        method = self.cfg.get("prepare_assessment_method", "prepare_assessment")
        prepared = self.api.call(method, assessment_template=template, territory=territory)
        if not isinstance(prepared, dict):
            raise ValueError("prepare_assessment did not return an object.")
        # The run parent is created here. CRM remains authoritative for the prepared
        # prompt, contract, questions and lookup-source rows.
        doc = {
            "doctype": self.doctypes["crm_assessment"],
            "assessment_template": template,
            "territory": territory,
            "master_prompt": prepared.get("master_prompt", ""),
            "result_contract": prepared.get("result_contract", ""),
            "assessment_questions": prepared.get("assessment_questions") or [],
            "lookup_sources": prepared.get("lookup_sources") or [],
        }
        raw_contract = doc["result_contract"]
        if isinstance(raw_contract, str):
            parse_json(raw_contract, "CRM result_contract")
        elif not isinstance(raw_contract, dict):
            raise ValueError("prepare_assessment returned no valid result_contract.")
        if target_mode == "organization":
            doc["document_type"] = self.doctypes["organization"]
        elif target_mode == "lead":
            doc.update({
                "document_type": self.doctypes["lead"],
                "reference_doctype": self.doctypes["organization"],
                "reference_document": organization,
            })
        else:
            doc.update({
                "document_type": self.doctypes["product"],
                "document": product,
                "reference_doctype": self.doctypes["organization"],
                "reference_document": organization,
            })
        created = prepared if prepared.get("doctype") == self.doctypes["crm_assessment"] and prepared.get("name") else None
        if created is None:
            embedded = prepared.get("crm_assessment") or prepared.get("assessment")
            if isinstance(embedded, dict) and embedded.get("doctype") == self.doctypes["crm_assessment"] and embedded.get("name"):
                created = embedded
        if created is None:
            created = self.api.insert(doc)
        return created, prepared

    def organization_exclusions(self):
        doctype = self.doctypes["organization"]
        fields = self.fields.get("organization_exclusion_fields", ["name", "organization_name", "website"])
        rows, start = [], 0
        while True:
            page = self.api.get_list(doctype, fields=fields, limit=500, start=start)
            rows.extend(page)
            if len(page) < 500:
                break
            start += len(page)
        # Projection only: exclude CRM metadata and irrelevant fields.
        name_field = self.fields.get("organization_name", "organization_name")
        website_field = self.fields.get("organization_website", "website")
        projected = []
        for row in rows:
            item = {"name": row.get("name")}
            if row.get(name_field):
                item["organization_name"] = row[name_field]
            if row.get(website_field):
                item["website"] = row[website_field]
            if item["name"] or item.get("organization_name") or item.get("website"):
                projected.append(item)
        return projected

    def assessment_categories(self, assessment):
        parent_dt = self.doctypes["assessment_category"]
        names = sorted({r["assessment_category"] for r in assessment.get("assessment_questions", []) if r.get("assessment_category")})
        result = []
        for name in names:
            doc = self.api.get_doc(parent_dt, name)
            result.append({k: doc.get(k) for k in ("name", "category_name", "description", "applicable_document_type", "applicable_document") if doc.get(k) is not None})
        return result
