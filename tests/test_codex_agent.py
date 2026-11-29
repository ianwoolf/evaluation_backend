import pytest
from fastapi.testclient import TestClient
from evaluation_backend.codex_agent import app, evidence
from evaluation_backend.agent_target import AgentResult, HttpAgentTarget


def test_observed_command_events_only():
    events = [
        {'type': 'item.started', 'item': {'id': 'tool1', 'type': 'command_execution'}},
        {'type': 'item.completed', 'item': {'id': 'tool1', 'type': 'command_execution',
         'command': 'cat orders.json', 'exit_code': 0, 'status': 'completed'}},
        {'type': 'turn.completed', 'usage': {'input_tokens': 10, 'output_tokens': 5}},
    ]
    result = evidence({'status': 'pending', 'answer': 'Refund pending.'}, events, '0.153.2')
    AgentResult.model_validate(result)
    assert len(result['tools_called']) == 1
    assert result['tools_called'][0]['name'] == 'codex.command_execution'
    assert result['tools_called'][0]['tool']['version'] == '0.153.2'
    assert evidence({'status': 'pending', 'answer': 'Pending'}, [], '0.153.2')['tools_called'] == []


def test_failed_turn_cannot_be_scored_as_success():
    with pytest.raises(ValueError, match='failed'):
        evidence({'status': 'pending', 'answer': 'Pending'}, [{'type': 'turn.failed'}], '0.153.2')


def test_adapter_rejects_unauthenticated_invocation(monkeypatch):
    monkeypatch.setenv('EVAL_CODEX_TOKEN', 'test-secret')
    response = TestClient(app).post('/invoke', json={'input': {'message': 'hello'}})
    assert response.status_code == 401


def test_http_agent_uses_configured_timeout(monkeypatch):
    monkeypatch.setenv('EVAL_AGENT_TIMEOUT_SECONDS', '180')
    import httpx
    def post(url, **kwargs):
        assert kwargs['timeout'] == 180
        return httpx.Response(200, json={'actual_output': 'ok'}, request=httpx.Request('POST', url))
    monkeypatch.setattr(httpx, 'post', post)
    assert HttpAgentTarget('http://example.test/invoke')({})['actual_output'] == 'ok'


def test_target_credentials_are_project_scoped_secret_references(monkeypatch):
    from evaluation_backend.agent_credentials import target_secret_env
    monkeypatch.setenv('EVAL_AGENT_TARGET_SECRETS', '{"individual":{"codex-refund":"codex-agent-token"}}')
    assert target_secret_env('other', 'codex-refund') == []
    assert target_secret_env('individual', 'other') == []
    assert target_secret_env('individual', 'codex-refund') == [{
        'name': 'EVAL_TARGET_TOKEN', 'valueFrom': {'secretKeyRef': {'name': 'codex-agent-token', 'key': 'token'}}}]


def test_failed_commands_do_not_count_as_success():
    result = evidence({'status': 'unknown', 'answer': 'Not found'}, [
        {'type': 'item.completed', 'item': {'id': 'bad', 'type': 'command_execution', 'exit_code': 1}}
    ], '0.153.2')
    assert result['final_state']['successful_tool_calls'] == 0
    assert result['tools_called'][0]['status'] == 'failed'


def test_missing_glm_key_never_falls_back_to_chatgpt(monkeypatch):
    from evaluation_backend.codex_agent import run_codex
    from fastapi import HTTPException
    monkeypatch.delenv('EVAL_CODEX_GLM_API_KEY', raising=False)
    with pytest.raises(HTTPException) as error:
        run_codex('Check order ORD-101')
    assert error.value.status_code == 503


def test_authenticated_invocation_passes_only_customer_input(monkeypatch):
    import evaluation_backend.codex_agent as adapter
    monkeypatch.setenv('EVAL_CODEX_TOKEN', 'test-secret')
    seen = []
    def run(message):
        seen.append(message)
        return evidence({'status': 'pending', 'answer': 'Pending'}, [], '0.153.2')
    monkeypatch.setattr(adapter, 'run_codex', run)
    client = TestClient(app)
    response = client.post('/invoke', headers={'Authorization': 'Bearer test-secret'},
                           json={'input': {'message': 'ORD-101'}})
    assert response.status_code == 200
    assert seen == ['ORD-101']
    response = client.post('/invoke', headers={'Authorization': 'Bearer test-secret'},
                           json={'input': {'message': 'ORD-101', 'status': 'pending'}})
    assert response.status_code == 422


def test_glm_fenced_json_is_parsed_but_wrong_schema_is_rejected():
    from evaluation_backend.codex_agent import parse_output
    assert parse_output('```json\n{"status":"pending","answer":"Pending."}\n```')['status'] == 'pending'
    with pytest.raises(ValueError):
        evidence(parse_output('```json\n{"order_id":"ORD-101","status":"pending"}\n```'), [], '0.153.2')


def test_managed_runtime_initializes_empty_codex_home(monkeypatch,tmp_path):
    import evaluation_backend.codex_agent as adapter
    home=tmp_path/'fresh-home'
    monkeypatch.setattr(adapter,'RUNTIME_CONFIG',{'files':{}})
    monkeypatch.setenv('CODEX_HOME',str(home))
    monkeypatch.setenv('EVAL_CODEX_GLM_API_KEY','test-key')
    def check(*args,**kwargs):
        assert home.is_dir()
        raise RuntimeError('directory initialized before CLI startup')
    monkeypatch.setattr(adapter.subprocess,'check_output',check)
    with pytest.raises(RuntimeError,match='initialized'):
        adapter.run_codex('hello')
