"""Server-owned target catalog and trusted run telemetry metadata."""
import json
import os
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from evaluation_backend.guardrail_contracts import ProviderId
from evaluation_backend.runs import authorize
from evaluation_backend.storage import Conflict, NotFound
from evaluation_backend.storage.service import get_service, public
from evaluation_backend.observability import observed
from evaluation_backend.agent_target import AgentProtocol, ComponentRef
from evaluation_backend.target_runtime import AgentConfig, config_hash
from pydantic import model_validator


class Target(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str = Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$')
    name: str = Field(min_length=1, max_length=200)
    kind: Literal['GUARDRAIL', 'AGENT'] = 'GUARDRAIL'
    protocol: AgentProtocol | None = None
    components: list[ComponentRef] | None = Field(default=None, max_length=200)
    agent_config: AgentConfig | None = None
    runtime_profile: dict | None = None
    provider: ProviderId | None = None
    version: int = Field(ge=1, strict=True)
    definition: str = Field(default='', max_length=4000)
    guardrail_id: str | None = Field(default=None, pattern=r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$')


    @model_validator(mode='after')
    def managed_identity(self):
        if self.agent_config:
            if self.kind != 'AGENT' or self.protocol != 'http':
                raise ValueError('Managed Codex requires an HTTP Agent Target')
            c = self.agent_config
            self.components = [ComponentRef(kind='agent', id=c.agent_id, version=c.agent_version),
                               ComponentRef(kind='prompt', id=c.prompt_id, version=c.prompt_version)]
        return self


def version_snapshot(value):
    snapshot = Target.model_validate({k: value[k] for k in Target.model_fields if k in value}).model_dump(mode='json')
    if snapshot.get('agent_config'):
        snapshot['config_hash'] = config_hash(snapshot['agent_config'])
    return snapshot


def target_versions(current):
    if not current:
        return []
    return current.get('versions') or [version_snapshot(current)]


def published_versions(service, project, current, record):
    history = target_versions(current)
    cfg = record.get('agent_config')
    if cfg:
        from evaluation_backend.target_runtime import profile
        record['runtime_profile'] = profile(service, project, AgentConfig.model_validate(cfg))
        for old in history:
            previous = old.get('agent_config')
            if previous and (previous['agent_id'], previous['agent_version']) == (cfg['agent_id'], cfg['agent_version']) and (previous != cfg or old.get('runtime_profile') != record['runtime_profile']):
                raise Conflict('Agent configuration changed; publish a new Agent version')
            if previous and (previous['prompt_id'], previous['prompt_version']) == (cfg['prompt_id'], cfg['prompt_version']) and previous['prompt'] != cfg['prompt']:
                raise Conflict('Prompt text changed; publish a new prompt version')
    return [*history, version_snapshot(record)]


def get_target(service, project, ident):
    value = service.storage.get('targets', project, ident)
    return Target.model_validate({k:value[k] for k in Target.model_fields if k in value}).model_dump()


class SaveTarget(Target):
    revision: str | None = None


router = APIRouter(prefix='/api/v1/evaluations', dependencies=[Depends(authorize)])


@router.get('/targets')
def target_catalog(x_project_id: str = Header(min_length=1), offset: int = Query(0, ge=0, le=9900),
                   limit: int = Query(100, ge=1, le=100), service=Depends(get_service)):
    from evaluation_backend.target_configs import with_evaluation_dataset
    result = service.page('targets', x_project_id, offset=offset, limit=limit)
    return {**result, 'items': [with_evaluation_dataset(item, service, x_project_id) for item in result['items']]}


@router.get('/targets/{ident}')
def read_target(ident: str, x_project_id: str = Header(min_length=1), service=Depends(get_service)):
    from evaluation_backend.target_configs import with_evaluation_dataset
    return with_evaluation_dataset(public(service.storage.get('targets', x_project_id, ident)), service, x_project_id)


@router.post('/targets/{ident}')
@observed('target.save', project_id='x_project_id', target_id='ident')
def save_target(ident: str, value: SaveTarget, x_project_id: str = Header(min_length=1), service=Depends(get_service)):
    from evaluation_backend.target_configs import with_evaluation_dataset
    if ident != value.id:
        raise HTTPException(422, 'Target ID must match the URL')
    try:
        current = service.storage.get('targets', x_project_id, ident)
    except NotFound:
        current = None
    if (current and value.revision != current['_revision']) or (not current and value.revision is not None):
        raise Conflict('Target changed; reload before saving')
    if current and value.version <= current['version']:
        raise Conflict('Target version must increase when updating')
    configuration = {key: current[key] for key in ('evaluation_config', 'evaluation_dataset', 'evaluation_dataset_id') if current and key in current}
    record = {**value.model_dump(mode='json', exclude={'revision'}), **configuration}
    record['versions'] = published_versions(service, x_project_id, current, record)
    saved = service.storage.put('targets', x_project_id, ident, record,
                                create=current is None, revision=value.revision)
    return with_evaluation_dataset(public(saved), service, x_project_id)


def target_metadata(value):
    target = Target.model_validate(value).model_dump()
    keys = ('id', 'name', 'kind', 'provider', 'version')
    return {**{key: target[key] for key in keys},
            **{key: target[key] for key in ('protocol', 'components') if target[key] is not None}}


def env_target(env=None):
    env = os.environ if env is None else env
    raw = env.get('EVAL_TARGET_SNAPSHOT')
    return target_metadata(json.loads(raw)) if raw else None


def trace_target(service, project, evaluation):
    from evaluation_backend.storage import NotFound
    if os.getenv('EVAL_COLLECTOR_LOCAL') == 'true':
        value = env_target()
    else:
        try: value = service.storage.get('run-contexts', project, evaluation).get('target')
        except NotFound: value = None
    return {'target': target_metadata(value)} if value else {}


@router.get('/targets/{ident}/versions')
def read_versions(ident: str, x_project_id: str = Header(), service=Depends(get_service)):
    return {'items': target_versions(service.storage.get('targets', x_project_id, ident))}
