"""Passerelle vers un vrai cluster, par le client Kubernetes officiel."""

import functools
from collections.abc import Callable
from typing import Any

import urllib3
from kubernetes import client, config
from kubernetes.client.exceptions import ApiException

from ..errors import ApiUnavailableError, InvalidRequestError, NotFoundError, OpsError
from ..guardrails.limits import note_truncation
from .gateway import WORKLOAD_KINDS, Container, Event, Node, Pod, SaBinding, Usage, Workload
from .prometheus import p95_usage

_PRESSURES = ("MemoryPressure", "DiskPressure", "PIDPressure")
_STRATEGIC = "application/strategic-merge-patch+json"
_MERGE = "application/merge-patch+json"


def _translate[**P, T](fn: Callable[P, T]) -> Callable[P, T]:
    """Traduit les erreurs de l'API Kubernetes en erreurs métier."""

    @functools.wraps(fn)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
        try:
            return fn(*args, **kwargs)
        except ApiException as exc:
            if exc.status == 404:
                raise NotFoundError("Objet introuvable dans le cluster.") from exc
            if exc.status == 403:
                raise OpsError("Refusé par le RBAC du cluster : droit non accordé.") from exc
            raise InvalidRequestError(
                f"Refus de l'API Kubernetes ({exc.status} {exc.reason})."
            ) from exc
        except (urllib3.exceptions.HTTPError, OSError) as exc:
            raise ApiUnavailableError(
                "L'API Kubernetes n'a pas répondu dans le délai (KUBE_TIMEOUT_SECONDS)."
            ) from exc

    return wrapper


class RealKube:
    """Chaque appel porte un délai ; chaque liste est lue par pages et plafonnée."""

    def __init__(
        self,
        prometheus_url: str = "",
        timeout: float = 10,
        page_size: int = 100,
        max_objects: int = 1000,
        max_connections: int = 4,
    ) -> None:
        try:
            config.load_incluster_config()
        except config.ConfigException:
            config.load_kube_config()
        configuration = client.Configuration.get_default_copy()
        configuration.retries = 1  # pas de rafale de relances sur une API déjà lente
        configuration.connection_pool_maxsize = max_connections
        self.api = client.ApiClient(configuration)
        self.core = client.CoreV1Api(self.api)
        self.apps = client.AppsV1Api(self.api)
        self.net = client.NetworkingV1Api(self.api)
        self.rbac = client.RbacAuthorizationV1Api(self.api)
        self.custom = client.CustomObjectsApi(self.api)
        self.version = client.VersionApi(self.api)
        self.prometheus_url = prometheus_url
        self.timeout = timeout
        self.page_size = page_size
        self.max_objects = max_objects

    def _list(self, what: str, call: Callable[..., Any], *args: Any) -> list[Any]:
        """Lit une liste par pages (`limit`/`continue`) et s'arrête à `max_objects`."""
        items: list[Any] = []
        token = None
        while True:
            page = call(
                *args,
                limit=min(self.page_size, self.max_objects - len(items)),
                _continue=token,
                _request_timeout=self.timeout,
            )
            items.extend(page.items)
            token = page.metadata._continue if page.metadata else None
            if not token:
                return items
            if len(items) >= self.max_objects:
                note_truncation(
                    f"{what} : lecture arrêtée à {len(items)} objets (KUBE_MAX_OBJECTS)"
                )
                return items

    def ping(self) -> bool:
        try:
            self.version.get_code(_request_timeout=min(self.timeout, 3))
        except Exception:  # noqa: BLE001 — toute panne veut dire « pas prêt »
            return False
        return True

    # --- lecture -----------------------------------------------------------------

    @_translate
    def list_namespaces(self) -> list[str]:
        return [ns.metadata.name for ns in self._list("namespaces", self.core.list_namespace)]

    @_translate
    def list_pods(self, namespace: str | None = None) -> list[Pod]:
        items = (
            self._list("pods", self.core.list_namespaced_pod, namespace)
            if namespace
            else self._list("pods", self.core.list_pod_for_all_namespaces)
        )
        return [_pod(p) for p in items]

    @_translate
    def list_nodes(self) -> list[Node]:
        nodes = []
        for n in self._list("nœuds", self.core.list_node):
            conditions = {c.type: c.status for c in n.status.conditions or []}
            allocatable = n.status.allocatable or {}
            nodes.append(
                Node(
                    name=n.metadata.name,
                    ready=conditions.get("Ready") == "True",
                    pressures=[p for p in _PRESSURES if conditions.get(p) == "True"],
                    labels=dict(n.metadata.labels or {}),
                    unschedulable=bool(n.spec.unschedulable),
                    cpu_allocatable=allocatable.get("cpu", ""),
                    memory_allocatable=allocatable.get("memory", ""),
                )
            )
        return nodes

    @_translate
    def get_logs(
        self,
        namespace: str,
        pod: str,
        container: str | None = None,
        tail: int = 50,
        previous: bool = False,
        limit_bytes: int | None = None,
    ) -> str:
        kwargs: dict[str, Any] = {"tail_lines": tail, "previous": previous}
        if container:
            kwargs["container"] = container
        if limit_bytes:
            kwargs["limit_bytes"] = limit_bytes
        return self.core.read_namespaced_pod_log(
            pod, namespace, _request_timeout=self.timeout, **kwargs
        )

    @_translate
    def list_events(self, namespace: str) -> list[Event]:
        return [
            Event(
                namespace=namespace,
                type=e.type or "",
                reason=e.reason or "",
                message=e.message or "",
                object=f"{e.involved_object.kind}/{e.involved_object.name}",
                count=e.count or 1,
                last_seen=str(e.last_timestamp or e.event_time or ""),
            )
            for e in self._list("événements", self.core.list_namespaced_event, namespace)
        ]

    @_translate
    def list_workloads(self, namespace: str) -> list[Workload]:
        return [
            _workload("Deployment", d)
            for d in self._list("deployments", self.apps.list_namespaced_deployment, namespace)
        ] + [
            _workload("StatefulSet", s)
            for s in self._list("statefulsets", self.apps.list_namespaced_stateful_set, namespace)
        ]

    @_translate
    def get_workload(self, kind: str, namespace: str, name: str) -> Workload:
        _check_kind(kind)
        read = (
            self.apps.read_namespaced_deployment
            if kind == "Deployment"
            else self.apps.read_namespaced_stateful_set
        )
        return _workload(kind, read(name, namespace, _request_timeout=self.timeout))

    @_translate
    def usage(self, namespace: str) -> list[Usage]:
        if self.prometheus_url:
            return p95_usage(self.prometheus_url, namespace)
        from .quantity import parse_cpu, parse_memory

        raw = self.custom.list_namespaced_custom_object(
            "metrics.k8s.io", "v1beta1", namespace, "pods", _request_timeout=self.timeout
        )
        return [
            Usage(
                namespace,
                item["metadata"]["name"],
                c["name"],
                parse_cpu(c["usage"]["cpu"]),
                parse_memory(c["usage"]["memory"]),
            )
            for item in raw.get("items", [])
            for c in item.get("containers", [])
        ]

    @_translate
    def list_network_policies(self, namespace: str) -> list[dict[str, Any]]:
        return [
            {"name": p.metadata.name, "spec": self.api.sanitize_for_serialization(p.spec)}
            for p in self._list(
                "networkpolicies", self.net.list_namespaced_network_policy, namespace
            )
        ]

    @_translate
    def list_sa_bindings(self) -> list[SaBinding]:
        # Quatre listes paginées, plutôt qu'une lecture par rôle référencé.
        rules: dict[tuple[str, str], list[dict[str, Any]]] = {}
        roles = [
            ("ClusterRole", r) for r in self._list("clusterroles", self.rbac.list_cluster_role)
        ]
        roles += [("Role", r) for r in self._list("roles", self.rbac.list_role_for_all_namespaces)]
        for kind, role in roles:
            scope = "" if kind == "ClusterRole" else role.metadata.namespace
            rules[(kind, f"{scope}/{role.metadata.name}")] = [
                {
                    "apiGroups": r.api_groups or [],
                    "resources": r.resources or [],
                    "verbs": r.verbs or [],
                }
                for r in role.rules or []
            ]

        bindings = []
        cluster = [
            (b, True)
            for b in self._list("clusterrolebindings", self.rbac.list_cluster_role_binding)
        ]
        local = [
            (b, False)
            for b in self._list("rolebindings", self.rbac.list_role_binding_for_all_namespaces)
        ]
        for binding, cluster_wide in cluster + local:
            ref = binding.role_ref
            scope = "" if ref.kind == "ClusterRole" else binding.metadata.namespace or ""
            for subject in binding.subjects or []:
                if subject.kind != "ServiceAccount":
                    continue
                bindings.append(
                    SaBinding(
                        namespace=subject.namespace or binding.metadata.namespace or "",
                        service_account=subject.name,
                        role=ref.name,
                        cluster_wide=cluster_wide,
                        rules=rules.get((ref.kind, f"{scope}/{ref.name}"), []),
                    )
                )
        return bindings

    # --- écriture ----------------------------------------------------------------

    @_translate
    def patch_workload(
        self, kind: str, namespace: str, name: str, patch: dict[str, Any], dry_run: bool = False
    ) -> None:
        _check_kind(kind)
        call = (
            self.apps.patch_namespaced_deployment
            if kind == "Deployment"
            else self.apps.patch_namespaced_stateful_set
        )
        call(
            name,
            namespace,
            patch,
            _content_type=_STRATEGIC,
            _request_timeout=self.timeout,
            **_dry(dry_run),
        )

    @_translate
    def apply_network_policy(
        self, namespace: str, manifest: dict[str, Any], dry_run: bool = False
    ) -> str:
        name = manifest["metadata"]["name"]
        existing = {
            p.metadata.name
            for p in self._list(
                "networkpolicies", self.net.list_namespaced_network_policy, namespace
            )
        }
        if name in existing:
            # Fusion JSON : une clé absente garderait l'ancienne valeur, null la retire.
            self.net.patch_namespaced_network_policy(
                name,
                namespace,
                {"spec": {"ingress": None, "egress": None} | manifest["spec"]},
                _content_type=_MERGE,
                _request_timeout=self.timeout,
                **_dry(dry_run),
            )
            return "updated"
        self.net.create_namespaced_network_policy(
            namespace, manifest, _request_timeout=self.timeout, **_dry(dry_run)
        )
        return "created"


def _dry(dry_run: bool) -> dict[str, str]:
    return {"dry_run": "All"} if dry_run else {}


def _check_kind(kind: str) -> None:
    if kind not in WORKLOAD_KINDS:
        raise InvalidRequestError(f"Type « {kind} » non géré. Types permis : {WORKLOAD_KINDS}.")


def _container(spec: Any) -> Container:
    resources = spec.resources
    sc = spec.security_context
    return Container(
        name=spec.name,
        image=spec.image or "",
        requests=dict((resources.requests if resources else None) or {}),
        limits=dict((resources.limits if resources else None) or {}),
        privileged=bool(sc and sc.privileged),
        run_as_user=sc.run_as_user if sc else None,
        run_as_non_root=sc.run_as_non_root if sc else None,
    )


def _pod(p: Any) -> Pod:
    statuses = {s.name: s for s in p.status.container_statuses or []}
    containers = []
    for spec in p.spec.containers:
        c = _container(spec)
        s = statuses.get(spec.name)
        if s is not None:
            c.ready = bool(s.ready)
            c.restart_count = s.restart_count or 0
            c.waiting_reason = s.state.waiting.reason if s.state and s.state.waiting else None
            c.terminated_reason = (
                s.state.terminated.reason if s.state and s.state.terminated else None
            )
            c.last_terminated_reason = (
                s.last_state.terminated.reason if s.last_state and s.last_state.terminated else None
            )
        else:
            c.ready = False
        containers.append(c)

    unschedulable = next(
        (
            c.message
            for c in p.status.conditions or []
            if c.type == "PodScheduled" and c.status == "False" and c.reason == "Unschedulable"
        ),
        None,
    )
    kind, name = None, None
    if p.metadata.owner_references:
        owner = p.metadata.owner_references[0]
        kind, name = owner.kind, owner.name
        if kind == "ReplicaSet":  # un ReplicaSet « api-5d9c7b6f4 » appartient au Deployment « api »
            kind, name = "Deployment", name.rsplit("-", 1)[0]
    psc = p.spec.security_context
    return Pod(
        namespace=p.metadata.namespace,
        name=p.metadata.name,
        phase=p.status.phase or "",
        node=p.spec.node_name,
        containers=containers,
        workload_kind=kind,
        workload_name=name,
        service_account=p.spec.service_account_name or "default",
        unschedulable_message=unschedulable,
        host_network=bool(p.spec.host_network),
        run_as_user=psc.run_as_user if psc else None,
        run_as_non_root=psc.run_as_non_root if psc else None,
    )


def _workload(kind: str, w: Any) -> Workload:
    template = w.spec.template
    annotations = template.metadata.annotations or {} if template.metadata else {}
    return Workload(
        kind=kind,
        namespace=w.metadata.namespace,
        name=w.metadata.name,
        replicas=w.spec.replicas or 0,
        ready_replicas=w.status.ready_replicas or 0,
        containers=[_container(c) for c in template.spec.containers],
        node_selector=dict(template.spec.node_selector or {}),
        restarted_at=annotations.get("kubectl.kubernetes.io/restartedAt"),
    )
