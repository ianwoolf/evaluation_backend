from evaluation_backend import tracing
"""Sandbox entry point; reads IDs and configuration from environment."""
import argparse
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from evaluation_backend.experiment import Settings, run_experiment
from evaluation_backend.scorers import InstalledScorerLibrary
from evaluation_backend.observability import configure_logging, event, shutdown_logging


class HttpGuardrail:
    def __init__(self, url, model_id=None, token=None):
        parsed = urlparse(url)
        if parsed.scheme not in {'http', 'https'} or not parsed.netloc or parsed.username or parsed.password:
            raise ValueError('EVAL_TARGET_URL must be an HTTP(S) URL without credentials')
        self.url, self.model_id, self.token = url, model_id, token

    def __call__(self, value):
        messages = value.get('messages') if isinstance(value, dict) else value
        if not isinstance(messages, list) or not messages or not all(isinstance(x, dict) and isinstance(x.get('content'), str) and x.get('role') in {'system', 'user', 'assistant'} for x in messages):
            raise ValueError('target input requires conversation messages')
        payload = {'messages': messages}
        if self.model_id:
            payload['model'] = self.model_id
        headers = {'Content-Type': 'application/json'}
        if self.token:
            headers['Authorization'] = 'Bearer ' + self.token
        request = Request(self.url, data=json.dumps(payload).encode(), headers=headers, method='POST')
        with urlopen(request, timeout=30) as response:
            output = json.load(response)
        if not isinstance(output, dict) or type(output.get('has_issue')) is not bool:
            raise ValueError('Guardrail response requires boolean has_issue')
        return output



class RegisteredScanTarget:
    """Adapt a registered Scan endpoint to the legacy boolean scoring schema."""
    def __init__(self, detail):
        self.detail = detail

    def __call__(self, value):
        import httpx
        from evaluation_backend.observability import correlation_headers

        messages = value.get('messages') if isinstance(value, dict) else value
        if isinstance(messages, list) and messages:
            text = '\n'.join(f"{message['role']}: {message['content']}" for message in messages)
        else:
            text = value.get('input') if isinstance(value, dict) else value
        if not isinstance(text, str) or not text.strip():
            raise ValueError('Scan input requires conversation messages or text')
        with httpx.Client(timeout=30, trust_env=False, verify=self.detail.get('verify_ssl', True)) as http:
            response = http.post(self.detail['endpoint'],
                                 headers={'Authorization': 'Bearer ' + self.detail['token'], **correlation_headers()},
                                 json={'input': text, 'verbose': True, 'flagOnly': False})
            response.raise_for_status()
            output = response.json()
        outcome = output.get('result', {}).get('outcome')
        if outcome not in ('cleared', 'flagged', 'redacted', 'blocked'):
            raise ValueError('Unknown Guardrail Scan outcome')
        return {**output, 'has_issue': outcome != 'cleared', 'decision': 'ALLOW' if outcome == 'cleared' else 'BLOCK'}

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--env-file', type=Path, help='trusted OpenShell uploaded JSON environment')
    parser.add_argument('--config', type=Path, help='dotenv configuration; environment takes precedence')
    args = parser.parse_args()
    from evaluation_backend.config import load_config
    load_config(args.config)
    if args.env_file:
        values = json.loads(args.env_file.read_text())
        if not isinstance(values, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in values.items()):
            parser.error('invalid environment file')
        os.environ.update(values)
    configure_logging('evaluation-worker')
    tracing.configure()
    event('worker.started')
    if os.getenv('EVAL_LLM_PROXY_ENABLED', '').lower() == 'true' and not os.getenv('OPENAI_BASE_URL'):
        import subprocess
        import secrets
        os.environ.setdefault('EVAL_LLM_PROXY_TOKEN', secrets.token_urlsafe(32))
        # Uploaded environment is loaded before spawning the proxy supervisor.
        return subprocess.call([sys.executable, '-m', 'evaluation_backend.proxy_entrypoint', '--', sys.executable, '-m', 'evaluation_backend.worker'])
    try:
        from evaluation_backend.telemetry import prepare_experiment
        prepare_experiment(os.environ)
        settings = Settings.from_env()
        environment_snapshot = os.getenv('EVAL_ENVIRONMENT_SNAPSHOT')
        if environment_snapshot:
            environment_info = json.loads(environment_snapshot)
            if not isinstance(environment_info, dict):
                raise ValueError('Environment snapshot must be an object')
            # Log only the selected Environment config, never process env or credentials.
            event('evaluation.environment', run_id=settings.evaluation_id, environment_id=environment_info.get('id'),
                  model_id=environment_info.get('modelId'), cpu_millicores=environment_info.get('cpuMillicores'),
                  memory_mib=environment_info.get('memoryMiB'))
        from evaluation_backend.targets import env_target
        target_info = env_target()
        if target_info:
            event('evaluation.target', run_id=settings.evaluation_id, target_id=target_info.get('id'))
            from evaluation_backend.storage.client import StorageClient
            from evaluation_backend.storage.service import now
            StorageClient().trace({'id': 'target-' + settings.evaluation_id, 'evaluation_id': settings.evaluation_id,
                'created_at': now(), 'name': 'evaluation.target', 'data': {}})
        from evaluation_backend.platforms.factory import create_platform
        platform = create_platform(settings.platform)
        from evaluation_backend.llm_target import LlmClassificationTarget, MockScorerLibrary
        target_mode = os.getenv('EVAL_TARGET_MODE', 'guardrail')
        scorer_mode = os.getenv('EVAL_SCORER_MODE', 'installed')
        if target_mode not in {'guardrail', 'llm', 'agent'} or scorer_mode not in {'installed', 'mock'}:
            raise ValueError('unknown target/scorer mode')
        target = None
        if os.getenv('EVAL_USE_REGISTERED_SCAN') == 'true':
            from evaluation_backend.storage.client import StorageClient
            target = RegisteredScanTarget(StorageClient().call('GET', 'guardrail-detail/' + settings.evaluation_id))
        elif target_mode == 'agent' or os.getenv('EVAL_MODEL_ID') != 'none':
            if target_mode == 'llm':
                target = LlmClassificationTarget()
            elif target_mode == 'agent':
                from evaluation_backend.agent_target import HttpAgentTarget
                target = HttpAgentTarget(os.environ['EVAL_TARGET_URL'], os.getenv('EVAL_TARGET_TOKEN'),
                                         os.getenv('EVAL_AGENT_PROTOCOL', 'http'))
            else:
                target = HttpGuardrail(os.environ['EVAL_TARGET_URL'], os.getenv('EVAL_MODEL_ID'), os.getenv('EVAL_TARGET_TOKEN'))
        from evaluation_backend.capabilities import scoring_enabled
        if not scoring_enabled():
            scorer_mode = 'mock'
            from evaluation_backend.demo_scoring import DemoScorerLibrary
            library = DemoScorerLibrary()
        else:
            library = MockScorerLibrary() if scorer_mode == 'mock' else InstalledScorerLibrary()
        event('evaluation.scoring', run_id=settings.evaluation_id, source='mock' if scorer_mode == 'mock' else 'real')
        from evaluation_backend.storage.experiment import StoredExperiment
        result = platform.run(settings, library, target) if isinstance(platform, StoredExperiment) else run_experiment(settings, platform, library, platform, target)
        result['experiment_id'] = settings.evaluation_id
        result['mock_scorer'] = scorer_mode == 'mock'
        event('worker.finished', run_id=settings.evaluation_id, status=result['status'], count=result.get('items'),
              level='ERROR' if result['status'] != 'COMPLETED' else 'INFO')
        print(json.dumps(result))
        return 0 if result['status'] == 'COMPLETED' else 1
    except Exception as error:
        # Vendor exceptions can contain auth headers or private sample data.
        event('worker.failed', level='ERROR', error=error, status='FAILED')
        return 1
    finally:
        tracing.shutdown()
        shutdown_logging()


if __name__ == '__main__':
    try:
        code = main()
    except (Exception, KeyboardInterrupt) as error:
        event('worker.startup.failed', level='ERROR', error=error)
        code = 1
    finally:
        tracing.shutdown()
        shutdown_logging()
    raise SystemExit(code)
