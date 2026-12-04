"""Route the pinned test-mode corpus descriptors to the runner's bridge-local broker."""

from pathlib import Path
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


if __name__ == '__main__':
    main(*sys.argv[1:])
