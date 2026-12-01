from evaluation_backend import tracing
"""Platform-independent target/scorer execution with per-sample durable feedback."""
from evaluation_backend.observability import observed
from copy import deepcopy
from dataclasses import replace
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from evaluation_backend.experiment import Dataset, Score
from .client import StorageClient
from evaluation_backend.observability import event, operation, log_context


class StoredExperiment:
    def __init__(self, client=None, version=None):
        self.client = client or StorageClient()
        self.version = int(version or os.environ.get('EVAL_DATASET_VERSION', '1'))
        self.content = None
        self.sample_prefix = ''
        self.persist_summary = True

    def run(self, settings, library, target):
        """One run, pinned datasets, isolated sample IDs and one final summary."""
        run_input = os.getenv('EVAL_RUN_INPUT_ID')
        payload = self.client.run_input(run_input) if run_input else self.client.version(settings.dataset_id, self.version)
        contents = payload.get('datasets')
        if contents is None:
            self.content = payload
            if not payload['rows']: raise ValueError('Dataset has no published records')
            dataset = Dataset(settings.dataset_id, payload['name'], payload['metadata'])
            scorers = library.get_scorers(dataset, settings.scorer_ids)
            if [s.id for s in scorers] != settings.scorer_ids: raise ValueError('Scorer library returned unexpected scorers')
            return self.execute(settings, dataset, target, scorers)
        summary = {'dataset_id': settings.dataset_id, 'dataset_version': self.version,
                   'items': 0, 'errors': 0, 'status': 'RUNNING', 'dataset_results': [
                       {'dataset_id': c['dataset_id'], 'dataset_version': c['version'], 'name': c['name'],
                        'sample_count': len(c['rows']), 'items': 0, 'errors': 0, 'status': 'QUEUED'} for c in contents]}
        self.persist_summary = False
        self.client.experiment(settings.evaluation_id, summary)
        for index, content in enumerate(contents):
            self.content, self.version = content, content['version']
            self.sample_prefix = f'dataset-{index:03d}-'
            selected = replace(settings, dataset_id=content['dataset_id'], scorer_ids=content.get('scorer_ids', settings.scorer_ids))
            dataset = Dataset(selected.dataset_id, content['name'], content['metadata'])
            progress = summary['dataset_results'][index]
            progress['status'] = 'RUNNING'
            self.client.experiment(settings.evaluation_id, summary)
            event('dataset.evaluation.started', run_id=settings.evaluation_id, dataset_id=dataset.id)
            try:
                if not content['rows']: raise ValueError('Dataset has no published records')
                scorers = library.get_scorers(dataset, selected.scorer_ids)
                if [s.id for s in scorers] != selected.scorer_ids:
                    raise ValueError('Scorer library returned unexpected scorers')
                result = self.execute(selected, dataset, target, scorers)
                progress.update({k: result[k] for k in ('status', 'items', 'errors')})
            except Exception as error:
                event('dataset.evaluation.failed', level='ERROR', error=error, run_id=settings.evaluation_id, dataset_id=dataset.id)
                progress.update(status='FAILED', errors=progress['errors'] + 1)
            event('dataset.evaluation.completed', run_id=settings.evaluation_id, dataset_id=dataset.id,
                  status=progress['status'], count=progress['items'])
            summary['items'] += progress['items']
            summary['errors'] += progress['errors']
            self.client.experiment(settings.evaluation_id, summary)
        summary['status'] = 'FAILED' if summary['errors'] else 'COMPLETED'
        self.client.experiment(settings.evaluation_id, summary)
        return {**summary, 'evaluation_id': settings.evaluation_id}

    @observed('dataset.load')
    def get_dataset(self, settings):
        run_input = os.getenv('EVAL_RUN_INPUT_ID')
        self.content = self.client.run_input(run_input) if run_input else self.client.version(settings.dataset_id, self.version)
        if not self.content['rows']:
            raise ValueError('Dataset has no published records')
        event('dataset.loaded', dataset_id=settings.dataset_id, run_id=settings.evaluation_id, count=len(self.content['rows']))
        return Dataset(settings.dataset_id, self.content['name'], self.content['metadata'])

    @observed('evaluation.execute')
    def execute(self, settings, dataset, target, scorers):
        content = self.content
        summary = {'dataset_id': dataset.id, 'dataset_version': self.version, 'items': 0, 'errors': 0, 'status': 'RUNNING'}
        if self.persist_summary: self.client.experiment(settings.evaluation_id, summary)

        def sample(entry):
            index, row = entry
            fields = content['fields']
            def select(role):
                return {f['name']: row[f['name']] for f in fields if f['role'] == role and f['name'] in row}
            value, reference, metadata = select('input'), select('reference'), select('metadata')
            result = {'id': f'{self.sample_prefix}sample-{index:08d}', 'dataset_id': dataset.id,
                      'dataset_version': self.version, 'input': value, 'reference': reference, 'output': {},
                      'status': 'ERROR', 'error': None, 'scores': [], 'trace': [], 'costUsd': 0, 'modelLatencyMs': 0}
            with tracing.span('evaluation.request',{'evaluation.sample_id':result['id'],'evaluation.dataset_id':result['dataset_id']}) as request_span:
                started = time.perf_counter()
                stage, scorer_id = 'target', None
                event('sample.started', run_id=settings.evaluation_id, sample_id=result['id'])
                try:
                    agent_mode = os.getenv('EVAL_TARGET_MODE') == 'agent'
                    if os.getenv('EVAL_MODEL_ID') == 'none' and not agent_mode and os.getenv('EVAL_USE_REGISTERED_SCAN') != 'true':
                        result['output'] = deepcopy(value)
                    else:
                        before = time.perf_counter()
                        try:
                            with operation('target.execute', run_id=settings.evaluation_id, sample_id=result['id']), tracing.span('target.execute',{'evaluation.sample_id':result['id']}) as target_span:
                                tracing.payload(target_span,'input',value)
                                result['output'] = target(value)
                                tracing.payload(target_span,'output',result['output'])
                        finally:
                            result['modelLatencyMs'] = (time.perf_counter() - before) * 1000
                        if not isinstance(result['output'], dict):
                            raise ValueError('Target must return an object')
                        result['trace'].append({'name': 'Target', 'kind': 'LLM' if agent_mode else 'GUARDRAIL',
                            'durationMs': result['modelLatencyMs'], 'detail': 'Target completed'})
                    score_output = result['output']
                    score_metadata = metadata
                    if agent_mode:
                        from evaluation_backend.agent_target import record_identities
                        record_identities(result['output'], result['id'], result['trace'])
                        tracing.export_agent_spans(target_span, result['output'], result['id'])
                        score_output = result['output']['actual_output']
                        # Runtime evidence takes precedence over similarly named fixture data.
                        runtime_fields = {'trajectory', 'tools_called', 'retrieval_context', 'final_state', 'components'}
                        score_metadata = {k: v for k, v in metadata.items() if k not in runtime_fields}
                        score_metadata.update({k: result['output'].get(k) for k in runtime_fields})
                    for scorer in scorers:
                        stage, scorer_id = 'scorer', scorer.id
                        before = time.perf_counter()
                        with operation('scorer.execute', run_id=settings.evaluation_id, sample_id=result['id'], scorer_id=scorer.id), tracing.span('scorer.evaluate',{'evaluation.scorer_id':scorer.id,'evaluation.sample_id':result['id']}):
                            score = scorer.evaluate(input=value, output=score_output, reference=reference, metadata=score_metadata)
                        if not isinstance(score, Score):
                            raise ValueError('Scorer must return Score')
                        result['scores'].append({'scorerId': scorer.id, 'scorerVersion': scorer.version,
                            'source': 'mock' if scorer.version in ('demo-v1', 'mock-v1') else score.source,
                            'value': score.value, 'passed': score.value >= scorer.threshold, 'reason': score.reason})
                        if score.decision is not None:
                            result['scores'][-1]['decision'] = score.decision
                        result['trace'].append({'name': scorer.id, 'kind': 'SCORER',
                            'durationMs': (time.perf_counter() - before) * 1000, 'detail': score.reason})
                    result['status'] = 'PASS' if all(s['passed'] for s in result['scores']) else 'FAIL'
                except Exception as error:
                    event('sample.failed', level='ERROR', error=error, run_id=settings.evaluation_id,
                          sample_id=result['id'], phase=stage, scorer_id=scorer_id)
                    # Do not persist exception strings which may contain auth headers.
                    result['error'] = type(error).__name__
                    from opentelemetry.trace import Status,StatusCode
                    request_span.set_status(Status(StatusCode.ERROR,type(error).__name__))
                    if not isinstance(result['output'], dict):
                        result['output'] = {}
                result['latencyMs'] = (time.perf_counter() - started) * 1000
            # Persistence errors propagate and fail the Job instead of losing results silently.
            with log_context(run_id=settings.evaluation_id, sample_id=result['id']):
                self.client.sample(settings.evaluation_id, result)
            event('sample.completed', run_id=settings.evaluation_id, sample_id=result['id'],
                  status=result['status'], duration_ms=round(result['latencyMs'], 2))
            return result['status']

        try:
            with ThreadPoolExecutor(max_workers=settings.concurrency) as pool:
                for status in pool.map(sample, enumerate(content['rows'])):
                    summary['items'] += 1
                    summary['errors'] += status == 'ERROR'
            summary['status'] = 'FAILED' if summary['errors'] else 'COMPLETED'
        except Exception:
            summary['status'] = 'FAILED'
            summary['errors'] += 1
            if self.persist_summary: self.client.experiment(settings.evaluation_id, summary)
            raise
        if self.persist_summary: self.client.experiment(settings.evaluation_id, summary)
        return {**summary, 'evaluation_id': settings.evaluation_id}
