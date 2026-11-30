# Evaluation API 接入指南

本地 [Swagger UI](http://127.0.0.1:18082/api/v1/evaluations/docs) 和 [OpenAPI JSON](http://127.0.0.1:18082/api/v1/evaluations/openapi.json) 与后端一起提供。其他环境只需更换服务地址。

以下例子使用 Bash、`curl`、`jq` 和 Python 3。先设置服务地址和项目。如果部署启用了 Bearer 鉴权，通过环境变量提供 `AGENTEVAL_TOKEN`。

```bash
api_base='http://127.0.0.1:18082/api/v1/evaluations'
api_headers=(-H 'X-Project-ID: individual')
if [[ -n "${AGENTEVAL_TOKEN:-}" ]]; then
  api_headers+=(-H "Authorization: Bearer ${AGENTEVAL_TOKEN}")
fi
```

## 1. 列出 Evaluation，选择一个 ID

```bash
curl -fsS "${api_headers[@]}" "$api_base/targets" |
  jq '.items[] | {id, name, version}'
```

## 2. 查询选定 Evaluation 的配置

```bash
evaluation_id='替换成上一步选定的 id'
config=$(curl -fsS "${api_headers[@]}" "$api_base/targets/$evaluation_id/config") || exit 1
printf '%s\n' "$config" | jq '{revision, benchmark_dataset_name, benchmarks, default_endpoint, concurrency}'
revision=$(jq -er '.revision' <<< "$config") || exit 1
```

`revision` 用于确认启动时使用的仍是刚查询到的配置。在 Elasticsearch 部署中，单条记录的版本由 `_seq_no:_primary_term` 表示。如果 Evaluation 关联的 Dataset 有独立版本，触发版本会同时包含两条记录的版本，例如 `2820:18/2926:20`，前半段来自 Evaluation，后半段来自 Dataset。任一记录变化都会使旧的触发版本失效。

客户端只需原样传回配置详情中的完整 `revision`。如果返回 `409 Target config changed; reload before triggering`，重新读取同一个 Evaluation 的配置并确认内容，然后提交新的 `config_revision`。

## 3. 触发一次测评

只想用当前配置运行时，可以省略请求体。服务会读取最新保存的 Evaluation 和关联 Dataset，并使用默认 endpoint 和环境并发度。没有指定 `Idempotency-Key` 时，每次调用都会启动一次新测评。

```bash
curl -fsS "${api_headers[@]}" -X POST "$api_base/targets/$evaluation_id/runs"
```

本地免鉴权部署可省略项目头。启用鉴权的环境仍需提供项目头和 Bearer token。

下面的函数为一次新测评生成随机 UUID v4，并保存本次请求体和响应供后续操作使用。

```bash
trigger_evaluation() {
  run_body=$1
  run_key=$(python3 -c 'import uuid; print(uuid.uuid4())') || return 1
  run_response=$(send_evaluation_request) || return 1
  printf '%s\n' "$run_response" | jq '{id, experiment_id, status}'
}

send_evaluation_request() {
  curl -fsS "${api_headers[@]}" \
    -H 'Content-Type: application/json' \
    -H "Idempotency-Key: $run_key" \
    --data "$run_body" \
    "$api_base/targets/$evaluation_id/runs"
}
```

以下三种方式任选一种，每次调用都会创建一次新的测评。

**使用默认 Guardrail endpoint**。省略 `endpoint_url`、`provider` 和 `guardrail_id`。省略 `concurrency` 时使用执行环境的默认并发度。

```bash
trigger_evaluation "$(jq -cn --arg rev "$revision" '{config_revision:$rev}')"
```

**手填 Guardrail URL**。填写当前项目中已登记且启用的完整地址，包括路径。

```bash
guardrail_url='https://guardrail.example/scans'
trigger_evaluation "$(jq -cn --arg rev "$revision" --arg url "$guardrail_url" \
  '{config_revision:$rev, endpoint_url:$url, concurrency:16}')"
```

URL 与多个注册项匹配时，服务优先选用其中的默认 endpoint。也可以在请求里加 `provider` 缩小匹配范围。

**按注册 ID 指定**。同时填写 `provider` 和 `guardrail_id`。

```bash
curl -fsS "${api_headers[@]}" "$api_base/guardrail-instances" |
  jq '.providers[] | {provider:.id, endpoints:[.instances[] | select(.enabled) | {id, address}]}'

trigger_evaluation "$(jq -cn --arg rev "$revision" --arg provider 'f5' --arg endpoint 'mock-guardrail' \
  '{config_revision:$rev, provider:$provider, guardrail_id:$endpoint}')"
```

如果响应超时或断线，用同一个 Key 和请求体重试同一次提交。在同一终端执行 `run_response=$(send_evaluation_request)`，即可沿用刚才的 `run_key` 和 `run_body`。

### 使用 Excel 里的 cases

在 Swagger 先调用 **Upload and validate an Excel workbook**，上传原始 `.xlsx` 文件。文件应包含 Dataset 的全部 Benchmark sheet；可以用 **Download the benchmark Excel workbook** 获取同样的格式。上传接口仅校验并返回临时引用，下一步才会触发运行。

```bash
revision_query=$(jq -rn --arg value "$revision" '$value | @uri')
upload=$(curl -fsS "${api_headers[@]}" -H 'Content-Type: application/octet-stream' \
  --data-binary @cases.xlsx \
  "$api_base/targets/$evaluation_id/benchmark-upload?config_revision=$revision_query") || exit 1
trigger_evaluation "$(jq -c --arg rev "$revision" \
  '{config_revision:$rev, datasets:[.items[] | {dataset_id,dataset_version,upload_id:.id}]}' <<< "$upload")"
```

如需手填 endpoint，在最后一行生成的 JSON 中加 `endpoint_url`。触发和上传必须使用同一个 `config_revision`。

## 4. 查看执行状态和报告

触发响应有两个不同的 ID。用 `id` 查询执行状态，用 `experiment_id` 查询报告详情。报告列表也会返回 `experiment_id`。

```bash
run_id=$(jq -er '.id' <<< "$run_response") || exit 1
experiment_id=$(jq -er '.experiment_id' <<< "$run_response") || exit 1

curl -fsS "${api_headers[@]}" "$api_base/runs/$run_id" | jq '{id, status}'
curl -fsS "${api_headers[@]}" "$api_base/reports/$experiment_id?summary_only=true" | jq .
curl -fsS "${api_headers[@]}" "$api_base/reports" |
  jq '.items[] | {id, experiment_id, status}'
```

测评运行中，报告可能还未生成，或返回 `partial: true`。可用 `GET /runs/{id}` 查询状态，完成后再读报告。需要样本明细时，去掉 `summary_only=true`，用 `limit`、`offset` 和响应中的 `nextOffset` 分页。
