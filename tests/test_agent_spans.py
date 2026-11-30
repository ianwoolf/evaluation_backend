import httpx
from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags

from evaluation_backend import tracing


def test_collector_gets_correlated_tool_and_model_spans(monkeypatch):
    from evaluation_backend import targets
    monkeypatch.setenv('EVAL_COLLECTOR_URL', 'http://127.0.0.1:18091')
    monkeypatch.setattr(targets, 'env_target', lambda: {'components': [{'kind': 'agent', 'id': 'refund', 'version': '2'}]})
    trace_id, parent_id = 'a'*32, 'b'*16
    parent = NonRecordingSpan(SpanContext(int(trace_id, 16), int(parent_id, 16), False, TraceFlags(1)))
    base = {'trace_id': trace_id, 'parent_span_id': parent_id, 'ended_at_unix_ns': '2000000000'}
    output = {'tools_called': [
        {**base, 'span_id': '1'*16, 'name': 'codex.command_execution', 'call_id': 'command-1',
         'started_at_unix_ns': '1000000000', 'arguments': {'command': 'not stored as a span attribute'}},
        {**base, 'span_id': '2'*16, 'name': 'orders.lookup', 'call_id': 'mcp-1'},
        {**base, 'trace_id': 'f'*32, 'span_id': '3'*16, 'name': 'unrelated'},
    ], 'trajectory': [{**base, 'span_id': '4'*16, 'event': 'llm.request', 'status_code': 200,
                       'started_at_unix_ns': '1000000000'}]}
    sent = []
    def post(url, **kwargs):
        sent.append(kwargs['json']['resourceSpans'][0]['scopeSpans'][0]['spans'])
        return httpx.Response(200, request=httpx.Request('POST', url))
    monkeypatch.setattr(httpx, 'post', post)
    tracing.export_agent_spans(parent, output, 'sample-1')
    spans = sent[0]
    assert [span['spanId'] for span in spans] == ['1'*16, '2'*16, '4'*16]
    assert all(span['traceId'] == trace_id and span['parentSpanId'] == parent_id for span in spans)
    assert spans[0]['startTimeUnixNano'] == '1000000000'
    assert spans[1]['startTimeUnixNano'] == spans[1]['endTimeUnixNano']
    attrs = {a['key']: a['value'] for a in spans[1]['attributes']}
    assert attrs['evaluation.timing.unavailable'] == {'boolValue': True}
    assert attrs['evaluation.agent.id'] == {'stringValue': 'refund'}
    assert 'not stored' not in str(spans)
