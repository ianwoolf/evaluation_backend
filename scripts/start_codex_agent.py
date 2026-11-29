"""Start the local Codex + GLM bridge without changing global Codex settings."""
import argparse
import json
import os
from pathlib import Path
import uvicorn


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--model-config', type=Path, required=True,
                        help='Private JSON file containing model and token from the GLM registry')
    parser.add_argument('--token-file', type=Path, required=True,
                        help='Private bearer token file matching the runner Secret')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=18094)
    parser.add_argument('--base-url', default='https://open.bigmodel.cn/api/v1')
    args = parser.parse_args()
    config = json.loads(args.model_config.read_text())
    if not config.get('token') or not config.get('model') or not args.token_file.read_text().strip():
        parser.error('Both GLM credentials and the Agent access token are required')
    os.environ.update(EVAL_CODEX_GLM_API_KEY=config['token'], EVAL_CODEX_MODEL=config['model'],
                      EVAL_CODEX_BASE_URL=args.base_url,
                      EVAL_CODEX_TOKEN=args.token_file.read_text().strip())
    uvicorn.run('evaluation_backend.codex_agent:app', host=args.host, port=args.port)


if __name__ == '__main__':
    main()
