"""Cluster en mémoire : mêmes règles que le vrai, sans réseau.

Sert aux tests unitaires et à la démo hors cluster (`KUBE_MODE=fake`).
"""

import copy
from typing import Any

from ..errors import NotFoundError
from .gateway import RESTART_ANNOTATION, Container, Event, Node, Pod, SaBinding, Usage, Workload


class FakeKube:
    def __init__(self) -> None:
        self.namespaces: list[str] = []
        self.pods: list[Pod] = []
        self.nodes: list[Node] = []
        self.events: list[Event] = []
        self.workloads: list[Workload] = []
        self.usages: list[Usage] = []
        self.logs: dict[tuple[str, str], str] = {}
        self.network_policies: dict[str, dict[str, dict[str, Any]]] = {}
        self.sa_bindings: list[SaBinding] = []
        self.writes: list[tuple[str, str, str]] = []  # écritures réellement faites

    # --- lecture -----------------------------------------------------------------

    def ping(self) -> bool:
        return True

    def list_namespaces(self) -> list[str]:
        return list(self.namespaces)

    def list_pods(self, namespace: str | None = None) -> list[Pod]:
        return [p for p in self.pods if namespace is None or p.namespace == namespace]

    def list_nodes(self) -> list[Node]:
        return list(self.nodes)

    def get_logs(
        self,
        namespace: str,
        pod: str,
        container: str | None = None,
        tail: int = 50,
        previous: bool = False,
        limit_bytes: int | None = None,
    ) -> str:
        if (namespace, pod) not in self.logs:
            raise NotFoundError(f"Pod « {namespace}/{pod} » introuvable.")
        return "\n".join(self.logs[(namespace, pod)].splitlines()[-tail:])

    def list_events(self, namespace: str) -> list[Event]:
        return [e for e in self.events if e.namespace == namespace]

    def list_workloads(self, namespace: str) -> list[Workload]:
        return [copy.deepcopy(w) for w in self.workloads if w.namespace == namespace]

    def get_workload(self, kind: str, namespace: str, name: str) -> Workload:
        return copy.deepcopy(self._find(kind, namespace, name))

    def usage(self, namespace: str) -> list[Usage]:
        return [u for u in self.usages if u.namespace == namespace]

    def list_network_policies(self, namespace: str) -> list[dict[str, Any]]:
        return [
            {"name": name, "spec": copy.deepcopy(spec)}
            for name, spec in self.network_policies.get(namespace, {}).items()
        ]

    def list_sa_bindings(self) -> list[SaBinding]:
        return list(self.sa_bindings)

    # --- écriture ----------------------------------------------------------------

    def patch_workload(
        self, kind: str, namespace: str, name: str, patch: dict[str, Any], dry_run: bool = False
    ) -> None:
        workload = self._find(kind, namespace, name)
        if dry_run:
            return
        spec = patch.get("spec", {})
        if "replicas" in spec:
            workload.replicas = spec["replicas"]
            workload.ready_replicas = min(workload.ready_replicas, workload.replicas)
        template = spec.get("template", {})
        annotations = template.get("metadata", {}).get("annotations", {})
        if RESTART_ANNOTATION in annotations:
            workload.restarted_at = annotations[RESTART_ANNOTATION]
        pod_spec = template.get("spec", {})
        _merge(workload.node_selector, pod_spec.get("nodeSelector", {}))
        for patched in pod_spec.get("containers", []):
            container = next(c for c in workload.containers if c.name == patched["name"])
            resources = patched.get("resources", {})
            _merge(container.requests, resources.get("requests", {}))
            _merge(container.limits, resources.get("limits", {}))
        self.writes.append(("patch_workload", namespace, name))

    def apply_network_policy(
        self, namespace: str, manifest: dict[str, Any], dry_run: bool = False
    ) -> str:
        name = manifest["metadata"]["name"]
        existing = self.network_policies.setdefault(namespace, {})
        outcome = "updated" if name in existing else "created"
        if not dry_run:
            existing[name] = copy.deepcopy(manifest["spec"])
            self.writes.append(("apply_network_policy", namespace, name))
        return outcome

    def _find(self, kind: str, namespace: str, name: str) -> Workload:
        for w in self.workloads:
            if (w.kind, w.namespace, w.name) == (kind, namespace, name):
                return w
        raise NotFoundError(f"{kind} « {namespace}/{name} » introuvable.")


def _merge(target: dict[str, str], patch: dict[str, str | None]) -> None:
    """Fusion à la Kubernetes : une valeur nulle retire la clé."""
    for key, value in patch.items():
        if value is None:
            target.pop(key, None)
        else:
            target[key] = value


def demo_cluster() -> FakeKube:
    """Un namespace `demo` avec une charge saine et quatre charges à problème."""
    k = FakeKube()
    k.namespaces = ["default", "demo", "kube-system"]
    k.nodes = [
        Node(
            "k3d-demo-server-0",
            labels={"pool": "general"},
            cpu_allocatable="4",
            memory_allocatable="8Gi",
        ),
        Node(
            "k3d-demo-agent-0",
            labels={"pool": "general"},
            cpu_allocatable="4",
            memory_allocatable="8Gi",
        ),
        Node(
            "k3d-demo-agent-1",
            labels={"pool": "batch"},
            pressures=["MemoryPressure"],
            cpu_allocatable="4",
            memory_allocatable="8Gi",
        ),
    ]

    def add(
        name: str,
        container: Container,
        *,
        replicas: int = 1,
        ready: int = 1,
        phase: str = "Running",
        unschedulable: str | None = None,
        service_account: str = "default",
    ) -> None:
        spec = Container(
            container.name,
            container.image,
            dict(container.requests),
            dict(container.limits),
            container.privileged,
            container.run_as_user,
            container.run_as_non_root,
        )
        k.workloads.append(Workload("Deployment", "demo", name, replicas, ready, [spec]))
        for i in range(replicas):
            k.pods.append(
                Pod(
                    "demo",
                    f"{name}-5d9c7b6f4-{'abcde'[i] * 5}",
                    phase,
                    node=None if unschedulable else k.nodes[i % 2].name,
                    containers=[copy.deepcopy(container)],
                    workload_kind="Deployment",
                    workload_name=name,
                    service_account=service_account,
                    unschedulable_message=unschedulable,
                )
            )

    # Saine, mais réservations dix fois trop larges.
    add(
        "api",
        Container(
            "api",
            "nginx:1.27.3",
            {"cpu": "500m", "memory": "512Mi"},
            {"memory": "1Gi"},
            run_as_non_root=True,
        ),
        replicas=2,
        ready=2,
    )
    # Plante au démarrage.
    add(
        "crashy",
        Container(
            "app",
            "busybox:1.36",
            {"cpu": "10m", "memory": "16Mi"},
            run_as_non_root=True,
            ready=False,
            restart_count=7,
            waiting_reason="CrashLoopBackOff",
            last_terminated_reason="Error",
        ),
        ready=0,
    )
    # Dépasse sa limite mémoire.
    add(
        "leaky",
        Container(
            "app",
            "busybox:1.36",
            {"cpu": "10m", "memory": "16Mi"},
            {"memory": "32Mi"},
            run_as_non_root=True,
            ready=False,
            restart_count=4,
            waiting_reason="CrashLoopBackOff",
            last_terminated_reason="OOMKilled",
        ),
        ready=0,
    )
    # Demande plus de mémoire qu'aucun nœud n'en a.
    add(
        "greedy",
        Container(
            "app",
            "busybox:1.36",
            {"cpu": "10m", "memory": "64Gi"},
            run_as_non_root=True,
            ready=False,
        ),
        ready=0,
        phase="Pending",
        unschedulable="0/3 nodes are available: 3 Insufficient memory.",
    )
    # Fonctionne, mais cumule les défauts de sécurité.
    add("legacy", Container("web", "nginx:latest", privileged=True), service_account="legacy-admin")

    k.usages = [
        Usage("demo", "api-5d9c7b6f4-aaaaa", "api", 35, 48 * 2**20),
        Usage("demo", "api-5d9c7b6f4-bbbbb", "api", 42, 52 * 2**20),
        Usage("demo", "legacy-5d9c7b6f4-aaaaa", "web", 5, 20 * 2**20),
    ]
    k.logs = {
        ("demo", "crashy-5d9c7b6f4-aaaaa"): "Démarrage…\nErreur : variable DATABASE_URL absente\n",
        ("demo", "leaky-5d9c7b6f4-aaaaa"): "Chargement du cache en mémoire…\n",
        ("demo", "api-5d9c7b6f4-aaaaa"): "GET /healthz 200\n",
    }
    k.events = [
        Event(
            "demo",
            "Warning",
            "BackOff",
            "Back-off restarting failed container app",
            "Pod/crashy-5d9c7b6f4-aaaaa",
            42,
        ),
        Event(
            "demo",
            "Warning",
            "FailedScheduling",
            "0/3 nodes are available: 3 Insufficient memory.",
            "Pod/greedy-5d9c7b6f4-aaaaa",
            12,
        ),
        Event(
            "demo", "Normal", "Pulled", "Container image already present", "Pod/api-5d9c7b6f4-aaaaa"
        ),
    ]
    k.sa_bindings = [
        SaBinding(
            "demo",
            "legacy-admin",
            "cluster-admin",
            True,
            [{"apiGroups": ["*"], "resources": ["*"], "verbs": ["*"]}],
        ),
    ]
    return k
