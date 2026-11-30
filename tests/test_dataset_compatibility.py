from test_runs import setup
from evaluation_backend.storage.service import get_service

ROOT = '/api/v1/evaluations'


def seed(setup, embedded=True):
    c, k, body, h = setup
    s = c.app.dependency_overrides[get_service]()
    d = s.storage.get('datasets', 'p', 'd')
    d['versions'][0].update(scorerIds=['rule', 'judge'], metadata={'evaluation': {'scorers': {
        'rule': {'version': '1'}, 'judge': {'version': '2'}}}})
    s.storage.put('datasets', 'p', 'd', d)
    config = dict(dataset_id='d', dataset_version=1, environment_id='e', environment_version=1,
                  scoring_mode='installed', scorer_selection='dataset', data_source='published')
    t = s.storage.get('targets', 'p', 'g')
    if embedded:
        t['evaluation_config'] = config
        s.storage.put('targets', 'p', 'g', t)
    else:
        s.storage.put('target-configs', 'p', 'g', config)
    return c, s, h


def test_embedded_legacy_dataset_exposes_all_evaluators_without_mutation(setup):
    c, s, h = seed(setup)
    before = s.storage.get('targets', 'p', 'g')
    items = c.get(ROOT+'/evaluation-datasets', headers=h).json()['items']
    assert len(items) == 1
    dataset = items[0]
    assert dataset['execution_mode'] == 'legacy'
    assert dataset['benchmarks'][0]['evaluators'] == [
        {'scorer_id': 'rule', 'scorer_version': 1}, {'scorer_id': 'judge', 'scorer_version': 2}]
    target = c.get(ROOT+'/targets/g', headers=h).json()
    assert target['evaluation_dataset'] == dataset
    assert c.get(ROOT+'/evaluation-datasets/dataset-g', headers=h).json() == dataset
    assert target['evaluation_config']['scorer_selection'] == 'dataset'
    assert s.storage.get('targets', 'p', 'g') == before


def test_separate_legacy_config_is_visible_but_archived_targets_are_not(setup):
    c, s, h = seed(setup, embedded=False)
    target = c.get(ROOT+'/targets/g', headers=h).json()
    assert target['evaluation_dataset']['id'] == 'dataset-g'
    assert target['evaluation_config']['dataset_id'] == 'd'
    assert len(c.get(ROOT+'/evaluation-datasets', headers=h).json()['items']) == 1
    s.archive('p', 'targets', 'g')
    assert c.get(ROOT+'/evaluation-datasets', headers=h).json()['items'] == []


def test_shared_evaluator_selection_survives_dataset_adaptation(setup):
    c, s, h = seed(setup)
    t = s.storage.get('targets', 'p', 'g')
    t['evaluation_config'].update(scorer_selection='shared', scorer_ids=['judge'])
    s.storage.put('targets', 'p', 'g', t)
    dataset = c.get(ROOT+'/evaluation-datasets', headers=h).json()['items'][0]
    assert dataset['benchmarks'][0]['evaluators'] == [{'scorer_id':'judge','scorer_version':2}]
    config = c.get(ROOT+'/targets/g/config', headers=h).json()
    assert config['scorer_ids'] == ['judge']


def test_standard_dataset_save_and_configuration_keep_all_pins(setup, monkeypatch):
    c, s, h = seed(setup)
    monkeypatch.setenv('EVAL_SCORING_ENABLED', 'false')
    dataset = c.get(ROOT+'/evaluation-datasets', headers=h).json()['items'][0]
    response = c.post(ROOT+'/evaluation-datasets/dataset-standard', headers=h, json={
        'name':'Reusable suite', 'execution_mode':'legacy', 'scorer_selection':'dataset',
        'benchmarks':[{'benchmark_id':'d','benchmark_version':1}]})
    assert response.status_code == 200, response.text
    assert len(response.json()['benchmarks'][0]['evaluators']) == 2
    target = c.get(ROOT+'/targets/g',headers=h).json()
    definition = {key:target[key] for key in ('id','name','kind','provider','version','definition')}
    response = c.post(ROOT+'/targets/g/configuration',headers=h,json={
        'target':definition,'revision':target['revision'],
        'config':{'evaluation_dataset_id':'dataset-standard','environment_id':'e','environment_version':1}})
    assert response.status_code == 200, response.text
    assert response.json()['evaluation_dataset']['id'] == 'dataset-standard'
    config = c.get(ROOT+'/targets/g/config',headers=h).json()
    assert config['execution_mode'] == 'legacy'
    assert config['scorer_selection'] == 'dataset'
    assert config['dataset_id'] == 'd'
    assert config['guardrail_bindings'] is None
    assert len(c.get(ROOT+'/evaluation-datasets',headers=h).json()['items']) == 1


def test_restore_plan_only_recovers_active_evaluation_dependencies(setup):
    import runpy
    from pathlib import Path
    c, s, h = seed(setup, embedded=False)
    for ident in ('rule', 'judge', 'unrelated'):
        s.storage.put('scorers','p',ident,{'id':ident})
        s.archive('p','scorers',ident)
    s.archive('p','datasets','d')
    plan = runpy.run_path(str(Path(__file__).parents[1]/'scripts/restore_evaluation_dependencies.py'))['restore_plan']
    assert plan(s,'p') == [('datasets','d'),('scorers','judge'),('scorers','rule')]
    assert s.is_archived('p','datasets','d')


def test_seeded_evaluators_use_declared_defaults_and_preserve_explicit_disable(setup):
    c, k, body, h = setup
    s = c.app.dependency_overrides[get_service]()
    s.storage.put('scorers','p','seeded',{'id':'seeded','draft':{},'versions':[]})
    s.storage.put('scorers','p','off',{'id':'off','enabled':False,'draft':{},'versions':[]})
    items = {s['id']:s for s in c.get(ROOT+'/scorers',headers=h).json()['items']}
    assert items['seeded']['enabled'] is True
    assert items['seeded']['source'] == 'CUSTOM'
    assert items['off']['enabled'] is False
    assert c.get(ROOT+'/scorers/seeded',headers=h).json()['enabled'] is True
