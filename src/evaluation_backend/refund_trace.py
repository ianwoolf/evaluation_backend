"""Replay refund evidence from collector OTLP spans persisted in Elasticsearch."""
import json


def _value(value):
    if 'arrayValue' in value:
        return [_value(v) for v in value['arrayValue'].get('values', [])]
    if 'kvlistValue' in value:
        return _attributes(value['kvlistValue'].get('values', []))
    if 'intValue' in value:
        return int(value['intValue'])
    return next(iter(value.values()), None)


def _attributes(entries):
    return {a['key']: _value(a['value']) for a in entries}


def _payload(attrs, keys):
    for key in keys:
        if key in attrs:
            value = attrs[key]
            if isinstance(value, str):
                try:
                    return json.loads(value)
                except ValueError:
                    pass
            return value
    return None


def _tool(span, attrs):
    canonical = span['name'] == 'refund.tool'
    native = (attrs.get('openinference.span.kind') == 'TOOL'
              or attrs.get('langsmith.span.kind', '').lower() == 'tool'
              or attrs.get('gen_ai.operation.name') == 'execute_tool')
    if not (canonical or native):
        return None
    failed = span.get('status', {}).get('code') in (2, 'STATUS_CODE_ERROR')
    arguments = _payload(attrs, ('refund.tool.arguments', 'gen_ai.tool.call.arguments',
                                 'gcp.vertex.agent.tool_call_args', 'input.value',
                                 'langsmith.span.inputs', 'gen_ai.prompt'))
    result = _payload(attrs, ('refund.tool.result', 'gen_ai.tool.call.result',
                              'gcp.vertex.agent.tool_response', 'output.value',
                              'langsmith.span.outputs', 'gen_ai.completion'))
    # LangSmith wraps a ToolMessage around the actual JSON tool receipt.
    if isinstance(result, dict) and isinstance(result.get('output'), dict):
        message = result['output']
        if message.get('type') == 'tool':
            failed |= message.get('status') == 'error'
            result = _payload(message, ('content',))
    return {
        'span_id': span['spanId'],
        'call_id': attrs.get('gen_ai.tool.call.id'),
        'name': (attrs.get('refund.tool.name') or attrs.get('gen_ai.tool.name')
                 or attrs.get('tool.name') or (None if canonical else span['name'])),
        'arguments': arguments, 'result': result, 'status': 'error' if failed else 'ok',
    }


def replay_trace(storage, project, run_id, sample_id, trace_id):
    """Fetch one bounded trace group and reconstruct only the requested sample."""
    records = storage.trace_group(project, run_id, trace_id)['items']
    issues = []
    spans = {}
    for record in records:
        span = record.get('data', {}).get('span', {})
        if span.get('traceId') != trace_id or not span.get('spanId'):
            continue
        sid = span['spanId']
        if sid in spans and spans[sid] != span:
            issues.append(f'conflicting span {sid}')
        spans[sid] = span
    attrs = {sid: _attributes(span.get('attributes', [])) for sid, span in spans.items()}
    roots = [sid for sid, span in spans.items() if span.get('name') == 'refund.agent'
             and attrs[sid].get('evaluation.sample_id') == sample_id
             and attrs[sid].get('evaluation.run_id') == run_id]
    evidence = dict(run_id=run_id, sample_id=sample_id, trace_id=trace_id,
                    framework=None, prompt=None, answer=None, tools=[], issues=issues,
                    span_count=len(spans), complete=False)
    if len(roots) != 1:
        issues.append(f'expected one matching refund.agent span, found {len(roots)}')
        return evidence
    root = roots[0]
    for key in ('framework', 'prompt', 'answer'):
        evidence[key] = attrs[root].get('refund.' + key)
        if evidence[key] is None:
            issues.append('missing root ' + key)
    if spans[root].get('status', {}).get('code') in (2, 'STATUS_CODE_ERROR'):
        issues.append('refund.agent failed')

    def belongs(sid):
        seen = set()
        while sid != root:
            if sid in seen or sid not in spans or spans[sid].get('name') == 'refund.agent':
                return False
            if attrs[sid].get('evaluation.sample_id', sample_id) != sample_id:
                return False
            seen.add(sid)
            sid = spans[sid].get('parentSpanId')
        return True

    children = [s for s in spans.values() if s['spanId'] != root and belongs(s['spanId'])]
    children.sort(key=lambda s: (int(s.get('startTimeUnixNano', 0)), s['spanId']))
    canonical = [s for s in children if s.get('name') == 'refund.tool']
    native = [_tool(s, attrs[s['spanId']]) for s in children if s.get('name') != 'refund.tool']
    native = [tool for tool in native if tool is not None]
    evidence['sdk_tool_spans'] = [
        {k: tool[k] for k in ('name', 'span_id', 'call_id')} for tool in native
    ]
    # New runs use framework-native evidence, older fixtures used application spans.
    evidence['tools'] = native if attrs[root].get('refund.sdk_trace_expected') or not canonical else [
        _tool(s, attrs[s['spanId']]) for s in canonical]
    for tool in evidence['tools']:
        if tool['name'] is None or tool['arguments'] is None or (tool['result'] is None and tool['status'] == 'ok'):
            issues.append('missing tool evidence on ' + tool['span_id'])
    expected = attrs[root].get('refund.tool_count')
    if type(expected) is not int or expected != len(evidence['tools']):
        issues.append('observed tool count differs from root count or root count is missing')
    if attrs[root].get('refund.sdk_trace_expected') and expected != len(native):
        issues.append('native SDK tool spans incomplete')
    evidence['complete'] = not issues
    return evidence
