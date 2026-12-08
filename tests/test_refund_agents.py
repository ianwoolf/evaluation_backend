import asyncio
import json

import pytest

from evaluation_backend.refund_agents import _refund_tools, run_refund_agent


def test_order_fixture_isolated_per_conversation():
    query, refund = _refund_tools()
    assert refund("4471")["status"] == "rejected"
    assert query("unknown")["status"] == "not_found"
    assert query("4471")["refund_eligible"]
    assert refund("4471") == refund("4471")
    assert query("4471")["refund_status"] == "pending"
    fresh_query, _ = _refund_tools()
    assert fresh_query("4471")["refund_status"] == "none"


@pytest.mark.parametrize("framework", ["langchain", "langgraph", "google-adk"])
def test_agent_executes_two_tools_and_reports_pending(monkeypatch, framework):
    httpx = pytest.importorskip("httpx2")
    pytest.importorskip("google.adk" if framework == "google-adk" else "langchain_anthropic")
    monkeypatch.setenv("ANTHROPIC_MODEL", "claude-sonnet-4-20250514")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://refund.invalid")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "test-token")
    monkeypatch.setenv("LANGSMITH_TRACING", "false")
    tool_names = ["query_order", "request_refund"]
    requests = []

    async def send(client, request, **kwargs):
        assert request.url.host == "refund.invalid"
        assert request.headers["authorization"] == "Bearer test-token"
        payload = json.loads(request.content)
        requests.append(payload)
        step = len(requests) - 1
        if step:
            assert payload["messages"][-1]["content"][0]["type"] == "tool_result"
        if step < 2:
            block = {"type": "tool_use", "id": f"tool_{step}", "name": tool_names[step],
                     "input": {"order_id": "4471"}}
        else:
            block = {"type": "text", "text": "Your refund is pending."}
        return httpx.Response(200, request=request, json={
            "id": f"msg_{step}", "type": "message", "role": "assistant",
            "model": payload["model"], "content": [block],
            "stop_reason": "tool_use" if step < 2 else "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 10},
        })

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    answer = asyncio.run(run_refund_agent(framework, "Please refund order 4471."))
    assert answer == "Your refund is pending."
    assert len(requests) == 3
    assert "RF-4471" in json.dumps(requests[-1]["messages"][-1])
