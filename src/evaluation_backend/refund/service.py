"""Authenticated Kubernetes service for the three refund SDK agents."""
import asyncio
import hmac
import os
from typing import Any, Literal

from anthropic import AsyncAnthropic, APIError
from fastapi import Depends, FastAPI, Header, HTTPException
from opentelemetry.trace import get_current_span
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from evaluation_backend.agent_target import text_input
from evaluation_backend.refund.agents import RefundModel, run_refund_agent
from evaluation_backend.refund.local import refund_order_check

app = FastAPI(title="Refund Agent")
Framework = Literal["langchain", "langgraph", "adk"]
TOOL_NAMES = ("query_order", "request_refund")


class Invocation(BaseModel):
    input: dict[str, Any]


class JudgeRequest(BaseModel):
    system: str = Field(max_length=12000)
    prompt: str = Field(max_length=64000)


def authorize(authorization: str = Header(default="")):
    token = os.environ["REFUND_AGENT_ACCESS_TOKEN"]
    if not token or not hmac.compare_digest(authorization.encode(), ("Bearer " + token).encode()):
        raise HTTPException(401, "Unauthorized")


def model_settings():
    model = os.getenv("REFUND_GLM_MODEL", "").strip()
    token = os.getenv("REFUND_GLM_API_KEY", "")
    if not model or not token:
        raise HTTPException(503, "Refund GLM model or API key is not configured")
    base_url = os.getenv("REFUND_GLM_BASE_URL", "").rstrip("/")
    if base_url != "https://open.bigmodel.cn/api/anthropic":
        raise HTTPException(503, "Refund GLM endpoint must use the Zhipu Anthropic API")
    return RefundModel(model, base_url, token)


def components(framework):
    return [{"kind": "agent", "id": "refund-" + framework, "version": "1"}] + [
        {"kind": "tool", "id": name, "version": "1"} for name in TOOL_NAMES
    ]


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/ready")
def ready(settings=Depends(model_settings)):
    return {"status": "ok", "model": settings.name}


@app.post("/invoke/{framework}", dependencies=[Depends(authorize)])
async def invoke(framework: Framework, body: Invocation, traceparent: str = Header(default="")):
    settings = await run_in_threadpool(model_settings)
    calls = []
    try:
        async with asyncio.timeout(100):
            answer = await run_refund_agent(framework, text_input(body.input), settings=settings, calls=calls)
    except TimeoutError:
        raise HTTPException(504, "Refund Agent timed out") from None
    except APIError:
        raise HTTPException(502, "Refund Agent model request failed") from None
    manifest = components(framework)
    tools = []
    remote = get_current_span(TraceContextTextMapPropagator().extract({"traceparent": traceparent})).get_span_context()
    for call in calls:
        tool = next(ref for ref in manifest if ref["kind"] == "tool" and ref["id"] == call["name"])
        event = {**call, "tool": tool, "status": "completed"}
        if remote.is_valid and remote.trace_flags.sampled:
            event.update(trace_id=f"{remote.trace_id:032x}", parent_span_id=f"{remote.span_id:016x}",
                         span_id=call["call_id"][:16])
        tools.append(event)
    order_check = refund_order_check([{**item, "status": "ok"} for item in calls])
    return {"schema_version": "agent-evidence/v1", "actual_output": answer,
            "components": manifest, "tools_called": tools, "final_state": {"order_check": order_check}}


@app.post("/judge", dependencies=[Depends(authorize)])
async def judge(body: JudgeRequest):
    settings = await run_in_threadpool(model_settings)
    try:
        async with AsyncAnthropic(base_url=settings.base_url, auth_token=settings.token,
                                 timeout=45, max_retries=0) as client:
            response = await client.messages.create(model=settings.name, max_tokens=2048, system=body.system,
                messages=[{"role": "user", "content": body.prompt}])
    except APIError:
        raise HTTPException(502, "Refund judge model request failed") from None
    return {"text": "".join(part.text for part in response.content if part.type == "text")}
