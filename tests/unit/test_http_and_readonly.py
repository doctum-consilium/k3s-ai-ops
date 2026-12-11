"""Mode lecture seule, authentification HTTP, sondes, journaux."""

import io
import json
import logging

import pytest
from fastapi.testclient import TestClient
from mcp import Client

from k3s_ai_ops import logs, server
from k3s_ai_ops.config import Settings
from k3s_ai_ops.llm.agent import tool_result
from k3s_ai_ops.ops import Ops
from k3s_ai_ops.registry import ALLOWLIST, Level
from k3s_ai_ops.server import build_http_app, build_server

READ_TOOLS = {name for name, level in ALLOWLIST.items() if level is Level.READ}
TOKEN = "jeton-de-test-factice"  # noqa: S105
MCP_HEADERS = {"accept": "application/json, text/event-stream"}


def make(kube, **overrides) -> Ops:
    defaults = {"kube_mode": "fake", "cache_ttl_seconds": 0, "rate_limit_per_minute": 0}
    return Ops(Settings(**(defaults | overrides)), kube, audit_stream=io.StringIO())


def http(ops: Ops) -> TestClient:
    return TestClient(build_http_app(ops, ops.settings), base_url="http://localhost:8080")


def call_tool(client: TestClient, name: str, headers: dict | None = None, **arguments):
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }
    return client.post("/mcp", json=body, headers=MCP_HEADERS | (headers or {}))


# --- lecture seule franche ----------------------------------------------------------------


async def test_read_only_server_exposes_no_write_tool(kube):
    ops = make(kube)  # WRITE_NAMESPACES vide
    assert ops.settings.read_only
    mcp = build_server(ops)
    async with Client(mcp) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        refused = await client.call_tool("scale_workload", {"namespace": "demo", "name": "api"})
    assert names == READ_TOOLS
    assert "confirm_action" not in names and "rollback_action" not in names
    assert refused.is_error and kube.writes == []
    assert "LECTURE SEULE" in mcp.instructions


async def test_write_tools_are_exposed_once_a_namespace_is_opened(kube):
    mcp = build_server(make(kube, write_namespaces="demo"))
    async with Client(mcp) as client:
        names = {t.name for t in (await client.list_tools()).tools}
    assert names == set(ALLOWLIST)
    assert "LECTURE SEULE" not in mcp.instructions


async def test_expose_write_tools_always_shows_them_but_they_stay_refused(kube):
    async with Client(build_server(make(kube, expose_write_tools="always"))) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        result = await client.call_tool(
            "scale_workload", {"namespace": "demo", "name": "api", "replicas": 3}
        )
    assert names == set(ALLOWLIST)
    assert "namespace_refuse" in tool_result(result)["error"] and kube.writes == []


def test_only_system_namespaces_asked_is_still_read_only():
    assert Settings(write_namespaces="kube-system").read_only
    assert Settings().expose_write_tools == "auto"


def test_version_lists_the_exposed_tools(kube):
    with http(make(kube)) as client:
        body = client.get("/version").json()
    assert body["read_only"] is True and set(body["tools"]) == READ_TOOLS
    assert body["name"] == "k3s-ai-ops" and body["version"][0].isdigit()


# --- authentification ---------------------------------------------------------------------


def test_without_a_configured_token_the_server_is_open(kube):
    with http(make(kube)) as client:
        assert client.get("/version").status_code == 200
        assert call_tool(client, "list_nodes").status_code == 200


@pytest.mark.parametrize(
    "authorization",
    [None, "", "Bearer", "Bearer faux-jeton", f"Basic {TOKEN}", TOKEN, f"Bearer {TOKEN}x"],
)
def test_token_required_everywhere_but_the_probes(kube, authorization):
    headers = {} if authorization is None else {"authorization": authorization}
    with http(make(kube, mcp_auth_token=TOKEN)) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/readyz").status_code == 200
        for path in ("/version", "/metrics", "/mcp"):
            assert client.get(path, headers=headers).status_code == 401, path
        refused = call_tool(client, "list_nodes", headers)
    assert refused.status_code == 401
    assert refused.headers["www-authenticate"] == "Bearer"
    assert TOKEN not in refused.text


def test_right_token_is_accepted(kube):
    ops = make(kube, mcp_auth_token=TOKEN)
    with http(ops) as client:
        headers = {"authorization": f"Bearer {TOKEN}"}
        assert client.get("/version", headers=headers).status_code == 200
        done = call_tool(client, "list_nodes", headers)
    assert done.status_code == 200 and "error" not in done.json()
    assert ops.audit.read()[-1]["tool"] == "list_nodes"


def test_token_is_compared_in_constant_time(kube, monkeypatch):
    seen = []

    def spy(a, b):
        seen.append((a, b))
        return a == b

    monkeypatch.setattr(server.hmac, "compare_digest", spy)
    with http(make(kube, mcp_auth_token=TOKEN)) as client:
        client.get("/version", headers={"authorization": "Bearer essai"})
    assert seen == [(b"essai", TOKEN.encode())]


def test_refused_requests_are_counted(kube):
    with http(make(kube, mcp_auth_token=TOKEN)) as client:
        client.get("/version")
        metrics = client.get("/metrics", headers={"authorization": f"Bearer {TOKEN}"}).text
    assert 'k3s_ai_ops_refusals_total{reason="authentification"}' in metrics


# --- acteur de l'audit --------------------------------------------------------------------


def test_actor_comes_from_the_trusted_header(kube):
    ops = make(kube, trusted_user_header="X-Forwarded-User")
    with http(ops) as client:
        call_tool(client, "list_nodes", {"x-forwarded-user": "alice@exemple.test"})
        call_tool(client, "list_nodes")
    assert [e["actor"] for e in ops.audit.read()] == ["alice@exemple.test", "inconnu"]


def test_header_is_ignored_unless_declared_trusted(kube):
    ops = make(kube)
    with http(ops) as client:
        call_tool(client, "list_nodes", {"x-forwarded-user": "alice@exemple.test"})
    assert ops.audit.read()[-1]["actor"] == "client-mcp"


def test_rate_limit_follows_the_trusted_user(kube):
    ops = make(kube, trusted_user_header="X-Forwarded-User", rate_limit_per_minute=3)
    with http(ops) as client:
        for user in ("alice", "bob"):
            first = call_tool(client, "list_nodes", {"x-forwarded-user": user}).json()
            second = call_tool(client, "list_nodes", {"x-forwarded-user": user}).json()
            assert not first["result"].get("isError")
            assert second["result"]["isError"] and "debit_depasse" in str(second)


# --- sondes, métriques, journaux ----------------------------------------------------------


def test_liveness_does_not_touch_the_cluster_and_readiness_does(kube):
    kube.ping = lambda: False
    with http(make(kube)) as client:
        assert client.get("/healthz").json() == {
            "status": "ok",
            "dry_run": False,
            "kube_mode": "fake",
            "read_only": True,
        }
        ready = client.get("/readyz")
    assert ready.status_code == 503
    assert ready.json() == {"status": "api_kubernetes_injoignable"}


def test_readiness_is_ok_when_the_api_answers_and_is_cached(kube):
    pings = []
    kube.ping = lambda: pings.append(1) or True
    with http(make(kube)) as client:
        for _ in range(5):
            assert client.get("/readyz").json() == {"status": "ok"}
    assert len(pings) == 1


def test_metrics_cover_duration_refusals_and_truncations(kube):
    ops = make(kube, max_items=1)
    with http(ops) as client:
        call_tool(client, "list_pods", namespace="demo")
        call_tool(client, "get_logs", namespace="demo", pod="x")
        metrics = client.get("/metrics").text
    assert 'k3s_ai_ops_tool_duration_seconds_count{tool="list_pods"}' in metrics
    assert 'k3s_ai_ops_refusals_total{reason="logs_refuses"}' in metrics
    assert 'k3s_ai_ops_truncations_total{tool="list_pods"}' in metrics
    assert 'k3s_ai_ops_kube_requests_total{operation="list_pods",outcome="api"}' in metrics


def test_logs_are_one_json_object_per_line():
    record = logging.LogRecord("k3s_ai_ops", logging.WARNING, __file__, 1, "refus %s", ("x",), None)
    record.path = "/mcp"
    entry = json.loads(logs.JsonFormatter().format(record))
    assert entry["severity"] == "WARNING" and entry["message"] == "refus x"
    assert entry["path"] == "/mcp" and entry["logger"] == "k3s_ai_ops" and entry["ts"]


def test_audit_goes_to_the_given_stream_and_needs_no_file(kube, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    stream = io.StringIO()
    ops = Ops(Settings(kube_mode="fake"), kube, audit_stream=stream)
    assert ops.settings.audit_log_path is None
    ops.list_nodes()
    line = json.loads(stream.getvalue())
    assert (line["tool"], line["outcome"]) == ("list_nodes", "ok")
    assert ops.audit.read() == [line]
    assert list(tmp_path.iterdir()) == []  # aucun fichier écrit


def test_optional_audit_file_survives_a_restart(kube, tmp_path):
    settings = Settings(kube_mode="fake", audit_log_path=tmp_path / "audit.jsonl")
    Ops(settings, kube, audit_stream=io.StringIO()).list_nodes()
    again = Ops(settings, kube, audit_stream=io.StringIO())
    assert [e["tool"] for e in again.audit.read()] == ["list_nodes"]


def test_empty_audit_path_means_no_file(monkeypatch):
    monkeypatch.setenv("AUDIT_LOG_PATH", "")
    assert Settings().audit_log_path is None
