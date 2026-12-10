"""Test de bout en bout contre le cluster k3d de démonstration.

Prérequis : `./scripts/demo-k3d.sh up`, puis un port-forward du service.
    MCP_URL=http://localhost:8080/mcp pytest tests/e2e -m e2e

Le test n'utilise que le fichier .kube/demo.yaml du dépôt (ou celui que KUBECONFIG
désigne), et refuse de tourner si le contexte n'est pas un cluster k3d. Il ne
retombe jamais sur le kubeconfig de la personne qui le lance.
"""

import asyncio
import json
import os
import subprocess
from pathlib import Path

import httpx
import pytest
from mcp import Client

from k3s_ai_ops.llm.agent import tool_result
from k3s_ai_ops.registry import ALLOWLIST

pytestmark = pytest.mark.e2e

MCP_URL = os.environ.get("MCP_URL", "http://localhost:8080/mcp")
SERVICE_ACCOUNT = "system:serviceaccount:k3s-ai-ops:k3s-ai-ops"


KUBECONFIG = os.environ.get("KUBECONFIG") or str(Path(__file__).parents[2] / ".kube" / "demo.yaml")


def kubectl(*args: str) -> str:
    result = subprocess.run(
        ["kubectl", "--kubeconfig", KUBECONFIG, *args], capture_output=True, text=True, check=False
    )
    return (result.stdout + result.stderr).strip()


@pytest.fixture(scope="session", autouse=True)
def only_a_k3d_cluster():
    context = kubectl("config", "current-context")
    if not context.startswith("k3d-"):
        pytest.exit(
            f"refus : le contexte est « {context} », un cluster k3d est attendu", returncode=1
        )


def can_i(verb: str, resource: str, namespace: str | None = None) -> str:
    scope = ["-n", namespace] if namespace else ["--all-namespaces"]
    return kubectl("auth", "can-i", verb, resource, f"--as={SERVICE_ACCOUNT}", *scope)


def jsonpath(kind: str, name: str, path: str, namespace: str = "demo") -> str:
    return kubectl("-n", namespace, "get", kind, name, "-o", f"jsonpath={path}")


async def call(client: Client, tool: str, **args):
    return tool_result(await client.call_tool(tool, args))


async def confirmed(client: Client, tool: str, **args) -> dict:
    plan = await call(client, tool, **args)
    assert plan["status"] == "confirmation_requise", plan
    done = await call(client, "confirm_action", token=plan["token"])
    assert done["status"] == "execute", done
    return done


async def rollback(client: Client, audit_id: str) -> dict:
    return await confirmed(client, "rollback_action", audit_id=audit_id)


# --- RBAC réel du ServiceAccount ---------------------------------------------------


def test_service_account_cannot_read_secrets_delete_or_exec():
    assert can_i("get", "secrets") == "no"
    assert can_i("list", "secrets", "demo") == "no"
    assert can_i("delete", "pods", "demo") == "no"
    assert can_i("delete", "deployments", "demo") == "no"
    assert can_i("create", "pods/exec", "demo") == "no"


def test_service_account_writes_only_in_opened_namespace():
    assert can_i("patch", "deployments", "demo") == "yes"
    assert can_i("patch", "deployments", "default") == "no"
    assert can_i("patch", "deployments", "kube-system") == "no"
    assert can_i("list", "pods") == "yes"


# --- outils ----------------------------------------------------------------------------


async def test_server_exposes_exactly_the_allowlist():
    async with Client(MCP_URL) as client:
        tools = (await client.list_tools()).tools
    assert {t.name for t in tools} == set(ALLOWLIST)


async def test_diagnosis_finds_the_planted_failures():
    async with Client(MCP_URL) as client:
        report = await call(client, "diagnose_namespace", namespace="demo")
    found = {f["code"] for f in report["findings"]}
    assert {"CRASH_LOOP", "OOM_KILLED", "PENDING_UNSCHEDULABLE"} <= found
    assert any("DATABASE_URL" in logs for logs in report["logs"].values())


async def test_security_audit_finds_the_planted_issues():
    async with Client(MCP_URL) as client:
        report = await call(client, "audit_security", namespace="demo")
    found = {i["code"] for i in report["issues"]}
    assert {"PRIVILEGED", "RUNS_AS_ROOT", "IMAGE_LATEST", "SA_OVERPERMISSIVE"} <= found
    targets = {i["target"] for i in report["issues"] if i["code"] == "PRIVILEGED"}
    assert targets == {"demo/Deployment/legacy"}


async def test_recommendations_from_metrics_server():
    async with Client(MCP_URL) as client:
        for _ in range(40):  # metrics-server met environ une minute à publier
            result = await call(client, "recommend_resources", namespace="demo")
            by_name = {r["name"]: r for r in result["recommendations"]}
            if by_name["api"].get("proposed"):
                break
            await asyncio.sleep(5)
    assert by_name["api"]["observed"]["source"] == "metrics-server"
    assert by_name["api"]["proposed"]["cpu_request"].endswith("m")
    assert by_name["leaky"]["proposed"] == {"memory_limit": "64Mi"}


async def test_scale_needs_confirmation_then_rolls_back():
    async with Client(MCP_URL) as client:
        plan = await call(client, "scale_workload", namespace="demo", name="api", replicas=3)
        assert plan["status"] == "confirmation_requise"
        assert jsonpath("deployment", "api", "{.spec.replicas}") == "2"  # rien n'a bougé

        done = await call(client, "confirm_action", token=plan["token"])
        assert jsonpath("deployment", "api", "{.spec.replicas}") == "3"

        replay = await client.call_tool("confirm_action", {"token": plan["token"]})
        assert replay.is_error  # jeton à usage unique

        await rollback(client, done["audit_id"])
        assert jsonpath("deployment", "api", "{.spec.replicas}") == "2"


async def test_write_outside_opened_namespace_is_refused():
    async with Client(MCP_URL) as client:
        result = await client.call_tool(
            "scale_workload", {"namespace": "kube-system", "name": "coredns", "replicas": 0}
        )
    assert result.is_error
    assert jsonpath("deployment", "coredns", "{.spec.replicas}", "kube-system") == "1"


async def test_apply_resources_then_rollback_removes_what_was_added():
    path = "{.spec.template.spec.containers[0].resources}"
    before = json.loads(jsonpath("deployment", "api", path))
    async with Client(MCP_URL) as client:
        done = await confirmed(
            client, "apply_resources", namespace="demo", name="api", container="api",
            cpu_request="60m", cpu_limit="300m",
        )  # fmt: skip
        after = json.loads(jsonpath("deployment", "api", path))
        assert after["requests"]["cpu"] == "60m"
        assert after["limits"] == {"cpu": "300m", "memory": "512Mi"}
        await rollback(client, done["audit_id"])
    assert json.loads(jsonpath("deployment", "api", path)) == before


async def test_restart_rolls_the_pods():
    path = "{.spec.template.metadata.annotations.kubectl\\.kubernetes\\.io/restartedAt}"
    async with Client(MCP_URL) as client:
        done = await confirmed(client, "restart_workload", namespace="demo", name="legacy")
    assert jsonpath("deployment", "legacy", path) == done["result"]["restarted_at"]


async def test_move_to_node_pool_then_rollback():
    path = "{.spec.template.spec.nodeSelector}"
    async with Client(MCP_URL) as client:
        refused = await client.call_tool(
            "move_to_node_pool", {"namespace": "demo", "name": "legacy", "label_value": "gpu"}
        )
        assert refused.is_error  # aucun nœud ne porte pool=gpu

        done = await confirmed(
            client, "move_to_node_pool", namespace="demo", name="legacy", label_value="batch"
        )
        assert json.loads(jsonpath("deployment", "legacy", path)) == {"pool": "batch"}
        await rollback(client, done["audit_id"])
    assert jsonpath("deployment", "legacy", path) in ("", "{}")


async def test_network_policy_applied_rolled_back_then_reapplied():
    name = "k3s-ai-ops-default"
    async with Client(MCP_URL) as client:
        # État de départ connu, quel que soit le passé du cluster : politique neutre.
        # (Refusé si elle l'est déjà ; le cas « cluster neuf » est couvert en test unitaire.)
        start = await client.call_tool(
            "apply_network_policy", {"namespace": "demo", "mode": "allow-all"}
        )
        if not start.is_error:
            await call(client, "confirm_action", token=tool_result(start)["token"])
        assert jsonpath("networkpolicy", name, "{.spec.ingress}") == "[{}]"

        done = await confirmed(client, "apply_network_policy", namespace="demo", deny_egress=True)
        assert jsonpath("networkpolicy", name, "{.spec.policyTypes}") == '["Ingress","Egress"]'

        await rollback(client, done["audit_id"])  # retour à l'état d'avant : neutre
        assert jsonpath("networkpolicy", name, "{.spec.ingress}") == "[{}]"

        # Refuser l'entrant seul doit retirer les règles de sortie laissées par l'état neutre.
        await confirmed(client, "apply_network_policy", namespace="demo")
        assert jsonpath("networkpolicy", name, "{.spec.policyTypes}") == '["Ingress"]'
        assert jsonpath("networkpolicy", name, "{.spec.egress}") == ""


async def test_audit_log_is_in_the_tool_and_in_the_pod_logs():
    async with Client(MCP_URL) as client:
        await call(client, "list_nodes")
        entries = (await call(client, "read_audit_log", limit=50))["entries"]
    assert {"ok", "planifie", "refuse"} <= {e["outcome"] for e in entries}
    last_write = next(e for e in reversed(entries) if e["outcome"] == "ok" and "before" in e)
    pod_logs = kubectl("-n", "k3s-ai-ops", "logs", "deployment/k3s-ai-ops", "--tail=500")
    assert f'"id": "{last_write["id"]}"' in pod_logs


def test_health_and_metrics():
    base = MCP_URL.removesuffix("/mcp")
    assert httpx.get(f"{base}/healthz").json() == {
        "status": "ok", "dry_run": False, "kube_mode": "real",
    }  # fmt: skip
    assert "k3s_ai_ops_tool_calls_total" in httpx.get(f"{base}/metrics").text
