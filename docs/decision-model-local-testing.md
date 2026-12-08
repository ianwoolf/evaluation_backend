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

Create an `AGENT` Target with ID `refund-agent` through the target catalog. In
**Evaluation management → Agents → External agents**, save its endpoint URL, for
example `http://agent-fixture:8080/invoke`, under the same Target ID and project.

Use a standard run with a published dataset and installed scorer. The worker provides only `{"input":{...}}` to the endpoint. The endpoint returns `actual_output` and optional `tools_called`, `retrieval_context`, `trajectory` and `final_state`. For the refund example, return the fields in its `state` as the endpoint response. Evidence from the endpoint takes precedence over fixtures when the scorer reads runtime fields. Agent endpoints in Kubernetes must be reachable from the worker Pod.

The HTTP example uses the standard Agent evidence envelope. See [Agent evaluation](agent-openshell.md) for the Hermes and A2A adapters.

## SDK 退款 Agent、本地 OTLP 与 ES 回放

在 AgentEval 仓库根目录使用 Python 3.11。以下 ES 命令适合首次建立独立的本地测试实例。若已有兼容的 ES，可通过 `EVAL_ES_URL` 指向该实例；本示例默认使用独立索引前缀 `ae-refund`。

```sh
python3 -m venv /tmp/ae-refund-venv
/tmp/ae-refund-venv/bin/pip install -e './evaluation-backend[refund,dev]'
docker run --rm -d --name agenteval-refund-local-es -p 127.0.0.1:19200:9200 \
  -e discovery.type=single-node -e xpack.security.enabled=false \
  -e 'ES_JAVA_OPTS=-Xms384m -Xmx384m' elasticsearch:8.18.1
/tmp/ae-refund-venv/bin/python -m evaluation_backend.refund_local --env-file .env run
```

CLI 从指定文件读取 `ANTHROPIC_BASE_URL`、`ANTHROPIC_AUTH_TOKEN` 和 `ANTHROPIC_MODEL`。三个框架共用合成订单 4471，每次独立会话执行查单和提交退款；返回的 pending 表示申请已受理。用 `run --framework langgraph` 可以只跑一个框架（也支持 langchain、adk）。执行 Agent 和 hybrid 裁判会调用指定的模型服务。LangSmith 只作 SDK 侧 OTel 导出；CLI 临时启动绑定回环地址的项目 Collector，收到的 span 进入本地 ES。工具业务数据来自 fixture。

CLI 按样本输出 run_id、sample_id、trace_id。使用这些标识回读相同 ES 数据：

```sh
/tmp/ae-refund-venv/bin/python -m evaluation_backend.refund_local --mode system_one replay \
  --run-id RUN_ID --sample-id langgraph-4471 --trace-id TRACE_ID
```

`system_one` 在 ES 回放后只调用确定性决策 mock；`hybrid` 由 Anthropic 提取陈述并解释，逐项判断用同一个 mock。使用 DeepEval 4.3.2 的 AnswerRelevancyMetric 计分；示例 mock 的退款关键词和概率仅用于接口测试。报告包含独立的订单调用核验、逐题输出、confidence 和实际回退原因。原生 SDK span 提供调用身份和框架信息，演示工具额外记录参数与回执。缺失所需证据时返回 insufficient_evidence。已有 DECISION 类型的 scorer 也可使用下列 execution：

```json
{"engine":"decision","metric":"refund_answer_relevancy","eval_mode":"system_one"}
```

本地协议测试使用临时 Anthropic 测试服务，无需商业凭据。ES 要先启动：

```sh
cd evaluation-backend
EVAL_TEST_REFUND_ES=1 DEEPEVAL_TELEMETRY_OPT_OUT=1 /tmp/ae-refund-venv/bin/python -m pytest -q tests/test_refund_local_es.py tests/test_refund_agents.py
```
