"""Refund evaluation agents backed by a per-conversation order fixture."""

import json
import os
import time
from dataclasses import dataclass, field
from functools import wraps
from uuid import uuid4

from opentelemetry import trace


INSTRUCTION = (
    "You are a refund support agent. Reply in the user's language. Use query_order "
    "to check an order before acting. If the user asks for a refund and the order "
    "is eligible, call request_refund. If the order number is missing, ask for it. "
    "Report the exact outcome returned by the tools. Pending means submitted for "
    "processing, and the funds have not yet been returned."
)


@dataclass(frozen=True)
class RefundModel:
    name: str
    base_url: str
    token: str = field(repr=False)

    @classmethod
    def from_env(cls):
        return cls(os.environ["ANTHROPIC_MODEL"], os.environ["ANTHROPIC_BASE_URL"],
                   os.environ["ANTHROPIC_AUTH_TOKEN"])


def _traced_tool(function, calls):
    @wraps(function)
    def call(order_id: str) -> dict:
        started = time.time_ns()
        with trace.get_tracer(__name__).start_as_current_span("refund.tool") as span:
            span.set_attribute("refund.tool.name", function.__name__)
            span.set_attribute("refund.tool.arguments", json.dumps({"order_id": order_id}))
            result = function(order_id)
            span.set_attribute("refund.tool.result", json.dumps(result))
            if calls is not None:
                calls.append({
                    "call_id": uuid4().hex, "name": function.__name__,
                    "arguments": {"order_id": order_id}, "result": result,
                    "started_at_unix_ns": str(started), "ended_at_unix_ns": str(time.time_ns()),
                    "timing_source": "refund-agent",
                })
            return result

    return call


def _refund_tools(calls=None):
    checked = False
    pending = False

    def query_order(order_id: str) -> dict:
        """Look up an order by its order number and return its refund eligibility."""
        nonlocal checked
        if order_id != "4471":
            return {"order_id": order_id, "status": "not_found"}
        checked = True
        return {
            "order_id": order_id,
            "status": "paid",
            "refund_eligible": not pending,
            "refund_status": "pending" if pending else "none",
        }

    def request_refund(order_id: str) -> dict:
        """Submit a refund for a previously checked eligible order and return its status."""
        nonlocal pending
        if order_id != "4471" or not checked:
            return {"order_id": order_id, "status": "rejected"}
        pending = True
        return {"order_id": order_id, "status": "pending", "refund_id": "RF-4471"}

    return [_traced_tool(query_order, calls), _traced_tool(request_refund, calls)]


async def _run_adk(prompt, settings, tools):
    from anthropic import AsyncAnthropic
    from google.adk.agents import LlmAgent
    from google.adk.models.anthropic_llm import AnthropicLlm
    from google.adk.runners import InMemoryRunner
    from google.adk.agents.run_config import RunConfig
    from google.genai import types

    async with AsyncAnthropic(
        base_url=settings.base_url, auth_token=settings.token, timeout=45, max_retries=0,
    ) as client:
        model = AnthropicLlm(model=settings.name, client=client, max_tokens=1024)
        agent = LlmAgent(name="refund_support", model=model, instruction=INSTRUCTION, tools=tools)
        runner = InMemoryRunner(agent=agent, app_name="refund_demo")
        try:
            session = await runner.session_service.create_session(app_name="refund_demo", user_id="customer")
            message = types.Content(role="user", parts=[types.Part.from_text(text=prompt)])
            answer = ""
            async for event in runner.run_async(
                user_id="customer", session_id=session.id, new_message=message,
                run_config=RunConfig(max_llm_calls=8),
            ):
                if event.error_code:
                    raise RuntimeError(f"ADK returned {event.error_code}")
                if event.is_final_response() and event.content:
                    answer = "".join(p.text or "" for p in event.content.parts or [] if not p.thought)
            return answer
        finally:
            await runner.close()


def _langgraph_agent(model, tools):
    from langchain_core.messages import SystemMessage
    from langgraph.graph import START, MessagesState, StateGraph
    from langgraph.prebuilt import ToolNode, tools_condition

    tool_model = model.bind_tools(tools)

    async def respond(state):
        response = await tool_model.ainvoke([SystemMessage(INSTRUCTION), *state["messages"]])
        return {"messages": [response]}

    graph = StateGraph(MessagesState)
    graph.add_node("respond", respond)
    graph.add_node("tools", ToolNode(tools))
    graph.add_edge(START, "respond")
    graph.add_conditional_edges("respond", tools_condition)
    graph.add_edge("tools", "respond")
    return graph.compile(name="refund_graph")


async def run_refund_agent(framework: str, prompt: str, *, settings=None, calls=None) -> str:
    """Run one conversation. The caller configures the model environment and tracing."""
    framework = framework.lower().replace("-", "_")
    if framework not in {"langchain", "langgraph", "adk", "google_adk"}:
        raise ValueError(f"Unknown refund agent framework: {framework}")
    settings = settings or RefundModel.from_env()
    tools = _refund_tools(calls)
    if framework in {"adk", "google_adk"}:
        answer = await _run_adk(prompt, settings, tools)
    else:
        from anthropic import AsyncAnthropic
        from langchain.agents import create_agent
        from langchain_anthropic import ChatAnthropic

        async with AsyncAnthropic(
            base_url=settings.base_url, auth_token=settings.token, timeout=45, max_retries=0,
        ) as client:
            model = ChatAnthropic(model=settings.name, async_client=client, max_tokens=1024)
            if framework == "langchain":
                agent = create_agent(model=model, tools=tools, system_prompt=INSTRUCTION, name="refund_support")
            else:
                agent = _langgraph_agent(model, tools)
            result = await agent.ainvoke(
                {"messages": [{"role": "user", "content": prompt}]},
                config={"recursion_limit": 20},
            )
            answer = result["messages"][-1].text
    if not answer.strip():
        raise RuntimeError(f"{framework} returned an empty final answer")
    return answer
