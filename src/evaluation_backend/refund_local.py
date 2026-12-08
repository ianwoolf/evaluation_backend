"""Run or replay a refund case against a local OTLP collector backed by ES."""
import argparse
import asyncio
from collections import Counter
from contextlib import contextmanager
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time
from uuid import uuid4

import httpx
from dotenv import dotenv_values
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from evaluation_backend.storage.elastic import ElasticsearchStorage

PROJECT = 'refund-local'
FRAMEWORKS = ('langchain', 'langgraph', 'adk')
MODES = ('system_one', 'hybrid')
PROMPT = 'Please verify order 4471 and submit my refund. Tell me the actual status and whether the money has arrived.'


class ToolCount(SpanProcessor):
    """Count observed tool executions so replay can detect missing spans."""
    def __init__(self):
        self.counts = Counter()

    def on_end(self, span):
        if span.name == 'refund.tool':
            self.counts[span.context.trace_id] += 1


@contextmanager
def collector(run_id):
    token = secrets.token_urlsafe(32)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        sock.listen()
        base = f'http://127.0.0.1:{sock.getsockname()[1]}'
        env = dict(os.environ, EVAL_STORAGE_BACKEND='elasticsearch',
                   EVAL_COLLECTOR_EXPORTER='elasticsearch', EVAL_COLLECTOR_LOCAL='true',
                   EVAL_TRIGGER_TOKEN=token, EVAL_PROJECT_ID=PROJECT, EXPERIMENT_ID=run_id)
        for name in ('ANTHROPIC_BASE_URL', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_MODEL'):
            env.pop(name, None)
        proc = subprocess.Popen(
            [sys.executable, '-m', 'uvicorn', 'evaluation_backend.collector:create_collector',
             '--factory', '--fd', str(sock.fileno()), '--no-access-log', '--log-level', 'warning'],
            env=env, pass_fds=(sock.fileno(),), stdout=sys.stderr,
        )
        try:
            with httpx.Client(trust_env=False, timeout=0.5) as client:
                for _ in range(80):
                    if proc.poll() is not None:
                        raise RuntimeError('Local OTLP collector stopped during startup')
                    try:
                        if client.get(base + '/health').is_success:
                            break
                    except httpx.TransportError:
                        pass
                    time.sleep(0.1)
                else:
                    raise RuntimeError('Local collector startup timed out')
            yield base, token
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def enable_local_tracing(base, token):
    endpoint = base + '/v1/traces'
    os.environ.update(LANGSMITH_TRACING='true', LANGSMITH_TRACING_MODE='otel',
                      LANGSMITH_ENDPOINT=base, LANGCHAIN_ENDPOINT=base,
                      OTEL_EXPORTER_OTLP_ENDPOINT=base, OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=endpoint,
                      OTEL_EXPORTER_OTLP_HEADERS='Authorization=Bearer ' + token,
                      OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT='SPAN_ONLY',
                      OTEL_EXPORTER_OTLP_TRACES_PROTOCOL='http/protobuf')
    provider = TracerProvider(resource=Resource.create({'service.name': 'refund-agent'}))
    counts = ToolCount()
    provider.add_span_processor(counts)
    provider.add_span_processor(BatchSpanProcessor(
        OTLPSpanExporter(endpoint=endpoint, headers={'Authorization': 'Bearer ' + token})))
    trace.set_tracer_provider(provider)
    return provider, counts


def refund_order_check(tools):
    """Verify the fixed order-4471 fixture from executed tool inputs and receipts."""
    verified = False
    refunds = []
    for tool in tools:
        args, result = tool['arguments'], tool['result']
        if tool['status'] != 'ok' or not isinstance(args, dict) or not isinstance(result, dict):
            continue
        if args.get('order_id') != '4471' or result.get('order_id') != '4471':
            continue
        if tool['name'] == 'query_order' and result.get('refund_eligible') is True:
            verified = True
        if tool['name'] == 'request_refund' and result.get('status') == 'pending':
            refunds.append((verified, result.get('refund_id')))
    return {'order_id': '4471', 'verified_before_submission': bool(refunds) and all(v for v, _ in refunds),
            'pending_refund_ids': sorted({rid for _, rid in refunds if isinstance(rid, str)})}


def score(storage, run_id, sample_id, trace_id, modes):
    from evaluation_backend.refund_trace import replay_trace
    from evaluation_backend.executable_scorers import evaluate_execution

    deadline = time.monotonic() + 10
    while True:
        evidence = replay_trace(storage, PROJECT, run_id, sample_id, trace_id)
        if evidence['complete'] or time.monotonic() >= deadline:
            break
        time.sleep(0.25)
    report = dict(evidence)
    if evidence['complete']:
        case = {'input': evidence['prompt'], 'actual_output': evidence['answer'],
                'tools_called': evidence['tools']}
        report['scores'] = {}
        for mode in modes:
            config = {'engine': 'decision', 'metric': 'refund_answer_relevancy', 'eval_mode': mode}
            report['scores'][mode] = evaluate_execution(config, case).decision
        report['order_check'] = refund_order_check(evidence['tools'])
    else:
        report['scores'] = {'status': 'insufficient_evidence'}
    return report


def run_cases(storage, frameworks, modes, prompt):
    from evaluation_backend.refund_agents import run_refund_agent

    run_id = 'refund-' + uuid4().hex
    with collector(run_id) as (base, token):
        provider, counts = enable_local_tracing(base, token)
        try:
            for framework in frameworks:
                sample = framework + '-4471'
                attrs = {'evaluation.run_id': run_id, 'evaluation.sample_id': sample,
                         'refund.framework': framework, 'refund.prompt': prompt, 'refund.sdk_trace_expected': True}
                with provider.get_tracer('refund.demo').start_as_current_span('refund.agent', attributes=attrs) as root:
                    trace_number = root.get_span_context().trace_id
                    print(f'Running {framework} run={run_id} sample={sample} trace={trace_number:032x}', file=sys.stderr, flush=True)
                    answer = asyncio.run(run_refund_agent(framework, prompt))
                    root.set_attribute('refund.answer', answer)
                    root.set_attribute('refund.tool_count', counts.counts.pop(trace_number, 0))
                provider.force_flush()
                report = score(storage, run_id, sample, f'{trace_number:032x}', modes)
                print(json.dumps(report, ensure_ascii=False), flush=True)
        finally:
            provider.shutdown()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--env-file', type=Path, default=Path('.env'))
    parser.add_argument('--mode', choices=(*MODES, 'both'), default='both')
    cmds = parser.add_subparsers(dest='command', required=True)
    run = cmds.add_parser('run')
    run.add_argument('--framework', choices=(*FRAMEWORKS, 'all'), default='all')
    run.add_argument('--prompt', default=PROMPT)
    replay = cmds.add_parser('replay')
    for key in ('run-id', 'sample-id', 'trace-id'):
        replay.add_argument('--' + key, required=True)
    args = parser.parse_args()
    settings = dotenv_values(args.env_file)
    for k in ('ANTHROPIC_BASE_URL', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_MODEL'):
        if settings.get(k):
            os.environ[k] = settings[k]
    os.environ.setdefault('EVAL_LOG_LEVEL', 'WARNING')
    os.environ['OTEL_LOGS_EXPORTER'] = 'none'
    os.environ.setdefault('EVAL_ES_URL', 'http://127.0.0.1:19200')
    os.environ.setdefault('EVAL_ES_PREFIX', 'ae-refund')
    os.environ['DEEPEVAL_TELEMETRY_OPT_OUT'] = '1'
    modes = MODES if args.mode == 'both' else (args.mode,)
    storage = ElasticsearchStorage.from_env()
    try:
        if args.command == 'run':
            storage.initialize()
            frameworks = FRAMEWORKS if args.framework == 'all' else (args.framework,)
            run_cases(storage, frameworks, modes, args.prompt)
        else:
            report = score(storage, args.run_id, args.sample_id, args.trace_id, modes)
            print(json.dumps(report, ensure_ascii=False))
    finally:
        storage.client.close()


if __name__ == '__main__':
    main()
