"""Route the pinned test-mode corpus descriptors to the runner's bridge-local broker."""

from pathlib import Path
import json
import re
import sys


def legacy_mapping_template(source):
    """Keep modern mappings unchanged; wrap them only for legacy Elasticsearch."""
    flag = 'migration_legacy_types | default(false)'
    source, count = re.subn(
        r'("mappings"\s*:\s*)\{',
        rf'\1{{ {{% if {flag} %}} "_doc": {{ {{% endif %}}',
        source,
    )
    if count != 1 or not re.search(r'\n  }\n}\s*$', source):
        raise ValueError('Unexpected pinned index template structure')
    closing = source.rfind('}', 0, source.rfind('}'))
    return source[:closing] + f'{{% if {flag} %}} }} {{% endif %}}' + source[closing:]


def legacy_search_templates(source):
    """Retain every search task, using equivalent scoring queries on ES 5/6."""
    for name in ('decay_geo_gauss_script_score', 'field_value_script_score'):
        match = re.search(r'\{\s*"name"\s*:\s*"' + name + '"', source)
        if not match:
            raise ValueError(f'Missing pinned benchmark operation {name}')
        operation, length = json.JSONDecoder().raw_decode(source[match.start():])
        original = source[match.start():match.start() + length]
        query = operation['body']['query']
        if set(query) != {'script_score'} or set(query['script_score']) != {'query', 'script'}:
            raise ValueError(f'Unexpected pinned scoring query in {name}')
        score = query['script_score']
        compatible = {'query': score['query'], 'boost_mode': 'replace'}
        if name == 'decay_geo_gauss_script_score':
            if score['script']['source'] != (
                "decayGeoGauss(params.origin, params.scale, params.offset, params.decay, doc['location'].value)"
            ):
                raise ValueError('Unexpected pinned geo decay script')
            compatible['gauss'] = {'location': score['script']['params']}
        else:
            compatible['script_score'] = {'script': score['script']}
        operation['body']['query'] = {'function_score': compatible}
        replacement = ''.join((
            '{% if migration_legacy_types | default(false) %}',
            json.dumps(operation), '{% else %}', original, '{% endif %}',
        ))
        source = source[:match.start()] + replacement + source[match.start() + length:]
    return source


def main(workloads, broker):
    upstream = 'https://dbyiw3u3rf9yr.cloudfront.net/corpora/'
    for workload in ('geonames', 'http_logs', 'nested', 'nyc_taxis'):
        descriptor = Path(workloads, workload, 'workload.json')
        source = descriptor.read_text()
        if upstream not in source:
            raise ValueError(f'No pinned corpus origin in {descriptor}')
        source = source.replace(upstream, f'{broker}/benchmark/corpora/')
        # Bulk metadata must carry the same type used by the legacy index mapping.
        source = source.replace(
            '"source-file":',
            '{% if migration_legacy_types | default(false) %}"target-type": "_doc",{% endif %}"source-file":',
        )
        descriptor.write_text(source)
        index = Path(workloads, workload, 'index.json')
        index.write_text(legacy_mapping_template(index.read_text()))
    operations = Path(workloads, 'geonames', 'operations', 'default.json')
    operations.write_text(legacy_search_templates(operations.read_text()))


if __name__ == '__main__':
    main(*sys.argv[1:])
