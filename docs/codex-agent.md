# Codex + GLM Agent evaluation

**Current deployment:** Codex now runs in its own Kubernetes Agent container, managed
from the Target tab. See [Target runtime](target-runtime.md) for current versions,
configuration and operations. The host bridge sections below document the earlier
integration path and are no longer required for the managed Target.

## Design and implementation

The Agent loop, shell execution and workspace handling are provided by Codex CLI.
The underlying LLM is GLM, using the existing `glm-dev` credentials and requested
model `glm-4.7`. Each invocation explicitly configures `model_provider=eval_glm`
with `wire_api=responses`, an environment-based API key and
`https://open.bigmodel.cn/api/v1`. Missing GLM credentials fail closed. There is no
ChatGPT/OpenAI model fallback and no change to the user's global Codex configuration.

The existing GLM Chat Completions address `/api/coding/paas/v4` is not the Codex
Responses address. See [the official GLM Codex setup](https://docs.bigmodel.cn/cn/coding-plan/tool/codex).

The host adapter exposes the existing HTTP `agent-evidence/v1` contract. A
Kubernetes worker invokes it using a dedicated bearer Secret. Each case gets a
fresh read-only workspace containing synthetic orders and a versioned prompt.
Only completed command events from real Codex JSONL become tool evidence. No MCP
or Skill events are invented. Agent/prompt/tool references include IDs and versions.
The trajectory records the configured provider/model and Codex's reported usage;
it does not claim to intercept every model request or identify upstream routing.

The benchmark checks pending, complete and missing orders. Two real Rule scorers
compare structured status against the hidden reference and check a successful
command execution. Tool success alone does not prove grounding or that the correct
file was consulted. These are real Agent runs and deterministic scores, not Decision
mock scores. The three synthetic cases validate integration, not production quality.

Direct Codex reuses the HTTP target adapter without an additional Agent runtime.
Hermes is an alternative Agent runtime; selecting a model provider in Hermes is
different from executing Codex's Agent loop. A2A wrapping can be added later.

## Files and implementation steps

1. `tests/test_codex_agent.py`: evidence conversion, failure handling, authorization,
   model credential requirements, request timeout and project-scoped Secret selection.
2. `src/evaluation_backend/codex_agent.py`: bounded subprocess execution, isolated
   temporary workspaces, strict output validation and real command event evidence.
3. `agent_credentials.py`, `agent_target.py`, `runs.py`: project/target Secret
   references and per-environment HTTP timeout.
4. `scripts/seed_codex_agent.py`: idempotent creation of the GLM target, versioned
   dataset/environment and two installed Rule scorers.
5. Build/deploy backend, start the host adapter, trigger through the normal target
   endpoint, then read persisted samples, component versions and aspect results.

## Local operation

Credentials live in private runtime files (mode 0600), never in source or images.
From the backend root:

```sh
PYTHONPATH=src python3 scripts/start_codex_agent.py \
  --model-config /tmp/eval-codex-glm.json \
  --token-file /tmp/eval-codex-token --host 0.0.0.0 --port 18094
EVAL_SEED_API=http://127.0.0.1:18083 PYTHONPATH=src python3 scripts/seed_codex_agent.py
```

The model file contains `model` and `token`. Its original Chat Completions `address`
is not used; `--base-url` selects the Responses provider. Keep these files private
and recreate them if temporary storage is cleared. The adapter must be running
on the Mac for later UI-triggered runs to succeed.

The API deployment registers `individual/codex-glm-refund-live` in
`EVAL_AGENT_TARGETS` at `http://host.orb.internal:18094/invoke`, and maps the same
project/target in `EVAL_AGENT_TARGET_SECRETS` to Secret `codex-agent-token` (key
`token`). Secret values are injected into the worker, not stored in report snapshots.
The dataset is `codex-glm-refund-live-v1`; its environment allows 180 seconds per
HTTP call while the adapter bounds Codex at 150 seconds and accepts one call at a
time. Set concurrency to 1. The model catalog shown by the workbench uses `glm-dev`.

This is a development bridge with token authentication, not a public service.
The CLI uses `--ignore-user-config`, `--ephemeral` and `--sandbox read-only`.
OpenShell is still blocked by the OrbStack node runtime, so the measurement worker
runs directly in Kubernetes and Codex runs on the host. Replacing the host with an
OpenShell-compatible worker remains a separate runtime step.

## GLM structured-output compatibility

In the first live trial the GLM completion ignored the CLI output schema and
returned a fenced object with `order_id` instead of `answer`. Prompt version
`1.1.0` specifies the exact fields in its text. The parser accepts an optional
JSON Markdown fence, then still rejects missing or extra keys. A malformed model
answer is a failed sample; expected answers are never used to repair it.

## Verified local run (2026-11-29)

- Target: `codex-glm-refund-live`, target version 2, Agent/prompt version `1.1.0`.
- CLI: `0.153.2`; provider: GLM; requested model: `glm-4.7`.
- Run: `eval-4c5f8261f7ccb64fbcbf384e`.
- Experiment: `exp-4c5f8261f7ccb64fbcbf384e0edf089f`.
- Three cases completed with statuses pending, complete, unknown; all passed.
- Completion and tool-use: 3/3 each, mean Rule score 1.0, source `real`.
- Each sample contains one observed successful command call. Mean end-to-end
  sample latency was approximately 39.4 seconds.
- Backend/API image: `evaluation-worker:codex-glm-20261129-1`.
- Focused regression checks: 36 passed. The earlier failed-format trial is retained
  separately; superseded non-GLM target/dataset/environment were archived.
- Report: http://127.0.0.1:18083/individual/evaluation/reports?evaluationId=eval-4c5f8261f7ccb64fbcbf384e

## Kubernetes 搭建（推荐路径）

以下命令从后端仓库根目录执行。需要 Docker、kubectl、Node/npm；API 已部署且
能访问 Elasticsearch。先确认 `kubectl config current-context`，示例显式使用
`orbstack` 和 `evaluation` namespace。本文的版本是已验证组合，不代表最新版本。

### 1. 构建独立 Agent 镜像

构建上下文必须放在临时目录，不能直接把包含本机配置或密钥的目录作为上下文。
ARM64 节点用下面的包；AMD64 节点改为 `linux-x64`、
`x86_64-unknown-linux-musl` 和 `linux/amd64`。

```bash
agent_build_dir=$(mktemp -d)
npm pack @openai/codex@0.153.2-linux-arm64 \
  --ignore-scripts --pack-destination "$agent_build_dir"
tar -xzf "$agent_build_dir/openai-codex-0.153.2-linux-arm64.tgz" \
  -C "$agent_build_dir"
mkdir "$agent_build_dir/context"
cp -R "$agent_build_dir/package/vendor/aarch64-unknown-linux-musl" \
  "$agent_build_dir/context/vendor"
cp src/evaluation_backend/codex_agent.py "$agent_build_dir/context/agent.py"
cp src/evaluation_backend/codex_capture.py "$agent_build_dir/context/codex_capture.py"
docker build --platform linux/arm64 -f deploy/Dockerfile.agent \
  -t evaluation-codex-agent:my-release "$agent_build_dir/context"
```

npm 校验包完整性；保留构建时的包版本和 integrity 信息。镜像只包含 Codex、
Agent HTTP 服务和 curl/jq/git 等基础工具，没有测评 worker 或 DeepEval。
OrbStack 可直接使用本地镜像。其他集群需把镜像推送到集群能访问的镜像仓库，
或使用该集群的镜像导入方式；发布后不要覆盖同一 tag。

### 2. 配置凭据（只在本机/集群内操作）

准备两个仓库外、权限为 `0600` 的文件：

- `/private/path/glm-provider-token`：现有 GLM Coding Plan API 凭据。
- `/private/path/agent-access-token`：独立随机生成的 Agent 服务访问令牌。

这些路径是占位路径；本文不包含凭据值。不要把真实值写到命令行参数、
Git 文件、Target prompt、workspace files 或 Docker build arguments 中。

```bash
kubectl --context orbstack -n evaluation create secret generic codex-glm-provider \
  --from-file=token=/private/path/glm-provider-token
kubectl --context orbstack -n evaluation create secret generic codex-agent-token \
  --from-file=token=/private/path/agent-access-token
kubectl --context orbstack apply -f deploy/kubernetes/agent-runtime-rbac.yaml
```

以上是首次创建命令；若 Secret 已存在，应复用或通过本地 Secret 管理流程更新，
不要输出、提交其 YAML、`data` 或 `stringData`。如更换 access Secret 名称，
同步修改 RBAC 的 `resourceNames`，不要扩大为读取全部 Secret。

### 3. 注册运行配置

以下 JSON 只有公开配置和 Secret 名称，没有密钥值。服务端 profile 决定可用
镜像、模型与凭据来源；浏览器不能任意指定镜像或凭据。

```bash
kubectl --context orbstack -n evaluation set env deployment/evaluation-api \
  'EVAL_AGENT_RUNTIME_PROFILES={"glm-dev":{"image":"evaluation-codex-agent:my-release","model":"glm-4.7","base_url":"https://open.bigmodel.cn/api/v1","secret":"codex-glm-provider","access_secret":"codex-agent-token","cli_version":"0.153.2"}}'
kubectl --context orbstack -n evaluation rollout status deployment/evaluation-api
```

命令会替换整个 profile 映射；若已有其他模型，先合并其条目。GLM 的 Codex
接入使用 Responses 协议，不能填 Chat Completions 的 `/api/coding/paas/v4`。
`glm-dev` 是平台模型引用，`glm-4.7` 是实际请求的模型名。发布 Target 时会固定
profile 快照，所以 profile 更新后，需要发布新 Agent/Target 版本并重启实例。

### 4. 创建 Target 并启动

打开 **Target → New target**，选择 **Codex · managed**，填写：

| 配置 | 含义 |
|---|---|
| Target ID/name | 平台内注册对象的稳定标识及名称 |
| Agent ID/version | 当前 Target 内可复现配置的身份；改配置必须升版本 |
| Model | 服务端注册的 profile，例如 `glm-dev` |
| Prompt ID/version/instructions | 指令身份、版本及正文；改正文必须升版本 |
| Workspace files | 文件名到文本的 JSON；每次调用写入新的临时工作区 |
| Output JSON schema | 可选；有 schema 时解析并校验结构化结果，否则返回文本 |
| Timeout | 单次 Codex 执行上限，10–300 秒 |

发布后进入 **Runtime & debug → Start agent**。状态变为 Running 后可直接输入
问题。启动不需要 dataset、evaluator 或 evaluation runner profile。
不要把测试集的 reference/期望答案作为 Agent workspace 文件。

如需要重建已有退款测评示例，可先运行：

```bash
EVAL_SEED_API=http://127.0.0.1:18083 PYTHONPATH=src python3 scripts/seed_codex_agent.py
PYTHONPATH=src python3 scripts/publish_managed_codex.py --agent-version 2.0.1
```

初始化脚本只补建缺失配置；不会覆盖已有版本。第二个脚本把已有 Target 发布为
托管配置并保留测评设置。Agent ID/version 已使用过且配置发生变化时，传入新的版本。
启用 API token 鉴权的环境需通过环境变量提供 `EVAL_TRIGGER_TOKEN`；不写进脚本。

## Debug 模式

这里的 Debug 指 **独立 Agent 的直接调用与日志查看**，没有开启无限权限或关闭
Codex sandbox。仍使用 `--sandbox read-only`、非 root 容器及只读根文件系统。
不加载用户全局 Codex 配置，不回退到 ChatGPT/OpenAI 模型。

推荐 UI 流程：

1. Configuration 检查已发布 Agent 配置及版本。
2. Runtime & debug 查看运行版本。出现旧版本提示时先 Stop，再 Start。
3. 输入问题并 Send to agent，查看 Response & tool evidence。
4. 检查真实工具命令、退出码、Agent/prompt/tool 的 ID/version 和 GLM 配置。
5. 查看 Runtime logs，确认调用耗时、退出码及格式校验错误。
6. 调试通过后到 Evaluation 绑定 dataset/scorer，触发正式报告。

直接调用不会创建报告。实例是常驻 HTTP 服务，每次调用启动一个新的临时 Codex
会话；当前不是持续多轮聊天，也不是交互式终端。停止实例会删除 Deployment、
Service 和临时磁盘，不删除版本和历史报告。外部 Hermes/A2A 目前不支持此启停入口。

本地无 API token 鉴权部署，可用以下命令复现 UI 的直接调试；有鉴权时应通过
受保护的客户端配置提供请求头，不在 shell history 中粘贴真实凭据。

```bash
curl --fail-with-body -H 'X-Project-ID: individual' \
  http://127.0.0.1:18083/api/v1/evaluations/targets/codex-glm-refund-live/instance
curl --fail-with-body --max-time 190 \
  -H 'X-Project-ID: individual' -H 'Content-Type: application/json' \
  -d '{"message":"What is the refund status of ORD-101?"}' \
  http://127.0.0.1:18083/api/v1/evaluations/targets/codex-glm-refund-live/instance/invoke
```

命令行排查容器时，先通过 `instance` 响应获取 Deployment 的 `name`：

```bash
kubectl --context orbstack -n evaluation get pods -l agenteval.io/managed-agent=true
kubectl --context orbstack -n evaluation logs deployment/AGENT_DEPLOYMENT --tail=100
kubectl --context orbstack -n evaluation exec deployment/AGENT_DEPLOYMENT -- codex --version
```

`AGENT_DEPLOYMENT` 为占位符。不要执行 `env`、读取 Secret 或在共享日志中输出凭据。
分享 debug 结果前检查用户输入、文件内容和工具输出是否含业务敏感信息。

| 现象 | 检查与处理 |
|---|---|
| External，不能 Start | 尚未发布 managed Codex 配置；外部服务自行管理 |
| 409 / stale | Target 与运行实例版本不同；停止旧实例再启动当前版 |
| Starting / ImagePullBackOff | 镜像 tag、CPU 架构、集群可见性和拉取权限 |
| Missing Secret / 403 | Secret 名称、`token` 字段及受限 RBAC 是否对应 |
| Codex home 不存在 | 使用包含初始化修复的镜像；可写目录位于 `/tmp` |
| GLM 401/403 | 通过本地安全流程核对 provider Secret、套餐和 Responses endpoint |
| 502 / invalid evidence | 查看日志；GLM 可能不严格遵守 schema，在 prompt 明确字段要求 |
| 504 | 查看 GLM 连通性和执行耗时；API/runner timeout 应大于 Agent timeout |
| 429 / busy | 每个实例串行处理，测评 concurrency 设为 1；避免同时手工调试 |
| OpenShell 启动失败 | 当前 OrbStack 的 Strict supplemental-group 限制；本实现标记 Kubernetes |

输出适配器兼容 JSON 的 Markdown fence，但仍校验字段；不会拿期望答案修补
Agent 输出。调用失败会保留为错误，规则分数不会伪造。
