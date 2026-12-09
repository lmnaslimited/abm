import contextlib
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock

from abm_cli.cli import build_parser, run_prepare


def product_contract():
    instructions = [
        "Configured qualification threshold: 80.0.",
        "Configured qualification_limit: 0.",
        "Apply set_0_score_on_unqualified_mandatory_question exactly as configured: 0.",
    ]
    return json.dumps({
        "assessments": {"items": {
            "required": ["assessment", "crm_assessment_id"],
            "properties": {
                "assessment": {"instructions": list(instructions)},
                "crm_assessment_id": {"type": "string"},
            },
            "instructions": list(instructions),
        }},
        "assessment_lookup_source": {"items": {"fields": []}},
    })


class PrepareWorkflowTests(unittest.TestCase):
    def _run(self, argv):
        parser = build_parser()
        args = parser.parse_args(['prepare', *argv])
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        args.out = Path(tmp.name) / 'runs'
        crm = Mock()
        crm.doctypes = {'organization':'CRM Organization','lead':'CRM Lead','product':'CRM Product',
                        'crm_assessment':'CRM Assessment'}
        crm.settings.return_value = {'default_territory':'Europe','enable_abm_source_creation':1}
        crm.resolve_template.return_value = ('TEMPLATE', {
            'document_type': 'CRM Product' if args.product else ('CRM Lead' if args.lead else 'CRM Organization'),
            'document': args.product,
            'disable_document_creation': 0,
            'qualification_threshold': 50,
            'set_0_score_on_unqualified_mandatory_question': 1,
            'qualification_limit': 0,
        })
        crm.prepare_assessment.return_value = ({'name':'CRM-ASS-TEST'}, {'master_prompt':'p'})
        crm.api.get_doc.return_value = {'name':'CRM-ASS-TEST','doctype':'CRM Assessment',
                                        'result_contract':product_contract() if args.product else '{}',
                                        'assessment_questions':[], 'lookup_sources':[]}
        crm.organization_exclusions.return_value = []
        crm.assessment_categories.return_value = []
        run_prepare(args, {'package':{'output_dir':str(args.out)}}, crm)
        assessment_folder = args.out/'CRM-ASS-TEST'
        run_folders = list(assessment_folder.iterdir())
        self.assertEqual(len(run_folders), 1)
        run_folder = run_folders[0]
        self.assertRegex(run_folder.name, r'^\d{8}T\d{6}\.\d{6}Z$')
        package = run_folder/'package'
        self.assertEqual(sorted(p.name for p in package.iterdir()), [
            'assessment_categories.json','crm_assessment.json','organization_exclusion.json'])
        archive = run_folder/'CRM-ASS-TEST.zip'
        self.assertTrue(archive.is_file())
        with zipfile.ZipFile(archive) as zf:
            self.assertEqual(sorted(zf.namelist()), [
                'assessment_categories.json','crm_assessment.json','organization_exclusion.json'])
        context = json.loads((package/'crm_assessment.json').read_text())
        self.assertEqual(context['abm_configuration']['qualification_limit'], 0)
        return crm, args

    def test_organization_discovery_mode(self):
        crm, _ = self._run(['--org'])
        crm.resolve_template.assert_called_with('CRM Organization', None, None)
        crm.api.get_doc.assert_called_once_with('CRM Assessment','CRM-ASS-TEST')

    def test_lead_mode_requires_and_uses_existing_organization(self):
        parser = build_parser()
        with self.assertRaises(SystemExit):
            parser.parse_args(['prepare', '--lead'])
        args = parser.parse_args(['prepare', '--org', 'Org A', '--lead'])
        self.assertTrue(args.lead)
        self.assertEqual(args.org, 'Org A')

    def test_product_mode_targets_existing_product_and_override(self):
        crm, _ = self._run(['--org','Org A','--product','LENS CPQ','--template','CUSTOM-TPL'])
        crm.api.get_doc.assert_any_call('CRM Organization','Org A')
        crm.api.get_doc.assert_any_call('CRM Product','LENS CPQ')
        crm.resolve_template.assert_called_with('CRM Product','CUSTOM-TPL','LENS CPQ')

    def test_bare_product_flag_selects_all_configured_products(self):
        parser = build_parser()
        args = parser.parse_args(['prepare', '--org', 'ORG-1', '--product'])
        self.assertEqual(args.product, '__ALL__')

        class MultiProductCRM:
            doctypes = {'organization':'CRM Organization','lead':'CRM Lead','product':'CRM Product',
                        'crm_assessment':'CRM Assessment'}
            def __init__(self):
                self.created = []
                self.api = Mock()
            def settings(self):
                return {'default_territory':'Europe','enable_abm_source_creation':1,
                        'assessment_templates':[
                            {'document_type':'CRM Product','document':'ITEM-1','assessment_template':'TPL-1','qualification_threshold':10},
                            {'document_type':'CRM Product','document':'ITEM-2','assessment_template':'TPL-2','qualification_threshold':20},
                        ]}
            def resolve_template(self, doctype, override, document=None):
                row = next(row for row in self.settings()['assessment_templates'] if row['document'] == document)
                return row['assessment_template'], row
            def prepare_assessment(self, template, territory, mode, **kwargs):
                name = f'CRM-ASS-{kwargs["product"]}'
                self.created.append((name, kwargs['product'], template))
                return {'name':name}, {}
            def organization_exclusions(self): return []
            def assessment_categories(self, parent): return []

        with tempfile.TemporaryDirectory() as temp:
            args.out = Path(temp) / 'runs'
            crm = MultiProductCRM()
            parents = {f'CRM-ASS-ITEM-{n}': {'name':f'CRM-ASS-ITEM-{n}','doctype':'CRM Assessment',
                       'document_type':'CRM Product','document':f'ITEM-{n}','reference_doctype':'CRM Organization',
                       'reference_document':'ORG-1','assessment_questions':[],'lookup_sources':[],
                       'result_contract':product_contract(),'master_prompt':f'Prompt {n}'} for n in (1,2)}
            crm.api.get_doc.side_effect = lambda dt, name: parents.get(name, {'name':name})
            with contextlib.redirect_stdout(io.StringIO()):
                run_prepare(args, {'package':{'output_dir':str(args.out)}}, crm)
            self.assertEqual([row[1] for row in crm.created], ['ITEM-1','ITEM-2'])
            package_file = next(args.out.glob('*/*/package/crm_assessment.json'))
            packaged = json.loads(package_file.read_text())
            self.assertEqual([row['document'] for row in packaged['prepared_assessments']], ['ITEM-1','ITEM-2'])
            self.assertEqual([row['name'] for row in packaged['prepared_assessments']], ['CRM-ASS-ITEM-1','CRM-ASS-ITEM-2'])
            packaged_contract = json.loads(packaged['result_contract'])
            item = packaged_contract['assessments']['items']
            self.assertEqual(set(item['properties']), {'assessment','crm_assessment_id'})
            all_instructions = item['instructions'] + item['properties']['assessment']['instructions']
            joined = ' '.join(all_instructions).casefold()
            self.assertNotIn('configured qualification threshold:', joined)
            self.assertIn('matching entry in prepared_assessments', joined)
            self.assertIn('regardless of qualification outcome', joined)
            self.assertEqual([row['abm_configuration']['qualification_threshold']
                              for row in packaged['prepared_assessments']], [10,20])
            self.assertIn('Do not claim to have reviewed previous Organization-assessment findings',
                          packaged['master_prompt'])

if __name__ == '__main__': unittest.main()
