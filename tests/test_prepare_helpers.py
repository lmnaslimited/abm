import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from abm_cli.crm import CRMService
from abm_cli.package import build_package


class PrepareHelperTests(unittest.TestCase):
    def test_default_template_matches_document_specific_product_row(self):
        api = Mock()
        api.get_doc.return_value = {'assessment_templates': [
            {'document_type':'CRM Product','document':'LENS CPQ','assessment_template':'TPL-CPQ','qualification_limit':0},
            {'document_type':'CRM Product','document':'LENSIPS','assessment_template':'TPL-IPS'},
        ]}
        service = CRMService(api, {'doctypes':{'settings':'ABM Settings'}})
        template, row = service.resolve_template('CRM Product', None, 'LENS CPQ')
        self.assertEqual(template, 'TPL-CPQ')
        self.assertEqual(row['qualification_limit'], 0)

    def test_missing_or_ambiguous_template_fails(self):
        api = Mock()
        api.get_doc.return_value = {'assessment_templates': [
            {'document_type':'CRM Product','document':'A','assessment_template':'T1'},
            {'document_type':'CRM Product','document':'A','assessment_template':'T2'},
        ]}
        service = CRMService(api, {'doctypes':{'settings':'ABM Settings'}})
        with self.assertRaisesRegex(ValueError, 'found 2'):
            service.resolve_template('CRM Product', None, 'A')

    def test_package_has_exact_artifacts_and_preserves_child_rows(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / 'package'
            child = {'name':'child-id','parentfield':'assessment_questions','idx':1,
                     'assessment_category':'Category','additional_lookup_sources':[{'lookup_source':'source'}]}
            build_package(out, {'name':'run','assessment_questions':[child],
                                'lookup_sources':[{'name':'header-source'}],
                                'result_contract':'[]'}, [], [])
            self.assertEqual(sorted(p.name for p in out.iterdir()), [
                'assessment_categories.json','crm_assessment.json','organization_exclusion.json'])
            doc = json.loads((out/'crm_assessment.json').read_text())
            self.assertEqual(doc['assessment_questions'][0], child)
            self.assertEqual(doc['lookup_sources'], [{'name':'header-source'}])
            self.assertEqual(doc['result_contract'], '[]')

    def test_prepare_reuses_assessment_returned_by_crm_api(self):
        api = Mock()
        returned = {'doctype':'CRM Assessment','name':'CRM-ASS-123','assessment_questions':[],
                    'master_prompt':'prompt','result_contract':'{}','lookup_sources':[]}
        api.call.return_value = returned
        service = CRMService(api, {'prepare_assessment_method':'prepare_assessment',
                                   'doctypes':{'crm_assessment':'CRM Assessment','organization':'CRM Organization',
                                               'lead':'CRM Lead','product':'CRM Product'}})
        created, prepared = service.prepare_assessment('T','Europe','organization')
        self.assertIs(created, returned)
        api.insert.assert_not_called()

    def test_prior_organization_assessment_requires_exact_target_template_and_approved_state(self):
        records = {
            "AS-AI": {"name":"AS-AI", "document_type":"CRM Organization", "document":"ORG-1",
                      "assessment_template":"ORG-TPL", "workflow_state":"AI Discovery", "modified":"2026-01-01"},
            "AS-APPROVED": {"name":"AS-APPROVED", "document_type":"CRM Organization", "document":"ORG-1",
                            "assessment_template":"ORG-TPL", "workflow_state":"Approved", "modified":"2026-02-01",
                            "assessment_questions":[{"question":"Capacity", "ai_supporting_evidence":"<p>Finding</p>"}]},
            "AS-WRONG-TEMPLATE": {"name":"AS-WRONG-TEMPLATE", "document_type":"CRM Organization", "document":"ORG-1",
                                  "assessment_template":"OTHER", "workflow_state":"Approved"},
            "AS-WRONG-ORG": {"name":"AS-WRONG-ORG", "document_type":"CRM Organization", "document":"ORG-2",
                             "assessment_template":"ORG-TPL", "workflow_state":"Approved"},
        }
        api = Mock()
        api.get_list.return_value = [{"name": name} for name in records]
        api.get_doc.side_effect = lambda doctype, name: records[name]
        service = CRMService(api, {"doctypes":{"crm_assessment":"CRM Assessment",
                                              "organization":"CRM Organization"}})
        result = service.prior_organization_assessment("ORG-1", "ORG-TPL")
        self.assertEqual(result["assessment_id"], "AS-APPROVED")
        self.assertEqual(result["assessment"]["assessment_questions"][0]["ai_supporting_evidence"], "<p>Finding</p>")
        api.get_list.assert_called_once()
        self.assertIn(["CRM Assessment", "document", "=", "ORG-1"], api.get_list.call_args.kwargs["filters"])

    def test_exclusion_projection_and_category_projection(self):
        api = Mock()
        api.get_list.return_value = [{'name':'Org A','organization_name':'Org A','website':'https://a.test','extra':'omit'}]
        api.get_doc.side_effect = [
            {'name':'Category A','category_name':'Category A','description':'desc','disabled':0,'secret':'omit'}]
        service = CRMService(api, {'doctypes':{'organization':'CRM Organization','assessment_category':'Assessment Category'},
                                   'fields':{'organization_exclusion_fields':['name','organization_name','website']}})
        self.assertEqual(service.organization_exclusions(), [{'name':'Org A','organization_name':'Org A','website':'https://a.test'}])
        self.assertEqual(service.assessment_categories({'assessment_questions':[{'assessment_category':'Category A'}]}),
                         [{'name':'Category A','category_name':'Category A','description':'desc'}])
        api.get_doc.assert_called_once_with('Assessment Category','Category A')

if __name__ == '__main__': unittest.main()
