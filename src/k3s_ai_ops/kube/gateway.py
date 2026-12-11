"""Interface unique vers le cluster.

Tous les modules passent par KubeGateway. Deux implémentations : `RealKube`
(client Kubernetes officiel) et `FakeKube` (cluster en mémoire pour les tests
et la démo hors cluster). Aucune méthode ne lit de Secret ni ne supprime d'objet.
"""

from dataclasses import dataclass, field
from typing import Any, Protocol

WORKLOAD_KINDS = ("Deployment", "StatefulSet")
RESTART_ANNOTATION = "kubectl.kubernetes.io/restartedAt"


@dataclass
class Container:
    name: str
    image: str
    requests: dict[str, str] = field(default_factory=dict)
    limits: dict[str, str] = field(default_factory=dict)
    privileged: bool = False
    run_as_user: int | None = None
    run_as_non_root: bool | None = None
    # État d'exécution, renseigné pour les conteneurs d'un pod.
    ready: bool = True
    restart_count: int = 0
    waiting_reason: str | None = None
    terminated_reason: str | None = None
    last_terminated_reason: str | None = None


@dataclass
class Pod:
    namespace: str
    name: str
    phase: str
    node: str | None = None
    containers: list[Container] = field(default_factory=list)
    workload_kind: str | None = None
    workload_name: str | None = None
    service_account: str = "default"
    unschedulable_message: str | None = None
    host_network: bool = False
    run_as_user: int | None = None
    run_as_non_root: bool | None = None


@dataclass
class Node:
    name: str
    ready: bool = True
    pressures: list[str] = field(default_factory=list)
    labels: dict[str, str] = field(default_factory=dict)
    unschedulable: bool = False
    cpu_allocatable: str = ""
    memory_allocatable: str = ""


@dataclass
class Event:
    namespace: str
    type: str
    reason: str
    message: str
    object: str
    count: int = 1
    last_seen: str = ""


@dataclass
class Workload:
    kind: str
    namespace: str
    name: str
    replicas: int
    ready_replicas: int
    containers: list[Container] = field(default_factory=list)
    node_selector: dict[str, str] = field(default_factory=dict)
    restarted_at: str | None = None


@dataclass
class Usage:
    """Consommation observée d'un conteneur."""

    namespace: str
    pod: str
    container: str
    cpu_millicores: int
    memory_bytes: int
    source: str = "metrics-server"  # ou "prometheus-p95-7j"


@dataclass
class SaBinding:
    """Droits donnés à un ServiceAccount par un (Cluster)RoleBinding."""

    namespace: str
    service_account: str
    role: str
    cluster_wide: bool
    rules: list[dict[str, Any]] = field(default_factory=list)


class KubeGateway(Protocol):
    def ping(self) -> bool:
        """Vrai si l'API Kubernetes répond."""

    def list_namespaces(self) -> list[str]: ...
    def list_pods(self, namespace: str | None = None) -> list[Pod]: ...
    def list_nodes(self) -> list[Node]: ...
    def get_logs(
        self,
        namespace: str,
        pod: str,
        container: str | None = None,
        tail: int = 50,
        previous: bool = False,
        limit_bytes: int | None = None,
    ) -> str: ...
    def list_events(self, namespace: str) -> list[Event]: ...
    def list_workloads(self, namespace: str) -> list[Workload]: ...
    def get_workload(self, kind: str, namespace: str, name: str) -> Workload: ...
    def usage(self, namespace: str) -> list[Usage]: ...
    def list_network_policies(self, namespace: str) -> list[dict[str, Any]]: ...
    def list_sa_bindings(self) -> list[SaBinding]: ...

    # Les deux seules écritures. `dry_run=True` : validé par le serveur, rien n'est gardé.
    def patch_workload(
        self, kind: str, namespace: str, name: str, patch: dict[str, Any], dry_run: bool = False
    ) -> None: ...
    def apply_network_policy(
        self, namespace: str, manifest: dict[str, Any], dry_run: bool = False
    ) -> str: ...
