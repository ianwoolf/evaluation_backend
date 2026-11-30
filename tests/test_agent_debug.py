import base64
import httpx
import pytest
from test_runs import setup
from test_target_runtime import config
from evaluation_backend.storage.service import get_service


def prepare(setup, monkeypatch):
    import evaluation_backend.agent_debug as debug
    client, cluster, _, headers = setup
    service = client.app.dependency_overrides[get_service]()
    service.storage.put('targets', 'p', 'agent', {'id': 'agent', 'version': 3,
        'agent_config': config().model_dump(), 'runtime_profile': {'access_secret': 'agent-access'}})
    monkeypatch.setattr(debug, 'managed_endpoint', lambda *args: 'http://agent:8003/invoke')
    cluster.call = lambda *args, **kwargs: {'data': {'token': base64.b64encode(b'access-test').decode()}}
    seen = []
    class Agent:
        def __init__(self, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def post(self, url, **kwargs):
            seen.append(kwargs['json'])
            return httpx.Response(200, request=httpx.Request('POST', url), json={
                'status': 'completed', 'result': {'actual_output': {'answer': 'Pending'},
                    'tools_called': [{'name': 'shell', 'result': {'output': 'pending'}}]},
                'telemetry': {'requests': [{'request': {'body': {'model': 'glm'}}}],
                              'events': [{'type': 'turn.completed'}]}})
    monkeypatch.setattr(debug.httpx, 'Client', Agent)
    return client, headers, service, seen


def test_history_and_trace_survive_reload_and_are_project_target_scoped(setup, monkeypatch):
    client, headers, service, seen = prepare(setup, monkeypatch)
    root = '/api/v1/evaluations/targets/agent/debug/conversations'
    chat = client.post(root, headers=headers, json={}).json()
    path = root + '/' + chat['id']
    first = client.post(path + '/messages', headers=headers, json={'message': 'ORD-101'})
    assert first.status_code == 200, first.text
    assert seen[0]['history'] == []
    second = client.post(path + '/messages', headers=headers, json={'message': 'What does that mean?'})
    assert second.status_code == 200, second.text
    assert seen[1]['history'] == [{'role': 'user', 'content': 'ORD-101'}, {'role': 'assistant', 'content': 'Pending'}]
    loaded = client.get(path, headers=headers).json()
    assert len(loaded['data']['turns']) == 2
    turn = loaded['data']['turns'][0]
    detail = client.get(path + '/turns/' + turn['id'], headers=headers).json()['data']
    assert detail['trace_id'] == seen[0]['trace_id'] == turn['trace_id']
    assert detail['telemetry']['requests'][0]['request']['body']['model'] == 'glm'
    assert detail['result']['tools_called'][0]['result']['output'] == 'pending'
    assert client.get(root, headers=headers).json()['total'] == 1
    assert client.get(path, headers={**headers, 'X-Project-ID': 'other'}).status_code == 404
    service.storage.put('targets', 'p', 'other', {'id': 'other', 'version': 3})
    assert client.get(path.replace('/agent/', '/other/'), headers=headers).status_code == 404
    assert client.get(path + '/turns/unrelated', headers=headers).status_code == 404


def test_pending_turn_and_changed_version_cannot_be_replayed(setup, monkeypatch):
    client, headers, service, seen = prepare(setup, monkeypatch)
    root = '/api/v1/evaluations/targets/agent/debug/conversations'
    doc = client.post(root, headers=headers, json={}).json()
    path = root + '/' + doc['id']
    stored = service.storage.get('traces', 'p', doc['id'])
    stored['data']['turns'] = [{'id': 'pending', 'status': 'running', 'deadline': '2099-01-01T00:00:00+00:00'}]
    service.storage.put('traces', 'p', doc['id'], stored)
    assert client.post(path + '/messages', headers=headers, json={'message': 'hello'}).status_code == 409
    t = service.storage.get('targets', 'p', 'agent')
    service.storage.put('targets', 'p', 'agent', {**t, 'version': 4})
    assert client.post(path + '/messages', headers=headers, json={'message': 'hello'}).status_code == 409
    assert not seen


def test_omit_policy_applies_to_chat_and_raw_requests(setup, monkeypatch):
    client, headers, service, seen = prepare(setup, monkeypatch)
    monkeypatch.setenv('EVAL_CONTENT_POLICY', '{"input":"omit","response":"omit"}')
    root = '/api/v1/evaluations/targets/agent/debug/conversations'
    doc = client.post(root, headers=headers, json={'title': 'Secret input'}).json()
    path = root + '/' + doc['id']
    response = client.post(path + '/messages', headers=headers, json={'message': 'ORD-101'})
    turn = response.json()['data']['turns'][0]
    assert turn['message'] == turn['answer'] == ''
    trace = client.get(path + '/turns/' + turn['id'], headers=headers).json()
    assert trace['data']['content_omitted']
    assert 'telemetry' not in trace['data']


def test_transport_error_is_persisted_and_does_not_poison_next_turn(setup, monkeypatch):
    client, headers, service, seen = prepare(setup, monkeypatch)
    import evaluation_backend.agent_debug as debug
    def fail(*args, **kwargs): raise httpx.ConnectError('private details')
    monkeypatch.setattr(debug.httpx.Client, 'post', fail)
    root = '/api/v1/evaluations/targets/agent/debug/conversations'
    doc = client.post(root, headers=headers, json={}).json()
    path = root + '/' + doc['id']
    for _ in range(2):
        reply = client.post(path + '/messages', headers=headers, json={'message': 'hello'})
        assert reply.status_code == 200
        assert reply.json()['data']['turns'][-1]['status'] == 'error'
        assert 'private details' not in reply.text
    assert len(client.get(path, headers=headers).json()['data']['turns']) == 2
