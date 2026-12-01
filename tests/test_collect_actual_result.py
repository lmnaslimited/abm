import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from abm_cli.collect import collect
from abm_cli.contract import load_contract, validate_result
from abm_cli.confirm import confirm
import abm_cli.confirm as confirm_module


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

    def test_duplicate_candidates_by_legal_name_and_domain_are_rejected(self):
        assessment, result, _, _ = inputs()
        bad = copy.deepcopy(result)
        first_name = bad["assessments"][0]["document"]["organization_name"]
        bad["assessments"][1]["document"]["organization_name"] = first_name + " S.p.A."
        bad["assessments"][1]["document"]["website"] = "https://different.example/"
        with self.assertRaisesRegex(ValueError, "duplicates another candidate"):
            self.assert_invalid(bad, assessment)
        bad = copy.deepcopy(result)
        bad["assessments"][1]["document"]["website"] = bad["assessments"][0]["document"]["website"].replace("https://www.", "http://")
        with self.assertRaisesRegex(ValueError, "duplicates another candidate"):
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
        assessment, result, _, _ = inputs()
        assessment["abm_configuration"]["enable_abm_source_creation"] = 0
        with self.assertRaisesRegex(ValueError, "disables lookup-source creation"):
            self.assert_invalid(result, assessment)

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
            def __init__(self): self.writes = 0; self.org_rows = []
            def get_doc(self, doctype, name):
                metadata = {
                    "CRM Organization": ["organization_name", "website", "company_description", "no_of_employees", "currency", "annual_revenue"],
                    "Assessment Lookup Source": ["source_name", "url", "disabled", "applicable_territories", "applicable_assessment_categories"],
                    "CRM Assessment": ["territory", "document_type", "document", "assessment_template", "assessment_questions", "lookup_sources", "reference_doctype", "reference_document", "prepared_from_template"],
                    "Assessment Questions": ["assessment_category", "question", "weightage", "close_ended", "mandatory", "additional_lookup_sources", "ai_prompt_instructions", "ai_rating", "ai_evidence_status", "ai_confidence", "ai_supporting_evidence"],
                    "Assessment Lookup Sources": ["lookup_source", "url"], "Territories": ["territory"],
                    "Assessment Categories": ["assessment_category"],
                }
                options = {"applicable_territories":"Territories", "applicable_assessment_categories":"Assessment Categories",
                           "assessment_questions":"Assessment Questions", "lookup_sources":"Assessment Lookup Sources"}
                return {"name": name, "autoname":"field:organization_name" if name == "CRM Organization" else None,
                        "fields": [{"fieldname": f, "fieldtype": "Table" if f in options else "Data", "options":options.get(f)} for f in metadata[name]]}
            def get_list(self, doctype, *, fields=None, **kwargs):
                if doctype != "CRM Organization": return []
                return [{field: row.get(field) for field in (fields or row.keys())} for row in self.org_rows]
            def insert(self, doc): self.writes += 1; raise AssertionError("dry-run attempted a CRM write")
            def update(self, *args, **kwargs): self.writes += 1; raise AssertionError("dry-run attempted a CRM write")

        with tempfile.TemporaryDirectory() as temp:
            run = Path(temp)
            package = run / "package"; package.mkdir()
            for filename in ("crm_assessment.json", "assessment_categories.json", "organization_exclusion.json"):
                (package / filename).write_bytes((PACKAGE / filename).read_bytes())
            collect(FIXTURE / "results.json", package, package / "collected")
            api = ReadOnlyCRM()
            report = confirm(package, api, apply=False)
            self.assertEqual(report["status"], "DRY_RUN_NO_WRITES")
            self.assertEqual(len(report["planned_operations"]), 6)
            self.assertEqual(api.writes, 0)

    def test_ambiguous_existing_matches_and_disabled_creation_fail_closed(self):
        class ReadOnlyCRM:
            def __init__(self): self.writes = 0; self.org_rows = []
            def get_doc(self, doctype, name):
                metadata = {
                    "CRM Organization": ["organization_name", "website", "company_description", "no_of_employees", "currency", "annual_revenue"],
                    "Assessment Lookup Source": ["source_name", "url", "disabled", "applicable_territories", "applicable_assessment_categories"],
                    "CRM Assessment": ["territory", "document_type", "document", "assessment_template", "assessment_questions", "lookup_sources", "prepared_from_template"],
                    "Assessment Questions": ["assessment_category", "question", "weightage", "close_ended", "mandatory", "additional_lookup_sources", "ai_prompt_instructions", "ai_rating", "ai_evidence_status", "ai_confidence", "ai_supporting_evidence"],
                    "Assessment Lookup Sources": ["lookup_source", "url"], "Territories": ["territory"], "Assessment Categories": ["assessment_category"],
                }
                options = {"assessment_questions":"Assessment Questions", "lookup_sources":"Assessment Lookup Sources",
                           "applicable_territories":"Territories", "applicable_assessment_categories":"Assessment Categories"}
                return {"name": name, "autoname":"field:organization_name" if name == "CRM Organization" else None,
                        "fields": [{"fieldname": f, "fieldtype":"Table" if f in options else "Data", "options":options.get(f)} for f in metadata[name]]}
            def get_list(self, doctype, *, fields=None, **kwargs):
                if doctype != "CRM Organization": return []
                return [{field: row.get(field) for field in (fields or row.keys())} for row in self.org_rows]
            def insert(self, doc): self.writes += 1; raise AssertionError("dry-run attempted a write")

        def prepare_staged(root, *, disable_creation=False):
            package = root / "package"; package.mkdir()
            for filename in ("crm_assessment.json", "assessment_categories.json", "organization_exclusion.json"):
                (package / filename).write_bytes((PACKAGE / filename).read_bytes())
            assessment = json.loads((package / "crm_assessment.json").read_text())
            if disable_creation:
                assessment["abm_configuration"]["disable_document_creation"] = 1
                (package / "crm_assessment.json").write_text(json.dumps(assessment))
            collect(FIXTURE / "results.json", package, package / "collected")
            return package

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            package = prepare_staged(root)
            result = json.loads((FIXTURE / "results.json").read_text())
            first = result["assessments"][0]["document"]
            api = ReadOnlyCRM()
            api.org_rows = [
                {"name":"ORG-NAME-MATCH", "organization_name":first["organization_name"] + " Ltd", "website":"https://other.test"},
                {"name":"ORG-DOMAIN-MATCH", "organization_name":"Unrelated Name", "website":first["website"]},
            ]
            with self.assertRaisesRegex(ValueError, "Ambiguous CRM Organization"):
                confirm(package, api, apply=False)
            self.assertEqual(api.writes, 0)
            second = result["assessments"][1]["document"]
            api.org_rows = [{"name":"ORG-MERGED", "organization_name":first["organization_name"], "website":second["website"]}]
            with self.assertRaisesRegex(ValueError, "same CRM Organization"):
                confirm(package, api, apply=False)
            self.assertEqual(api.writes, 0)

        with tempfile.TemporaryDirectory() as temp:
            package = prepare_staged(Path(temp), disable_creation=True)
            with self.assertRaisesRegex(ValueError, "Document creation is disabled"):
                confirm(package, ReadOnlyCRM(), apply=False)

    def test_confirm_rejects_package_artifact_changes(self):
        class MustNotCallCRM:
            def get_doc(self, *args): raise AssertionError("package integrity must be checked before CRM access")
        with tempfile.TemporaryDirectory() as temp:
            package = Path(temp) / "package"; package.mkdir()
            for filename in ("crm_assessment.json", "assessment_categories.json", "organization_exclusion.json"):
                (package / filename).write_bytes((PACKAGE / filename).read_bytes())
            collect(FIXTURE / "results.json", package, package / "collected")
            with (package / "organization_exclusion.json").open("a") as stream:
                stream.write(" ")
            with self.assertRaisesRegex(ValueError, "changed since collection"):
                confirm(package, MustNotCallCRM(), apply=False)

    def test_confirm_preflights_duplicate_candidates_before_crm_access(self):
        class MustNotCallCRM:
            writes = 0
            def get_doc(self, *args): raise AssertionError("duplicate preflight must run before CRM access")
            def insert(self, *args): self.writes += 1; raise AssertionError("duplicate preflight must run before writes")

        with tempfile.TemporaryDirectory() as temp:
            package = Path(temp) / "package"; package.mkdir()
            for filename in ("crm_assessment.json", "assessment_categories.json", "organization_exclusion.json"):
                (package / filename).write_bytes((PACKAGE / filename).read_bytes())
            collect(FIXTURE / "results.json", package, package / "collected")
            staged = package / "collected" / "validated_result.json"
            result = json.loads(staged.read_text())
            result["assessments"][1]["document"]["organization_name"] = (
                result["assessments"][0]["document"]["organization_name"] + " Ltd."
            )
            staged.write_text(json.dumps(result))
            report_path = package / "collected" / "validation_report.json"
            report = json.loads(report_path.read_text())
            report["result_sha256"] = hashlib.sha256(staged.read_bytes()).hexdigest()
            report_path.write_text(json.dumps(report))
            api = MustNotCallCRM()
            with self.assertRaisesRegex(ValueError, "duplicates another candidate"):
                confirm(package, api, apply=True)
            self.assertEqual(api.writes, 0)

    def test_existing_document_mode_reuses_target_without_creating_source_or_document(self):
        class ExistingDocumentCRM:
            def __init__(self, existing): self.docs = {("CRM Organization", existing["name"]): existing}; self.writes = []
            def get_doc(self, doctype, name):
                metadata = {
                    "CRM Organization": ["organization_name", "website", "company_description", "no_of_employees", "currency", "annual_revenue"],
                    "CRM Assessment": ["territory", "document_type", "document", "assessment_template", "assessment_questions", "lookup_sources", "prepared_from_template"],
                    "Assessment Questions": ["assessment_category", "question", "weightage", "close_ended", "mandatory", "additional_lookup_sources", "ai_prompt_instructions", "ai_rating", "ai_evidence_status", "ai_confidence", "ai_supporting_evidence"],
                    "Assessment Lookup Sources": ["lookup_source", "url"],
                }
                if doctype == "DocType":
                    options = {"assessment_questions":"Assessment Questions", "lookup_sources":"Assessment Lookup Sources"}
                    return {"name":name, "autoname":"field:organization_name" if name == "CRM Organization" else None,
                            "fields":[{"fieldname":f,"fieldtype":"Table" if f in options else "Data","options":options.get(f)} for f in metadata[name]]}
                return copy.deepcopy(self.docs[(doctype, name)])
            def get_list(self, doctype, **kwargs): return []
            def insert(self, doc):
                self.writes.append(copy.deepcopy(doc))
                name = "CRM-ASS-EXISTING-MODE"
                self.docs[(doc["doctype"],name)] = {**copy.deepcopy(doc), "name":name}
                return {"name":name}

        with tempfile.TemporaryDirectory() as temp:
            package = Path(temp) / "package"; package.mkdir()
            for filename in ("crm_assessment.json", "assessment_categories.json", "organization_exclusion.json"):
                (package / filename).write_bytes((PACKAGE / filename).read_bytes())
            assessment = json.loads((package / "crm_assessment.json").read_text())
            configured_name = "CRM-ORG-EXISTING"
            assessment["document"] = configured_name
            assessment["abm_configuration"]["document"] = configured_name
            assessment["abm_configuration"]["disable_document_creation"] = 1
            assessment["abm_configuration"]["enable_abm_source_creation"] = 0
            supplied_associations = [
                {"lookup_source": row["lookup_source"], "url": row.get("url")}
                for row in assessment.get("lookup_sources", []) if row.get("lookup_source")
            ]
            (package / "crm_assessment.json").write_text(json.dumps(assessment))
            result = json.loads((FIXTURE / "results.json").read_text())
            result["assessments"] = result["assessments"][:1]
            result["assessments"][0]["assessment"]["document"] = configured_name
            result["assessment_lookup_source"] = []
            source_result = Path(temp) / "result.json"
            source_result.write_text(json.dumps(result))
            collect(source_result, package, package / "collected")
            candidate = result["assessments"][0]["document"]
            existing = {"name":configured_name, **candidate}
            api = ExistingDocumentCRM(existing)
            report = confirm(package, api, apply=True)
            self.assertEqual(report["status"], "IMPORTED_AND_READ_BACK_VERIFIED")
            self.assertEqual(len(api.writes), 1)
            written = api.writes[0]
            self.assertEqual(written["document_type"], "CRM Organization")
            self.assertEqual(written["document"], configured_name)
            self.assertEqual(written["lookup_sources"], supplied_associations)

    def test_existing_lead_and_product_modes_preserve_target_relationships(self):
        class ModeCRM:
            def __init__(self, doctype, identity_field, target_name):
                self.target = {"name": target_name, identity_field: "Mode Candidate"}
                self.doctype, self.identity_field = doctype, identity_field
                self.docs = {(doctype, target_name): self.target}
                self.writes = []
            def get_doc(self, doctype, name):
                if doctype == "DocType":
                    if name in {"CRM Lead", "CRM Product"}:
                        fields = [{"fieldname": self.identity_field, "fieldtype": "Data", "unique": 1}]
                        return {"name":name, "autoname":f"field:{self.identity_field}", "fields":fields}
                    fieldsets = {
                        "CRM Assessment": ["territory", "document_type", "document", "assessment_template", "assessment_questions", "lookup_sources", "reference_doctype", "reference_document", "prepared_from_template"],
                        "Assessment Questions": ["assessment_category", "question", "weightage", "close_ended", "mandatory", "additional_lookup_sources", "ai_prompt_instructions", "ai_rating", "ai_evidence_status", "ai_confidence", "ai_supporting_evidence"],
                        "Assessment Lookup Sources": ["lookup_source", "url"],
                    }
                    options = {"assessment_questions":"Assessment Questions", "lookup_sources":"Assessment Lookup Sources"}
                    return {"name":name, "fields":[{"fieldname":f,"fieldtype":"Table" if f in options else "Data","options":options.get(f)} for f in fieldsets[name]]}
                return copy.deepcopy(self.docs[(doctype, name)])
            def get_list(self, doctype, **kwargs): return []
            def insert(self, doc):
                self.writes.append(copy.deepcopy(doc))
                name = "CRM-ASS-MODE"
                saved = {k:copy.deepcopy(v) for k,v in doc.items() if k != "doctype"}
                saved["name"] = name
                self.docs[(doc["doctype"],name)] = saved
                return {"name":name}

        for target_doctype, identity_field, target_name in (
            ("CRM Lead", "lead_name", "LEAD-MODE"),
            ("CRM Product", "item_code", "PRODUCT-MODE"),
        ):
            with self.subTest(target_doctype=target_doctype), tempfile.TemporaryDirectory() as temp:
                package = Path(temp) / "package"; package.mkdir()
                for filename in ("crm_assessment.json", "assessment_categories.json", "organization_exclusion.json"):
                    (package / filename).write_bytes((PACKAGE / filename).read_bytes())
                assessment = json.loads((package / "crm_assessment.json").read_text())
                assessment["document_type"] = target_doctype
                assessment["document"] = target_name
                assessment["abm_configuration"].update({"document_type":target_doctype, "document":target_name,
                                                         "disable_document_creation":1, "enable_abm_source_creation":0})
                contract = json.loads(assessment["result_contract"])
                document_schema = contract["assessments"]["items"]["properties"]["document"]
                document_schema.update({"doctype":target_doctype, "fields":[{"fieldname":identity_field,"required":True}],
                                        "required":[identity_field]})
                assessment["result_contract"] = json.dumps(contract)
                (package / "crm_assessment.json").write_text(json.dumps(assessment))
                result = json.loads((FIXTURE / "results.json").read_text())
                result["assessments"] = result["assessments"][:1]
                item = result["assessments"][0]
                item["document"] = {identity_field:"Mode Candidate"}
                item["assessment"]["document_type"] = target_doctype
                item["assessment"]["document"] = target_name
                result["assessment_lookup_source"] = []
                result_path = Path(temp) / "result.json"; result_path.write_text(json.dumps(result))
                collect(result_path, package, package / "collected")
                api = ModeCRM(target_doctype, identity_field, target_name)
                report = confirm(package, api, apply=True)
                self.assertEqual(report["status"], "IMPORTED_AND_READ_BACK_VERIFIED")
                written = next(doc for doc in api.writes if doc["doctype"] == "CRM Assessment")
                self.assertEqual(written["document_type"], target_doctype)
                self.assertEqual(written["document"], target_name)
                self.assertEqual(api.docs[("CRM Assessment", "CRM-ASS-MODE")]["document_type"], target_doctype)

    def test_mocked_import_verifies_readback_and_completed_retry_is_idempotent(self):
        class MockCRM:
            def __init__(self, *, mismatch_org_readback=False):
                self.docs = {}; self.writes = 0; self.assessments = 0
                self.mismatch_org_readback = mismatch_org_readback
            def get_doc(self, doctype, name):
                metadata = {
                    "CRM Organization": ["organization_name", "no_of_employees", "currency", "annual_revenue", "website", "company_description"],
                    "Assessment Lookup Source": ["source_name", "url", "disabled", "applicable_territories", "applicable_assessment_categories"],
                    "CRM Assessment": ["territory", "document_type", "document", "assessment_template", "assessment_questions", "lookup_sources", "reference_doctype", "reference_document", "prepared_from_template"],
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
            for filename in ("crm_assessment.json", "assessment_categories.json", "organization_exclusion.json"):
                (package / filename).write_bytes((PACKAGE / filename).read_bytes())
            collect(FIXTURE / "results.json", package, package / "collected")
            api = MockCRM()
            original_write = confirm_module._write_manifest
            interrupted = {"done": False}
            def lose_manifest_update(path, manifest):
                if api.assessments and not interrupted["done"] and any(
                    row.get("assessment")
                    for row in manifest.get("candidates", {}).values()
                ):
                    interrupted["done"] = True
                    raise OSError("simulated crash after CRM accepted assessment insert")
                original_write(path, manifest)
            confirm_module._write_manifest = lose_manifest_update
            try:
                with self.assertRaisesRegex(OSError, "accepted assessment insert"):
                    confirm(package, api, apply=True)
            finally:
                confirm_module._write_manifest = original_write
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
                    "CRM Assessment": ["territory", "document_type", "document", "assessment_template", "assessment_questions", "lookup_sources", "reference_doctype", "reference_document", "prepared_from_template"],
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
            for filename in ("crm_assessment.json", "assessment_categories.json", "organization_exclusion.json"):
                (package / filename).write_bytes((PACKAGE / filename).read_bytes())
            collect(FIXTURE / "results.json", package, package / "collected")
            with self.assertRaisesRegex(RuntimeError, "Organization read-back mismatch"):
                confirm(package, MismatchCRM(), apply=True)


if __name__ == "__main__":
    unittest.main()
