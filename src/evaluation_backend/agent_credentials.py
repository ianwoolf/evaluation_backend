"""Inject a named Kubernetes Secret into an Agent evaluation worker."""
import re


def secret_env(name):
    if name is None:
        return []
    if not isinstance(name, str) or len(name) > 253 or not re.fullmatch(r'[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?', name):
        raise ValueError('Invalid Agent credential Secret name')
    return [{'name': 'EVAL_TARGET_TOKEN', 'valueFrom': {'secretKeyRef': {'name': name, 'key': 'token'}}}]
