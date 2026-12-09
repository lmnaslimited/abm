import copy
from html import escape
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from abm_cli.cli import _product_package_contract, _product_package_prompt
from abm_cli.collect import collect
from abm_cli.contract import CONFIG_FIELDS, load_contract, validate_result


FIXTURE = Path(__file__).parent / "fixtures" / "crm_assessment_products" / "CRM-ASS-00294.zip"
EXPECTED_IDS = ["CRM-ASS-00294", "CRM-ASS-00295", "CRM-ASS-00296"]
PRODUCT_RATINGS = {"CRM-ASS-00294": 0.8, "CRM-ASS-00295": 0.7, "CRM-ASS-00296": 0.7}


def load_package():
    with zipfile.ZipFile(FIXTURE) as archive:
        assessment = json.loads(archive.read("crm_assessment.json"))
        categories = json.loads(archive.read("assessment_categories.json"))
    return assessment, categories


def question_sources(question):
    raw = question.get("additional_lookup_sources")
    if not raw:
        return []
    return json.loads(raw) if isinstance(raw, str) else raw


def build_valid_product_result(assessment, contract):
    item_schema = contract["assessments"]["items"]
    parent_schema = item_schema["properties"]["assessment"]
    parent_fields = [field["fieldname"] for field in parent_schema["fields"]]
    result_items = []
    for prepared in assessment["prepared_assessments"]:
        rating = PRODUCT_RATINGS[prepared["name"]]
        parent = {field: prepared.get(field) for field in parent_fields if field != "assessment_questions"}
        parent["assessment_questions"] = []
        for prepared_question in prepared["assessment_questions"]:
            question = {field: prepared_question.get(field) for field in CONFIG_FIELDS}
            weightage = float(prepared_question.get("weightage") or 0)
            weighted_score = round(rating * weightage, 2)
            url = "https://example.com/evidence/" + prepared["name"].lower()
            source_evidence = [f'<a href="{url}">{url}</a>']
            for source in question_sources(prepared_question):
                source_url = source.get("url")
                if source_url:
                    source_evidence.append(
                        f'<strong>{escape(source.get("source_name", ""))}</strong>: '
                        f'checked; no question-specific evidence found at '
                        f'<a href="{escape(source_url, quote=True)}">{escape(source_url)}</a>'
                    )
            question.update({
                "ai_rating": rating,
                "ai_evidence_status": "Supported",
                "ai_confidence": "High",
                "ai_supporting_evidence": (
                    f'<p><strong>Assessment question:</strong> {prepared_question["question"]}</p>'
                    "<p><strong>Finding:</strong> Supported by the prepared Product research evidence.</p>"
                    f'<p><strong>Evidence classification:</strong> Supported | '
                    f'<strong>AI confidence:</strong> High | <strong>AI rating:</strong> {rating} | '
                    f'<strong>Weighted score:</strong> {weighted_score:.2f} / {weightage:.2f}</p>'
                    f'<p><strong>Sources:</strong> ' + "; ".join(source_evidence) + "</p>"
                ),
            })
            parent["assessment_questions"].append(question)
        result_items.append({"assessment": parent, "crm_assessment_id": prepared["name"]})
    return {"assessments": result_items, "assessment_lookup_source": []}


class ProductBatchCollectTests(unittest.TestCase):
    def setUp(self):
        self.assessment, self.categories = load_package()
        self.contract = load_contract(self.assessment)
        self.result = build_valid_product_result(self.assessment, self.contract)
        self.category_values = {
            row["category_name"] for row in self.categories["categories"]
        }

    def test_actual_three_product_zip_validates_all_forty_questions(self):
        self.assertEqual(self.assessment["name"], EXPECTED_IDS[0])
        self.assertEqual(
            [(row["name"], row["document"], len(row["assessment_questions"]))
             for row in self.assessment["prepared_assessments"]],
            [("CRM-ASS-00294", "LENS CPQ", 16),
             ("CRM-ASS-00295", "Tender Intelligence", 12),
             ("CRM-ASS-00296", "LENSIPS", 12)],
        )
        self.assertEqual(list(self.contract), ["assessments", "assessment_lookup_source"])
        item_schema = self.contract["assessments"]["items"]
        self.assertEqual(item_schema["required"], ["assessment", "crm_assessment_id"])
        self.assertEqual(set(item_schema["properties"]), {"assessment", "crm_assessment_id"})
        self.assertEqual(
            [row["crm_assessment_id"] for row in self.result["assessments"]],
            EXPECTED_IDS,
        )
        self.assertEqual(
            [(row["abm_configuration"]["qualification_threshold"],
              row["abm_configuration"]["qualification_limit"],
              row["abm_configuration"]["set_0_score_on_unqualified_mandatory_question"])
             for row in self.assessment["prepared_assessments"]],
            [(80.0, 0, 0), (75.0, 0, 0), (70.0, 0, 0)],
        )
        report = validate_result(
            self.result, self.contract, self.assessment,
            category_values=self.category_values,
        )
        self.assertEqual(report["candidate_count"], 3)
        self.assertEqual(report["questions_validated"], 40)
        self.assertEqual(report["qualification_eligible_count"], 2)
        self.assertEqual(
            [row["abm_configuration"]["qualification_threshold"]
             for row in self.assessment["prepared_assessments"]],
            [80.0, 75.0, 70.0],
        )

    def test_product_id_is_required_unique_and_paired_with_its_product(self):
        missing = copy.deepcopy(self.result)
        missing["assessments"].pop()
        with self.assertRaisesRegex(ValueError, "omits prepared Product assessments"):
            validate_result(missing, self.contract, self.assessment, category_values=self.category_values)

        wrong_pair = copy.deepcopy(self.result)
        wrong_pair["assessments"][1]["assessment"]["document"] = "LENSIPS"
        with self.assertRaisesRegex(ValueError, "Product identity does not match"):
            validate_result(wrong_pair, self.contract, self.assessment, category_values=self.category_values)

        nested_id = copy.deepcopy(self.result)
        nested_id["assessments"][0]["assessment"]["crm_assessment_id"] = EXPECTED_IDS[0]
        with self.assertRaisesRegex(ValueError, "top-level crm_assessment_id only"):
            validate_result(nested_id, self.contract, self.assessment, category_values=self.category_values)

        duplicate_id = copy.deepcopy(self.result)
        duplicate_id["assessments"][1]["crm_assessment_id"] = EXPECTED_IDS[0]
        with self.assertRaisesRegex(ValueError, "Multiple result candidates claim prepared CRM Assessment"):
            validate_result(duplicate_id, self.contract, self.assessment, category_values=self.category_values)

    def test_weighted_score_accepts_equivalent_numeric_formatting(self):
        result = copy.deepcopy(self.result)
        question = result["assessments"][0]["assessment"]["assessment_questions"][0]
        weightage = float(question["weightage"])
        rating = float(question["ai_rating"])
        score = round(weightage * rating, 2)
        question["ai_supporting_evidence"] = question["ai_supporting_evidence"].replace(
            f"{score:.2f} / {weightage:.2f}", f"{score:.2f} / {weightage:g}"
        )
        report = validate_result(result, self.contract, self.assessment, category_values=self.category_values)
        self.assertEqual(report["questions_validated"], 40)

        question["ai_supporting_evidence"] = question["ai_supporting_evidence"].replace(
            f"{score:.2f} / {weightage:g}", f"{score + 0.01:.2f} / {weightage:g}"
        )
        with self.assertRaisesRegex(ValueError, "weighted-score narrative"):
            validate_result(result, self.contract, self.assessment, category_values=self.category_values)

    def test_collect_keeps_every_product_row_when_qualification_limit_is_one(self):
        assessment = copy.deepcopy(self.assessment)
        assessment["result_contract"] = _product_package_contract(assessment["result_contract"])
        assessment["abm_configuration"]["qualification_limit"] = 1
        for prepared in assessment["prepared_assessments"]:
            prepared["abm_configuration"]["qualification_limit"] = 1
        result = copy.deepcopy(self.result)
        with tempfile.TemporaryDirectory() as temp:
            package = Path(temp) / "package"
            package.mkdir()
            with zipfile.ZipFile(FIXTURE) as archive:
                archive.extractall(package)
            (package / "crm_assessment.json").write_text(json.dumps(assessment))
            result_path = Path(temp) / "result.json"
            result_path.write_text(json.dumps(result))
            report = collect(result_path, package, package / "collected")
        self.assertEqual(report["candidate_count"], 3)
        self.assertEqual(report["qualification_eligible_count"], 2)
        self.assertEqual(report["questions_validated"], 40)
        self.assertEqual(report["prepared_candidate_mapping"], "prepared_crm_assessment_id")

    def _unique_source_from_product(self, index):
        target = self.assessment["prepared_assessments"][index]
        other_urls = set()
        for position, prepared in enumerate(self.assessment["prepared_assessments"]):
            if position == index:
                continue
            for source in prepared.get("lookup_sources", []):
                if source.get("url"):
                    other_urls.add(source["url"])
            for question in prepared.get("assessment_questions", []):
                other_urls.update(source.get("url") for source in question_sources(question) if source.get("url"))
        for source in target.get("lookup_sources", []):
            if source.get("url") and source["url"] not in other_urls:
                return {"source_name": source.get("lookup_source"), "url": source["url"]}
        for question in target.get("assessment_questions", []):
            for source in question_sources(question):
                if source.get("url") and source["url"] not in other_urls:
                    return source
        self.fail(f"No source unique to {target['name']} in actual package fixture")

    def test_sources_supplied_only_in_second_and_third_products_are_excluded(self):
        for index in (1, 2):
            with self.subTest(product=self.assessment["prepared_assessments"][index]["name"]):
                source = self._unique_source_from_product(index)
                result = copy.deepcopy(self.result)
                result["assessment_lookup_source"] = [{
                    "source_name": source["source_name"], "url": source["url"],
                }]
                with self.assertRaisesRegex(ValueError, "duplicates"):
                    validate_result(result, self.contract, self.assessment, category_values=self.category_values)

    def test_new_sources_are_allowed_but_duplicate_urls_are_not(self):
        result = copy.deepcopy(self.result)
        new_url = "https://new.example.org/transformer-capacity"
        result["assessment_lookup_source"] = [{"source_name": "New independent source", "url": new_url}]
        report = validate_result(result, self.contract, self.assessment, category_values=self.category_values)
        self.assertEqual(report["new_lookup_source_count"], 1)

        duplicate_source = self._unique_source_from_product(2)
        result["assessment_lookup_source"] = [{
            "source_name": "Different source name", "url": duplicate_source["url"],
        }]
        with self.assertRaisesRegex(ValueError, "duplicates"):
            validate_result(result, self.contract, self.assessment, category_values=self.category_values)

        result["assessment_lookup_source"] = [
            {"source_name": "Proposal One", "url": new_url},
            {"source_name": "Proposal Two", "url": new_url},
        ]
        with self.assertRaisesRegex(ValueError, "duplicates"):
            validate_result(result, self.contract, self.assessment, category_values=self.category_values)

    def test_reference_website_resolves_null_supplied_source_and_is_not_new(self):
        self.assertEqual(self.assessment["reference_organization"]["website"], "https://www.lemi-trafo.eu/en/")
        result = copy.deepcopy(self.result)
        result["assessment_lookup_source"] = [{
            "source_name": "LEMI-TRAFO official website", "url": "https://www.lemi-trafo.eu/en/",
        }]
        with self.assertRaisesRegex(ValueError, "duplicates"):
            validate_result(result, self.contract, self.assessment, category_values=self.category_values)

        prompt = _product_package_prompt(
            "Product research prompt",
            self.assessment["prepared_assessments"],
        )
        self.assertIn("reference_organization", prompt)
        self.assertIn("Do not claim to have reviewed previous Organization-assessment findings", prompt)
        self.assertIn("do not return that website as a new lookup-source proposal", prompt)
        self.assertIn("do not invent a URL", prompt)

    def test_page_under_supplied_canonical_source_base_is_not_new(self):
        assessment = copy.deepcopy(self.assessment)
        assessment["prepared_assessments"][0]["lookup_sources"].append({
            "lookup_source": "EU Tenders - European Public Procurement Awards and Supplier Records",
            "url": "https://eutenders.initask.com/",
        })
        result = copy.deepcopy(self.result)
        result["assessment_lookup_source"] = [{
            "source_name": "EU Tenders - Supplier Award Profiles and Contract Notices",
            "url": "https://eutenders.initask.com/winner/lemi-trafo-ead-bg",
        }]
        with self.assertRaisesRegex(ValueError, "canonical source URL"):
            validate_result(result, self.contract, assessment, category_values=self.category_values)

    def test_insufficient_tender_evidence_requires_trace_for_supplied_sources(self):
        prepared = self.assessment["prepared_assessments"][1]
        prepared_question = prepared["assessment_questions"][0]
        sources = question_sources(prepared_question)
        result = copy.deepcopy(self.result)
        item = result["assessments"][1]
        question = item["assessment"]["assessment_questions"][0]
        question.update({"ai_rating": 0.0, "ai_evidence_status": "Insufficient", "ai_confidence": "Low"})
        source_lines = "; ".join(
            f'<strong>{escape(source["source_name"])}</strong>: checked; no relevant evidence found at '
            f'<a href="{escape(source["url"], quote=True)}">{escape(source["url"])}</a>'
            for source in sources
        )
        question["ai_supporting_evidence"] = (
            f'<p><strong>Assessment question:</strong> {prepared_question["question"]}</p>'
            "<p><strong>Finding:</strong> No company-specific evidence could be established after source review.</p>"
            "<p><strong>Evidence classification:</strong> Insufficient | <strong>AI confidence:</strong> Low | "
            "<strong>AI rating:</strong> Not assigned | <strong>Weighted score:</strong> Not scored</p>"
            f'<p><strong>Sources:</strong> {source_lines}</p>'
        )
        validate_result(result, self.contract, self.assessment, category_values=self.category_values)

        question["ai_supporting_evidence"] = question["ai_supporting_evidence"].replace(
            escape(sources[0]["source_name"]), "Omitted supplied source"
        )
        with self.assertRaisesRegex(ValueError, "must account for supplied source"):
            validate_result(result, self.contract, self.assessment, category_values=self.category_values)

    def test_generated_product_contract_uses_each_prepared_configuration(self):
        rewritten = _product_package_contract(self.assessment["result_contract"])
        contract = json.loads(rewritten)
        self.assertEqual(list(contract), ["assessments", "assessment_lookup_source"])
        item = contract["assessments"]["items"]
        self.assertEqual(set(item["properties"]), {"assessment", "crm_assessment_id"})
        instructions = item["instructions"] + item["properties"]["assessment"]["instructions"]
        joined = " ".join(instructions).casefold()
        self.assertNotIn("configured qualification threshold:", joined)
        self.assertNotIn("configured qualification_limit:", joined)
        self.assertIn("matching entry in prepared_assessments", joined)
        self.assertIn("regardless of qualification outcome", joined)
        self.assertIn("qualification_limit must not filter", joined)
        self.assertIn("crm and collect remain responsible", joined)
        self.assertIn("reference_organization.website", joined)
        self.assertIn("null url", joined)
        self.assertIn("must not be proposed as new", joined)
        self.assertEqual(
            [row["abm_configuration"]["qualification_threshold"]
             for row in self.assessment["prepared_assessments"]],
            [80.0, 75.0, 70.0],
        )


if __name__ == "__main__":
    unittest.main()
