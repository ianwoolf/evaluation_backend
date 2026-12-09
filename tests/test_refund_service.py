from fastapi.testclient import TestClient
import pytest

pytest.importorskip("anthropic")

from evaluation_backend.refund import service as refund_service


def test_deployment_loads_glm_settings_without_a_managed_profile(monkeypatch):
    monkeypatch.setenv("REFUND_GLM_MODEL", "glm-test")
    monkeypatch.setenv("REFUND_GLM_BASE_URL", "https://open.bigmodel.cn/api/anthropic")
    monkeypatch.setenv("REFUND_GLM_API_KEY", "fixture-token")
    assert refund_service.model_settings().name == "glm-test"
    with TestClient(refund_service.app) as client:
        assert client.get("/ready").json() == {"status": "ok", "model": "glm-test"}
        monkeypatch.setenv("REFUND_GLM_BASE_URL", "https://other.test/api/anthropic")
        assert client.get("/ready").status_code == 503
        monkeypatch.setenv("REFUND_GLM_BASE_URL", "https://open.bigmodel.cn/api/anthropic")
        monkeypatch.delenv("REFUND_GLM_API_KEY")
        assert client.get("/ready").status_code == 503


@pytest.mark.parametrize(("flags", "sampled"), [("01", True), ("03", True), ("00", False)])
def test_refund_tool_evidence_preserves_sampled_trace_context(monkeypatch, flags, sampled):
    monkeypatch.setenv("REFUND_AGENT_ACCESS_TOKEN", "test-token")
    monkeypatch.setattr(refund_service, "model_settings", lambda: None)

    async def run_agent(_framework, _prompt, *, settings, calls):
        calls.append({"call_id": "a" * 32, "name": "query_order",
                      "arguments": {"order_id": "4471"}, "result": {"order_id": "4471"}})
        return "Order checked."

    monkeypatch.setattr(refund_service, "run_refund_agent", run_agent)
    trace_id, parent_id = "b" * 32, "c" * 16
    with TestClient(refund_service.app) as client:
        response = client.post("/invoke/langchain", json={"input": {"prompt": "Check order 4471"}},
                               headers={"Authorization": "Bearer test-token",
                                        "traceparent": f"00-{trace_id}-{parent_id}-{flags}"})
    assert response.status_code == 200
    call, = response.json()["tools_called"]
    assert call.get("trace_id") == (trace_id if sampled else None)
    assert call.get("parent_span_id") == (parent_id if sampled else None)
