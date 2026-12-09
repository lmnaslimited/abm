import copy
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock

from abm_cli.cli import build_parser, run_prepare
from abm_cli.collect import collect
from abm_cli.contract import load_contract, validate_result
from abm_cli.crm import CRMService
from abm_cli.collect import package_hashes


PRODUCTS = ["LENS CPQ", "Tender Intelligence", "LENSIPS"]
QUESTION_ROWS = [
    ("Lead Identity and Current Employment", 10, 1),
    ("Lead Role and Influence", 10, 1),
    ("Lead Product-Line Contact Mapping", 25, 1),
    ("Lead - LENS CPQ Stakeholder Fit", 10, 0),
    ("Lead - Tender Intelligence Stakeholder Fit", 10, 0),
    ("Lead - LENSIPS Stakeholder Fit", 10, 0),
    ("Lead Buying or Change Signals", 10, 0),
    ("Lead Public Engagement Route", 10, 1),
    ("Lead Evidence Quality", 5, 0),
]


def lead_contract():
    doc_fields = [
        {"fieldname": name, "label": name, "fieldtype": "Data"}
        for name in ("organization", "linkedin", "custom_products", "job_title", "email",
                     "mobile_no", "custom_linkedin", "phone", "first_name", "last_name", "status")
    ]
    return json.dumps({
        "assessments": {"items": {
            "type": "array",
            "required": ["assessment", "document"],
            "properties": {
                "assessment": {"required": ["territory", "document_type", "document", "assessment_template", "assessment_questions"],
                               "fields": [
                                   {"fieldname": "territory"}, {"fieldname": "document_type"},
                                   {"fieldname": "document"}, {"fieldname": "assessment_template"},
                                   {"fieldname": "assessment_questions", "child_schema": {"fields": []}},
                               ], "instructions": ["Configured qualification threshold: 75.0.",
                                                    "Configured qualification_limit: 6."]},
                "document": {"doctype": "CRM Lead", "required": ["first_name", "status", "organization"],
                             "fields": doc_fields},
                "crm_assessment_id": {"type": "string"},
            }, "instructions": ["Include the exact prepared CRM Assessment ID in top-level crm_assessment_id."]
        }, "type": "array"},
        "assessment_lookup_source": {"type": "array", "items": {"fields": []}},
    })


def lead_prepared(*, website="https://transformer.example/", empty_category=None):
    questions = []
    for idx, (category, weight, mandatory) in enumerate(QUESTION_ROWS, 1):
        if category == empty_category:
            sources = []
        else:
            sources = [{"source_name": "LinkedIn - Company, People and Hiring Signals",
                        "url": "https://www.linkedin.com/"}]
            if category == "Lead Buying or Change Signals":
                sources.insert(0, {"source_name": "Industry Jobs Board", "url": "https://jobs.example/"})
        instruction = ("Verify the individual LinkedIn profile. If unverifiable, mark Insufficient, rating 0 and Low confidence."
                       if category == "Lead Public Engagement Route" else f"Configured instructions {idx}")
        questions.append({
            "name": f"question-{idx}", "assessment_category": category, "question": f"Question {idx}",
            "weightage": weight, "close_ended": 1, "mandatory": mandatory,
            "additional_lookup_sources": json.dumps(sources), "ai_prompt_instructions": instruction,
        })
    return {
        "prepared_from_template": "T-LEAD",
        "master_prompt": "LinkedIn-first research: identify transformer stakeholders.",
        "result_contract": lead_contract(), "assessment_questions": questions,
        "lookup_sources": [
            {"lookup_source": "Organization Official Website", "url": None},
            {"lookup_source": "Industry Journal", "url": "https://journal.example/"},
        ],
    }


def lead_metadata():
    return {"name": "CRM Lead", "fields": [
        {"fieldname": "organization", "label": "Organization", "fieldtype": "Data"},
        {"fieldname": "linkedin", "label": "LinkedIn", "fieldtype": "Data"},
        {"fieldname": "custom_products", "label": "Products", "fieldtype": "Data"},
        {"fieldname": "job_title", "label": "Job Title", "fieldtype": "Data"},
        {"fieldname": "email", "label": "Email", "fieldtype": "Data"},
        {"fieldname": "mobile_no", "label": "Mobile No", "fieldtype": "Data"},
        {"fieldname": "custom_linkedin", "label": "LinkedIn", "fieldtype": "Data"},
        {"fieldname": "phone", "label": "Phone", "fieldtype": "Data"},
        {"fieldname": "first_name", "label": "First Name", "fieldtype": "Data"},
        {"fieldname": "last_name", "label": "Last Name", "fieldtype": "Data"},
        {"fieldname": "status", "label": "Status", "fieldtype": "Link", "options": "CRM Lead Status"},
    ]}


def fake_crm(*, website="https://transformer.example/", empty_category=None, prior=None):
    crm = Mock()
    crm.doctypes = {"organization": "CRM Organization", "lead": "CRM Lead", "product": "CRM Product",
                    "crm_assessment": "CRM Assessment", "assessment_category": "Assessment Category"}
    org = {"name": "ORG-1", "organization_name": "Transformer Example", "website": website,
           "linkedin": None, "territory": "Bulgaria", "industry": "Transformer Manufacturing",
           "company_description": "Capacity is stated as 5000 in one record and 10000 in a later announcement."}
    crm.settings.return_value = {
        "default_territory": "Europe", "enable_abm_source_creation": 1,
        "assessment_templates": [
            {"document_type": "CRM Lead", "document": None, "assessment_template": "T-LEAD",
             "disable_document_creation": 0, "qualification_threshold": 75.0,
             "qualification_limit": 6, "set_0_score_on_unqualified_mandatory_question": 1},
            {"document_type": "CRM Organization", "document": None, "assessment_template": "T-ORG"},
            *[{"document_type": "CRM Product", "document": product} for product in PRODUCTS],
        ],
    }
    api = crm.api
    api.get_doc.side_effect = lambda doctype, name: org if doctype == "CRM Organization" else lead_metadata()
    prepared = lead_prepared(website=website, empty_category=empty_category)
    parent = {
        "doctype": "CRM Assessment", "assessment_template": "T-LEAD", "territory": "Bulgaria",
        "document_type": "CRM Lead", "reference_doctype": "CRM Organization", "reference_document": "ORG-1",
        "master_prompt": prepared["master_prompt"], "result_contract": prepared["result_contract"],
        "assessment_questions": copy.deepcopy(prepared["assessment_questions"]),
        "lookup_sources": copy.deepcopy(prepared["lookup_sources"]),
    }
    crm.resolve_template.return_value = ("T-LEAD", crm.settings.return_value["assessment_templates"][0])
    crm.prepare_assessment.return_value = (parent, prepared)
    crm.find_prepared_lead_assessment.return_value = None
    crm.assessment_categories.return_value = [{"name": row[0], "category_name": row[0]} for row in QUESTION_ROWS]
    crm.prior_organization_assessment.return_value = prior or {
        "status": "absent", "assessment_id": None, "reason": "No completed assessment.",
        "considered_assessments": [{"name": "AS-OLD", "workflow_state": "AI Discovery"}],
    }
    return crm, org


class LeadPreparationTests(unittest.TestCase):
    def run_lead(self, crm, root):
        args = build_parser().parse_args(["prepare", "--org", "ORG-1", "--lead"])
        args.out = root / "runs"
        run_prepare(args, {"package": {"output_dir": str(root / "runs")}}, crm)
        run_folder = next((root / "runs").glob("LEAD-ORG-1/*"))
        package = run_folder / "package"
        return run_folder, package

    def test_lead_package_is_read_only_and_preserves_crm_source_associations(self):
        crm, _ = fake_crm()
        with tempfile.TemporaryDirectory() as tmp:
            run, package = self.run_lead(crm, Path(tmp))
            self.assertEqual(sorted(p.name for p in package.iterdir()), [
                "assessment_categories.json", "crm_assessment.json",
            ])
            with zipfile.ZipFile(run / "LEAD-ORG-1.zip") as archive:
                self.assertEqual(sorted(archive.namelist()), ["assessment_categories.json", "crm_assessment.json"])
            packaged = json.loads((package / "crm_assessment.json").read_text())
            self.assertNotIn("name", packaged)
            self.assertEqual(packaged["reference_document"], "ORG-1")
            self.assertEqual(packaged["reference_organization"]["name"], "ORG-1")
            self.assertEqual(packaged["lookup_sources"][0], {
                "lookup_source": "Organization Official Website", "url": "https://transformer.example/"})
            self.assertEqual(packaged["lead_source_validation"]["territory"], "Bulgaria")
            self.assertEqual(len(packaged["lead_source_validation"]["categories"]), 9)
            self.assertTrue(all(row["status"] == "populated" for row in packaged["lead_source_validation"]["categories"]))
            self.assertEqual(packaged["assessment_questions"][6]["additional_lookup_sources"],
                             crm.prepare_assessment.return_value[1]["assessment_questions"][6]["additional_lookup_sources"])
            self.assertTrue(all("Organization Official Website" not in row["source_names"]
                                for row in packaged["lead_source_validation"]["questions"]))
            self.assertEqual(packaged["master_prompt"], crm.prepare_assessment.return_value[1]["master_prompt"])
            self.assertEqual(packaged["prior_organization_assessment"]["status"], "absent")
            self.assertEqual(packaged["prior_organization_assessment"]["considered_assessments"][0]["workflow_state"], "AI Discovery")
            self.assertEqual(packaged["lead_question_validation"]["weights"], [row[1] for row in QUESTION_ROWS])
            self.assertEqual(packaged["lead_question_validation"]["mandatory_flags"], [row[2] for row in QUESTION_ROWS])
            contract = json.loads(packaged["result_contract"])
            props = contract["assessments"]["items"]["properties"]
            self.assertNotIn("crm_assessment_id", props)
            document = props["document"]
            by_name = {row["fieldname"]: row for row in document["fields"]}
            self.assertIn("custom_products", document["required"])
            self.assertIn("custom_linkedin", document["required"])
            self.assertIn("LENS CPQ, Tender Intelligence, LENSIPS", by_name["custom_products"]["description"])
            self.assertIn("company LinkedIn", by_name["linkedin"]["description"])
            self.assertIn("individual", by_name["custom_linkedin"]["description"])
            self.assertIn("crm_assessment_id", " ".join(props["assessment"]["instructions"]).casefold())
            self.assertEqual(packaged["lead_contract_validation"]["qualification_limit"], 6)
        crm.prepare_assessment.assert_called_once()
        self.assertFalse(crm.prepare_assessment.call_args.kwargs["persist"])
        crm.api.insert.assert_not_called()
        crm.api.update.assert_not_called()
        crm.organization_exclusions.assert_not_called()
        self.assertFalse(any("Assessment Lookup Source" in str(call) for call in crm.api.get_doc.call_args_list))

    def test_existing_prepared_lead_assessment_is_reused_without_creating_another(self):
        crm, _ = fake_crm()
        existing = {
            **crm.prepare_assessment.return_value[0], "name": "CRM-ASS-LEAD-1",
            "territory": "Europe",
        }
        crm.find_prepared_lead_assessment.return_value = existing
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            args = build_parser().parse_args(["prepare", "--org", "ORG-1", "--lead"])
            args.out = root / "runs"
            run_prepare(args, {"package": {"output_dir": str(root / "runs")}}, crm)
            package = root / "runs" / "CRM-ASS-LEAD-1"
            run_folder = next(package.iterdir())
            assessment = json.loads((run_folder / "package" / "crm_assessment.json").read_text())
        self.assertEqual(assessment["name"], "CRM-ASS-LEAD-1")
        self.assertEqual(assessment["territory"], "Europe")
        self.assertNotIn("lead_package_only", assessment["abm_configuration"])
        crm.find_prepared_lead_assessment.assert_called_once_with("ORG-1", "T-LEAD", None)
        crm.prepare_assessment.assert_not_called()
        crm.api.insert.assert_not_called()
        crm.api.update.assert_not_called()

    def test_missing_website_is_reported_without_substitution(self):
        crm, _ = fake_crm(website=None)
        with tempfile.TemporaryDirectory() as tmp:
            _, package = self.run_lead(crm, Path(tmp))
            assessment = json.loads((package / "crm_assessment.json").read_text())
            self.assertIsNone(assessment["lookup_sources"][0]["url"])
            self.assertEqual(assessment["lead_source_validation"]["website_source"]["status"], "missing")

    def test_missing_category_population_is_reported_not_remapped(self):
        crm, _ = fake_crm(empty_category="Lead - Tender Intelligence Stakeholder Fit")
        with tempfile.TemporaryDirectory() as tmp:
            _, package = self.run_lead(crm, Path(tmp))
            report = json.loads((package / "crm_assessment.json").read_text())["lead_source_validation"]
            row = next(row for row in report["categories"]
                       if row["assessment_category"] == "Lead - Tender Intelligence Stakeholder Fit")
            self.assertEqual(row["status"], "no_sources_populated")
            self.assertIn("inspect Assessment Category mappings", row["validation_message"])

    def test_approved_prior_assessment_is_preserved_as_a_distinct_artifact_value(self):
        prior = {"status": "found", "assessment_id": "AS-APPROVED", "workflow_state": "Approved",
                 "assessment_template": "T-ORG", "assessment": {
                     "assessment_questions": [{"question": "Capacity", "ai_supporting_evidence": "<p>5000 units</p>"}],
                     "lookup_sources": [{"lookup_source": "Company Site", "url": "https://transformer.example/"}],
                 }}
        crm, _ = fake_crm(prior=prior)
        with tempfile.TemporaryDirectory() as tmp:
            _, package = self.run_lead(crm, Path(tmp))
            saved = json.loads((package / "crm_assessment.json").read_text())["prior_organization_assessment"]
            self.assertEqual(saved["assessment_id"], "AS-APPROVED")
            self.assertEqual(saved["assessment"]["assessment_questions"], prior["assessment"]["assessment_questions"])

    def test_live_field_or_question_configuration_mismatch_fails_with_field_context(self):
        crm, _ = fake_crm()
        crm.api.get_doc.side_effect = lambda doctype, name: (
            {**lead_metadata(), "fields": [f for f in lead_metadata()["fields"] if f["fieldname"] != "custom_products"]}
            if doctype == "DocType" else {"name": "ORG-1", "territory": "Bulgaria", "website": "https://transformer.example/"}
        )
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(ValueError, "custom_products"):
            self.run_lead(crm, Path(tmp))


class PackageOnlyLeadCollectionTests(unittest.TestCase):
    def test_collect_accepts_lead_package_with_no_assessment_id_or_exclusion_file(self):
        fixture = Path(__file__).parent / "fixtures" / "crm_assessment_00290"
        assessment = json.loads((fixture / "package" / "crm_assessment.json").read_text())
        result = json.loads((fixture / "results.json").read_text())
        contract = load_contract(assessment)
        assessment.pop("name", None)
        assessment["document_type"] = "CRM Lead"
        assessment["document"] = None
        assessment["reference_doctype"] = "CRM Organization"
        assessment["reference_document"] = "ORG-LEAD-1"
        assessment["reference_organization"] = {"name": "ORG-LEAD-1", "organization_name": "Example Transformers"}
        assessment["abm_configuration"].update({"document_type": "CRM Lead", "document": None,
            "lead_package_only": 1, "qualification_threshold": 0, "qualification_limit": 6,
            "enable_abm_source_creation": 0})
        contract["document_creation_enabled"] = True
        contract["source_creation_enabled"] = False
        contract["assessments"]["items"]["properties"]["document"].update({
            "doctype": "CRM Lead", "required": ["first_name", "status", "organization", "custom_products", "custom_linkedin"],
            "fields": [{"fieldname": name, "required": name in {"first_name", "status", "organization", "custom_products", "custom_linkedin"}}
                       for name in ("first_name", "last_name", "status", "organization", "custom_products", "custom_linkedin",
                                    "linkedin", "job_title", "email", "mobile_no", "phone")],
        })
        contract["assessments"]["items"]["properties"].pop("crm_assessment_id", None)
        assessment["result_contract"] = json.dumps(contract)
        result["assessments"] = result["assessments"][:2]
        result["assessment_lookup_source"] = []
        for index, item in enumerate(result["assessments"], 1):
            item.pop("crm_assessment_id", None)
            item["assessment"]["document_type"] = "CRM Lead"
            item["assessment"]["document"] = None
            item["document"] = {
                "first_name": f"Contact{index}", "last_name": "Example", "status": "New",
                "organization": "Example Transformers", "custom_products": "LENS CPQ",
                "custom_linkedin": f"https://www.linkedin.com/in/contact-{index}",
            }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); package = root / "package"; package.mkdir()
            (package / "crm_assessment.json").write_text(json.dumps(assessment))
            (package / "assessment_categories.json").write_text(json.dumps({"categories": []}))
            self.assertEqual(set(package_hashes(package)), {"crm_assessment.json", "assessment_categories.json"})
            result_path = root / "result.json"; result_path.write_text(json.dumps(result))
            report = collect(result_path, package, package / "collected")
        self.assertEqual(report["prepared_candidate_mapping"], "package_only_new_lead_assessments")
        self.assertEqual(report["candidate_count"], 2)
        self.assertEqual(report["qualification_eligible_count"], 2)
        self.assertFalse(report["crm_writeback_performed"])


class ReadOnlyCRMPreparationTests(unittest.TestCase):
    def test_persist_false_never_inserts_a_crm_assessment(self):
        api = Mock()
        api.call.return_value = {
            "master_prompt": "prompt", "result_contract": "{}", "assessment_questions": [],
            "lookup_sources": [], "prepared_from_template": "TPL",
        }
        service = CRMService(api, {"prepare_assessment_method": "prepare_assessment",
            "doctypes": {"crm_assessment": "CRM Assessment", "organization": "CRM Organization",
                        "lead": "CRM Lead", "product": "CRM Product"}})
        parent, prepared = service.prepare_assessment("TPL", "Bulgaria", "lead", organization="ORG-1", persist=False)
        self.assertIsNone(parent.get("name"))
        self.assertEqual(parent["reference_document"], "ORG-1")
        api.insert.assert_not_called()


if __name__ == "__main__":
    unittest.main()
