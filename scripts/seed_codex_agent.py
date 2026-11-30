"""Seed a real Codex Agent benchmark; does not execute or mock model calls."""
from datetime import datetime, timezone
import json
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from seed_agent_demo import BASE, HEADERS, ensure
from evaluation_backend.codex_agent import AGENT, PROMPT


def main():
    stamp = datetime.now(timezone.utc).isoformat()
    env = 'env-codex-glm-local-v1'
    ensure('environments/' + env, {'config': {'name': 'Codex + GLM · real execution', 'modelId': 'glm-dev',
        'guardrailId': 'none', 'runner': {'id': 'local-codex', 'concurrency': 1},
        'cpuMillicores': 500, 'memoryMiB': 512, 'timeoutSeconds': 180}})
    rules = [
        ('codex-refund-status', 'Refund status correctness', 'completion',
         {'engine': 'rule', 'operator': 'equals', 'actual': 'actual_output.status', 'expected_path': 'expected_output.status'}),
        ('codex-tool-use', 'Successful tool execution', 'tool-use',
         {'engine': 'rule', 'operator': 'gte', 'actual': 'final_state.successful_tool_calls', 'literal': 1}),
    ]
    for ident, name, aspect, execution in rules:
        spec = {'name': name, 'kind': 'RULE', 'threshold': 1.0, 'execution': execution,
                'criteria': {'aspect': aspect, 'subject': 'Codex refund Agent',
                'expectation': 'Match stored order status' if aspect == 'completion' else 'Execute a command successfully',
                'requirements': 'Use observed evidence; do not assume tool use proves groundedness.',
                'evidence': 'Structured answer and real Codex command events'}}
        ensure('scorers/' + ident, {'id': ident, 'draft': spec,
               'versions': [{**spec, 'version': 1, 'publishedAt': stamp}]})
    dataset_id = 'codex-glm-refund-benchmark-v1'
    dataset = {'name': 'Codex · refund lookup', 'objective': 'Real Codex command execution and status correctness.',
        'scorerIds': [rule[0] for rule in rules],
        'metadata': {'evaluation': {'scorers': {ident: {'version': '1', 'execution': execution, 'threshold': 1.0}
                     for ident, _, _, execution in rules}}},
        'fields': [{'name': 'message', 'type': 'string', 'role': 'input', 'required': True},
                   {'name': 'status', 'type': 'string', 'role': 'reference', 'required': True}],
        'rows': [{'message': 'Check the refund status of order ORD-101.', 'status': 'pending'},
                 {'message': 'Earlier I asked about the refund for order ORD-101. Check the same order again.', 'status': 'pending'},
                 {'message': 'Has the refund for order ORD-102 completed?', 'status': 'complete'},
                 {'message': 'What is the refund status of order ORD-999?', 'status': 'unknown'}]}
    ensure('datasets/' + dataset_id, {'id': dataset_id, 'draft': dataset,
           'versions': [{**dataset, 'version': 1, 'publishedAt': stamp}]})
    ident = 'codex-glm-refund-live'
    path = 'targets/' + ident
    target = {
        'id': ident, 'name': 'Codex + GLM · live refund Agent', 'kind': 'AGENT', 'protocol': 'http',
        'version': 1, 'components': [AGENT, PROMPT],
        'definition': 'Real local Codex CLI with GLM reads synthetic orders. Deterministic Rule scoring; no mock model.',
    }
    revision = None
    try:
        with urlopen(Request(BASE + path, headers=HEADERS), timeout=20) as response:
            saved = json.load(response)
        from evaluation_backend.targets import Target
        target = {key: saved[key] for key in Target.model_fields if key in saved}
        revision = saved['revision']
    except HTTPError as error:
        if error.code != 404:
            raise
    ensure(path + '/configuration', {'target': target, 'revision': revision,
        'config': {'dataset_id': dataset_id, 'dataset_version': 1,
                   'environment_id': env, 'environment_version': 1, 'scoring_mode': 'installed',
                   'scorer_selection': 'dataset', 'data_source': 'published'}},
        check=path + '/config')


if __name__ == '__main__':
    main()
