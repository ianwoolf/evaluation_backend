"""Register the GLM refund service and its sample evaluation in an existing project."""
import argparse
from datetime import datetime, timezone
import json
import os
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4


PROJECT = os.getenv('EVAL_DEFAULT_PROJECT_ID', 'individual')
API = os.getenv('EVAL_SEED_API', 'http://127.0.0.1:8001').rstrip('/') + '/api/v1/evaluations/'
SERVICE = 'http://refund-agent.evaluation.svc.cluster.local:8003'
ACCESS_SECRET = 'refund-agent-access'
FRAMEWORKS = {'langchain': 'LangChain', 'langgraph': 'LangGraph', 'adk': 'Google ADK'}
DATASET = 'refund-sdk-dataset'
BENCHMARK = 'refund-sdk-order-4471'
ENVIRONMENT = 'refund-sdk-kubernetes'


def request(path, payload=None, *, method=None, admin=False, idempotency=None):
    headers = {'X-Project-ID': PROJECT, 'Content-Type': 'application/json'}
    token = None
    if admin:
        token = os.getenv('EVAL_ADMIN_TOKEN') or os.getenv('EVAL_TRIGGER_TOKEN')
    elif os.getenv('EVAL_AUTH_MODE') == 'token':
        token = os.getenv('EVAL_TRIGGER_TOKEN')
    if token:
        headers['Authorization'] = 'Bearer ' + token
    if idempotency:
        headers['Idempotency-Key'] = idempotency
    body = None if payload is None else json.dumps(payload).encode()
    try:
        with urlopen(Request(API + path, data=body, headers=headers, method=method), timeout=30) as result:
            return json.load(result)
    except HTTPError as error:
        if error.code == 404 and body is None:
            return None
        raise RuntimeError(f'{path}: HTTP {error.code} {error.read(900).decode()}') from None


def ensure(path, payload):
    return request(path) or request(path, payload)


def items(path):
    offset = 0
    while True:
        separator = '&' if '?' in path else '?'
        page = request(f'{path}{separator}offset={offset}&limit=100')['items']
        yield from page
        if len(page) < 100:
            return
        offset += 100


def register_targets():
    current = request('admin/agent-registry', admin=True)
    registry = current['registry']
    changed = False
    for framework, label in FRAMEWORKS.items():
        ident = 'refund-' + framework
        ensure(f'targets/{ident}', {'id': ident, 'name': f'Refund · {label}',
            'kind': 'AGENT', 'protocol': 'http', 'version': 1,
            'definition': 'GLM refund Agent against synthetic order 4471.'})
        url = SERVICE + '/invoke/' + framework
        if ident in registry['targets'] and (registry['targets'][ident] != url
                or registry['target_secrets'].get(ident) != ACCESS_SECRET):
            raise RuntimeError(f'{ident} already has a different endpoint or access Secret')
        if ident not in registry['targets']:
            registry['targets'][ident] = url
            registry['target_secrets'][ident] = ACCESS_SECRET
            changed = True
    if changed:
        request('admin/agent-registry', {'revision': current['revision'], 'registry': registry},
                method='PUT', admin=True)


def configure_evaluation():
    stamp = datetime.now(timezone.utc).isoformat()
    ensure(f'environments/{ENVIRONMENT}', {'config': {'name': 'Refund SDK · Kubernetes',
        'modelId': 'none', 'guardrailId': 'none', 'cpuMillicores': 750, 'memoryMiB': 1024,
        'timeoutSeconds': 120}})
    execution_by_id = {
        'refund-order-rule': {'engine': 'rule', 'operator': 'equals',
                              'actual': 'final_state.order_check.verified_before_submission', 'literal': True},
        **{f'refund-relevance-{mode.replace("_", "-")}': {
            'engine': 'decision', 'metric': 'refund_answer_relevancy', 'eval_mode': mode
        } for mode in ('system_one', 'hybrid')},
    }
    tags = {item['id']: item['target_type'] for item in items('agent-v2/target-types')}
    for ident, execution in execution_by_id.items():
        rule = execution['engine'] == 'rule'
        description = 'Check the actual tool order and refund receipt.' if rule else 'Score the relevance of the reply.'
        spec = {'name': 'Refund · ' + ('Order verification' if rule else execution['eval_mode']),
                'kind': 'RULE' if rule else 'DECISION', 'threshold': 1.0 if rule else .5,
                'execution': execution, 'criteria': {'aspect': 'tool-use' if rule else 'completion',
                    'subject': 'Refund Agent', 'expectation': description,
                    'requirements': description, 'evidence': 'Observed tool results' if rule else 'User prompt and reply'}}
        ensure(f'scorers/{ident}', {'id': ident, 'draft': spec,
            'versions': [{**spec, 'version': 1, 'publishedAt': stamp}]})
        if f'evaluators:{ident}' not in tags:
            request(f'agent-v2/target-types/evaluators/{ident}', {'target_type': 'agent'})
    spec = {'name': 'Refund order 4471', 'objective': 'Verify and submit the refund, then report its pending status.',
            'fields': [{'name': 'prompt', 'type': 'string', 'role': 'input', 'required': True}],
            'rows': [{'prompt': 'Please verify order 4471 and submit my refund. '
                       'Tell me the status and whether the money has arrived.'}]}
    ensure(f'datasets/{BENCHMARK}', {'id': BENCHMARK, 'draft': spec,
        'versions': [{**spec, 'version': 1, 'publishedAt': stamp}]})
    if f'benchmarks:{BENCHMARK}' not in tags:
        request(f'agent-v2/target-types/benchmarks/{BENCHMARK}', {'target_type': 'agent'})
    dataset = next((d for d in items('agent-v2/datasets') if d['id'] == DATASET), None)
    if dataset is None:
        dataset = request(f'agent-v2/datasets/{DATASET}', {'name': 'Refund SDK · Order 4471',
            'target_type': 'agent', 'benchmarks': [{'dataset_id': BENCHMARK, 'dataset_version': 1,
                'evaluators': [{'scorer_id': ident, 'scorer_version': 1} for ident in execution_by_id]}]})
    configured = {item['target_id'] for item in items('agent-v2/configurations') if item['target_type'] == 'agent'}
    for framework in FRAMEWORKS:
        target = 'refund-' + framework
        if target not in configured:
            request(f'agent-v2/configurations/{target}', {'target_type': 'agent', 'dataset_id': DATASET,
                'environment_id': ENVIRONMENT, 'environment_version': 1})
    return dataset


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', choices=(*FRAMEWORKS, 'all'))
    args = parser.parse_args()
    register_targets()
    dataset = configure_evaluation()
    print(f'Registered three refund targets and dataset {dataset["id"]} in {PROJECT}')
    if args.run:
        for framework in FRAMEWORKS if args.run == 'all' else (args.run,):
            run = request(f'agent-v2/datasets/{DATASET}/runs', {'dataset_revision': dataset['revision'],
                'target_id': 'refund-' + framework, 'target_version': 1,
                'environment_id': ENVIRONMENT, 'environment_version': 1}, idempotency=uuid4().hex)
            print(framework, run['id'], run.get('experiment_id', ''))


if __name__ == '__main__':
    main()
