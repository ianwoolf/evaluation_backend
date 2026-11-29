"""Create versioned synthetic Agent, Hermes and A2A configurations."""
import json
import os
from datetime import datetime, timezone
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from evaluation_backend.agent_demo import COMPONENTS

BASE = os.getenv('EVAL_SEED_API', 'http://127.0.0.1:8001').rstrip('/') + '/api/v1/evaluations/'
HEADERS = {'Content-Type': 'application/json', 'X-Project-ID': os.getenv('EVAL_DEFAULT_PROJECT_ID', 'individual')}
if os.getenv('EVAL_AUTH_MODE') == 'token':
    HEADERS['Authorization'] = 'Bearer ' + os.environ['EVAL_TRIGGER_TOKEN']


def ensure(path, value, check=None):
    try:
        with urlopen(Request(BASE + (check or path), headers=HEADERS), timeout=20):
            return
    except HTTPError as error:
        if error.code != 404:
            raise
    with urlopen(Request(BASE + path, headers=HEADERS, data=json.dumps(value).encode()), timeout=20):
        print('Created ' + path)


def main():
    stamp = datetime.now(timezone.utc).isoformat()
    env = 'env-agent-demo-v1'
    ensure('environments/' + env, {'config': {'name': 'Agent demos', 'modelId': 'none',
        'guardrailId': 'none', 'runner': {'id': 'openshell', 'concurrency': 1},
        'cpuMillicores': 500, 'memoryMiB': 512, 'timeoutSeconds': 120}})
    for protocol in ('http', 'hermes', 'a2a'):
        target_id = 'demo-agent-' + protocol
        scorer_id = 'demo-status-' + protocol
        dataset_id = 'demo-refund-' + protocol
        value_path = 'actual_output' if protocol == 'hermes' else 'actual_output.status'
        execution = {'engine': 'decision', 'inputs': ['actual_output', 'expected_output'], 'questions': {
            'refund_status_matches': {'type': 'noul', 'instructions': 'Does the returned status match the fixture?',
                'mock': {'path': value_path, 'operator': 'equals', 'compare_path': 'expected_output.status'}}}}
        spec = {'name': 'Refund status · ' + protocol.upper(), 'kind': 'DECISION', 'threshold': .8,
                'execution': execution, 'criteria': {'aspect': 'completion', 'subject': 'Refund status',
                'expectation': 'Report the fixture status', 'requirements': 'Match the expected status',
                'evidence': 'Agent reply and expected fixture status'}}
        ensure('scorers/' + scorer_id, {'id': scorer_id, 'draft': spec,
            'versions': [{**spec, 'version': 1, 'publishedAt': stamp}]})
        dataset = {'name': 'Refund status · ' + protocol.upper(), 'objective': 'Verify versioned integration.',
            'scorerIds': [scorer_id], 'metadata': {'evaluation': {'scorers': {
                scorer_id: {'version': '1', 'execution': execution, 'threshold': .8},
            }}}, 'fields': [
                {'name': 'message', 'type': 'string', 'role': 'input', 'required': True},
                {'name': 'status', 'type': 'string', 'role': 'reference', 'required': True},
            ], 'rows': [
                {'message': 'Check the pending refund.', 'status': 'pending'},
                {'message': 'Check the completed refund.', 'status': 'complete'},
            ]}
        ensure('datasets/' + dataset_id, {'id': dataset_id, 'draft': dataset, 'versions': [
            {**dataset, 'version': 1, 'publishedAt': stamp}]})
        target = {'id': target_id, 'name': protocol.upper() + ' refund demo', 'kind': 'AGENT',
                  'protocol': protocol, 'version': 1, 'definition': 'Synthetic integration fixture.',
                  'components': COMPONENTS if protocol != 'hermes' else COMPONENTS[:2]}
        ensure('targets/' + target_id + '/configuration', {'target': target, 'config': {
            'dataset_id': dataset_id, 'dataset_version': 1, 'environment_id': env, 'environment_version': 1,
            'scoring_mode': 'installed', 'scorer_selection': 'dataset', 'data_source': 'published',
        }}, check='targets/' + target_id + '/config')


if __name__ == '__main__':
    main()
