import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import worker


class PassiveEvidence(unittest.TestCase):
    def test_macos_runtime_dns_records_membership_without_network_authorization(self):
        import ipaddress
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'config.json').write_text(json.dumps({
                'runtimeHosts': ['broker.actions.githubusercontent.com']}))
            with patch.object(worker, 'command', return_value=json.dumps(
                    ['140.82.112.21', '20.85.130.105', '127.0.0.1'])) as call:
                rows = worker.mac_runtime_dns(root, [ipaddress.ip_network('140.82.112.0/24')], True)
            self.assertEqual(len(rows), 2)
            self.assertTrue(rows[0]['addresses'][0]['inAllowed443Table'])
            self.assertFalse(rows[0]['addresses'][1]['inAllowed443Table'])
            self.assertNotIn('127.0.0.1', json.dumps(rows))
            self.assertTrue(all(c.args[0][:3] == ['/usr/bin/python3', '-I', '-c']
                                for c in call.call_args_list))

    def test_process_arguments_and_paths_never_enter_evidence(self):
        rows = worker.process_rows(
            '1 0 501 1024 0.0 /private/secret-canary/bin/node\n'
            '2 1 501 1024 1.0 node --token=secret-canary\n'
            '3 1 501 1024 0.0 /tmp/unapproved-secret-canary\n'
            '4 1 501 2048 3.0 /runner/Runner.Worker\n'
        )
        self.assertEqual([row['name'] for row in rows], ['Runner.Worker', 'node'])
        self.assertNotIn('secret-canary', json.dumps(rows))

    def test_connections_retain_only_approved_process_and_public_tls_peer(self):
        rows = worker.connection_rows(
            'ESTAB 0 0 10.0.0.1:1234 140.82.112.21:443 users:(("Runner.Worker",pid=4,fd=3))\n'
            'ESTAB 0 0 10.0.0.1:1234 127.0.0.1:443 users:(("node",pid=2,fd=3))\n'
            'ESTAB 0 0 10.0.0.1:1234 140.82.112.21:80 users:(("node",pid=2,fd=3))\n'
            'ESTAB 0 0 10.0.0.1:1234 140.82.112.21:443 users:(("secret-canary",pid=2,fd=3))\n'
        )
        self.assertEqual(rows, [dict(state='ESTAB', peer='140.82.112.21', port=443,
                                     pid=4, name='Runner.Worker')])
        self.assertNotIn('10.0.0.1', json.dumps(rows))
        self.assertNotIn('secret-canary', json.dumps(rows))

    def test_macos_connections_are_passive_public_and_bounded(self):
        text = ('p4\ncRunner.Worker\nf10\nn10.0.0.1:123->[::ffff:140.82.112.21]:443\nTST=ESTABLISHED\n'
                'p5\ncnode\nf11\nn10.0.0.1:124->127.0.0.1:443\nTST=SYN_SENT\n'
                'p6\ncsecret-canary\nf12\nn10.0.0.1:125->140.82.112.21:443\nTST=ESTABLISHED\n')
        self.assertEqual(worker.mac_connections(text), [dict(pid=4, name='Runner.Worker',
            peer='140.82.112.21', port=443, state='ESTABLISHED')])
        self.assertNotIn('secret-canary', json.dumps(worker.mac_connections(text)))
        self.assertEqual(len(worker.mac_connections(text * 100)), 40)

    def test_macos_table_membership_and_snapshot_size(self):
        def response(args):
            if 'lsof' in args[0]:
                return 'p4\ncRunner.Listener\nf10\nn10.0.0.1:123->140.82.112.21:443\nTST=SYN_SENT\n'
            if args[-1] == '-Tshow': return '140.82.112.0/24\n127.0.0.1\n'
            return 'x' * 262144
        with tempfile.TemporaryDirectory() as directory, patch.object(worker, 'command', side_effect=response):
            row = worker.mac_snapshot(Path(directory))
        self.assertTrue(row['connections'][0]['inAllowed443Table'])
        self.assertNotIn('127.0.0.1', json.dumps(row))
        self.assertLess(len(json.dumps(row)), 24000)

    def test_history_keeps_baseline_and_latest_within_output_limit(self):
        rows = [{'index': index, 'data': 'a' * 14000} for index in range(15)]
        bounded = worker.bounded_history(rows)
        self.assertEqual(bounded[0]['index'], 0)
        self.assertEqual(bounded[-1]['index'], 14)
        self.assertLessEqual(len(json.dumps(bounded)), 56000)

    def test_dns_report_never_copies_urls_tokens_unknown_fields_or_private_addresses(self):
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / 'runtime-dns-metadata.json'
            file.write_text(json.dumps({
                'token': 'secret-canary',
                'sources': {'ACTIONS_RUNTIME_URL': 'pipelines.actions.githubusercontent.com',
                            'ACTIONS_RUNTIME_TOKEN': 'secret-canary'},
                'results': [
                    {'host': 'pipelines.actions.githubusercontent.com',
                     'addresses': ['140.82.112.21', '127.0.0.1'], 'url': 'https://secret-canary'},
                    {'host': 'broker.actions.githubusercontent.com', 'error': 'DNS_LOOKUP_FAILED'},
                    {'host': 'secret-canary.example', 'error': 'secret-canary'},
                ],
            }))
            result = worker.dns_report(file)
            self.assertTrue(result['available'])
            self.assertEqual(len(result['results']), 2)
            self.assertEqual(result['results'][0]['addresses'], ['140.82.112.21'])
            self.assertEqual(result['results'][1]['error'], 'DNS_LOOKUP_FAILED')
            self.assertNotIn('secret-canary', json.dumps(result))
            self.assertNotIn('127.0.0.1', json.dumps(result))
            alias = Path(directory) / 'alias'
            alias.symlink_to(file)
            self.assertEqual(worker.dns_report(alias), {'available': False})

    def test_local_commands_do_not_inherit_runtime_credentials(self):
        with patch.dict(os.environ, {'STARTUP_OBSERVATION_TOKEN': 'secret-canary'}), \
                patch.object(subprocess, 'run', return_value=Mock(returncode=0, stdout='ok')) as run:
            self.assertEqual(worker.command(['/usr/bin/ps']), 'ok')
            self.assertEqual(run.call_args.kwargs['env'], worker.SAFE_ENV)
            self.assertNotIn('secret-canary', json.dumps(run.call_args.kwargs))

    def test_publication_auth_is_confined_to_github_api_and_not_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'config.json').write_text(json.dumps({
                'run': '123', 'attempt': '1', 'sha': 'a' * 40,
                'runtimeHosts': ['broker.actions.githubusercontent.com'],
            }))
            responses = [{'check_runs': []}, {'id': 42}, {'id': 42}]

            def call(args, **kwargs):
                self.assertEqual(args[:2], ['gh', 'api'])
                self.assertIn('repos/AndreKurait/opensearch-migrations/', args[4])
                self.assertEqual(kwargs['env']['GH_TOKEN'], 'secret-canary')
                self.assertNotIn('secret-canary', kwargs['input'] or '')
                return Mock(returncode=0, stdout=json.dumps(responses.pop(0)), check_returncode=lambda: None)

            stopped = Mock()
            stopped.is_set.return_value = True
            with patch.dict(os.environ, {'STARTUP_OBSERVATION_TOKEN': 'secret-canary'}), \
                    patch.object(worker, 'snapshot', return_value={'phase': 'before-observer-main'}), \
                    patch.object(worker.threading, 'Event', return_value=stopped), \
                    patch.object(worker.signal, 'signal'), patch.object(worker.subprocess, 'run', side_effect=call):
                worker.observe(root)
            self.assertEqual(json.loads((root / 'check.json').read_text()), {'id': 42})
            self.assertTrue((root / 'ready').exists())
            self.assertTrue((root / 'done').exists())
            self.assertEqual(responses, [])


if __name__ == '__main__':
    unittest.main()
