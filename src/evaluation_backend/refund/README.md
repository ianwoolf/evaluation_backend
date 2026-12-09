# 退款 Agent Demo

LangChain、LangGraph 和 Google ADK 共用一个独立的 Deployment 和 ClusterIP Service。三个入口分别为 `/invoke/langchain`、`/invoke/langgraph`、`/invoke/adk`。订单 4471 和退款回执来自演示 fixture。

## 配置和凭据

| 谁调用谁 | Secret | 配置位置 |
|---|---|---|
| AgentEval worker → 退款 Agent | `refund-agent-access`，键 `token` | 在 AgentEval **Agents → External agents** 为三个 Target 设置 **Access Secret name**。worker 用该 token 发送 Bearer 请求，退款服务用 `REFUND_AGENT_ACCESS_TOKEN` 验证。 |
| Evaluation API → 退款服务的 `/judge` | `refund-agent-access`，键 `token` | 旧版退款预设使用 `EVAL_REFUND_JUDGE_TOKEN`。新版 Hybrid 通过平台模型注册表调用选定的模型。 |
| 退款服务 → 智谱 GLM | `glm-provider`，键 `token` | 只注入退款 Deployment 的 `REFUND_GLM_API_KEY`。在同一清单中设置 `REFUND_GLM_MODEL` 与 `REFUND_GLM_BASE_URL`，默认 `glm-4.7` 和 `https://open.bigmodel.cn/api/anthropic`。 |

两个 Secret 都位于 `evaluation` namespace。首次安装时，`glm-provider` 请使用已有的有效智谱密钥。调用用的 `refund-agent-access` 可以新生成：

```bash
python3 -c 'import secrets,sys; sys.stdout.write(secrets.token_urlsafe(48))' |
  kubectl -n evaluation create secret generic refund-agent-access --from-file=token=/dev/stdin
```

现有 Secret 可直接复用。退款服务的镜像、模型和模型凭据由 [部署清单](kubernetes.yaml) 管理，无需 Managed Agent profile、Codex Deployment 或由退款服务直接读取 ES。由 AgentEval 的 worker 接收工具证据并把工具 span 写入平台 trace。

## Kubernetes 部署

从后端仓库根目录运行。先按 [平台升级说明](../../../deploy/kubernetes/README.md) 更新 Evaluation API 和 worker。构建退款镜像时，使 `WORKER_IMAGE` 指向新版 worker 镜像，并使用与部署清单一致的退款镜像标签：

```bash
docker build -f src/evaluation_backend/refund/Dockerfile \
  --build-arg WORKER_IMAGE=evaluation-worker:refund-eval-v1 \
  -t evaluation-refund-agent:standalone-20261209 .
kubectl -n evaluation apply -f src/evaluation_backend/refund/kubernetes.yaml
kubectl -n evaluation rollout status deploy/refund-agent --timeout=150s
kubectl -n evaluation exec -i deploy/evaluation-api -c api -- python - --register-targets \
  < scripts/seed_refund_catalog.py
```

本地集群需要先导入镜像。若通过镜像补丁升级现有 API，确认其环境变量 `EVAL_REFUND_JUDGE_TOKEN` 已引用上表中的 Secret。

初始化脚本会在当前项目注册 `refund-langchain`、`refund-langgraph`、`refund-adk`，并创建合成样本、Evaluator 和默认评测配置。到 **Agent → Evaluation** 选择一个 **Refund** Target 后点击 **Trigger**。也可在上面的脚本命令中使用 `python - --run langgraph` 启动单样本评测。

已有退款预设时，给上述命令加 `--upgrade-examples` 可追加可编辑版本并更新退款示例 Dataset 的绑定。
历史报告仍引用当时的版本。新版 Hybrid 示例通过注册表中的 `glm-dev` 生成问题，可在 Evaluator 中改成
其他已注册的模型。System One 的题目和权重，以及 Hybrid 的生成提示和 mock 条件均可编辑。
[模式与配置说明](../../../docs/decision-model-local-testing.md#先选-system-one-或-hybrid)

## 只初始化退款 Dataset、Benchmark 和 Evaluator

在后端仓库根目录运行以下命令。它发布订单 4471 的 Benchmark、三个退款 Evaluator，并创建绑定这些版本的
Agent Dataset。重复运行会复用已有记录和绑定。脚本无需 Agent 服务，可在部署 Agent 之前运行。

```bash
EVAL_SEED_API=http://127.0.0.1:18083 EVAL_DEFAULT_PROJECT_ID=individual \
  python3 scripts/seed_refund_catalog.py
```

启用 token 认证的环境，另外通过环境变量提供 `EVAL_AUTH_MODE=token` 和 `EVAL_TRIGGER_TOKEN`。
需要登记 Agent 地址、建立默认 Runner 配置或触发测评时，使用上一节的完整初始化脚本。

## 修改和测试

- [agents.py](agents.py) 包含三个 SDK 入口和演示工具。
- [service.py](service.py) 提供 HTTP 调用和 Hybrid 裁判接口。
- [scoring.py](scoring.py) 接入 System One 与 Hybrid。System One 的决策 mock 随 worker 执行。
- [local.py](local.py) 和 [trace.py](trace.py) 用于本地 OTLP 与 ES 回放。可参考 [本地测试说明](../../../docs/decision-model-local-testing.md)。

```bash
python -m pytest -q tests/test_refund_agents.py tests/test_refund_service.py
```
