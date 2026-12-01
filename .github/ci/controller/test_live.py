import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import live

SHA = 'a' * 40
IDS = {'overview': 10, 'eks': 11}


class LiveTests(unittest.TestCase):
    def test_initial_checks_bind_the_exact_run_attempt_and_reviewed_revision(self):
        calls = []

        def request(method, endpoint, body=None):
            calls.append((method, endpoint, body))
            return {'id': 10 + len(calls)}

        ids = live.initialize(['eks'], SHA, 12, 2, request)
        self.assertEqual({'overview', 'eks'}, set(ids))
        for _, _, body in calls:
            self.assertEqual(SHA, body['head_sha'])
            self.assertIn('/12/2/', body['external_id'])
            self.assertEqual('https://github.com/AndreKurait/opensearch-migrations/actions/runs/12/attempts/2',
                             body['details_url'])

    def test_log_messages_cannot_complete_checks_or_inject_phases(self):
        reporter = live.Reporter(IDS, SHA, 12, 1, 'eks')
        reporter.consume([dict(timestamp=123, message='Starting migration tests\n::error::pretend failure'),
                          dict(timestamp=124, message='Starting <script>bad</script>\nSUCCEEDED')])
        self.assertEqual('migration tests', reporter.record['phase'])
        self.assertEqual('queued', reporter.record['state'])
        self.assertEqual(124, reporter.record['lastLog'])

    def test_updates_are_bounded_and_reporting_outages_do_not_stop_workers(self):
        calls = []

        def unavailable(*args):
            calls.append(args)
            raise OSError('unavailable')

        reporter = live.Reporter(IDS, SHA, 12, 1, 'eks', unavailable, lambda: 10)
        with redirect_stdout(io.StringIO()), patch.dict('os.environ', RUNNER_TEMP='/nonexistent'):
            reporter.update('CodeBuild BUILD')
            reporter.update('CodeBuild BUILD')
            self.assertEqual(1, len(calls))
            reporter.update('Finished', state='failure', force=True)
            self.assertEqual(2, len(calls))

    def test_board_accepts_only_its_owned_check_and_stays_running_until_final_verification(self):
        calls = []
        reporter = live.Reporter(IDS, SHA, 12, 1, 'eks')
        check = dict(id=11, head_sha=SHA, external_id=live.identity(12, 1, 'eks'),
                     app={'slug': 'github-actions'}, output=live.fields(live.initial('eks')))

        def request(method, endpoint, body=None):
            calls.append((method, endpoint, body))
            return {'check_runs': [check]}

        reporter.request = request
        reporter.board()
        self.assertNotIn('conclusion', calls[-1][2])
        check['head_sha'] = 'b' * 40
        with self.assertRaisesRegex(ValueError, 'provenance'):
            reporter.board()

    def test_final_missing_evidence_cannot_turn_green(self):
        calls = []
        row = dict(suite='eks', state='unknown', tests=None, cleanup='unknown', cache=None,
                   evidenceAttempt=None, logs='https://github.com', artifact=None)
        live.finalize(IDS, [row], 12, 1, SHA, SHA, lambda *args: calls.append(args))
        self.assertTrue(all(call[2]['status'] == 'completed' and call[2]['conclusion'] == 'failure'
                            for call in calls))
        reporter = live.Reporter(IDS, SHA, 12, 1, 'eks', lambda *args: calls.append(args))
        reporter.board = lambda: None
        with patch.dict('os.environ', RUNNER_TEMP='/nonexistent'):
            reporter.update('Finished', state='success', force=True)
        self.assertEqual('failure', calls[-1][2]['conclusion'])

    def test_failed_job_reruns_can_reuse_checks_from_the_successful_selector(self):
        record = live.initial('eks')
        check = dict(id=11, head_sha=SHA, external_id=live.identity(12, 1, 'eks'),
                     app={'slug': 'github-actions'}, output=live.fields(record))
        reporter = live.Reporter(IDS, SHA, 12, 2, 'eks',
                                 lambda *_: {'check_runs': [check]})
        reporter.board()
        check['external_id'] = live.identity(12, 3, 'eks')
        with self.assertRaises(ValueError):
            reporter.board()

    def test_cancellation_closes_only_its_unfinished_owned_checks_and_keeps_cleanup_unknown(self):
        run = dict(id=12, run_attempt=2, path='.github/workflows/aws-integration.yml',
                   status='completed', conclusion='cancelled', head_branch='main',
                   head_repository={'full_name': live.REPO}, head_sha='b' * 40)
        checks = [dict(id=11, head_sha=SHA, external_id=live.identity(12, 1, 'eks'),
                       app={'slug': 'github-actions'}, status='in_progress', output=live.fields(live.initial('eks'))),
                  dict(id=12, head_sha=SHA, external_id=live.identity(13, 1, 'eks'),
                       app={'slug': 'github-actions'}, status='in_progress'),
                  dict(id=13, head_sha=SHA, external_id=live.identity(12, 1, 'cfn-create'),
                       app={'slug': 'github-actions'}, status='completed'),
                  dict(id=14, head_sha=SHA, external_id=live.identity(12, 1, 'cdc-k6'),
                       app={'slug': 'github-actions'}, status='in_progress',
                       output=live.fields(live.initial('cdc-k6')))]
        calls = []

        def request(method, endpoint, body=None):
            calls.append((method, endpoint, body))
            if endpoint == 'actions/runs/12':
                return dict(run_attempt=2, conclusion='cancelled')
            return {'check_runs': checks}

        live.cancel_run(run, lambda *_: {'sha': SHA}, request)
        writes = [call for call in calls if call[0] == 'PATCH']
        self.assertEqual(['check-runs/11', 'check-runs/14'], [call[1] for call in writes])
        self.assertEqual('cancelled', writes[0][2]['conclusion'])
        self.assertIn('not confirmed', writes[0][2]['output']['summary'])
        calls.clear()

        def newer(method, endpoint, body=None):
            calls.append((method, endpoint, body))
            return {'run_attempt': 3, 'conclusion': None}

        live.cancel_run(run, lambda *_: {'sha': SHA}, newer)
        self.assertEqual([('GET', 'actions/runs/12', None)], calls)
        run['head_repository']['full_name'] = 'untrusted/fork'
        with self.assertRaises(ValueError):
            live.cancel_run(run, lambda *_: {'sha': SHA}, request)


if __name__ == '__main__':
    unittest.main()
