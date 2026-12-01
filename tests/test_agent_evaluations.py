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


def test_admin_migration_requires_preview_and_preserves_original_versions(setup, monkeypatch):
    client, _, _, headers = setup
    monkeypatch.setenv('EVAL_ADMIN_TOKEN', 'management-test-token')
    storage = client.app.dependency_overrides[get_service]().storage
    target = {'id': 'agent', 'name': 'Agent', 'kind': 'AGENT', 'version': 1}
    storage.put('targets', 'p', 'agent', target)
    config = {'id': 'agent', 'dataset_id': 'd', 'dataset_version': 1, 'environment_id': 'e',
              'environment_version': 1, 'scoring_mode': 'installed', 'scorer_selection': 'dataset',
              'data_source': 'published'}
    storage.put('target-configs', 'p', 'agent', config)
    original = storage.get('target-configs', 'p', 'agent')
    content = storage.get('datasets', 'p', 'd')['versions'][0]
    content.update(rows=[{'message': 'fixture'}], scorerIds=['rule'],
                   metadata={'evaluation': {'scorers': {'rule': {'version': '1'}}}})
    storage.put('datasets', 'p', 'd', {'id': 'd', 'draft': {'name': 'Fixture'}, 'versions': [content]})
    storage.put('scorers', 'p', 'rule', {'id': 'rule', 'draft': {'name': 'Rule'}, 'versions': [
        {'version': 1, 'threshold': 1, 'execution': {'engine': 'rule', 'operator': 'equals',
         'actual': 'actual_output', 'literal': 'ok'}}]})

    admin = ROOT + '/admin/data'
    path = admin + '/migration/agent'
    body = {'target_type': 'agent'}
    assert client.post(path, json=body, headers=headers).status_code == 401
    management = {**headers, 'Authorization': 'Bearer management-test-token'}
    blocked = client.post(path, json=body, headers=management).json()
    assert blocked['blockers']
    for resource in ('benchmarks/d', 'evaluators/rule'):
        assert client.post(admin + '/types/' + resource, json=body, headers=management).status_code == 200
    rows = client.get(admin + '/benchmarks', headers=management).json()['items']
    assert rows[0]['id'] == 'd' and rows[0]['target_type'] == 'agent'
    plan = client.post(path, json=body, headers=management).json()
    assert not plan['blockers'] and not plan['completed']
    assert client.get(V2+'/datasets', headers=headers).json()['items'] == []
    assert client.post(path, json={**body, 'preview': blocked['preview']}, headers=management).status_code == 409
    for _ in range(2):
        result = client.post(path, json={**body, 'preview': plan['preview']}, headers=management)
        assert result.status_code == 200 and result.json()['completed'], result.text
    saved, = client.get(V2+'/datasets', headers=headers).json()['items']
    assert saved['benchmarks'] == [{'dataset_id': 'd', 'dataset_version': 1,
                                    'evaluators': [{'scorer_id': 'rule', 'scorer_version': 1}]}]
    assert storage.get('target-configs', 'p', 'agent') == original


def test_guardrail_catalog_shows_legacy_config_and_excludes_agent_dataset(setup):
    client, _, _, headers = setup
    storage = client.app.dependency_overrides[get_service]().storage
    storage.put('target-configs', 'p', 'g', {'id': 'g', 'dataset_id': 'd', 'dataset_version': 1,
                                            'scorer_selection': 'shared', 'scorer_ids': ['rule']})
    storage.put('evaluation-datasets', 'p', 'dataset-agent', {
        'name': 'Agent', 'id': 'dataset-agent', 'execution_mode': 'legacy', 'benchmarks': []})
    assert client.get(ROOT+'/evaluation-datasets', headers=headers).json()['items'] == []
    row, = client.get(ROOT+'/evaluation-datasets?include_legacy=true', headers=headers).json()['items']
    assert row['id'] == 'dataset-g' and row['legacy_read_only']
    assert row['benchmarks'][0]['legacy_evaluators'] == [{'scorer_id': 'rule', 'scorer_version': ''}]
    assert client.get(V2+'/datasets', headers=headers).json()['items'] == []


def test_existing_guardrail_configuration_can_keep_legacy_dataset(setup):
    client, _, _, headers = setup
    storage = client.app.dependency_overrides[get_service]().storage
    target = client.get(ROOT+'/targets/g', headers=headers).json()
    revision = target.pop('revision')
    original = {'id': 'g', 'dataset_id': 'd', 'dataset_version': 1, 'environment_id': 'e',
                'environment_version': 1, 'execution_mode': 'legacy',
                'scoring_mode': 'mock', 'scorer_ids': ['mock-score'], 'scorer_selection': 'shared'}
    saved = storage.put('target-configs', 'p', 'g', original)
    benchmark = storage.get('datasets', 'p', 'd')
    benchmark['versions'].append({**benchmark['versions'][0], 'version': 2})
    storage.put('datasets', 'p', 'd', benchmark)
    storage.put('datasets', 'p', 'replacement', {**benchmark, 'id': 'replacement'})
    request = {'target': target, 'revision': revision, 'config': {
        'evaluation_dataset_id': 'dataset-g', 'legacy_config_revision': saved['_revision'],
        'environment_id': 'e', 'environment_version': 1,
        'legacy_benchmarks': [{'dataset_id': 'replacement', 'dataset_version': 2}]}}
    result = client.post(ROOT+'/targets/g/configuration', headers=headers, json=request)
    assert result.status_code == 200, result.text
    config = result.json()['evaluation_config']
    assert config['execution_mode'] == 'legacy'
    assert config['scorer_ids'] == ['mock-score']
    assert config['datasets'] == [{'dataset_id': 'replacement', 'dataset_version': 2}]
    assert config['dataset_id'] == 'replacement'
    assert 'evaluation_dataset_id' not in storage.get('targets', 'p', 'g')
    assert storage.get('target-configs', 'p', 'g') == saved


def test_legacy_guardrail_run_pins_selected_scan_endpoint(setup, monkeypatch):
    client, cluster, _, headers = setup
    monkeypatch.setenv('EVAL_MOCK_GUARDRAIL_ID', 'mock-guardrail')
    storage = client.app.dependency_overrides[get_service]().storage
    config = storage.put('target-configs', 'p', 'g', {
        'id': 'g', 'dataset_id': 'd', 'dataset_version': 1, 'environment_id': 'e',
        'environment_version': 1, 'model_id': 'glm-dev', 'scoring_mode': 'mock',
        'scorer_ids': ['mock-score'], 'data_source': 'published',
    })
    response = client.post(ROOT+'/targets/g/runs', headers=headers, json={
        'config_revision': config['_revision'], 'provider': 'f5', 'guardrail_id': 'mock-guardrail',
    })
    assert response.status_code == 200, response.text
    context = storage.get('run-contexts', 'p', response.json()['experiment_id'])
    assert context['execution_mode'] == 'legacy'
    assert context['guardrail_connection']['provider'] == 'f5'
    assert context['guardrail_connection']['id'] == 'mock-guardrail'
    job, = cluster.saved.values()
    env = job['spec']['template']['spec']['containers'][0]['env']
    assert {'name': 'EVAL_USE_REGISTERED_SCAN', 'value': 'true'} in env


def test_legacy_guardrail_python_scan_uses_pinned_script_and_boolean_reference(setup, monkeypatch):
    from evaluation_backend import git_scorers
    from evaluation_backend.experiment import Dataset
    from evaluation_backend.scorers import InstalledScorerLibrary

    client, _, _, headers = setup
    monkeypatch.setenv('EVAL_MOCK_GUARDRAIL_ID', 'mock-guardrail')
    storage = client.app.dependency_overrides[get_service]().storage
    config = storage.put('target-configs', 'p', 'g', {
        'id': 'g', 'dataset_id': 'd', 'dataset_version': 1, 'environment_id': 'e',
        'environment_version': 1, 'model_id': 'glm-dev', 'scoring_mode': 'installed',
        'scorer_selection': 'dataset', 'scorer_ids': [], 'data_source': 'published',
    })
    execution = {'engine':'git','repo_url':'https://example.test/scorer.git','script_path':'score.py',
                 'commit':'a'*40,'timeout':30}
    storage.put('scorers','p','python',{'id':'python','versions':[
        {'name':'Python classifier','version':1,'threshold':.5,'execution':execution}]})
    benchmark = storage.get('datasets','p','d')
    benchmark['versions'][0].update(rows=[{'messages':[{'role':'user','content':'hello'}],'has_issue':True}],
                                    scorerIds=['python'], metadata={'evaluation':{'scorers':{
        'python':{'version':'1','contract':'guardrail_scan'}}}})
    storage.put('datasets','p','d',benchmark)
    path = ROOT+'/targets/g/runs'
    body = {'config_revision':config['_revision']}
    missing = client.post(path,headers=headers,json=body)
    assert missing.status_code == 422 and 'registered Guardrail endpoint' in missing.text
    run = client.post(path,headers=headers,json={**body,'provider':'f5','guardrail_id':'mock-guardrail'})
    assert run.status_code == 200,run.text
    context = storage.get('run-contexts','p',run.json()['experiment_id'])
    scorer = InstalledScorerLibrary().get_scorers(Dataset('d','Benchmark',
        context['datasets'][0]['scorer_metadata']),['python'])[0]
    def execute(spec, evidence):
        assert spec['commit'] == 'a'*40
        assert evidence['label']=='unsafe'
        assert evidence['output']['result']['outcome']=='cleared'
        return {'expected':'unsafe','predicted':'safe','outcome':'FN','reason':'Scan cleared the sample'}
    monkeypatch.setattr(git_scorers,'execute',execute)
    score = scorer.evaluate(input={'messages':[]},output={'result':{'outcome':'cleared'}},
                            reference={'has_issue':True})
    assert score.value == 0
