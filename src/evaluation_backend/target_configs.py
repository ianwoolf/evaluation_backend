"""Reusable target configuration; temporary sample content is never stored here."""
from evaluation_backend.guardrail_contracts import ProviderId
from evaluation_backend.observability import observed
from typing import Literal, Annotated
import re
from uuid import uuid4
from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from evaluation_backend.runs import authorize, start_run, StartRun, DatasetSelection, kube
from evaluation_backend.environments import environment_version
from evaluation_backend.targets import get_target, Target
from evaluation_backend.storage import NotFound, Conflict
from evaluation_backend.storage.service import get_service, public, now

router=APIRouter(prefix='/api/v1/evaluations',dependencies=[Depends(authorize)])


class ConfigDataset(BaseModel):
    model_config = ConfigDict(extra='forbid')
    dataset_id: str = Field(min_length=1, max_length=128)
    dataset_version: int = Field(ge=1, strict=True)


def configured_datasets(config):
    return config.get('datasets') or [{'dataset_id': config['dataset_id'], 'dataset_version': config['dataset_version']}]


from evaluation_backend.guardrail_contracts import GuardrailDatasetConfig

class ConfigBinding(GuardrailDatasetConfig):
    dataset_id: str = Field(min_length=1, max_length=128)
    dataset_version: int = Field(ge=1, strict=True)

class ComparisonEndpoint(BaseModel):
    model_config = ConfigDict(extra='forbid')
    provider: ProviderId
    guardrail_id: str = Field(min_length=1, max_length=128)


class TargetConfig(BaseModel):
    model_config=ConfigDict(extra='forbid')
    execution_mode: Literal['legacy','guardrail'] = 'legacy'
    guardrail_bindings: list[ConfigBinding] | None = Field(default=None, max_length=20)
    revision: str | None = None
    dataset_id: str = Field(min_length=1,max_length=128)
    dataset_version: int = Field(ge=1,strict=True)
    environment_id: str = Field(min_length=1,max_length=128)
    environment_version: int = Field(ge=1,strict=True)
    scoring_mode: Literal['mock','installed'] = 'mock'
    scorer_ids: list[str] = Field(default_factory=list,max_length=100)
    scorer_selection: Literal['shared','dataset'] = 'shared'
    data_source: Literal['published','upload'] = 'published'
    datasets: list[ConfigDataset] | None = Field(default=None, min_length=1, max_length=20)
    benchmark_dataset_name: str | None = Field(default=None, min_length=1, max_length=200)
    benchmark_names: dict[str, str] = Field(default_factory=dict, max_length=20)
    default_endpoint: ComparisonEndpoint | None = None


def valid_benchmark_name(name, used):
    return (bool(name) and name == name.strip() and len(name) <= 31
            and name.casefold() not in used and name.casefold() != 'history'
            and not name.startswith("'") and not name.endswith("'")
            and not re.search(r'[\[\]:*?/\\\x00-\x1f]', name))


def configured_benchmarks(config, schemas):
    refs = configured_datasets(config)
    names = config.get('benchmark_names') or {}
    if names.keys() - {ref['dataset_id'] for ref in refs}:
        raise HTTPException(422, 'Benchmark names must belong to configured datasets')
    used = set()
    for name in names.values():
        if not valid_benchmark_name(name, used):
            raise HTTPException(422, 'Benchmark names must be unique, valid Excel tab names (1–31 characters)')
        used.add(name.casefold())
    benchmarks = []
    for index, (ref, schema) in enumerate(zip(refs, schemas), 1):
        name = names.get(ref['dataset_id'])
        if name is None:
            name = str((schema or {}).get('name') or '').strip()
            if not valid_benchmark_name(name, used):
                name = f'Benchmark {index}'
                while name.casefold() in used:
                    name += '_'
            used.add(name.casefold())
        benchmarks.append({**ref, 'name': name})
    return benchmarks


def selection(project, ident, value, service, target=None):
    target = target or get_target(service, project, ident)
    if service.is_archived(project,'targets',ident):raise HTTPException(422,'Target is archived')
    if service.is_archived(project,'environments',value.environment_id):raise HTTPException(422,'Environment is archived; select an active environment')
    selected = configured_datasets(value.model_dump())
    if len({d['dataset_id'] for d in selected}) != len(selected):
        raise HTTPException(422, 'Select each dataset only once')
    if (value.dataset_id, value.dataset_version) != (selected[0]['dataset_id'], selected[0]['dataset_version']):
        raise HTTPException(422, 'Primary dataset must match the first configured dataset')
    datasets = [service.dataset_version(project,d['dataset_id'],d['dataset_version']) for d in selected]
    configured_benchmarks(value.model_dump(), datasets)
    if value.default_endpoint:
        from evaluation_backend.guardrail_registry import resolve
        resolve(value.default_endpoint.model_dump(), service, project)
    environment = environment_version(service,project,value.environment_id,value.environment_version)
    if value.execution_mode == 'guardrail':
        if value.data_source != 'published' or value.scoring_mode != 'installed': raise HTTPException(422, 'Guardrail evaluation requires published datasets and installed scorers')
        pairs = [(b.dataset_id,b.dataset_version) for b in value.guardrail_bindings or []]
        if len(pairs) != len(set(pairs)) or set(pairs) != {(d['dataset_id'],d['dataset_version']) for d in selected}:
            raise HTTPException(422, 'Configure exactly one scorer/aspect binding for each selected dataset')
        from evaluation_backend.guardrail_runs import resolve_bindings
        resolve_bindings(service, project, target, environment, [DatasetSelection(**d) for d in selected], datasets, [b.model_dump() for b in value.guardrail_bindings or []], validate_connection=False)
        return environment
    from evaluation_backend.scorer_selection import resolve_scorers
    try:
        for ref, dataset in zip(selected, datasets):
            resolve_scorers(ref['dataset_id'], dataset, selection=value.scorer_selection,
                            mode=value.scoring_mode, shared=value.scorer_ids, service=service, project=project)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    return environment


@router.get('/targets/{evaluation_id}/config')
def get_config(evaluation_id:str,x_project_id:str=Header(min_length=1),service=Depends(get_service)):
    config = public(load_config(service,x_project_id,evaluation_id))
    try:
        environment = environment_version(service, x_project_id, config['environment_id'], config.get('environment_version', 1)) if 'environment_id' in config else {}
    except NotFound:
        environment = {}
    refs = configured_datasets(config)
    schemas = []
    for ref in refs:
        try:
            schemas.append(service.dataset_version(x_project_id, ref['dataset_id'], ref['dataset_version']))
        except NotFound:
            schemas.append(None)
    return {**config, 'datasets': refs, 'benchmarks': configured_benchmarks(config, schemas),
            'concurrency': environment.get('runner', {}).get('concurrency', 1)}


@router.post('/targets/{ident}/config')
@observed('target_config.save', project_id='x_project_id', target_id='ident')
def save_config(ident:str,value:TargetConfig,x_project_id:str=Header(min_length=1),service=Depends(get_service)):
    if service.storage.get('targets',x_project_id,ident).get('evaluation_config'):
        raise Conflict('Use the unified Evaluation Configure form')
    environment=selection(x_project_id,ident,value,service)
    try:current=service.storage.get('target-configs',x_project_id,ident)
    except NotFound:current=None
    if (current and current['_revision']!=value.revision) or (not current and value.revision is not None):raise Conflict('Target config changed; reload before saving')
    record={**value.model_dump(exclude={'revision'}),'id':ident,'model_id':environment['modelId'],'updated_at':now()}
    record['datasets'] = configured_datasets(record)
    return public(service.storage.put('target-configs',x_project_id,ident,record,create=current is None,revision=value.revision))


class TriggerTarget(BaseModel):
    concurrency: int | None = Field(default=None, ge=1, strict=True)
    concurrency_group: str | None = Field(default=None, pattern=r'^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$')
    provider: ProviderId | None = None
    guardrail_id: str | None = Field(default=None,min_length=1,max_length=128)
    endpoint_url: str | None = Field(default=None, min_length=1, max_length=2048)
    model_config=ConfigDict(extra='forbid')
    name: str = Field(default='',max_length=200)
    config_revision: str | None = Field(
        default=None, min_length=1, max_length=128,
        description='Omit to use the latest saved configuration. To pin a configuration or use an upload, '
                    'copy the complete revision from GET /targets/{evaluation_id}/config, including any slash suffix.',
    )
    upload_id: str | None = Field(default=None,pattern=r'^upload-[a-f0-9]{32}$')
    datasets: list[DatasetSelection] | None = Field(default=None, min_length=1, max_length=20)


@router.post('/targets/{evaluation_id}/runs')
@observed('target.trigger', project_id='x_project_id', target_id='evaluation_id')
def trigger(
    evaluation_id: str, value: TriggerTarget | None = Body(default=None), x_project_id: str = Header(min_length=1),
    idempotency_key: str | None = Header(
        default=None, min_length=16, max_length=128,
        description='Optional. Generate a new random UUID (UUID v4) to safely retry the same request. '
                    'Without a key, each call creates a separate run.',
    ),
    service=Depends(get_service), cluster=Depends(kube),
):
    return trigger_target(evaluation_id, value or TriggerTarget(), x_project_id,
                          idempotency_key or str(uuid4()), service, cluster)


class TriggerEndpoint(BaseModel):
    model_config = ConfigDict(extra='forbid')
    provider: ProviderId | None = None
    guardrail_id: str | None = Field(default=None, min_length=1, max_length=128)
    endpoint_url: str | None = Field(default=None, min_length=1, max_length=2048)


class TriggerComparison(TriggerEndpoint):
    model_config = ConfigDict(extra='forbid')
    group_id: str = Field(pattern=r'^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$')
    levels: list[Annotated[int, Field(strict=True, ge=1)]] = Field(min_length=2, max_length=8)
    endpoints: list[TriggerEndpoint | None] | None = Field(default=None, min_length=2, max_length=8)
    config_revision: str = Field(min_length=1, max_length=128)
    datasets: list[DatasetSelection] | None = Field(default=None, min_length=1, max_length=20)


@router.post('/targets/{ident}/run-comparison')
def trigger_comparison(ident: str, value: TriggerComparison, x_project_id: str = Header(min_length=1),
                       service=Depends(get_service), cluster=Depends(kube)):
    if len(set(value.levels)) != len(value.levels):
        raise HTTPException(422, 'Choose 2–8 distinct positive concurrency levels')
    config = load_config(service, x_project_id, ident)
    if config['_revision'] != value.config_revision:
        raise Conflict('Target config changed; reload before triggering')
    shared = value.model_dump(exclude={'group_id', 'levels', 'endpoints'})
    connections = None
    comparison_plan = value.levels
    if value.endpoints is not None:
        if (get_target(service, x_project_id, ident)['kind'] != 'GUARDRAIL' or len(value.endpoints) != len(value.levels)
                or value.provider is not None or value.guardrail_id is not None or value.endpoint_url is not None):
            raise HTTPException(422, 'Specify exactly one endpoint per Guardrail comparison run')
        from evaluation_backend.guardrail_registry import resolve
        endpoints = [run_endpoint(config, endpoint or TriggerEndpoint(), service, x_project_id, guardrail=True)
                     for endpoint in value.endpoints]
        if any(endpoint['provider'] is None for endpoint in endpoints):
            raise HTTPException(422, 'Select an endpoint for each run or configure a default endpoint')
        connections = [resolve(endpoint, service, x_project_id) for endpoint in endpoints]
        comparison_plan = [{**endpoint, 'concurrency': level} for level, endpoint in zip(value.levels, endpoints)]
    runs = []
    connection = None
    for index, level in enumerate(value.levels):
        member_key = f'{value.group_id}:serial:{index}'
        options = {**shared, **endpoints[index]} if connections is not None else shared
        member = TriggerTarget(**options, concurrency=level, concurrency_group=value.group_id)
        runs.append(trigger_target(ident, member, x_project_id, member_key, service, cluster,
                                   config=config, comparison_plan=comparison_plan, group_index=index,
                                   connection=connections[index] if connections is not None else connection))
        if connections is None and index == 0 and config.get('execution_mode') == 'guardrail':
            context = service.storage.get('run-contexts', x_project_id, runs[0]['experiment_id'])
            connection = context['guardrail_connection']
    return {'items': runs}


def run_endpoint(config, options, service, project, *, guardrail):
    provider, guardrail_id = options.provider, options.guardrail_id
    if options.endpoint_url is not None:
        if guardrail_id is not None or not guardrail:
            raise HTTPException(422, 'Use endpoint_url without guardrail_id on a Guardrail evaluation')
        from evaluation_backend.guardrail_registry import resolve_url
        return resolve_url(options.endpoint_url, service, project, provider=provider, preferred=config.get('default_endpoint'))
    if provider is None and guardrail_id is None:
        return config.get('default_endpoint') or {'provider': None, 'guardrail_id': None}
    if provider is None or guardrail_id is None:
        raise HTTPException(422, 'Specify both provider and Guardrail endpoint')
    return {'provider': provider, 'guardrail_id': guardrail_id}


def trigger_target(ident, value, x_project_id, idempotency_key, service, cluster, *, config=None, comparison_plan=None, group_index=None, connection=None):
    config=config if config is not None else load_config(service,x_project_id,ident)
    if value.config_revision is not None and config['_revision'] != value.config_revision:
        raise Conflict('Target config changed; reload before triggering')
    selections = value.datasets or [DatasetSelection(**d, upload_id=value.upload_id) for d in configured_datasets(config)]
    if value.config_revision is None and any(selection.upload_id for selection in selections):
        raise HTTPException(422, 'config_revision is required when triggering with uploaded cases')
    allowed = {(d['dataset_id'], d['dataset_version']) for d in configured_datasets(config)}
    if config.get('execution_mode')=='guardrail' and (len(selections)!=len(allowed) or {(d.dataset_id,d.dataset_version) for d in selections}!=allowed):
        raise HTTPException(422, 'Every run of this Evaluation version must use all configured datasets')
    if any((d.dataset_id, d.dataset_version) not in allowed for d in selections):
        raise HTTPException(422, 'Dataset and version must be selected in Target configuration before triggering')
    if config.get('execution_mode')=='guardrail':
        uploads = {s.dataset_id: s.upload_id for s in selections}
        selections = [DatasetSelection(**d, upload_id=uploads[d['dataset_id']]) for d in configured_datasets(config)]
    if value.datasets is not None and value.upload_id:
        raise HTTPException(422, 'Specify uploads per dataset')
    if config['data_source'] == 'upload' and any(not s.upload_id for s in selections):
        raise HTTPException(422, 'Each dataset requires an upload in upload mode')
    per_dataset = config.get('execution_mode') == 'guardrail' or config.get('scorer_selection') == 'dataset' or value.datasets is not None
    endpoint = run_endpoint(config, value, service, x_project_id,
                            guardrail=get_target(service, x_project_id, ident)['kind'] == 'GUARDRAIL')
    request=StartRun(concurrency=value.concurrency, concurrency_group=value.concurrency_group, guardrail_provider=endpoint['provider'],guardrail_instance_id=endpoint['guardrail_id'],execution_mode=config.get("execution_mode","legacy"), config_revision=config["_revision"], guardrail_bindings=config.get("guardrail_bindings"), name=value.name,target_id=ident,dataset_id=selections[0].dataset_id,dataset_version=selections[0].dataset_version,
        environment_id=config['environment_id'],environment_version=config['environment_version'],model_id=config['model_id'],
        scorer_selection=config.get('scorer_selection','shared'),scorer_ids=config['scorer_ids'],scoring_mode=config['scoring_mode'],snapshot={},upload_id=None if per_dataset else value.upload_id,datasets=selections if per_dataset else None)
    return start_run(request,x_project_id,idempotency_key,cluster,service,
                     comparison_plan=comparison_plan,group_index=group_index,connection=connection)


def load_config(service, project, ident):
    try: target = service.storage.get('targets', project, ident)
    except NotFound: target = {}
    if target.get('evaluation_config'):
        dataset = selected_dataset(service, project, target)
        revision = target['_revision']
        if dataset and '_revision' in dataset:
            revision += '/' + dataset['_revision']
        return {**runtime_config(target, dataset), 'id':ident, 'version':target['version'], '_revision':revision}
    return service.storage.get('target-configs', project, ident)


class EvaluationRunSettings(BaseModel):
    model_config = ConfigDict(extra='forbid')
    evaluation_dataset_id: str = Field(min_length=1, max_length=200)
    legacy_config_revision: str | None = Field(default=None, min_length=1, max_length=128)
    legacy_benchmarks: list[ConfigDataset] | None = Field(default=None, min_length=1, max_length=20)
    environment_id: str = Field(min_length=1, max_length=128)
    environment_version: int = Field(ge=1, strict=True)
    default_endpoint: ComparisonEndpoint | None = None


class EvaluationConfiguration(BaseModel):
    model_config = ConfigDict(extra='forbid')
    target: Target
    config: EvaluationRunSettings | TargetConfig
    revision: str | None = None


def evaluation_dataset(target):
    """Read the owned dataset, adapting configurations saved before datasets had an identity."""
    if 'evaluation_dataset' in target:
        return target['evaluation_dataset']
    config = target.get('evaluation_config')
    if not config or config.get('execution_mode') != 'guardrail' or 'dataset_id' not in config:
        return None
    names = config.get('benchmark_names') or {}
    bindings = {(b['dataset_id'], b['dataset_version']): b for b in config.get('guardrail_bindings') or []}
    members = []
    for ref in configured_datasets(config):
        benchmark_id, version = ref['dataset_id'], ref['dataset_version']
        binding = bindings.get((benchmark_id, version))
        evaluator = {key: binding[key] for key in GuardrailDatasetConfig.model_fields} if binding else None
        members.append({'benchmark_id': benchmark_id, 'benchmark_version': version,
                        'tab_name': names.get(benchmark_id), 'evaluator': evaluator})
    return {'id': 'dataset-' + target['id'], 'evaluation_id': target['id'],
            'name': config.get('benchmark_dataset_name') or target['name'], 'benchmarks': members}


def runtime_config(target, dataset=None):
    """Keep the run and upload contracts stable while sourcing bindings from the owned dataset."""
    config = target['evaluation_config']
    dataset = dataset or evaluation_dataset(target)
    if dataset is None:
        return config
    refs = [{'dataset_id': b['benchmark_id'], 'dataset_version': b['benchmark_version']}
            for b in dataset['benchmarks']]
    return {**config, **refs[0], 'datasets': refs, 'benchmark_dataset_name': dataset['name'],
            'benchmark_names': {b['benchmark_id']: b['tab_name'] for b in dataset['benchmarks'] if b['tab_name']},
            'guardrail_bindings': [{**ref, **member['evaluator']} for ref, member in zip(refs, dataset['benchmarks'])
                                   if member['evaluator'] is not None]}


def selected_dataset(service, project, target):
    if ident := target.get('evaluation_dataset_id'):
        return service.storage.get('evaluation-datasets', project, ident)
    legacy = evaluation_dataset(target)
    if legacy:
        try:
            return service.storage.get('evaluation-datasets', project, legacy['id'])
        except NotFound:
            pass
    return legacy


def with_evaluation_dataset(target, service, project):
    dataset = selected_dataset(service, project, target)
    if dataset is None:
        return target
    return {**target, 'evaluation_dataset': public(dataset), 'evaluation_config': runtime_config(target, dataset)}


class DatasetMember(BaseModel):
    model_config = ConfigDict(extra='forbid')
    benchmark_id: str = Field(min_length=1, max_length=128)
    benchmark_version: int = Field(ge=1, strict=True)
    tab_name: str | None = None
    evaluator: GuardrailDatasetConfig


class SaveEvaluationDataset(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str = Field(min_length=1, max_length=200)
    benchmarks: list[DatasetMember] = Field(min_length=1, max_length=20)
    revision: str | None = None


def legacy_guardrail_dataset(service, project, target):
    """Display older Guardrail evaluations using their original scoring contract."""
    if target.get('kind') != 'GUARDRAIL' or target.get('evaluation_dataset_id'):
        return None
    try:
        config = load_config(service, project, target['id'])
    except NotFound:
        return None
    if config.get('execution_mode') == 'guardrail' or not config.get('dataset_id'):
        return None
    members = []
    for ref in configured_datasets(config):
        ident, version = ref['dataset_id'], ref['dataset_version']
        try:
            schema = service.dataset_version(project, ident, version)
        except NotFound:
            schema = {}
        ids = schema.get('scorerIds', []) if config.get('scorer_selection') == 'dataset' else config.get('scorer_ids', [])
        pins = schema.get('metadata', {}).get('evaluation', {}).get('scorers', {})
        evaluators = [{'scorer_id': scorer, 'scorer_version': str(pins.get(scorer, {}).get('version') or '')}
                      for scorer in ids]
        members.append({'benchmark_id': ident, 'benchmark_version': version, 'evaluator': None,
                        'tab_name': (config.get('benchmark_names') or {}).get(ident), 'legacy_evaluators': evaluators})
    return {'id': 'dataset-' + target['id'], 'evaluation_id': target['id'], 'legacy_read_only': True,
            'name': config.get('benchmark_dataset_name') or target['name'], 'benchmarks': members}


def dataset_catalog(service, project, *, include_legacy=False):
    records = {}
    for collection in ('evaluation-datasets', 'targets'):
        offset = 0
        while True:
            page = service.page(collection, project, offset=offset, limit=100)
            for item in page['items']:
                dataset = item if collection == 'evaluation-datasets' else evaluation_dataset(item)
                if dataset and dataset.get('execution_mode') != 'legacy' and dataset.get('target_type') not in ('agent', 'workflow'):
                    records.setdefault(dataset['id'], dataset)
                elif include_legacy and collection == 'targets' and not dataset:
                    legacy = legacy_guardrail_dataset(service, project, item)
                    if legacy:
                        records.setdefault(legacy['id'], legacy)
            offset += len(page['items'])
            if not page['items'] or offset >= page['total']:
                break
    return records


@router.get('/evaluation-datasets')
def list_evaluation_datasets(x_project_id: str = Header(min_length=1), service=Depends(get_service),
                             offset: int = Query(0, ge=0, le=9900), limit: int = Query(100, ge=1, le=100),
                             include_legacy: bool = False):
    records = dataset_catalog(service, x_project_id, include_legacy=include_legacy)
    items = sorted(records.values(), key=lambda item: (item['name'].casefold(), item['id']))
    return {'items': items[offset:offset+limit], 'total': len(items)}


@router.get('/evaluation-datasets/{dataset_id}')
def read_evaluation_dataset(dataset_id: str, x_project_id: str = Header(min_length=1), service=Depends(get_service)):
    try:
        return public(service.storage.get('evaluation-datasets', x_project_id, dataset_id))
    except NotFound:
        if not dataset_id.startswith('dataset-'):
            raise
    owner = dataset_id.removeprefix('dataset-')
    if service.is_archived(x_project_id, 'targets', owner):
        raise NotFound('Evaluation dataset not found')
    dataset = evaluation_dataset(service.storage.get('targets', x_project_id, owner))
    if not dataset or dataset['id'] != dataset_id:
        raise NotFound('Evaluation dataset not found')
    return dataset


@router.post('/evaluation-datasets/{ident}')
def save_evaluation_dataset(ident: str, value: SaveEvaluationDataset, x_project_id: str = Header(min_length=1),
                            service=Depends(get_service)):
    if not re.fullmatch(r'dataset-[A-Za-z0-9_.-]{1,128}', ident) or not value.name.strip():
        raise HTTPException(422, 'Specify a valid dataset ID and name')
    dataset = {'id': ident, **value.model_dump(exclude={'revision'})}
    dataset['name'] = value.name.strip()
    config = runtime_config({'evaluation_config': {}, 'evaluation_dataset': dataset})
    refs = config['datasets']
    if len({ref['dataset_id'] for ref in refs}) != len(refs):
        raise HTTPException(422, 'Select each benchmark only once')
    schemas = [service.dataset_version(x_project_id, ref['dataset_id'], ref['dataset_version']) for ref in refs]
    configured_benchmarks(config, schemas)
    from evaluation_backend.guardrail_runs import resolve_bindings
    resolve_bindings(service, x_project_id, {'kind': 'GUARDRAIL'}, {'modelId': 'none'},
                     [DatasetSelection(**ref) for ref in refs], schemas, config['guardrail_bindings'], validate_connection=False)
    return public(service.storage.put('evaluation-datasets', x_project_id, ident, dataset,
                                      create=value.revision is None, revision=value.revision))


@router.post('/targets/{ident}/configuration')
def save_configuration(ident:str, value:EvaluationConfiguration, x_project_id:str=Header(min_length=1), service=Depends(get_service)):
    if value.target.id != ident: raise HTTPException(422, 'Configuration ID must match URL')
    try: current = service.storage.get('targets', x_project_id, ident)
    except NotFound: current = None
    if (current and current['_revision'] != value.revision) or (not current and value.revision is not None):
        raise Conflict('Evaluation changed; reload before saving')
    if isinstance(value.config, EvaluationRunSettings):
        dataset_id = value.config.evaluation_dataset_id
        dataset = dataset_catalog(service, x_project_id).get(dataset_id)
        if dataset is None:
            legacy = legacy_guardrail_dataset(service, x_project_id, current) if current else None
            if not legacy or legacy['id'] != dataset_id:
                raise HTTPException(422, 'Select an available dataset')
            previous = load_config(service, x_project_id, ident)
            if previous['_revision'] != value.config.legacy_config_revision:
                raise Conflict('Legacy evaluation configuration changed; reload before saving')
            normalized = {key: previous[key] for key in TargetConfig.model_fields
                          if key != 'revision' and key in previous}
            normalized.update(environment_id=value.config.environment_id,
                              environment_version=value.config.environment_version)
            if value.config.legacy_benchmarks is not None:
                refs = [ref.model_dump() for ref in value.config.legacy_benchmarks]
                from evaluation_backend.agent_evaluations import resource_type
                original = {ref['dataset_id']: ref for ref in configured_datasets(previous)}
                for ref in refs:
                    old = original.get(ref['dataset_id'])
                    schema = service.dataset_version(x_project_id, ref['dataset_id'], ref['dataset_version'])
                    if schema.get('evaluation_type') == 'guardrail':
                        raise HTTPException(422, 'Use a standard Benchmark version for a legacy evaluation')
                    if ref != old and resource_type(service, x_project_id, 'benchmarks', ref['dataset_id'])['target_type'] != 'guardrail':
                        raise HTTPException(422, 'Select a Guardrail Benchmark')
                    if ref != old and previous.get('scoring_mode') == 'installed' and previous.get('scorer_selection') == 'dataset':
                        scorers = schema.get('scorerIds', [])
                        if len(scorers) != 1 or resource_type(service, x_project_id, 'evaluators', scorers[0])['target_type'] != 'guardrail':
                            raise HTTPException(422, f"{ref['dataset_id']} must use exactly one Guardrail evaluator")
                selected_ids = {ref['dataset_id'] for ref in refs}
                names = {key: name for key, name in (previous.get('benchmark_names') or {}).items() if key in selected_ids}
                normalized.update({**refs[0], 'datasets': refs, 'benchmark_names': names})
            config_value = TargetConfig.model_validate(normalized)
            dataset_id = None  # Keep the original execution contract embedded on this target.
        else:
            if value.config.legacy_benchmarks is not None:
                raise HTTPException(422, 'Legacy benchmark versions belong to a legacy Guardrail dataset')
            settings = value.config.model_dump(exclude={'evaluation_dataset_id', 'legacy_config_revision', 'legacy_benchmarks'})
            settings.update(execution_mode='guardrail', scoring_mode='installed', scorer_selection='dataset')
            normalized = runtime_config({'evaluation_config':settings, 'evaluation_dataset':dataset})
            config_value = TargetConfig.model_validate(normalized)
    else:
        dataset_id = None
        config_value = value.config
    environment = selection(x_project_id, ident, config_value, service, target=value.target.model_dump())
    config = {**config_value.model_dump(exclude={'revision'}), 'model_id':environment['modelId'], 'updated_at':now()}
    config['datasets'] = configured_datasets(config)
    from evaluation_backend.targets import Target as TargetDefinition, target_versions, published_versions
    identity = TargetDefinition.model_validate({k:current[k] for k in TargetDefinition.model_fields if k in current}).model_dump(mode='json') if current else value.target.model_dump(mode='json')
    record = {**identity, 'evaluation_config': config}
    record['versions'] = target_versions(current) if current else published_versions(service, x_project_id, None, record)
    if dataset_id is not None:
        try:
            service.storage.get('evaluation-datasets', x_project_id, dataset_id)
        except NotFound:
            # Promote a legacy dataset once, preserving its ID and benchmark references.
            try:
                service.storage.put('evaluation-datasets', x_project_id, dataset_id, dataset, create=True)
            except Conflict:
                pass  # A concurrent save already promoted it.
        record['evaluation_dataset_id'] = dataset_id
        owned = evaluation_dataset(current) if current else None
        if owned and owned['id'] != dataset_id:
            record['evaluation_dataset'] = owned
    elif owned := evaluation_dataset(record):
        record['evaluation_dataset'] = owned
    if 'evaluation_dataset' in record or dataset_id is not None:
        record['evaluation_config'] = {key: val for key, val in config.items() if key not in {
            'datasets', 'dataset_id', 'dataset_version', 'benchmark_dataset_name', 'benchmark_names', 'guardrail_bindings'}}
    saved = service.storage.put('targets', x_project_id, ident, record, create=current is None, revision=value.revision)
    return with_evaluation_dataset(public(saved), service, x_project_id)
