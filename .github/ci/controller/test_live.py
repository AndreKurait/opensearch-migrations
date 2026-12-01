import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import live
import probe

SHA = 'a' * 40
IDS = {'overview': 10, 'eks': 11}


class GitHub:
    """Model immutable completed checks and a workflow-scoped check inventory."""
    def __init__(self):
        self.calls = []
        self.checks = []
        self.next_id = 10
        live.initialize(['eks'], SHA, 12, 1, self.request)
        self.calls.clear()

    def request(self, method, endpoint, body=None):
        self.calls.append((method, endpoint, body))
        if method == 'GET':
            if endpoint == f'commits/{SHA}':
                return {'parents': [{'sha': 'b' * 40}]}
            if endpoint.startswith('check-runs/'):
                return next(check for check in self.checks if endpoint == f'check-runs/{check["id"]}')
            name = parse_qs(urlsplit(endpoint).query)['check_name'][0]
            return {'check_runs': [dict(check) for check in self.checks if check['name'] == name]}
        if method == 'POST':
            check = dict(body, id=self.next_id, check_suite={'id': 99}, app={'slug': 'github-actions'})
            self.next_id += 1
            self.checks.append(check)
            return check
        check = next(check for check in self.checks if endpoint == f'check-runs/{check["id"]}')
        status = check['status']
        check.update(body)
        if status == 'completed':
            check['status'] = status
        return check


class LiveTests(unittest.TestCase):
    def test_real_api_probe_exercises_the_production_reporter_and_cleans_up(self):
        github = GitHub()
        github.checks.clear()
        env = dict(GITHUB_REPOSITORY=live.REPO, GITHUB_REF='refs/heads/main',
                   GITHUB_SHA=SHA, GITHUB_RUN_ID='12', GITHUB_RUN_ATTEMPT='1', RUNNER_TEMP='/nonexistent')
        with patch.dict('os.environ', env), patch.object(probe, 'api', github.request):
            with redirect_stdout(io.StringIO()):
                probe.main()
        self.assertEqual(7, len(github.checks))
        self.assertTrue(all(check['status'] == 'completed' and check['conclusion'] == 'neutral' and
                            check['name'].startswith('API probe / ') for check in github.checks))

    def test_release_identity_survives_initialization_and_reporting(self):
        calls = []

        def request(method, endpoint, body=None):
            calls.append(body)
            return {'id': len(calls)}

        ids = live.initialize(['eks'], SHA, 12, 2, request, release='3.4.2')
        self.assertEqual('3.4.2', ids['_release'])
        self.assertIn(f'release `3.4.2` (requested revision `{SHA}`)', calls[0]['output']['summary'])
        reporter = live.Reporter(ids, SHA, 12, 2, 'eks')
        self.assertEqual('3.4.2', reporter.release)
        self.assertNotIn('_release', reporter.checks)
        with self.assertRaisesRegex(ValueError, 'release'):
            live.initialize(['eks'], SHA, 12, 2, request, release='<script>')

    def test_initial_checks_bind_the_exact_run_attempt_and_reviewed_revision(self):
        calls = []

        def request(method, endpoint, body=None):
            calls.append((method, endpoint, body))
            return {'id': 10 + len(calls), 'check_suite': {'id': 99}}

        ids = live.initialize(['eks'], SHA, 12, 2, request)
        self.assertEqual({'overview', 'eks', '_parallel'}, set(ids))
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

    def test_capacity_waits_skip_aggregate_writes_and_parallelism_bounds_heartbeats(self):
        github = GitHub()
        reporter = live.Reporter(dict(IDS, _parallel=9), SHA, 12, 1, 'eks', github.request, lambda: 100)
        with patch.dict('os.environ', RUNNER_TEMP='/nonexistent'):
            reporter.update('Waiting for sandbox capacity')
            self.assertEqual(400, reporter.next_update)
            self.assertEqual(['GET', 'GET', 'PATCH'], [call[0] for call in github.calls])
            github.calls.clear()
            reporter.update('Launching worker', force=True)
            self.assertEqual(316, reporter.next_update)
            self.assertEqual(['GET', 'GET', 'PATCH', 'PATCH'], [call[0] for call in github.calls])

    def test_full_matrix_heartbeat_bounds_shared_api_usage(self):
        github = GitHub()
        checks = dict.fromkeys(['overview', *live.SUITES])
        checks.update(IDS, _parallel=2)
        reporter = live.Reporter(checks, SHA, 12, 1, 'eks', github.request, lambda: 0)
        with patch.dict('os.environ', RUNNER_TEMP='/nonexistent'):
            reporter.update('CodeBuild BUILD')
        self.assertLessEqual(len(github.calls) * 2 * 3600 / reporter.next_update, 600)

    def test_name_lookup_stops_at_its_history_bound(self):
        calls = []

        def request(*args):
            calls.append(args)
            return {'check_runs': [{}] * 100}

        reporter = live.Reporter(IDS, SHA, 12, 1, 'eks', request)
        with self.assertRaisesRegex(ValueError, 'page bound'):
            reporter.refresh()
        self.assertEqual(10, len(calls))

    def test_board_accepts_only_its_owned_checks_and_stays_running_until_final_verification(self):
        github = GitHub()
        reporter = live.Reporter(IDS, SHA, 12, 1, 'eks', github.request)
        reporter.board()
        self.assertNotIn('conclusion', github.calls[-1][2])
        github.checks[1]['head_sha'] = 'b' * 40
        with self.assertRaisesRegex(ValueError, 'provenance'):
            reporter.board()

    def test_null_provenance_is_rejected_without_stopping_the_worker(self):
        github = GitHub()
        github.checks[1]['head_sha'] = None
        reporter = live.Reporter(IDS, SHA, 12, 1, 'eks', github.request)
        with patch.dict('os.environ', RUNNER_TEMP='/nonexistent'), redirect_stdout(io.StringIO()) as output:
            reporter.update('CodeBuild BUILD')
        self.assertIn('Live report update unavailable', output.getvalue())
        github.checks[1]['head_sha'] = SHA
        github.checks[1]['app'] = None
        with self.assertRaisesRegex(ValueError, 'provenance'):
            reporter.board()

    def test_final_missing_evidence_cannot_turn_green(self):
        github = GitHub()
        row = dict(suite='eks', state='unknown', tests=None, cleanup='unknown', cache=None,
                   evidenceAttempt=None, logs='https://github.com', artifact=None)
        live.finalize(IDS, [row], 12, 1, SHA, SHA, github.request)
        writes = [call for call in github.calls if call[0] == 'PATCH']
        self.assertTrue(all(call[2]['status'] == 'completed' and call[2]['conclusion'] == 'failure'
                            for call in writes))
        github = GitHub()
        reporter = live.Reporter(IDS, SHA, 12, 1, 'eks', github.request)
        with patch.dict('os.environ', RUNNER_TEMP='/nonexistent'):
            reporter.update('Finished', state='success', force=True)
        self.assertEqual('failure', github.checks[1]['conclusion'])

    def test_failed_job_reruns_create_fresh_checks_and_watch_reuses_them(self):
        github = GitHub()
        for check in github.checks:
            check.update(status='completed', conclusion='failure')
        reporter = live.Reporter(IDS, SHA, 12, 2, 'eks', github.request)
        with patch.dict('os.environ', RUNNER_TEMP='/nonexistent'):
            reporter.update('Launching worker', force=True)
        self.assertEqual(4, len(github.checks))
        self.assertEqual('completed', github.checks[1]['status'])
        self.assertEqual('in_progress', github.checks[3]['status'])
        self.assertEqual(live.identity(12, 2, 'eks'), github.checks[3]['external_id'])
        watcher = live.Reporter(IDS, SHA, 12, 2, 'eks', github.request)
        with patch.dict('os.environ', RUNNER_TEMP='/nonexistent'):
            watcher.update('CodeBuild BUILD', force=True)
        self.assertEqual(4, len(github.checks))
        self.assertEqual(13, watcher.checks['eks'])

    def test_newer_attempt_checks_reject_delayed_updates(self):
        github = GitHub()
        github.checks[1]['external_id'] = live.identity(12, 3, 'eks')
        reporter = live.Reporter(IDS, SHA, 12, 2, 'eks', github.request)
        with self.assertRaisesRegex(ValueError, 'provenance'):
            reporter.board()
        self.assertTrue(all(call[0] == 'GET' for call in github.calls))

    def test_old_selector_names_still_support_fresh_retry_discovery(self):
        github = GitHub()
        for check in github.checks:
            check['name'] = check['name'].rsplit(' / ', 1)[0]
        old = dict(IDS, _nodes={'eks': 'legacy-node'}, _check_suite=99)
        reporter = live.Reporter(old, SHA, 12, 2, 'eks', github.request)
        reporter.board()
        self.assertEqual(4, len(github.checks))
        watcher = live.Reporter(old, SHA, 12, 2, 'eks', github.request)
        watcher.board()
        self.assertEqual(4, len(github.checks))

    def test_foreign_checks_are_ignored_and_wrong_record_attempt_is_rejected(self):
        github = GitHub()
        github.checks.append(dict(github.checks[1], id=20, external_id=live.identity(13, 1, 'eks'),
                                  head_sha='b' * 40))
        reporter = live.Reporter(IDS, SHA, 12, 1, 'eks', github.request)
        reporter.board()
        self.assertEqual(11, reporter.checks['eks'])
        github.checks[1]['output'] = live.fields(live.initial('eks', 2))
        with self.assertRaisesRegex(ValueError, 'suite state'):
            reporter.board()

    def test_final_rerun_preserves_prior_suite_evidence_and_finishes_new_overview(self):
        github = GitHub()
        row = dict(suite='eks', state='success',
                   tests={'tests': 1, 'passed': 1, 'failures': 0, 'errors': 0, 'skipped': 0},
                   cleanup='success', cache=None, evidenceAttempt=1, logs='https://github.com', artifact=None)
        live.finalize(IDS, [row], 12, 1, SHA, SHA, github.request)
        old = dict(github.checks[1])
        github.calls.clear()
        live.finalize(IDS, [row], 12, 2, SHA, SHA, github.request)
        self.assertEqual(old, github.checks[1])
        self.assertEqual(3, len(github.checks))
        self.assertEqual('success', github.checks[2]['conclusion'])
        self.assertEqual(live.identity(12, 2, 'overview'), github.checks[2]['external_id'])

    def test_concurrent_retry_overviews_are_reconciled_without_stuck_checks(self):
        github = GitHub()
        for check in github.checks:
            check.update(status='completed', conclusion='failure')
        snapshot = [dict(check) for check in github.checks]
        live.Reporter(IDS, SHA, 12, 2, '', github.request).refresh()

        def stale_request(method, endpoint, body=None):
            if method == 'GET':
                name = parse_qs(urlsplit(endpoint).query)['check_name'][0]
                return {'check_runs': [check for check in snapshot if check['name'] == name]}
            return github.request(method, endpoint, body)

        live.Reporter(IDS, SHA, 12, 2, '', stale_request).refresh()
        self.assertEqual(4, len(github.checks))
        self.assertTrue(all(check['status'] == 'in_progress' for check in github.checks[2:]))
        row = dict(suite='eks', state='unknown', tests=None, cleanup='unknown', cache=None,
                   evidenceAttempt=None, logs='https://github.com', artifact=None)
        live.finalize(IDS, [row], 12, 2, SHA, SHA, github.request)
        self.assertTrue(all(check['status'] == 'completed' for check in github.checks))
        self.assertEqual('neutral', github.checks[2]['conclusion'])
        self.assertEqual('failure', github.checks[3]['conclusion'])
        self.assertIn('does not confirm', github.checks[2]['output']['summary'])

    def test_cancelled_rerun_uses_prior_approved_pr_plan(self):
        run = dict(id=12, run_attempt=2, path='.github/workflows/aws-integration.yml',
                   status='completed', conclusion='cancelled', head_branch='main',
                   head_repository={'full_name': live.REPO}, head_sha='b' * 40)
        calls = []

        def request(method, endpoint, body=None):
            calls.append(endpoint)
            if 'artifacts?' in endpoint:
                return {'artifacts': [dict(name='aws-approved-plan-12-1', expired=False)]}
            if endpoint == 'actions/runs/12':
                return dict(run_attempt=2, conclusion='cancelled')
            return {'check_runs': []}

        live.cancel_run(run, lambda run, attempt: {'sha': SHA} if attempt == 1 else None, request)
        self.assertTrue(any(f'commits/{SHA}/' in endpoint for endpoint in calls))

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
        metadata = writes[0][2]['output']['summary'].rsplit(live.MARKER, 1)[1][:-3]
        self.assertEqual('cancelled', live.validate_record(live.json.loads(metadata))['state'])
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
