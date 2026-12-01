"""Launch one sandbox worker and relay its logs to GitHub, across hosted runner time limits."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import time
import zipfile

from capacity import PROJECT, admit, client, config
from parameters import ALIASES, parameters
from suites import worker_timeout_minutes
from plan import RELEASE, SHA, select
from report import public_text, render
from live import Reporter

LOG_GROUP = f'/aws/codebuild/{PROJECT}'
UUID = r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}'
BUILD_ID = rf'{PROJECT}:{UUID}'
TERMINAL = {'SUCCEEDED', 'FAILED', 'FAULT', 'STOPPED', 'TIMED_OUT'}


def aws(*args):
    result = subprocess.run(['aws', *args, '--output', 'json', '--no-cli-pager'], capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(public_text(f'AWS {args[0]} {args[1]}: {result.stderr.strip()}'))
    return json.loads(result.stdout) if result.stdout.strip() else {}


def output(**items):
    with open(os.environ['GITHUB_OUTPUT'], 'a') as file:
        for key, value in items.items():
            if '\n' in str(value) or '\r' in str(value):
                raise ValueError(f'Unexpected multiline output: {key}')
            print(f'{key}={value}', file=file)


def summary(line):
    with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as file:
        print(line, file=file)


def start(suite, sha, ref, release, options):
    if select(suite) != (suite,) or not re.fullmatch(SHA, sha):
        raise ValueError('A single suite and a full SHA are required')
    if not re.fullmatch(r'refs/(heads/main|pull/[1-9][0-9]*/head)', ref):
        raise ValueError('Unsupported git ref')
    if release and not re.fullmatch(RELEASE, release):
        raise ValueError('Invalid release version')
    run_id = os.environ['GITHUB_RUN_ID']
    attempt = os.environ['GITHUB_RUN_ATTEMPT']
    run_key = f"{os.environ['GITHUB_REPOSITORY']}/{run_id}/{attempt}/{suite}"
    digest = hashlib.sha256(run_key.encode()).hexdigest()
    # The regional suffix is part of a generated IAM role with a 64-character limit.
    stage_length = 10 if os.environ.get('AWS_REGION') == 'ca-central-1' else 12
    stage = 'ci-' + digest[:stage_length]
    values = {'CI_SUITE': suite, 'CI_GIT_SHA': sha, 'CI_GIT_REF': ref, 'CI_STAGE': stage,
              'CI_GH_RUN_ID': run_id, 'CI_GH_RUN_ATTEMPT': attempt, 'CI_SEPARATE_CLEANUP': 'true'}
    values.update(parameters((suite,), options))
    if release:
        values['CI_RELEASE_VERSION'] = release
    variables = [dict(name=name, value=value, type='PLAINTEXT') for name, value in values.items()]
    role = []
    if ref == 'refs/heads/main' and values.get('CI_DEPENDENCY_MODE') != 'replay':
        cfg = config()
        account, region = cfg['account'], cfg['region']
        role = ['--service-role-override', f'arn:aws:iam::{account}:role/MigrationsGitHubMainWorker-{region}']
    requested_timeout = worker_timeout_minutes(ALIASES.get(suite, suite))
    build = aws('codebuild', 'start-build', '--project-name', PROJECT, '--idempotency-token', digest, *role,
                '--timeout-in-minutes-override', str(requested_timeout),
                '--environment-variables-override', json.dumps(variables))['build']
    if not re.fullmatch(BUILD_ID, build['id']):
        raise ValueError('CodeBuild returned an unexpected build ID')
    output(build_id=build['id'])
    effective_timeout = build.get('timeoutInMinutes')
    if isinstance(effective_timeout, int) and effective_timeout < requested_timeout:
        warning = (f'CodeBuild granted {effective_timeout} minutes for {suite}. '
                   f'The workflow requested {requested_timeout} minutes.')
        print(f'::warning::{warning}', flush=True)
        summary(warning)

    summary(f"**{suite}** · `{sha}` · `{stage}` · CodeBuild `{build['id']}`")
    print(f"Started {build['id']} for {sha} ({stage})", flush=True)


def stream(logs, cursor, max_pages=50, live=None):
    if not logs.get('streamName'):
        return cursor
    if logs['groupName'] != LOG_GROUP:
        raise ValueError('Unexpected log group')
    for _ in range(max_pages):
        args = ['logs', 'get-log-events', '--log-group-name', LOG_GROUP, '--log-stream-name', logs['streamName'],
                '--start-from-head', '--no-paginate']
        if cursor:
            args.extend(['--next-token', cursor])
        try:
            page = aws(*args)
        except RuntimeError as error:
            if 'ResourceNotFoundException' in str(error):
                return cursor  # The build can register the stream before CloudWatch creates it.
            raise
        if live is not None:
            live.consume(page['events'])
        # Remote output is data. Disable runner commands even for multiline messages with command-like text.
        marker = secrets.token_hex(32)
        if page['events']:
            print('::stop-commands::' + marker, flush=True)
            try:
                for entry in page['events']:
                    text = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]|[\x00-\x08\x0b-\x1f\x7f]', '', entry['message'])
                    print(public_text(text), end='' if text.endswith('\n') else '\n', flush=True)
            finally:
                print(f'::{marker}::', flush=True)
        end = page['nextForwardToken']
        if end == cursor:
            break
        cursor = end
    return cursor


def collect(build, *, cleanup=False):
    location = build.get('artifacts', {}).get('location')
    if not location:
        return False
    outputs = aws('cloudformation', 'describe-stacks', '--stack-name', 'migrations-github-ci')['Stacks'][0]['Outputs']
    bucket = next(x['OutputValue'] for x in outputs if x['OutputKey'] == 'ArtifactBucketName')
    uuid = build['id'].split(':')[1]
    key = f'builds/{uuid}/results.zip'
    if location != f'arn:aws:s3:::{bucket}/{key}':
        raise ValueError('Unexpected CodeBuild artifact location')
    head = aws('s3api', 'head-object', '--bucket', bucket, '--key', key)
    if not 0 < head['ContentLength'] <= 64 * 1024**2:
        raise ValueError('Worker artifact is empty or exceeds the 64 MiB report limit')
    temp = Path(os.environ['RUNNER_TEMP'])
    private = temp / 'worker-results.private.zip'
    try:
        aws('s3api', 'get-object', '--bucket', bucket, '--key', key, str(private))
        with zipfile.ZipFile(private) as archive:
            if not cleanup and 'dependency-requests.json' in archive.namelist():
                output(receipt='true')
        directory = temp / 'aws-test-results'
        if cleanup:
            directory.mkdir(exist_ok=True)
            directory = directory / 'cleanup'
        worker_env = build.get('environment', {}).get('environmentVariables', [])
        replay = any(v['name'] == 'CI_DEPENDENCY_MODE' and v['value'] == 'replay' for v in worker_env)
        report, counts = render(private, output_dir=directory,
                                require_cache_replay=replay and build['buildStatus'] == 'SUCCEEDED')
    finally:
        private.unlink(missing_ok=True)
    summary(report)
    if build['buildStatus'] == 'SUCCEEDED' and (counts['failed'] or counts['error'] or not counts['passed']):
        raise ValueError('Successful worker returned failing or empty test evidence')
    return True


def wait_for_cleanup(build_id, deadline, live=None):
    # Recovery invokes the operator-owned cleanup archive even if the test worker
    # timed out, never started its first command, or ran a historical candidate.
    cursors = {}
    while True:
        token = []
        attempts = []
        while True:
            page = aws('codebuild', 'list-builds-for-project', '--project-name', PROJECT, '--no-paginate', *token)
            ids = page.get('ids', [])
            if ids:
                rows = aws('codebuild', 'batch-get-builds', '--ids', *ids)['builds']
                for row in rows:
                    env = {v['name']: v['value'] for v in row['environment']['environmentVariables']}
                    if env.get('CI_RECOVER_BUILD') == build_id and env.get('CI_MODE') == 'cleanup':
                        attempts.append(row)
            if build_id in ids or not page.get('nextToken'):
                break
            token = ['--next-token', page['nextToken']]
        for attempt in reversed(attempts):
            key = attempt['id']
            cursors[key] = stream(attempt.get('logs', {}), cursors.get(key, ''), live=live)
            if attempt['buildStatus'] == 'SUCCEEDED':
                summary(f'Cleanup `{key}` succeeded.')
                if not collect(attempt, cleanup=True):
                    raise RuntimeError(f'Successful cleanup {key} has no report archive')
                return 'SUCCEEDED'
        if live is not None:
            live.update('Independent cleanup')
        if len(attempts) >= 3 and all(a['buildStatus'] in TERMINAL for a in attempts):
            return 'FAILED'
        if time.monotonic() >= deadline:
            return 'IN_PROGRESS'
        time.sleep(20)


def watch(build_id, cursor, minutes):
    if not re.fullmatch(BUILD_ID, build_id):
        raise ValueError('Unexpected build ID')
    live = Reporter.from_env()
    stop_at = time.monotonic() + minutes * 60
    previous = ''
    while True:
        rows = aws('codebuild', 'batch-get-builds', '--ids', build_id)['builds']
        if len(rows) != 1 or rows[0]['id'] != build_id or rows[0]['projectName'] != PROJECT:
            raise ValueError('Could not locate the requested build')
        build = rows[0]
        phase = build['currentPhase']
        changed_phase = phase != previous
        if changed_phase:
            print(f'CodeBuild phase: {phase}', flush=True)
            previous = phase
        state = build['buildStatus']
        cursor = stream(build.get('logs', {}), cursor, max_pages=10000 if state in TERMINAL else 50, live=live)
        live.update(f'CodeBuild {phase}' if changed_phase else None)
        if state in TERMINAL:
            env = {v['name']: v['value'] for v in build.get('environment', {}).get('environmentVariables', [])}
            artifact_error = None
            try:
                artifact = collect(build)
            except Exception as error:
                artifact, artifact_error = False, error
            cleanup_state = None
            if env.get('CI_SEPARATE_CLEANUP') == 'true':
                live.update('Independent cleanup', force=True)
                cleanup_state = wait_for_cleanup(build_id, stop_at, live)
                live.record['cleanup'] = ('success' if cleanup_state == 'SUCCEEDED' else
                                          'unknown' if cleanup_state == 'IN_PROGRESS' else 'failure')
                if cleanup_state == 'IN_PROGRESS':
                    output(state='IN_PROGRESS', cursor=cursor or '', artifact='false')
                    return
                if cleanup_state != 'SUCCEEDED':
                    state = 'FAILED'
            worker_state = build['buildStatus']
            summary(f"CodeBuild test worker `{build_id}` finished **{worker_state}**.")
            phases = []
            if worker_state != 'SUCCEEDED':
                for section in build.get('phases', []):
                    phase = {key: section.get(key) for key in ('phaseType', 'phaseStatus', 'durationInSeconds')}
                    codes = [context['statusCode'] for context in section.get('contexts', [])
                             if re.fullmatch(r'[A-Z][A-Z0-9_]{0,79}', context.get('statusCode') or '')]
                    if codes:
                        phase['statusCodes'] = codes
                        formatted = ", ".join(f"`{code}`" for code in codes)
                        summary(f"CodeBuild `{phase['phaseType']}` reported {formatted}.")
                    phases.append(phase)
            if artifact_error is not None:
                if worker_state == 'SUCCEEDED':
                    raise artifact_error
                print(f'Failed build report unavailable: {artifact_error}', file=sys.stderr)
            if state != 'SUCCEEDED' and not artifact:
                # CodeBuild omits the worker archive on a hard timeout or provisioning failure.
                directory = Path(os.environ['RUNNER_TEMP']) / 'aws-test-results'
                directory.mkdir(exist_ok=True)
                evidence = dict(buildId=build_id, buildStatus=state, phases=phases, workerReportAvailable=False)
                status_file = directory / 'codebuild-status.json'
                status_file.write_text(json.dumps(evidence, indent=2) + '\n', encoding='utf-8')
                artifact = True
            live.update('Finished', state='success' if state == 'SUCCEEDED' else 'failure', force=True)
            output(state=state, cursor=cursor, artifact=str(artifact).lower())
            if state != 'SUCCEEDED':
                details = [f"test worker {build_id}: {worker_state}"]
                for phase in phases:
                    if phase.get('statusCodes') or phase['phaseStatus'] not in ('SUCCEEDED', None):
                        status = ', '.join([str(phase['phaseStatus']), *phase.get('statusCodes', [])])
                        details.append(f"{phase['phaseType']}: {status}")
                if cleanup_state:
                    details.append(f"cleanup: {cleanup_state}")
                print('AWS suite failed (' + '; '.join(details) + ')', file=sys.stderr, flush=True)
                sys.exit(1)
            if not build.get('artifacts', {}).get('location'):
                raise RuntimeError('Successful build has no test report')
            return
        if state != 'IN_PROGRESS':
            raise ValueError('Unexpected CodeBuild state')
        if time.monotonic() >= stop_at:
            output(state='IN_PROGRESS', cursor=cursor, artifact='false')
            summary(f"CodeBuild `{build_id}` is still {phase}. The next hosted job resumes the log stream.")
            return
        time.sleep(10)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='operation', required=True)
    start_parser = sub.add_parser('start')
    for arg in ('suite', 'sha', 'ref', 'release', 'options'):
        start_parser.add_argument(arg)
    watch_parser = sub.add_parser('watch')
    watch_parser.add_argument('build_id')
    watch_parser.add_argument('cursor')
    watch_parser.add_argument('--minutes', type=int, default=305)
    opts = parser.parse_args()
    if opts.operation == 'start':
        cfg = config()
        live = Reporter.from_env()
        live.update('Waiting for sandbox capacity', force=True)
        admit(opts.suite, client(region=cfg['region']), cfg,
              on_wait=lambda: live.update('Waiting for sandbox capacity'))
        live.update('Launching worker', force=True)
        start(opts.suite, opts.sha, opts.ref, opts.release, opts.options)
    else:
        def cancel(signum, _frame):
            if re.fullmatch(BUILD_ID, opts.build_id):
                aws('codebuild', 'stop-build', '--id', opts.build_id)
            sys.exit(128 + signum)

        signal.signal(signal.SIGINT, cancel)
        signal.signal(signal.SIGTERM, cancel)
        watch(opts.build_id, opts.cursor, opts.minutes)
