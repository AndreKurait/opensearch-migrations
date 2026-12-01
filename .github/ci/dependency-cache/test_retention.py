from datetime import datetime, timezone
import importlib.util
from pathlib import Path
import unittest
from urllib.parse import parse_qs, urlsplit

spec = importlib.util.spec_from_file_location('retention', Path(__file__).with_name('retention.py'))
retention = importlib.util.module_from_spec(spec)
spec.loader.exec_module(retention)

CUTOFF = datetime(2026, 12, 1, tzinfo=timezone.utc)
OLD = '2026-11-28T00:00:00Z'
RECENT = '2026-12-01T01:00:00Z'


def output(identifier=1, size=100, **overrides):
    return dict(id=identifier, size_in_bytes=size, ref='refs/heads/main',
                key=f'migrations-buildkit-oci-v1-{identifier:064x}-100-0',
                created_at=OLD, last_accessed_at=OLD, **overrides)


class RetentionTest(unittest.TestCase):
    def test_only_idle_optional_main_outputs_are_eligible(self):
        self.assertTrue(retention.eligible(output(), CUTOFF))
        for field in ('created_at', 'last_accessed_at'):
            row = output()
            row[field] = RECENT
            self.assertFalse(retention.eligible(row, CUTOFF))
        for key in ('migrations-public-deps-v1-blob-object-' + 'a' * 64,
                    'migrations-public-deps-v1-index-123-' + 'a' * 64,
                    'migrations-main-requests-v1-123-1-abc',
                    'dependency-service-images-v1-X64-hash',
                    'migrations-buildkit-oci-v1-unknown'):
            row = output()
            row['key'] = key
            self.assertFalse(retention.eligible(row, CUTOFF))
        row = output()
        row['ref'] = 'refs/pull/54/merge'
        self.assertFalse(retention.eligible(row, CUTOFF))

    def test_dry_run_is_bounded_and_deletes_nothing(self):
        report = retention.retire([output(1, 100), output(2, 200)], CUTOFF, limit=1)
        self.assertEqual(2, report['eligible_entries'])
        self.assertEqual(200, report['selected_bytes'])
        self.assertEqual(0, report['deleted_entries'])

    def test_rechecks_activity_before_deleting_and_prioritizes_bytes(self):
        rows = [output(1, 100), output(2, 200), output(3, 300)]
        calls = []

        def request(endpoint, method='GET'):
            calls.append((endpoint, method))
            if method == 'DELETE':
                return None
            row = next(row for row in rows if row['key'] in endpoint)
            return {'actions_caches': [dict(row, last_accessed_at=RECENT) if row['id'] == 3 else row]}

        report = retention.retire(rows, CUTOFF, 2, True, request, lambda _: None)
        self.assertEqual(1, report['skipped_entries'])
        self.assertEqual(1, report['deleted_entries'])
        self.assertEqual(200, report['deleted_bytes'])
        self.assertEqual([('/2', 'DELETE')], [call for call in calls if call[1] == 'DELETE'])

    def test_inventory_reads_every_page_and_deduplicates_ids(self):
        calls = []

        def request(endpoint):
            calls.append(endpoint)
            return {'actions_caches': [output(i + 1) for i in range(100)]
                    if parse_qs(urlsplit(endpoint).query)['page'] == ['1'] else [output(101)]}

        self.assertEqual(101, len(retention.inventory(request)))
        self.assertEqual(4, len(calls))


if __name__ == '__main__':
    unittest.main()
