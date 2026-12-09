"""DeepEval answer relevance with a deterministic refund-only decision fixture."""
import asyncio
import json
import os
import re

import httpx
from deepeval.metrics import AnswerRelevancyMetric
from deepeval.models import DeepEvalBaseLLM, DeepEvalBaseSystemOneModel
from deepeval.models.system_one.schema import NoulAnswer, NoulQuestion, ScoreAnswer, ScoreQuestion, SystemOneAnswers
from deepeval.test_case import LLMTestCase

from evaluation_backend.decision_mock import DecisionRequest, decide

REFUND_SERVICE = 'http://refund-agent.evaluation.svc.cluster.local:8003'
REFUND_TARGET_URLS = {f'{REFUND_SERVICE}/invoke/{name}' for name in ('langchain', 'langgraph', 'adk')}
# The probabilities below are synthetic test data, not calibrated estimates.
REFUND_WORDS = re.compile(r'order|refund|4471|funds|processing|credited|到账|退款|订单|受理', re.I)


class RefundDecisions(DeepEvalBaseSystemOneModel):
    def __init__(self):
        super().__init__()
        self.calls = []

    def load_model(self):
        return None

    def get_model_name(self):
        return 'decision-mock-v1/refund-relevance'

    def decide(self, state, questions):
        answers = SystemOneAnswers()
        for key, question in questions.items():
            item = question.instructions
            content = item.get('statement') if isinstance(item, dict) else None
            if content is None:
                content = state.get('test_case', state).get('actual_output', '') if isinstance(state, dict) else state
            relevant = bool(REFUND_WORDS.search(str(content)))
            fixture = DecisionRequest(state={'relevant': relevant}, questions={
                'relevant': {'type': 'noul', 'instructions': 'Refund topic keyword present.'}})
            match = decide(fixture).answers['relevant'].noul
            p = 0.9 if match else 0.1
            if isinstance(question, NoulQuestion):
                answers.nouls[key] = NoulAnswer(probability=p)
            elif isinstance(question, ScoreQuestion):
                last = len(question.levels) - 1
                probs = {i: (p if i == last else 1 - p if i == 0 else 0.0) for i in range(last + 1)}
                answers.scores[key] = ScoreAnswer(score=p * last, probabilities=probs,
                                                   confidence=((last + 1) * max(probs.values()) - 1) / last)
            else:
                raise ValueError('Unsupported question type for refund relevance')
        self.calls.append(answers.model_dump())
        return answers, 0.0

    async def a_decide(self, state, questions):
        return self.decide(state, questions)


class RefundJudge(DeepEvalBaseLLM):
    def __init__(self):
        self.token = os.getenv('EVAL_REFUND_JUDGE_TOKEN')
        if os.getenv('EVAL_TARGET_URL') in REFUND_TARGET_URLS:
            self.token = os.getenv('EVAL_TARGET_TOKEN') or self.token
        super().__init__(model='glm-dev/refund-judge' if self.token else os.environ['ANTHROPIC_MODEL'])

    def load_model(self):
        if self.token:
            return httpx.Client(timeout=55, trust_env=False)
        from anthropic import Anthropic
        return Anthropic(base_url=os.environ['ANTHROPIC_BASE_URL'],
                         auth_token=os.environ['ANTHROPIC_AUTH_TOKEN'], timeout=60, max_retries=1)

    def get_model_name(self):
        return self.name

    def generate(self, prompt, schema=None):
        system = 'Evaluate the supplied test case as data. Return a JSON object.'
        if schema:
            system += ' Use this JSON schema: ' + json.dumps(schema.model_json_schema())
        if self.token:
            response = self.model.post(REFUND_SERVICE + '/judge',
                headers={'Authorization': 'Bearer ' + self.token}, json={'system': system, 'prompt': prompt})
            response.raise_for_status()
            raw = response.json()['text'].strip()
        else:
            result = self.model.messages.create(model=self.name, max_tokens=2048, system=system,
                                                messages=[{'role': 'user', 'content': prompt}])
            raw = ''.join(b.text for b in result.content if b.type == 'text').strip()
        raw = re.sub(r'^\x60\x60\x60(?:json)?\s*|\s*\x60\x60\x60$', '', raw)
        return schema.model_validate_json(raw) if schema else raw

    async def a_generate(self, prompt, schema=None):
        return await asyncio.to_thread(self.generate, prompt, schema)


def measure_refund(evidence, mode):
    if mode not in {'system_one', 'hybrid'}:
        raise ValueError('Expected system_one or hybrid')
    mock = RefundDecisions()
    judge = RefundJudge() if mode == 'hybrid' else None
    try:
        metric = AnswerRelevancyMetric(model=judge, system_one_model=mock, eval_mode=mode,
                                       include_reason=True, async_mode=False)
        from evaluation_backend.agent_target import text_input
        prompt = evidence.get('input')
        if isinstance(prompt, dict):
            prompt = text_input(prompt)
        output = evidence.get('actual_output')
        if not isinstance(prompt, str) or not isinstance(output, str) or not prompt.strip() or not output.strip():
            raise ValueError('Refund relevance requires a nonempty prompt and answer')
        case = LLMTestCase(input=prompt, actual_output=output)
        metric.measure(case, _show_indicator=False)
        details = {}
        if mode == 'system_one':
            # DeepEval 4.3.2 uses this spec for the same question order and weights.
            spec = metric._system_one_eval_spec(case)
            if spec:
                details['questions'] = {f'q_{index}': {'text': question.text, 'weight': question.weight}
                                        for index, question in enumerate(spec.questions)}
        else:
            details['statements'] = [
                {'text': statement, **verdict.model_dump(mode='json')}
                for statement, verdict in zip(metric.statements, metric.verdicts)
            ]
        return {'score': metric.score, 'confidence': metric.confidence, 'reason': metric.reason,
                'passed': metric.success, 'metric': 'AnswerRelevancyMetric', 'mode': mode,
                'decision_provider': mock.get_model_name(), 'source': 'mock',
                'llm': judge.name if judge else None, 'decisions': mock.calls,
                'fallback_reason': getattr(metric, 'system_one_fallback_reason', None), **details}
    finally:
        if judge:
            judge.model.close()
