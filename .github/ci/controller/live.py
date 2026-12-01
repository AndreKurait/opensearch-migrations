"""Publish bounded live GitHub checks from the trusted controller, never candidate code."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import time

from capacity import REPO
from report import LABELS, cache_counts, cache_text, counts, markdown, source_text, test_text
from parameters import SUITES
from plan import RELEASE, SHA

MARKER = '\n<!--aws-live:'
PHASES = {'integration suite', 'cluster configuration', 'NextGen collection deployment',
          'console configuration', 'isolated build stack', 'test VPC deployment',
          'EKS deployment and install', 'private cluster deployment', 'console deployment validation',
          'dashboard validation', 'build transform test images', 'migration tests',
          'workload NodePool validation', 'CloudWatch connectivity', 'stage cleanup'}


def api(method, endpoint, body=None):
    args = ['gh', 'api', '--method', method, endpoint if endpoint == 'graphql' else f'repos/{REPO}/{endpoint}']
    if body is not None:
        args.extend(['--input', '-'])
    return json.loads(subprocess.check_output(
        args, input=json.dumps(body).encode() if body is not None else None, timeout=20,
    ))


def identity(run, attempt, suite):
    return f'aws-live/{run}/{attempt}/{suite}'


def validate_record(record):
    if (not isinstance(record, dict) or set(record) != {
        'suite', 'attempt', 'state', 'phase', 'tests', 'cache', 'cleanup', 'updated', 'lastLog'
    } or record['suite'] not in SUITES or record['state'] not in {*LABELS, 'queued'} or
            type(record['attempt']) is not int or record['attempt'] < 1 or
            record['cleanup'] not in {'unknown', 'success', 'failure'} or
            not isinstance(record['phase'], str) or
            not re.fullmatch(r'[A-Za-z0-9 _;.-]{1,100}', record['phase']) or
            not isinstance(record['updated'], str) or
            not re.fullmatch(r'[0-9]{4}-[0-9T:+-]{20}', record['updated']) or
            type(record['lastLog']) is not int or not 0 <= record['lastLog'] < 2**53):
        raise ValueError('Invalid live suite state')
    cache_counts(record['cache'])
    return dict(record, tests=counts(record['tests']) if record['tests'] is not None else None)


def fields(record):
    public = validate_record(record)
    stamp = record['lastLog']
    last_log = (datetime.fromtimestamp(stamp / 1000, timezone.utc).isoformat(timespec='seconds')
                if 0 < stamp < 253402300799000 else 'not yet available')
    return {'title': f'{record["suite"]}: {record["phase"]}',
            'summary': (f'**{LABELS.get(record["state"], "⏳ Queued")}** · {record["phase"]}\n\n'
                        f'Updated {record["updated"]}. Last worker output: {last_log}.\n\n'
                        f'Tests: {test_text(public)}\n\nCleanup: {LABELS[record["cleanup"]]}\n\n'
                        f'Cache: {cache_text(public)}' + MARKER + json.dumps(public, separators=(',', ':')) + '-->')}


def initial(suite, attempt=1):
    return dict(suite=suite, attempt=attempt, state='queued', phase='Approved; waiting for capacity',
                tests=None, cache=None, cleanup='unknown',
                updated=datetime.now(timezone.utc).isoformat(timespec='seconds'), lastLog=0)


def initialize(suites, sha, run, attempt, request=api, created=None, parallel=2, release=''):
    if (type(parallel) is not int or not 1 <= parallel <= 128 or
            not re.fullmatch(SHA, sha) or type(run) is not int or run < 1 or
            type(attempt) is not int or attempt < 1 or not suites or
            len(suites) != len(set(suites)) or any(suite not in SUITES for suite in suites)):
        raise ValueError('Invalid live check plan')
    if release and not re.fullmatch(RELEASE, release):
        raise ValueError('Invalid release version')
    base = dict(head_sha=sha, details_url=f'https://github.com/{REPO}/actions/runs/{run}/attempts/{attempt}')
    checks = dict.fromkeys(['overview', *suites])
    checks.update(_nodes={}, _parallel=parallel)
    if release:
        checks['_release'] = release
    approved = dict(title='AWS tests approved', summary='\n'.join([
        f'**Live AWS execution** · tested {source_text(sha, release)} · attempt {attempt}', '',
        '| Suite | Result | Current phase |', '| --- | --- | --- |',
        *(f'| {name} | ⏳ Queued | Approved; waiting for capacity |' for name in suites),
        '', 'This view updates while AWS runs. The workflow graph links to streamed logs.',
    ]) + MARKER + json.dumps(dict(attempt=attempt)) + '-->')
    for suite in ['overview', *suites]:
        output = approved if suite == 'overview' else fields(initial(suite, attempt))
        result = request('POST', 'check-runs', dict(
            base, name='AWS live overview' if suite == 'overview' else f'Live AWS / {suite}',
            external_id=identity(run, attempt, suite), status='in_progress' if suite == 'overview' else 'queued',
            output=output,
        ))
        if type(result.get('id')) is not int or result['id'] < 1:
            raise ValueError('GitHub returned an invalid check ID')
        checks[suite] = result['id']
        if result.get('node_id'):
            checks['_nodes'][suite] = result['node_id']
        if created is not None:
            created(checks)
    return checks


class Reporter:
    def __init__(self, checks, sha, run, attempt, suite, request=api, clock=time.monotonic):
        self.release = checks.get('_release', '')
        if not isinstance(self.release, str) or (self.release and not re.fullmatch(RELEASE, self.release)):
            raise ValueError('Invalid release version')
        self.nodes = dict(checks.get('_nodes', {}))
        self.parallel = checks.get('_parallel', 2)
        if type(self.parallel) is not int or not 1 <= self.parallel <= 128:
            raise ValueError('Invalid live reporter capacity')
        checks = {key: value for key, value in checks.items() if key not in {'_nodes', '_parallel', '_release'}}
        if checks and (set(checks) - {'overview'} - set(SUITES) or
                       type(checks.get('overview')) is not int or checks['overview'] < 1 or
                       any(value is not None and (type(value) is not int or value < 1)
                           for value in checks.values()) or
                       len({value for value in checks.values() if value is not None}) !=
                       sum(value is not None for value in checks.values()) or
                       type(run) is not int or run < 1 or type(attempt) is not int or attempt < 1 or
                       not re.fullmatch(SHA, sha)):
            raise ValueError('Invalid live check identifiers')
        self.checks, self.sha, self.run, self.attempt, self.suite = checks, sha, run, attempt, suite
        self.request, self.clock, self.next_update = request, clock, 0
        self.record = initial(suite, attempt)

    @classmethod
    def from_env(cls):
        return cls(json.loads(os.environ.get('LIVE_CHECKS') or '{}'), os.environ.get('SOURCE_SHA', ''),
                   int(os.environ.get('GITHUB_RUN_ID', '0')), int(os.environ.get('GITHUB_RUN_ATTEMPT', '0')),
                   os.environ.get('SUITE', ''))

    def consume(self, events):
        for event in events:
            timestamp = event.get('timestamp')
            if type(timestamp) is int and 0 <= timestamp < 2**53:
                self.record['lastLog'] = max(self.record['lastLog'], timestamp)
            for line in event.get('message', '').splitlines():
                if line.startswith('Starting ') and line[9:] in PHASES:
                    self.record['phase'] = line[9:]

    def update(self, phase=None, *, state='running', force=False):
        if not self.checks or not self.checks.get(self.suite):
            return
        now = self.clock()
        if not force and now < self.next_update:
            return
        waiting = state == 'queued' or (phase is not None and 'capacity' in phase.lower())
        self.next_update = now + (300 if waiting else max(60, 20 * self.parallel))
        if phase is not None:
            if not re.fullmatch(r'[A-Za-z0-9 _;.-]{1,100}', phase):
                raise ValueError('Invalid public phase')
            self.record['phase'] = phase
        self.record.update(state=state, updated=datetime.now(timezone.utc).isoformat(timespec='seconds'))
        directory = Path(os.environ.get('RUNNER_TEMP', '/tmp')) / 'aws-test-results'
        try:
            for name, key in [('summary.json', 'tests'), ('dependency-cache-stats.json', 'cache')]:
                file = directory / name
                if file.is_file() and file.stat().st_size <= 8192:
                    self.record[key] = json.loads(file.read_text())
            if state == 'success' and (not self.record['tests'] or
                                       not counts(self.record['tests'])['passed'] or
                                       self.record['cleanup'] != 'success'):
                self.record['state'] = 'unknown'
            terminal = state in {'success', 'failure', 'cancelled'}
            body = dict(status='completed' if terminal else 'in_progress', output=fields(self.record))
            if terminal:
                body['conclusion'] = 'failure' if self.record['state'] == 'unknown' else state
            self.request('PATCH', f'check-runs/{self.checks[self.suite]}', body)
            if not waiting or force:
                self.board()
        except (OSError, ValueError, TypeError, subprocess.SubprocessError, KeyError):
            # A reporting outage must not stop a worker or bypass its test/cleanup checks.
            print('::warning::Live report update unavailable; worker logs and final reports remain authoritative.',
                  flush=True)

    def board(self):
        expected = {value: suite for suite, value in self.checks.items() if suite != 'overview' and value is not None}
        records = {}
        # One bounded GraphQL query reads only this run's known checks, regardless of commit history.
        for identifier, suite in expected.items():
            if suite not in self.nodes:
                self.nodes[suite] = self.request('GET', f'check-runs/{identifier}')['node_id']
        response = self.request('POST', 'graphql', dict(
            query='query($ids:[ID!]!){nodes(ids:$ids){... on CheckRun{databaseId externalId summary '
                  'checkSuite{commit{oid}app{slug}}}}}',
            variables=dict(ids=[self.nodes[suite] for suite in expected.values()])))
        for check in response['data']['nodes']:
            if not isinstance(check, dict):
                raise ValueError('Missing live check')
            suite = expected.get(check.get('databaseId'))
            if not suite:
                raise ValueError('Unexpected live check ID')
            owner = re.fullmatch(rf'aws-live/{self.run}/([1-9][0-9]*)/{re.escape(suite)}',
                                 check.get('externalId', ''))
            source = check.get('checkSuite') or {}
            if ((source.get('commit') or {}).get('oid') != self.sha or not owner or
                    int(owner[1]) > self.attempt or (source.get('app') or {}).get('slug') != 'github-actions'):
                raise ValueError('Unexpected live check provenance')
            text = check.get('summary') or ''
            if len(text) > 16384 or MARKER not in text or not text.endswith('-->'):
                raise ValueError('Invalid live check state')
            record = validate_record(json.loads(text.rsplit(MARKER, 1)[1][:-3]))
            if record['suite'] != suite or record['attempt'] > self.attempt:
                raise ValueError('Invalid live suite state')
            records[suite] = record
        records[self.suite] = self.record
        lines = [f'**Live AWS execution** · tested {source_text(self.sha, self.release)}'
                 ' · updates about once a minute', '',
                 '| Suite | Attempt | Result | Current phase | Tests | Cleanup |',
                 '| --- | --- | --- | --- | --- | --- |']
        base = f'https://github.com/{REPO}/actions/runs/{self.run}/attempts/{self.attempt}'
        for suite, identifier in self.checks.items():
            if suite == 'overview':
                continue
            record = records.get(suite, dict(initial(suite), state='unknown', phase='Live state unavailable'))
            lines.append(f'| [{suite}]({base}) | {record["attempt"]} | {LABELS.get(record["state"], "⏳ Queued")} | '
                         f'{record["phase"]} | {test_text(record)} | {LABELS[record["cleanup"]]} |')
        measured = [record for record in records.values() if record.get('cache') is not None]
        if measured:
            lines.extend(['', '**Reported dependency transfers**', '',
                          '| Suite | Restored objects | Restored MiB | Origin requests | Cache misses |',
                          '| --- | ---: | ---: | ---: | ---: |'])
            for record in measured:
                cache = cache_counts(record['cache'])
                lines.append(f'| {record["suite"]} | {cache["restored"]} | {cache["bytes"] / 1024**2:.1f} | '
                             f'{cache["originRequests"]} | {cache["misses"]} |')
        lines.extend(['', f'Updated {self.record["updated"]}. Missing test or cleanup evidence is never a pass.',
                      'The workflow graph and streamed logs show detailed activity. '
                      'The final report reconciles every suite.'])
        # Keep the aggregate in progress until the final evidence verifier completes.
        self.request('PATCH', f'check-runs/{self.checks["overview"]}',
                     dict(status='in_progress', output=dict(
                         title='AWS tests: live progress',
                         summary='\n'.join(lines) + MARKER + json.dumps(dict(attempt=self.attempt)) + '-->')))


def finalize(checks, rows, run, attempt, sha, controller, request=api):
    if not checks:
        return
    Reporter(checks, sha, run, attempt, '', request)
    release = checks.get('_release', '')
    for row in rows:
        identifier = checks.get(row['suite'])
        if identifier:
            conclusion = ('success' if row['state'] == 'success' else
                          'cancelled' if row['state'] == 'cancelled' else 'failure')
            record = dict(initial(row['suite'], attempt), state=row['state'],
                          phase='Final evidence verified', tests=row['tests'],
                          cache=row['cache'], cleanup=row['cleanup'])
            marker = MARKER + json.dumps(validate_record(record)) + '-->'
            request('PATCH', f'check-runs/{identifier}', dict(
                status='completed', conclusion=conclusion,
                output=dict(title=f'{row["suite"]}: {LABELS[row["state"]]}',
                            summary=markdown([row], run, attempt, sha, controller, release) + marker),
            ))
    conclusion = 'success' if all(row['state'] == 'success' for row in rows) else 'failure'
    request('PATCH', f'check-runs/{checks["overview"]}', dict(
        status='completed', conclusion=conclusion,
        output=dict(title='AWS tests: verified final results',
                    summary=markdown(rows, run, attempt, sha, controller, release)),
    ))


def cancel_run(run, read_plan, request=api):
    if (run.get('path') != '.github/workflows/aws-integration.yml' or
            run.get('status') != 'completed' or run.get('conclusion') != 'cancelled' or
            run.get('head_branch') != 'main' or
            run.get('head_repository', {}).get('full_name') != REPO or
            type(run.get('id')) is not int or run['id'] < 1 or
            type(run.get('run_attempt')) is not int or run['run_attempt'] < 1):
        raise ValueError('Unexpected cancelled AWS workflow')
    plan = read_plan(run['id'], run['run_attempt'])
    if plan is None and run['run_attempt'] > 1:
        candidates = []
        for page in range(1, 11):
            artifacts = request('GET', f'actions/runs/{run["id"]}/artifacts?per_page=100&page={page}')['artifacts']
            for artifact in artifacts:
                owner = re.fullmatch(rf'aws-approved-plan-{run["id"]}-([1-9][0-9]*)', artifact['name'])
                if owner and not artifact.get('expired') and int(owner[1]) <= run['run_attempt']:
                    candidates.append(int(owner[1]))
            if len(artifacts) < 100:
                break
        else:
            raise ValueError('Approved plan inventory exceeded its page bound')
        if candidates:
            plan = read_plan(run['id'], max(candidates))
    sha = plan['sha'] if plan else run.get('head_sha', '')
    if not re.fullmatch(SHA, sha):
        raise ValueError('Invalid cancelled run revision')
    current = request('GET', f'actions/runs/{run["id"]}')
    if current.get('run_attempt') != run['run_attempt'] or current.get('conclusion') != 'cancelled':
        return  # A delayed completion event must not cancel a newer rerun.
    for page in range(1, 11):
        checks = request('GET', f'commits/{sha}/check-runs?filter=all&per_page=100&page={page}')['check_runs']
        for check in checks:
            owner = re.fullmatch(rf'aws-live/{run["id"]}/([1-9][0-9]*)/([a-z][a-z0-9-]*)',
                                 check.get('external_id') or '')
            if (not owner or int(owner[1]) > run['run_attempt'] or
                    owner[2] not in {*SUITES, 'overview'} or check.get('head_sha') != sha or
                    check.get('app', {}).get('slug') != 'github-actions' or
                    check.get('status') not in {'queued', 'in_progress'}):
                continue
            if type(check.get('id')) is not int or check['id'] < 1:
                raise ValueError('Invalid cancelled live check ID')
            text = check.get('output', {}).get('summary', '')
            if len(text) > 16384 or MARKER not in text or not text.endswith('-->'):
                continue
            metadata = json.loads(text.rsplit(MARKER, 1)[1][:-3])
            active_attempt = metadata.get('attempt')
            if type(active_attempt) is not int or not 0 < active_attempt <= run['run_attempt']:
                continue
            if owner[2] != 'overview':
                metadata = validate_record(metadata)
                metadata.update(state='cancelled', phase='Workflow cancelled',
                                updated=datetime.now(timezone.utc).isoformat(timespec='seconds'))
            request('PATCH', f'check-runs/{check["id"]}', dict(
                status='completed', conclusion='cancelled',
                output=dict(title='AWS workflow cancelled',
                            summary='The workflow was cancelled. Cleanup is not confirmed by this check; '
                            'the independent AWS recovery worker remains responsible for teardown.' +
                            MARKER + json.dumps(metadata) + '-->'),
            ))
        if len(checks) < 100:
            return
    raise ValueError('Cancelled check inventory exceeded its page bound')


def main():
    if os.environ['GITHUB_REPOSITORY'] != REPO or os.environ['GITHUB_REF'] != 'refs/heads/main':
        raise ValueError('Live checks require the trusted fork main workflow')
    if os.environ.get('LIVE_CANCEL') == 'true':
        from status import read_artifact
        event = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text())
        if event.get('action') != 'completed':
            raise ValueError('Expected a completed workflow event')
        cancel_run(event['workflow_run'], read_artifact)
        return
    suites = [entry['suite'] for entry in json.loads(os.environ['MATRIX'])]

    def created(checks):
        # Preserve partial IDs even if GitHub is unavailable midway through initialization.
        with Path(os.environ['GITHUB_OUTPUT']).open('a') as output:
            print('checks=' + json.dumps(checks, separators=(',', ':')), file=output)
        if (sum(value is not None for key, value in checks.items() if not key.startswith('_')) == 1 and
                os.environ.get('GITHUB_STEP_SUMMARY')):
            with Path(os.environ['GITHUB_STEP_SUMMARY']).open('a') as summary:
                print(f'\n## Live AWS progress\n\n'
                      f'[Open the live overview](https://github.com/{REPO}/runs/{checks["overview"]})\n\n'
                      'The selected suites are visible immediately. Existing worker watchers update their '
                      'phases and evidence about once a minute; the final report verifies every outcome.\n',
                      file=summary)

    initialize(suites, os.environ['SHA'], int(os.environ['GITHUB_RUN_ID']),
               int(os.environ['GITHUB_RUN_ATTEMPT']), created=created,
               parallel=int(os.environ.get('PARALLEL', '2')), release=os.environ.get('RELEASE', ''))


if __name__ == '__main__':
    main()
