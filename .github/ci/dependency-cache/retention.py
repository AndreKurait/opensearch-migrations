#!/usr/bin/env python3
"""Expire idle, optional build outputs without touching published dependencies."""

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urlencode

REPOSITORY = 'AndreKurait/opensearch-migrations'
PREFIXES = ('migrations-buildkit-oci-v1-', 'migrations-gradle-output-v1-')
OUTPUT_KEY = re.compile(
    r'(?:migrations-gradle-output-v1-[a-f0-9]{32,64}-[a-f0-9]{64}|'
    r'migrations-buildkit-oci-v1-(?:tag-[a-f0-9]{64}-)?[a-f0-9]{64}-[0-9]{1,10}-[0-4])'
)
IDLE = timedelta(hours=48)


def api(endpoint, method='GET'):
    result = subprocess.run(
        ['gh', 'api', '--method', method, f'repos/{REPOSITORY}/actions/caches{endpoint}'],
        capture_output=True, text=True, timeout=30, check=False,
    )
    if result.returncode:
        # GitHub CLI errors can contain server response data. Report only the operation.
        raise RuntimeError(f'GitHub cache {method} failed')
    return json.loads(result.stdout) if result.stdout.strip() else None


def eligible(row, cutoff):
    if row.get('ref') != 'refs/heads/main' or not OUTPUT_KEY.fullmatch(row.get('key', '')):
        return False
    if type(row.get('id')) is not int or row['id'] < 1:
        raise ValueError('Invalid cache ID')
    if type(row.get('size_in_bytes')) is not int or row['size_in_bytes'] < 0:
        raise ValueError('Invalid cache size')
    return all(datetime.fromisoformat(row[field].replace('Z', '+00:00')) < cutoff
               for field in ('created_at', 'last_accessed_at'))


def inventory(request=api):
    rows = {}
    for prefix in PREFIXES:
        for page in range(1, 201):
            query = urlencode({'ref': 'refs/heads/main', 'key': prefix, 'per_page': 100, 'page': page})
            entries = request('?' + query)['actions_caches']
            for row in entries:
                rows[row['id']] = row
            if len(entries) < 100:
                break
        else:
            raise RuntimeError('Optional cache inventory exceeded its page bound')
    return list(rows.values())


def retire(rows, cutoff, limit=200, apply=False, request=api, pause=time.sleep):
    candidates = sorted((row for row in rows if eligible(row, cutoff)),
                        key=lambda row: (-row['size_in_bytes'], row['id']))
    selected = candidates[:limit]
    report = {'apply': apply, 'eligible_entries': len(candidates),
              'selected_entries': len(selected),
              'selected_bytes': sum(row['size_in_bytes'] for row in selected),
              'deleted_entries': 0, 'deleted_bytes': 0, 'skipped_entries': 0}
    if apply:
        for row in selected:
            # A cache may have been restored since inventory was taken. Recheck the exact ID.
            query = urlencode({'ref': 'refs/heads/main', 'key': row['key'], 'per_page': 100})
            current = next((item for item in request('?' + query)['actions_caches']
                            if item['id'] == row['id']), None)
            if current is None or not eligible(current, cutoff):
                report['skipped_entries'] += 1
                continue
            request('/' + str(row['id']), 'DELETE')
            print(f"Retired optional cache {row['id']} {row['key']} ({current['size_in_bytes']} bytes)")
            report['deleted_entries'] += 1
            report['deleted_bytes'] += current['size_in_bytes']
            pause(1)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true', help='delete eligible optional outputs')
    parser.add_argument('--max-deletions', type=int, default=200)
    args = parser.parse_args()
    if not 1 <= args.max_deletions <= 1000:
        parser.error('--max-deletions must be between 1 and 1000')
    if os.environ.get('GITHUB_ACTIONS') == 'true' and (
        os.environ.get('GITHUB_REPOSITORY') != REPOSITORY or
        os.environ.get('GITHUB_REF') != 'refs/heads/main' or
        os.environ.get('GITHUB_EVENT_NAME') not in ('schedule', 'workflow_dispatch')
    ):
        raise RuntimeError('Cache retention requires a trusted main workflow')
    cutoff = datetime.now(timezone.utc) - IDLE
    report = retire(inventory(), cutoff, args.max_deletions, args.apply)
    print(json.dumps(report, sort_keys=True))
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with Path(os.environ['GITHUB_STEP_SUMMARY']).open('a') as summary:
            summary.write(f"Optional cache retention: {json.dumps(report, sort_keys=True)}\n")


if __name__ == '__main__':
    main()
