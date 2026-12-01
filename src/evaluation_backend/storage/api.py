"""Project-scoped storage HTTP service. Browser requests use the Control proxy."""
from evaluation_backend.observability import observed
import json
import math
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field, model_validator

from evaluation_backend.runs import authorize
from evaluation_backend.content_policy import policy_for
from evaluation_backend.targets import trace_target
from . import NotFound
from .service import DatasetDocument, get_service, now, public
from evaluation_backend.guardrail_contracts import GuardrailRequestResult

router = APIRouter(prefix='/api/v1/evaluations', dependencies=[Depends(authorize)])


class TraceDocument(BaseModel):
    id: str = Field(min_length=1, max_length=200)
    evaluation_id: str = Field(min_length=1, max_length=128)
    sample_id: str = ''
    created_at: str = Field(default_factory=now)
    name: str = Field(min_length=1, max_length=200)
    data: dict[str, Any]


class SampleDocument(BaseModel):
    guardrail_result: GuardrailRequestResult | None = None
    id: str = Field(min_length=1, max_length=128)
    caseid: str | None = Field(default=None, min_length=1, max_length=128)
    dataset_id: str | None = Field(default=None, min_length=1, max_length=128)
    dataset_version: int | None = Field(default=None, ge=1)
    input: dict[str, Any]
    reference: dict[str, Any]
    output: dict[str, Any]
    status: Literal['PASS', 'FAIL', 'ERROR']
    error: str | None = None
    latencyMs: float = Field(ge=0, allow_inf_nan=False)
    modelLatencyMs: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    costUsd: float = Field(default=0, ge=0, allow_inf_nan=False)
    scores: list[dict[str, Any]] = Field(max_length=100)
    trace: list[dict[str, Any]] = Field(max_length=200)

    @model_validator(mode='after')
    def scores_valid(self):
        ids = []
        for score in self.scores:
            value = score.get('value')
            if (not isinstance(score.get('scorerId'), str) or not score['scorerId'] or
                type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1 or
                type(score.get('passed')) is not bool or not isinstance(score.get('reason'), str)):
                raise ValueError('Invalid score')
            ids.append(score['scorerId'])
        if len(ids) != len(set(ids)):
            raise ValueError('Duplicate sample scorer')
        return self


class DatasetExecutionResult(BaseModel):
    dataset_id: str = Field(min_length=1, max_length=128)
    dataset_version: int = Field(ge=1)
    name: str
    sample_count: int = Field(ge=0)
    items: int = Field(ge=0)
    errors: int = Field(ge=0)
    status: Literal['QUEUED', 'RUNNING', 'COMPLETED', 'FAILED']


class ExperimentDocument(BaseModel):
    status: Literal['RUNNING', 'COMPLETED', 'FAILED']
    dataset_id: str
    dataset_version: int = Field(ge=1)
    items: int = Field(ge=0)
    errors: int = Field(ge=0)
    dataset_results: list[DatasetExecutionResult] | None = Field(default=None, max_length=20)


@router.get('/datasets')
def list_datasets(x_project_id: str = Header(min_length=1), offset: int = Query(0, ge=0, le=9900),
                  limit: int = Query(100, ge=1, le=100), service=Depends(get_service)):
    return service.page('datasets', x_project_id, offset=offset, limit=limit)


@router.get('/datasets/{ident}')
def get_dataset(ident: str, x_project_id: str = Header(min_length=1), service=Depends(get_service)):
    return public(service.storage.get('datasets', x_project_id, ident))


@router.get('/datasets/{ident}/versions/{version}')
def get_version(ident: str, version: int, x_project_id: str = Header(min_length=1), service=Depends(get_service)):
    return service.dataset_version(x_project_id, ident, version)


@router.post('/datasets/{ident}')
def save_dataset(ident: str, value: DatasetDocument, x_project_id: str = Header(min_length=1), service=Depends(get_service)):
    if value.id != ident:
        raise HTTPException(422, 'Dataset ID mismatch')
    if len(value.model_dump_json().encode()) > 8_000_000:
        raise HTTPException(413, 'Dataset exceeds 8 MB')
    from evaluation_backend.agent_evaluations import resource_type
    for content in (value.draft, *value.versions[-1:]):
        if content.guardrail and resource_type(service, x_project_id, 'evaluators', content.guardrail.scorer_id)['target_type'] != 'guardrail':
            raise HTTPException(422, 'Select a Guardrail evaluator for the Benchmark')
    return service.save_dataset(x_project_id, value)


@router.post('/traces')
@observed('trace.ingest', project_id='x_project_id')
def save_trace(value: TraceDocument, x_project_id: str = Header(min_length=1), service=Depends(get_service)):
    if len(value.model_dump_json().encode()) > 1_000_000:
        raise HTTPException(413, 'Trace exceeds 1 MB')
    policy = policy_for(service, x_project_id, value.evaluation_id)
    record = {**value.model_dump(), **trace_target(service, x_project_id, value.evaluation_id)}
    record['data'] = policy.trace_data(record['data'])
    if policy.restricted: record['name'] = 'Execution trace'
    return public(service.storage.put('traces', x_project_id, value.id, record))


@router.get('/traces')
def traces(evaluation_id: str, x_project_id: str = Header(min_length=1), offset: int = Query(0, ge=0, le=9900),
           limit: int = Query(100, ge=1, le=100), service=Depends(get_service)):
    return service.page('traces', x_project_id, filters={'evaluation_id': evaluation_id}, offset=offset, limit=limit)


@router.get('/traces/groups')
def trace_groups(evaluation_id: str, x_project_id: str = Header(min_length=1),
                 search: str = Query('', max_length=120), after: str | None = Query(None, max_length=128),
                 service=Depends(get_service)):
    return service.storage.trace_groups(x_project_id, evaluation_id, search=search.strip(), after=after)


@router.get('/traces/group')
def trace_group(evaluation_id: str, trace_id: str = Query(min_length=1, max_length=128),
                x_project_id: str = Header(min_length=1), service=Depends(get_service)):
    return service.storage.trace_group(x_project_id, evaluation_id, trace_id)


@router.get('/scores')
def scores(evaluation_id: str, x_project_id: str = Header(min_length=1), offset: int = Query(0, ge=0, le=9900),
           limit: int = Query(100, ge=1, le=100), service=Depends(get_service)):
    return service.scores(x_project_id, evaluation_id, offset=offset, limit=limit)


@router.post('/experiments/{ident}/samples')
@observed('sample.ingest', project_id='x_project_id', run_id='ident')
def save_sample(ident: str, value: SampleDocument, x_project_id: str = Header(min_length=1), service=Depends(get_service)):
    if len(value.model_dump_json().encode()) > 2_000_000:
        raise HTTPException(413, 'Sample exceeds 2 MB')
    # Deterministic IDs make a retry after an interrupted HTTP response safe.
    stamp = now()
    filtered = policy_for(service, x_project_id, ident).sample(value.model_dump())
    sample = {**filtered, 'evaluation_id': ident, 'sample_id': value.id, 'created_at': stamp}
    trace_id = json.dumps([ident, value.id])
    service.storage.put('traces', x_project_id, trace_id, {'id': trace_id, 'evaluation_id': ident,
        'sample_id': value.id, 'created_at': stamp, 'name': 'evaluation.sample',
        'data': {k: filtered[k] for k in ('trace', 'latencyMs', 'modelLatencyMs') if k in filtered},
        **trace_target(service, x_project_id, ident)})
    # The sample (including all scores) is the commit marker, written after its trace.
    return public(service.storage.put('samples', x_project_id, trace_id, sample))


@router.get('/experiments/{ident}/samples')
def samples(ident: str, x_project_id: str = Header(min_length=1), offset: int = Query(0, ge=0, le=9900),
            limit: int = Query(100, ge=1, le=100), dataset_id: str | None = None,
            binding_id: str | None = None, strategy: str | None = None,
            outcome: Literal['TP', 'FP', 'TN', 'FN', 'ERROR'] | None = None,
            columns: str | None = Query(None, max_length=30000),
            sort_by: Literal['scores', 'duration', 'guardrail_latency'] | None = None,
            sort_order: Literal['asc', 'desc'] = 'asc', service=Depends(get_service)):
    filters = {'evaluation_id': ident}
    for name, value in (('dataset_id', dataset_id), ('binding_id', binding_id),
                        ('strategy', strategy), ('outcome', outcome)):
        if value is not None:
            filters[name] = value
    if columns:
        from .sample_filters import COLUMNS
        try:
            parsed = json.loads(columns)
            if not isinstance(parsed, dict) or len(parsed) > 11:
                raise ValueError()
            for column, values in parsed.items():
                if column not in {*COLUMNS, 'input', 'response'} or not isinstance(values, list) or not 1 <= len(values) <= 100:
                    raise ValueError()
                if any(not isinstance(value, str) or len(value) > 4000 for value in values):
                    raise ValueError()
                if column in ('input', 'response') and len(values) != 1:
                    raise ValueError()
            filters['columns'] = parsed
        except (ValueError, TypeError):
            raise HTTPException(422, 'Invalid sample column filters') from None
    if sort_by:
        filters['sort'] = (sort_by, sort_order)
    context = legacy_guardrail_context(service, x_project_id, ident)
    if context:
        from evaluation_backend.guardrail_report import legacy_guardrail_evidence
        from .legacy_sample_filters import matching_samples, sort_latency
        special = {'strategy', 'outcome', 'binding_id', 'http_status', 'guardrail_latency'}
        if special.intersection(filters) or special.intersection(filters.get('columns', {})) or sort_by == 'guardrail_latency':
            projected = {key: filters.pop(key) for key in special if key in filters}
            ordinary_columns = filters.pop('columns', {})
            projected['columns'] = {key: ordinary_columns.pop(key) for key in special if key in ordinary_columns}
            if ordinary_columns:
                filters['columns'] = ordinary_columns
            if sort_by == 'guardrail_latency':
                filters.pop('sort', None)
            rows = legacy_guardrail_evidence(context, service.report_samples(x_project_id, ident, filters))[1]
            matching = matching_samples(rows, projected)
            if sort_by == 'guardrail_latency':
                matching = sort_latency(matching, sort_order)
            page = [public(service.storage.get('samples', x_project_id, json.dumps([ident, row.get('sample_id') or row['id']])))
                    for row in matching[offset:offset+limit]]
            return {'items': legacy_guardrail_evidence(context, page)[1], 'total': len(matching)}
        page = service.page('samples', x_project_id, filters=filters, offset=offset, limit=limit)
        return {**page, 'items': legacy_guardrail_evidence(context, page['items'])[1]}
    return service.page('samples', x_project_id, filters=filters, offset=offset, limit=limit)


def legacy_guardrail_context(service, project, ident):
    from evaluation_backend.guardrail_report import is_legacy_guardrail
    try:
        context = service.storage.get('run-contexts', project, ident)
    except NotFound:
        return None
    return context if is_legacy_guardrail(context) else None


@router.get('/experiments/{ident}/samples/filter-options')
def sample_filter_options(ident: str, column: str, x_project_id: str = Header(min_length=1),
                          dataset_id: str | None = None, search: str = Query('', max_length=200),
                          after: str | None = Query(None, max_length=4000), service=Depends(get_service)):
    from .sample_filters import COLUMNS
    if column not in COLUMNS:
        raise HTTPException(422, 'Unsupported sample filter column')
    if column in ('strategy', 'outcome', 'http_status', 'guardrail_latency'):
        context = legacy_guardrail_context(service, x_project_id, ident)
        if context:
            from evaluation_backend.guardrail_report import legacy_guardrail_evidence
            from .legacy_sample_filters import values
            rows = legacy_guardrail_evidence(context, service.report_samples(x_project_id, ident))[1]
            options = sorted({value for row in rows if not dataset_id or row.get('dataset_id') == dataset_id
                              for value in values(row, column)
                              if search.casefold() in value.casefold() and (after is None or value > after)})
            return {'items': options[:200], 'next_cursor': options[199] if len(options) > 200 else None}
    return service.storage.sample_filter_options(x_project_id, ident, column,
                                                dataset_id=dataset_id, search=search, after=after)


@router.post('/experiments/{ident}')
@observed('run.summary.save', project_id='x_project_id', run_id='ident')
def save_experiment(ident: str, value: ExperimentDocument, x_project_id: str = Header(min_length=1), service=Depends(get_service)):
    stamp = now()
    summary = {'updated_at': stamp}
    if value.status != 'RUNNING':
        summary.update(finished_at=stamp, score_summary=service.score_summary(x_project_id, ident))
    return public(service.storage.put('experiments', x_project_id, ident,
        {**value.model_dump(), **summary, 'id': ident, 'evaluation_id': ident, 'created_at': stamp}))


@router.get('/experiments/{ident}')
def get_experiment(ident: str, x_project_id: str = Header(min_length=1), service=Depends(get_service)):
    return public(service.storage.get('experiments', x_project_id, ident))


@router.get('/reports/{experiment_id}')
@observed('report.read', project_id='x_project_id', run_id='experiment_id')
def report(experiment_id: str, x_project_id: str = Header(min_length=1), offset: int = Query(0, ge=0, le=9900),
           limit: int = Query(100, ge=1, le=100), service=Depends(get_service), summary_only: bool = False):
    """Read by experiment/evaluation ID, not Kubernetes Job name. Results may be partial."""
    experiment = public(service.storage.get('experiments', x_project_id, experiment_id))
    try:
        context = service.storage.get('run-contexts', x_project_id, experiment_id)
    except NotFound:
        context = None
    rows = service.report_samples(x_project_id, experiment_id)
    samples = {'items': [], 'total': len(rows)} if summary_only else service.page(
        'samples', x_project_id, filters={'evaluation_id': experiment_id}, offset=offset, limit=limit)
    from evaluation_backend.aspects import aspect_results
    from evaluation_backend.guardrail_report import guardrail_report, is_legacy_guardrail, legacy_guardrail_evidence
    from evaluation_backend.guardrail_metrics import latency_summary
    if is_legacy_guardrail(context):
        projected_context, projected_rows = legacy_guardrail_evidence(context, rows)
        guardrail = guardrail_report(projected_context, projected_rows)
        if samples['items']:
            samples['items'] = legacy_guardrail_evidence(context, samples['items'])[1]
    else:
        guardrail = guardrail_report(context, rows)
    sample_latencies = []
    datasets = service.dataset_summary(experiment, context, rows, latencies=None if guardrail else sample_latencies)
    latency = guardrail['overall']['latency'] if guardrail else latency_summary(sample_latencies)
    return {**guardrail, **aspect_results(context, rows), 'evaluation_id': experiment_id, 'status': experiment['status'], 'experiment': experiment,
            'datasets': datasets, 'latency': latency,
            'results': samples['items'], 'total': samples['total'], 'offset': offset, 'limit': limit,
            'partial': experiment['status'] == 'RUNNING',
            'nextOffset': offset + limit if not summary_only and offset + limit < samples['total'] else None}


@router.delete('/catalog/{collection}/{ident}')
def archive_resource(collection: Literal['datasets', 'scorers', 'environments', 'targets'], ident: str,
                     x_project_id: str = Header(min_length=1), service=Depends(get_service)):
    return service.archive(x_project_id, collection, ident)


@router.post('/catalog/{collection}/{ident}/restore')
def restore_resource(collection: Literal['datasets', 'scorers', 'environments', 'targets'], ident: str,
                     x_project_id: str = Header(min_length=1), service=Depends(get_service)):
    return service.archive(x_project_id, collection, ident, False)
