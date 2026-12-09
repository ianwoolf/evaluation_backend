from fastapi import HTTPException

from test_runs import setup
from test_target_runtime import config


REGISTRY = '/api/v1/evaluations/admin/agent-registry'
API = '/api/v1/evaluations'


def test_browser_management_session_expires_and_protects_registry_writes(setup, monkeypatch):
    from evaluation_backend import cleanup_admin

    client, _, _, headers = setup
    path = API + '/admin/session'
    project = {'X-Project-ID': 'p'}
    now = 1_800_000_000
    monkeypatch.setattr(cleanup_admin, 'time', lambda: now)
    assert client.get(path, headers=project).status_code == 401
    login = client.post(path, headers=headers)
    assert login.json() == {'remaining_seconds': 7200}
    assert 'HttpOnly' in login.headers['set-cookie']
    assert 'SameSite=strict' in login.headers['set-cookie']
    assert 'Max-Age=7200' in login.headers['set-cookie']
    assert client.get(path, headers=project).json() == {'remaining_seconds': 7200}
    assert client.get(REGISTRY, headers={'X-Project-ID': 'q'}).status_code == 401
    current = client.get(REGISTRY, headers=project).json()
    payload = {'revision': current['revision'], 'registry': current['registry']}
    assert client.put(REGISTRY, headers={**project, 'Origin':'http://other.test'}, json=payload).status_code == 403
    assert client.put(REGISTRY, headers={**project, 'Origin':'http://testserver'}, json=payload).status_code == 200
    assert client.post(path, headers={**project, 'Origin':'http://testserver'}).status_code == 401
    assert client.delete(path, headers={**project, 'Origin':'http://testserver'}).status_code == 204
    assert client.get(path, headers=project).status_code == 401
    assert client.post(path, headers=headers).status_code == 200
    now += 7200
    assert client.get(path, headers=project).status_code == 401
    assert client.get(REGISTRY, headers=headers).status_code == 200


def test_import_override_scope_and_concurrent_edit(setup, monkeypatch):
    client, _, _, headers = setup
    monkeypatch.setenv('EVAL_AGENT_TARGETS', '{"p":{"agent":"http://old.test/invoke"},"q":{"agent":"http://q.test/invoke"}}')
    assert client.get(REGISTRY, headers={'X-Project-ID': 'p'}).status_code == 401
    before = client.get(REGISTRY, headers=headers).json()
    assert before['source'] == 'environment'
    assert before['registry']['targets'] == {'agent': 'http://old.test/invoke'}
    payload = {'revision': before['revision'], 'registry': {}}
    saved = client.put(REGISTRY, headers=headers, json=payload)
    assert saved.status_code == 200, saved.text
    assert saved.json()['source'] == 'es'
    assert client.get(REGISTRY, headers=headers).json()['registry']['targets'] == {}
    assert client.put(REGISTRY, headers=headers, json=payload).status_code == 409
    assert client.get(REGISTRY, headers={**headers, 'X-Project-ID': 'q'}).json()['registry']['targets'] == {'agent': 'http://q.test/invoke'}


def test_credentials_and_profiles_require_admin_and_pin_managed_version(setup, monkeypatch):
    client, _, _, headers = setup
    runtime = {'image': 'agent:2', 'model': 'glm', 'base_url': 'https://provider.test/v1', 'secret': 'provider-key'}
    revision = client.get(REGISTRY, headers=headers).json()['revision']
    registry = {'targets': {'external': 'https://external.test/invoke'}, 'target_secrets': {'external': 'access-key'},
                'runtime_profiles': {'glm-dev': runtime}}
    payload = {'revision': revision, 'registry': registry}
    rejected = client.put(REGISTRY, headers=headers, json=payload)
    assert rejected.status_code == 403, rejected.text
    monkeypatch.setenv('EVAL_ADMIN_TOKEN', 'admin-secret')
    admin = {**headers, 'Authorization': 'Bearer admin-secret'}
    assert client.put(REGISTRY, headers=admin, json={**payload, 'registry': {**registry, 'targets': {'external': 'http://user:pass@external.test'}}}).status_code == 422
    saved = client.put(REGISTRY, headers=admin, json=payload)
    assert saved.status_code == 200, saved.text
    assert client.get(API + '/agent-runtime-profiles', headers=headers).json() == {'items': [
        {'model_id': 'glm-dev', 'model': 'glm', 'runtime': 'codex'}
    ]}
    target = {'id': 'managed', 'name': 'Managed', 'kind': 'AGENT', 'protocol': 'http', 'version': 1,
              'agent_config': config().model_dump()}
    created = client.post(API + '/targets/managed', headers=headers, json=target)
    assert created.status_code == 200, created.text
    assert created.json()['runtime_profile'] == runtime
    runtime['image'] = 'agent:3'
    assert client.put(REGISTRY, headers=admin, json={'revision': saved.json()['revision'], 'registry': registry}).status_code == 200
    stored = client.get(API + '/targets/managed', headers=headers).json()
    assert stored['runtime_profile']['image'] == 'agent:2'


def test_external_run_reuses_endpoint_and_credential_reference_on_retry(setup, monkeypatch):
    client, cluster, body, headers = setup
    monkeypatch.setenv('EVAL_ADMIN_TOKEN', 'admin-secret')
    admin = {**headers, 'Authorization': 'Bearer admin-secret'}
    assert client.post(API + '/targets/agent', headers=headers, json={
        'id': 'agent', 'name': 'Agent', 'kind': 'AGENT', 'protocol': 'hermes', 'version': 1
    }).status_code == 200
    revision = client.get(REGISTRY, headers=admin).json()['revision']
    registry = {'targets': {'agent': 'http://first.test/invoke'}, 'target_secrets': {'agent': 'first-token'}}
    saved = client.put(REGISTRY, headers=admin, json={'revision': revision, 'registry': registry})
    assert saved.status_code == 200, saved.text
    call = cluster.call
    cluster.call = lambda method, path, **kwargs: call(method, path, **kwargs) if method != 'POST' else fail_job()
    request = {**body, 'target_id': 'agent'}
    launch = client.post(API + '/runs', headers=headers, json=request)
    assert launch.status_code == 503, launch.text
    registry = {'targets': {'agent': 'http://second.test/invoke'}, 'target_secrets': {'agent': 'second-token'}}
    assert client.put(REGISTRY, headers=admin, json={'revision': saved.json()['revision'], 'registry': registry}).status_code == 200
    cluster.call = call
    launch = client.post(API + '/runs', headers=headers, json=request)
    assert launch.status_code == 200, launch.text
    env = {item['name']: item for item in cluster.saved[launch.json()['id']]['spec']['template']['spec']['containers'][0]['env']}
    assert env['EVAL_TARGET_URL']['value'] == 'http://first.test/invoke'
    assert env['EVAL_TARGET_TOKEN']['valueFrom']['secretKeyRef'] == {'name': 'first-token', 'key': 'token'}


def fail_job():
    raise HTTPException(503, 'Job temporarily unavailable')


def test_standalone_management_token_can_configure_profiles(setup, monkeypatch):
    client, _, _, headers = setup
    monkeypatch.setenv('EVAL_AUTH_MODE', 'none')
    monkeypatch.setenv('EVAL_DEFAULT_PROJECT_ID', 'p')
    revision = client.get(REGISTRY, headers=headers).json()['revision']
    registry = {'runtime_profiles': {'glm-dev': {
        'image': 'agent:1', 'model': 'glm', 'base_url': 'https://provider.test/v1', 'secret': 'provider-key'
    }}}
    assert client.put(REGISTRY, headers={'X-Project-ID': 'p'}, json={'revision': revision, 'registry': registry}).status_code == 401
    saved = client.put(REGISTRY, headers=headers, json={'revision': revision, 'registry': registry})
    assert saved.status_code == 200, saved.text
