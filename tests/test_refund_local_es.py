"""Opt-in SDK + DeepEval + real Elasticsearch integration with a loopback model fixture."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import subprocess
import sys
from threading import Thread

import pytest


class AnthropicFixture(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        if self.path != '/v1/messages' or self.headers.get('Authorization') != 'Bearer fixture':
            self.send_error(403)
            return
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if request.get('tools'):
            transcript = json.dumps(request['messages'])
            if 'RF-4471' in transcript:
                block = {'type': 'text', 'text': 'Your refund for order 4471 is pending.'}
            else:
                name = 'request_refund' if 'refund_eligible' in transcript else 'query_order'
                block = {'type': 'tool_use', 'id': 'tool_' + name, 'name': name, 'input': {'order_id': '4471'}}
        else:
            extraction = 'Statements' in str(request.get('system'))
            values = {'statements': ['Your refund is pending.']} if extraction else {'reason': 'The reply addresses the refund.'}
            block = {'type': 'text', 'text': json.dumps(values)}
        result = json.dumps({'id': 'msg_fixture', 'role': 'assistant', 'type': 'message', 'model': request['model'],
                             'stop_reason': 'tool_use' if block['type'] == 'tool_use' else 'end_turn',
                             'content': [block], 'usage': {'input_tokens': 20, 'output_tokens': 10}}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(result)))
        self.end_headers()
        self.wfile.write(result)


@pytest.mark.skipif(not os.getenv('EVAL_TEST_REFUND_ES'), reason='requires running local Elasticsearch')
def test_three_sdks_and_two_modes_from_es(tmp_path):
    server = ThreadingHTTPServer(('127.0.0.1', 0), AnthropicFixture)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    envfile = tmp_path / '.env'
    envfile.write_text(f'ANTHROPIC_BASE_URL=http://127.0.0.1:{server.server_port}\n'
                       'ANTHROPIC_AUTH_TOKEN=fixture\nANTHROPIC_MODEL=claude-sonnet-4-20250514\n')
    cli = [sys.executable, '-m', 'evaluation_backend.refund_local', '--env-file', str(envfile)]
    try:
        run = subprocess.run(cli + ['run'], capture_output=True, text=True, timeout=180)
        assert run.returncode == 0, run.stderr[-4000:]
        reports = [json.loads(line) for line in run.stdout.splitlines() if '"scores"' in line and '"sample_id"' in line]
        assert [r['framework'] for r in reports] == ['langchain', 'langgraph', 'adk']
        for r in reports:
            assert r['complete'], r['issues']
            assert [tool['name'] for tool in r['tools']] == ['query_order', 'request_refund']
            assert [s['name'] for s in r['sdk_tool_spans']] == ['query_order', 'request_refund']
            assert r['order_check']['verified_before_submission']
            assert r['tools'][0]['span_id'] == r['sdk_tool_spans'][0]['span_id']
            assert r['tools'][1]['result']['status'] == 'pending'
            assert r['scores']['hybrid']['fallback_reason'] is None
            for mode in ('system_one', 'hybrid'):
                score = r['scores'][mode]
                assert score['decisions'] and score['score'] > .5 and score['source'] == 'mock'
        r = reports[0]
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    # No agent or model server runs during this replay.
    replay = subprocess.run(cli + ['--mode', 'system_one', 'replay', '--run-id', r['run_id'],
                            '--trace-id', r['trace_id'], '--sample-id', r['sample_id']],
                            capture_output=True, text=True, check=True, timeout=45)
    result = json.loads(replay.stdout.splitlines()[-1])
    assert result['scores']['system_one']['score'] == r['scores']['system_one']['score']
