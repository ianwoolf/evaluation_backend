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


def test_debug_failure_retains_captured_requests_and_history(monkeypatch):
    import evaluation_backend.codex_agent as adapter
    from fastapi import HTTPException
    monkeypatch.setenv('EVAL_CODEX_TOKEN', 'test-secret')
    def fail(message, history, telemetry, trace_id):
        assert history == [{'role': 'user', 'content': 'first question'}]
        assert trace_id == 'a' * 32
        telemetry['requests'].append({'status_code': 429, 'request': {'api_key': 'private'}})
        raise HTTPException(502, 'Provider failed')
    monkeypatch.setattr(adapter, 'run_codex', fail)
    client = TestClient(app)
    payload = {'message': 'continue', 'history': [{'role': 'user', 'content': 'first question'}], 'trace_id': 'a' * 32}
    assert client.post('/debug/invoke', json=payload).status_code == 401
    response = client.post('/debug/invoke', json=payload, headers={'Authorization': 'Bearer test-secret'})
    assert response.status_code == 200
    assert response.json()['status'] == 'error'
    request = response.json()['telemetry']['requests'][0]
    assert request['status_code'] == 429 and request['request']['api_key'] == '[redacted]'


def test_raw_tool_output_is_included_in_evidence():
    result = evidence({'status': 'pending', 'answer': 'Pending'}, [
        {'type': 'item.completed', 'item': {'id': 'tool', 'type': 'command_execution',
            'command': 'cat orders.json', 'exit_code': 0, 'aggregated_output': '{"refund_status":"pending"}'}}
    ], '0.153.2')
    assert result['tools_called'][0]['result']['output'] == '{"refund_status":"pending"}'


def test_cli_stream_pairs_command_and_mcp_items_and_preserves_untimed_tools():
    import subprocess
    import sys
    from evaluation_backend.codex_agent import read_cli_events
    import json

    source = '''
import json, sys, time
sys.stdin.read()
def emit(event, ident, kind, **values):
    print(json.dumps({'type': event, 'item': {'id': ident, 'type': kind, **values}}), flush=True)
emit('item.started', 'cmd', 'command_execution')
emit('item.started', 'mcp', 'mcp_tool_call')
time.sleep(.04)
emit('item.completed', 'cmd', 'command_execution', exit_code=0, command='cat orders.json')
emit('item.completed', 'mcp', 'mcp_tool_call', server='orders', tool='lookup', status='completed')
emit('item.completed', 'search', 'web_search', query='fixture')
'''
    process = subprocess.Popen([sys.executable, '-u', '-c', source], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    stdout, stderr, timings = read_cli_events(process, 'fixture', 5)
    assert not stderr
    result = evidence({'status': 'pending', 'answer': 'Pending'}, [json.loads(line) for line in stdout.splitlines()],
                      '0.153.2', timings, 'a'*32, 'b'*16)
    AgentResult.model_validate(result)
    cmd, mcp, search = result['tools_called']
    assert cmd['duration_ms'] > 0 and mcp['duration_ms'] > 0
    assert mcp['name'] == 'orders.lookup'
    assert 'duration_ms' not in search and 'ended_at_unix_ns' in search
    assert {call['trace_id'] for call in (cmd, mcp, search)} == {'a'*32}
    assert {call['parent_span_id'] for call in (cmd, mcp, search)} == {'b'*16}
    assert len({call['span_id'] for call in (cmd, mcp, search)}) == 3


def test_invoke_propagates_valid_traceparent(monkeypatch):
    import evaluation_backend.codex_agent as adapter
    monkeypatch.setenv('EVAL_CODEX_TOKEN', 'test-secret')
    seen = []
    def execute(message, **context):
        seen.append(context)
        return {'actual_output': message}
    monkeypatch.setattr(adapter, 'run_codex', execute)
    response = TestClient(app).post('/invoke', json={'input': {'message': 'fixture'}},
        headers={'Authorization': 'Bearer test-secret', 'traceparent': f"00-{'a'*32}-{'b'*16}-01"})
    assert response.status_code == 200
    assert seen == [{'trace_id': 'a'*32, 'parent_span_id': 'b'*16}]
