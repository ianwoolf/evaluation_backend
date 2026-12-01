import copy
import json
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from evaluation_backend.api import create_app
from evaluation_backend.runs import kube, PREFIX
from evaluation_backend.storage.service import get_service, EvaluationStorageService
from memory_storage import Memory
from test_uploads import SCHEMA


class Cluster:
    namespace = 'evaluation'
    jobs = '/jobs'
    def __init__(self):
        self.saved = {}
        self.created = 0
    def call(self, method, path, **kwargs):
        if method == 'POST':
            job = copy.deepcopy(kwargs['json'])
            job['metadata']['creationTimestamp'] = '2026-10-20T00:00:00Z'
            self.saved[job['metadata']['name']] = job
            self.created += 1
            return job
        if path == '/jobs':
            return {'items': list(self.saved.values())}
        if path.endswith('/pods'):
            return {'items': [{'metadata': {'name': 'worker-pod'}}]}
        if path.endswith('/log'):
            job = next(iter(self.saved.values()))
            return 'private unstructured log\n' + json.dumps({'evaluation_id': job['metadata']['labels']['experiment_id'], 'items': 6, 'url': 'http://internal:3000/project/p/datasets/d/runs/r'})
        if path.split('/')[-1] not in self.saved:
            raise HTTPException(404)
        return self.saved[path.split('/')[-1]]


@pytest.fixture
def setup(monkeypatch):
    binding = {'target_id': 'g', 'dataset_id': 'd', 'dataset_version': 1, 'environment_id': 'e', 'model_id': 'glm-dev', 'langfuse_dataset_id': 'real-d', 'langfuse_dataset_version': '2026-10-19T12:00:00Z'}
    monkeypatch.setenv('EVAL_TRIGGER_TOKEN', 'secret')
    monkeypatch.setenv('EVAL_GUARDRAIL_TOKEN', 'guardrail-test-token')
    monkeypatch.setenv('EVAL_WORKER_IMAGE', 'ianwoolf/evaluation-worker:test')
    monkeypatch.setenv('EVAL_PUBLIC_LANGFUSE_URL', 'http://localhost:3000')
    cluster = Cluster()
    app = create_app()
    memory = Memory()
    memory.put("datasets", "p", "d", {"versions": [SCHEMA]})
    memory.put('environments','p','e',{'id':'e','versions':[{'name':'Isolated','version':1,'cpuMillicores':750,'memoryMiB':768,'modelId':'glm-dev','guardrailId':'g','runner':{'concurrency':3}}]})
    memory.put('targets','p','g',{'id':'g','name':'Guardrail','kind':'GUARDRAIL','provider':'nemo guardrail','version':2,'definition':''})
    app.dependency_overrides[get_service] = lambda: EvaluationStorageService(memory)
    app.dependency_overrides[kube] = lambda: cluster
    body = {'name': 'Test', **{k: v for k, v in binding.items() if not k.startswith('langfuse')}, 'scoring_mode': 'mock', 'scorer_ids': ['mock-score'], 'snapshot': {}}
    headers = {'Authorization': 'Bearer secret', 'X-Project-ID': 'p', 'Idempotency-Key': 'test-1234567890123456'}
    return TestClient(app), cluster, body, headers


def test_auth_and_environment_model_validation(setup):
    client, cluster, body, headers = setup
    assert client.post('/api/v1/evaluations/runs', json=body).status_code == 401
    body['model_id'] = 'arbitrary'
    assert client.post('/api/v1/evaluations/runs', json=body, headers=headers).status_code == 422
    assert not cluster.created


def test_launch_idempotency_pinning_and_project_isolation(setup):
    client, cluster, body, headers = setup
    first = client.post('/api/v1/evaluations/runs', json=body, headers=headers)
    assert first.status_code == 200, first.text
    run = first.json()
    assert run['status'] == 'RUNNING'
    assert run['experiment_id'].startswith('exp-')
    assert client.post('/api/v1/evaluations/runs', json=body, headers=headers).json()['id'] == run['id']
    assert cluster.created == 1
    job = cluster.saved[run['id']]
    env = {e['name']: e['value'] for e in job['spec']['template']['spec']['containers'][0]['env'] if 'value' in e}
    assert job['spec']['ttlSecondsAfterFinished'] == 7200
    assert 'activeDeadlineSeconds' not in job['spec']
    assert job['spec']['parallelism'] == job['spec']['completions'] == 1
    assert env['EVAL_CONCURRENCY'] == '3'
    assert env['DATASET_ID'] == 'd'
    assert env['EVAL_DATASET_VERSION'] == '1'
    assert env['EVAL_RUN_INPUT_ID'] == run['experiment_id']
    from evaluation_backend.run_auth import verify_worker_token
    assert verify_worker_token(env['EVAL_STORAGE_TOKEN']) == {
        'project': headers['X-Project-ID'], 'evaluation': run['experiment_id'], 'expires': None,
    }
    assert env['EXPERIMENT_ID'] == env['EVALUATE_ID'] == run['experiment_id']
    assert job['spec']['template']['spec']['automountServiceAccountToken'] is False
    assert client.get('/api/v1/evaluations/runs/' + run['id'], headers={**headers, 'X-Project-ID': 'other'}).status_code == 404
    body['name'] = 'Changed'
    assert client.post('/api/v1/evaluations/runs', json=body, headers=headers).status_code == 409


def test_report_history_and_idempotency_survive_job_cleanup(setup):
    client, cluster, body, headers = setup
    endpoint = '/api/v1/evaluations/runs'
    run = client.post(endpoint, json=body, headers=headers).json()
    service = client.app.dependency_overrides[get_service]()
    service.storage.put('experiments', 'p', run['experiment_id'], {'status': 'COMPLETED', 'items': 6})
    del cluster.saved[run['id']]
    historical = client.get(endpoint + '/' + run['id'], headers=headers).json()
    assert historical['snapshot'] == run['snapshot']
    assert historical['status'] == 'COMPLETED'
    assert historical['completed'] == 6
    assert client.get(endpoint, headers=headers).json()['items'] == [historical]
    assert client.post(endpoint, json=body, headers=headers).json() == historical
    assert cluster.created == 1
    assert client.get(endpoint + '/' + run['id'], headers={**headers, 'X-Project-ID': 'other'}).status_code == 404


def test_completion_only_returns_structured_worker_summary(setup):
    client, cluster, body, headers = setup
    run = client.post('/api/v1/evaluations/runs', json=body, headers=headers).json()
    cluster.saved[run['id']]['status'] = {'conditions': [{'type': 'Complete', 'status': 'True'}]}
    result = client.get('/api/v1/evaluations/runs/' + run['id'], headers=headers).json()
    assert result['status'] == 'COMPLETED'
    assert result['completed'] == 0  # No persisted samples; do not trust stdout sample counts.
    assert 'report_url' not in result
    assert 'private' not in json.dumps(result)


def test_installed_scorers_not_silently_mocked(setup):
    client, cluster, body, headers = setup
    body['scoring_mode'] = 'installed'
    assert client.post('/api/v1/evaluations/runs', json=body, headers=headers).status_code == 422
    assert not cluster.created


def test_environment_resources_reach_pod_and_snapshot(setup):
    client, cluster, body, headers = setup
    body['resources'] = {'cpu_millicores': 750, 'memory_mib': 768}
    body['environment_version'] = 1
    response = client.post('/api/v1/evaluations/runs', json=body, headers=headers)
    assert response.status_code == 200, response.text
    run = response.json()
    resources = cluster.saved[run['id']]['spec']['template']['spec']['containers'][0]['resources']
    assert resources == {'requests': {'cpu': '750m', 'memory': '768Mi'}, 'limits': {'cpu': '750m', 'memory': '768Mi'}}
    assert run['snapshot']['environment']['version'] == 1
    assert run['snapshot']['environment']['cpuMillicores'] == 750
    assert run['snapshot']['environment']['memoryMiB'] == 768
    body['resources']['cpu_millicores'] = 1000
    assert client.post('/api/v1/evaluations/runs', json=body, headers=headers).status_code == 409


@pytest.mark.parametrize('resources', [
    {'cpu_millicores': 0, 'memory_mib': 128},
    {'cpu_millicores': 32001, 'memory_mib': 128},
    {'cpu_millicores': 0.5, 'memory_mib': 128},
    {'cpu_millicores': '500m', 'memory_mib': 128},
    {'cpu_millicores': True, 'memory_mib': 128},
    {'cpu_millicores': 500, 'memory_mib': 127},
    {'cpu_millicores': 500, 'memory_mib': 65537},
    {'cpu_millicores': 500, 'memory_mib': 256, 'privileged': True},
])
def test_invalid_environment_resources_never_create_job(setup, resources):
    client, cluster, body, headers = setup
    body['resources'] = resources
    assert client.post('/api/v1/evaluations/runs', json=body, headers=headers).status_code == 422
    assert cluster.created == 0


def test_run_uses_database_environment_and_trusted_target(setup):
    c,k,b,h=setup
    b['snapshot']={'target':{'provider':'f5','name':'forged'}}
    response=c.post('/api/v1/evaluations/runs',json=b,headers=h)
    assert response.status_code==200,response.text
    run=response.json();job=k.saved[run['id']]
    assert job['spec']['template']['spec']['containers'][0]['resources']['limits']=={'cpu':'750m','memory':'768Mi'}
    env={v['name']:v['value'] for v in job['spec']['template']['spec']['containers'][0]['env'] if 'value' in v}
    target=json.loads(env['EVAL_TARGET_SNAPSHOT'])
    environment=json.loads(env['EVAL_ENVIRONMENT_SNAPSHOT'])
    assert environment['id']=='e' and environment['version']==1
    assert environment['guardrailId']=='g' and env['EVAL_GUARDRAIL_ID']=='g'
    assert environment['modelId']=='glm-dev'
    assert environment['cpuMillicores']==750 and environment['memoryMiB']==768
    assert target['provider']=='nemo guardrail' and target['name']=='Guardrail'
    assert run['snapshot']['target']['provider']=='nemo guardrail'


def test_caller_cannot_override_persisted_resources(setup):
    c,k,b,h=setup
    b['resources']={'cpu_millicores':1000,'memory_mib':768}
    assert c.post('/api/v1/evaluations/runs',json=b,headers=h).status_code==422
    assert k.created==0


def test_agent_job_uses_project_configured_endpoint(setup, monkeypatch):
    client, cluster, body, headers = setup
    service = client.app.dependency_overrides[get_service]()
    service.storage.put('targets', 'p', 'agent', {'id': 'agent', 'name': 'Refund Agent', 'kind': 'AGENT', 'version': 1})
    body['target_id'] = 'agent'
    endpoint = '/api/v1/evaluations/runs'
    monkeypatch.setenv('EVAL_AGENT_TARGETS', '{"other":{"agent":"http://other.test/invoke"}}')
    assert client.post(endpoint, json=body, headers=headers).status_code == 422
    assert cluster.created == 0
    monkeypatch.setenv('EVAL_AGENT_TARGETS', '{"p":{"agent":"http://fixture.test/invoke"}}')
    response = client.post(endpoint, json=body, headers=headers)
    assert response.status_code == 200, response.text
    job = cluster.saved[response.json()['id']]
    env = {item['name']: item.get('value') for item in job['spec']['template']['spec']['containers'][0]['env']}
    assert env['EVAL_TARGET_MODE'] == 'agent'
    assert env['EVAL_TARGET_URL'] == 'http://fixture.test/invoke'


def test_legacy_guardrail_report_uses_saved_evidence_and_filters_samples(setup):
    client, _, _, headers = setup
    service = client.app.dependency_overrides[get_service]()
    context = {'id': 'report-old', 'target': {'id': 'g', 'kind': 'GUARDRAIL'},
               'execution_mode': 'legacy', 'dataset_id': 'd', 'dataset_version': 1,
               'total_samples': 2, 'guardrail_connection': {'provider': 'f5', 'id': 'scan'}}
    service.storage.put('run-contexts', 'p', 'report-old', context)
    service.storage.put('experiments', 'p', 'report-old', {'id': 'report-old', 'status': 'COMPLETED'})
    for index, outcome in enumerate(('blocked', 'cleared')):
        sample_id = f'old-{index}'
        service.storage.put('samples', 'p', json.dumps(['report-old', sample_id]), {
            'id': sample_id, 'sample_id': sample_id, 'evaluation_id': 'report-old', 'dataset_id': 'd',
            'status': 'PASS', 'reference': {'has_issue': True}, 'output': {'result': {'outcome': outcome}},
            'modelLatencyMs': 25, 'latencyMs': 900, 'scores': [],
        })
    root = '/api/v1/evaluations'
    result = client.get(root+'/reports/report-old?summary_only=true', headers=headers)
    assert result.status_code == 200, result.text
    report = result.json()
    assert report['overall']['TP'] == report['overall']['FN'] == 1
    assert report['overall']['latency']['p95_ms'] == 25
    assert report['dataset_results'][0]['label_distribution']['positive'] == 2
    items = client.get(root+'/experiments/report-old/samples?outcome=FN', headers=headers).json()['items']
    assert len(items) == 1 and items[0]['sample_id'] == 'old-1'
    assert 'http_status' not in items[0]['guardrail_result']
    assert 'guardrail_result' not in service.storage.get('samples', 'p', json.dumps(['report-old', 'old-1']))
