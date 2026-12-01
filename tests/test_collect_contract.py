import json
import tempfile
import unittest
from pathlib import Path

from abm_cli.collect import collect
from abm_cli.contract import load_contract, validate_result


class CollectContractTests(unittest.TestCase):
    def test_contract_string_parses_without_rewriting_content(self):
        original = '{"schema":{"type":"object"},"required_top_level":["assessments"]}'
        contract = load_contract({'result_contract': original})
        self.assertEqual(contract['required_top_level'], ['assessments'])

    def test_invalid_top_level_rejected(self):
        with self.assertRaisesRegex(ValueError, 'Missing required top-level'):
            validate_result({}, {'required_top_level':['assessments']})

    def test_real_typed_contract_list_fails_closed_before_staging(self):
        contract_text = json.dumps([
            {'contract_type':'ASSESSMENT','schema':{'type':'object'}},
            {'contract_type':'ORGANIZATION','schema':{'type':'object'}},
        ])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); package = root/'package'; package.mkdir()
            (package/'crm_assessment.json').write_text(json.dumps({'result_contract':contract_text}))
            (package/'assessment_categories.json').write_text(json.dumps({'categories':[]}))
            (package/'organization_exclusion.json').write_text(json.dumps({'organizations':[]}))
            result = root/'result.json'; result.write_text(json.dumps({'assessments':[]}))
            out = root/'collected'
            with self.assertRaisesRegex(ValueError, 'result_contract'):
                collect(result, package, out)
            self.assertFalse(out.exists())

    def test_qualification_limit_comes_from_prepared_configuration(self):
        fixture = Path(__file__).parent / 'fixtures' / 'crm_assessment_00290'
        assessment = json.loads((fixture/'package'/'crm_assessment.json').read_text())
        result = json.loads((fixture/'results.json').read_text())
        assessment['abm_configuration']['qualification_limit'] = 0
        with self.assertRaisesRegex(ValueError, 'qualification-eligible'):
            validate_result(result, load_contract(assessment), assessment)

if __name__ == '__main__': unittest.main()
