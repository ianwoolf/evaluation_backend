from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import httpx
from evaluation_backend.codex_capture import capture_requests, bounded, clean


def test_relay_streams_sse_and_captures_redacted_requests_and_failures(monkeypatch):
    monkeypatch.setenv('EVAL_CODEX_GLM_API_KEY', 'provider-secret')
    received = []
    release = threading.Event()
    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            received.append({'headers': dict(self.headers), 'path': self.path,
                             'body': json.loads(self.rfile.read(int(self.headers['Content-Length'])))})
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('x-request-id', 'provider-123')
            self.end_headers()
            self.wfile.write(b'data: {"type":"response.created"}\n\n')
            self.wfile.flush()
            release.wait(3)
            self.wfile.write(b'data: {"text":"provider-secret"}\n\ndata: [DONE]\n\n')
    server = ThreadingHTTPServer(('127.0.0.1', 0), Provider)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    records = []
    try:
        with capture_requests(f'http://127.0.0.1:{server.server_port}/v1', records, 'a'*32) as relay:
            with httpx.Client(trust_env=False, timeout=5) as client:
                with client.stream('POST', relay + '/responses', headers={'Cookie': 'private-cookie'},
                                   json={'model': 'glm', 'api_key': 'provider-secret', 'input': 'hello'}) as response:
                    chunks = response.iter_bytes()
                    first = next(chunks)
                    assert b'response.created' in first
                    assert not release.is_set()  # The relay did not buffer until completion.
                    release.set()
                    body = first + b''.join(chunks)
                    assert b'[DONE]' in body and b'provider-secret' in body  # Wire bytes unchanged.
    finally:
        release.set()
        server.shutdown()
        server.server_close()
    assert received[0]['path'] == '/v1/responses'
    assert received[0]['headers']['Authorization'] == 'Bearer provider-secret'
    assert 'Cookie' not in received[0]['headers']
    assert received[0]['headers']['traceparent'].startswith('00-'+'a'*32+'-')
    assert records[0]['request']['body']['api_key'] == '[redacted]'
    assert 'provider-secret' not in json.dumps(records)
    assert records[0]['provider_request_id'] == 'provider-123'


def test_capture_is_bounded_and_does_not_redact_token_counts(monkeypatch):
    monkeypatch.setenv('EVAL_CODEX_TOKEN', 'access-secret')
    assert bounded(b'x'*70000)['truncated']
    assert len(bounded(b'x'*70000)['body']) == 65536
    assert clean({'token': 'access-secret', 'input_tokens': 15}) == {'token': '[redacted]', 'input_tokens': 15}
