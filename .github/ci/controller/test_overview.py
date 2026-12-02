import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import warnings
from zipfile import ZipFile

import overview

SHA = 'a' * 40
REPORT = dict(tests=3, failures=0, errors=0, skipped=1)


def artifact(attempt=1):
    return dict(id=attempt, name=f'aws-eks-{attempt}')


class OverviewTests(unittest.TestCase):
    def test_release_identity_does_not_depend_on_live_check_creation(self):
        with tempfile.TemporaryDirectory() as directory:
            summary = Path(directory) / 'summary.md'
            env = dict(GITHUB_REPOSITORY=overview.REPO, GITHUB_REF='refs/heads/main',
                       GITHUB_RUN_ID='12', GITHUB_RUN_ATTEMPT='1', SHA=SHA, CONTROLLER_SHA=SHA,
                       LIVE_CHECKS='', RELEASE='3.4.2', MATRIX='[{"suite":"eks"}]', RUNNER_TEMP=directory,
                       GITHUB_STEP_SUMMARY=str(summary))
            with patch.dict('os.environ', env), patch.object(overview, 'pages', return_value=[]):
                overview.main()
            self.assertIn('release `3.4.2`', summary.read_text())
            report = json.loads((Path(directory) / 'aws-overview/overview.json').read_text())
            self.assertEqual('3.4.2', report['release'])

    def test_release_report_distinguishes_version_from_requested_revision(self):
        text = overview.markdown([], 12, 1, SHA, SHA, release='3.4.2')
        self.assertIn(f'release `3.4.2` (requested revision `{SHA}`)', text)
        html = overview.html([], 12, 1, SHA, SHA, release='3.4.2')
        self.assertIn('3.4.2', html)
        self.assertIn('Requested revision', html)

    def rows(self, files, *, jobs=None, artifacts=None, attempt=1):
        jobs = jobs if jobs is not None else [
            dict(name='eks / worker / watch / watch', status='completed', conclusion='success')]
        return overview.model(['eks'], jobs, artifacts or [artifact()], 12, attempt, lambda *_: files)

    def test_green_requires_both_test_and_cleanup_evidence(self):
        row = self.rows({'summary.json': REPORT, 'cleanup/summary.json': REPORT})[0]
        self.assertEqual('success', row['state'])
        self.assertEqual(2, row['tests']['passed'])
        self.assertEqual('unknown', self.rows({'summary.json': REPORT})[0]['state'])
        self.assertEqual('unknown', self.rows({})[0]['state'])
        failed_cleanup = dict(REPORT, failures=1)
        self.assertEqual('failure', self.rows({
            'summary.json': REPORT, 'cleanup/summary.json': failed_cleanup})[0]['state'])

    def test_failed_or_running_jobs_override_passing_reports(self):
        files = {'summary.json': REPORT, 'cleanup/summary.json': REPORT}
        for conclusion, expected in [('failure', 'failure'), ('cancelled', 'cancelled')]:
            with self.subTest(conclusion=conclusion):
                jobs = [dict(name='eks / outcome', status='completed', conclusion=conclusion)]
                self.assertEqual(expected, self.rows(files, jobs=jobs)[0]['state'])
        jobs = [dict(name='eks / worker / watch', status='in_progress', conclusion=None)]
        self.assertEqual('running', self.rows(files, jobs=jobs)[0]['state'])

    def test_rerun_reuses_and_labels_only_its_latest_prior_evidence(self):
        rows = self.rows({'summary.json': REPORT}, artifacts=[artifact(1), artifact(3)], attempt=2)
        self.assertEqual(1, rows[0]['evidenceAttempt'])
        self.assertIn('attempt 1', overview.markdown(rows, 12, 2, SHA, SHA))
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            self.rows({}, artifacts=[artifact(), artifact()])

    def test_untrusted_counts_and_oversized_or_duplicate_json_are_rejected(self):
        for report in [dict(REPORT, tests=True), dict(REPORT, failures=4), dict(REPORT, errors=-1)]:
            with self.subTest(report=report), self.assertRaises(ValueError):
                overview.counts(report)
        for payload in [' ' * 8193, '{"tests":3}']:
            file = io.BytesIO()
            with ZipFile(file, 'w') as archive:
                archive.writestr('summary.json', payload)
            file.seek(0)
            if len(payload) > 8192:
                with self.assertRaises(ValueError):
                    overview.read_reports(file)
        self.assertNotIn('suite', overview.counts(dict(REPORT, suite='<script>bad</script>')))
        file = io.BytesIO()
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', UserWarning)
            with ZipFile(file, 'w') as archive:
                archive.writestr('summary.json', '{}')
                archive.writestr('summary.json', '{}')
        file.seek(0)
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            overview.read_reports(file)

    def test_artifact_identity_is_checked_before_network_download(self):
        valid = dict(id=1, expired=False, workflow_run={'id': 12}, size_in_bytes=100)
        for changed in [dict(valid, id=True), dict(valid, expired=True),
                        dict(valid, workflow_run={'id': 13}),
                        dict(valid, size_in_bytes=overview.MAX_ARCHIVE + 1)]:
            with self.subTest(changed=changed), patch.object(overview.subprocess, 'run') as download:
                with self.assertRaises(ValueError):
                    overview.report_files(changed, 12)
                download.assert_not_called()

    def test_html_is_offline_accessible_and_escapes_public_fields(self):
        rows = self.rows({'summary.json': REPORT, 'cleanup/summary.json': REPORT})
        html = overview.html(rows, 12, 1, '<script>alert(1)</script>', SHA)
        self.assertNotIn('<script>alert(1)</script>', html)
        self.assertIn('&lt;script&gt;', html)
        self.assertIn("default-src 'none'", html)
        self.assertIn('aria-live="polite"', html)
        self.assertNotIn('fetch(', html)
        self.assertIn('data-filter="attention"', html)
        self.assertIn('2 passed', html)
        self.assertEqual(json.loads(json.dumps(rows)), rows)


if __name__ == '__main__':
    unittest.main()
