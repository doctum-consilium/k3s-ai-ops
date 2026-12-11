"""Les manifestes rendus par kustomize : lecture seule, limites, réseau fermé.

Le rendu se fait hors ligne (`kubectl kustomize` ne contacte aucun cluster ; on lui
retire en plus tout fichier d'accès).
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

KUSTOMIZE = Path(__file__).parents[2] / "deploy/kustomize"
READ_ONLY = ["base", "overlays/production-example", "overlays/k3d-readonly"]
ALL = [*READ_ONLY, "overlays/k3d"]
READ_VERBS = {"get", "list", "watch"}
SERVICE_ACCOUNT = {"kind": "ServiceAccount", "name": "k3s-ai-ops", "namespace": "k3s-ai-ops"}

pytestmark = pytest.mark.skipif(shutil.which("kubectl") is None, reason="kubectl absent")


def render(overlay: str) -> list[dict]:
    result = subprocess.run(
        ["kubectl", "kustomize", str(KUSTOMIZE / overlay)],
        capture_output=True,
        text=True,
        check=True,
        env={"PATH": os.environ["PATH"], "KUBECONFIG": os.devnull, "HOME": os.devnull},
    )
    return [d for d in yaml.safe_load_all(result.stdout) if d]


def of_kind(documents: list[dict], kind: str) -> list[dict]:
    return [d for d in documents if d["kind"] == kind]


def server(documents: list[dict]) -> dict:
    """Le Deployment du serveur, pas ceux des charges de démonstration."""
    return next(
        d for d in of_kind(documents, "Deployment") if d["metadata"]["namespace"] == "k3s-ai-ops"
    )


def container(documents: list[dict]) -> dict:
    return server(documents)["spec"]["template"]["spec"]["containers"][0]


def env(documents: list[dict]) -> dict[str, dict]:
    return {e["name"]: e for e in container(documents)["env"]}


def our_roles(documents: list[dict]) -> list[dict]:
    roles = of_kind(documents, "ClusterRole") + of_kind(documents, "Role")
    return [r for r in roles if r["metadata"]["name"].startswith("k3s-ai-ops")]


def our_bindings(documents: list[dict], kind: str) -> list[dict]:
    return [b for b in of_kind(documents, kind) if SERVICE_ACCOUNT in b.get("subjects", [])]


# --- lecture seule ------------------------------------------------------------------------


@pytest.mark.parametrize("overlay", READ_ONLY)
def test_read_only_overlays_hold_no_write_verb(overlay):
    documents = render(overlay)
    roles = our_roles(documents)
    assert roles
    for role in roles:
        for rule in role["rules"]:
            assert set(rule["verbs"]) <= READ_VERBS, role["metadata"]["name"]
    assert env(documents)["WRITE_NAMESPACES"]["value"] == ""
    assert "EXPOSE_WRITE_TOOLS" not in env(documents)  # défaut : outils d'écriture cachés


@pytest.mark.parametrize("overlay", READ_ONLY)
def test_read_only_overlays_bind_only_the_read_role(overlay):
    documents = render(overlay)
    cluster = our_bindings(documents, "ClusterRoleBinding")
    assert [b["roleRef"]["name"] for b in cluster] == ["k3s-ai-ops-read"]
    assert our_bindings(documents, "RoleBinding") == []


@pytest.mark.parametrize("overlay", ALL)
def test_no_overlay_grants_secrets_wildcards_delete_or_exec(overlay):
    for role in our_roles(render(overlay)):
        for rule in role["rules"]:
            assert "secrets" not in rule["resources"]
            assert "*" not in rule["resources"] + rule["verbs"] + rule["apiGroups"]
            assert not {"delete", "deletecollection", "escalate", "bind", "impersonate"} & set(
                rule["verbs"]
            )
            assert not {"pods/exec", "pods/attach", "pods/portforward"} & set(rule["resources"])


@pytest.mark.parametrize("overlay", ALL)
def test_logs_are_never_readable_cluster_wide(overlay):
    """pods/log n'est jamais dans un rôle lié à tout le cluster."""
    documents = render(overlay)
    roles = {r["metadata"]["name"]: r for r in our_roles(documents)}
    for binding in our_bindings(documents, "ClusterRoleBinding"):
        for rule in roles[binding["roleRef"]["name"]]["rules"]:
            assert "pods/log" not in rule["resources"]


@pytest.mark.parametrize("overlay", READ_ONLY)
def test_logs_are_closed_in_read_only_overlays(overlay):
    assert env(render(overlay))["LOG_NAMESPACES"]["value"] == ""


def test_demo_overlay_opens_writes_and_logs_in_one_namespace_only():
    documents = render("overlays/k3d")
    bindings = our_bindings(documents, "RoleBinding")
    assert {(b["metadata"]["namespace"], b["roleRef"]["name"]) for b in bindings} == {
        ("demo", "k3s-ai-ops-write"),
        ("demo", "k3s-ai-ops-logs"),
    }
    assert env(documents)["WRITE_NAMESPACES"]["value"] == "demo"
    assert env(documents)["LOG_NAMESPACES"]["value"] == "demo"
    write = next(r for r in our_roles(documents) if r["metadata"]["name"] == "k3s-ai-ops-write")
    assert {v for rule in write["rules"] for v in rule["verbs"]} == {"patch", "create"}


# --- conteneur durci, partout ---------------------------------------------------------------


@pytest.mark.parametrize("overlay", ALL)
def test_container_is_locked_down_and_has_limits(overlay):
    documents = render(overlay)
    pod = server(documents)["spec"]["template"]["spec"]
    c = container(documents)
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["securityContext"]["runAsUser"] > 0
    assert pod["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
    assert c["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "runAsNonRoot": True,
        "capabilities": {"drop": ["ALL"]},
    }
    assert {"cpu", "memory"} <= set(c["resources"]["limits"])
    assert {"cpu", "memory"} <= set(c["resources"]["requests"])
    assert "volumes" not in pod and "volumeMounts" not in c  # rien n'est écrit sur disque
    assert "hostNetwork" not in pod and "hostPID" not in pod


@pytest.mark.parametrize("overlay", ALL)
def test_probes_are_distinct(overlay):
    c = container(render(overlay))
    assert c["livenessProbe"]["httpGet"]["path"] == "/healthz"
    assert c["readinessProbe"]["httpGet"]["path"] == "/readyz"


# --- overlay de production ------------------------------------------------------------------


@pytest.fixture(scope="module")
def production() -> list[dict]:
    return render("overlays/production-example")


def test_production_runs_one_small_replica(production):
    assert server(production)["spec"]["replicas"] == 1
    assert container(production)["resources"] == {
        "requests": {"cpu": "25m", "memory": "96Mi"},
        "limits": {"cpu": "250m", "memory": "192Mi"},
    }


def test_production_has_a_dedicated_low_priority_that_never_preempts(production):
    (priority,) = of_kind(production, "PriorityClass")
    assert priority["value"] < 0
    assert priority["preemptionPolicy"] == "Never"
    assert priority["globalDefault"] is False
    pod = server(production)["spec"]["template"]["spec"]
    assert pod["priorityClassName"] == priority["metadata"]["name"]


def test_production_chooses_its_nodes(production):
    assert server(production)["spec"]["template"]["spec"]["nodeSelector"]


def test_production_namespace_has_a_quota_and_a_limit_range(production):
    (quota,) = of_kind(production, "ResourceQuota")
    (limit_range,) = of_kind(production, "LimitRange")
    assert quota["metadata"]["namespace"] == limit_range["metadata"]["namespace"] == "k3s-ai-ops"
    hard = quota["spec"]["hard"]
    assert {"pods", "requests.cpu", "requests.memory", "limits.cpu", "limits.memory"} <= set(hard)
    limits = limit_range["spec"]["limits"][0]
    assert limits["type"] == "Container" and {"default", "defaultRequest", "max"} <= set(limits)
    # Le conteneur demandé tient dans le maximum et dans le quota.
    assert limits["max"] == container(production)["resources"]["limits"]


def test_production_network_is_closed_both_ways(production):
    (policy,) = of_kind(production, "NetworkPolicy")
    spec = policy["spec"]
    assert spec["podSelector"] == {} and set(spec["policyTypes"]) == {"Ingress", "Egress"}
    # Entrée : un namespace nommé, un port.
    (ingress,) = spec["ingress"]
    (source,) = ingress["from"]
    assert list(source) == ["namespaceSelector"] and source["namespaceSelector"]["matchLabels"]
    assert ingress["ports"] == [{"protocol": "TCP", "port": 8080}]
    # Sortie : DNS et API Kubernetes, chaque règle avec destination et ports.
    ports = set()
    for rule in spec["egress"]:
        assert rule["to"] and rule["ports"]
        for destination in rule["to"]:
            assert destination.get("ipBlock", {}).get("cidr") != "0.0.0.0/0"
        ports |= {p["port"] for p in rule["ports"]}
    assert ports == {53, 443, 6443}


def test_production_exposes_nothing_outside_the_cluster(production):
    assert of_kind(production, "Ingress") == []
    for service in of_kind(production, "Service"):
        assert service["spec"].get("type", "ClusterIP") == "ClusterIP"


def test_production_token_comes_from_a_secret_that_is_not_in_the_repository(production):
    token = env(production)["MCP_AUTH_TOKEN"]
    assert "value" not in token and token["valueFrom"]["secretKeyRef"]["name"]
    assert of_kind(production, "Secret") == []


def test_production_example_names_no_real_registry(production):
    assert container(production)["image"].startswith("registry.example/")


def test_the_overlay_tested_on_k3d_is_the_production_one(production):
    """Le bout en bout en lecture seule prouve l'overlay de production : l'overlay k3d
    n'en change que l'image, le pool de nœuds, la plage des nœuds et le débit des tests."""
    k3d = render("overlays/k3d-readonly")
    ours = [
        d
        for d in k3d
        if d["metadata"].get("namespace") != "demo" and "demo" not in d["metadata"]["name"]
    ]
    assert [(d["kind"], d["metadata"]["name"]) for d in ours] == [
        (d["kind"], d["metadata"]["name"]) for d in production
    ]

    def normalized(documents: list[dict]) -> list[dict]:
        documents = yaml.safe_load(yaml.safe_dump(documents))  # copie
        pod = server(documents)["spec"]["template"]["spec"]
        pod["nodeSelector"] = "…"
        pod["containers"][0]["image"] = "…"
        pod["containers"][0]["env"] = [
            e for e in pod["containers"][0]["env"] if e["name"] != "RATE_LIMIT_PER_MINUTE"
        ]
        (policy,) = of_kind(documents, "NetworkPolicy")
        policy["spec"]["egress"][2]["to"][0]["ipBlock"]["cidr"] = "…"
        return documents

    assert normalized(ours) == normalized(production)
