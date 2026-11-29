import httpx
import pytest
from fastapi.testclient import TestClient

from evaluation_backend.agent_demo import app
from evaluation_backend.agent_target import AgentResult, HttpAgentTarget, record_identities
from evaluation_backend.content_policy import ContentPolicy
from evaluation_backend.k8s_job import build_job, configure_openshell


@pytest.mark.parametrize('protocol,path', [
    ('http', '/invoke'), ('hermes', '/v1/chat/completions'), ('a2a', '/a2a'),
])
def test_agent_adapters_against_documented_demo(monkeypatch, protocol, path):
    fixture = TestClient(app)

    def post(url, *, json, headers, timeout):
        return fixture.post(url.path, json=json, headers=headers)

    monkeypatch.setattr(httpx, 'post', post)
    result = HttpAgentTarget('http://fixture.test' + path, protocol=protocol)({'message': 'Check pending refund'})
    assert result['actual_output'] == ('pending' if protocol == 'hermes' else {'status': 'pending'})
    if protocol != 'hermes':
        assert result['tools_called'][0]['mcp']['version'] == '1.0.0'
    else:
        assert 'tools_called' not in result


def test_versioned_evidence_rejects_unknown_tool_and_survives_content_omission(monkeypatch):
    identity = {'kind': 'tool', 'id': 'lookup', 'version': '1.0.0'}
    with pytest.raises(ValueError, match='undeclared'):
        AgentResult(actual_output={}, tools_called=[{'tool': identity, 'call_id': 'call-1'}], components=[])
    output = {'components': [identity]}
    trace = []
    record_identities(output, 'sample-1', trace)
    sample = ContentPolicy(response='omit').sample({'output': output, 'trace': trace})
    assert sample['output'] == {}
    assert sample['trace'][0]['component'] == identity
    assert sample['trace'][0]['provenance'] == 'observed'


def test_openshell_configuration_keeps_sandbox_and_launcher_separate(monkeypatch):
    monkeypatch.setenv('EVAL_OPENSHELL_RUNNER_IMAGE', 'runner:test')
    monkeypatch.setenv('EVAL_OPENSHELL_K8S_GATEWAY', 'local')
    job = configure_openshell(build_job('dataset', 'none', ['score'], image='sandbox:test'), guardrail=True)
    pod = job['spec']['template']['spec']
    runner = pod['containers'][0]
    env = {item['name']: item.get('value') for item in runner['env']}
    assert runner['image'] == 'runner:test'
    assert runner['command'][-1] == 'evaluation_backend.openshell_runner'
    assert env['EVAL_WORKER_IMAGE'] == 'sandbox:test'
    assert env['EVAL_WORKLOAD'] == 'guardrail'
    assert pod['automountServiceAccountToken'] is False


def test_a2a_polling_keeps_task_identity_and_reads_terminal_artifact(monkeypatch):
    calls = []

    def post(url, *, json, headers, timeout):
        method = json['method']
        calls.append(method)
        if method == 'message/send':
            result = {'kind': 'task', 'id': 'task-1', 'status': {'state': 'working'}}
        else:
            assert json['params']['id'] == 'task-1'
            result = {'kind': 'task', 'id': 'task-1', 'status': {'state': 'completed'},
                      'artifacts': [{'parts': [{'kind': 'text', 'text': 'Done'}]}]}
        request = httpx.Request('POST', url)
        return httpx.Response(200, request=request, json={'jsonrpc': '2.0', 'id': json['id'], 'result': result})

    monkeypatch.setattr(httpx, 'post', post)
    assert HttpAgentTarget('http://fixture.test/a2a', protocol='a2a')({'message': 'Check order'}) == {
        'actual_output': 'Done', 'task_id': 'task-1',
    }
    assert calls == ['message/send', 'tasks/get']
