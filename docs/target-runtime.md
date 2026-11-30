# Target versions and standalone Agent runtime

For saved debug conversations and model request capture, see
[Agent debug chat](agent-debug-chat.md). This requires rebuilding the Agent image
with the new relay module and redeploying API/Web.

## Current local installation

Open `http://127.0.0.1:18083/individual/evaluation/targets` and select
**Codex + GLM · live refund Agent**. The independently running instance is left
available for inspection and debug. The Mac host adapter is no longer required.

| Identity | Current value | Meaning |
|---|---|---|
| Target ID | `codex-glm-refund-live` | Registered executable/configuration lineage |
| Target version | `4` | Published immutable snapshot of Agent config and server runtime profile |
| Agent | `codex-refund-agent@2.0.1` | Agent configuration version within this Target lineage |
| Prompt | `codex-refund-prompt@1.1.0` | Instruction identity and text version |
| Model reference | `glm-dev` | Server-managed GLM provider credentials |
| Model | `glm-4.7` | Model pinned in the published runtime profile |
| Codex CLI/tool | `0.153.2` | Observed executable/tool version |
| Agent image | `evaluation-codex-agent:target-v3` | Dedicated ARM64 image for the OrbStack node |

Historically Agent component IDs were labels and executable configuration lived in
host code/deployment environment. Legacy entries are explicitly External. Their
historic reports retain snapshots; unavailable earlier runtime configs are not
reconstructed or invented. The version history begins with the retained legacy
snapshot when the Target is first managed/published.

## UI responsibilities

- **Target / Configuration**: identity, Agent version, model, prompt, timeout,
  workspace files and optional JSON output schema. Publish a new Target version.
- **Target / Runtime & debug**: start, stop, current instance/version, direct input,
  structured output/tool evidence and bounded logs. These calls create no reports.
- **Target / Versions**: read immutable published configurations and hashes.
- **Evaluation**: choose an existing Target, configure dataset/evaluator/runner
  settings, trigger runs and inspect history. Dataset/scorer edits preserve Target
  identity and version.

Agent config changes require a new Agent version; prompt changes also require a
new prompt version. The server resolves and snapshots the runtime profile at
publication, including image, provider URL/model and Secret references (never
secret values). An instance remains on its pinned version until stopped/restarted.
Stale instances are rejected for debug/evaluation. Concurrent configuration saves
use revision checks. Registry identity validation is scoped to a Target lineage.

## Runtime boundary

The launcher creates one Deployment and ClusterIP Service for each project/Target.
The container runs `python -m uvicorn agent:app`, with a dedicated scratch volume,
non-root UID, read-only root filesystem, no service-account token, and no elevated
capabilities. Codex uses its read-only tool sandbox and a fresh per-call workspace.
Every process invocation is bounded by a timeout. The long-running Agent server
accepts one call at a time; use evaluation concurrency 1.

The Agent image contains Python/FastAPI, Codex and basic debug tools. It does not
contain `evaluation_backend`, DeepEval, datasets, scorers, the OTLP collector or
the evaluation runner. Evaluation workers invoke its HTTP endpoint separately.
Workspace files are Agent configuration/fixture data, not evaluation datasets;
hidden references and scoring requirements are never sent to the Agent.

Only managed Codex has lifecycle/debug support in this release. External HTTP,
Hermes and A2A targets keep their existing registered endpoints and cannot be
started/stopped by this launcher. Kubernetes is the actual runtime; OpenShell
remains blocked by the existing OrbStack supplemental-group feature limitation.

## Operations

`EVAL_AGENT_RUNTIME_PROFILES` on the API maps `model_id` to image, model, base_url,
provider Secret (`token` key), access Secret (`token` key), and CLI version. Images
must be immutable releases; the local tags above are dedicated build versions.
Apply `deploy/kubernetes/agent-runtime-rbac.yaml`. Its Secret read permission is
restricted to the Agent access Secret; the Pod receives provider credentials via
`secretKeyRef`. Existing API project authorization applies to management calls.
The UI's workspace-mode toggle is not a security role system.

Build `deploy/Dockerfile.agent` with a context containing the verified official
Codex Linux vendor tree at `vendor/` and `src/evaluation_backend/codex_agent.py`
copied to `agent.py`. Use the node architecture. Update the API runtime profile,
publish a new Agent/Target version, then stop/start from Target. The script
`scripts/publish_managed_codex.py` migrates the existing GLM fixture while preserving
its evaluation settings. Secrets are provisioned separately and never committed.

Routes under `/api/v1/evaluations`:

- `GET agent-runtime-profiles`
- `GET/POST targets/{id}`, `GET targets/{id}/versions`
- `GET/POST/DELETE targets/{id}/instance`
- `GET targets/{id}/instance/logs`
- `POST targets/{id}/instance/invoke` with `{"message":"..."}`

The API owns deterministic project-scoped resource names, checks ownership before
mutation, and rejects browser-supplied images/credentials through its managed
profile resolution. Starting a different version requires stopping the old instance.
Stopping deletes its Deployment/Service; scratch data is discarded with the Pod.
Published configurations and evaluation reports remain intact.

## Verification on 2026-11-29

- Version publication/history, stale-version rejection (HTTP 409), stop, clean start,
  first invocation, real GLM response and actual shell tool execution verified.
- Agent container checks confirmed `evaluation_backend` and `deepeval` absent and
  no `DATASET*` environment variables.
- Evaluation `eval-7c7c95b48d26d60e21fcf157` used Target v4, completed three cases,
  with 3/3 passing completion and tool-use, all scores marked real.
- Focused backend tests: 42 plus 8 configuration tests passed. The workbook-specific
  test was not run because local Python lacks openpyxl. Frontend: 11 focused tests
  and production build passed. Full-project TypeScript has unrelated diagnostics;
  the touched Target UI files have none.
- UI browser automation was unavailable (connection timeout); API and frontend
  interaction tests were used for verification.
