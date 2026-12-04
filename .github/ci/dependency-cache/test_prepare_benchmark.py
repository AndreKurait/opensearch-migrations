"""Keep the complete pinned benchmark schedule compatible with legacy sources."""
import copy
import importlib.util
import json
from pathlib import Path
import re
import unittest

spec = importlib.util.spec_from_file_location(
    'prepare_benchmark', Path(__file__).with_name('prepare-benchmark.py')
)
prepare = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prepare)


class LegacyBenchmarkScoring(unittest.TestCase):
    def setUp(self):
        self.operations = [
            {'name': 'bulk', 'operation-type': 'bulk'},
            {'name': 'decay_geo_gauss_script_score', 'operation-type': 'search', 'body': {
                'query': {'script_score': {'query': {'match_all': {}}, 'script': {
                    'source': (
                        "decayGeoGauss(params.origin, params.scale, params.offset, "
                        "params.decay, doc['location'].value)"
                    ),
                    'params': {'origin': '52.37, 4.8951', 'scale': '500km', 'offset': '0km', 'decay': 0.1},
                }}}}},
            {'name': 'field_value_script_score', 'operation-type': 'search', 'body': {
                'query': {'script_score': {'query': {'term': {'country_code': 'NL'}}, 'script': {
                    'source': "Math.log10(doc['population'].value * 1.2 + 2)",
                }}}}},
        ]

    def branch(self, legacy):
        template = prepare.legacy_search_templates(json.dumps(self.operations))
        # Inspect both literal branches; the live ES regression also renders real Jinja templates.
        source = re.sub(
            r'{% if migration_legacy_types \| default\(false\) %}(.*?){% else %}(.*?){% endif %}',
            lambda match: match[1 if legacy else 2], template, flags=re.S,
        )
        return json.loads(source)

    def test_modern_operations_remain_identical(self):
        self.assertEqual(self.branch(False), self.operations)

    def test_legacy_keeps_all_tasks_and_native_geo_decay_parameters(self):
        operations = self.branch(True)
        self.assertEqual([op['name'] for op in operations], [op['name'] for op in self.operations])
        self.assertEqual(operations[0], self.operations[0])
        score = operations[1]['body']['query']['function_score']
        self.assertEqual(score, {
            'query': {'match_all': {}}, 'boost_mode': 'replace',
            'gauss': {'location': self.operations[1]['body']['query']['script_score']['script']['params']},
        })

    def test_legacy_script_retains_query_script_and_replacement_score(self):
        original = self.operations[2]['body']['query']['script_score']
        self.assertEqual(self.branch(True)[2]['body']['query'], {'function_score': {
            'query': original['query'], 'script_score': {'script': original['script']},
            'boost_mode': 'replace',
        }})

    def test_unexpected_pinned_query_or_geo_script_is_rejected(self):
        for change in ('extra-query', 'new-script', 'missing-operation'):
            with self.subTest(change=change):
                operations = copy.deepcopy(self.operations)
                if change == 'extra-query':
                    operations[1]['body']['query']['match_all'] = {}
                elif change == 'new-script':
                    operations[1]['body']['query']['script_score']['script']['source'] = 'different-function()'
                else:
                    operations.pop(1)
                with self.assertRaises(ValueError):
                    prepare.legacy_search_templates(json.dumps(operations))


class LegacyDateHistograms(unittest.TestCase):
    def test_only_legacy_keys_change_and_all_interval_values_remain(self):
        source = json.dumps([
            {'name': 'hourly', 'body': {'date_histogram': {
                'field': '@timestamp', 'calendar_interval': 'hour'}}},
            {'name': 'fixed', 'body': {'date_histogram': {
                'field': 'date', 'fixed_interval': '60d', 'time_zone': 'America/New_York'}}},
        ])
        template = prepare.legacy_interval_template(source, 2)
        for legacy in (True, False):
            with self.subTest(legacy=legacy):
                rendered = re.sub(
                    r'{% if migration_legacy_types \| default\(false\) %}(.*?){% else %}(.*?){% endif %}',
                    lambda match: match[1 if legacy else 2], template, flags=re.S,
                )
                expected = source
                if legacy:
                    expected = expected.replace('"calendar_interval"', '"interval"')
                    expected = expected.replace('"fixed_interval"', '"interval"')
                self.assertEqual(json.loads(rendered), json.loads(expected))

    def test_pinned_interval_count_drift_is_rejected(self):
        with self.assertRaises(ValueError):
            prepare.legacy_interval_template('{"calendar_interval": "hour"}', 2)

    def test_legacy_search_after_keeps_the_same_utc_instant_and_sort_direction(self):
        source = json.dumps([
            {'sort': [{'@timestamp': direction}], 'search_after': ['1998-06-10']}
            for direction in ('asc', 'desc')
        ])
        template = prepare.legacy_http_search_after_template(source)
        for legacy in (True, False):
            rendered = re.sub(
                r'{% if migration_legacy_types \| default\(false\) %}(.*?){% else %}(.*?){% endif %}',
                lambda match: match[1 if legacy else 2], template, flags=re.S,
            )
            expected = json.loads(source)
            if legacy:
                for operation in expected:
                    operation['search_after'] = [897436800000]
            self.assertEqual(json.loads(rendered), expected)


if __name__ == '__main__':
    unittest.main()
