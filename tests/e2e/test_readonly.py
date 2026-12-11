"""Test de bout en bout du mode lecture seule, sur l'overlay de production posé sur k3d.

Prérequis : `./scripts/demo-k3d.sh up`, `./scripts/demo-k3d.sh readonly`, puis un
port-forward du service.
    MCP_URL=http://localhost:8080/mcp pytest tests/e2e -m e2e_readonly

Le jeton vient de .kube/demo-token, écrit par le script (ou de MCP_AUTH_TOKEN).
"""

import json
import os

import httpx
import pytest
from mcp import Client

from k3s_ai_ops.cli import remote
from k3s_ai_ops.llm.agent import tool_result
from k3s_ai_ops.registry import ALLOWLIST, Level

from .conftest import BASE_URL, MCP_URL, ROOT, call, can_i, jsonpath, kubectl

pytestmark = pytest.mark.e2e_readonly

READ_TOOLS = {name for name, level in ALLOWLIST.items() if level is Level.READ}
MEMORY_LIMIT = 192 * 2**20


@pytest.fixture(scope="session")
def token() -> str:
    given = os.environ.get("MCP_AUTH_TOKEN")
    return given or (ROOT / ".kube" / "demo-token").read_text().strip()


@pytest.fixture
def bearer(token) -> dict[str, str]:
    return {"authorization": f"Bearer {token}"}


def server_pod(path: str) -> str:
    selector = "app.kubernetes.io/name=k3s-ai-ops"
    return kubectl("-n", "k3s-ai-ops", "get", "pods", "-l", selector, "-o", f"jsonpath={path}")


def in_server(*command: str) -> str:
    return kubectl("-n", "k3s-ai-ops", "exec", "deployment/k3s-ai-ops", "--", *command)


# --- le cluster lui-même refuse d'écrire et de livrer logs ou Secrets ----------------------


def test_service_account_can_only_read():
    assert can_i("list", "pods") == "yes"
    assert can_i("list", "deployments.apps") == "yes"
    for verb, resource in (
        ("patch", "deployments.apps"),
        ("create", "networkpolicies.networking.k8s.io"),
        ("patch", "networkpolicies.networking.k8s.io"),
        ("delete", "pods"),
        ("create", "pods/exec"),
        ("update", "configmaps"),
    ):
        assert can_i(verb, resource, "demo") == "no", (verb, resource)
        assert can_i(verb, resource) == "no", (verb, resource)


def test_service_account_reads_neither_secrets_nor_logs():
    for namespace in ("demo", "default", "kube-system", "k3s-ai-ops"):
        assert can_i("get", "secrets", namespace) == "no"
        assert can_i("list", "secrets", namespace) == "no"
        assert can_i("get", "pods/log", namespace) == "no"


# --- authentification ---------------------------------------------------------------------


def test_probes_are_open_and_everything_else_needs_the_token(bearer):
    assert httpx.get(f"{BASE_URL}/healthz").json()["read_only"] is True
    assert httpx.get(f"{BASE_URL}/readyz").json() == {"status": "ok"}
    for path in ("/version", "/metrics", "/mcp"):
        assert httpx.get(f"{BASE_URL}{path}").status_code == 401
        wrong = {"authorization": "Bearer faux-jeton"}
        assert httpx.get(f"{BASE_URL}{path}", headers=wrong).status_code == 401
    assert httpx.get(f"{BASE_URL}/version", headers=bearer).json()["read_only"] is True


async def test_mcp_without_token_is_refused():
    with pytest.raises(BaseException):  # noqa: B017, PT011 — le client échoue dès la connexion
        async with Client(MCP_URL) as client:
            await client.list_tools()


# --- outils -------------------------------------------------------------------------------


async def test_only_read_tools_are_exposed(token):
    async with Client(remote(MCP_URL, token)) as client:
        tools = (await client.list_tools()).tools
        refused = await client.call_tool(
            "scale_workload", {"namespace": "demo", "name": "api", "replicas": 0}
        )
    assert {t.name for t in tools} == READ_TOOLS
    assert refused.is_error
    assert jsonpath("deployment", "api", "{.spec.replicas}") == "2"


async def test_diagnosis_works_without_reading_any_log(token):
    async with Client(remote(MCP_URL, token)) as client:
        report = await call(client, "diagnose_namespace", namespace="demo")
    found = {f["code"] for f in report["findings"]}
    assert {"CRASH_LOOP", "OOM_KILLED", "PENDING_UNSCHEDULABLE"} <= found
    assert report["logs"] == {} and "LOG_NAMESPACES" in report["logs_note"]


async def test_logs_are_refused_and_the_refusal_is_audited(token):
    pod = kubectl("-n", "demo", "get", "pods", "-o", "jsonpath={.items[0].metadata.name}")
    async with Client(remote(MCP_URL, token)) as client:
        refused = await client.call_tool("get_logs", {"namespace": "demo", "pod": pod})
        entries = (await call(client, "read_audit_log", limit=5))["entries"]
    assert refused.is_error and "logs_refuses" in tool_result(refused)["error"]
    assert any(e["tool"] == "get_logs" and e.get("error") == "logs_refuses" for e in entries)
    logs = kubectl("-n", "k3s-ai-ops", "logs", "deployment/k3s-ai-ops", "--tail=200")
    assert '"error": "logs_refuses"' in logs


async def test_denied_namespace_is_not_readable(token):
    """L'overlay de production ferme kube-system (DENY_NAMESPACES)."""
    async with Client(remote(MCP_URL, token)) as client:
        refused = await client.call_tool("list_pods", {"namespace": "kube-system"})
        everything = await call(client, "list_pods")
        audit = await call(client, "audit_security")
    assert refused.is_error and "namespace_refuse" in tool_result(refused)["error"]
    assert everything["pods"]
    assert "kube-system" not in {p["namespace"] for p in everything["pods"]}
    assert "kube-system" not in audit["namespaces"]


# --- le pod : durci, petit, sans priorité -------------------------------------------------


def test_pod_runs_locked_down_with_the_production_envelope():
    spec = json.loads(server_pod("{.items[0].spec}"))
    container = spec["containers"][0]
    assert container["securityContext"]["readOnlyRootFilesystem"] is True
    assert container["securityContext"]["capabilities"] == {"drop": ["ALL"]}
    assert container["securityContext"]["allowPrivilegeEscalation"] is False
    assert spec["securityContext"]["runAsNonRoot"] is True
    assert container["resources"] == {
        "requests": {"cpu": "25m", "memory": "96Mi"},
        "limits": {"cpu": "250m", "memory": "192Mi"},
    }
    assert spec["priorityClassName"] == "k3s-ai-ops-low" and spec["priority"] < 0
    assert spec["preemptionPolicy"] == "Never"
    assert in_server("id", "-u") == "10001"
    assert "Read-only file system" in in_server("touch", "/essai")


async def test_memory_stays_under_the_limit_after_a_full_round(token):
    async with Client(remote(MCP_URL, token)) as client:
        for _ in range(3):
            await call(client, "list_pods")
            await call(client, "audit_security")
            await call(client, "diagnose_namespace", namespace="demo")
            await call(client, "recommend_resources", namespace="demo")
    peak = int(in_server("cat", "/sys/fs/cgroup/memory.peak"))
    assert peak < MEMORY_LIMIT
    assert server_pod("{.items[0].status.containerStatuses[0].restartCount}") == "0"


# --- réseau fermé -------------------------------------------------------------------------


def test_other_namespaces_cannot_reach_the_server():
    def status(url: str) -> str:
        return kubectl(
            "-n", "demo", "exec", "deployment/api", "--",
            "curl", "-s", "-m", "4", "-o", "/dev/null", "-w", "%{http_code}", url,
        )  # fmt: skip

    assert status("http://localhost:8080/").startswith("200")  # témoin : curl marche
    assert not status("http://k3s-ai-ops.k3s-ai-ops.svc:8080/healthz").startswith("200")


def test_server_reaches_the_api_and_dns_but_nothing_else():
    probe = (
        "import socket,sys\n"
        "try:\n"
        "    socket.create_connection((sys.argv[1], int(sys.argv[2])), 4).close()\n"
        "    print('ouvert')\n"
        "except OSError:\n"
        "    print('ferme')\n"
    )
    dns = jsonpath("service", "kube-dns", "{.spec.clusterIP}", "kube-system")
    api = jsonpath("service", "kubernetes", "{.spec.clusterIP}", "default")
    assert in_server("python", "-c", probe, api, "443") == "ouvert"
    assert in_server("python", "-c", probe, dns, "53") == "ouvert"
    assert in_server("python", "-c", probe, dns, "9153") == "ferme"  # métriques de CoreDNS
    metrics = jsonpath("service", "metrics-server", "{.spec.clusterIP}", "kube-system")
    assert in_server("python", "-c", probe, metrics, "443") == "ferme"
