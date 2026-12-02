"""Project-scoped Agent endpoints, credential references and managed runtime profiles."""
import hashlib
import json
import os
from typing import Annotated

import httpx
from fastapi import HTTPException
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError

from evaluation_backend.agent_target import Identifier
from evaluation_backend.storage import NotFound

COLLECTION = 'agent-runtime-registries'
REGISTRY_ID = 'default'


def validate_endpoint(value: str) -> str:
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL:
        raise ValueError('Enter an HTTP(S) URL without credentials, query or fragment') from None
    if url.scheme not in {'http', 'https'} or not url.host or url.userinfo or url.query or url.fragment:
        raise ValueError('Enter an HTTP(S) URL without credentials, query or fragment')
    return value


Endpoint = Annotated[str, Field(max_length=2048), AfterValidator(validate_endpoint)]
SecretName = Annotated[str, Field(max_length=253, pattern=r'^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$')]


class RuntimeProfile(BaseModel):
    model_config = ConfigDict(extra='forbid')

    image: str = Field(min_length=1, max_length=512, pattern=r'^\S+$')
    model: str = Field(min_length=1, max_length=200)
    base_url: Endpoint
    secret: SecretName
    access_secret: SecretName = 'codex-agent-token'
    cli_version: Identifier | None = None


class AgentRegistry(BaseModel):
    model_config = ConfigDict(extra='forbid')

    targets: dict[Identifier, Endpoint] = Field(default_factory=dict)
    target_secrets: dict[Identifier, SecretName] = Field(default_factory=dict)
    runtime_profiles: dict[Identifier, RuntimeProfile] = Field(default_factory=dict)

    def payload(self):
        return {
            'targets': self.targets,
            'target_secrets': self.target_secrets,
            'runtime_profiles': {key: value.model_dump(exclude_unset=True, exclude_none=True)
                                 for key, value in self.runtime_profiles.items()},
        }

    def introduces_privileged_config(self, previous):
        # Workloads can mount these Secret refs and run the configured image.
        # Treat new destinations for an existing Secret as privileged too.
        bindings_changed = any(
            (self.targets.get(key), name) != (previous.targets.get(key), previous.target_secrets.get(key))
            for key, name in self.target_secrets.items()
        )
        return bindings_changed or any(previous.runtime_profiles.get(key) != profile
                                       for key, profile in self.runtime_profiles.items())


def environment_registry(project):
    try:
        return AgentRegistry(
            targets=json.loads(os.getenv('EVAL_AGENT_TARGETS', '{}')).get(project, {}),
            target_secrets=json.loads(os.getenv('EVAL_AGENT_TARGET_SECRETS', '{}')).get(project, {}),
            runtime_profiles=json.loads(os.getenv('EVAL_AGENT_RUNTIME_PROFILES', '{}')),
        )
    except (AttributeError, ValueError):
        raise HTTPException(503, 'Agent environment configuration is invalid') from None


def read_registry(service, project):
    try:
        record = service.storage.get(COLLECTION, project, REGISTRY_ID)
    except NotFound:
        registry = environment_registry(project)
        data = json.dumps(registry.payload(), sort_keys=True, separators=(',', ':')).encode()
        return registry, 'bootstrap:' + hashlib.sha256(data).hexdigest()
    try:
        return AgentRegistry.model_validate(record['registry']), record['_revision']
    except (KeyError, ValidationError):
        raise HTTPException(503, 'Stored Agent configuration is invalid') from None
