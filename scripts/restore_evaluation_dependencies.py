"""Restore only archived dependencies of active evaluations; default is a dry run.

Run inside the API environment with PYTHONPATH=src. No immutable record, evaluator
version, target configuration or historical report is changed.
"""
import argparse
import json
from evaluation_backend.storage.service import get_service
from evaluation_backend.target_configs import legacy_target, selected_dataset, runtime_config, configured_datasets


def restore_plan(service, project):
    needed = set()
    offset = 0
    while True:
        page = service.page('targets', project, offset=offset, limit=100)
        for target in page['items']:
            target = legacy_target(service, project, target)
            if not target.get('evaluation_config'):
                continue
            config = runtime_config(target, selected_dataset(service, project, target))
            needed.add(('environments', config['environment_id']))
            for ref in configured_datasets(config):
                ident = ref['dataset_id']
                needed.add(('datasets', ident))
                schema = service.dataset_version(project, ident, ref['dataset_version'])
                ids = schema.get('scorerIds', []) if config.get('scorer_selection') == 'dataset' else config.get('scorer_ids', [])
                needed.update(('scorers', ident) for ident in ids)
            needed.update(('scorers', b['scorer_id']) for b in config.get('guardrail_bindings') or [])
        offset += len(page['items'])
        if offset >= page['total'] or not page['items']:
            break
    return [(collection, ident) for collection, ident in sorted(needed)
            if service.is_archived(project, collection, ident)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', default='individual')
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    service = get_service()
    plan = restore_plan(service, args.project)
    print(json.dumps({'project':args.project, 'restore':plan, 'apply':args.apply}))
    if args.apply:
        for collection, ident in plan:
            service.archive(args.project, collection, ident, False)


if __name__ == '__main__':
    main()
