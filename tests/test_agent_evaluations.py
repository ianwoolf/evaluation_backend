from evaluation_backend.storage.service import get_service
from test_runs import setup


ROOT = '/api/v1/evaluations'
V2 = ROOT + '/agent-v2'


def test_agent_v2_saves_and_runs_all_benchmarks_without_changing_v1(setup, monkeypatch):
    client, cluster, _, headers = setup
    storage = client.app.dependency_overrides[get_service]().storage
    target = {'id': 'agent', 'name': 'Agent', 'kind': 'AGENT', 'protocol': 'http', 'version': 2}
    storage.put('targets', 'p', 'agent', target)
    before = storage.get('targets', 'p', 'agent')
    content = storage.get('datasets', 'p', 'd')['versions'][0]
    content = {**content, 'evaluation_type': 'generic', 'scorerIds': [], 'rows': [{'message': 'fixture'}]}
    for ident in ('d', 'd2'):
        storage.put('datasets', 'p', ident, {'id': ident, 'versions': [content]})
    rule = {'version': 1, 'name': 'Answer', 'threshold': 1.0,
            'execution': {'engine': 'rule', 'operator': 'equals', 'actual': 'actual_output', 'literal': 'ok'}}
    script = {'version': 2, 'name': 'Script', 'threshold': 0.8, 'repoUrl': 'https://example.test/scorers.git',
              'scriptPath': 'score.py', 'commit': 'a'*40}
    storage.put('scorers', 'p', 'rule', {'id': 'rule', 'versions': [rule]})
    storage.put('scorers', 'p', 'script', {'id': 'script', 'versions': [script]})
    monkeypatch.setenv('EVAL_AGENT_TARGETS', '{"p":{"agent":"http://agent.example.test/invoke"}}')
    catalog = client.get(V2 + '/catalog/evaluators', headers=headers).json()['items']
    assert catalog[1]['versions'][0] == {'name': 'Script', 'version': 2, 'engine': 'git', 'unavailable': None}
    body = {'name': 'Agent suite', 'benchmarks': [
        {'dataset_id': 'd', 'dataset_version': 1, 'evaluators': [{'scorer_id': 'rule', 'scorer_version': 1}]},
        {'dataset_id': 'd2', 'dataset_version': 1, 'evaluators': [{'scorer_id': 'script', 'scorer_version': 2}]},
    ]}
    saved = client.post(V2 + '/datasets/suite', headers=headers, json=body)
    assert saved.status_code == 200, saved.text
    config_body = {'target_type': 'agent', 'dataset_id': 'suite', 'environment_id': 'e', 'environment_version': 1}
    config_path = V2 + '/configurations/agent'
    assert client.post(V2 + '/configurations/g', headers=headers, json=config_body).status_code == 422
    assert client.post(config_path, headers=headers, json={**config_body, 'target_type': 'workflow'}).status_code == 422
    assert client.post(config_path, headers=headers, json={**config_body, 'environment_version': 99}).status_code == 404
    config = client.post(config_path, headers=headers, json=config_body)
    assert config.status_code == 200, config.text
    config = config.json()
    assert config['target_id'] == 'agent'
    assert client.post(config_path, headers=headers, json=config_body).status_code == 409
    updated = client.post(config_path, headers=headers, json={**config_body, 'revision': config['revision']})
    assert updated.status_code == 200, updated.text
    assert client.get(V2 + '/configurations', headers=headers).json()['items'] == [updated.json()]
    assert client.get(V2 + '/configurations', headers={**headers, 'X-Project-ID': 'other'}).json()['items'] == []
    assert cluster.created == 0
    assert client.get(ROOT + '/evaluation-datasets', headers=headers).json()['items'] == []
    assert client.get(V2 + '/datasets', headers={**headers, 'X-Project-ID': 'other'}).json()['items'] == []
    run_body = {'dataset_revision': saved.json()['revision'], 'target_id': 'agent', 'target_version': 2,
                'environment_id': 'e', 'environment_version': 1}
    path = V2 + '/datasets/suite/runs'
    assert client.post(path, headers=headers, json={**run_body, 'target_version': 1}).status_code == 409
    assert client.post(path, headers=headers, json={**run_body, 'target_id': 'g'}).status_code == 422
    assert cluster.created == 0
    run = client.post(path, headers=headers, json=run_body)
    assert run.status_code == 200, run.text
    context = storage.get('run-contexts', 'p', run.json()['experiment_id'])
    assert [(d['dataset_id'], d['scorer_ids']) for d in context['datasets']] == [('d', ['rule']), ('d2', ['script'])]
    assert context['datasets'][1]['scorer_metadata']['evaluation']['scorers']['script']['execution']['commit'] == 'a'*40
    run_input = client.get(ROOT + '/run-input/' + run.json()['experiment_id'], headers=headers)
    assert run_input.status_code == 200, run_input.text
    assert [dataset['scorer_ids'] for dataset in run_input.json()['datasets']] == [['rule'], ['script']]
    assert run.json()['concurrency'] == 1
    assert client.post(path, headers=headers, json=run_body).json()['id'] == run.json()['id']
    assert cluster.created == 1
    assert storage.get('targets', 'p', 'agent') == before


def test_agent_v2_lists_unpinned_scripts_but_never_runs_them(setup):
    client, _, _, headers = setup
    storage = client.app.dependency_overrides[get_service]().storage
    content = storage.get('datasets', 'p', 'd')['versions'][0]
    storage.put('datasets', 'p', 'd', {'id': 'd', 'versions': [{**content, 'rows': [{'message': 'fixture'}]}]})
    storage.put('scorers', 'p', 'old', {'id': 'old', 'versions': [
        {'name': 'Old script', 'version': 1, 'repoUrl': 'https://example.test/scorers.git', 'scriptPath': 'score.py'},
    ]})
    entry = client.get(V2 + '/catalog/evaluators', headers=headers).json()['items'][0]['versions'][0]
    assert entry['engine'] == 'git' and 'pinned commit' in entry['unavailable']
    response = client.post(V2 + '/datasets/suite', headers=headers, json={'name': 'Suite', 'benchmarks': [
        {'dataset_id': 'd', 'dataset_version': 1, 'evaluators': [{'scorer_id': 'old', 'scorer_version': 1}]},
    ]})
    assert response.status_code == 422 and 'pinned Git commit' in response.json()['detail']


def test_workflow_types_are_project_scoped_and_validate_dataset_members(setup):
    client, _, _, headers = setup
    storage = client.app.dependency_overrides[get_service]().storage
    content = storage.get('datasets', 'p', 'd')['versions'][0]
    storage.put('datasets', 'p', 'd', {'id': 'd', 'versions': [{**content, 'rows': [{'message': 'fixture'}]}]})
    storage.put('datasets', 'p', 'scan', {'id': 'scan', 'versions': [{**content, 'evaluation_type': 'guardrail'}]})
    storage.put('scorers', 'p', 'rule', {'id': 'rule', 'versions': [{'version': 1, 'name': 'Rule', 'threshold': 1,
        'execution': {'engine': 'rule', 'operator': 'equals', 'actual': 'actual_output', 'literal': 'ok'}}]})
    body = {'name': 'Workflow suite', 'target_type': 'workflow', 'benchmarks': [
        {'dataset_id': 'd', 'dataset_version': 1, 'evaluators': [{'scorer_id': 'rule', 'scorer_version': 1}]},
    ]}
    assert client.post(V2 + '/datasets/suite', headers=headers, json=body).status_code == 422
    assert client.post(V2 + '/target-types/benchmarks/scan', headers=headers, json={'target_type':'workflow'}).status_code == 422
    for path in ('benchmarks/d', 'evaluators/rule'):
        tag = client.post(V2 + '/target-types/' + path, headers=headers, json={'target_type': 'workflow'})
        assert tag.status_code == 200, tag.text
    saved = client.post(V2 + '/datasets/suite', headers=headers, json=body)
    assert saved.status_code == 200, saved.text
    assert saved.json()['target_type'] == 'workflow'
    assert client.get(V2 + '/target-types', headers={**headers, 'X-Project-ID': 'other'}).json()['items'] == []
    assert 'target_type' not in storage.get('datasets', 'p', 'd')
