# 本地 Kubernetes：评测后端与完整依赖清单

**本目录仅用于 Kubernetes。只有 Docker 的机器请使用 [Docker Compose](../docker-compose/README.md)。**

新电脑从 [deploy/README.md](../README.md) 开始；本页保留当前本机部署说明。

当前运行链路使用 ES，不依赖 Langfuse，也不需要部署 OpenShell Gateway。
UI 仓库的对应目录是 `web/deploy/kubernetes`。本目录命令在后端仓库根执行。

## 必需组件

| 组件 | K8s 资源 | 用途 / 数据 |
|---|---|---|
| evaluation-ui | Deployment、Service :8080（UI 仓库 evaluation-ui.yaml） | 独立 Nginx SPA，直接转发评测 API，无登录 |
| evaluation-api | Deployment、Service :8001 | 资源目录、上传校验、创建/查询 Job、存储 API、模型解析 |
| evaluation-es | StatefulSet、Service :9200、5Gi PVC | Dataset、Environment 历史版本、target Config、Agent 注册表、run context、样本、score、trace |
| evaluation-uploads | 1Gi PVC，仅 API 挂载 | 临时上传的标准化数据与元数据；终态/过期自动清理 |
| evaluation-runtime | ConfigMap | 集群内地址、worker 运行参数 |
| evaluation-storage | ConfigMap | 后端与 runner 共用的 ES 地址、records/samples/traces 索引名 |
| evaluation-api-config | ConfigMap | API 普通参数、项目、执行方式、镜像、配置文件路径 |
| evaluation-model-registry | ConfigMap | models.json，仅地址、模型名和 token_env 引用 |
| evaluation-ui-runtime | ConfigMap（UI 仓库） | UI JSON 参数，无凭据 |
| evaluation-credentials | Secret | 内部签名/解析 token、模型 token、可选 ES 密码/API key、OTel 认证头 |
| evaluation-api / evaluation-worker | ServiceAccount；API 配 Role/RoleBinding | API 仅在 evaluation 内创建/读取 Job、读取 Pod/log；worker 不挂 API token |
| evaluation-worker | 每次评测动态创建 Job/Pod | worker、LLM proxy、Python collector 是同一容器的子进程，无独立 Deployment |

API 使用单副本 + Recreate，避免本地 RWO 上传卷并行挂载。Worker 的 CPU/内存从已保存
Environment 版本读取，requests=limits。API 创建的测评 Job 无总运行时限，结束后保留 2 小时，失败不自动重试。
Langfuse Compose 可为历史数据保留，但不属于当前部署依赖。`otel-collector-config.yaml`
是未启用的外部 Collector 示例，不是 K8s 清单，不要 `kubectl apply -f` 整个目录。
当前 Python collector 接收 OTLP HTTP JSON 和 protobuf traces。外部 Agent 需要能访问接收端。

API 和新 runner 使用统一 Secret，模型 JSON、绑定 JSON 和 UI JSON/Nginx 配置均为 ConfigMap。
旧 evaluation-models / evaluation-trigger / evaluation-runner 已由新 Secret 取代。
旧完整平台 evaluation-ui-config 不再被精简评测服务引用，不属于当前部署依赖。

## 部署顺序

当前清单使用本地镜像 `evaluation-worker:refund-glm-20261208`，需先执行
`docker build -f Dockerfile.worker -t evaluation-worker:refund-glm-20261208 .` 并导入 K8s 节点。
此标签尚未发布到 Docker Hub。已有数据升级前，按照
下方升级流程确认存储版本。只有仍在使用旧 ES 索引布局时，才按存储文档迁移。
修改 `evaluation-storage` 后需要重启 API；新建 runner Job 自动加载新配置。

1. Docker Desktop Kubernetes Ready，context `docker-desktop`，默认 StorageClass 可动态创建 PVC。
2. 构建镜像并导入节点。重建集群会清空节点缓存，`docker images` 有镜像不代表节点有。
3. 创建 namespace；准备 Secret；部署 ES、上传 PVC、API。
4. 部署 UI 仓库的独立 Nginx 工作台，见主仓库 `web/deploy/STANDALONE.md`。
5. 通过 API 导入 Dataset、创建 Environment、保存每个 target Config，再运行评测。

```bash
docker build -f Dockerfile.worker -t evaluation-worker:refund-glm-20261208 .
# ES 使用与现有磁盘一致的版本；本地无镜像时才从官方仓库拉取。
docker pull docker.io/library/elasticsearch:8.19.23
bash deploy/kubernetes/import-local-image.sh evaluation-worker:refund-glm-20261208 docker.io/library/elasticsearch:8.19.23
kubectl --context docker-desktop create namespace evaluation --dry-run=client -o yaml | kubectl --context docker-desktop apply -f -
PYTHONPATH=src python3 deploy/kubernetes/render_secrets.py --config .env | kubectl --context docker-desktop apply -f -
kubectl --context docker-desktop apply -f deploy/kubernetes/elasticsearch.yaml
kubectl --context docker-desktop apply -f deploy/kubernetes/uploads.yaml
kubectl --context docker-desktop apply -f deploy/kubernetes/guardrails.yaml
kubectl --context docker-desktop apply -f deploy/kubernetes/services.yaml
kubectl --context docker-desktop -n evaluation rollout status statefulset/evaluation-es --timeout=180s
kubectl --context docker-desktop -n evaluation rollout status deployment/evaluation-api --timeout=120s
```

Secret 渲染要求本地忽略的配置文件提供 `EVAL_MODEL_REGISTRY`（models.json 路径）、
`EVAL_MODEL_RESOLVER_TOKEN`、`EVAL_TRIGGER_TOKEN`。现有集群已有正确 Secret 时无需重建。
stdout 含凭据，只管道给 kubectl，不保存到仓库、不回显。脚本同时生成模型 ConfigMap，
以及统一的 evaluation-credentials Secret；UI 无需 Secret。
测评配置保存在 ES 的 target-configs 记录中；保存和执行时校验 dataset/environment 的指定版本及打分器。
模型取自 environment，支持 `none`。不再需要 bindings.json 或绑定 ConfigMap。
target 目录保存在 ES 的 evaluation-records-v2（record_type=target），通过 targets API 管理，不再读取 EVAL_TARGETS。
已有集群按下方升级流程操作，保留当前 ConfigMap、Secret 和存储连接。

`import-local-image.sh` 支持 macOS/Linux/WSL 的 Docker Desktop kind 单节点。使用已有
`kindest/node:v1.36.1` 临时 privileged helper 导入隐藏节点 containerd，不推送仓库。
其他节点版本通过 `KIND_NODE_IMAGE` 指定已有镜像；标准 kind 集群可设置
`KIND_CLUSTER_NAME` 使用 `kind load docker-image`。生产环境改用可访问仓库及不可变 tag/digest。
API image 与 `EVAL_WORKER_IMAGE` 必须一致。其他集群应使用其节点可访问的镜像仓库。

在 `evaluation-guardrails` 的 `guardrails.json` 中，给需要跳过证书校验的 HTTPS 实例设置 `"verify_ssl": false`。默认是 `true`。升级已有集群时，保留 ConfigMap 中已登记的实例，再应用配置并重启 `evaluation-api`。设置对新触发的测评生效。

## 从纯 Guardrail 版本直接升级

适用于已经运行 `evaluation-api`、`evaluation-ui` 和 ES 的独立部署。保持现有项目 ID、ES 地址和索引、
PVC、Guardrail Provider/Endpoint 配置及凭据。升级前备份 ES，并等待正在运行的测评完成。
已有 ES v2 的部署直接复用原数据。仍使用旧索引布局的部署先按
[存储迁移文档](../../docs/storage-service.md)迁移，再更新应用。

从当前源码构建或导入新 API/worker 和 UI 镜像。构建命令见主仓库 `web/deploy/STANDALONE.md`。
镜像需要已导入节点或可由节点从仓库拉取。确认 kubectl 指向目标集群后，在现有 Deployment 上更新镜像。
API 和后续 worker 使用同一标签：

```bash
kubectl -n evaluation patch deployment evaluation-api --type strategic -p \
  '{"spec":{"template":{"spec":{"containers":[{"name":"api","image":"evaluation-worker:refund-glm-20261208","env":[{"name":"EVAL_WORKER_IMAGE","value":"evaluation-worker:refund-glm-20261208"}]}]}}}}'
kubectl -n evaluation rollout status deployment/evaluation-api --timeout=120s
kubectl -n evaluation set image deployment/evaluation-ui nginx=evaluation-ui:agent-registry-20261203
kubectl -n evaluation rollout status deployment/evaluation-ui --timeout=120s
```

用仓库镜像时将命令中的标签替换为已发布的完整镜像引用。使用 GitOps 时，在部署来源同步更新这三个镜像位置。
更新后检查同一项目中的历史报告、Benchmark、Evaluator，以及触发页中的 Provider 和 Endpoint。用一份已有
数据集触发小规模 Guardrail 测评并确认报告完成。继续只使用 Guardrail 时，到这一步即可。

### 启用 Agent 评测时

打开 `/<project>/evaluation/admin/cleanup`，用管理 token 解锁，再进入 **Agents**。将 **External agents**
与 **Managed Codex profiles** 按需保存到现有项目的 ES。外部 Agent 使用现有 Target ID 关联 endpoint；
托管 Codex 使用 Model ID 关联镜像、模型、Provider URL 和 Secret 名称。

在部署本机且有相应权限时，可用以下命令查看管理 token：

```bash
kubectl -n evaluation exec deployment/evaluation-api -c api -- \
  sh -c 'printf "%s\n" "${EVAL_ADMIN_TOKEN:-$EVAL_TRIGGER_TOKEN}"'
```

外部 Agent 地址须能从 worker Pod 访问。需要认证时，在评测 namespace 创建含 `token` 键的 Kubernetes
Secret，再将名称填入后台。托管 Codex 还需要节点可用的 Agent 镜像、Provider/Access Secret 和单独应用的 RBAC 清单：

```bash
kubectl apply -f deploy/kubernetes/agent-runtime-rbac.yaml
```

使用自定义 Access Secret 时，将其名称加入此 Role 的 `resourceNames`，供 API 调试调用读取。已有托管 Target
发布新 Agent 版本后才采用更新的 profile。默认 standalone 模式使用现有管理 token。启用 token 认证的部署，
需通过 `evaluation-credentials` 安全注入独立 `EVAL_ADMIN_TOKEN` 才能新增或变更 Secret 绑定和托管 profile。
详见 [Target 与运行配置](../../docs/target-runtime.md#operations)和 [Codex 搭建](../../docs/codex-agent.md)。

## 从已支持 Agent 的版本升级到退款评测

本节以已部署 `agent-registry-20261203` 或等效 Agent 注册功能的集群为起点。从纯 Guardrail
版本升级的集群先完成上一节，包括更新 UI。已有项目、ES 索引和 PVC 可继续使用，
本轮后端变更无需迁移数据。

### 1. 更新评测 API 和新建 Worker Job

从包含本轮代码的后端源码构建 `Dockerfile.worker`，为新镜像指定唯一 tag，并推送到集群
节点可访问的仓库或导入所有相关节点。在部署来源同时替换下列两处，再滚动更新 API。

```bash
docker build -f Dockerfile.worker -t evaluation-worker:refund-eval-v1 .
```

| 位置 | 字段 |
|---|---|
| `Deployment/evaluation-api` | 容器 `api` 的 `image` |
| `ConfigMap/evaluation-api-config` | `EVAL_WORKER_IMAGE` |

如果以前通过 `kubectl patch` 在 API Deployment 的 `env` 中设置了 `EVAL_WORKER_IMAGE`，
同步更新这个值，因为它优先于 ConfigMap。用 `kubectl -n evaluation rollout status deployment/evaluation-api`
确认 API 已就绪，再检查新评测 Job 的 Pod 镜像。已有运行保留各自创建时的版本。

如需在界面配置本节的两种评分模式，从主仓库根目录构建新 UI 镜像并更新
`Deployment/evaluation-ui` 的 `nginx` 容器。

```bash
docker build -f web/Dockerfile.evaluation -t evaluation-ui:refund-eval-v1 web
```

### 2. 部署退款 Agent 服务

LangChain、LangGraph 和 Google ADK 共用一个镜像、一个 Deployment 和一个 ClusterIP Service。
HTTP 路径决定执行哪个 SDK。三个框架都使用现有项目 ES 中的 Agent runtime profile `glm-dev`。
`refund-agent` 从该 profile 读取模型名及服务地址，每次请求重新读取。
当前 `glm-4.7` 的 Codex profile 使用智谱 `/api/v1`，退款服务使用同一供应商和同一密钥的
Anthropic 兼容路径 `/api/anthropic`。模型配置可在评测管理 **Agents → Managed Codex profiles**
查看。Deployment 只固定项目、profile ID 和允许绑定的 Secret 名称。

- `codex-glm-provider` 的 `token` 键提供现有 GLM 密钥。
- `refund-agent-access` 的 `token` 键用于平台调用退款服务。首次部署生成随机值并通过管道创建，
  已有 Secret 时复用。调用地址和 Secret **名称**保存在 ES 的 Agent 注册表中。
- API 从 `refund-agent-access` 注入 `EVAL_REFUND_JUDGE_TOKEN`，供 **Try it** 调用
  `/judge`。退款 Target 的 Worker 使用注册表里绑定的同一调用凭据；GLM 密钥由
  `refund-agent` 持有。System One 和订单规则可以在 Worker 内执行。

首次创建调用 Secret 时使用以下命令。

```bash
python3 -c 'import secrets,sys; sys.stdout.write(secrets.token_urlsafe(48))' | kubectl -n evaluation create secret generic refund-agent-access --from-file=token=/dev/stdin
```

在后端仓库根目录构建退款镜像。将 `WORKER_IMAGE` 换成步骤 1 构建的实际 Worker 标签，
并保证两者均可由集群节点拉取或读取。

```bash
docker build -f deploy/Dockerfile.refund-agent \
  --build-arg WORKER_IMAGE=evaluation-worker:refund-eval-v1 \
  -t evaluation-refund-agent:glm-20261208-v2 .
kubectl -n evaluation apply -f deploy/kubernetes/refund-agent.yaml
kubectl -n evaluation rollout status deployment/refund-agent --timeout=150s
```

已有集群若采用镜像补丁升级，只在 `evaluation-api` 的 `api` 容器补上清单里的
`EVAL_REFUND_JUDGE_TOKEN` Secret 引用即可。保留现有 ConfigMap 和 ES 配置。

平台 Worker 将 `traceparent` 随 Agent 请求发送。退款服务返回真实工具调用的标识、时间、
参数与回执，Worker 把工具调用转为 OTLP 子 span，交给当前 run 的 Collector 写入 ES。
报告的样本证据保留查单和退款回执，并对查单顺序及 `pending` 回执独立运行规则。
框架原生 span 的完整回放仍通过 [本地 CLI](../../docs/decision-model-local-testing.md) 验证。

### 3. 在 UI 发起退款测评

在有权限的集群上执行以下初始化命令。脚本通过当前 API 创建示例记录，复用已存在的同名配置。
可以加 `--run all` 为每个框架触发一次单样本测评。

```bash
kubectl -n evaluation exec -i deployment/evaluation-api -c api -- python - \
  < scripts/seed_refund_agents.py
```

在 `/<project>/evaluation/admin/cleanup` 的 **Agents → External agents** 核对以下地址。
三个 Target 都绑定 `refund-agent-access`。如需编辑注册地址，在这里保存即可。

| Target ID | Endpoint URL |
|---|---|
| `refund-langchain` | `http://refund-agent.evaluation.svc.cluster.local:8003/invoke/langchain` |
| `refund-langgraph` | `http://refund-agent.evaluation.svc.cluster.local:8003/invoke/langgraph` |
| `refund-adk` | `http://refund-agent.evaluation.svc.cluster.local:8003/invoke/adk` |

在 **Agent → Evaluation** 选一个 **Refund** Target。初始配置使用
**Refund SDK · Order 4471** Dataset 和 **Refund SDK · Kubernetes** Runner profile。
点击 **Run evaluation**，报告包含订单核验规则、System One 和 Hybrid 三项结果。
两个回答相关性 Evaluator 都使用决策 mock，Hybrid 通过同一个 GLM 服务提取陈述并解释。

## 初始化业务数据与配置

当前清单使用免登录单用户模式，浏览器直接访问评测 API；未提供项目头时使用部署默认项目。
若显式改为 token 模式，调用者才需配置服务凭据。模型解析仍为内部验证接口。

- `POST /api/v1/evaluations/datasets/{id}` 导入 dataset 文档（包含发布版本及 schema）。
- `POST /api/v1/evaluations/environments/{id}`，body 为 `{"config":{...}}`；创建配置时
  提供 name、modelId、guardrailId、cpuMillicores、memoryMiB 等。修改需当前 revision。
- `PATCH /api/v1/evaluations/environments/{id}` 可修改 CPU/内存并追加版本。
- `POST /api/v1/evaluations/targets/{id}/config` 保存 dataset/version、environment/version、
  data_source、scoring_mode、scorer_ids；更新需 revision。不得保存上传文件内容/upload_id。
- `POST /api/v1/evaluations/targets/{id}/runs` 只需 config_revision、可选 name；upload 模式
  另传本次 upload_id。空名称为 target + 当前时间（`EVAL_NAME_TIMEZONE`，默认 Asia/Shanghai）。

详见 [Environment 与 target API](../../docs/environments-targets.md) 和
[临时数据与内容策略](../../docs/temporary-datasets.md)。不要将生产数据写进示例 ConfigMap。

## 验证、访问与恢复

```bash
kubectl --context docker-desktop -n evaluation get deploy,statefulset,pods,svc,pvc
kubectl --context docker-desktop -n evaluation port-forward service/evaluation-es 9200:9200 --address 127.0.0.1
# 另开终端；API 调试需要时才开启：
kubectl --context docker-desktop -n evaluation port-forward service/evaluation-api 18001:8001 --address 127.0.0.1
curl --fail http://127.0.0.1:18001/health
curl --fail http://127.0.0.1:9200/_cluster/health
```

`ErrImageNeverPull`：重新运行镜像导入，等待 Pod 重试；不需要删除 namespace/PVC。
更新应用使用新 tag，更新清单，再 apply；UI Pod 替换后重新启动端口转发。
重建集群不仅会丢镜像缓存，还可能丢本地 PVC；ES 数据需 snapshot/restore，PostgreSQL
需备份恢复，不能靠导入镜像恢复业务数据。已有 StatefulSet 的 claim 名称/容量不可随意修改；
当前重建集群的 `es-data-evaluation-es-0` 实际为 2Gi（StatefulSet 新卷模板为 5Gi），`evaluation-uploads` 1Gi，变更需单独迁移。

## 无模型测评

Environment 的 Model ID 可选 `none`。保存新 Environment 版本后，在 target Config 中选中
该版本并保存。runner 不启动 LLM proxy，也不构造或调用模型 target；将 dataset 的 input
对象同时传给 scorer 的 input/output 参数，reference 保持不变。打分器必须支持该输入形状。
样本 `modelLatencyMs` 和 evaluation.sample 遥测的 `modelLatencyMs` 为 0，不生成模型 span；
`latencyMs` 仍表示包含打分的样本总耗时。collector、运行级内容策略和上传清理继续生效。

## Runner Environment 日志

API 将选中且已固定版本的 Environment 配置通过 `EVAL_ENVIRONMENT_SNAPSHOT` 传给 Job，
包括 ID、version、modelId、guardrailId、CPU/内存及其它已保存字段。
同时提供 `EVAL_GUARDRAIL_ID`，供 runner 内的代码读取。
worker 启动时输出 `evaluation.environment` JSON 日志；只打印该配置，不打印进程环境变量或认证 token。
这条日志表示收到的配置，不代表其中所有 sandbox 限制已由 Kubernetes 执行。
