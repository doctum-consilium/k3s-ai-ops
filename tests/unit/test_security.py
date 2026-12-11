from pathlib import Path

import pytest
import yaml

from k3s_ai_ops.errors import InvalidRequestError
from k3s_ai_ops.kube.gateway import Container, Pod, SaBinding
from k3s_ai_ops.security import gatekeeper, netpol, posture

from .test_optimization import confirm

KUSTOMIZE = Path(__file__).parents[2] / "deploy/kustomize"
# Lecture (base) et écriture (incluse par les seuls overlays qui ouvrent l'écriture).
RBAC_FILES = (KUSTOMIZE / "base/rbac.yaml", KUSTOMIZE / "write/rbac-write.yaml")


def codes(issues) -> list[str]:
    return [i.code for i in issues]


def pod(image="nginx:1.27.3", **kwargs) -> Pod:
    pod_fields = {k: kwargs.pop(k) for k in ("host_network", "run_as_non_root") if k in kwargs}
    return Pod("demo", "p", "Running", containers=[Container("web", image, **kwargs)], **pod_fields)


# --- posture ------------------------------------------------------------------------------


def test_hardened_pod_has_no_issue():
    assert posture.check_pods([pod(run_as_non_root=True)]) == []


def test_privileged_root_and_latest_detected():
    found = posture.check_pods([pod("nginx:latest", privileged=True)])
    assert codes(found) == ["PRIVILEGED", "RUNS_AS_ROOT", "IMAGE_LATEST"]


def test_host_network_detected():
    assert "HOST_NETWORK" in codes(posture.check_pods([pod(host_network=True)]))


@pytest.mark.parametrize(
    ("image", "floating"),
    [
        ("nginx", True),
        ("nginx:latest", True),
        ("registry.local:5000/team/nginx", True),
        ("nginx:1.27.3", False),
        ("registry.local:5000/nginx:1.27.3", False),
        ("nginx@sha256:abc", False),
    ],
)
def test_floating_image(image, floating):
    assert posture.image_is_floating(image) is floating


def test_container_uid_or_pod_level_setting_counts_as_non_root():
    assert posture.check_pods([pod(run_as_user=1000)]) == []
    p = Pod("demo", "p", "Running", containers=[Container("web", "nginx:1.27.3")], run_as_user=1000)
    assert posture.check_pods([p]) == []


def test_replicas_of_one_workload_give_one_issue(kube):
    kube.workloads[-1].replicas = 2
    twin = [p for p in kube.pods if p.workload_name == "legacy"] * 2
    assert codes(posture.check_pods(twin)).count("PRIVILEGED") == 1


def test_service_account_checks():
    rule = {"apiGroups": [""], "resources": ["secrets"], "verbs": ["get"]}
    bindings = [
        SaBinding("demo", "admin", "cluster-admin", True),
        SaBinding("demo", "reader", "secret-reader", False, [rule]),
        SaBinding("demo", "ok", "pod-reader", False, [rule | {"resources": ["pods"]}]),
        SaBinding("kube-system", "coredns", "cluster-admin", True),
    ]
    found = posture.check_service_accounts(bindings, {"demo"})
    assert [(i.code, i.target) for i in found] == [
        ("SA_OVERPERMISSIVE", "demo/ServiceAccount/admin"),
        ("SA_READS_SECRETS", "demo/ServiceAccount/reader"),
    ]


def test_audit_of_demo_cluster(kube):
    report = posture.audit(kube, "demo")
    assert set(codes([posture.Issue(**i) for i in report["issues"]])) == {
        "PRIVILEGED",
        "RUNS_AS_ROOT",
        "IMAGE_LATEST",
        "NO_NETWORK_POLICY",
        "SA_OVERPERMISSIVE",
    }
    assert report["summary"] == {"élevée": 2, "moyenne": 3}


def test_audit_all_skips_system_namespaces(kube):
    kube.pods.append(pod("nginx:latest", privileged=True))
    kube.pods[-1].namespace = "kube-system"
    assert "kube-system" not in posture.audit(kube)["namespaces"]


# --- NetworkPolicy ------------------------------------------------------------------------------


def test_default_deny_allows_only_same_namespace_ingress():
    spec = netpol.build_policy("demo")["spec"]
    assert spec == {
        "podSelector": {},
        "policyTypes": ["Ingress"],
        "ingress": [{"from": [{"podSelector": {}}]}],
    }


def test_deny_egress_keeps_dns():
    spec = netpol.build_policy("demo", deny_egress=True)["spec"]
    assert spec["policyTypes"] == ["Ingress", "Egress"]
    assert {"protocol": "UDP", "port": 53} in spec["egress"][1]["ports"]


def test_generated_yaml_is_valid_and_namespaced(ops):
    manifest = yaml.safe_load(ops.generate_network_policy("demo")["yaml"])
    assert manifest["kind"] == "NetworkPolicy"
    assert manifest["metadata"]["namespace"] == "demo"


def test_unknown_mode_refused():
    with pytest.raises(InvalidRequestError):
        netpol.build_policy("demo", mode="open-bar")


def test_apply_network_policy_is_confirmed_then_rollback_neutralizes_it(ops, kube):
    plan = ops.apply_network_policy("demo")
    assert kube.network_policies == {} or kube.network_policies["demo"] == {}
    assert "coupé" in plan["plan"]["warnings"][0]
    done = confirm(ops, plan)
    assert kube.network_policies["demo"][netpol.POLICY_NAME]["policyTypes"] == ["Ingress"]
    assert "NO_NETWORK_POLICY" not in [i["code"] for i in ops.audit_security("demo")["issues"]]

    confirm(ops, ops.rollback_action(done["audit_id"]))
    assert kube.network_policies["demo"][netpol.POLICY_NAME]["ingress"] == [{}]


def test_same_policy_twice_refused(ops):
    confirm(ops, ops.apply_network_policy("demo"))
    with pytest.raises(InvalidRequestError, match="déjà"):
        ops.apply_network_policy("demo")


# --- Gatekeeper -----------------------------------------------------------------------------------


def test_gatekeeper_documents_are_complete(ops):
    documents = list(yaml.safe_load_all(ops.generate_gatekeeper_policies(["demo"])["yaml"]))
    templates = [d for d in documents if d["kind"] == "ConstraintTemplate"]
    constraints = [d for d in documents if d["kind"] != "ConstraintTemplate"]
    assert len(templates) == len(constraints) == 3
    for template, constraint in zip(templates, constraints, strict=True):
        kind = template["spec"]["crd"]["spec"]["names"]["kind"]
        assert constraint["kind"] == kind
        assert template["metadata"]["name"] == kind.lower()  # exigé par Gatekeeper
        rego = template["spec"]["targets"][0]["rego"]
        assert f"package {kind.lower()}" in rego
        assert "violation[" in rego
        assert constraint["spec"]["enforcementAction"] == "dryrun"
        assert constraint["spec"]["match"]["namespaces"] == ["demo"]


def test_gatekeeper_enforcement_is_validated():
    with pytest.raises(InvalidRequestError):
        gatekeeper.build(enforcement="detruire")


# --- RBAC du serveur lui-même -----------------------------------------------------------------------


def rbac_documents() -> list[dict]:
    return [d for f in RBAC_FILES for d in yaml.safe_load_all(f.read_text()) if d]


def rbac_rules() -> list[tuple[str, dict]]:
    documents = rbac_documents()
    return [(d["metadata"]["name"], rule) for d in documents for rule in d.get("rules", [])]


def test_rbac_never_grants_secrets_wildcards_delete_or_exec():
    rules = rbac_rules()
    assert rules
    for _, rule in rules:
        assert "secrets" not in rule["resources"]
        assert "*" not in rule["resources"] + rule["verbs"] + rule["apiGroups"]
        assert not {"delete", "deletecollection", "escalate", "bind", "impersonate"} & set(
            rule["verbs"]
        )
        assert not any(r in ("pods/exec", "pods/attach") for r in rule["resources"])


def test_cluster_wide_rules_are_read_only():
    for name, rule in rbac_rules():
        if name == "k3s-ai-ops-read":
            assert set(rule["verbs"]) <= {"get", "list", "watch"}


def test_write_role_is_limited_to_patch_and_create():
    verbs = {v for name, rule in rbac_rules() if name == "k3s-ai-ops-write" for v in rule["verbs"]}
    assert verbs == {"patch", "create"}


def test_write_rights_are_bound_per_namespace_not_cluster_wide():
    documents = rbac_documents()
    cluster_bindings = [d for d in documents if d["kind"] == "ClusterRoleBinding"]
    assert [b["roleRef"]["name"] for b in cluster_bindings] == ["k3s-ai-ops-read"]


def test_our_own_service_account_passes_our_own_audit():
    rules = [rule for _, rule in rbac_rules()]
    binding = SaBinding("k3s-ai-ops", "k3s-ai-ops", "k3s-ai-ops-read", True, rules)
    assert posture.check_service_accounts([binding], {"k3s-ai-ops"}) == []
