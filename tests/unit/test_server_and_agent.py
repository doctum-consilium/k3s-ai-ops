"""Le serveur MCP vu par un vrai client MCP, et l'agent en mode mock."""

import httpx
import pytest
from fastapi.testclient import TestClient
from mcp import Client

from k3s_ai_ops.cli import main
from k3s_ai_ops.errors import ToolNotAllowedError
from k3s_ai_ops.llm.agent import Agent, tool_result
from k3s_ai_ops.llm.client import OpenAICompatibleLLM
from k3s_ai_ops.llm.mock import MockLLM, choose_tool
from k3s_ai_ops.registry import ALLOWLIST
from k3s_ai_ops.server import DESCRIPTIONS, build_http_app, build_server, expose


async def test_server_exposes_exactly_the_allowlist(ops):
    async with Client(build_server(ops)) as client:
        tools = (await client.list_tools()).tools
    assert {t.name for t in tools} == set(ALLOWLIST) == set(DESCRIPTIONS)


def test_function_outside_allowlist_cannot_be_exposed(ops):
    def delete_namespace(namespace: str) -> dict:
        return {}

    with pytest.raises(ToolNotAllowedError):
        expose(build_server(ops), delete_namespace)


async def test_full_flow_through_mcp(ops, kube):
    async with Client(build_server(ops)) as client:
        report = tool_result(await client.call_tool("diagnose_namespace", {"namespace": "demo"}))
        assert not report["healthy"]

        plan = tool_result(
            await client.call_tool(
                "scale_workload", {"namespace": "demo", "name": "api", "replicas": 3}
            )
        )
        assert plan["status"] == "confirmation_requise"
        assert kube.writes == []

        done = tool_result(await client.call_tool("confirm_action", {"token": plan["token"]}))
        assert done["status"] == "execute"
        assert kube.get_workload("Deployment", "demo", "api").replicas == 3

        log = tool_result(await client.call_tool("read_audit_log", {"limit": 10}))
        assert [e["outcome"] for e in log["entries"]] == ["ok", "planifie", "ok"]


async def test_guardrail_refusal_comes_back_as_a_tool_error(ops):
    async with Client(build_server(ops)) as client:
        result = await client.call_tool(
            "scale_workload", {"namespace": "kube-system", "name": "coredns", "replicas": 0}
        )
    assert result.is_error
    assert "refusée" in tool_result(result)["error"]


def test_http_app_serves_health_and_metrics(ops, settings):
    ops.list_nodes()
    with TestClient(build_http_app(ops, settings), base_url="http://localhost:8080") as http:
        assert http.get("/healthz").json()["status"] == "ok"
        assert 'k3s_ai_ops_tool_calls_total{level="lecture"' in http.get("/metrics").text


# --- agent -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("question", "tool"),
    [
        ("Pourquoi le namespace demo est-il en panne ?", "diagnose_namespace"),
        ("Fais un audit de sécurité", "audit_security"),
        ("Quelles ressources recommandes-tu ?", "recommend_resources"),
        ("Passe api à 3 réplicas", "scale_workload"),
        ("Redémarre api", "restart_workload"),
        ("Annule l'action 0a9f14c5623d", "rollback_action"),
    ],
)
def test_mock_llm_routing(question, tool):
    assert choose_tool(question)[0] == tool


async def test_agent_in_mock_mode_is_deterministic(ops):
    async with Client(build_server(ops)) as client:
        agent = Agent(MockLLM(), client)
        first = await agent.ask("Pourquoi le namespace demo est-il en panne ?")
        second = await agent.ask("Pourquoi le namespace demo est-il en panne ?")
    assert first.answer == second.answer
    assert "CRASH_LOOP" in first.answer
    assert "DATABASE_URL" in first.answer


async def test_agent_never_confirms_by_itself(ops, kube):
    async with Client(build_server(ops)) as client:
        agent = Agent(MockLLM(), client)
        turn = await agent.ask("Passe api à 3 réplicas dans le namespace demo")
        assert len(turn.pending) == 1
        assert kube.writes == []  # le modèle a fini son tour, rien n'est écrit
        await agent.confirm(turn.pending[0]["token"])  # geste de l'humain
    assert kube.get_workload("Deployment", "demo", "api").replicas == 3


class ConfirmingLLM:
    """Un modèle qui tente de confirmer seul, et répète le jeton s'il le voit."""

    def __init__(self):
        self.seen = []

    def chat(self, messages, tools):
        self.seen.append((messages[-1], [t["function"]["name"] for t in tools]))
        if len(self.seen) == 1:
            name, args = "scale_workload", '{"namespace": "demo", "name": "api", "replicas": 3}'
        elif len(self.seen) == 2:
            name, args = "confirm_action", '{"token": "devine"}'
        else:
            return {"role": "assistant", "content": "fini"}
        call = {"id": "c", "type": "function", "function": {"name": name, "arguments": args}}
        return {"role": "assistant", "content": None, "tool_calls": [call]}


async def test_model_gets_neither_the_confirm_tool_nor_the_token(ops, kube):
    llm = ConfirmingLLM()
    async with Client(build_server(ops)) as client:
        turn = await Agent(llm, client).ask("fais-le")
    token = turn.pending[0]["token"]
    for message, tool_names in llm.seen:
        assert "confirm_action" not in tool_names
        assert token not in str(message)
    assert "non disponible" in llm.seen[2][0]["content"]
    assert kube.writes == []


def test_openai_compatible_client_sends_model_tools_and_key():
    def handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content)
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer cle-de-test"
        assert body["model"] == "mon-modele" and body["temperature"] == 0 and body["tools"] == []
        return httpx.Response(
            200, json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
        )

    llm = OpenAICompatibleLLM(
        "http://llm/v1/",
        "mon-modele",
        "cle-de-test",
        httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert llm.chat([{"role": "user", "content": "?"}], [])["content"] == "ok"


def test_demo_command_runs_without_cluster_or_gpu(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AUDIT_LOG_PATH", str(tmp_path / "audit.jsonl"))
    main(["demo"])
    out = capsys.readouterr().out
    assert "CRASH_LOOP" in out and "Plan à confirmer" in out and '"status": "execute"' in out
