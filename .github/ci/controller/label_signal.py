"""Authenticate a metadata-only PR signal without executing candidate code."""
import base64
from hashlib import sha256
import io
import json
from pathlib import Path
import re
import subprocess
from zipfile import ZipFile

SIGNAL = '.github/workflows/aws-pr-label.yml'
JOB = '.github/workflows/aws-pr-label-signal.yml'
REQUEST = 'label-request.json'
AUTOMATIC = 'automatic-smoke'
SHA = r'[0-9a-f]{40}'
MAX_ARCHIVE = 16384
MAX_REQUEST = 2048
ROOT = Path(__file__).resolve().parents[3]


def positive(value):
    return type(value) is int and value > 0


def download(repository, artifact):
    return subprocess.check_output(
        ['gh', 'api', f'repos/{repository}/actions/artifacts/{artifact}/zip', '--allow-escape-sequences'],
        timeout=30,
    )


def workflow_bytes(repository, ref, path, authenticate):
    result = authenticate(f'repos/{repository}/contents/{path}?ref={ref}')
    if (result.get('type') != 'file' or result.get('encoding') != 'base64' or
            type(result.get('size')) is not int or not 0 < result['size'] <= 65536):
        raise ValueError('Invalid signal workflow source')
    body = base64.b64decode(result['content'].replace('\n', ''), validate=True)
    if len(body) != result['size']:
        raise ValueError('Invalid signal workflow size')
    return body


def read_request(event, repository, groups, authenticate):
    """Bind a small request to GitHub's run metadata and reviewed workflow bytes.

    pull_request workflows execute a merge snapshot. A local reusable signal job
    gives us its resolved merge SHA in the REST run's referenced_workflows. Check
    both workflow files at that SHA AND the PR head; checking only the PR head
    would not authenticate the workflow GitHub actually executed.
    """
    source = event['workflow_run']
    if event.get('action') != 'completed' or not positive(source.get('id')):
        raise ValueError('Expected a completed PR label signal')
    run_id = source['id']
    run = authenticate(f'repos/{repository}/actions/runs/{run_id}')
    workflow = authenticate(f'repos/{repository}/actions/workflows/{SIGNAL.rsplit("/", 1)[-1]}')
    if (run.get('id') != run_id or run.get('event') != 'pull_request' or
            run.get('status') != 'completed' or run.get('conclusion') != 'success' or
            run.get('path') != SIGNAL or not positive(workflow.get('id')) or
            run.get('workflow_id') != workflow['id'] or
            workflow.get('path') != SIGNAL or workflow.get('state') != 'active' or
            run.get('repository', {}).get('full_name') != repository or
            not positive(run.get('run_attempt')) or run['run_attempt'] != source.get('run_attempt')):
        raise ValueError('Unexpected PR label signal workflow')
    actor = run.get('actor', {}).get('login')
    if not isinstance(actor, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9-]{0,38}', actor):
        raise ValueError('Invalid label signal actor')
    permission = authenticate(f'repos/{repository}/collaborators/{actor}/permission')['permission']
    if permission not in ('write', 'maintain', 'admin'):
        raise PermissionError('Requesting AWS tests requires current repository write permission')

    name = f'aws-pr-label-{run_id}-{run["run_attempt"]}'
    listing = authenticate(f'repos/{repository}/actions/runs/{run_id}/artifacts?name={name}&per_page=2')
    if listing.get('total_count') != 1 or len(listing.get('artifacts', [])) != 1:
        raise ValueError('Expected one PR label request')
    asset = listing['artifacts'][0]
    if (asset.get('name') != name or asset.get('expired') is not False or not positive(asset.get('id')) or
            asset.get('workflow_run', {}).get('id') != run_id or
            type(asset.get('size_in_bytes')) is not int or not 0 < asset['size_in_bytes'] <= MAX_ARCHIVE):
        raise ValueError('Invalid label request artifact')
    body = download(repository, asset['id'])
    if len(body) > MAX_ARCHIVE:
        raise ValueError('Label request archive exceeds limit')
    with ZipFile(io.BytesIO(body)) as archive:
        if archive.namelist() != [REQUEST] or not 0 < archive.getinfo(REQUEST).file_size <= MAX_REQUEST:
            raise ValueError('Expected one bounded label-request.json')
        request = json.loads(archive.read(REQUEST))
    if (not isinstance(request, dict) or set(request) != {'pr', 'sha', 'label'} or
            not positive(request['pr']) or not isinstance(request['sha'], str) or
            not re.fullmatch(SHA, request['sha']) or request['sha'] != run.get('head_sha') or
            not isinstance(request['label'], str) or
            (request['label'] != AUTOMATIC and
             (request['label'] not in groups or request['label'] == 'all'))):
        raise ValueError('Invalid PR label request')
    pr = authenticate(f'repos/{repository}/pulls/{request["pr"]}')
    head_repo = pr.get('head', {}).get('repo', {}).get('full_name')
    automatic = request['label'] == AUTOMATIC
    if (pr.get('state') != 'open' or pr.get('base', {}).get('ref') != 'main' or
            pr.get('base', {}).get('repo', {}).get('full_name') != repository or
            pr.get('head', {}).get('sha') != request['sha'] or
            head_repo != run.get('head_repository', {}).get('full_name') or
            (automatic and (head_repo != repository or pr.get('draft') is not False)) or
            (not automatic and request['label'] not in {label['name'] for label in pr.get('labels', [])})):
        raise ValueError('The label no longer approves the current open PR head')

    references = run.get('referenced_workflows', [])
    if len(references) != 1:
        raise ValueError('Expected the local reusable label signal job')
    reference = references[0]
    merge_sha = reference.get('sha', '')
    if (not re.fullmatch(SHA, merge_sha) or reference.get('ref') != f'refs/pull/{request["pr"]}/merge' or
            reference.get('path') != f'{repository}/{JOB}@{merge_sha}'):
        raise ValueError('Invalid label signal merge provenance')
    commit = authenticate(f'repos/{repository}/git/commits/{merge_sha}')
    if (commit.get('sha') != merge_sha or len(commit.get('parents', [])) != 2 or
            commit['parents'][1].get('sha') != request['sha']):
        raise ValueError('The signal merge does not contain the approved PR head')
    for path in (SIGNAL, JOB):
        expected = sha256((ROOT / path).read_bytes()).digest()
        for repo, ref in ((repository, merge_sha), (head_repo, request['sha'])):
            actual = workflow_bytes(repo, ref, path, authenticate)
            if sha256(actual).digest() != expected:
                raise ValueError('PR signal workflows differ from reviewed main; use /aws-test FULL_HEAD_SHA')
    return {**request, 'actor': actor, **({'automatic': True} if automatic else {})}
