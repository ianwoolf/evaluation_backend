"""Management-token protected type assignments and explicit v1 Agent migration."""
import hashlib
import json
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict

from evaluation_backend import agent_evaluations as v2
from evaluation_backend.cleanup_admin import authorize_admin
from evaluation_backend.environments import environment_version
from evaluation_backend.storage import NotFound
from evaluation_backend.storage.service import get_service
from evaluation_backend.target_configs import configured_datasets, load_config

router = APIRouter(prefix='/api/v1/evaluations/admin/data', dependencies=[Depends(authorize_admin)])


@router.get('/{resource}')
def inventory(resource: Literal['benchmarks', 'evaluators', 'targets'], x_project_id: v2.Project,
              offset: int = Query(0, ge=0, le=9900), service=Depends(get_service)):
    collection = {'benchmarks': 'datasets', 'evaluators': 'scorers', 'targets': 'targets'}[resource]
    page = service.page(collection, x_project_id, offset=offset, limit=100)
    items = []
    for record in page['items']:
        ident = record['id']
        if resource == 'targets':
            if record.get('kind') == 'AGENT':
                items.append({'id': ident, 'name': record['name']})
            continue
        versions = record['versions']
        items.append({'id': ident, 'name': record['draft']['name'],
                      'locked': resource == 'benchmarks' and any(v.get('evaluation_type') == 'guardrail' for v in versions),
                      **v2.resource_type(service, x_project_id, resource, ident)})
        items[-1]['id'] = ident
    return {'items': items, 'total': page['total']}


@router.post('/types/{resource}/{ident}')
def assign_type(resource: v2.TypeResource, ident: v2.Identifier, value: v2.SetTargetType,
                x_project_id: v2.Project, service=Depends(get_service)):
    return v2.set_target_type(resource, ident, value, x_project_id, service)


class Migration(BaseModel):
    model_config = ConfigDict(extra='forbid')
    target_type: v2.AgentType
    preview: str | None = None


def existing(service, collection, project, ident):
    try:
        return service.storage.get(collection, project, ident)
    except NotFound:
        return None


def matches(record, payload):
    return all(record.get(key) == value for key, value in payload.items())


@router.post('/migration/{ident}')
def migrate(ident: v2.Identifier, value: Migration, x_project_id: v2.Project, service=Depends(get_service)):
    project = x_project_id
    target = service.storage.get('targets', project, ident)
    if target.get('kind') != 'AGENT' or service.is_archived(project, 'targets', ident):
        raise HTTPException(422, 'Select an active Agent target')
    config = load_config(service, project, ident)
    if config.get('execution_mode') == 'guardrail' or config.get('scoring_mode') != 'installed' or config.get('data_source') != 'published':
        raise HTTPException(422, 'Migration requires a standard evaluation with installed scoring and published cases')

    blockers = []
    members = []
    versions = []
    for ref in configured_datasets(config):
        content = service.dataset_version(project, ref['dataset_id'], ref['dataset_version'])
        versions.append(content)
        ids = content.get('scorerIds', []) if config.get('scorer_selection') == 'dataset' else config.get('scorer_ids', [])
        pins = content.get('metadata', {}).get('evaluation', {}).get('scorers', {})
        evaluators = []
        for scorer_id in ids:
            version = str(pins.get(scorer_id, {}).get('version', ''))
            if not version.isdigit() or int(version) < 1:
                blockers.append(f"{ref['dataset_id']}: {scorer_id} has no pinned version. Select a version in the Agent Dataset editor.")
                continue
            evaluators.append({'scorer_id': scorer_id, 'scorer_version': int(version)})
        if not ids:
            blockers.append(f"{ref['dataset_id']}: no evaluators assigned")
        members.append({**ref, 'evaluators': evaluators})

    dataset_id = 'v1-' + hashlib.sha256(f'{ident}:{value.target_type}'.encode()).hexdigest()[:24]
    dataset = {'name': target['name'], 'target_type': value.target_type, 'benchmarks': members}
    defaults = {'target_type': value.target_type, 'dataset_id': dataset_id,
                'environment_id': config['environment_id'], 'environment_version': config.get('environment_version', 1)}
    try:
        draft = v2.SaveDataset.model_validate(dataset)
        settings = v2.SaveConfiguration.model_validate(defaults)
        if len({m['dataset_id'] for m in members}) != len(members):
            raise ValueError('Select each benchmark only once')
        v2.validate_target_types(service, project, members, value.target_type)
        v2.resolve_agent_bindings(service, project, members, versions)
        if service.is_archived(project, 'environments', settings.environment_id):
            raise ValueError('Runner profile is archived')
        environment_version(service, project, settings.environment_id, settings.environment_version)
    except HTTPException as error:
        blockers.append(str(error.detail))
    except (ValueError, NotFound) as error:
        blockers.append(str(error))

    saved_dataset = existing(service, 'agent-datasets', project, dataset_id)
    saved_config = existing(service, v2.CONFIG_COLLECTION, project, f'{ident}:{value.target_type}')
    if saved_dataset and not matches(saved_dataset, dataset):
        blockers.append('The destination Dataset already exists with different settings')
    if saved_config and not matches(saved_config, defaults):
        blockers.append('This target already has different v2 defaults')
    plan = {'dataset_id': dataset_id, 'dataset': dataset, 'defaults': defaults, 'blockers': blockers,
            'completed': bool(saved_dataset and saved_config and not blockers)}
    fingerprint = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
    if value.preview is not None:
        if plan['completed']:
            return {**plan, 'preview': fingerprint}
        if value.preview != fingerprint:
            raise HTTPException(409, 'Migration preview changed. Preview again before applying.')
        if blockers:
            raise HTTPException(422, 'Resolve the migration blockers before applying')
        if not saved_dataset:
            v2.save_dataset(dataset_id, draft, project, service)
        if not saved_config:
            v2.save_configuration(ident, settings, project, service)
        plan['completed'] = True
    return {**plan, 'preview': fingerprint}
