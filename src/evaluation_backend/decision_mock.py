"""Deterministic, evidence-driven decision service for integration tests."""
import logging
import re
from typing import Any, Literal

from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, Field, model_validator

MODEL = 'decision-mock-v1'
PATH = re.compile(r'^[A-Za-z_][A-Za-z_0-9]*(?:\.[A-Za-z_0-9]+)*$')
MISSING = object()
logger = logging.getLogger(__name__)


class MockCondition(BaseModel):
    model_config = ConfigDict(extra='forbid')
    path: str = Field(pattern=PATH, max_length=256)
    operator: Literal['value', 'equals', 'not_equals', 'contains', 'contains_any', 'tool_called'] = 'value'
    value: Any = None
    compare_path: str | None = Field(default=None, pattern=PATH, max_length=256)

    @model_validator(mode='after')
    def validate_operands(self):
        sources = int('value' in self.model_fields_set) + int(self.compare_path is not None)
        if sources != int(self.operator != 'value'):
            raise ValueError('Comparison requires exactly one literal or compare_path')
        if self.operator == 'contains_any':
            if (self.compare_path or not isinstance(self.value, list) or not 1 <= len(self.value) <= 64
                    or any(not isinstance(word, str) or not word.strip() or len(word) > 120 for word in self.value)):
                raise ValueError('Keyword matching requires a list of 1 to 64 nonempty strings')
            self.value = [word.strip() for word in self.value]
        if self.operator == 'tool_called':
            if self.compare_path or not isinstance(self.value, str) or not 1 <= len(self.value.strip()) <= 128:
                raise ValueError('Tool-call checks require a tool name')
            self.value = self.value.strip()
        return self


class DecisionQuestion(BaseModel):
    model_config = ConfigDict(extra='forbid')
    type: Literal['noul', 'choice', 'score']
    instructions: str = Field(min_length=1, max_length=16000)
    criteria: dict[str, str] | list[str] | None = None
    mock: MockCondition | None = None
    weight: float = Field(default=1, gt=0, le=1000, allow_inf_nan=False)

    @model_validator(mode='after')
    def validate_criteria(self):
        if self.type == 'choice' and not isinstance(self.criteria, dict):
            raise ValueError('Choice requires named categories')
        if self.type == 'score' and not isinstance(self.criteria, list):
            raise ValueError('Score requires ordered levels')
        if self.type == 'noul' and self.criteria is not None:
            raise ValueError('Noul requires only a proposition')
        if self.criteria is not None:
            labels = list(self.criteria)
            if not 2 <= len(labels) <= 32 or len(set(labels)) != len(labels) or not all(s.strip() for s in labels):
                raise ValueError('Provide 2 to 32 unique nonempty labels')
        return self


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    model: Literal['decision-mock-v1'] = MODEL
    state: dict[str, Any] | str
    questions: dict[str, DecisionQuestion] = Field(min_length=1, max_length=32)


class DecisionAnswer(BaseModel):
    type: Literal['noul', 'choice', 'score']
    status: Literal['completed', 'insufficient_evidence']
    evidence_refs: list[str]
    noul: float | None = None
    choice: str | None = None
    score: float | None = None
    level: str | None = None
    probabilities: dict[str, float] | None = None


class DecisionResponse(BaseModel):
    model: str = MODEL
    source: Literal['mock'] = 'mock'
    answers: dict[str, DecisionAnswer]


def lookup(state, path):
    for segment in path.split('.'):
        if isinstance(state, dict) and segment in state:
            state = state[segment]
        elif isinstance(state, list) and segment.isascii() and segment.isdecimal() and len(segment) <= 8 and int(segment) < len(state):
            state = state[int(segment)]
        else:
            return MISSING
    return state


def evaluate_condition(state, condition):
    actual = lookup(state, condition.path)
    if condition.operator == 'value' or actual is MISSING:
        return actual
    expected = lookup(state, condition.compare_path) if condition.compare_path else condition.value
    if expected is MISSING:
        return MISSING
    if condition.operator == 'tool_called':
        if not isinstance(actual, list):
            return MISSING
        return any(expected in tool_call_names(call) for call in actual)
    if condition.operator == 'contains_any':
        if not isinstance(actual, str):
            return MISSING
        return any(word.casefold() in actual.casefold() for word in expected)
    if condition.operator == 'contains':
        if isinstance(actual, str) and isinstance(expected, str):
            return expected.casefold() in actual.casefold()
        if isinstance(actual, list):
            return any(type(item) is type(expected) and item == expected for item in actual)
        return MISSING
    equal = type(actual) is type(expected) and actual == expected
    return equal if condition.operator == 'equals' else not equal


def tool_call_names(call):
    if isinstance(call, str):
        return (call,)
    if not isinstance(call, dict):
        return ()
    tool = call.get('tool')
    return (call.get('name'), tool.get('id') if isinstance(tool, dict) else None)


def decide(request: DecisionRequest) -> DecisionResponse:
    answers = {}
    state = request.state if isinstance(request.state, dict) else {'input': request.state}
    for ident, question in request.questions.items():
        condition = question.mock
        if condition is None:
            value = state.get(ident, MISSING)
            paths = [ident]
        else:
            value = evaluate_condition(state, condition)
            paths = [condition.path] + ([condition.compare_path] if condition.compare_path else [])
        fields = {'type': question.type, 'evidence_refs': paths}
        if question.type == 'noul' and type(value) is bool:
            fields['noul'] = float(value)
        elif question.type != 'noul' and isinstance(value, str) and value in question.criteria:
            labels = list(question.criteria)
            fields['probabilities'] = {label: float(label == value) for label in labels}
            if question.type == 'choice':
                fields['choice'] = value
            else:
                fields.update(level=value, score=labels.index(value) / (len(labels) - 1))
        completed = any(key in fields for key in ('noul', 'choice', 'score'))
        answers[ident] = DecisionAnswer(
            status='completed' if completed else 'insufficient_evidence', **fields,
        )
    logger.info('decision.mock.completed questions=%d insufficient=%d',
                len(answers), sum(a.status != 'completed' for a in answers.values()))
    return DecisionResponse(answers=answers)


app = FastAPI(title='AgentEval Mock Decision Model')


@app.get('/health')
def health():
    return {'status': 'ok', 'model': MODEL, 'source': 'mock'}


@app.post('/v1/systemone', response_model_exclude_none=True)
def system_one(request: DecisionRequest) -> DecisionResponse:
    return decide(request)
