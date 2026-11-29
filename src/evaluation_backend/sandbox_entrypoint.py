"""Load the run envelope inside an OpenShell sandbox and start its supervisor."""
import json
import os
from pathlib import Path
import sys


def main():
    path = Path(sys.argv[1])
    try:
        values = json.loads(path.read_text())
        if not isinstance(values, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in values.items()):
            raise ValueError('Invalid sandbox run environment')
    finally:
        path.unlink(missing_ok=True)
    env = {**os.environ, **values}
    workload = 'guardrail_worker' if env.get('EVAL_WORKLOAD') == 'guardrail' else 'worker'
    args = [sys.executable, '-m', 'evaluation_backend.proxy_entrypoint', '--',
            sys.executable, '-m', 'evaluation_backend.' + workload]
    os.execve(sys.executable, args, env)


if __name__ == '__main__':
    main()
