"""Publish the Codex + GLM fixture as a managed Target; preserve evaluation settings."""
import argparse
import json
import os
from urllib.request import Request, urlopen
from evaluation_backend.codex_agent import INSTRUCTIONS, SCHEMA, ORDERS


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--api',default='http://127.0.0.1:18083')
    parser.add_argument('--project',default='individual')
    parser.add_argument('--agent-version',default='2.0.1')
    args=parser.parse_args()
    base=args.api.rstrip('/')+'/api/v1/evaluations/targets/codex-glm-refund-live'
    headers={'Content-Type':'application/json','X-Project-ID':args.project}
    if os.getenv('EVAL_TRIGGER_TOKEN'):
        headers['Authorization']='Bearer '+os.environ['EVAL_TRIGGER_TOKEN']
    with urlopen(Request(base,headers=headers),timeout=30) as response:
        current=json.load(response)
    config={'runtime':'codex','agent_id':'codex-refund-agent','agent_version':args.agent_version,
            'model_id':'glm-dev','prompt_id':'codex-refund-prompt','prompt_version':'1.1.0',
            'prompt':INSTRUCTIONS,'files':{'orders.json':json.dumps(ORDERS)},
            'output_schema':SCHEMA,'timeout_seconds':150}
    if current.get('agent_config')==config:
        print('Target already has this configuration; no new version published')
        return
    fields=('id','name','kind','protocol','components','provider','version','definition','guardrail_id','revision')
    target={k:current[k] for k in fields if k in current}
    target.update(version=current['version']+1,agent_config=config,
                  definition='Versioned standalone Codex Agent using GLM; independent Kubernetes runtime.')
    with urlopen(Request(base,headers=headers,data=json.dumps(target).encode()),timeout=30) as response:
        saved=json.load(response)
    print('Published Target version',saved['version'],'Agent',args.agent_version)


if __name__=='__main__':
    main()
