"""Optional standard OTel traces with a runner-local ES export path."""
import os
import json
import functools
import re
from contextlib import contextmanager
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode, SpanKind
from evaluation_backend.content_policy import ContentPolicy
from evaluation_backend.observability import event

_provider=None

def configure():
    global _provider
    local=os.getenv('EVAL_COLLECTOR_URL','').rstrip('/')+'/v1/traces'
    endpoint=os.getenv('OTEL_EXPORTER_OTLP_TRACES_ENDPOINT') or os.getenv('OTEL_EXPORTER_OTLP_ENDPOINT') or (local if os.getenv('EVAL_COLLECTOR_URL') else '')
    if _provider or not endpoint or os.getenv('OTEL_SDK_DISABLED','').lower()=='true' or os.getenv('OTEL_TRACES_EXPORTER','otlp')=='none': return
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    protocol=os.getenv('OTEL_EXPORTER_OTLP_TRACES_PROTOCOL',os.getenv('OTEL_EXPORTER_OTLP_PROTOCOL','http/protobuf'))
    if protocol!='http/protobuf': raise ValueError('Tracing supports OTLP HTTP/protobuf')
    target=endpoint if os.getenv('OTEL_EXPORTER_OTLP_TRACES_ENDPOINT') or endpoint==local else endpoint.rstrip('/')+'/v1/traces'
    from urllib.parse import urlsplit
    url=urlsplit(target)
    if url.scheme not in ('http','https') or not url.netloc or url.username or url.password: raise ValueError('Invalid trace collector endpoint')
    provider=TracerProvider(resource=Resource.create({'service.name':'evaluation-runner','evaluation.id':os.getenv('EXPERIMENT_ID',''),'project.id':os.getenv('EVAL_PROJECT_ID','')}))
    headers={'Authorization':'Bearer '+os.getenv('EVAL_STORAGE_TOKEN','')}
    destinations=[target]
    if os.getenv('EVAL_COLLECTOR_URL') and local!=target: destinations.append(local)
    for address in destinations:
        exporter=OTLPSpanExporter(endpoint=address,headers=headers if address==local else None,timeout=5)
        provider.add_span_processor(BatchSpanProcessor(exporter,schedule_delay_millis=1000,max_export_batch_size=64))
    _provider=provider
    event('tracing.configured',component='otlp')

def shutdown():
    global _provider
    provider,_provider=_provider,None
    if provider:
        provider.force_flush(timeout_millis=10000)
        provider.shutdown()

@contextmanager
def span(name,attributes=None,client=False):
    tracer=_provider.get_tracer('evaluation.runner') if _provider else trace.NoOpTracer()
    attrs={'evaluation.id':os.getenv('EXPERIMENT_ID',''),**(attributes or {})}
    with tracer.start_as_current_span(name,attributes=attrs,kind=SpanKind.CLIENT if client else SpanKind.INTERNAL,record_exception=False,set_status_on_exception=False) as current:
        try:
            yield current
        except BaseException as error:
            current.set_status(Status(StatusCode.ERROR,type(error).__name__))
            current.set_attribute('error.type',type(error).__name__)
            raise

def payload(current,kind,value):
    policy=ContentPolicy.from_env()
    mode={'input':policy.input,'output':policy.response,'reference':policy.reference}[kind]
    if current.is_recording() and mode=='retain':
        text=json.dumps(value,ensure_ascii=False,default=str)
        if len(text)>32000:
            current.set_attribute('evaluation.'+kind+'.truncated',True)
            text=text[:32000]
        current.set_attribute('evaluation.'+kind,text)


def export_agent_spans(parent, output, sample_id):
    """Send observed remote child spans to the same collector as the Runner spans."""
    collector = os.getenv('EVAL_COLLECTOR_URL')
    context = parent.get_span_context()
    if not collector or not context.is_valid or not context.trace_flags.sampled:
        return
    trace_id, parent_id = f'{context.trace_id:032x}', f'{context.span_id:016x}'
    from evaluation_backend.targets import env_target
    target = env_target() or {}
    agent = next((ref for ref in (target.get('components') or []) if ref.get('kind') == 'agent'), {})
    common = {'evaluation.sample_id': sample_id, 'evaluation.agent.id': agent.get('id', target.get('id', '')),
              'evaluation.agent.version': agent.get('version', str(target.get('version', '')))}
    spans = []

    def add(record, name, attributes, failed=False, client=False):
        span_id = record.get('span_id', '')
        if (record.get('trace_id') != trace_id or record.get('parent_span_id') != parent_id
                or not isinstance(span_id, str) or not re.fullmatch(r'[0-9a-f]{16}', span_id)
                or span_id in ('0' * 16, parent_id)):
            return
        end = record.get('ended_at_unix_ns')
        start = record.get('started_at_unix_ns', end)
        if not all(isinstance(value, str) and re.fullmatch(r'[1-9][0-9]{0,19}', value) for value in (start, end)) or int(start) > int(end):
            return
        values = {**common, **attributes}
        if 'started_at_unix_ns' not in record:
            values['evaluation.timing.unavailable'] = True
        attrs = []
        for key, value in values.items():
            if isinstance(value, bool):
                attrs.append({'key': key, 'value': {'boolValue': value}})
            elif isinstance(value, int):
                attrs.append({'key': key, 'value': {'intValue': str(value)}})
            elif isinstance(value, str):
                attrs.append({'key': key, 'value': {'stringValue': value[:256]}})
        child = {'traceId': trace_id, 'spanId': span_id, 'parentSpanId': parent_id, 'name': name,
                 'kind': 3 if client else 1, 'startTimeUnixNano': start, 'endTimeUnixNano': end, 'attributes': attrs}
        if failed:
            child['status'] = {'code': 2}
        spans.append(child)

    for call in output.get('tools_called') or []:
        add(call, 'agent.tool.call', {'evaluation.tool.name': call.get('name'), 'evaluation.tool.call_id': call.get('call_id'),
                                      'evaluation.tool.status': call.get('status'), 'evaluation.timing.source': call.get('timing_source')},
            failed=call.get('status') in ('failed', 'error'))
    for request in output.get('trajectory') or []:
        if request.get('event') == 'llm.request':
            add(request, 'agent.llm.request', {'http.response.status_code': request.get('status_code')},
                failed=request.get('status') in ('error', 'interrupted'), client=True)
    if not spans:
        return
    import httpx
    try:
        response = httpx.post(collector.rstrip('/') + '/v1/traces', timeout=5,
            headers={'Authorization': 'Bearer ' + os.getenv('EVAL_STORAGE_TOKEN', '')},
            json={'resourceSpans': [{'resource': {'attributes': [{'key': 'service.name', 'value': {'stringValue': 'evaluation-agent'}}]},
                                     'scopeSpans': [{'scope': {'name': 'evaluation.agent'}, 'spans': spans}]}]})
        response.raise_for_status()
    except httpx.HTTPError as error:
        event('agent.trace.export_failed', level='WARNING', error=error, sample_id=sample_id)

def traced(name):
    def decorate(fn):
        @functools.wraps(fn)
        def wrapped(*args,**kwargs):
            with span(name): return fn(*args,**kwargs)
        return wrapped
    return decorate
