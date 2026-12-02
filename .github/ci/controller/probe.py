"""Exercise the production reporter's retry lifecycle with the actual workflow token."""
import os
from urllib.parse import parse_qsl, urlencode, urlsplit

from capacity import REPO
from live import Reporter, api, create_check, initialize


def main():
    if os.environ['GITHUB_REPOSITORY'] != REPO or os.environ['GITHUB_REF'] != 'refs/heads/main':
        raise ValueError('Reporting probe requires trusted main')
    created = []

    def request(method, endpoint, body=None):
        parts = urlsplit(endpoint)
        if parts.query:
            query = [(key, 'API probe / ' + value if key == 'check_name' else value)
                     for key, value in parse_qsl(parts.query)]
            endpoint = parts.path + '?' + urlencode(query)
        if body:
            body = dict(body)
            if 'name' in body:
                body['name'] = 'API probe / ' + body['name']
            if 'output' in body:
                body['output'] = dict(body['output'], summary=(
                    '**Reporting protocol probe; no AWS tests were run.**\n\n' + body['output']['summary']))
        response = api(method, endpoint, body)
        if method == 'POST':
            created.append(response['id'])
        return response

    # Exercise the PR case: checks live on a different commit than this workflow.
    sha = api('GET', f'commits/{os.environ["GITHUB_SHA"]}')['parents'][0]['sha']
    run, attempt = int(os.environ['GITHUB_RUN_ID']), int(os.environ['GITHUB_RUN_ATTEMPT'])
    conclusion = 'failure'
    try:
        checks = initialize(['cfn-create'], sha, run, attempt, request)
        old = [checks['overview'], checks['cfn-create']]
        for identifier in old:
            request('PATCH', f'check-runs/{identifier}', dict(status='completed', conclusion='neutral'))
        # Another run on the same candidate must not hide or replace this run.
        initialize(['cfn-create'], sha, run + 1, attempt, request)
        reporter = Reporter(checks, sha, run, attempt + 1, 'cfn-create', request)
        reporter.update('Launching worker', force=True)
        latest = reporter.refresh()
        if len(created) != 6 or any(
                latest[suite]['status'] != 'in_progress' or
                'Launching worker' not in latest[suite]['output']['summary']
                for suite in ['overview', 'cfn-create']):
            raise ValueError('Retry did not create fresh running checks')
        for identifier in old:
            previous = request('GET', f'check-runs/{identifier}')
            if previous['status'] != 'completed' or previous['conclusion'] != 'neutral':
                raise ValueError('Retry changed an earlier completed check')
        watcher = Reporter(checks, sha, run, attempt + 1, 'cfn-create', request)
        watcher.update('CodeBuild BUILD', force=True)
        latest = watcher.refresh()
        if (len(created) != 6 or watcher.checks != reporter.checks or
                any('CodeBuild BUILD' not in latest[suite]['output']['summary']
                    for suite in ['overview', 'cfn-create'])):
            raise ValueError('Watcher did not reuse the retry checks')
        previous_overview = watcher.checks['overview']
        duplicate = create_check('overview', ['cfn-create'], sha, run, attempt + 1, '', request)
        watcher.update('CodeBuild BUILD', force=True)
        previous = request('GET', f'check-runs/{previous_overview}')
        if (watcher.checks['overview'] != duplicate['id'] or
                previous['status'] != 'completed' or previous['conclusion'] != 'neutral'):
            raise ValueError('Duplicate overview was not reconciled')
        print('Verified fresh retries, prior results, start/watch handoff, and duplicate reconciliation.')
        conclusion = 'neutral'
    finally:
        for identifier in created:
            request('PATCH', f'check-runs/{identifier}', dict(status='completed', conclusion=conclusion))


if __name__ == '__main__':
    main()
