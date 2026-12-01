"""Build a GitHub-native overview from validated suite reports, without AWS access."""
from datetime import datetime, timezone
from html import escape
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from zipfile import ZipFile

from capacity import REPO
from parameters import SUITES
from plan import RELEASE, SHA
from report import LABELS, cache_counts, counts, markdown, test_text, cache_text
from live import finalize

MAX_ARCHIVE = 64 * 1024**2
FILES = ('summary.json', 'cleanup/summary.json', 'dependency-cache-stats.json', 'codebuild-status.json')


def api(endpoint):
    return json.loads(subprocess.check_output(['gh', 'api', f'repos/{REPO}/{endpoint}'], timeout=30))


def pages(endpoint, field):
    for page in range(1, 21):
        rows = api(f'{endpoint}?per_page=100&page={page}')[field]
        yield from rows
        if len(rows) < 100:
            return
    raise ValueError('Overview inventory exceeded its page bound')


def report_files(asset, run):
    if (type(asset.get('id')) is not int or asset['id'] <= 0 or
            asset.get('expired') is not False or asset.get('workflow_run', {}).get('id') != run or
            type(asset.get('size_in_bytes')) is not int or not 0 < asset['size_in_bytes'] <= MAX_ARCHIVE):
        raise ValueError('Invalid suite report artifact metadata')
    with tempfile.TemporaryFile() as file:
        subprocess.run(['gh', 'api', f'repos/{REPO}/actions/artifacts/{asset["id"]}/zip',
                        '--allow-escape-sequences'], stdout=file, check=True, timeout=60)
        if file.tell() > MAX_ARCHIVE:
            raise ValueError('Suite report archive exceeds limit')
        file.seek(0)
        return read_reports(file)


def read_reports(file):
    with ZipFile(file) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)) or len(names) > 32:
            raise ValueError('Duplicate or excessive report files')
        result = {}
        for name in FILES:
            if name not in names:
                continue
            if archive.getinfo(name).file_size > 8192:
                raise ValueError('Suite report JSON exceeds limit')
            result[name] = json.loads(archive.read(name))
        return result


def state(jobs, evidence):
    conclusions = {job.get('conclusion') for job in jobs}
    if {'failure', 'timed_out', 'action_required', 'startup_failure'} & conclusions:
        return 'failure'
    if evidence and (evidence['failures'] or evidence['errors']):
        return 'failure'
    if any(job.get('status') != 'completed' for job in jobs):
        return 'running'
    if 'cancelled' in conclusions:
        return 'cancelled'
    if conclusions - {'success', 'skipped'}:
        return 'unknown'
    if evidence and evidence['passed']:
        return 'success'
    if jobs and conclusions == {'skipped'}:
        return 'skipped'
    return 'unknown'


def model(suites, jobs, artifacts, run, attempt, read=report_files):
    if (not isinstance(suites, list) or not suites or len(suites) != len(set(suites)) or
            any(suite not in SUITES for suite in suites)):
        raise ValueError('Invalid overview suite selection')
    result = []
    for suite in suites:
        matching = []
        for asset in artifacts:
            match = re.fullmatch(rf'aws-{re.escape(suite)}-([1-9][0-9]*)', asset.get('name', ''))
            if match and int(match[1]) <= attempt:
                matching.append((int(match[1]), asset))
        selected = max(matching, key=lambda item: item[0], default=None)
        if selected and sum(n == selected[0] for n, _ in matching) != 1:
            raise ValueError('Duplicate suite report artifacts')
        files = read(selected[1], run) if selected else {}
        evidence = counts(files['summary.json']) if 'summary.json' in files else None
        cleanup = counts(files['cleanup/summary.json']) if 'cleanup/summary.json' in files else None
        cache = cache_counts(files.get('dependency-cache-stats.json'))
        suite_jobs = [job for job in jobs if job.get('name', '').startswith(suite + ' /')]
        outcome = state(suite_jobs, evidence)
        cleanup_state = ('failure' if cleanup['failures'] or cleanup['errors'] else
                         'success' if cleanup['passed'] else 'unknown') if cleanup else 'unknown'
        if cleanup_state == 'failure':
            outcome = 'failure'
        elif outcome == 'success' and cleanup_state == 'unknown':
            outcome = 'unknown'
        base = f'https://github.com/{REPO}/actions/runs/{run}'
        watched = [job for job in suite_jobs if ' / watch' in job.get('name', '') and
                   job.get('conclusion') != 'skipped' and type(job.get('id')) is int and job['id'] > 0]
        failed = [job for job in suite_jobs if job.get('conclusion') == 'failure' and
                  type(job.get('id')) is int and job['id'] > 0]
        target = (watched or failed or [None])[-1]
        logs = f'{base}/job/{target["id"]}' if target else base
        result.append(dict(suite=suite, state=outcome, tests=evidence, cleanup=cleanup_state, cache=cache,
                           evidenceAttempt=selected[0] if selected else None,
                           logs=logs, artifact=f'{base}/artifacts/{selected[1]["id"]}' if selected else None))
    return result


def html(rows, run, attempt, sha, controller, release=''):
    content = []
    for row in rows:
        cells = [f'<a href="{escape(row["logs"], quote=True)}">{escape(row["suite"])}</a>',
                 escape(LABELS[row['state']]), escape(test_text(row)), escape(LABELS[row['cleanup']]),
                 escape(cache_text(row)),
                 f'<a href="{escape(row["artifact"], quote=True)}">Reports (attempt {row["evidenceAttempt"]})</a>'
                 if row['artifact'] else 'Not reported']
        content.append(f'<tr data-state="{row["state"]}">' + ''.join(f'<td>{cell}</td>' for cell in cells) + '</tr>')
    template = Path(__file__).with_name('overview.html').read_text()
    values = dict(ROWS=''.join(content), RUN=str(run), ATTEMPT=str(attempt), SHA=escape(sha),
                  RELEASE=escape(release or 'source build'), CONTROLLER=escape(controller),
                  TIME=datetime.now(timezone.utc).isoformat(timespec='seconds'),
                  PASSED=str(sum(row['state'] == 'success' for row in rows)),
                  FAILED=str(sum(row['state'] == 'failure' for row in rows)), TOTAL=str(len(rows)))
    for key, value in values.items():
        template = template.replace('{{' + key + '}}', value)
    return template


def main():
    if os.environ['GITHUB_REPOSITORY'] != REPO or os.environ['GITHUB_REF'] != 'refs/heads/main':
        raise ValueError('Overview must run from the trusted fork main branch')
    run, attempt = int(os.environ['GITHUB_RUN_ID']), int(os.environ['GITHUB_RUN_ATTEMPT'])
    sha, controller = os.environ['SHA'], os.environ['CONTROLLER_SHA']
    if not re.fullmatch(SHA, sha) or not re.fullmatch(SHA, controller):
        raise ValueError('Expected immutable source and controller revisions')
    checks = json.loads(os.environ.get('LIVE_CHECKS') or '{}')
    release = os.environ.get('RELEASE', '')
    if (release and not re.fullmatch(RELEASE, release)) or checks.get('_release', release) != release:
        raise ValueError('Invalid or inconsistent release version')
    suites = [entry['suite'] for entry in json.loads(os.environ['MATRIX'])]
    rows = model(suites, list(pages(f'actions/runs/{run}/attempts/{attempt}/jobs', 'jobs')),
                 list(pages(f'actions/runs/{run}/artifacts', 'artifacts')), run, attempt)
    directory = Path(os.environ['RUNNER_TEMP']) / 'aws-overview'
    directory.mkdir(exist_ok=True)
    data = dict(run=run, attempt=attempt, source=sha, release=release or None, controller=controller, suites=rows)
    (directory / 'overview.json').write_text(json.dumps(data, indent=2) + '\n')
    (directory / 'overview.html').write_text(html(rows, run, attempt, sha, controller, release))
    with Path(os.environ['GITHUB_STEP_SUMMARY']).open('a') as summary:
        summary.write(markdown(rows, run, attempt, sha, controller, release))
    finalize(checks, rows, run, attempt, sha, controller)


if __name__ == '__main__':
    main()
