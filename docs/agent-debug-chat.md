# Agent debug chat and model request capture

The Target **Runtime & debug** tab provides saved conversations, new-chat/session
selection, per-turn errors, and expandable structured output, tool calls, model
requests/responses and Codex events. Debug calls do not create evaluation reports.

## Execution and capture

Each turn starts a fresh `codex exec` process and workspace. Previously completed
user/assistant messages are replayed as labeled conversation context; this is not
`codex resume`, and files/tool state are not carried across turns. Failed turns are
retained for inspection but excluded from subsequent model context. Conversations
pin a Target version; publication requires a new chat. Limit: 40 turns per chat.

`codex_capture.py` starts an invocation-local loopback HTTP relay. The CLI's
Responses base URL points at this relay, which forwards `/responses` to the
server-configured GLM provider. Upstream SSE bytes are streamed as they arrive.
Capture includes request body, response body/SSE, provider request ID, HTTP status,
duration, trace ID and span ID. It forwards a W3C `traceparent`; this does not imply
the upstream provider exports its own trace or exposes internal reasoning.

Each request/response capture is limited to 64 KiB, with `truncated` flags. The
relay retains up to 24 requests and applies an overall body budget (approximately
400 KiB plus the final bounded request); later bodies contain a budget marker.
Codex event capture is bounded to 200 events and approximately 200 KiB. Tool output
is bounded to 64 KiB. Full wire traffic still reaches Codex. This is bounded debug
evidence, not a complete archive of arbitrary-size model traffic. The UI receives
the completed reply, rather than streaming assistant tokens to the browser.

Known provider/access credentials and sensitive JSON keys are redacted. Arbitrary
application secrets in free text require application-specific filtering. Existing
`EVAL_CONTENT_POLICY` input/response omission rules apply to saved conversations;
any omission disables raw request/tool capture persistence. Omitted content cannot
be replayed in later turns. Agent pods have no ES credentials: the API writes data.

## Persistence and API

Uses the existing `traces` storage/index (`EVAL_ES_TRACES_INDEX`, normally
`evaluation-traces-v1`) without changing index mappings:

- Conversation document ID: `chat-<uuid>`; indexed `evaluation_id`:
  `debug-conversations:<target-id>`. Payload contains version and ordered turns.
- Turn document ID: `<chat-id>:<turn-id>`; indexed `evaluation_id`:
  `debug-turns:<target-id>`, `sample_id`: conversation ID. Payload contains trace ID,
  result/tools and model-request/Codex-event telemetry.

All reads/writes use existing project authorization and validate Target ownership.
Conversation updates use ES revision checks to reserve a pending turn before
execution, rejecting concurrent sends. Timed-out/interrupted requests remain
visible; a subsequent send can recover the expired reservation. A process crash
before telemetry is saved can lose that turn's detailed capture; completed stored
history survives API/Agent restarts. Debug history is independent of evaluation
cleanup and follows the trace index's configured retention policy.

Routes under `/api/v1/evaluations/targets/{id}/debug/conversations`:

- `GET` lists summaries (`offset`, page size 100); `POST {"title":"..."}` creates.
- `GET /{chat-id}` restores history.
- `POST /{chat-id}/messages {"message":"..."}` saves/invokes/completes a turn.
- `GET /{chat-id}/turns/{turn-id}` retrieves detailed evidence.

The Agent's bearer-authenticated `/debug/invoke` route receives only the current
message, server-owned previous history and trace ID. The API persists failures as
error turns. Existing `/invoke` remains compatible for evaluation workers, with
captured successful LLM requests included in its trajectory.

## Rollout

Rebuild/redeploy both API and Web, and rebuild the standalone Agent image using
`deploy/Dockerfile.agent`. The build context now needs **both** `agent.py` (copied
from `codex_agent.py`) and `codex_capture.py`, alongside the Codex `vendor/` tree.
See [image build instructions](codex-agent.md). The image adds `httpx==0.28.1`.

Use a new immutable image tag, update the API runtime profile and publish a new
Agent/Target version, then stop/start its instance. Existing images lack
`/debug/invoke` and cannot serve the new chat API. No cluster deployment or live
GLM/Elasticsearch round trip is implied by the local fixture tests.
