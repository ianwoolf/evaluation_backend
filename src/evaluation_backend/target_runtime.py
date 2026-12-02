"""Versioned, standalone Agent instances, independent of evaluation Jobs."""
import base64
import hashlib
import json
from pathlib import PurePosixPath

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from evaluation_backend.agent_registry import read_registry
from evaluation_backend.agent_target import Identifier
from evaluation_backend.runs import authorize, kube
from evaluation_backend.storage.service import get_service


class AgentConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')
    runtime: str = Field(default='codex', pattern='^codex$')
    agent_id: Identifier
    agent_version: Identifier
    model_id: Identifier
    prompt_id: Identifier
    prompt_version: Identifier
    prompt: str = Field(min_length=1, max_length=24000)
    files: dict[str, str] = Field(default_factory=dict, max_length=20)
    output_schema: dict | None = None
    timeout_seconds: int = Field(default=150, ge=10, le=300)

    @model_validator(mode='after')
    def validate_files(self):
        if self.output_schema is not None:
            import jsonschema
            try:
                jsonschema.Draft202012Validator.check_schema(self.output_schema)
            except jsonschema.exceptions.SchemaError:
                raise ValueError('Invalid output JSON schema') from None
            if '$ref' in json.dumps(self.output_schema):
                raise ValueError('Output schema references are not supported')
        for name, text in self.files.items():
            path = PurePosixPath(name)
            if path.is_absolute() or len(path.parts) != 1 or name in {'.', '..', 'AGENTS.md', 'schema.json', 'result.json'} or '/' in name or '\\' in name or '\x00' in name or len(text) > 64000:
                raise ValueError('Workspace files must use ordinary filenames; reserved files are not allowed')
        if len(json.dumps(self.model_dump()).encode()) > 200000:
            raise ValueError('Agent configuration exceeds 200 KB')
        return self


def config_hash(config):
    return hashlib.sha256(json.dumps(config, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def runtime_name(project, ident):
    return 'agent-' + hashlib.sha256((project + '\0' + ident).encode()).hexdigest()[:24]


def profile(service, project, config):
    registry, _ = read_registry(service, project)
    value = registry.runtime_profiles.get(config.model_id)
    if value is None:
        raise HTTPException(422, 'This model has no managed Codex runtime profile')
    return value.model_dump(exclude_unset=True, exclude_none=True)


def build_runtime(project, ident, version, config, p, namespace='evaluation'):
    name = runtime_name(project, ident)
    labels = {'app': name, 'agenteval.io/managed-agent': 'true'}
    annotations = {'agenteval.io/project': project, 'agenteval.io/target': ident,
                   'agenteval.io/version': str(version), 'agenteval.io/config-hash': config_hash(config.model_dump())}
    env = [{'name': 'EVAL_AGENT_CONFIG', 'value': config.model_dump_json()},
           {'name': 'EVAL_CODEX_MODEL', 'value': p['model']},
           {'name': 'EVAL_CODEX_BASE_URL', 'value': p['base_url']},
           {'name': 'EVAL_CODEX_TIMEOUT_SECONDS', 'value': str(config.timeout_seconds)},
           {'name': 'CODEX_HOME', 'value': '/tmp/codex'},
           {'name': 'EVAL_CODEX_GLM_API_KEY', 'valueFrom': {'secretKeyRef': {'name': p['secret'], 'key': 'token'}}},
           {'name': 'EVAL_CODEX_TOKEN', 'valueFrom': {'secretKeyRef': {'name': p.get('access_secret', 'codex-agent-token'), 'key': 'token'}}}]
    deployment = {'apiVersion': 'apps/v1', 'kind': 'Deployment', 'metadata': {'name': name, 'namespace': namespace, 'labels': labels, 'annotations': annotations},
        'spec': {'replicas': 1, 'selector': {'matchLabels': labels}, 'template': {'metadata': {'labels': labels, 'annotations': annotations}, 'spec': {
            'automountServiceAccountToken': False,
            'securityContext': {'runAsNonRoot': True, 'runAsUser': 10001, 'runAsGroup': 10001, 'fsGroup': 10001},
            'containers': [{'name': 'agent', 'image': p['image'], 'imagePullPolicy': 'IfNotPresent',
                'command': ['python', '-m', 'uvicorn', 'agent:app', '--host', '0.0.0.0', '--port', '8003'],
                'env': env, 'ports': [{'containerPort': 8003}],
                'readinessProbe': {'httpGet': {'path': '/health', 'port': 8003}, 'periodSeconds': 3},
                'resources': {'requests': {'cpu': '100m', 'memory': '256Mi'}, 'limits': {'cpu': '2', 'memory': '1Gi'}},
                'securityContext': {'allowPrivilegeEscalation': False, 'readOnlyRootFilesystem': True, 'capabilities': {'drop': ['ALL']}},
                'volumeMounts': [{'name': 'scratch', 'mountPath': '/tmp'}]}],
            'volumes': [{'name': 'scratch', 'emptyDir': {'sizeLimit': '512Mi'}}]}}}}
    service = {'apiVersion': 'v1', 'kind': 'Service', 'metadata': {'name': name, 'namespace': namespace, 'labels': labels, 'annotations': annotations},
               'spec': {'selector': labels, 'ports': [{'port': 8003, 'targetPort': 8003}]}}
    return deployment, service


router = APIRouter(prefix='/api/v1/evaluations', dependencies=[Depends(authorize)])


def target(service, project, ident):
    if service.is_archived(project, 'targets', ident):
        raise HTTPException(404, 'Target is archived')
    return service.storage.get('targets', project, ident)


def paths(cluster, project, ident):
    name = runtime_name(project, ident)
    return (f'/apis/apps/v1/namespaces/{cluster.namespace}/deployments/{name}',
            f'/api/v1/namespaces/{cluster.namespace}/services/{name}')


def owned_resource(cluster, path, project, ident):
    try:
        value = cluster.call('GET', path)
    except HTTPException as error:
        if error.status_code == 404:
            return None
        raise
    a = value['metadata'].get('annotations', {})
    if a.get('agenteval.io/project') != project or a.get('agenteval.io/target') != ident:
        raise HTTPException(409, 'Resource is not owned by this Target')
    return value


def state(cluster, project, t):
    if not t.get('agent_config'):
        return {'status': 'External', 'message': 'Externally managed endpoint; no managed instance', 'version': None}
    dep = owned_resource(cluster, paths(cluster, project, t['id'])[0], project, t['id'])
    if dep is None:
        return {'status': 'Stopped', 'version': None}
    if dep['metadata'].get('deletionTimestamp'):
        return {'status': 'Stopping', 'version': int(dep['metadata']['annotations']['agenteval.io/version'])}
    a = dep['metadata']['annotations']
    v = int(a['agenteval.io/version'])
    ready = bool(dep.get('status', {}).get('availableReplicas', 0))
    return {'status': 'Running' if ready else 'Starting', 'version': v, 'name': dep['metadata']['name'],
            'config_hash': a['agenteval.io/config-hash'], 'stale': v != t['version'],
            'runtime': 'Kubernetes', 'endpoint': f"http://{dep['metadata']['name']}.{cluster.namespace}.svc.cluster.local:8003/invoke"}


@router.get('/agent-runtime-profiles')
def public_profiles(x_project_id: str = Header(min_length=1), service=Depends(get_service)):
    registry, _ = read_registry(service, x_project_id)
    return {'items': [{'model_id': key, 'model': value.model, 'runtime': 'codex'}
                      for key, value in registry.runtime_profiles.items()]}


@router.get('/targets/{ident}/instance')
def get_instance(ident: str, x_project_id: str = Header(), service=Depends(get_service), cluster=Depends(kube)):
    return state(cluster, x_project_id, target(service, x_project_id, ident))


class StartInstance(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: int = Field(ge=1)


@router.post('/targets/{ident}/instance')
def start_instance(ident: str, body: StartInstance, x_project_id: str = Header(), service=Depends(get_service), cluster=Depends(kube)):
    t = target(service, x_project_id, ident)
    if body.version != t['version']:
        raise HTTPException(409, 'Target changed; reload before starting')
    if not t.get('agent_config'):
        raise HTTPException(422, 'External Targets cannot be started here')
    if cluster.namespace == 'docker':
        raise HTTPException(422, 'Managed Agent instances require Kubernetes')
    current = state(cluster, x_project_id, t)
    if current['status'] != 'Stopped':
        if current['status'] == 'Stopping':
            raise HTTPException(409, 'Previous instance is stopping; wait before starting again')
        if current.get('stale'):
            raise HTTPException(409, 'Stop the previous instance before starting this version')
        return current
    cfg = AgentConfig.model_validate(t['agent_config'])
    d, s = build_runtime(x_project_id, ident, t['version'], cfg, t.get('runtime_profile') or profile(service, x_project_id, cfg), cluster.namespace)
    dp, sp = paths(cluster, x_project_id, ident)
    existing = owned_resource(cluster, sp, x_project_id, ident)
    if existing is None:
        cluster.call('POST', sp.rsplit('/', 1)[0], json=s)
    try:
        cluster.call('POST', dp.rsplit('/', 1)[0], json=d)
    except HTTPException as error:
        if error.status_code != 409:
            if existing is None:
                cluster.call('DELETE', sp)
            raise
    return state(cluster, x_project_id, t)


@router.delete('/targets/{ident}/instance')
def stop_instance(ident: str, x_project_id: str = Header(), service=Depends(get_service), cluster=Depends(kube)):
    target(service, x_project_id, ident)
    for path in paths(cluster, x_project_id, ident):
        if owned_resource(cluster, path, x_project_id, ident):
            cluster.call('DELETE', path)
    return {'status': 'Stopped', 'version': None}


@router.get('/targets/{ident}/instance/logs')
def instance_logs(ident: str, x_project_id: str = Header(), service=Depends(get_service), cluster=Depends(kube)):
    t = target(service, x_project_id, ident)
    info = state(cluster, x_project_id, t)
    if info['status'] in {'Stopped', 'External'}:
        return {'logs': '', 'status': info['status']}
    pods = cluster.call('GET', f'/api/v1/namespaces/{cluster.namespace}/pods', params={'labelSelector': 'app=' + runtime_name(x_project_id, ident)})
    output = []
    for pod in pods.get('items', [])[:2]:
        output.append(json.dumps({'pod': pod['metadata']['name'], 'phase': pod.get('status', {}).get('phase'),
                                'containers': pod.get('status', {}).get('containerStatuses', [])}))
        if pod.get('status', {}).get('phase') in {'Running', 'Succeeded', 'Failed'}:
            output.append(str(cluster.call('GET', f"/api/v1/namespaces/{cluster.namespace}/pods/{pod['metadata']['name']}/log", params={'tailLines': 100, 'limitBytes': 16000})))
    return {'logs': '\n'.join(line for part in output for line in part.splitlines() if '"GET /health HTTP/' not in line)[-20000:], 'status': info['status']}


def managed_endpoint(cluster, project, t):
    info = state(cluster, project, t)
    if info['status'] != 'Running' or info.get('stale') or info.get('config_hash') != config_hash(t['agent_config']):
        raise HTTPException(409, 'Start the current Target version in the Target tab before evaluation')
    return info['endpoint']


class DebugInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    message: str = Field(min_length=1, max_length=4000)


@router.post('/targets/{ident}/instance/invoke')
def invoke_instance(ident: str, body: DebugInput, x_project_id: str = Header(), service=Depends(get_service), cluster=Depends(kube)):
    t = target(service, x_project_id, ident)
    if not t.get('agent_config'):
        raise HTTPException(422, 'Debug invocation is available for managed Codex Targets')
    url = managed_endpoint(cluster, x_project_id, t)
    cfg = AgentConfig.model_validate(t['agent_config'])
    p = t.get('runtime_profile') or profile(service, x_project_id, cfg)
    secret = cluster.call('GET', f"/api/v1/namespaces/{cluster.namespace}/secrets/{p.get('access_secret', 'codex-agent-token')}")
    token = base64.b64decode(secret['data']['token']).decode()
    try:
        with httpx.Client(trust_env=False, timeout=cfg.timeout_seconds + 15) as client:
            response = client.post(url, headers={'Authorization': 'Bearer ' + token}, json={'input': body.model_dump()})
            response.raise_for_status()
            return response.json()
    except httpx.HTTPError:
        raise HTTPException(502, 'Agent invocation failed; check runtime logs') from None
