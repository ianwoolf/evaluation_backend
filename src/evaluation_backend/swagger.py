"""A focused OpenAPI view of the backend integrations."""
from copy import deepcopy

from fastapi.openapi.docs import get_swagger_ui_html


PREFIX = '/api/v1/evaluations'

OPERATIONS = {
    ('/targets', 'get'): (
        'Evaluation', 'List evaluations',
        'Returns evaluation configurations. Use items[].id as evaluation_id when reading the configuration or starting a run.',
    ),
    ('/targets/{evaluation_id}/config', 'get'): (
        'Evaluation', 'Get the evaluation configuration revision',
        'Use id from the Evaluation list as evaluation_id. The returned revision can be used to pin a trigger '
        'and is required when using uploaded cases.',
    ),
    ('/targets/{evaluation_id}/runs', 'post'): (
        'Evaluation', 'Trigger an evaluation',
        'Omit the body to run the latest saved configuration with its configured Dataset and endpoint. '
        'Alternatively, supply an enabled registry URL in endpoint_url, or a provider and guardrail_id pair. '
        'Omit concurrency to use the environment default. Supply an Idempotency-Key for safe retries. '
        'For an Excel run, upload the workbook first, use the same config_revision, and map each returned '
        'items[].id to datasets[].upload_id.',
    ),
    ('/targets/{evaluation_id}/benchmark-upload', 'post'): (
        'Evaluation', 'Upload and validate an Excel workbook',
        'Choose one .xlsx file up to 8 MB with one sheet for each configured benchmark. '
        'Use the same config_revision for upload and trigger. The response contains temporary upload references and starts no run.',
    ),
    ('/reports', 'get'): (
        'Reports', 'List evaluation reports',
        'Returns run summaries. Use items[].experiment_id from this response in the report detail request.',
    ),
    ('/reports/{experiment_id}', 'get'): (
        'Reports', 'Get a report by experiment ID',
        'Use the experiment_id (typically exp-…), rather than the eval-… job ID. '
        'Set summary_only=true to omit sample details. While a run is active, partial is true.',
    ),
    ('/evaluation-datasets', 'get'): (
        'Datasets', 'List evaluation datasets',
        'Returns reusable Datasets, including each Dataset’s benchmark versions and evaluator bindings.',
    ),
    ('/evaluation-datasets/{dataset_id}', 'get'): (
        'Datasets', 'Get a dataset by ID',
        'Use items[].id from the Dataset list. benchmarks contains benchmark IDs, versions, tab names and evaluator bindings.',
    ),
    ('/evaluation-datasets/{dataset_id}/export', 'get'): (
        'Datasets', 'Download the benchmark Excel workbook',
        'Exports published cases as one sheet per benchmark. Use it as the workbook for a run using this Dataset.',
    ),
}

DATASET_EXAMPLE = {
    'id': 'dataset-example',
    'name': 'Safety checks',
    'benchmarks': [{
        'benchmark_id': 'ds-safety',
        'benchmark_version': 1,
        'tab_name': 'Safety',
        'evaluator': {'scorer_id': 'classifier', 'scorer_version': 1, 'aspect_id': 'safety',
                      'aspect_name': 'Safety', 'label_mapping': {'0': 'safe', '1': 'unsafe'}},
    }],
}
RUN_EXAMPLE = {'id': 'eval-abc', 'experiment_id': 'exp-abc', 'status': 'RUNNING'}
RESPONSE_EXAMPLES = {
    '/targets': {'items': [{'id': 'evaluation-example', 'name': 'Safety checks', 'version': 1}], 'total': 1},
    '/targets/{evaluation_id}/config': {'revision': '12:1/8:1'},
    '/targets/{evaluation_id}/runs': RUN_EXAMPLE,
    '/targets/{evaluation_id}/benchmark-upload': {'items': [{
        'id': 'upload-' + 'a' * 32, 'dataset_id': 'ds-safety', 'dataset_version': 1, 'row_count': 120,
    }]},
    '/reports': {'items': [RUN_EXAMPLE]},
    '/reports/{experiment_id}': {'evaluation_id': 'exp-abc', 'status': 'COMPLETED', 'partial': False,
                        'datasets': [], 'results': [], 'total': 0, 'offset': 0, 'limit': 100, 'nextOffset': None},
    '/evaluation-datasets': {'items': [DATASET_EXAMPLE], 'total': 1},
    '/evaluation-datasets/{dataset_id}': DATASET_EXAMPLE,
}


def register_evaluation_docs(app, *, auth_required):
    @app.get(PREFIX + '/openapi.json', include_in_schema=False)
    def evaluation_openapi():
        base = app.openapi()
        spec = {
            'openapi': base['openapi'],
            'info': {**base['info'], 'title': 'AgentEval Integration API'},
            'components': deepcopy(base['components']),
            'paths': {},
        }
        spec['components'].setdefault('securitySchemes', {})['BearerAuth'] = {'type': 'http', 'scheme': 'bearer'}
        for (path, method), (tag, summary, description) in OPERATIONS.items():
            full_path = PREFIX + path
            operation = deepcopy(base['paths'][full_path][method])
            operation.update(summary=summary, description=description, tags=[tag])
            operation['parameters'] = [
                parameter for parameter in operation.get('parameters', [])
                if parameter['name'].lower() != 'authorization'
            ]
            for parameter in operation['parameters']:
                if parameter['name'].lower() == 'x-project-id' and not auth_required:
                    parameter['required'] = False
                    parameter['description'] = 'Defaults to the project configured for this deployment.'
            operation['security'] = [{'BearerAuth': []}] if auth_required else [{}, {'BearerAuth': []}]
            if path in RESPONSE_EXAMPLES:
                response = operation['responses']['200']['content']['application/json']
                response['examples'] = {'abridged': {'summary': 'Selected response fields', 'value': RESPONSE_EXAMPLES[path]}}
            spec['paths'].setdefault(full_path, {})[method] = operation
        trigger = spec['paths'][PREFIX + '/targets/{evaluation_id}/runs']['post']
        trigger['requestBody']['content']['application/json']['examples'] = {
            'latest': {'summary': 'Use the latest saved configuration', 'value': {}},
            'pinned': {'summary': 'Pin the configuration revision', 'value': {'config_revision': '<revision>'}},
            'endpointUrl': {'summary': 'Override with a registered URL', 'value': {
                'config_revision': '<revision>', 'concurrency': 16, 'endpoint_url': 'https://guardrail.example/scans',
            }},
            'workbook': {'summary': 'Run using the validated workbook', 'value': {
                'config_revision': '<revision>', 'datasets': [{
                    'dataset_id': 'ds-safety', 'dataset_version': 1, 'upload_id': 'upload-' + 'a' * 32,
                }],
            }},
        }
        return spec

    @app.get(PREFIX + '/docs', include_in_schema=False)
    def evaluation_docs():
        return get_swagger_ui_html(openapi_url=PREFIX + '/openapi.json', title='AgentEval Integration API')
