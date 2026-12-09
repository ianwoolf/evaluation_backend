import json
import pytest
from evaluation_backend.executable_scorers import validate_execution, evaluate_execution


def test_rule_types_missing_and_no_model():
    rule={'engine':'rule','operator':'equals','actual':'actual_output.has_issue','expected_path':'expected_output.has_issue'}
    assert evaluate_execution(rule,{'actual_output':{'has_issue':False},'expected_output':{'has_issue':False}}).value==1
    assert evaluate_execution(rule,{'actual_output':{'has_issue':0},'expected_output':{'has_issue':False}}).value==0
    with pytest.raises(ValueError):evaluate_execution(rule,{'actual_output':{},'expected_output':{'has_issue':False}})


def test_prompt_binding_and_strict_response():
    config={'engine':'llm_judge','strategy':'prompt','model_id':'glm-dev','inputs':['input','actual_output'],'prompt':'Assess {{actual_output.answer}} against {{input.question}}'}
    seen=[]
    def judge(model,messages,timeout):
        seen.append((model,messages));return '{"score":0.7,"reason":"Partial answer"}'
    assert evaluate_execution(config,{'input':{'question':'Q'},'actual_output':{'answer':'A'}},judge=judge).value==.7
    assert seen[0][0]=='glm-dev' and '"A"' in seen[0][1][1]['content']
    with pytest.raises(ValueError):validate_execution({**config,'prompt':'{{secret.token}}'})
    with pytest.raises(ValueError):evaluate_execution(config,{'input':{},'actual_output':{'answer':'A'}},judge=judge)
    with pytest.raises(ValueError):evaluate_execution(config,{'input':{'question':'Q'},'actual_output':{'answer':'A'}},judge=lambda *a:'{"score":2,"reason":"bad"}')


def test_system_one_uses_published_questions_and_weights_without_calling_an_llm():
    def question(text, keyword, weight):
        return {'type': 'noul', 'instructions': text, 'weight': weight,
                'mock': {'path': 'actual_output', 'operator': 'contains_any', 'value': [keyword]}}

    config = validate_execution({'engine': 'decision', 'eval_mode': 'system_one', 'inputs': ['actual_output'],
        'questions': {'status': question('Was it delivered?', 'delivered', 2),
                      'date': question('Was a date included?', 'Monday', 1)}})
    score = evaluate_execution(config, {'actual_output': 'The parcel was delivered.'},
        judge=lambda *args: pytest.fail('System One must not call the LLM'))
    assert score.value == pytest.approx(2 / 3)
    assert score.decision['mode'] == 'system_one'
    assert score.decision['answers']['status']['noul'] == 1
    assert score.decision['answers']['date']['noul'] == 0


def test_hybrid_uses_configured_prompt_and_leaves_scoring_to_the_mock():
    config = validate_execution({'engine': 'decision', 'eval_mode': 'hybrid', 'inputs': ['actual_output'],
        'model_id': 'glm-dev', 'extraction_prompt': 'Collect delivery claims only.',
        'mock': {'path': 'item.evidence', 'operator': 'contains_any', 'value': [' delivered ']}})
    envelope = {'actual_output': 'The parcel was delivered. The sky is blue.', 'expected_output': 'Hidden'}

    def extract(model, messages, timeout):
        assert model == 'glm-dev'
        assert 'Collect delivery claims only.' in messages[0]['content']
        assert json.loads(messages[1]['content']) == {'actual_output': envelope['actual_output']}
        payload = {'items': [{'question': 'Was it delivered?', 'evidence': 'The parcel was delivered.'},
                             {'question': 'Is the sky blue?', 'evidence': 'The sky is blue.'}]}
        return '```json\n' + json.dumps(payload) + '\n```'

    score = evaluate_execution(config, envelope, judge=extract)
    assert score.value == .5
    assert [item['value'] for item in score.decision['items']] == [1, 0]
    with pytest.raises(ValueError):
        evaluate_execution(config, envelope, judge=lambda *args: '{"items":[]}')
    with pytest.raises(ValueError):
        validate_execution({**config, 'mock': {'path': 'expected_output', 'operator': 'value'}})


def test_tool_question_matches_observed_call_names_not_answer_text():
    config = validate_execution({'engine': 'decision', 'eval_mode': 'system_one', 'inputs': ['tools_called'],
        'questions': {'query_order_called': {'type': 'noul', 'instructions': 'Was the order queried?',
            'mock': {'path': 'tools_called', 'operator': 'tool_called', 'value': 'query_order'}}}})
    for call in ('query_order', {'name': 'query_order'}, {'tool': {'id': 'query_order'}}):
        assert evaluate_execution(config, {'tools_called': [call]}).value == 1
    assert evaluate_execution(config, {'tools_called': [{'name': 'query_order_details'}],
                                       'actual_output': 'I called query_order'}).value == 0
    with pytest.raises(ValueError, match='Insufficient evidence'):
        evaluate_execution(config, {'actual_output': 'I called query_order'})
