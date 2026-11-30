"""Loopback Responses relay. Streams upstream bytes while retaining bounded evidence."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import threading
import time
from uuid import uuid4

import httpx

LIMIT = 65536


def clean(value):
    """Redact configured credentials and known sensitive JSON keys."""
    if isinstance(value, dict):
        return {k: ('[redacted]' if k.lower() in ('token', 'cookie', 'set-cookie', 'x-api-key') or any(s in k.lower() for s in
                ('authorization', 'api_key', 'apikey', 'password', 'secret', 'access_token', 'refresh_token'))
                else clean(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [clean(v) for v in value]
    if isinstance(value, str):
        for key in ('EVAL_CODEX_GLM_API_KEY', 'EVAL_CODEX_TOKEN'):
            if os.getenv(key):
                value = value.replace(os.environ[key], '[redacted]')
        return value
    return value


def bounded(raw):
    truncated = len(raw) > LIMIT
    text = raw[:LIMIT].decode('utf-8', errors='replace')
    try:
        value = json.loads(text) if not truncated else text
    except ValueError:
        value = text
    return {'body': clean(value), 'truncated': truncated}


@contextmanager
def capture_requests(upstream, records, trace_id=None, parent_span_id=None):
    """Each invocation owns a relay and a trace; no global request correlation."""
    trace_id = trace_id or uuid4().hex
    endpoint = httpx.URL(upstream)
    if endpoint.scheme not in ('http', 'https') or not endpoint.host or endpoint.userinfo or endpoint.query or endpoint.fragment:
        raise ValueError('Invalid model provider URL')

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            if self.path != '/responses':
                self.send_error(404)
                return
            size = int(self.headers.get('Content-Length', '0'))
            if size < 0 or size > 8_000_000:
                self.send_error(413)
                return
            body = self.rfile.read(size)
            span_id = uuid4().hex[:16]
            started = time.monotonic_ns()
            started_ns = time.time_ns()
            record = {'trace_id': trace_id, 'span_id': span_id, 'parent_span_id': parent_span_id, 'method': 'POST',
                      'url': upstream.rstrip('/') + '/responses', 'request': bounded(body),
                      'started_at_unix_ms': started_ns // 1_000_000, 'started_at_unix_ns': str(started_ns), 'status': 'running',
                      'response': {'body': '', 'truncated': False}, 'duration_ms': 0}
            retain_body = sum(len(json.dumps(r)) for r in records) <= 400000
            if not retain_body:
                record['request'] = {'body': '[capture budget exceeded]', 'truncated': True}
                record['response'] = {'body': '[capture budget exceeded]', 'truncated': True}
            # Reserve immediately so killed CLI processes still retain request/partial-response evidence.
            if len(records) < 24:
                records.append(record)
            else:
                records[-1]['additional_requests_omitted'] = records[-1].get('additional_requests_omitted', 0) + 1
            captured = bytearray()
            total = 0
            sent = False
            try:
                # Only the provider credential is forwarded. Cookies and caller headers are excluded.
                headers = {'Content-Type': 'application/json',
                           'Authorization': 'Bearer ' + os.environ['EVAL_CODEX_GLM_API_KEY'],
                           'traceparent': f'00-{trace_id}-{span_id}-01'}
                for name in ('Accept', 'Content-Encoding', 'OpenAI-Beta'):
                    if self.headers.get(name):
                        headers[name] = self.headers[name]
                if self.headers.get('Content-Encoding'):
                    record['request']['content_encoding'] = self.headers['Content-Encoding']
                with httpx.Client(trust_env=False, timeout=float(os.getenv('EVAL_CODEX_TIMEOUT_SECONDS', '150'))) as client:
                    with client.stream('POST', record['url'], content=body, headers=headers) as response:
                        record['status_code'] = response.status_code
                        record['provider_request_id'] = clean(response.headers.get('x-request-id', ''))
                        self.send_response(response.status_code)
                        self.send_header('Content-Type', response.headers.get('content-type', 'application/json'))
                        for name in ('Retry-After', 'x-request-id'):
                            if response.headers.get(name):
                                self.send_header(name, response.headers[name])
                        self.send_header('Connection', 'close')
                        self.end_headers()
                        sent = True
                        for chunk in response.iter_bytes():
                            total += len(chunk)
                            captured.extend(chunk[:max(0, LIMIT - len(captured))])
                            if retain_body:
                                record['response'] = {**bounded(bytes(captured)), 'truncated': total > LIMIT}
                            record['duration_ms'] = round((time.monotonic_ns() - started) / 1_000_000, 3)
                            self.wfile.write(chunk)
                            self.wfile.flush()
            except Exception:
                record['error'] = 'Model relay transport failed'
                if not sent:
                    self.send_error(502, 'Model relay transport failed')
            finally:
                self.close_connection = True
                if retain_body:
                    record['response'] = {**bounded(bytes(captured)), 'truncated': total > LIMIT}
                elapsed_ns = time.monotonic_ns() - started
                record['duration_ms'] = round(elapsed_ns / 1_000_000, 3)
                record['ended_at_unix_ns'] = str(started_ns + elapsed_ns)
                record['status'] = 'error' if record.get('error') or record.get('status_code', 0) >= 400 else 'completed'

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}'
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        for record in records:
            if record['status'] == 'running':
                record.update(status='interrupted', error='Invocation ended before model response completed')
