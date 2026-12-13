"""Détection des pannes courantes à partir de l'état des pods et des nœuds."""

from dataclasses import asdict, dataclass
from typing import Any

from ..errors import LogsNotAllowedError, OpsError
from ..kube.gateway import Container, KubeGateway, Node, Pod

CRITICAL = "critique"
WARNING = "avertissement"
CRASH_LOOP_MIN_RESTARTS = 2
MAX_PODS_WITH_LOGS = 5  # chaque pod en panne coûte jusqu'à deux lectures de logs
# Réponse du kubelet quand les logs du lancement précédent ont déjà été purgés.
_LOGS_GONE = "unable to retrieve container logs"


@dataclass
class Finding:
    severity: str
    code: str
    target: str
    message: str
    suggestion: str


def detect_pod_issues(pods: list[Pod]) -> list[Finding]:
    findings = []
    for pod in pods:
        target = f"Pod/{pod.namespace}/{pod.name}"
        if pod.phase == "Pending" and pod.unschedulable_message:
            findings.append(
                Finding(
                    CRITICAL,
                    "PENDING_UNSCHEDULABLE",
                    target,
                    f"Aucun nœud ne peut accueillir le pod : {pod.unschedulable_message}",
                    "Comparer les requests du pod à la capacité des nœuds (list_nodes), "
                    "puis baisser les requests (apply_resources) ou changer de pool.",
                )
            )
        for c in pod.containers:
            reasons = {c.terminated_reason, c.last_terminated_reason}
            if "OOMKilled" in reasons:
                limit = c.limits.get("memory", "aucune")
                findings.append(
                    Finding(
                        CRITICAL,
                        "OOM_KILLED",
                        target,
                        f"Le conteneur « {c.name} » a été tué pour dépassement mémoire "
                        f"(limite : {limit}, {c.restart_count} redémarrages).",
                        "Relever la limite mémoire : voir recommend_resources.",
                    )
                )
            elif _crash_looping(c):
                findings.append(
                    Finding(
                        CRITICAL,
                        "CRASH_LOOP",
                        target,
                        f"Le conteneur « {c.name} » plante en boucle "
                        f"({c.restart_count} redémarrages).",
                        "Lire les logs du lancement précédent : get_logs avec previous=true.",
                    )
                )
            elif c.waiting_reason in ("ImagePullBackOff", "ErrImagePull"):
                findings.append(
                    Finding(
                        CRITICAL,
                        "IMAGE_PULL",
                        target,
                        f"Image « {c.image} » impossible à télécharger.",
                        "Vérifier le nom de l'image, son tag et l'accès au registre.",
                    )
                )
    return findings


def _crash_looping(c: Container) -> bool:
    """Entre deux relances, le conteneur est « terminé en erreur » et non « en attente » :
    l'état CrashLoopBackOff seul ferait manquer la panne une fois sur deux."""
    if c.waiting_reason == "CrashLoopBackOff":
        return True
    failed = "Error" in (c.terminated_reason, c.last_terminated_reason)
    return failed and not c.ready and c.restart_count >= CRASH_LOOP_MIN_RESTARTS


def detect_node_issues(nodes: list[Node]) -> list[Finding]:
    findings = []
    for node in nodes:
        target = f"Node/{node.name}"
        if not node.ready:
            findings.append(
                Finding(
                    CRITICAL,
                    "NODE_NOT_READY",
                    target,
                    "Le nœud n'est pas prêt.",
                    "Vérifier le service k3s et le réseau du nœud.",
                )
            )
        for pressure in node.pressures:
            findings.append(
                Finding(
                    WARNING,
                    "NODE_PRESSURE",
                    target,
                    f"Le nœud signale {pressure} : il peut évincer des pods.",
                    "Déplacer des charges vers un autre pool (move_to_node_pool) "
                    "ou réduire les réservations.",
                )
            )
    return findings


def diagnose(gw: KubeGateway, namespace: str, with_logs: bool = True) -> dict[str, Any]:
    """Vue d'ensemble d'un namespace : pannes, logs des pods en panne, événements d'alerte.

    `with_logs=False` : aucun log n'est demandé au cluster, même là où ils sont ouverts."""
    pods = gw.list_pods(namespace)
    findings = detect_pod_issues(pods) + detect_node_issues(gw.list_nodes())

    logs: dict[str, str] = {}
    logs_note = None
    for finding in findings if with_logs else ():
        if finding.code in ("CRASH_LOOP", "OOM_KILLED"):
            pod = finding.target.rsplit("/", 1)[1]
            if pod in logs:
                continue
            if len(logs) >= MAX_PODS_WITH_LOGS:
                logs_note = f"Logs lus pour {MAX_PODS_WITH_LOGS} pods en panne au plus."
                break
            try:
                logs[pod] = _last_logs(gw, namespace, pod)
            except LogsNotAllowedError as exc:
                logs_note = str(exc)
                break

    warnings = sorted(
        (e for e in gw.list_events(namespace) if e.type == "Warning"),
        key=lambda e: e.count,
        reverse=True,
    )[:10]
    return {
        "namespace": namespace,
        "pods": len(pods),
        "healthy": not findings,
        "findings": [asdict(f) for f in findings],
        "logs": logs,
        "logs_note": logs_note,
        "warning_events": [asdict(e) for e in warnings],
    }


def _last_logs(gw: KubeGateway, namespace: str, pod: str) -> str:
    for previous in (True, False):  # le lancement précédent dit pourquoi le conteneur est mort
        try:
            text = gw.get_logs(namespace, pod, tail=20, previous=previous)
        except LogsNotAllowedError:
            raise
        except OpsError:
            continue
        if text.strip() and not text.startswith(_LOGS_GONE):
            return text
    return ""
