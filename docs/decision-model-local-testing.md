# Local decision model testing

From the backend checkout, start the mock service with the installed backend dependencies.

```sh
PYTHONPATH=src python3 -m uvicorn evaluation_backend.decision_mock:app --host 127.0.0.1 --port 18085
```

```sh
curl --fail-with-body http://127.0.0.1:18085/v1/systemone \
  -H 'Content-Type: application/json' --data-binary @examples/decision-mock-refund.json
```

The refund example returns a binary value of 0 for the unsupported claim, the choice `pending`, and a progress score of 0.5. Change the tool status to `complete` to get 1 for the claim and progress. Remove the tool evidence to get `insufficient_evidence` without a numeric answer.

The route uses the System One shape with `state`, named `questions`, and typed `answers`. A mock question can include a `mock` condition with `path` and optional comparison. A standard question without this extension reads a fixture field whose key equals the question ID. Missing fixture values report insufficient evidence. The service treats natural language instructions as descriptions. It performs deterministic comparisons on the supplied evidence.

## Scorer

Create an evaluator with type **Decision model (mock)** and choose an aspect. In **Execution**, select the evidence roots in `inputs` and add named `questions` using the same format as the example. Use the example's `state` as the test evidence. The backend runs the same mock implementation in-process for scorer tests and worker runs.

A scorer requires at least one `noul` or `score` question. Its numeric score is the weighted mean of those normalized results, with higher values representing a better result. Choice answers are retained as evidence. The test response and saved scores include `source: mock` and the question breakdown. A missing required answer fails the scorer execution with an evidence error. If demo scoring is disabled through `EVAL_SCORING_ENABLED=false`, the existing fixed demo scoring mode takes precedence.

## Guardrail target

Start the existing mock Guardrail with `EVAL_MOCK_GUARDRAIL_MODE=decision` and its usual bearer token and endpoint ID. Use the existing Scan endpoint and classification scorer. Text containing the literal fixture marker `[mock-unsafe]` is blocked or flagged. Other text is cleared. The Scan response includes the decision payload and mock source. The classifier compares that prediction with the separately stored dataset label.

## HTTP Agent and Workflow

Create an `AGENT` Target through the target catalog API. Configure its deployed address in the API environment, keyed by project and target ID.

```json
{"individual":{"refund-agent":"http://agent-fixture:8080/invoke"}}
```

Set the JSON above as `EVAL_AGENT_TARGETS`. Use a standard run with a published dataset and installed scorer. The worker provides only `{"input":{...}}` to the endpoint. The endpoint returns `actual_output` and optional `tools_called`, `retrieval_context`, `trajectory` and `final_state`. For the refund example, return the fields in its `state` as the endpoint response. Evidence from the endpoint takes precedence over fixtures when the scorer reads runtime fields. Agent endpoints in Kubernetes must be reachable from the worker Pod.

The initial delivery supports an HTTP wrapper. A Hermes-specific adapter, A2A lifecycle, real Jev/OpenAI/Liquid calls and provider comparison remain separate tasks.
