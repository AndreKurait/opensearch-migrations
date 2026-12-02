import base64
from copy import deepcopy
import io
import json
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import label_signal as signal
import plan

REPO = 'AndreKurait/opensearch-migrations'
FORK = 'contributor/fork'
SHA = 'a' * 40
MERGE = 'b' * 40


def archive(entries):
    body = io.BytesIO()
    with ZipFile(body, 'w') as zip_file:
        for name, value in entries.items():
            zip_file.writestr(name, value)
    return body.getvalue()


class LabelSignalTests(unittest.TestCase):
    def setUp(self):
        self.event = {'action': 'completed', 'workflow_run': {'id': 123, 'run_attempt': 1}}
        self.request = {'pr': 12, 'sha': SHA, 'label': 'run-cfn-tests'}
        self.run = {
            'id': 123, 'run_attempt': 1, 'event': 'pull_request', 'status': 'completed', 'conclusion': 'success',
            'path': signal.SIGNAL, 'workflow_id': 8, 'head_sha': SHA, 'head_repository': {'full_name': FORK},
            'repository': {'full_name': REPO}, 'actor': {'login': 'reviewer'},
            'referenced_workflows': [{'path': f'{REPO}/{signal.JOB}@{MERGE}', 'sha': MERGE,
                                     'ref': 'refs/pull/12/merge'}],
        }
        self.pr = {'state': 'open', 'base': {'ref': 'main', 'repo': {'full_name': REPO}},
                   'head': {'sha': SHA, 'repo': {'full_name': FORK}}, 'labels': [{'name': 'run-cfn-tests'}]}
        self.asset = {'id': 9, 'name': 'aws-pr-label-123-1', 'expired': False, 'size_in_bytes': 200,
                      'workflow_run': {'id': 123}}
        self.responses = {
            f'repos/{REPO}/actions/runs/123': self.run,
            f'repos/{REPO}/actions/workflows/aws-pr-label.yml':
                {'id': 8, 'path': signal.SIGNAL, 'state': 'active'},
            f'repos/{REPO}/collaborators/reviewer/permission': {'permission': 'maintain'},
            f'repos/{REPO}/actions/runs/123/artifacts?name=aws-pr-label-123-1&per_page=2':
                {'total_count': 1, 'artifacts': [self.asset]},
            f'repos/{REPO}/pulls/12': self.pr,
            f'repos/{REPO}/git/commits/{MERGE}': {'sha': MERGE, 'parents': [{'sha': 'c' * 40}, {'sha': SHA}]},
        }
        for path in (signal.SIGNAL, signal.JOB):
            body = (signal.ROOT / path).read_bytes()
            row = {'type': 'file', 'encoding': 'base64', 'size': len(body),
                   'content': base64.b64encode(body).decode()}
            self.responses[f'repos/{REPO}/contents/{path}?ref={MERGE}'] = deepcopy(row)
            self.responses[f'repos/{FORK}/contents/{path}?ref={SHA}'] = deepcopy(row)
        self.calls = []

    def api(self, path):
        self.calls.append(path)
        return self.responses[path]

    def read(self, body=None):
        body = body if body is not None else archive({signal.REQUEST: json.dumps(self.request)})
        with patch.object(signal, 'download', return_value=body):
            return signal.read_request(self.event, REPO, {'run-cfn-tests': (), 'all': ()}, self.api)

    def test_authenticates_fork_label_sha_and_executed_merge_workflows(self):
        self.assertEqual(self.read(), {**self.request, 'actor': 'reviewer'})
        for path in (signal.SIGNAL, signal.JOB):
            self.assertIn(f'repos/{REPO}/contents/{path}?ref={MERGE}', self.calls)
            self.assertIn(f'repos/{FORK}/contents/{path}?ref={SHA}', self.calls)

    def test_authenticated_signal_reaches_only_its_group_in_the_normal_controller(self):
        event = {**self.event, 'repository': {'full_name': REPO}}
        body = archive({signal.REQUEST: json.dumps(self.request)})
        with patch.object(signal, 'download', return_value=body):
            result = plan.plan('workflow_run', event, REPO, 'c' * 40, 'refs/heads/main', self.api)
        self.assertEqual((result['sha'], result['ref'], result['pr']), (SHA, 'refs/pull/12/head', '12'))
        self.assertEqual(json.loads(result['matrix']), ['cfn-create', 'cfn-import'])

    def automatic_request(self):
        self.request['label'] = signal.AUTOMATIC
        self.run['head_repository']['full_name'] = REPO
        self.pr['head']['repo']['full_name'] = REPO
        self.pr['draft'] = False
        for path in (signal.SIGNAL, signal.JOB):
            self.responses[f'repos/{REPO}/contents/{path}?ref={SHA}'] = deepcopy(
                self.responses[f'repos/{FORK}/contents/{path}?ref={SHA}'])

    def test_automatic_update_runs_only_smoke_even_with_existing_suite_labels(self):
        self.automatic_request()
        self.pr['labels'] = [{'name': 'run-cfn-tests'}, {'name': 'cdc-tests'}]
        event = {**self.event, 'repository': {'full_name': REPO}}
        body = archive({signal.REQUEST: json.dumps(self.request)})
        with patch.object(signal, 'download', return_value=body):
            result = plan.plan('workflow_run', event, REPO, 'c' * 40, 'refs/heads/main', self.api)
        self.assertEqual(json.loads(result['matrix']), ['cfn-create'])
        self.assertEqual(result['sha'], SHA)

    def test_automatic_update_rejects_forks_drafts_and_stale_heads(self):
        self.automatic_request()
        for changes in [
            {'draft': True},
            {'head': {'sha': SHA, 'repo': {'full_name': FORK}}},
            {'head': {'sha': 'd' * 40, 'repo': {'full_name': REPO}}},
        ]:
            with self.subTest(changes=changes), patch.dict(self.pr, changes), self.assertRaises(ValueError):
                self.read()

    def test_automatic_update_still_requires_current_write_permission(self):
        self.automatic_request()
        self.responses[f'repos/{REPO}/collaborators/reviewer/permission']['permission'] = 'read'
        with self.assertRaises(PermissionError):
            self.read()
        self.assertFalse(any('/artifacts?' in call for call in self.calls))

    def test_forged_or_changed_run_cannot_supply_a_request(self):
        for changes in [
            {'event': 'workflow_dispatch'}, {'path': '.github/workflows/CI.yml'}, {'workflow_id': 99},
            {'status': 'in_progress'}, {'conclusion': 'failure'}, {'run_attempt': 2},
            {'repository': {'full_name': FORK}}, {'actor': {'login': 'invalid/actor'}},
        ]:
            with self.subTest(changes=changes), patch.dict(self.run, changes), self.assertRaises(ValueError):
                self.read()
        self.responses[f'repos/{REPO}/collaborators/reviewer/permission']['permission'] = 'triage'
        self.calls.clear()
        with self.assertRaises(PermissionError):
            self.read()
        # Authorization is checked before reading even a data-only artifact.
        self.assertFalse(any('/artifacts?' in call for call in self.calls))

    def test_rejects_stale_heads_removed_labels_and_other_prs(self):
        for changes in [
            {'state': 'closed'}, {'head': {'sha': 'd' * 40, 'repo': {'full_name': FORK}}},
            {'head': {'sha': SHA, 'repo': {'full_name': 'someone/else'}}}, {'labels': []},
            {'base': {'ref': 'other', 'repo': {'full_name': REPO}}},
            {'base': {'ref': 'main', 'repo': {'full_name': FORK}}},
        ]:
            with self.subTest(changes=changes), patch.dict(self.pr, changes), self.assertRaises(ValueError):
                self.read()
        for changes in [{'pr': True}, {'sha': 'd' * 40}, {'label': 'all'}, {'label': 'unrelated'},
                        {'command': 'run-me'}, {'label': ['run-cfn-tests']}]:
            with self.subTest(changes=changes), patch.dict(self.request, changes), self.assertRaises(ValueError):
                self.read()

    def test_rejects_swapped_expired_oversized_and_path_traversal_artifacts(self):
        for changes in [{'id': True}, {'name': 'other'}, {'expired': True},
                        {'workflow_run': {'id': 124}}, {'size_in_bytes': signal.MAX_ARCHIVE + 1}]:
            with self.subTest(changes=changes), patch.dict(self.asset, changes), self.assertRaises(ValueError):
                self.read()
        for entries in [
            {'../label-request.json': '{}'}, {signal.REQUEST: '{}', 'execute.py': 'bad'},
            {signal.REQUEST: ' ' * (signal.MAX_REQUEST + 1)}, {signal.REQUEST: 'not json'},
        ]:
            with self.subTest(entries=list(entries)), self.assertRaises((ValueError, json.JSONDecodeError)):
                self.read(archive(entries))
        with self.assertRaises(ValueError):
            self.read(b'x' * (signal.MAX_ARCHIVE + 1))

    def test_rejects_replaced_signal_or_child_at_both_head_and_executed_merge(self):
        for repo, ref in ((FORK, SHA), (REPO, MERGE)):
            for path in (signal.SIGNAL, signal.JOB):
                key = f'repos/{repo}/contents/{path}?ref={ref}'
                body = b'on: pull_request\njobs: malicious\n'
                row = {'type': 'file', 'encoding': 'base64', 'size': len(body),
                       'content': base64.b64encode(body).decode()}
                with self.subTest(repo=repo, path=path), patch.dict(self.responses, {key: row}):
                    with self.assertRaisesRegex(ValueError, 'differ from reviewed main'):
                        self.read()

    def test_rejects_unrelated_or_external_reusable_workflow_provenance(self):
        reference = self.run['referenced_workflows'][0]
        for changes in [{'path': f'{FORK}/{signal.JOB}@{MERGE}'}, {'ref': 'refs/heads/main'},
                        {'sha': SHA}, {'ref': 'refs/pull/13/merge'}]:
            with self.subTest(changes=changes), patch.dict(reference, changes), self.assertRaises(ValueError):
                self.read()
        for references in [[], [reference, reference]]:
            with patch.dict(self.run, {'referenced_workflows': references}), self.assertRaises(ValueError):
                self.read()
        key = f'repos/{REPO}/git/commits/{MERGE}'
        with patch.dict(self.responses, {key: {'sha': MERGE, 'parents': [{'sha': SHA}]}}):
            with self.assertRaises(ValueError):
                self.read()


if __name__ == '__main__':
    unittest.main()
