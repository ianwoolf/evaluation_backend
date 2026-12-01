"""Agent evaluation v2. Dataset membership and pins are separate from v1 configuration."""
from copy import deepcopy
import math
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from evaluation_backend.environments import environment_version
from evaluation_backend.executable_scorers import validate_execution
from evaluation_backend.runs import DatasetSelection, StartRun, authorize, kube, start_run
from evaluation_backend.storage import Conflict, NotFound
from evaluation_backend.storage.service import get_service, public

router = APIRouter(prefix='/api/v1/evaluations/agent-v2', dependencies=[Depends(authorize)])
Project = Annotated[str, Header(min_length=1)]
Identifier = Annotated[str, StringConstraints(pattern=r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$')]
Version = Annotated[int, Field(ge=1, strict=True)]
TargetType = Literal['guardrail', 'agent', 'workflow']
TypeResource = Literal['benchmarks', 'evaluators']
TYPE_COLLECTION = 'evaluation-target-types'
CONFIG_COLLECTION = 'agent-evaluation-configs'
AgentType = Literal['agent', 'workflow']


class EvaluatorPin(BaseModel):
    model_config = ConfigDict(extra='forbid')
    scorer_id: Identifier
    scorer_version: Version


class Benchmark(BaseModel):
    model_config = ConfigDict(extra='forbid')
    dataset_id: Identifier
    dataset_version: Version
    evaluators: list[EvaluatorPin] = Field(min_length=1, max_length=25)


class SaveDataset(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=200)
    revision: str | None = Field(default=None, min_length=1, max_length=128)
    target_type: AgentType | None = None
    benchmarks: list[Benchmark] = Field(min_length=1, max_length=20)


class RunDataset(BaseModel):
    model_config = ConfigDict(extra='forbid')
    dataset_revision: str = Field(min_length=1, max_length=128)
    target_id: Identifier
    target_version: Version
    environment_id: Identifier
    environment_version: Version


class SetTargetType(BaseModel):
    model_config = ConfigDict(extra='forbid')
    target_type: TargetType
    revision: str | None = Field(default=None, min_length=1, max_length=128)


class SaveConfiguration(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: str | None = Field(default=None, min_length=1, max_length=128)
    target_type: AgentType
    dataset_id: Identifier
    environment_id: Identifier
    environment_version: Version


def resource_type(service, project, resource, ident):
    try:
        return public(service.storage.get(TYPE_COLLECTION, project, resource + ':' + ident))
    except NotFound:
        return {'target_type': 'guardrail'}


@router.get('/target-types')
def target_types(x_project_id: Project, offset: int = Query(0, ge=0, le=9900),
                 limit: int = Query(100, ge=1, le=100), service=Depends(get_service)):
    return service.page(TYPE_COLLECTION, x_project_id, offset=offset, limit=limit)


@router.post('/target-types/{resource}/{ident}')
def set_target_type(resource: TypeResource, ident: Identifier, value: SetTargetType, x_project_id: Project,
                    service=Depends(get_service)):
    collection = 'datasets' if resource == 'benchmarks' else 'scorers'
    document = service.storage.get(collection, x_project_id, ident)
    if service.is_archived(x_project_id, collection, ident):
        raise HTTPException(422, 'Archived resources cannot be relabeled')
    if resource == 'benchmarks' and value.target_type != 'guardrail' and any(
            spec.get('evaluation_type') == 'guardrail' for spec in document['versions']):
        raise HTTPException(422, 'Direct Guardrail Scan benchmarks must stay Guardrail')
    key = resource + ':' + ident
    return public(service.storage.put(TYPE_COLLECTION, x_project_id, key,
        {'id': key, 'resource': resource, 'resource_id': ident, 'target_type': value.target_type},
        create=value.revision is None, revision=value.revision))


def validate_target_types(service, project, members, target_type):
    if target_type is None:  # Existing untyped v2 clients retain their previous behavior.
        return
    checked = set()
    for member in members:
        resources = [('benchmarks', member['dataset_id']), *[('evaluators', pin['scorer_id']) for pin in member['evaluators']]]
        for resource, ident in resources:
            if (resource, ident) in checked:
                continue
            if resource_type(service, project, resource, ident)['target_type'] != target_type:
                raise HTTPException(422, f'{ident} must have Target type {target_type}')
            checked.add((resource, ident))


def scorer_execution(spec):
    execution = spec.get('execution')
    if not execution and spec.get('repoUrl') and spec.get('scriptPath') and spec.get('commit'):
        execution = {'engine': 'git', 'repo_url': spec['repoUrl'], 'script_path': spec['scriptPath'], 'commit': spec['commit']}
    return validate_execution(execution) if execution else None


def scorer_threshold(spec):
    value = spec.get('threshold')
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1:
        raise ValueError('Evaluator threshold must be finite in [0,1]')
    return value


def evaluator_version(document, spec):
    script = (spec.get('execution') or {}).get('engine') == 'git' or bool(spec.get('repoUrl') and spec.get('scriptPath'))
    unavailable = None
    try:
        execution = scorer_execution(spec)
        if execution:
            scorer_threshold(spec)
    except ValueError:
        execution = None
        unavailable = 'Invalid evaluator execution or threshold'
    if not document.get('enabled', True):
        unavailable = 'Evaluator is disabled'
    elif execution is None and unavailable is None:
        unavailable = 'Publish Git execution with a pinned commit' if script else 'No executable configuration'
    return {'version': spec['version'], 'name': spec.get('name', document['id']),
            'engine': execution['engine'] if execution else 'git' if script else None,
            'unavailable': unavailable}


@router.get('/catalog/{collection}')
def catalog(collection: str, x_project_id: Project, offset: int = Query(0, ge=0, le=9900),
            limit: int = Query(100, ge=1, le=100), service=Depends(get_service)):
    aliases = {'targets': 'targets', 'benchmarks': 'datasets', 'evaluators': 'scorers', 'environments': 'environments'}
    if collection not in aliases:
        raise NotFound('Unknown Agent catalog')
    page = service.page(aliases[collection], x_project_id, offset=offset, limit=limit)
    items = []
    for doc in page['items']:
        if collection == 'targets':
            if doc['kind'] == 'AGENT':
                items.append({key: doc[key] for key in ('id', 'name', 'version')})
            continue
        versions = []
        for spec in doc['versions']:
            if collection == 'evaluators':
                versions.append(evaluator_version(doc, spec))
            elif collection == 'benchmarks':
                if spec.get('evaluation_type') == 'guardrail' or not spec['rows']:
                    continue
                pins = spec.get('metadata', {}).get('evaluation', {}).get('scorers', {})
                versions.append({'name': spec['name'], 'version': spec['version'], 'cases': len(spec['rows']),
                                 'suggested_evaluators': [{'scorer_id': ident, 'scorer_version': int(version)}
                                     for ident in spec.get('scorerIds', [])
                                     if (version := str(pins.get(ident, {}).get('version', ''))).isdigit() and int(version) > 0]})
            else:
                versions.append({key: spec[key] for key in ('name', 'version', 'modelId')})
        if versions:
            items.append({'id': doc['id'], 'versions': versions})
    # Pagination advances through the unfiltered source so filtered pages never drop later matches.
    return {'items': items, 'next_offset': offset + limit if offset + limit < page['total'] else None}


def resolve_agent_bindings(service, project, benchmarks, versions):
    documents = {}
    bindings = []
    for member, content in zip(benchmarks, versions, strict=True):
        ident = member['dataset_id']
        if service.is_archived(project, 'datasets', ident) or content.get('evaluation_type') == 'guardrail' or not content['rows']:
            raise ValueError(f'Benchmark {ident} must be active, published, nonempty and standard')
        pins = member['evaluators']
        configs = {}
        for pin in pins:
            scorer_id, version = pin['scorer_id'], pin['scorer_version']
            if scorer_id in configs:
                raise ValueError(f'Select only one version of evaluator {scorer_id} per benchmark')
            if scorer_id not in documents:
                if service.is_archived(project, 'scorers', scorer_id):
                    raise ValueError(f'Evaluator {scorer_id} is archived')
                try:
                    documents[scorer_id] = service.storage.get('scorers', project, scorer_id)
                except NotFound:
                    raise ValueError(f'Evaluator {scorer_id} is unavailable') from None
            doc = documents[scorer_id]
            spec = next((item for item in doc['versions'] if item['version'] == version), None)
            if not doc.get('enabled', True) or spec is None:
                raise ValueError(f'Evaluator {scorer_id} v{version} is disabled or unpublished')
            execution = scorer_execution(spec)
            if execution is None:
                raise ValueError(f'Evaluator {scorer_id} v{version} needs executable configuration and a pinned Git commit for scripts')
            configs[scorer_id] = {'version': str(version), 'threshold': scorer_threshold(spec), 'execution': execution}
        metadata = deepcopy(content.get('metadata') or {})
        evaluation = metadata.get('evaluation')
        metadata['evaluation'] = {**(evaluation if isinstance(evaluation, dict) else {}), 'scorers': configs}
        bindings.append({'scorer_ids': list(configs), 'scorer_metadata': metadata})
    return bindings


@router.get('/datasets')
def datasets(x_project_id: Project, offset: int = Query(0, ge=0, le=9900), limit: int = Query(100, ge=1, le=100),
             service=Depends(get_service)):
    return service.page('agent-datasets', x_project_id, offset=offset, limit=limit)


@router.get('/configurations')
def configurations(x_project_id: Project, offset: int = Query(0, ge=0, le=9900), limit: int = Query(100, ge=1, le=100),
                   service=Depends(get_service)):
    return service.page(CONFIG_COLLECTION, x_project_id, offset=offset, limit=limit)


@router.post('/configurations/{target_id}')
def save_configuration(target_id: Identifier, value: SaveConfiguration, x_project_id: Project, service=Depends(get_service)):
    target = service.storage.get('targets', x_project_id, target_id)
    if target['kind'] != 'AGENT' or service.is_archived(x_project_id, 'targets', target_id):
        raise HTTPException(422, 'Select an active Agent target')
    dataset = service.storage.get('agent-datasets', x_project_id, value.dataset_id)
    if (dataset.get('target_type') or 'agent') != value.target_type:
        raise HTTPException(422, 'Dataset target type must match the evaluation target type')
    members = dataset['benchmarks']
    validate_target_types(service, x_project_id, members, dataset.get('target_type'))
    versions = [service.dataset_version(x_project_id, member['dataset_id'], member['dataset_version']) for member in members]
    try:
        resolve_agent_bindings(service, x_project_id, members, versions)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    if service.is_archived(x_project_id, 'environments', value.environment_id):
        raise HTTPException(422, 'Select an active runner profile')
    environment_version(service, x_project_id, value.environment_id, value.environment_version)
    key = f'{target_id}:{value.target_type}'
    record = {'id': key, 'target_id': target_id, **value.model_dump(exclude={'revision'})}
    return public(service.storage.put(CONFIG_COLLECTION, x_project_id, key, record,
                                      create=value.revision is None, revision=value.revision))


@router.post('/datasets/{ident}')
def save_dataset(ident: Identifier, value: SaveDataset, x_project_id: Project, service=Depends(get_service)):
    members = [member.model_dump() for member in value.benchmarks]
    if len({member['dataset_id'] for member in members}) != len(members):
        raise HTTPException(422, 'Select each benchmark only once')
    versions = [service.dataset_version(x_project_id, m['dataset_id'], m['dataset_version']) for m in members]
    try:
        resolve_agent_bindings(service, x_project_id, members, versions)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    if value.revision is not None:
        current = service.storage.get('agent-datasets', x_project_id, ident)
        if current['_revision'] != value.revision:
            raise Conflict('Agent dataset changed; reload before saving')
        target_type = value.target_type or current.get('target_type')
    else:
        target_type = value.target_type
    validate_target_types(service, x_project_id, members, target_type)
    record = {'id': ident, 'name': value.name, 'benchmarks': members}
    if target_type:
        record['target_type'] = target_type
    return public(service.storage.put('agent-datasets', x_project_id, ident, record,
                                      create=value.revision is None, revision=value.revision))


@router.post('/datasets/{ident}/runs')
def run_dataset(ident: Identifier, value: RunDataset, x_project_id: Project,
                idempotency_key: Annotated[str, Header(min_length=16, max_length=128)],
                cluster=Depends(kube), service=Depends(get_service)):
    dataset = service.storage.get('agent-datasets', x_project_id, ident)
    if dataset['_revision'] != value.dataset_revision:
        raise Conflict('Agent dataset changed; reload before starting')
    members = dataset['benchmarks']
    validate_target_types(service, x_project_id, members, dataset.get('target_type'))
    selections = [DatasetSelection(dataset_id=m['dataset_id'], dataset_version=m['dataset_version']) for m in members]
    environment = environment_version(service, x_project_id, value.environment_id, value.environment_version)
    request = StartRun(target_id=value.target_id, name=dataset['name'], concurrency=1,
                       dataset_id=selections[0].dataset_id, dataset_version=selections[0].dataset_version, datasets=selections,
                       environment_id=value.environment_id, environment_version=value.environment_version,
                       model_id=environment['modelId'], scorer_selection='dataset',
                       scorer_ids=list(dict.fromkeys(pin['scorer_id'] for m in members for pin in m['evaluators'])),
                       scoring_mode='installed', snapshot={})
    plan = {'dataset_id': ident, 'revision': value.dataset_revision, 'target_version': value.target_version, 'benchmarks': members}
    return start_run(request, x_project_id, idempotency_key, cluster, service, agent_plan=plan)
