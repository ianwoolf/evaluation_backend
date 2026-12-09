# Local decision model testing

## 在 AgentEval 看懂并配置一个 Evaluator

打开 **Agent → Evaluators**。Evaluator 定义怎样判分，Benchmark 提供样本，Target 是被调用的 Agent。
在 **Execution** 编辑的是评分方法。保存草稿会更新 ES 中该 Evaluator 的 `draft.execution`，
发布会把配置写入一个独立版本。Agent Dataset 绑定的是具体 Evaluator 版本。
发起测评时 API 从 ES 解析绑定并保存运行快照，Worker 按快照执行。历史报告可按当时的版本读回。

在 **View execution settings sent to the Worker** 可以看到界面生成的配置。
**Try it · test a sample** 填的是单次试跑用的样本，比如用户请求、Agent 回答和工具结果。

### 检查已发生的事，选 Rule

现有的 **Refund · Order verification**（ID `refund-order-rule`）是一个 Rule Evaluator。
在 **Execution** 可看到它检查
`final_state.order_check.verified_before_submission` 是否等于 `true`。
这个布尔值由退款服务根据实际工具调用和回执生成。服务检查是否先查到订单可退款，再提交申请并取得
`pending` 回执。Worker 读取布尔值，相等得 1，不相等得 0，缺少字段则报错。
创建规则时可点 **Use the refund order verification rule** 填入配置和试跑样本。
换场景时，选该 Agent 或适配层实际提供的证据字段。检查两个工具都被调用和检查它们的顺序是两件事。

### 先选 System One 或 Hybrid

在 **Decision model (mock) → Execution** 选择评分流程。

| 模式 | Evaluator 中填写的内容 | Worker 怎样算分 |
| --- | --- | --- |
| System One | 证据、固定题目、每题权重和模拟条件 | 用这一组题判断每条样本，计算数值题的加权平均。 |
| Hybrid | 证据、问题生成模型 ID、生成提示和逐项模拟条件 | 将提示和样本证据交给 LLM，生成问题及证据片段。mock 逐项返回 0 或 1，最终分数是通过的比例。 |

`inputs` 选择从每条样本提供哪些数据。`input` 是用户请求及其他输入，`actual_output` 是 Agent 最终回答，
`expected_output` 是 Benchmark 参考答案，`tools_called` 是观测到的工具调用，`final_state` 是 Agent
服务返回的结构化结果。数据路径以其中一个字段为起点，例如 `final_state.order_check.verified_before_submission`。

**System One** 在表单里编辑题目和权重。下面是一道直接读取布尔证据的示例。加第二道题后，权重 2 的
题目在平均分里的贡献是权重 1 题目的两倍。mock 按字段或关键词条件返回结果。
每题的证据下拉框只显示已勾选的证据；用 **Custom field inside** 可以填写任意嵌套字段。
点击 **Add tool-call question** 会选中 `tools_called`，再在 **Mock settings** 填工具名。
它检查该工具是否出现在实际调用记录里。已有的退款顺序规则继续检查是否先查单再提交退款。

```json
{
  "engine": "decision",
  "eval_mode": "system_one",
  "inputs": ["final_state"],
  "questions": {
    "order_checked": {
      "type": "noul",
      "instructions": "提交退款前是否核验了订单？",
      "weight": 2,
      "mock": {"path": "final_state.order_check.verified_before_submission"}
    }
  }
}
```

**Hybrid** 在 **Question generation prompt** 写清楚关注什么、怎样构造是非题。平台给 LLM 传入所选字段，
并要求返回 `items` 列表，每项包含 `question` 和 `evidence`。mock 可以检查生成的 `item.evidence`、
`item.question` 或已选中的样本字段。报告展示生成的题目、证据和结果。
当前 LLM 通过平台模型注册表调用，决策步骤仍由本地 mock 执行。

```json
{
  "engine": "decision",
  "eval_mode": "hybrid",
  "inputs": ["input", "actual_output"],
  "model_id": "glm-dev",
  "extraction_prompt": "提取回答的事实陈述。对每条陈述，生成一个判断其是否回应用户请求的是非题，并保留陈述作为证据。",
  "mock": {"path": "item.evidence", "operator": "contains_any", "value": ["退款", "到账"]}
}
```

两个退款示例使用同一套通用配置。可以在 UI 修改问题、权重、生成提示和 mock 关键词，再发布新版本。
历史快照中的 `metric: refund_answer_relevancy` 仍由旧版 DeepEval 适配器执行。新版示例使用布尔 mock，
样例分数与旧版的 0.9/0.1 概率模拟有区别。参考 [DeepEval Eval Modes](https://deepeval.com/docs/evaluation-eval-modes)
和 [JevEval 自定义问题](https://deepeval.com/docs/metrics-jev-eval)。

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
/tmp/ae-refund-venv/bin/python -m evaluation_backend.refund.local --env-file .env run
```

CLI 从指定文件读取 `ANTHROPIC_BASE_URL`、`ANTHROPIC_AUTH_TOKEN` 和 `ANTHROPIC_MODEL`。三个框架共用合成订单 4471，每次独立会话执行查单和提交退款；返回的 pending 表示申请已受理。用 `run --framework langgraph` 可以只跑一个框架（也支持 langchain、adk）。执行 Agent 和 hybrid 裁判会调用指定的模型服务。LangSmith 只作 SDK 侧 OTel 导出；CLI 临时启动绑定回环地址的项目 Collector，收到的 span 进入本地 ES。工具业务数据来自 fixture。

CLI 按样本输出 run_id、sample_id、trace_id。使用这些标识回读相同 ES 数据：

```sh
/tmp/ae-refund-venv/bin/python -m evaluation_backend.refund.local --mode system_one replay \
  --run-id RUN_ID --sample-id langgraph-4471 --trace-id TRACE_ID
```

`system_one` 在 ES 回放后只调用确定性决策 mock，`hybrid` 由 Anthropic 提取陈述并解释，逐项判断用同一个 mock。CLI 保留早期的 DeepEval 4.3.2 AnswerRelevancyMetric，用于验收原生 SDK span 和历史快照。报告包含订单调用核验、逐题输出、confidence 和回退原因。缺失所需证据时返回 insufficient_evidence。这个旧版 execution 仍可读取：

```json
{"engine":"decision","metric":"refund_answer_relevancy","eval_mode":"system_one"}
```

本地协议测试使用临时 Anthropic 测试服务，无需商业凭据。ES 要先启动：

```sh
cd evaluation-backend
EVAL_TEST_REFUND_ES=1 DEEPEVAL_TELEMETRY_OPT_OUT=1 /tmp/ae-refund-venv/bin/python -m pytest -q tests/test_refund_local_es.py tests/test_refund_agents.py
```
