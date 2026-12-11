"""Test de bout en bout contre le cluster k3d de démonstration, écriture ouverte dans « demo ».

Prérequis : `./scripts/demo-k3d.sh up`, puis un port-forward du service.
    MCP_URL=http://localhost:8080/mcp pytest tests/e2e -m e2e

La garde contre tout cluster qui n'est pas k3d est dans conftest.py.
"""

import asyncio
import json

import httpx
import pytest
from mcp import Client

from k3s_ai_ops.llm.agent import tool_result
from k3s_ai_ops.registry import ALLOWLIST

from .conftest import BASE_URL, MCP_URL, call, can_i, jsonpath, kubectl

pytestmark = pytest.mark.e2e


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
    wanted = {"CRASH_LOOP", "OOM_KILLED", "PENDING_UNSCHEDULABLE"}
    found: set[str] = set()
    async with Client(MCP_URL) as client:
        # Une panne en boucle ne se voit qu'après deux redémarrages : sur une machine
        # rapide, le test arrivait parfois avant. On attend donc l'état voulu, 3 min au plus.
        for _ in range(36):
            report = await call(client, "diagnose_namespace", namespace="demo")
            found = {f["code"] for f in report["findings"]}
            if wanted <= found:
                break
            await asyncio.sleep(5)
    assert wanted <= found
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


def test_health_readiness_version_and_metrics():
    assert httpx.get(f"{BASE_URL}/healthz").json() == {
        "status": "ok", "dry_run": False, "kube_mode": "real", "read_only": False,
    }  # fmt: skip
    assert httpx.get(f"{BASE_URL}/readyz").json() == {"status": "ok"}
    assert httpx.get(f"{BASE_URL}/version").json()["read_only"] is False
    metrics = httpx.get(f"{BASE_URL}/metrics").text
    assert "k3s_ai_ops_tool_calls_total" in metrics
    assert "k3s_ai_ops_tool_duration_seconds_count" in metrics


# --- logs : ouverts dans « demo » seulement, par le serveur et par le cluster ------------------


def test_service_account_reads_logs_only_where_a_binding_opens_them():
    assert can_i("get", "pods/log", "demo") == "yes"
    assert can_i("get", "pods/log", "default") == "no"
    assert can_i("get", "pods/log", "kube-system") == "no"


async def test_logs_outside_log_namespaces_are_refused_and_audited():
    pod = kubectl("-n", "kube-system", "get", "pods", "-o", "jsonpath={.items[0].metadata.name}")
    async with Client(MCP_URL) as client:
        refused = await client.call_tool("get_logs", {"namespace": "kube-system", "pod": pod})
        entries = (await call(client, "read_audit_log", limit=5))["entries"]
    assert refused.is_error and "logs_refuses" in tool_result(refused)["error"]
    assert any(e["tool"] == "get_logs" and e.get("error") == "logs_refuses" for e in entries)


async def test_logs_in_the_opened_namespace_are_returned():
    pod = kubectl(
        "-n", "demo", "get", "pods", "-l", "app=api", "-o", "jsonpath={.items[0].metadata.name}"
    )
    async with Client(MCP_URL) as client:
        result = await call(client, "get_logs", namespace="demo", pod=pod, tail=5)
    assert "error" not in result and isinstance(result["logs"], str)
