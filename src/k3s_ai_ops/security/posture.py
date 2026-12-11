"""Audit de posture : six défauts courants, chacun avec sa correction."""

from dataclasses import asdict, dataclass
from typing import Any

from ..config import SYSTEM_NAMESPACES
from ..kube.gateway import Container, KubeGateway, Pod, SaBinding

HIGH = "élevée"
MEDIUM = "moyenne"
_READ_VERBS = {"get", "list", "watch", "*"}


@dataclass
class Issue:
    severity: str
    code: str
    target: str
    message: str
    fix: str


def image_is_floating(image: str) -> bool:
    """Vrai si l'image n'est épinglée ni par un tag précis ni par une empreinte."""
    if "@" in image:
        return False
    last = image.rsplit("/", 1)[-1]
    return ":" not in last or last.endswith(":latest")


def runs_as_root(pod: Pod, c: Container) -> bool:
    """Vrai si rien ne garantit un utilisateur non root (conteneur, puis pod)."""
    if c.run_as_non_root or (c.run_as_user or 0) > 0:
        return False
    return not (pod.run_as_non_root or (pod.run_as_user or 0) > 0)


def check_pods(pods: list[Pod]) -> list[Issue]:
    issues = []
    for pod in pods:
        owner = f"{pod.workload_kind}/{pod.workload_name}" if pod.workload_name else pod.name
        target = f"{pod.namespace}/{owner}"
        if pod.host_network:
            issues.append(
                Issue(
                    HIGH,
                    "HOST_NETWORK",
                    target,
                    "Le pod partage le réseau du nœud.",
                    "Retirer hostNetwork: true.",
                )
            )
        for c in pod.containers:
            if c.privileged:
                issues.append(
                    Issue(
                        HIGH,
                        "PRIVILEGED",
                        target,
                        f"Conteneur « {c.name} » privilégié : il a les droits du nœud.",
                        "Retirer securityContext.privileged, n'ajouter que les capabilities utiles.",
                    )
                )
            if runs_as_root(pod, c):
                issues.append(
                    Issue(
                        MEDIUM,
                        "RUNS_AS_ROOT",
                        target,
                        f"Rien n'empêche le conteneur « {c.name} » de tourner en root.",
                        "Poser securityContext.runAsNonRoot: true et un runAsUser > 0.",
                    )
                )
            if image_is_floating(c.image):
                issues.append(
                    Issue(
                        MEDIUM,
                        "IMAGE_LATEST",
                        target,
                        f"Image « {c.image} » non épinglée : le contenu peut changer sans prévenir.",
                        "Épingler un tag précis ou une empreinte sha256.",
                    )
                )
    return _unique(issues)


def check_network_policies(gw: KubeGateway, namespaces: list[str]) -> list[Issue]:
    return [
        Issue(
            MEDIUM,
            "NO_NETWORK_POLICY",
            namespace,
            "Aucune NetworkPolicy : tout pod du cluster peut joindre ce namespace.",
            "Poser un refus par défaut : generate_network_policy puis apply_network_policy.",
        )
        for namespace in namespaces
        if not gw.list_network_policies(namespace)
    ]


def check_service_accounts(bindings: list[SaBinding], namespaces: set[str]) -> list[Issue]:
    issues = []
    for b in bindings:
        if b.namespace not in namespaces:
            continue
        target = f"{b.namespace}/ServiceAccount/{b.service_account}"
        scope = "tout le cluster" if b.cluster_wide else "son namespace"
        wildcard = any("*" in r.get("verbs", []) and "*" in r.get("resources", []) for r in b.rules)
        secrets = any(
            {"secrets", "*"} & set(r.get("resources", [])) and _READ_VERBS & set(r.get("verbs", []))
            for r in b.rules
        )
        if b.role == "cluster-admin" or wildcard:
            issues.append(
                Issue(
                    HIGH,
                    "SA_OVERPERMISSIVE",
                    target,
                    f"Rôle « {b.role} » : tous les droits sur {scope}.",
                    "Remplacer par un Role limité aux ressources et verbes réellement utilisés.",
                )
            )
        elif secrets:
            issues.append(
                Issue(
                    MEDIUM,
                    "SA_READS_SECRETS",
                    target,
                    f"Rôle « {b.role} » : lecture des Secrets sur {scope}.",
                    "Retirer « secrets » du rôle ou le limiter par resourceNames.",
                )
            )
    return _unique(issues)


def audit(gw: KubeGateway, namespace: str | None = None) -> dict[str, Any]:
    """Audit d'un namespace, ou de tous sauf les namespaces système."""
    if namespace:
        namespaces = [namespace]
        pods = gw.list_pods(namespace)
    else:
        namespaces = [n for n in gw.list_namespaces() if n not in SYSTEM_NAMESPACES]
        # Une seule liste paginée pour tout le cluster, plutôt qu'une par namespace.
        pods = [p for p in gw.list_pods(None) if p.namespace in set(namespaces)]
    with_pods = sorted({p.namespace for p in pods})
    issues = (
        check_pods(pods)
        + check_network_policies(gw, with_pods)
        + check_service_accounts(gw.list_sa_bindings(), set(namespaces))
    )
    by_severity = {s: sum(i.severity == s for i in issues) for s in (HIGH, MEDIUM)}
    return {"namespaces": namespaces, "summary": by_severity, "issues": [asdict(i) for i in issues]}


def _unique(issues: list[Issue]) -> list[Issue]:
    """Les réplicas d'une même charge donnent le même constat : n'en garder qu'un."""
    seen, result = set(), []
    for issue in issues:
        key = (issue.code, issue.target, issue.message)
        if key not in seen:
            seen.add(key)
            result.append(issue)
    return result
