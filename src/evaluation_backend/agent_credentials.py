"""Server-owned per-target Secret references; never accept credentials from UI."""
import json
import os
import re


def target_secret_env(project, target):
    name = json.loads(os.getenv('EVAL_AGENT_TARGET_SECRETS', '{}')).get(project, {}).get(target)
    if name is None:
        return []
    if not isinstance(name, str) or len(name) > 253 or not re.fullmatch(r'[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?', name):
        raise ValueError('Invalid Agent credential Secret name')
    return [{'name': 'EVAL_TARGET_TOKEN', 'valueFrom': {'secretKeyRef': {'name': name, 'key': 'token'}}}]
