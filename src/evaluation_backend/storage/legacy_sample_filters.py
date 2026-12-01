"""Filters for columns reconstructed from legacy Guardrail evidence."""
import math

PROJECTED_COLUMNS = {'strategy', 'outcome', 'http_status', 'guardrail_latency'}


def values(row, column):
    report = row.get('guardrail_result') or {}
    if column == 'outcome':
        if report.get('status') == 'ERROR':
            return ['ERROR']
        return [entry['outcome'] for entry in report.get('classifications', [])]
    if column == 'binding_id':
        return report.get('binding_ids', [])
    field = 'guardrail_latency_ms' if column == 'guardrail_latency' else column
    value = report.get(field)
    if value is None:
        return ['—']
    if column == 'guardrail_latency':
        return [str(math.floor(value * 10 + .5) / 10)]
    return [str(value)]


def matching_samples(rows, filters):
    rows = [row for row in rows if
            all(expected in values(row, key) for key, expected in filters.items() if key != 'columns')
            and all(set(expected).intersection(values(row, key))
                    for key, expected in filters.get('columns', {}).items())]
    return rows


def sort_latency(rows, order):
    def latency(row):
        return (row.get('guardrail_result') or {}).get('guardrail_latency_ms')

    known = sorted((row for row in rows if latency(row) is not None), key=latency, reverse=order == 'desc')
    return known + [row for row in rows if latency(row) is None]
