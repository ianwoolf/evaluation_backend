"""Project/Target/version scoped debug conversations backed by the ES trace store."""
import base64
from datetime import datetime, timezone, timedelta
import json
from uuid import uuid4

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from evaluation_backend.content_policy import ContentPolicy
from evaluation_backend.codex_capture import clean
from evaluation_backend.runs import authorize, kube
from evaluation_backend.storage import NotFound
from evaluation_backend.storage.service import get_service, now, public
from evaluation_backend.target_runtime import target, managed_endpoint, AgentConfig, profile

router = APIRouter(prefix='/api/v1/evaluations', dependencies=[Depends(authorize)])


def scope(ident):
    return 'debug-conversations:' + ident


def conversation(service, project, ident, cid):
    target(service, project, ident)
    doc = service.storage.get('traces', project, cid)
    if doc.get('evaluation_id') != scope(ident):
        raise NotFound('Conversation not found')
    return doc


class NewConversation(BaseModel):
    model_config = ConfigDict(extra='forbid')
    title: str = Field(default='New chat', min_length=1, max_length=100)


@router.post('/targets/{ident}/debug/conversations')
def create_conversation(ident: str, body: NewConversation, x_project_id: str = Header(), service=Depends(get_service)):
    t = target(service, x_project_id, ident)
    if not t.get('agent_config'):
        raise HTTPException(422, 'Chat is available for managed Codex Targets')
    cid = 'chat-' + uuid4().hex
    return public(service.storage.put('traces', x_project_id, cid, {
        'id': cid, 'evaluation_id': scope(ident), 'created_at': now(),
        'name': clean(body.title) if ContentPolicy.from_env().input == 'retain' else 'Debug chat',
        'data': {'target_id': ident, 'target_version': t['version'], 'turns': []}}, create=True))


@router.get('/targets/{ident}/debug/conversations')
def conversations(ident: str, x_project_id: str = Header(), offset: int = Query(0, ge=0, le=9900),
                  service=Depends(get_service)):
    target(service, x_project_id, ident)
    page = service.storage.search('traces', x_project_id, filters={'evaluation_id': scope(ident)}, offset=offset, limit=100)
    return {'items': [{'id': d['id'], 'name': d['name'], 'created_at': d['created_at'],
                       'target_version': d['data']['target_version']} for d in page['items']],
            'total': page['total']}


@router.get('/targets/{ident}/debug/conversations/{cid}')
def get_conversation(ident: str, cid: str, x_project_id: str = Header(), service=Depends(get_service)):
    return public(conversation(service, x_project_id, ident, cid))


@router.get('/targets/{ident}/debug/conversations/{cid}/turns/{tid}')
def get_turn(ident: str, cid: str, tid: str, x_project_id: str = Header(), service=Depends(get_service)):
    doc = conversation(service, x_project_id, ident, cid)
    if not any(t['id'] == tid for t in doc['data']['turns']):
        raise NotFound('Turn not found')
    return public(service.storage.get('traces', x_project_id, cid + ':' + tid))


class Message(BaseModel):
    model_config = ConfigDict(extra='forbid')
    message: str = Field(min_length=1, max_length=4000)


@router.post('/targets/{ident}/debug/conversations/{cid}/messages')
def send_message(ident: str, cid: str, body: Message, x_project_id: str = Header(),
                 service=Depends(get_service), cluster=Depends(kube)):
    doc = conversation(service, x_project_id, ident, cid)
    t = target(service, x_project_id, ident)
    if doc['data']['target_version'] != t['version']:
        raise HTTPException(409, 'Target version changed; start a new chat')
    url = managed_endpoint(cluster, x_project_id, t)
    cfg = AgentConfig.model_validate(t['agent_config'])
    turns = doc['data']['turns']
    if len(turns) >= 40:
        raise HTTPException(409, 'Chat reached 40 turns; start a new chat')
    if turns and turns[-1]['status'] == 'running':
        if turns[-1]['deadline'] > now():
            raise HTTPException(409, 'A reply is already running')
        turns[-1].update(status='error', error='Previous request was interrupted')
    history = []
    for turn in turns:
        if turn['status'] == 'completed':
            history.extend([{'role': 'user', 'content': turn['message']},
                            {'role': 'assistant', 'content': turn['answer'][:16000]}])
    tid, trace_id = uuid4().hex, uuid4().hex
    turn = {'id': tid, 'trace_id': trace_id, 'created_at': now(), 'message': clean(body.message),
            'answer': '', 'status': 'running',
            'deadline': (datetime.now(timezone.utc) + timedelta(seconds=cfg.timeout_seconds + 60)).isoformat()}
    policy = ContentPolicy.from_env()
    if policy.input == 'omit':
        turn['message'] = ''
    turns.append(turn)
    # CAS reserves the turn before invoking: concurrent senders cannot lose or duplicate history.
    doc = service.storage.put('traces', x_project_id, cid, doc, revision=doc['_revision'])
    try:
        p = t.get('runtime_profile') or profile(service, x_project_id, cfg)
        secret = cluster.call('GET', f"/api/v1/namespaces/{cluster.namespace}/secrets/{p.get('access_secret', 'codex-agent-token')}")
        token = base64.b64decode(secret['data']['token']).decode()
        with httpx.Client(trust_env=False, timeout=cfg.timeout_seconds + 15) as client:
            response = client.post(url.removesuffix('/invoke') + '/debug/invoke',
                                   headers={'Authorization': 'Bearer ' + token},
                                   json={'message': body.message, 'history': history, 'trace_id': trace_id})
            response.raise_for_status()
            reply = clean(response.json())
        if reply.get('status') not in ('completed', 'error'):
            raise ValueError('Invalid debug response')
    except Exception:
        reply = {'status': 'error', 'error': 'Agent request failed; inspect runtime logs', 'telemetry': {}}
    output = reply.get('result', {}).get('actual_output', '')
    answer = output.get('answer', output) if isinstance(output, dict) else output
    if not isinstance(answer, str):
        answer = json.dumps(answer, ensure_ascii=False)
    turn.update(status=reply['status'], answer=answer[:16000] if policy.response == 'retain' else '',
                error=reply.get('error'), completed_at=now())
    # Request bodies/tool events can contain both inputs and responses. Under any omission policy
    # retain only identifiers/status; do not leak copied content through telemetry.
    detail = reply if not policy.restricted else {'status': reply['status'], 'content_omitted': True}
    trace = {'id': cid + ':' + tid, 'evaluation_id': 'debug-turns:' + ident, 'sample_id': cid,
             'created_at': turn['created_at'], 'name': 'Agent debug turn',
             'data': {'trace_id': trace_id, 'target_id': ident, 'target_version': t['version'], **detail}}
    service.storage.put('traces', x_project_id, trace['id'], trace, create=True)
    doc['data']['turns'][-1] = turn
    return public(service.storage.put('traces', x_project_id, cid, doc, revision=doc['_revision']))
