import pytest
from evaluation_backend.target_runtime import AgentConfig, runtime_name, build_runtime


def config():
    return AgentConfig(agent_id='refund', agent_version='2.0.0', model_id='glm-dev',
                       prompt_id='refund-prompt', prompt_version='1.0.0', prompt='Read orders.json',
                       files={'orders.json': '{}'})


def test_bare_runtime_has_no_evaluation_dependencies():
    d,s=build_runtime('p','t',3,config(),{'image':'bare:test','model':'glm-4.7','base_url':'https://provider.test/v1','secret':'glm-token'})
    pod=d['spec']['template']['spec']; c=pod['containers'][0]
    assert c['command']==['python','-m','uvicorn','agent:app','--host','0.0.0.0','--port','8003']
    assert not pod['automountServiceAccountToken']
    assert not any('DATASET' in e['name'] or 'SCORER' in e['name'] or 'ES_' in e['name'] for e in c['env'])
    assert c['image']=='bare:test'
    assert s['spec']['selector']==d['spec']['selector']['matchLabels']
    assert runtime_name('p','t')!=runtime_name('other','t')


def test_workspace_paths_cannot_escape():
    with pytest.raises(ValueError):
        AgentConfig(**{**config().model_dump(),'files':{'../secret':'bad'}})
    with pytest.raises(ValueError):
        AgentConfig(**{**config().model_dump(),'files':{'AGENTS.md':'override'}})

from test_runs import setup


def test_managed_versions_preserve_config_and_reject_reused_identity(setup, monkeypatch):
    monkeypatch.setenv('EVAL_AGENT_RUNTIME_PROFILES', '{"glm-dev":{"image":"codex:test","model":"glm-4.7","base_url":"https://provider.test/v1","secret":"glm-token"}}')
    client, cluster, body, headers = setup
    path='/api/v1/evaluations/targets/agent'
    value={'id':'agent','name':'Agent','kind':'AGENT','protocol':'http','version':1,'agent_config':config().model_dump()}
    first=client.post(path,headers=headers,json=value)
    assert first.status_code==200, first.text
    old=first.json()
    changed={**value,'version':2,'revision':old['revision'],'agent_config':{**config().model_dump(),'prompt':'Different'}}
    assert client.post(path,headers=headers,json=changed).status_code==409
    changed['agent_config'].update(agent_version='2.1.0',prompt_version='1.1.0')
    assert client.post(path,headers=headers,json=changed).status_code==200
    history=client.get(path+'/versions',headers=headers).json()['items']
    assert len(history)==2
    assert history[0]['agent_config']['prompt']=='Read orders.json'
    assert history[1]['agent_config']['prompt']=='Different'
    assert history[0]['config_hash']!=history[1]['config_hash']
    assert client.get(path+'/versions',headers={**headers,'X-Project-ID':'other'}).status_code==404


def test_stale_instance_cannot_be_evaluated():
    from evaluation_backend.target_runtime import managed_endpoint
    from fastapi import HTTPException
    class Cluster:
        namespace='evaluation'
        def call(self,*args,**kwargs):
            return {'metadata':{'name':'a','annotations':{'agenteval.io/project':'p','agenteval.io/target':'t','agenteval.io/version':'1','agenteval.io/config-hash':'old'}},'status':{'availableReplicas':1}}
    with pytest.raises(HTTPException) as error:
        managed_endpoint(Cluster(),'p',{'id':'t','version':2,'agent_config':config().model_dump()})
    assert error.value.status_code==409


def test_evaluation_settings_do_not_change_target_identity(setup):
    client, cluster, body, headers = setup
    target=client.get('/api/v1/evaluations/targets/g',headers=headers).json()
    incoming={k:v for k,v in target.items() if k not in {'revision','evaluation_config','evaluation_dataset','versions'}}
    incoming['name']='Should not rename Target'
    response=client.post('/api/v1/evaluations/targets/g/configuration',headers=headers,json={
        'revision':target['revision'],'target':incoming,'config':{
            'dataset_id':'d','dataset_version':1,'environment_id':'e','environment_version':1,
            'scoring_mode':'mock','scorer_selection':'shared','scorer_ids':['mock-score'],'data_source':'published'}})
    assert response.status_code==200,response.text
    assert response.json()['version']==target['version']
    assert response.json()['name']==target['name']


def test_runtime_lifecycle_uses_owned_resources_and_project_scope(setup,monkeypatch):
    import copy
    from fastapi import HTTPException
    client,cluster,_,headers=setup
    monkeypatch.setenv('EVAL_AGENT_RUNTIME_PROFILES','{"glm-dev":{"image":"codex:test","model":"glm-4.7","base_url":"https://provider.test/v1","secret":"glm-token"}}')
    resources={}
    def call(method,path,**kwargs):
        if method=='POST':
            item=copy.deepcopy(kwargs['json']);item['status']={'availableReplicas':1}
            resources[path+'/'+item['metadata']['name']]=item
            return item
        if path not in resources:raise HTTPException(404)
        if method=='DELETE':return resources.pop(path)
        return copy.deepcopy(resources[path])
    cluster.call=call
    root='/api/v1/evaluations/targets/a'
    value={'id':'a','name':'Agent','kind':'AGENT','protocol':'http','version':1,'agent_config':config().model_dump()}
    assert client.post(root,headers=headers,json=value).status_code==200
    assert client.post(root+'/instance',headers=headers,json={'version':2}).status_code==409
    assert not resources
    started=client.post(root+'/instance',headers=headers,json={'version':1})
    assert started.status_code==200,started.text
    assert started.json()['status']=='Running'
    assert len(resources)==2
    assert client.post(root+'/instance',headers=headers,json={'version':1}).status_code==200
    assert len(resources)==2
    assert client.delete(root+'/instance',headers={**headers,'X-Project-ID':'other'}).status_code==404
    assert len(resources)==2
    assert client.delete(root+'/instance',headers=headers).status_code==200
    assert not resources
    assert client.get(root+'/instance',headers=headers).json()['status']=='Stopped'
