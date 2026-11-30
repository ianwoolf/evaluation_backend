"""Versioned evidence from HTTP, Hermes API, and A2A JSON-RPC targets."""
import json
import os
import time
from typing import Annotated, Any, Literal
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator


Identifier = Annotated[str, StringConstraints(pattern=r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$')]
AgentProtocol = Literal['http', 'hermes', 'a2a']


class ComponentRef(BaseModel):
    model_config = ConfigDict(extra='forbid')
    kind: Literal['agent', 'tool', 'mcp', 'skill', 'prompt', 'workflow']
    id: Identifier
    version: Identifier


class AgentResult(BaseModel):
    model_config = ConfigDict(extra='forbid')
    schema_version: Literal['agent-evidence/v1'] | None = None
    actual_output: Any
    trajectory: list[dict[str, Any]] | None = Field(default=None, max_length=500)
    tools_called: list[dict[str, Any]] | None = Field(default=None, max_length=500)
    retrieval_context: list[Any] | None = None
    final_state: dict[str, Any] | None = None
    components: list[ComponentRef] | None = Field(default=None, max_length=200)
    task_id: str | None = Field(default=None, max_length=256)

    @model_validator(mode='after')
    def check_identities(self):
        if self.schema_version and self.components is None:
            raise ValueError('Versioned evidence requires a component manifest')
        if self.components is None:
            return self  # Legacy HTTP adapters can report incomplete identity coverage.
        declared = {(ref.kind, ref.id, ref.version) for ref in self.components}
        if len(declared) != len(self.components):
            raise ValueError('Duplicate component reference')
        call_ids = set()
        for event in self.tools_called or []:
            call_id = event.get('call_id')
            if not isinstance(call_id, str) or not call_id or len(call_id) > 128 or call_id in call_ids:
                raise ValueError('Versioned tool calls require a unique call_id')
            call_ids.add(call_id)
            for key, kind in [('tool', 'tool'), ('mcp', 'mcp')]:
                if key == 'mcp' and key not in event:
                    continue
                ref = ComponentRef.model_validate(event.get(key))
                if ref.kind != kind or (ref.kind, ref.id, ref.version) not in declared:
                    raise ValueError('Tool evidence references an undeclared component')
        for event in self.trajectory or []:
            if 'component' in event:
                ref = ComponentRef.model_validate(event['component'])
                if (ref.kind, ref.id, ref.version) not in declared:
                    raise ValueError('Trajectory references an undeclared component')
        return self


class HttpAgentTarget:
    def __init__(self, url: str, token: str | None = None, protocol: AgentProtocol = 'http'):
        endpoint = httpx.URL(url)
        if endpoint.scheme not in {'http', 'https'} or not endpoint.host or endpoint.userinfo or endpoint.query or endpoint.fragment:
            raise ValueError('EVAL_TARGET_URL must be an HTTP(S) URL without credentials, query or fragment')
        self.url = endpoint
        self.headers = {'Authorization': 'Bearer ' + token} if token else {}
        self.protocol = protocol

    def request(self, payload, timeout=None):
        if timeout is None:
            timeout = min(600, max(1, float(os.getenv("EVAL_AGENT_TIMEOUT_SECONDS", "30"))))
        from evaluation_backend.observability import correlation_headers
        response = httpx.post(self.url, json=payload, headers={**self.headers, **correlation_headers()}, timeout=timeout)
        response.raise_for_status()
        return response.json()

    def __call__(self, value: dict) -> dict:
        if self.protocol == 'hermes':
            result = self.hermes(value)
        elif self.protocol == 'a2a':
            result = self.a2a(value)
        else:
            result = self.request({'input': value})
        return AgentResult.model_validate(result).model_dump(exclude_unset=True, exclude_none=True)

    def hermes(self, value):
        messages = value.get('messages')
        if messages is None:
            messages = [{'role': 'user', 'content': text_input(value)}]
        if not isinstance(messages, list) or not messages:
            raise ValueError('Hermes requires a message or conversation')
        result = self.request({'model': 'hermes-agent', 'messages': messages, 'stream': False})
        return {'actual_output': result['choices'][0]['message']['content']}

    def a2a(self, value):
        deadline = time.monotonic() + 30

        def rpc(method, params):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('A2A task exceeded evaluation deadline')
            ident = uuid4().hex
            message = self.request({'jsonrpc': '2.0', 'id': ident, 'method': method, 'params': params},
                                   timeout=min(remaining, 10))
            if not isinstance(message, dict) or message.get('id') != ident or message.get('error') or not isinstance(message.get('result'), dict):
                raise ValueError('Invalid or unsuccessful A2A response')
            return message['result']

        result = rpc('message/send', {'message': {
            'kind': 'message', 'messageId': uuid4().hex, 'role': 'user',
            'parts': [{'kind': 'text', 'text': text_input(value)}],
        }, 'configuration': {'blocking': False}})
        if result.get('kind') == 'message':
            return {'actual_output': output_parts(result.get('parts', []))}
        task_id = result.get('id')
        if result.get('kind') != 'task' or not isinstance(task_id, str) or not task_id:
            raise ValueError('A2A response did not identify a message or task')
        while result.get('status', {}).get('state') in {'submitted', 'working'}:
            time.sleep(min(.25, max(0, deadline - time.monotonic())))
            result = rpc('tasks/get', {'id': task_id})
            if result.get('id') != task_id:
                raise ValueError('A2A task identity changed during polling')
        if result.get('status', {}).get('state') != 'completed':
            raise ValueError('A2A task did not complete')
        parts = [part for artifact in result.get('artifacts', []) for part in artifact.get('parts', [])]
        if not parts:
            parts = result['status'].get('message', {}).get('parts', [])
        output = output_parts(parts)
        if isinstance(output, dict) and 'actual_output' in output:
            return {**output, 'task_id': task_id}
        return {'actual_output': output, 'task_id': task_id}


def text_input(value):
    for key in ('message', 'prompt', 'input'):
        if isinstance(value.get(key), str):
            return value[key]
    return json.dumps(value, ensure_ascii=False)


def output_parts(parts):
    values = [part['text'] if part['kind'] == 'text' else part['data']
              for part in parts if part.get('kind') in {'text', 'data'}]
    if not values:
        raise ValueError('A2A output has no text or data parts')
    return values[0] if len(values) == 1 else values


def record_identities(output, sample_id, report_trace):
    """Store identity independently of the optional response body."""
    from evaluation_backend import tracing
    from evaluation_backend.targets import env_target

    snapshot = env_target() or {}
    declared = [ComponentRef.model_validate(item) for item in snapshot.get('components') or []]
    observed = [ComponentRef.model_validate(item) for item in output.get('components') or []]
    expected = {(item.kind, item.id): item.version for item in declared}
    for ref in observed:
        if expected.get((ref.kind, ref.id), ref.version) != ref.version:
            raise ValueError('Runtime component version differs from the target snapshot')
    refs = list({(item.kind, item.id, item.version): item for item in [*declared, *observed]}.values())
    if not any(ref.kind == 'agent' for ref in refs) and snapshot.get('id') and snapshot.get('version'):
        refs.insert(0, ComponentRef(kind='agent', id=snapshot['id'], version=str(snapshot['version'])))
    if refs:
        output['components'] = [ref.model_dump() for ref in refs]
    observed_keys = {(ref.kind, ref.id, ref.version) for ref in observed}
    for ref in refs[:100]:
        provenance = 'observed' if (ref.kind, ref.id, ref.version) in observed_keys else 'configured'
        attrs = {'evaluation.sample_id': sample_id, 'evaluation.component.kind': ref.kind,
                 'evaluation.component.id': ref.id, 'evaluation.component.version': ref.version,
                 'evaluation.component.provenance': provenance}
        with tracing.span('agent.component', attrs):
            pass
        report_trace.append({'name': ref.id, 'kind': 'LLM', 'durationMs': 0,
                             'detail': ref.version, 'component': ref.model_dump(), 'provenance': provenance})
