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
                           template_config: dict | None = None, *, persist: bool = True):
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
        if created is None and persist:
            created = self.api.insert(doc)
        if created is None:
            created = doc
        return created, prepared

    def prior_organization_assessment(self, organization: str, organization_template: str | None):
        """Return the newest approved/completed assessment for this exact Organization/template."""
        if not organization_template:
            return {"status": "absent", "assessment_id": None,
                    "reason": "ABM Settings has no unique CRM Organization assessment template.",
                    "considered_assessments": []}
        doctype = self.doctypes["crm_assessment"]
        rows = self.api.get_list(
            doctype,
            fields=["name", "document_type", "document", "assessment_template",
                    "workflow_state", "reference_doctype", "reference_document", "modified"],
            filters=[[doctype, "document_type", "=", self.doctypes["organization"]],
                     [doctype, "document", "=", organization],
                     [doctype, "assessment_template", "=", organization_template]],
            limit=500,
        )
        candidates = []
        accepted = []
        for row in rows:
            name = row.get("name")
            if not name:
                continue
            detail = self.api.get_doc(doctype, name)
            state = str(detail.get("workflow_state") or "").strip()
            exact = (
                detail.get("document_type") == self.doctypes["organization"]
                and detail.get("document") == organization
                and detail.get("assessment_template") == organization_template
                and detail.get("reference_document") in (None, "", organization)
                and detail.get("reference_doctype") in (None, "", self.doctypes["organization"])
            )
            candidates.append({"name": name, "workflow_state": state or None,
                               "assessment_template": detail.get("assessment_template"),
                               "document_type": detail.get("document_type"),
                               "document": detail.get("document"), "modified": detail.get("modified")})
            if exact and state.casefold() in {"approved", "complete", "completed"}:
                accepted.append(detail)
        accepted.sort(key=lambda item: str(item.get("modified") or ""), reverse=True)
        if not accepted:
            return {"status": "absent", "assessment_id": None,
                    "reason": "No approved/completed CRM Organization assessment matched the exact Organization and configured template.",
                    "considered_assessments": candidates}
        chosen = accepted[0]
        return {"status": "found", "assessment_id": chosen.get("name"),
                "workflow_state": chosen.get("workflow_state"),
                "assessment_template": chosen.get("assessment_template"),
                "document_type": chosen.get("document_type"), "document": chosen.get("document"),
                "reference_doctype": chosen.get("reference_doctype"),
                "reference_document": chosen.get("reference_document"),
                "assessment": chosen}

    def find_prepared_lead_assessment(self, organization: str, template: str, assessment_id: str | None = None):
        """Read an existing prepared Lead Assessment without creating or updating it."""
        doctype = self.doctypes["crm_assessment"]
        if assessment_id:
            candidate = self.api.get_doc(doctype, assessment_id)
            rows = [candidate]
        else:
            rows = self.api.get_list(
                doctype,
                fields=["name", "document_type", "document", "assessment_template",
                        "reference_doctype", "reference_document", "territory", "modified"],
                filters=[[doctype, "document_type", "=", self.doctypes["lead"]],
                         [doctype, "reference_doctype", "=", self.doctypes["organization"]],
                         [doctype, "reference_document", "=", organization],
                         [doctype, "assessment_template", "=", template]],
                limit=500,
            )
        matches = []
        for row in rows:
            name = row.get("name")
            if not name:
                continue
            detail = row if row.get("assessment_questions") is not None else self.api.get_doc(doctype, name)
            if (detail.get("document_type") == self.doctypes["lead"]
                    and detail.get("assessment_template") == template
                    and detail.get("reference_doctype") == self.doctypes["organization"]
                    and detail.get("reference_document") == organization):
                matches.append(detail)
            elif assessment_id:
                raise ValueError(
                    f"CRM Assessment {assessment_id} does not match CRM Lead template {template} "
                    f"and reference Organization {organization}."
                )
        if len(matches) > 1:
            raise ValueError(
                f"Multiple prepared CRM Lead Assessments match Organization {organization} and template {template}: "
                f"{sorted(row['name'] for row in matches)}. Pass --assessment-id to select one."
            )
        return matches[0] if matches else None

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
