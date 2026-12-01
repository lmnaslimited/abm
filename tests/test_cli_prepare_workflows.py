import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock

from abm_cli.cli import build_parser, run_prepare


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
                                        'result_contract':'{}','assessment_questions':[], 'lookup_sources':[]}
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
        crm, _ = self._run(['--org','Org A','--lead'])
        crm.api.get_doc.assert_any_call('CRM Organization','Org A')
        crm.resolve_template.assert_called_with('CRM Lead', None, None)

    def test_product_mode_targets_existing_product_and_override(self):
        crm, _ = self._run(['--org','Org A','--product','LENS CPQ','--template','CUSTOM-TPL'])
        crm.api.get_doc.assert_any_call('CRM Organization','Org A')
        crm.api.get_doc.assert_any_call('CRM Product','LENS CPQ')
        crm.resolve_template.assert_called_with('CRM Product','CUSTOM-TPL','LENS CPQ')

if __name__ == '__main__': unittest.main()
