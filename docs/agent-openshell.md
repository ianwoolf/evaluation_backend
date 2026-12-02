# Agent evaluation on OpenShell

An evaluation has a target snapshot, a dataset version, and pinned scorers. The target can point to HTTP Agent / Workflow, Hermes Chat Completions, or A2A v0.3 JSON-RPC. Register endpoint URLs by Target ID in **Evaluation management → Agents → External agents** for the current project. The worker receives a server-owned endpoint. URLs may not embed credentials. The standalone worker also accepts `EVAL_TARGET_TOKEN` for authenticated testing.

## Evidence contract

For HTTP Agent targets, `POST` sends `{"input": {...}}`. An HTTP response or an A2A data artifact can supply the envelope below.

```json
{
  "schema_version": "agent-evidence/v1",
  "actual_output": {"status": "pending"},
  "components": [
    {"kind": "agent", "id": "orders-agent", "version": "1.2.0"},
    {"kind": "mcp", "id": "orders", "version": "2.1.0"},
    {"kind": "tool", "id": "orders.refund-status", "version": "1.1.0"}
  ],
  "tools_called": [
    {
      "call_id": "call-1",
      "tool": {"kind": "tool", "id": "orders.refund-status", "version": "1.1.0"},
      "mcp": {"kind": "mcp", "id": "orders", "version": "2.1.0"},
      "status": "completed",
      "result": {"refund_status": "pending"}
    }
  ],
  "final_state": {"refund_status": "pending"}
}
```

Use stable IDs across releases. Change the version when executable behavior, schema, prompt or configuration changes. A release identifier, commit or digest is suitable. The component kinds include agent, workflow, prompt, skill, MCP server and tool. Use a server-qualified ID for MCP tools and include the server's own reference. Each tool invocation has a unique `call_id` within the sample. Optional trajectory events can reference a declared component. Never substitute the A2A task ID for the Agent version.

AgentEval records configured and observed identities separately by provenance in sample evidence and in `agent.component` OTLP spans. A conflicting observed version fails the sample. The scorer can select `components` or versioned `tools_called` as evidence. With response omission enabled, the report retains validated identity data independently of tool payloads.

The Hermes adapter uses the stateless non-streaming Chat Completions endpoint. Its final response supports outcome scoring. Tool and Skill checks require an instrumented adapter that exports those events. An A2A result can carry a data artifact with the evidence envelope. Plain text results support outcome scoring, and `tasks/get` tracks submitted or working tasks through the bounded deadline.

## Enabling the OpenShell runner

Install the Gateway with the supported Kubernetes driver and register a TLS client. A runner image includes the Linux OpenShell CLI matching the gateway release. Build it with `deploy/Dockerfile.openshell-runner` using a build context that contains the verified Linux CLI under the name `openshell`. Use a worker image reachable by the Gateway. The control Job uses this CLI to create and execute the sandbox. The workload inside it starts the existing supervisor, which launches the run-scoped collector on loopback and persists results and OTLP spans to Elasticsearch.

Create `evaluation-openshell-policy` with its `policy.yaml` key from `examples/openshell-kubernetes-policy.yaml`, updated to match the deployment's service hostnames. Create `evaluation-openshell-client` with the gateway registration `metadata.json` and mTLS files `ca.crt`, `tls.crt` and `tls.key`. The registration endpoint must work from the runner Pod and match a certificate SAN. Mount these values via the Secret and keep credentials out of source control.

Set API variables `EVAL_RUNNER_RUNTIME=openshell`, `EVAL_OPENSHELL_K8S_GATEWAY` and `EVAL_OPENSHELL_RUNNER_IMAGE`. Before opting in live workloads, exercise sandbox image startup, service reachability, authenticated sample writes, OTLP export, and cleanup. Private Git-based Guardrail scorers need an approved credential mechanism and matching policy inside the sandbox. Roll back by setting `EVAL_RUNNER_RUNTIME=direct`; the run snapshot shows the selected runtime.

The local trial used OpenShell 0.1.10 from `oci://quay.io/ai-openshell/charts/openshell` and Agent Sandbox v1.0.12. The Gateway accepted the evaluation canary. The OrbStack node with `docker://29.8.2` rejected the workload Pod with `SupplementalGroupsPolicyNotSupported`. Set the runner back to direct for this node. To continue the sandbox rollout, use a node that advertises `status.features.supplementalGroupsPolicy: true` and verify the complete canary before switching regular runs. The Gateway is installed separately.

## Local fixture

Deploy `deploy/kubernetes/agent-demo.yaml` with the current worker image, then run
`scripts/seed_agent_demo.py` against the API. In **Agents → External agents**, save
the following addresses and leave the Access Secret name blank.

| Target ID | Endpoint URL |
| --- | --- |
| `demo-agent-http` | `http://evaluation-agent-demo.evaluation.svc.cluster.local:8003/invoke` |
| `demo-agent-hermes` | `http://evaluation-agent-demo.evaluation.svc.cluster.local:8003/v1/chat/completions` |
| `demo-agent-a2a` | `http://evaluation-agent-demo.evaluation.svc.cluster.local:8003/a2a` |
The three targets each run two synthetic cases with a mock Decision Scorer. The fixtures have no business side effects. HTTP and A2A return versioned tools, MCP and Skill declarations. Hermes fixture demonstrates final output scoring.

- [OpenShell Kubernetes setup](https://docs.nvidia.com/openshell/latest/kubernetes/setup)
- [Hermes API reference](https://hermes-agent.nousresearch.com/docs/user-guide/features/api-server)
- [A2A v0.3 specification](https://a2a-protocol.org/v0.3.0/specification/)
