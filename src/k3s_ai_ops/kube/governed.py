"""Passerelle gouvernée : toute lecture ou écriture du cluster passe par ici.

Elle entoure la vraie passerelle (ou la fausse) et impose, dans cet ordre :
le périmètre de lecture, le cache court, le nombre d'appels simultanés, puis le
masquage et le bornage des logs. Les modules métier n'ont pas d'autre accès au cluster.
"""

import dataclasses
import threading
from collections.abc import Callable
from typing import Any

from ..config import Settings
from ..errors import BusyError
from ..guardrails.limits import KUBE_REQUESTS, TTLCache, in_read, note_truncation
from ..guardrails.redact import bound_logs, redact
from .gateway import Event, KubeGateway, Node, Pod, SaBinding, Usage, Workload

PING_TTL_SECONDS = 5


class GovernedKube:
    def __init__(
        self, inner: KubeGateway, settings: Settings, clock: Callable[[], float] | None = None
    ):
        self.inner = inner
        self.settings = settings
        self.scope = settings.scope
        kwargs = {"clock": clock} if clock else {}
        self._cache = TTLCache(settings.cache_ttl_seconds, **kwargs)
        self._ping = TTLCache(PING_TTL_SECONDS, **kwargs)
        self._slots = threading.BoundedSemaphore(max(1, settings.kube_max_concurrency))

    # --- mécanique ---------------------------------------------------------------

    def _call[T](self, operation: str, fn: Callable[[], T], key: tuple | None = None) -> T:
        """Appelle la passerelle : cache d'abord (lectures d'outils seulement), puis un
        créneau parmi `kube_max_concurrency`."""
        cached = key is not None and in_read()
        if cached:
            hit, value = self._cache.get((operation, *key))
            if hit:
                KUBE_REQUESTS.labels(operation, "cache").inc()
                return value
        if not self._slots.acquire(timeout=self.settings.kube_timeout_seconds):
            KUBE_REQUESTS.labels(operation, "occupe").inc()
            raise BusyError("Trop d'appels simultanés vers l'API Kubernetes : réessayez.")
        try:
            value = fn()
        except Exception:
            KUBE_REQUESTS.labels(operation, "erreur").inc()
            raise
        finally:
            self._slots.release()
        KUBE_REQUESTS.labels(operation, "api").inc()
        if cached:
            self._cache.put((operation, *key), value)
        return value

    # --- lecture -----------------------------------------------------------------

    def ping(self) -> bool:
        hit, value = self._ping.get("ping")
        if not hit:
            value = self.inner.ping()
            self._ping.put("ping", value)
        return value

    def list_namespaces(self) -> list[str]:
        names = self._call("list_namespaces", self.inner.list_namespaces, ())
        return [n for n in names if self.scope.readable(n)]

    def list_pods(self, namespace: str | None = None) -> list[Pod]:
        if namespace:
            self.scope.check_read(namespace)
            return self._call("list_pods", lambda: self.inner.list_pods(namespace), (namespace,))
        if self.scope.read:  # liste permise : on ne demande que ces namespaces à l'API
            allowed = sorted(n for n in self.scope.read if self.scope.readable(n))
            return [p for n in allowed for p in self.list_pods(n)]
        pods = self._call("list_pods", lambda: self.inner.list_pods(None), (None,))
        return [p for p in pods if self.scope.readable(p.namespace)]

    def list_nodes(self) -> list[Node]:
        return self._call("list_nodes", self.inner.list_nodes, ())

    def get_logs(
        self,
        namespace: str,
        pod: str,
        container: str | None = None,
        tail: int = 50,
        previous: bool = False,
        limit_bytes: int | None = None,
    ) -> str:
        self.scope.check_logs(namespace)
        s = self.settings
        tail = max(1, min(tail, s.log_max_lines))
        # L'API borne ce qu'elle envoie ; on garde ensuite la fin, puis on masque.
        raw = self._call(
            "get_logs",
            lambda: self.inner.get_logs(
                namespace, pod, container, tail, previous, limit_bytes=s.log_max_bytes * 8
            ),
        )
        text, cut = bound_logs(raw, tail, s.log_max_bytes)
        if cut:
            note_truncation(f"logs de {pod} : seule la fin est rendue ({s.log_max_bytes} octets)")
        return redact(text)[0]

    def list_events(self, namespace: str) -> list[Event]:
        self.scope.check_read(namespace)
        events = self._call("list_events", lambda: self.inner.list_events(namespace), (namespace,))
        return [dataclasses.replace(e, message=redact(e.message)[0]) for e in events]

    def list_workloads(self, namespace: str) -> list[Workload]:
        self.scope.check_read(namespace)
        return self._call(
            "list_workloads", lambda: self.inner.list_workloads(namespace), (namespace,)
        )

    def get_workload(self, kind: str, namespace: str, name: str) -> Workload:
        self.scope.check_read(namespace)
        return self._call("get_workload", lambda: self.inner.get_workload(kind, namespace, name))

    def usage(self, namespace: str) -> list[Usage]:
        self.scope.check_read(namespace)
        return self._call("usage", lambda: self.inner.usage(namespace), (namespace,))

    def list_network_policies(self, namespace: str) -> list[dict[str, Any]]:
        self.scope.check_read(namespace)
        return self._call(
            "list_network_policies",
            lambda: self.inner.list_network_policies(namespace),
            (namespace,),
        )

    def list_sa_bindings(self) -> list[SaBinding]:
        bindings = self._call("list_sa_bindings", self.inner.list_sa_bindings, ())
        return [b for b in bindings if self.scope.readable(b.namespace)]

    # --- écriture ----------------------------------------------------------------

    def patch_workload(
        self, kind: str, namespace: str, name: str, patch: dict[str, Any], dry_run: bool = False
    ) -> None:
        self.scope.check_read(namespace)
        self._call(
            "patch_workload",
            lambda: self.inner.patch_workload(kind, namespace, name, patch, dry_run=dry_run),
        )
        if not dry_run:
            self._cache.clear()

    def apply_network_policy(
        self, namespace: str, manifest: dict[str, Any], dry_run: bool = False
    ) -> str:
        self.scope.check_read(namespace)
        outcome = self._call(
            "apply_network_policy",
            lambda: self.inner.apply_network_policy(namespace, manifest, dry_run=dry_run),
        )
        if not dry_run:
            self._cache.clear()
        return outcome
