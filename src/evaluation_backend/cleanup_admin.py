"""Credential-protected maintenance for finished evaluation workloads and reports."""
import hmac
import os
import re
import secrets
from datetime import datetime, timezone
from time import time
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response

from evaluation_backend.observability import event
from evaluation_backend.runs import TERMINAL_STATUSES, kube, owned, project_label
from pydantic import BaseModel, ConfigDict, Field

from evaluation_backend import agent_registry
from evaluation_backend.guardrail_registry import REGISTRY_COLLECTION, REGISTRY_ID, Registry, stored_registry
from evaluation_backend.storage import Conflict, NotFound
from evaluation_backend.storage.service import get_service
from evaluation_backend.upload_api import cleanup_run


ADMIN_SESSION_TTL = 2 * 60 * 60
ADMIN_SESSION_COOKIE = 'evaluation_admin_session'
ADMIN_PATH = '/api/v1/evaluations/admin'


def management_token():
    token = os.getenv('EVAL_ADMIN_TOKEN') or os.getenv('EVAL_TRIGGER_TOKEN')
    if not token:
        raise HTTPException(503, 'Evaluation management credentials are not configured')
    return token


def session_signature(token, project, expiry, nonce):
    payload = f'evaluation-admin-session\n{expiry}\n{nonce}\n{project}'.encode()
    return hmac.digest(token.encode(), payload, 'sha256').hex()


def authorize_admin(request: Request, authorization: str = Header(default='')):
    token = management_token()
    if authorization:
        if hmac.compare_digest(authorization.encode(), ('Bearer ' + token).encode()):
            return None
        raise HTTPException(401, 'Invalid management token')
    project = request.headers.get('x-project-id', '')
    session = request.cookies.get(ADMIN_SESSION_COOKIE, '')
    match = re.fullmatch(r'(\d{1,12})\.([0-9a-f]{32})\.([0-9a-f]{64})', session)
    if not match or not project:
        raise HTTPException(401, 'Management session required')
    expiry, nonce, signature = match.groups()
    remaining = int(expiry) - int(time())
    if remaining <= 0 or not hmac.compare_digest(signature, session_signature(token, project, expiry, nonce)):
        raise HTTPException(401, 'Management session expired or invalid')
    if request.method not in ('GET', 'HEAD'):
        try:
            origin = urlsplit(request.headers.get('origin', ''))
        except ValueError:
            raise HTTPException(403, 'Invalid origin') from None
        if origin.scheme not in ('http', 'https') or origin.netloc != request.headers.get('host'):
            raise HTTPException(403, 'Invalid origin')
    return remaining


router = APIRouter(prefix=ADMIN_PATH, dependencies=[Depends(authorize_admin)])


@router.post('/session')
def create_admin_session(request: Request, response: Response, x_project_id: str = Header(min_length=1),
                         authorization: str = Header(default='')):
    token = management_token()
    if not hmac.compare_digest(authorization.encode(), ('Bearer ' + token).encode()):
        raise HTTPException(401, 'Management token required')
    expiry = int(time()) + ADMIN_SESSION_TTL
    nonce = secrets.token_hex(16)
    signature = session_signature(token, x_project_id, expiry, nonce)
    secure = request.url.scheme == 'https' or request.headers.get('origin', '').startswith('https://')
    response.set_cookie(ADMIN_SESSION_COOKIE, f'{expiry}.{nonce}.{signature}', max_age=ADMIN_SESSION_TTL,
                        path=ADMIN_PATH, secure=secure, httponly=True, samesite='strict')
    response.headers['Cache-Control'] = 'no-store'
    return {'remaining_seconds': ADMIN_SESSION_TTL}


@router.get('/session')
def read_admin_session(response: Response, remaining=Depends(authorize_admin)):
    if remaining is None:
        raise HTTPException(401, 'Management session required')
    response.headers['Cache-Control'] = 'no-store'
    return {'remaining_seconds': remaining}


@router.delete('/session', status_code=204)
def clear_admin_session():
    response = Response(status_code=204)
    response.delete_cookie(ADMIN_SESSION_COOKIE, path=ADMIN_PATH, httponly=True, samesite='strict')
    return response


class GuardrailRegistryUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: str = Field(min_length=1, max_length=128)
    registry: Registry


@router.get('/guardrail-registry')
def get_guardrail_registry(x_project_id: str = Header(min_length=1), service=Depends(get_service)):
    value, revision = stored_registry(service, x_project_id)
    return {'registry': value.model_dump(), 'revision': revision}


@router.put('/guardrail-registry')
def save_guardrail_registry(update: GuardrailRegistryUpdate, x_project_id: str = Header(min_length=1),
                            service=Depends(get_service)):
    _, revision = stored_registry(service, x_project_id)
    if revision != update.revision:
        raise Conflict('Guardrail registry changed. Reload before saving.')
    create = revision.startswith('bootstrap:')
    value = update.registry.model_dump()
    record = service.storage.put(REGISTRY_COLLECTION, x_project_id, REGISTRY_ID, {'registry': value},
                                 create=create, revision=None if create else revision)
    event('evaluation.admin.guardrail_registry.saved', project_id=x_project_id)
    return {'registry': value, 'revision': record['_revision']}


class AgentRegistryUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: str = Field(min_length=1, max_length=128)
    registry: agent_registry.AgentRegistry


@router.get('/agent-registry')
def get_agent_registry(x_project_id: str = Header(min_length=1), service=Depends(get_service)):
    registry, revision = agent_registry.read_registry(service, x_project_id)
    return {'registry': registry.payload(), 'revision': revision,
            'source': 'environment' if revision.startswith('bootstrap:') else 'es'}


@router.put('/agent-registry')
def save_agent_registry(update: AgentRegistryUpdate, x_project_id: str = Header(min_length=1),
                        service=Depends(get_service)):
    current, revision = agent_registry.read_registry(service, x_project_id)
    if revision != update.revision:
        raise Conflict('Agent configuration changed. Reload before saving.')
    admin_token = os.getenv('EVAL_ADMIN_TOKEN')
    # In standalone mode ordinary trigger requests need no token. The deployment
    # token is already the privileged management credential (and worker signing key).
    if (os.getenv('EVAL_AUTH_MODE', 'token') == 'token'
            and update.registry.introduces_privileged_config(current)
            and (not admin_token or hmac.compare_digest(admin_token, os.getenv('EVAL_TRIGGER_TOKEN', '')))):
        raise HTTPException(403, 'Changing Agent Secret bindings or managed runtime profiles requires a dedicated EVAL_ADMIN_TOKEN')
    create = revision.startswith('bootstrap:')
    value = update.registry.payload()
    record = service.storage.put(agent_registry.COLLECTION, x_project_id, agent_registry.REGISTRY_ID,
                                 {'registry': value}, create=create, revision=None if create else revision)
    event('evaluation.admin.agent_registry.saved', project_id=x_project_id)
    return {'registry': value, 'revision': record['_revision'], 'source': 'es'}


def job_status(job):
    conditions = {c['type'] for c in job.get('status', {}).get('conditions', []) if c.get('status') == 'True'}
    if 'Complete' in conditions:
        return 'COMPLETED'
    if 'Failed' in conditions:
        return 'FAILED'
    return 'RUNNING'


def pod_job(pod):
    return next((ref for ref in pod['metadata'].get('ownerReferences', [])
                 if ref.get('kind') == 'Job' and ref.get('controller')), {})


def pod_deletable(pod, jobs):
    owner = pod_job(pod)
    job = jobs.get(owner.get('name'))
    return (pod.get('status', {}).get('phase') in ('Succeeded', 'Failed')
            and not pod['metadata'].get('deletionTimestamp')
            and (not job or job['metadata']['uid'] != owner.get('uid') or job_status(job) in TERMINAL_STATUSES))


@router.get('/cleanup')
def inventory(x_project_id: str = Header(min_length=1), offset: int = Query(0, ge=0, le=9900),
              status: Literal['RUNNING', 'COMPLETED', 'FAILED', 'CANCELLED'] | None = None,
              sort: Literal['newest', 'oldest'] = 'newest', q: str = Query('', max_length=200),
              cluster=Depends(kube), service=Depends(get_service)):
    selector = 'app=evaluation-worker,project=' + project_label(x_project_id)
    workloads = cluster.call('GET', cluster.jobs, params={'labelSelector': selector}).get('items', [])
    jobs = {}
    for workload in workloads:
        metadata = owned(workload, x_project_id)['metadata']
        jobs[metadata['name']] = {'id': metadata['name'], 'status': job_status(workload),
                                  'created_at': metadata.get('creationTimestamp')}
    pods = []
    if cluster.namespace != 'docker':
        path = f'/api/v1/namespaces/{cluster.namespace}/pods'
        actual_pods = cluster.call('GET', path, params={'labelSelector': selector}).get('items', [])
        jobs_by_name = {job['metadata']['name']: job for job in workloads}
        for pod in actual_pods:
            metadata = pod['metadata']
            pods.append({'id': metadata['name'], 'status': pod.get('status', {}).get('phase', 'Unknown'),
                         'job_id': pod_job(pod).get('name'), 'created_at': metadata.get('creationTimestamp'),
                         'deletable': pod_deletable(pod, jobs_by_name)})
    reports = []
    terms = q.casefold().split()
    filters = {'status': status} if status else None
    for cursor in range(0, 10000, 100):
        page = service.storage.search('experiments', x_project_id, filters=filters, offset=cursor, limit=100)
        for record in page['items']:
            ident = record['id']
            name = record.get('name') or ident
            job_name = record.get('job_name') or 'eval-' + ident.removeprefix('exp-')[:24]
            searchable = ' '.join((name, ident, job_name)).casefold()
            if not all(term in searchable for term in terms):
                continue
            reports.append({'id': ident, 'name': name, 'status': record.get('status', 'RUNNING'),
                            'job_id': job_name, 'job_present': job_name in jobs,
                            'created_at': record.get('created_at')})
        if not page['items'] or cursor + len(page['items']) >= page['total']:
            break

    def sort_key(report):
        try:
            created = datetime.fromisoformat(report['created_at'])
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            time = created.timestamp()
            return (False, -time if sort == 'newest' else time, report['id'])
        except (TypeError, ValueError):
            return (True, 0, report['id'])

    reports.sort(key=sort_key)
    return {'jobs': sorted(jobs.values(), key=lambda job: job['created_at'] or '', reverse=True),
            'pods': pods, 'reports': reports[offset:offset + 100], 'total': len(reports),
            'jobs_supported': cluster.namespace != 'docker'}


@router.delete('/pods/{name}')
def delete_pod(name: str, x_project_id: str = Header(min_length=1), cluster=Depends(kube)):
    if cluster.namespace == 'docker' or not re.fullmatch(r'eval-[a-z0-9-]{1,100}', name):
        raise HTTPException(404, 'Evaluation Pod not found')
    path = f'/api/v1/namespaces/{cluster.namespace}/pods/{name}'
    pod = cluster.call('GET', path)
    metadata = pod['metadata']
    labels = metadata.get('labels', {})
    if labels.get('app') != 'evaluation-worker' or labels.get('project') != project_label(x_project_id):
        raise HTTPException(404, 'Evaluation Pod not found')
    jobs = {}
    owner = pod_job(pod)
    if owner:
        try:
            job = cluster.call('GET', cluster.jobs + '/' + owner['name'])
        except HTTPException as error:
            if error.status_code != 404:
                raise
        else:
            jobs[owner['name']] = job
    if not pod_deletable(pod, jobs):
        raise HTTPException(409, 'Only finished Pods whose Job has finished or been removed can be deleted')
    cluster.call('DELETE', path, json={'preconditions': {'uid': metadata['uid'],
        'resourceVersion': metadata['resourceVersion']}})
    event('evaluation.admin.pod.deleted', project_id=x_project_id, run_id=labels.get('experiment_id'))
    return {'id': name}


@router.delete('/jobs/{name}')
def delete_job(name: str, x_project_id: str = Header(min_length=1),
               cluster=Depends(kube), service=Depends(get_service)):
    if not re.fullmatch(r'eval-[a-f0-9]{24}', name):
        raise HTTPException(404, 'Evaluation Job not found')
    if cluster.namespace == 'docker':
        raise HTTPException(409, 'Job deletion requires the Kubernetes runtime')
    path = cluster.jobs + '/' + name
    job = owned(cluster.call('GET', path), x_project_id)
    status = job_status(job)
    if status not in TERMINAL_STATUSES:
        raise HTTPException(409, 'Only finished Jobs can be deleted')
    metadata = job['metadata']
    ident = metadata['labels']['experiment_id']
    try:
        record = service.storage.get('run-contexts', x_project_id, ident)
    except NotFound:
        record = None
    if record and record.get('status') not in TERMINAL_STATUSES:
        service.storage.put('experiments', x_project_id, ident, {'id': ident, 'status': status})
    cleanup_run(service, x_project_id, ident)
    cluster.call('DELETE', path, json={'propagationPolicy': 'Foreground',
        'preconditions': {'uid': metadata['uid'], 'resourceVersion': metadata['resourceVersion']}})
    event('evaluation.admin.job.deleted', project_id=x_project_id, job_name=name, run_id=ident)
    return {'id': name}


@router.delete('/reports/{ident}')
def delete_report(ident: str, x_project_id: str = Header(min_length=1),
                  cluster=Depends(kube), service=Depends(get_service)):
    if not re.fullmatch(r'exp-[a-f0-9]{32}', ident):
        raise HTTPException(404, 'Evaluation report not found')
    record = service.storage.get('experiments', x_project_id, ident)
    if record.get('status') not in TERMINAL_STATUSES:
        raise HTTPException(409, 'Only reports with a finished status can be deleted')
    job_name = record.get('job_name') or 'eval-' + ident[4:28]
    try:
        cluster.call('GET', cluster.jobs + '/' + job_name)
    except HTTPException as error:
        if error.status_code != 404:
            raise
    else:
        raise HTTPException(409, 'Delete the finished Job before deleting its report')
    delete_run = getattr(service.storage, 'delete_run', None)
    if delete_run is None:
        raise HTTPException(501, 'The storage adapter does not support report deletion')
    cleanup_run(service, x_project_id, ident)
    result = delete_run(x_project_id, ident)
    event('evaluation.admin.report.deleted', project_id=x_project_id, run_id=ident)
    return {'id': ident, **result}
