"""Exercise GitHub's real check lifecycle without AWS or candidate code."""
import os

from capacity import REPO
from live import api


def main():
    if os.environ['GITHUB_REPOSITORY'] != REPO or os.environ['GITHUB_REF'] != 'refs/heads/main':
        raise ValueError('Reporting probe requires trusted main')
    check = api('POST', 'check-runs', dict(
        name='AWS reporting API probe', head_sha=os.environ['GITHUB_SHA'], status='in_progress',
        details_url=f'https://github.com/{REPO}/actions/runs/{os.environ["GITHUB_RUN_ID"]}',
        output=dict(title='Checking reporting APIs', summary='Reporting protocol only; no AWS tests were run.'),
    ))
    identifier = check['id']
    try:
        api('PATCH', f'check-runs/{identifier}', dict(status='completed', conclusion='neutral'))
        repository = api('POST', 'graphql', dict(
            query='query{repository(owner:"AndreKurait",name:"opensearch-migrations"){id}}',
        ))['data']['repository']['id']
        reset = api('POST', 'graphql', dict(
            query='mutation($input:UpdateCheckRunInput!){updateCheckRun(input:$input){checkRun{status conclusion}}}',
            variables=dict(input=dict(repositoryId=repository, checkRunId=check['node_id'],
                                      status='IN_PROGRESS', conclusion=None, completedAt=None)),
        ))
        reopened = reset.get('data', {}).get('updateCheckRun', {}).get('checkRun')
        print(f'GraphQL reset result: {reset}')
        if not reopened or reopened['status'] != 'IN_PROGRESS' or reopened['conclusion'] is not None:
            raise ValueError('GitHub did not reopen the completed check')
        response = api('POST', 'graphql', dict(
            query='query($ids:[ID!]!){nodes(ids:$ids){... on CheckRun{databaseId summary}}}',
            variables=dict(ids=[check['node_id']]),
        ))
        node = response['data']['nodes'][0]
        if node['databaseId'] != identifier or node['summary'] != check['output']['summary']:
            raise ValueError('GraphQL did not preserve check identity and summary')
    except Exception:
        api('PATCH', f'check-runs/{identifier}', dict(status='completed', conclusion='failure'))
        raise
    api('PATCH', f'check-runs/{identifier}', dict(
        status='completed', conclusion='success', output=dict(
            title='Check lifecycle and GraphQL verified',
            summary='Completed checks reopen for reruns; GraphQL reads their identity and summary. '
                    'Reporting protocol only; no AWS tests were run.',
        ),
    ))


if __name__ == '__main__':
    main()
