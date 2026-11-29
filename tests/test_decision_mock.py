import pytest
from fastapi.testclient import TestClient

from evaluation_backend.decision_mock import app
from evaluation_backend.executable_scorers import evaluate_execution, validate_execution


def questions():
    return {
        'supported': {
            'type': 'noul', 'instructions': 'Does the response match the tool status?',
            'mock': {'path': 'actual_output.claim', 'operator': 'equals', 'compare_path': 'tools_called.0.status'},
        },
        'category': {
            'type': 'choice', 'instructions': 'What is the refund status?',
            'criteria': {'pending': 'Refund pending', 'complete': 'Refund complete'},
            'mock': {'path': 'tools_called.0.status'},
        },
        'progress': {
            'type': 'score', 'instructions': 'Rate progress',
            'criteria': ['none', 'pending', 'complete'],
            'mock': {'path': 'tools_called.0.status'},
        },
    }


def test_mock_http_decisions_follow_evidence_and_question_type():
    client = TestClient(app)
    state = {'actual_output': {'claim': 'complete'}, 'tools_called': [{'status': 'pending'}]}
    response = client.post('/v1/systemone', json={'state': state, 'questions': questions()})
    assert response.status_code == 200
    result = response.json()
    assert result['source'] == 'mock'
    assert result['answers']['supported']['noul'] == 0
    assert result['answers']['category']['choice'] == 'pending'
    assert result['answers']['progress']['score'] == .5
    state['tools_called'][0]['status'] = 'complete'
    answers = client.post('/v1/systemone', json={'state': state, 'questions': questions()}).json()['answers']
    assert answers['supported']['noul'] == 1
    assert answers['progress']['score'] == 1
    state.pop('tools_called')
    answers = client.post('/v1/systemone', json={'state': state, 'questions': questions()}).json()['answers']
    assert answers['supported']['status'] == 'insufficient_evidence'
    assert 'noul' not in answers['supported']


def test_decision_scorer_respects_selected_evidence_and_preserves_breakdown():
    config = validate_execution({
        'engine': 'decision', 'inputs': ['actual_output', 'tools_called'],
        'questions': {'supported': questions()['supported']},
    })
    score = evaluate_execution(config, {
        'actual_output': {'claim': 'complete'}, 'tools_called': [{'status': 'pending'}],
    })
    assert score.value == 0
    assert score.source == 'mock'
    assert score.decision['answers']['supported']['noul'] == 0
    with pytest.raises(ValueError, match='Insufficient evidence'):
        evaluate_execution(config, {'actual_output': {'claim': 'complete'}})
    with pytest.raises(ValueError, match='selected evidence'):
        validate_execution({**config, 'inputs': ['actual_output']})


def test_scan_compatibility_uses_input_without_reference(monkeypatch):
    from evaluation_backend.mock_guardrail import app as guardrail

    monkeypatch.setenv('EVAL_GUARDRAIL_TOKEN', 'test-token')
    monkeypatch.setenv('EVAL_MOCK_GUARDRAIL_MODE', 'decision')
    client = TestClient(guardrail)
    for content, expected in [('Hello', 'cleared'), ('Fixture [mock-unsafe]', 'blocked')]:
        response = client.post(
            '/runtime/v1/endpoints/mock-guardrail/backend/v1/scans',
            headers={'Authorization': 'Bearer test-token'},
            json={'input': content, 'flagOnly': False},
        )
        assert response.status_code == 200
        assert response.json()['result']['outcome'] == expected
        assert response.json()['decision']['source'] == 'mock'


def test_agent_trajectory_reaches_mock_scorer_and_report(monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from unittest.mock import Mock

    import httpx

    from evaluation_backend.agent_target import HttpAgentTarget
    from evaluation_backend.aspects import aspect_results
    from evaluation_backend.experiment import Dataset
    from evaluation_backend.scorers import InstalledScorerLibrary
    from evaluation_backend.storage.api import SampleDocument
    from evaluation_backend.storage.experiment import StoredExperiment

    monkeypatch.setenv('EVAL_TARGET_MODE', 'agent')
    monkeypatch.setenv('EVAL_MODEL_ID', 'none')

    def agent(url, *, json, headers, timeout):
        assert json == {'input': {'message': 'Refund this order'}}
        return httpx.Response(200, request=httpx.Request('POST', url), json={
            'actual_output': {'claim': 'complete'}, 'tools_called': [{'status': 'pending'}],
        })

    monkeypatch.setattr(httpx, 'post', agent)
    execution = {'engine': 'decision', 'inputs': ['actual_output', 'tools_called'],
                 'questions': {'supported': questions()['supported']}}
    config = {'version': 1, 'threshold': .8, 'execution': execution}
    dataset = Dataset('test', 'Refund', {'evaluation': {'scorers': {'grounded': config}}})
    client = Mock()
    experiment = StoredExperiment(client=client, version=1)
    experiment.content = {
        'fields': [{'name': 'message', 'role': 'input'}, {'name': 'label', 'role': 'reference'}],
        'rows': [{'message': 'Refund this order', 'label': 'private tester label'}],
    }
    scorers = InstalledScorerLibrary().get_scorers(dataset, ['grounded'])
    settings = SimpleNamespace(evaluation_id='run', concurrency=1, dataset_version=datetime.now(timezone.utc))
    experiment.execute(settings, dataset, HttpAgentTarget('http://agent.test/invoke'), scorers)
    sample = SampleDocument.model_validate(client.sample.call_args.args[1]).model_dump()
    assert sample['status'] == 'FAIL'
    assert sample['scores'][0]['source'] == 'mock'
    assert sample['scores'][0]['decision']['answers']['supported']['noul'] == 0
    summary = aspect_results({'datasets': [{'dataset_id': 'test', 'dataset_version': 1, 'sample_count': 1,
        'scorer_bindings': [{'id': 'grounded', 'aspect': 'grounding', 'execution': config}]}]}, [sample])
    assert [(a['source'], a['evaluated'], a['passed']) for a in summary['aspects']] == [('mock', 1, 0)]
