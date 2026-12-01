import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from abm_cli.collect import collect
from abm_cli.contract import load_contract, validate_result
from abm_cli.confirm import confirm


FIXTURE = Path(__file__).parent / "fixtures" / "crm_assessment_00290"
PACKAGE = FIXTURE / "package"


def inputs():
    assessment = json.loads((PACKAGE / "crm_assessment.json").read_text())
    result_path = FIXTURE / "results.json"
    result = json.loads(result_path.read_text())
    categories = json.loads((PACKAGE / "assessment_categories.json").read_text())
    return assessment, result, load_contract(assessment), {r["category_name"] for r in categories["categories"]}


class ActualResultRegressionTests(unittest.TestCase):
    def test_complete_actual_result_passes_and_is_not_modified(self):
        assessment, result, contract, categories = inputs()
        result_path = FIXTURE / "results.json"
        before = hashlib.sha256(result_path.read_bytes()).hexdigest()
        with tempfile.TemporaryDirectory() as temp:
            report = collect(result_path, PACKAGE, Path(temp) / "collected")
        after = hashlib.sha256(result_path.read_bytes()).hexdigest()
        self.assertEqual(before, after)
        self.assertEqual(report["status"], "VALIDATED_AND_STAGED_NOT_IMPORTED")
        self.assertEqual(report["candidate_count"], 3)
        self.assertEqual(report["qualification_eligible_count"], 3)
        self.assertEqual(report["new_lookup_source_count"], 3)
        self.assertEqual(validate_result(result, contract, assessment, category_values=categories)["candidate_count"], 3)

    def test_failed_revalidation_removes_success_looking_stage(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "collected"
            collect(FIXTURE / "results.json", PACKAGE, out)
            bad = Path(temp) / "bad.json"
            bad.write_text('{"assessments": [], "assessment_lookup_source": [], "unexpected": true}')
            with self.assertRaises(ValueError):
                collect(bad, PACKAGE, out)
            self.assertFalse((out / "validated_result.json").exists())
            self.assertFalse((out / "validation_report.json").exists())

    def assert_invalid(self, result, assessment=None):
        assessment0, _, contract, categories = inputs()
        validate_result(result, contract, assessment or assessment0, category_values=categories)

    def test_top_level_exact_keys(self):
        assessment, result, _, _ = inputs()
        for mutation in (lambda x: x.pop("assessment_lookup_source"),
                         lambda x: x.update(extra=True)):
            bad = copy.deepcopy(result); mutation(bad)
            with self.assertRaisesRegex(ValueError, "exactly"):
                self.assert_invalid(bad, assessment)

    def test_question_omitted_changed_duplicate_and_extra_rejected(self):
        assessment, result, _, _ = inputs()
        bad = copy.deepcopy(result); bad["assessments"][0]["assessment"]["assessment_questions"].pop()
        with self.assertRaisesRegex(ValueError, "question count"):
            self.assert_invalid(bad, assessment)
        bad = copy.deepcopy(result); bad["assessments"][0]["assessment"]["assessment_questions"][0]["question"] += "?"
        with self.assertRaisesRegex(ValueError, "question"):
            self.assert_invalid(bad, assessment)
        bad = copy.deepcopy(result); qs = bad["assessments"][0]["assessment"]["assessment_questions"]; qs[1] = copy.deepcopy(qs[0])
        with self.assertRaisesRegex(ValueError, "assessment_category|question|weightage|close_ended"):
            self.assert_invalid(bad, assessment)
        bad = copy.deepcopy(result); bad["assessments"][0]["assessment"]["assessment_questions"][0]["score"] = 1
        with self.assertRaisesRegex(ValueError, "unsupported question"):
            self.assert_invalid(bad, assessment)

    def test_configuration_ai_evidence_and_document_fields_are_checked(self):
        assessment, result, _, _ = inputs()
        bad = copy.deepcopy(result); bad["assessments"][0]["assessment"]["assessment_questions"][0]["weightage"] = 2
        with self.assertRaisesRegex(ValueError, "differs from prepared"):
            self.assert_invalid(bad, assessment)
        bad = copy.deepcopy(result); bad["assessments"][0]["assessment"]["assessment_questions"][0]["ai_confidence"] = "Certain"
        with self.assertRaisesRegex(ValueError, "ai_confidence"):
            self.assert_invalid(bad, assessment)
        bad = copy.deepcopy(result); bad["assessments"][0]["assessment"]["assessment_questions"][0]["ai_supporting_evidence"] = "<p>Finding only</p>"
        with self.assertRaisesRegex(ValueError, "seven required sections"):
            self.assert_invalid(bad, assessment)
        bad = copy.deepcopy(result); bad["assessments"][0]["document"]["name"] = "FAKE-ID"
        with self.assertRaisesRegex(ValueError, "non-writable"):
            self.assert_invalid(bad, assessment)

    def test_supplied_source_and_qualification_limit_are_enforced(self):
        assessment, result, _, _ = inputs()
        bad = copy.deepcopy(result)
        supplied = json.loads(assessment["assessment_questions"][0]["additional_lookup_sources"])[0]
        bad["assessment_lookup_source"][0] = supplied
        with self.assertRaisesRegex(ValueError, "duplicates"):
            self.assert_invalid(bad, assessment)
        assessment["abm_configuration"]["qualification_limit"] = 2
        with self.assertRaisesRegex(ValueError, "qualification-eligible"):
            self.assert_invalid(copy.deepcopy(result), assessment)

    def test_mandatory_zero_rule_comes_from_prepared_configuration(self):
        assessment, result, contract, categories = inputs()
        assessment["abm_configuration"]["qualification_threshold"] = 0
        assessment["abm_configuration"]["qualification_limit"] = 2
        q = result["assessments"][0]["assessment"]["assessment_questions"][0]
        q["ai_rating"], q["ai_evidence_status"], q["ai_confidence"] = 0, "Insufficient", "Low"
        q["ai_supporting_evidence"] = q["ai_supporting_evidence"].replace(
            "<strong>Evidence classification:</strong> Supported | <strong>AI confidence:</strong> High | <strong>AI rating:</strong> 1.0 | <strong>Weighted score:</strong> 15.00 / 15.00",
            "<strong>Evidence classification:</strong> Insufficient | <strong>AI confidence:</strong> Low | <strong>AI rating:</strong> Not assigned | <strong>Weighted score:</strong> Not scored",
        )
        validation = validate_result(result, contract, assessment, category_values=categories)
        self.assertEqual(validation["qualification_eligible_count"], 2)
        assessment["abm_configuration"]["set_0_score_on_unqualified_mandatory_question"] = 0
        assessment["abm_configuration"]["qualification_limit"] = 3
        validation = validate_result(result, contract, assessment, category_values=categories)
        self.assertEqual(validation["qualification_eligible_count"], 3)

    def test_confirm_dry_run_uses_live_metadata_and_performs_no_writes(self):
        class ReadOnlyCRM:
            def __init__(self): self.writes = 0
            def get_doc(self, doctype, name):
                metadata = {
                    "CRM Organization": ["organization_name", "website", "company_description", "no_of_employees", "currency", "annual_revenue"],
                    "Assessment Lookup Source": ["source_name", "url", "disabled", "applicable_territories", "applicable_assessment_categories"],
                    "CRM Assessment": ["territory", "document_type", "document", "assessment_template", "assessment_questions", "lookup_sources"],
                    "Assessment Questions": ["assessment_category", "question", "weightage", "close_ended", "mandatory", "additional_lookup_sources", "ai_prompt_instructions", "ai_rating", "ai_evidence_status", "ai_confidence", "ai_supporting_evidence"],
                    "Assessment Lookup Sources": ["lookup_source", "url"], "Territories": ["territory"],
                    "Assessment Categories": ["assessment_category"],
                }
                options = {"applicable_territories":"Territories", "applicable_assessment_categories":"Assessment Categories",
                           "assessment_questions":"Assessment Questions", "lookup_sources":"Assessment Lookup Sources"}
                return {"name": name, "autoname":"field:organization_name" if name == "CRM Organization" else None,
                        "fields": [{"fieldname": f, "fieldtype": "Table" if f in options else "Data", "options":options.get(f)} for f in metadata[name]]}
            def get_list(self, doctype, **kwargs): return []
            def insert(self, doc): self.writes += 1; raise AssertionError("dry-run attempted a CRM write")
            def update(self, *args, **kwargs): self.writes += 1; raise AssertionError("dry-run attempted a CRM write")

        with tempfile.TemporaryDirectory() as temp:
            run = Path(temp)
            package = run / "package"; package.mkdir()
            for filename in ("crm_assessment.json", "assessment_categories.json"):
                (package / filename).write_bytes((PACKAGE / filename).read_bytes())
            collect(FIXTURE / "results.json", package, package / "collected")
            api = ReadOnlyCRM()
            report = confirm(package, api, apply=False)
            self.assertEqual(report["status"], "DRY_RUN_NO_WRITES")
            self.assertEqual(len(report["planned_operations"]), 6)
            self.assertEqual(api.writes, 0)

    def test_mocked_import_verifies_readback_and_completed_retry_is_idempotent(self):
        class MockCRM:
            def __init__(self, *, fail_org_readback=False, mismatch_org_readback=False):
                self.docs = {}; self.writes = 0; self.assessments = 0
                self.fail_org_readback = fail_org_readback
                self.mismatch_org_readback = mismatch_org_readback
            def get_doc(self, doctype, name):
                metadata = {
                    "CRM Organization": ["organization_name", "no_of_employees", "currency", "annual_revenue", "website", "company_description"],
                    "Assessment Lookup Source": ["source_name", "url", "disabled", "applicable_territories", "applicable_assessment_categories"],
                    "CRM Assessment": ["territory", "document_type", "document", "assessment_template", "assessment_questions", "lookup_sources"],
                    "Assessment Questions": ["assessment_category", "question", "weightage", "close_ended", "mandatory", "additional_lookup_sources", "ai_prompt_instructions", "ai_rating", "ai_evidence_status", "ai_confidence", "ai_supporting_evidence"],
                    "Assessment Lookup Sources": ["lookup_source", "url"], "Territories": ["territory"],
                    "Assessment Categories": ["assessment_category"],
                }
                if doctype == "DocType":
                    options = {"applicable_territories":"Territories", "applicable_assessment_categories":"Assessment Categories",
                               "assessment_questions":"Assessment Questions", "lookup_sources":"Assessment Lookup Sources"}
                    return {"name": name, "autoname":"field:organization_name" if name == "CRM Organization" else None,
                            "fields": [{"fieldname": f, "fieldtype": "Table MultiSelect" if f.startswith("applicable_") else ("Table" if f in options else "Data"), "options":options.get(f)} for f in metadata[name]]}
                record = copy.deepcopy(self.docs[(doctype, name)])
                if doctype == "CRM Organization" and self.fail_org_readback:
                    self.fail_org_readback = False
                    raise RuntimeError("simulated transient read-back failure")
                if doctype == "CRM Organization" and self.mismatch_org_readback:
                    record["website"] = "https://wrong.example/"
                return record
            def get_list(self, doctype, *, fields=None, filters=None, **kwargs):
                rows = [doc for (dt, _), doc in self.docs.items() if dt == doctype]
                if filters:
                    _, field, op, value = filters[0]
                    rows = [row for row in rows if row.get(field) == value]
                return [{field: row.get(field) for field in fields} for row in rows]
            def insert(self, doc):
                self.writes += 1
                doctype = doc["doctype"]
                name = doc.get("organization_name") or doc.get("source_name")
                if doctype == "CRM Assessment":
                    self.assessments += 1; name = f"CRM-ASS-IMPORTED-{self.assessments}"
                record = {k: copy.deepcopy(v) for k, v in doc.items() if k != "doctype"}
                record["name"] = name
                self.docs[(doctype, name)] = record
                return {"name": name}

        with tempfile.TemporaryDirectory() as temp:
            package = Path(temp) / "package"; package.mkdir()
            for filename in ("crm_assessment.json", "assessment_categories.json"):
                (package / filename).write_bytes((PACKAGE / filename).read_bytes())
            collect(FIXTURE / "results.json", package, package / "collected")
            api = MockCRM(fail_org_readback=True)
            with self.assertRaisesRegex(RuntimeError, "transient read-back"):
                confirm(package, api, apply=True)
            manifest = json.loads((package / "collected" / "import_manifest.json").read_text())
            self.assertEqual(manifest["status"], "failed")
            report = confirm(package, api, apply=True)
            self.assertEqual(report["status"], "IMPORTED_AND_READ_BACK_VERIFIED")
            self.assertEqual(len(api.docs), 9)  # three Organizations, three assessments, three new sources
            self.assertEqual(api.assessments, 3)
            for (doctype, _), doc in api.docs.items():
                if doctype == "CRM Assessment":
                    self.assertEqual(doc["document_type"], "CRM Organization")
                    self.assertEqual(len(doc["assessment_questions"]), 17)
                    self.assertTrue(all("score" not in row and "rating" not in row and "accept_ai" not in row for row in doc["assessment_questions"]))
                    self.assertEqual(len(doc["lookup_sources"]), 7)
            before = api.writes
            retry = confirm(package, api, apply=True)
            self.assertEqual(retry["status"], "ALREADY_IMPORTED_AND_VERIFIED")
            self.assertEqual(api.writes, before)

    def test_readback_mismatch_fails_import(self):
        class MismatchCRM:
            def __init__(self): self.docs = {}; self.writes = 0
            def get_doc(self, doctype, name):
                fields = {
                    "CRM Organization": ["organization_name", "website", "company_description", "no_of_employees", "currency", "annual_revenue"],
                    "Assessment Lookup Source": ["source_name", "url", "disabled", "applicable_territories", "applicable_assessment_categories"],
                    "CRM Assessment": ["territory", "document_type", "document", "assessment_template", "assessment_questions", "lookup_sources"],
                    "Assessment Questions": ["assessment_category", "question", "weightage", "close_ended", "mandatory", "additional_lookup_sources", "ai_prompt_instructions", "ai_rating", "ai_evidence_status", "ai_confidence", "ai_supporting_evidence"],
                    "Assessment Lookup Sources": ["lookup_source", "url"], "Territories": ["territory"],
                    "Assessment Categories": ["assessment_category"],
                }
                if doctype == "DocType":
                    options = {"applicable_territories":"Territories", "applicable_assessment_categories":"Assessment Categories",
                               "assessment_questions":"Assessment Questions", "lookup_sources":"Assessment Lookup Sources"}
                    return {"name": name, "autoname":"field:organization_name" if name == "CRM Organization" else None,
                            "fields": [{"fieldname": f, "fieldtype": "Table MultiSelect" if f.startswith("applicable_") else ("Table" if f in options else "Data"), "options":options.get(f)} for f in fields[name]]}
                doc = copy.deepcopy(self.docs[(doctype, name)])
                if doctype == "CRM Organization": doc["website"] = "https://wrong.example/"
                return doc
            def get_list(self, doctype, **kwargs): return []
            def insert(self, doc):
                self.writes += 1; name = doc.get("organization_name") or doc.get("source_name") or "new-assessment"
                self.docs[(doc["doctype"], name)] = {k: copy.deepcopy(v) for k,v in doc.items() if k != "doctype"}
                self.docs[(doc["doctype"], name)]["name"] = name
                return {"name": name}

        with tempfile.TemporaryDirectory() as temp:
            package = Path(temp) / "package"; package.mkdir()
            for filename in ("crm_assessment.json", "assessment_categories.json"):
                (package / filename).write_bytes((PACKAGE / filename).read_bytes())
            collect(FIXTURE / "results.json", package, package / "collected")
            with self.assertRaisesRegex(RuntimeError, "Organization read-back mismatch"):
                confirm(package, MismatchCRM(), apply=True)


if __name__ == "__main__":
    unittest.main()
