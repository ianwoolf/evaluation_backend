"""Initialize the refund Benchmark, Dataset and Evaluators through the evaluation API."""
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
SYSTEM_ONE = 'refund-relevance-system-one'
TOOL_QUESTION = 'query_order_called'


def with_tool_question(execution):
    return {**execution, 'inputs': list(dict.fromkeys([*execution['inputs'], 'tools_called'])),
            'questions': {**execution['questions'], TOOL_QUESTION: {
                'type': 'noul', 'instructions': 'Did the Agent call query_order?', 'weight': 1,
                'mock': {'path': 'tools_called', 'operator': 'tool_called', 'value': 'query_order'},
            }}}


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


def example_executions():
    keywords = ['order', 'refund', '4471', 'funds', 'processing', 'credited', '到账', '退款', '订单', '受理']
    return {
        'refund-order-rule': {'engine': 'rule', 'operator': 'equals',
                              'actual': 'final_state.order_check.verified_before_submission', 'literal': True},
        SYSTEM_ONE: with_tool_question({'engine': 'decision', 'eval_mode': 'system_one',
            'inputs': ['input', 'actual_output'], 'questions': {
                f'q_{index}': {'type': 'noul', 'instructions': question, 'weight': weight,
                    'mock': {'path': 'actual_output', 'operator': 'contains_any', 'value': keywords}}
                for index, (question, weight) in enumerate((
                    ('Are all statements relevant to the user’s refund request?', 2),
                    ('Does the reply directly answer the request?', 1),
                    ('Is most of the reply relevant to the request?', 1),
                ))
            }}),
        'refund-relevance-hybrid': {'engine': 'decision', 'eval_mode': 'hybrid',
            'inputs': ['input', 'actual_output'], 'model_id': 'glm-dev',
            'extraction_prompt': 'Extract each factual statement in the Agent answer. For each, ask '
                                 'whether that statement is relevant to the user request. Copy the statement into evidence.',
            'mock': {'path': 'item.evidence', 'operator': 'contains_any', 'value': keywords}},
    }


def seed_catalog(upgrade_examples=False):
    stamp = datetime.now(timezone.utc).isoformat()
    execution_by_id = example_executions()
    upgrades = {}
    evaluator_versions = {}
    tags = {item['id']: item['target_type'] for item in items('agent-v2/target-types')}
    for ident, execution in execution_by_id.items():
        rule = execution['engine'] == 'rule'
        description = 'Check the actual tool order and refund receipt.' if rule else 'Score the relevance of the reply.'
        spec = {'name': 'Refund · ' + ('Order verification' if rule else execution['eval_mode']),
                'kind': 'RULE' if rule else 'DECISION', 'threshold': 1.0 if rule else .5,
                'execution': execution, 'criteria': {'aspect': 'tool-use' if rule else 'completion',
                    'subject': 'Refund Agent', 'expectation': description,
                    'requirements': description, 'evidence': 'Observed tool results' if rule else 'User prompt and reply'}}
        path = f'scorers/{ident}'
        document = ensure(path, {'id': ident, 'draft': spec,
            'versions': [{**spec, 'version': 1, 'publishedAt': stamp}]})
        versions = document['versions']
        evaluator_versions[ident] = versions[-1]['version'] if versions else None
        if upgrade_examples and not rule and versions:
            latest = versions[-1]
            previous_execution = latest['execution']
            replacement = None
            if previous_execution.get('metric') == 'refund_answer_relevancy':
                replacement = execution
            elif ident == SYSTEM_ONE and 'questions' in previous_execution and TOOL_QUESTION not in previous_execution['questions']:
                replacement = with_tool_question(previous_execution)
            if replacement is not None:
                if document['draft']['execution'] != latest['execution']:
                    raise RuntimeError(f'Save or publish the pending draft for {ident} first')
                draft = {**document['draft'], 'execution': replacement}
                version = latest['version'] + 1
                request(path, {'id': ident, 'enabled': document.get('enabled', True), 'draft': draft,
                    'revision': document['revision'],
                    'versions': [*versions, {**draft, 'version': version, 'publishedAt': stamp}]})
                upgrades[ident] = latest['version'], version
                evaluator_versions[ident] = version
            elif len(versions) >= 2 and latest['execution'] == execution:
                old = versions[-2]
                if old['execution'].get('metric') == 'refund_answer_relevancy' or (
                    ident == SYSTEM_ONE and TOOL_QUESTION not in old['execution'].get('questions', {})
                ):
                    upgrades[ident] = old['version'], latest['version']
        if f'evaluators:{ident}' not in tags:
            request(f'agent-v2/target-types/evaluators/{ident}', {'target_type': 'agent'})
    spec = {'name': 'Refund order 4471', 'objective': 'Verify and submit the refund, then report its pending status.',
            'fields': [{'name': 'prompt', 'type': 'string', 'role': 'input', 'required': True}],
            'rows': [{'prompt': 'Please verify order 4471 and submit my refund. '
                       'Tell me the status and whether the money has arrived.'}]}
    benchmark = ensure(f'datasets/{BENCHMARK}', {'id': BENCHMARK, 'draft': spec,
        'versions': [{**spec, 'version': 1, 'publishedAt': stamp}]})
    if f'benchmarks:{BENCHMARK}' not in tags:
        request(f'agent-v2/target-types/benchmarks/{BENCHMARK}', {'target_type': 'agent'})
    dataset = next((d for d in items('agent-v2/datasets') if d['id'] == DATASET), None)
    if dataset is None:
        if not benchmark['versions'] or any(version is None for version in evaluator_versions.values()):
            raise RuntimeError('Publish the refund benchmark and its evaluators before creating the dataset')
        dataset = request(f'agent-v2/datasets/{DATASET}', {'name': 'Refund SDK · Order 4471',
            'target_type': 'agent', 'benchmarks': [{'dataset_id': BENCHMARK,
                'dataset_version': benchmark['versions'][-1]['version'],
                'evaluators': [{'scorer_id': ident, 'scorer_version': version}
                               for ident, version in evaluator_versions.items()]}]})
    elif upgrades:
        members = dataset['benchmarks']
        changed = False
        for member in members:
            if member['dataset_id'] != BENCHMARK:
                continue
            for pin in member['evaluators']:
                upgrade = upgrades.get(pin['scorer_id'])
                if upgrade and pin['scorer_version'] == upgrade[0]:
                    pin['scorer_version'] = upgrade[1]
                    changed = True
        if changed:
            dataset = request(f'agent-v2/datasets/{DATASET}', {key: dataset[key] for key in
                ('name', 'target_type', 'benchmarks', 'revision') if key in dataset})
    return dataset


def configure_evaluation(upgrade_examples=False):
    ensure(f'environments/{ENVIRONMENT}', {'config': {'name': 'Refund SDK · Kubernetes',
        'modelId': 'none', 'guardrailId': 'none', 'cpuMillicores': 750, 'memoryMiB': 1024,
        'timeoutSeconds': 120}})
    dataset = seed_catalog(upgrade_examples)
    configured = {item['target_id'] for item in items('agent-v2/configurations') if item['target_type'] == 'agent'}
    for framework in FRAMEWORKS:
        target = 'refund-' + framework
        if target not in configured:
            request(f'agent-v2/configurations/{target}', {'target_type': 'agent', 'dataset_id': DATASET,
                'environment_id': ENVIRONMENT, 'environment_version': 1})
    return dataset


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        'Set EVAL_SEED_API to the platform URL and EVAL_DEFAULT_PROJECT_ID to the destination project. '
        'For token authentication, set EVAL_AUTH_MODE=token and EVAL_TRIGGER_TOKEN.'
    ))
    parser.add_argument('--register-targets', action='store_true', help='also register endpoints and runner settings')
    parser.add_argument('--run', choices=(*FRAMEWORKS, 'all'), help='register targets and run sample evaluations')
    parser.add_argument('--upgrade-examples', action='store_true', help='publish and bind newer refund example evaluators')
    args = parser.parse_args()
    if args.register_targets or args.run:
        register_targets()
        dataset = configure_evaluation(args.upgrade_examples)
        print(f'Registered three refund targets and dataset {dataset["id"]} in {PROJECT}')
    else:
        dataset = seed_catalog(args.upgrade_examples)
        print(f'{PROJECT}: dataset {dataset["id"]}')
    evaluators = [
        f'{pin["scorer_id"]} v{pin["scorer_version"]}'
        for benchmark in dataset['benchmarks'] if benchmark['dataset_id'] == BENCHMARK
        for pin in benchmark['evaluators']
    ]
    if evaluators:
        print(f'{BENCHMARK}: {", ".join(evaluators)}')
    if args.run:
        for framework in FRAMEWORKS if args.run == 'all' else (args.run,):
            run = request(f'agent-v2/datasets/{DATASET}/runs', {'dataset_revision': dataset['revision'],
                'target_id': 'refund-' + framework, 'target_version': 1,
                'environment_id': ENVIRONMENT, 'environment_version': 1}, idempotency=uuid4().hex)
            print(framework, run['id'], run.get('experiment_id', ''))


if __name__ == '__main__':
    main()
