import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, MagicMock

SPEC = importlib.util.spec_from_file_location('inventory', Path(__file__).parents[1] / 'scripts/inventory_terraform_providers.py')
m = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(m)


class InventoryTests(unittest.TestCase):
    def test_baseline_discovery_matches_and_reports_errors(self):
        client = MagicMock()
        def api(path, params=None):
            if path.endswith('security-summary'):
                return [{'Repo': '#all#'}, {'Repo': 'infra'}, {'Repo': 'web'}, {'Repo': 'denied'}]
            if '/infra/' in path:
                return {'endpoints': [{'endpoint': 'registry.terraform.io:443'}]}
            if '/web/' in path:
                return {'endpoints': [{'endpoint': 'registry.terraform.io.evil.test:443'}]}
            raise m.FetchError('HTTP 403')
        client.api.side_effect = api
        summary = {'repository_discovery': [], 'errors': []}
        self.assertEqual(m.discover_repositories(client, 'example', None, 2, summary), ['infra'])
        self.assertFalse(summary['discovery_complete'])
        self.assertEqual(summary['errors'][0]['stage'], 'baseline')
        self.assertEqual({r['repo']: r['status'] for r in summary['repository_discovery']},
                         {'infra': 'matched', 'web': 'no_match', 'denied': 'error'})

    def test_default_fast_mode_lists_only_matching_repositories(self):
        calls = []
        def api(path, params=None):
            calls.append(path)
            if path.endswith('security-summary'):
                return [{'Repo': 'infra'}, {'Repo': 'web'}]
            if path.endswith('/infra/baseline'):
                return {'endpoints': [{'endpoint': 'registry.terraform.io:443'}]}
            if path.endswith('/web/baseline'):
                return {'endpoints': []}
            if path == '/example/infra/actions/runs':
                return {'workflow_runs': []}
            self.fail('Unexpected API path: ' + path)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(m.os.environ, {'STEPSECURITY_API_KEY': 'test'}), patch.object(m.Client, 'api', side_effect=api):
            self.assertEqual(m.main(['--org', 'example', '--output-dir', tmp]), 0)
            summary = json.loads((Path(tmp) / 'summary.json').read_text())
            self.assertEqual(summary['scan_mode'], 'baseline')
            self.assertTrue(summary['scope_limited_by_baseline'])
            self.assertEqual(summary['candidate_repositories'], ['infra'])
            self.assertNotIn('/example/actions/runs', calls)
            self.assertNotIn('/example/web/actions/runs', calls)

    def test_no_match_is_explicit_and_full_scan_bypasses_baseline(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(m.os.environ, {'STEPSECURITY_API_KEY': 'test'}), patch.object(m.Client, 'api', return_value={'endpoints': []}) as api:
            self.assertEqual(m.main(['--org', 'example', '--repo', 'infra', '--output-dir', tmp]), 0)
            self.assertEqual(api.call_count, 1)
            summary = json.loads((Path(tmp) / 'summary.json').read_text())
            self.assertEqual(summary['repository_discovery'][0]['status'], 'no_match')
            self.assertTrue(summary['scope_limited_by_baseline'])
        with tempfile.TemporaryDirectory() as tmp, patch.dict(m.os.environ, {'STEPSECURITY_API_KEY': 'test'}), patch.object(m.Client, 'api', return_value={'workflow_runs': []}) as api:
            self.assertEqual(m.main(['--org', 'example', '--full-scan', '--output-dir', tmp]), 0)
            self.assertEqual(api.call_args.args[0], '/example/actions/runs')
            summary = json.loads((Path(tmp) / 'summary.json').read_text())
            self.assertFalse(summary['scope_limited_by_baseline'])
            self.assertEqual(summary['scan_mode'], 'full')

    def test_wrapped_paginated_baseline_and_invalid_shape(self):
        client = MagicMock()
        client.api.side_effect = [
            {'data': {'endpoints': [{'endpoint': 'registry.terraform.io.evil.test:443'}]}, 'total_endpoints': 2},
            {'data': {'endpoints': [{'endpoint': 'registry.terraform.io:443'}]}, 'total_endpoints': 2}]
        summary = {'repository_discovery': [], 'errors': []}
        self.assertEqual(m.discover_repositories(client, 'example', 'infra', 1, summary), ['infra'])
        self.assertEqual(client.api.call_args.args[1], {'search': 'registry.terraform.io', 'page': 2, 'limit': 100})
        client.api.side_effect = None
        client.api.return_value = {'unexpected': 'response'}
        summary = {'repository_discovery': [], 'errors': []}
        self.assertEqual(m.discover_repositories(client, 'example', 'infra', 1, summary), [])
        self.assertFalse(summary['discovery_complete'])
        self.assertEqual(summary['repository_discovery'][0]['status'], 'error')

    def test_provider_paths(self):
        for root in ('providers', 'plugins'):
            parsed = m.parse_provider(f'.terraform/{root}/registry.terraform.io/hashicorp/aws/5.0.0/linux_amd64/terraform-provider-aws_v5.0.0_x5')
            self.assertEqual((parsed['namespace'], parsed['version']), ('hashicorp', '5.0.0'))
        parsed = m.parse_provider('/cache/.terraform/plugins/linux_amd64/terraform-provider-aws_v3.37.0_x5')
        self.assertEqual((parsed['namespace'], parsed['provider'], parsed['version']), ('', 'aws', '3.37.0'))
        self.assertEqual(m.parse_provider(r'C:\cache\terraform-provider-random_v3.6.0_x5.exe')['version'], '3.6.0')
        self.assertIsNone(m.parse_provider('/bin/terraform'))
        self.assertEqual(m.parse_provider('/cache/terraform-provider-custom')['version'], '')

    def test_pagination_empty_page_and_deduplication(self):
        client = MagicMock()
        run = {'repo': 'example/infra', 'id': '10'}
        client.api.side_effect = [
            {'workflow_runs': [run], 'next_token': 'one'},
            {'workflow_runs': [], 'next_token': 'two'},
            {'workflow_runs': [run], 'has_more': False}]
        runs, summary = [], {'listing_pages': 0}
        m.list_runs(client, 'example', None, 1, 2, runs, summary)
        self.assertEqual(len(runs), 1)
        self.assertEqual(summary, {'listing_pages': 3, 'listing_complete': True})
        self.assertEqual(client.api.call_args_list[2].args[1]['next_token'], 'two')

    def test_repeated_token_is_error(self):
        client = MagicMock()
        client.api.return_value = {'workflow_runs': [], 'next_token': 'same'}
        with self.assertRaises(m.FetchError):
            m.list_runs(client, 'example', None, 1, 2, [], {'listing_pages': 0})

    def test_download_url_validation(self):
        self.assertTrue(m.download_url_allowed('https://bucket.s3.us-west-2.amazonaws.com/data?signature=secret'))
        for url in ('http://bucket.s3.amazonaws.com/data', 'https://evil.test/data',
                    'https://stepsecurity.io.evil.test/data', 'https://user@bucket.s3.amazonaws.com/data'):
            self.assertFalse(m.download_url_allowed(url))

    def test_auth_is_not_forwarded_to_download(self):
        client = m.Client('test-token')
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b'{}'
        with patch.object(m.urllib.request, 'build_opener') as build:
            build.return_value.open.return_value = response
            client.request(m.API + '/example/actions/runs')
            api_req = build.return_value.open.call_args.args[0]
            client.request('https://bucket.s3.amazonaws.com/data?signature=secret', False)
            download_req = build.return_value.open.call_args.args[0]
            self.assertEqual(api_req.get_header('Authorization'), 'Bearer test-token')
            self.assertIsNone(download_req.get_header('Authorization'))

    def test_run_attempt_and_coverage(self):
        client = MagicMock()
        client.api.return_value = {'run_attempt': 2, 'status': 'completed', 'jobs': [
            {'id': 11, 'has_raw_process_events': True}, {'id': 12},
            {'id': 13, 'has_raw_process_events': True}]}
        client.processes.side_effect = [{
            '1': {'exe': '/bin/terraform', 'arguments': ['terraform', 'validate', 'sensitive-argument']},
            '2': {'exe': '.terraform/providers/registry.terraform.io/hashicorp/random/3.6.0/linux_amd64/terraform-provider-random_v3.6.0_x5', 'ppid': '1', 'timestamp': '2026-01-01T00:00:00Z'}
        }, m.FetchError('HTTP 403')]
        result = m.inspect_run(client, 'example', {'repo': 'example/infra', 'id': 10})
        self.assertEqual([j['status'] for j in result['jobs']], ['downloaded', 'no_telemetry', 'error'])
        self.assertEqual(client.processes.call_args_list[0].args[1], 2)
        self.assertEqual(result['executions'][0]['parent_command'], 'validate')
        self.assertNotIn('sensitive-argument', json.dumps(result))
        self.assertEqual(len(result['errors']), 1)

    def test_partial_listing_preserves_report_and_nonzero_exit(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(m.os.environ, {'STEPSECURITY_API_KEY': 'test'}), patch.object(m.Client, 'api', side_effect=m.FetchError('HTTP 403')):
            status = m.main(['--org', 'example', '--full-scan', '--output-dir', tmp])
            summary = json.loads((Path(tmp) / 'summary.json').read_text())
            self.assertEqual(status, 1)
            self.assertFalse(summary['processing_complete'])
            self.assertEqual(summary['errors'][0]['stage'], 'listing')
            self.assertTrue((Path(tmp) / 'terraform_providers.csv').exists())

    def test_reports_distinguish_no_telemetry_and_no_findings(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary = {'listing_complete': True, 'errors': [], 'runs_not_completed': 0}
            m.write_reports(Path(tmp), [], [{'status': 'no_telemetry', 'process_records': 0}], summary)
            self.assertTrue(summary['processing_complete'])
            self.assertFalse(summary['telemetry_complete'])
            m.write_csv(Path(tmp) / 'escape.csv', [{'job': '=1+1'}], ['job'])
            self.assertIn("'=1+1", (Path(tmp) / 'escape.csv').read_text())


if __name__ == '__main__':
    unittest.main()
