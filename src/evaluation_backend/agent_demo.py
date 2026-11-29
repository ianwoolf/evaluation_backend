"""Synthetic, side-effect-free fixtures for three Agent evaluation protocols."""
from fastapi import FastAPI, HTTPException

app = FastAPI(title='AgentEval Agent fixtures')
COMPONENTS = [
    {'kind': 'agent', 'id': 'demo-refund-agent', 'version': '1.0.0'},
    {'kind': 'prompt', 'id': 'refund-assistant', 'version': '1.0.0'},
    {'kind': 'skill', 'id': 'refund-status', 'version': '1.0.0'},
    {'kind': 'mcp', 'id': 'order-fixture', 'version': '1.0.0'},
    {'kind': 'tool', 'id': 'order-fixture.refund-status', 'version': '1.0.0'},
]


def fixture(text):
    status = 'pending' if 'pending' in text.casefold() else 'complete'
    return {
        'schema_version': 'agent-evidence/v1',
        'actual_output': {'status': status},
        'final_state': {'refund_status': status},
        'components': COMPONENTS,
        'tools_called': [{'call_id': 'fixture-1', 'tool': COMPONENTS[4], 'mcp': COMPONENTS[3],
                          'status': 'completed', 'result': {'refund_status': status}}],
    }


@app.get('/health')
def health():
    return {'status': 'ok', 'source': 'fixture'}


@app.post('/invoke')
def http_agent(body: dict):
    return fixture(str(body['input']))


@app.post('/v1/chat/completions')
def hermes_fixture(body: dict):
    status = fixture(body['messages'][-1]['content'])['actual_output']['status']
    return {'model': 'hermes-agent', 'choices': [{'message': {'role': 'assistant', 'content': status}}]}


@app.post('/a2a')
def a2a_fixture(body: dict):
    if body.get('jsonrpc') != '2.0' or body.get('method') != 'message/send':
        raise HTTPException(422, 'Fixture accepts A2A v0.3 message/send')
    message = body['params']['message']
    result = fixture(message['parts'][0]['text'])
    task_id = message['messageId']
    return {'jsonrpc': '2.0', 'id': body['id'], 'result': {'kind': 'task', 'id': task_id,
        'contextId': task_id, 'status': {'state': 'completed'},
        'artifacts': [{'artifactId': 'refund-status', 'parts': [{'kind': 'data', 'data': result}]}]}}
