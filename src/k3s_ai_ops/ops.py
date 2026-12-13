"""Les outils, côté métier. Chaque méthode correspond à un nom de la liste blanche
et passe par le garde (liste blanche, confirmation, dry-run, audit)."""

from dataclasses import asdict
from typing import Any, TextIO

from .config import Settings
from .diagnostic.detectors import diagnose
from .guardrails.audit import AuditLog
from .guardrails.confirmation import ConfirmationStore
from .guardrails.guard import Guard
from .kube.gateway import KubeGateway
from .kube.governed import GovernedKube
from .optimization.actions import ApplyResources, MoveToNodePool, RestartWorkload, ScaleWorkload
from .optimization.recommend import recommend
from .security import gatekeeper, netpol, posture


class Ops:
    def __init__(self, settings: Settings, gw: KubeGateway, audit_stream: TextIO | None = None):
        self.settings = settings
        # Les modules métier ne voient que la passerelle gouvernée : périmètre, cache,
        # concurrence, masquage des logs.
        self.gw = GovernedKube(gw, settings)
        self.audit = AuditLog(settings.audit_log_path, settings.actor, audit_stream)
        self.guard = Guard(
            settings, self.gw, self.audit, ConfirmationStore(settings.confirmation_ttl_seconds)
        )
        for action in (
            ScaleWorkload(settings.max_replicas),
            RestartWorkload(),
            ApplyResources(),
            MoveToNodePool(),
            netpol.ApplyNetworkPolicy(),
        ):
            self.guard.register(action)

    # --- lecture -----------------------------------------------------------------

    def list_pods(self, namespace: str | None = None) -> dict[str, Any]:
        return self.guard.read(
            "list_pods",
            {"namespace": namespace},
            lambda: {"pods": [asdict(p) for p in self.gw.list_pods(namespace)]},
        )

    def list_nodes(self) -> dict[str, Any]:
        return self.guard.read(
            "list_nodes", {}, lambda: {"nodes": [asdict(n) for n in self.gw.list_nodes()]}
        )

    def list_namespaces(self) -> dict[str, Any]:
        return self.guard.read(
            "list_namespaces", {}, lambda: {"namespaces": self.gw.list_namespaces()}
        )

    def get_logs(
        self,
        namespace: str,
        pod: str,
        container: str | None = None,
        tail: int = 50,
        previous: bool = False,
    ) -> dict[str, Any]:
        args = {
            "namespace": namespace,
            "pod": pod,
            "container": container,
            "tail": tail,
            "previous": previous,
        }
        tail = max(1, min(tail, self.settings.log_max_lines))
        return self.guard.read(
            "get_logs",
            args,
            lambda: {"logs": self.gw.get_logs(namespace, pod, container, tail, previous)},
        )

    def get_events(self, namespace: str) -> dict[str, Any]:
        return self.guard.read(
            "get_events",
            {"namespace": namespace},
            lambda: {"events": [asdict(e) for e in self.gw.list_events(namespace)]},
        )

    def diagnose_namespace(self, namespace: str) -> dict[str, Any]:
        return self.guard.read(
            "diagnose_namespace", {"namespace": namespace}, lambda: diagnose(self.gw, namespace)
        )

    def recommend_resources(self, namespace: str) -> dict[str, Any]:
        return self.guard.read(
            "recommend_resources",
            {"namespace": namespace},
            lambda: {"recommendations": recommend(self.gw, namespace)},
        )

    def audit_security(self, namespace: str | None = None) -> dict[str, Any]:
        return self.guard.read(
            "audit_security", {"namespace": namespace}, lambda: posture.audit(self.gw, namespace)
        )

    def generate_network_policy(
        self, namespace: str, mode: str = netpol.DENY, deny_egress: bool = False
    ) -> dict[str, Any]:
        args = {"namespace": namespace, "mode": mode, "deny_egress": deny_egress}
        return self.guard.read(
            "generate_network_policy",
            args,
            lambda: {"yaml": netpol.to_yaml(netpol.build_policy(namespace, mode, deny_egress))},
        )

    def generate_gatekeeper_policies(
        self, namespaces: list[str] | None = None, enforcement: str = "dryrun"
    ) -> dict[str, Any]:
        args = {"namespaces": namespaces, "enforcement": enforcement}
        return self.guard.read(
            "generate_gatekeeper_policies",
            args,
            lambda: {"yaml": gatekeeper.to_yaml(gatekeeper.build(namespaces, enforcement))},
        )

    def read_audit_log(self, limit: int = 20) -> dict[str, Any]:
        limit = max(1, min(limit, 200))
        return self.guard.read(
            "read_audit_log", {"limit": limit}, lambda: {"entries": self.audit.read(limit)}
        )

    # --- écriture : chaque appel rend un plan et un jeton, jamais une exécution --------

    def scale_workload(
        self, namespace: str, name: str, replicas: int, kind: str = "Deployment"
    ) -> dict[str, Any]:
        return self.guard.plan_write(
            "scale_workload",
            {"namespace": namespace, "name": name, "kind": kind, "replicas": replicas},
        )

    def restart_workload(
        self, namespace: str, name: str, kind: str = "Deployment"
    ) -> dict[str, Any]:
        return self.guard.plan_write(
            "restart_workload", {"namespace": namespace, "name": name, "kind": kind}
        )

    def apply_resources(
        self,
        namespace: str,
        name: str,
        container: str,
        cpu_request: str | None = None,
        memory_request: str | None = None,
        cpu_limit: str | None = None,
        memory_limit: str | None = None,
        kind: str = "Deployment",
    ) -> dict[str, Any]:
        args = {
            "namespace": namespace,
            "name": name,
            "kind": kind,
            "container": container,
            "cpu_request": cpu_request,
            "memory_request": memory_request,
            "cpu_limit": cpu_limit,
            "memory_limit": memory_limit,
        }
        return self.guard.plan_write(
            "apply_resources", {k: v for k, v in args.items() if v is not None}
        )

    def move_to_node_pool(
        self,
        namespace: str,
        name: str,
        label_value: str | None,
        label_key: str = "pool",
        kind: str = "Deployment",
    ) -> dict[str, Any]:
        return self.guard.plan_write(
            "move_to_node_pool",
            {
                "namespace": namespace,
                "name": name,
                "kind": kind,
                "label_key": label_key,
                "label_value": label_value,
            },
        )

    def apply_network_policy(
        self, namespace: str, mode: str = netpol.DENY, deny_egress: bool = False
    ) -> dict[str, Any]:
        return self.guard.plan_write(
            "apply_network_policy",
            {"namespace": namespace, "mode": mode, "deny_egress": deny_egress},
        )

    def rollback_action(self, audit_id: str) -> dict[str, Any]:
        return self.guard.plan_rollback(audit_id)

    # --- confirmation ------------------------------------------------------------

    def confirm_action(self, token: str) -> dict[str, Any]:
        return self.guard.confirm(token)


def build_ops(settings: Settings, audit_stream: TextIO | None = None) -> Ops:
    if settings.kube_mode == "fake":
        from .kube.fake import demo_cluster

        return Ops(settings, demo_cluster(), audit_stream)
    from .kube.real import RealKube

    kube = RealKube(
        settings.prometheus_url,
        timeout=settings.kube_timeout_seconds,
        page_size=settings.kube_page_size,
        max_objects=settings.kube_max_objects,
        max_connections=settings.kube_max_concurrency,
    )
    return Ops(settings, kube, audit_stream)
