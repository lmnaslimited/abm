import json
import tempfile
import unittest
from pathlib import Path

from abm_cli.collect import collect
from abm_cli.contract import load_contract, validate_result, enforce_qualification_limit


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
            result = root/'result.json'; result.write_text(json.dumps({'assessments':[]}))
            out = root/'collected'
            with self.assertRaisesRegex(ValueError, 'not a top-level collection schema'):
                collect(result, package, out)
            self.assertFalse(out.exists())

    def test_qualification_limit_zero_is_not_reinterpreted(self):
        result = {'assessments': [{'assessment': {'qualification_status':'Qualified'}}]}
        with self.assertRaisesRegex(ValueError, 'CRM limit is 0'):
            enforce_qualification_limit(result, {
                'maximum_qualified_results':0,
                'qualification_disposition_field':'qualification_status',
                'qualified_value':'Qualified',
            })

if __name__ == '__main__': unittest.main()
