"""Exercise the chart's actual S3 shell helper with deterministic CLI responses."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


HELPER = (
    Path(__file__).resolve().parents[3]
    / 'deployment/k8s/charts/aggregates/migrationAssistantWithArgo/templates/helpers/_s3Helper.tpl'
)


class S3BucketVisibility(unittest.TestCase):
    def invoke(self, responses, attempts):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            aws = root / 'aws'
            aws.write_text(
                '#!/usr/bin/env python3\n'
                'import os, pathlib, sys\n'
                'count = pathlib.Path(os.environ["HEAD_COUNT"])\n'
                'calls = int(count.read_text()) if count.exists() else 0\n'
                'count.write_text(str(calls + 1))\n'
                'responses = os.environ["HEAD_RESPONSES"].split(",")\n'
                'response = responses[min(calls, len(responses) - 1)]\n'
                'if response == "ok": sys.exit(0)\n'
                'message = {"missing": "Not Found", "denied": "AccessDenied",\n'
                '           "transient": "ServiceUnavailable"}[response]\n'
                'print(message, file=sys.stderr)\n'
                'sys.exit(1)\n'
            )
            aws.chmod(0o755)
            sleep = root / 'sleep'
            sleep.write_text('#!/bin/sh\nexit 0\n')
            sleep.chmod(0o755)
            # This template contains static shell functions inside one Helm define.
            helper = '\n'.join(HELPER.read_text().splitlines()[1:-1])
            script = helper + (
                '\nif bucket_exists test-bucket "$ATTEMPTS"; then exit 0; else exit "$?"; fi\n'
            )
            result = subprocess.run(
                ['/bin/sh', '-ec', script],
                env=dict(
                    os.environ,
                    PATH=f'{root}:{os.environ["PATH"]}',
                    HEAD_COUNT=str(root / 'calls'),
                    HEAD_RESPONSES=','.join(responses),
                    ATTEMPTS=str(attempts),
                    S3_ENDPOINT_URL='',
                ),
                capture_output=True,
                text=True,
                timeout=5,
            )
            return result, int((root / 'calls').read_text())

    def test_post_create_visibility_retries_until_success(self):
        result, calls = self.invoke(['missing', 'missing', 'ok'], 5)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(calls, 3)

    def test_missing_bucket_is_bounded_and_keeps_its_exit_code(self):
        for attempts in (1, 3):
            with self.subTest(attempts=attempts):
                result, calls = self.invoke(['missing'], attempts)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(calls, attempts)

    def test_access_denied_is_not_treated_as_a_missing_bucket(self):
        result, calls = self.invoke(['denied'], 5)
        self.assertEqual(result.returncode, 3)
        self.assertEqual(calls, 1)

    def test_transient_errors_still_retry(self):
        result, calls = self.invoke(['transient', 'ok'], 3)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(calls, 2)
