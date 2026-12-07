import json
import subprocess
import unittest
from unittest.mock import patch

from abm_cli.frappe import FrappeClient


class FrappeClientTests(unittest.TestCase):
    @patch('abm_cli.frappe.shutil.which', return_value='/usr/bin/fr')
    @patch('abm_cli.frappe.subprocess.run')
    def test_get_document_encodes_path_and_parses_json(self, run, _which):
        run.return_value = subprocess.CompletedProcess([], 0, '{"data":{"name":"Org"}}', '')
        client = FrappeClient({})
        self.assertEqual(client.get_doc('CRM Organization', 'Org X'), {'name': 'Org'})
        self.assertEqual(run.call_args.args[0][2], 'document/CRM%20Organization/Org%20X')

    @patch('abm_cli.frappe.shutil.which', return_value='/usr/bin/fr')
    @patch('abm_cli.frappe.subprocess.run')
    def test_doctype_metadata_uses_desk_metadata_api(self, run, _which):
        metadata = {"doctype":"DocType", "name":"CRM Organization", "fields":[]}
        run.return_value = subprocess.CompletedProcess([], 0, json.dumps({"docs":[metadata]}), '')
        result = FrappeClient({}).get_doc('DocType', 'CRM Organization')
        self.assertEqual(result, metadata)
        command = run.call_args.args[0]
        self.assertEqual(command[2], 'method/frappe.desk.form.load.getdoctype')
        self.assertIn('doctype=CRM Organization', command)

    @patch('abm_cli.frappe.shutil.which', return_value='/usr/bin/fr')
    @patch('abm_cli.frappe.subprocess.run')
    def test_list_json_args_use_api_v2_pagination(self, run, _which):
        run.return_value = subprocess.CompletedProcess([], 0, '[{"name":"A"}]', '')
        self.assertEqual(FrappeClient({}).get_list('CRM Organization', fields=['name'], limit=10, start=5), [{'name':'A'}])
        command = run.call_args.args[0]
        self.assertIn('fields:=["name"]', command)
        self.assertIn('limit=10', command)
        self.assertIn('start=5', command)

    @patch('abm_cli.frappe.shutil.which', return_value='/usr/bin/fr')
    @patch('abm_cli.frappe.subprocess.run')
    def test_post_insert_payload_via_stdin(self, run, _which):
        run.return_value = subprocess.CompletedProcess([], 0, '{"data":{"name":"A"}}', '')
        FrappeClient({}).insert({'doctype':'CRM Organization','organization_name':'A'})
        self.assertEqual(run.call_args.args[0][2], 'document/CRM%20Organization')
        self.assertEqual(json.loads(run.call_args.kwargs['input']), {'doctype':'CRM Organization','organization_name':'A'})

    @patch('abm_cli.frappe.shutil.which', return_value='/usr/bin/fr')
    @patch('abm_cli.frappe.subprocess.run')
    def test_post_method_call_and_put_update(self, run, _which):
        run.return_value = subprocess.CompletedProcess([], 0, '{"data":{"ok":true}}', '')
        client = FrappeClient({})
        client.call('abm.api.prepare_assessment', assessment_template='T', territory='Europe')
        command = run.call_args.args[0]
        self.assertIn('method/abm.api.prepare_assessment', command)
        self.assertIn('assessment_template=T', command)
        self.assertIn('territory=Europe', command)
        client.update('CRM Assessment', 'CRM-ASS-1', {'territory':'Europe'})
        command = run.call_args.args[0]
        self.assertEqual(command[2], 'document/CRM%20Assessment/CRM-ASS-1')
        self.assertEqual(command[command.index('--method') + 1], 'PUT')

    @patch('abm_cli.frappe.shutil.which', return_value=None)
    def test_missing_fr(self, _which):
        with self.assertRaisesRegex(RuntimeError, 'not installed'):
            FrappeClient({}).request('GET','document/CRM%20Organization')

    @patch('abm_cli.frappe.shutil.which', return_value='/usr/bin/fr')
    @patch('abm_cli.frappe.subprocess.run', side_effect=subprocess.TimeoutExpired('fr', 1))
    def test_timeout(self, _run, _which):
        with self.assertRaisesRegex(RuntimeError, 'timed out'):
            FrappeClient({}).request('GET','document/CRM%20Organization')

    @patch('abm_cli.frappe.shutil.which', return_value='/usr/bin/fr')
    @patch('abm_cli.frappe.subprocess.run')
    def test_nonzero_and_invalid_json(self, run, _which):
        run.return_value = subprocess.CompletedProcess([], 2, '', 'secret')
        with self.assertRaisesRegex(RuntimeError, 'exit 2'):
            FrappeClient({}).request('GET','x')
        run.return_value = subprocess.CompletedProcess([], 0, 'not json', '')
        with self.assertRaisesRegex(RuntimeError, 'invalid JSON'):
            FrappeClient({}).request('GET','x')

if __name__ == '__main__':
    unittest.main()
