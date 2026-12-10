"""Les quatre écritures d'optimisation. Chacune sait se planifier, s'exécuter et s'inverser."""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from ..errors import InvalidRequestError
from ..guardrails.guard import Plan
from ..kube.gateway import RESTART_ANNOTATION, WORKLOAD_KINDS, KubeGateway
from ..kube.quantity import parse_cpu, parse_memory


def target(args: dict[str, Any]) -> tuple[str, str, str]:
    kind = args.get("kind", "Deployment")
    if kind not in WORKLOAD_KINDS:
        raise InvalidRequestError(f"Type « {kind} » non géré. Types permis : {WORKLOAD_KINDS}.")
    return kind, args["namespace"], args["name"]


def _ref(args: dict[str, Any]) -> dict[str, str]:
    kind, namespace, name = target(args)
    return {"kind": kind, "namespace": namespace, "name": name}


class ScaleWorkload:
    name = "scale_workload"

    def __init__(self, max_replicas: int = 20):
        self.max_replicas = max_replicas

    def plan(self, gw: KubeGateway, args: dict[str, Any]) -> Plan:
        kind, namespace, name = target(args)
        replicas = args["replicas"]
        if not isinstance(replicas, int) or not 0 <= replicas <= self.max_replicas:
            raise InvalidRequestError(f"replicas doit être entre 0 et {self.max_replicas}.")
        current = gw.get_workload(kind, namespace, name)
        if current.replicas == replicas:
            raise InvalidRequestError(f"{kind} « {name} » est déjà à {replicas} réplica(s).")
        gw.patch_workload(kind, namespace, name, self._patch(args), dry_run=True)
        warnings = ["0 réplica : le service sera arrêté."] if replicas == 0 else []
        return Plan(
            summary=f"{kind} {namespace}/{name} : {current.replicas} → {replicas} réplica(s).",
            before={"replicas": current.replicas},
            after={"replicas": replicas},
            warnings=warnings,
            rollback={"tool": self.name, "args": _ref(args) | {"replicas": current.replicas}},
        )

    def execute(self, gw: KubeGateway, args: dict[str, Any]) -> dict[str, Any]:
        kind, namespace, name = target(args)
        gw.patch_workload(kind, namespace, name, self._patch(args))
        return {"replicas": args["replicas"]}

    @staticmethod
    def _patch(args: dict[str, Any]) -> dict[str, Any]:
        return {"spec": {"replicas": args["replicas"]}}


class RestartWorkload:
    """Redémarrage progressif, comme `kubectl rollout restart`."""

    name = "restart_workload"

    def __init__(self, now: Callable[[], datetime] = lambda: datetime.now(UTC)):
        self.now = now

    def plan(self, gw: KubeGateway, args: dict[str, Any]) -> Plan:
        kind, namespace, name = target(args)
        current = gw.get_workload(kind, namespace, name)
        gw.patch_workload(kind, namespace, name, self._patch(), dry_run=True)
        warnings = []
        if current.replicas <= 1:
            warnings.append("Un seul réplica : coupure brève possible pendant le redémarrage.")
        return Plan(
            summary=f"Redémarrage progressif de {kind} {namespace}/{name}.",
            before={"restarted_at": current.restarted_at},
            after={"restarted_at": "à la confirmation"},
            warnings=warnings,
            manual_rollback=(
                "Un redémarrage ne s'annule pas. Si les nouveaux pods échouent : "
                f"kubectl rollout undo {kind.lower()}/{name} -n {namespace}"
            ),
        )

    def execute(self, gw: KubeGateway, args: dict[str, Any]) -> dict[str, Any]:
        kind, namespace, name = target(args)
        patch = self._patch()
        gw.patch_workload(kind, namespace, name, patch)
        return {
            "restarted_at": patch["spec"]["template"]["metadata"]["annotations"][RESTART_ANNOTATION]
        }

    def _patch(self) -> dict[str, Any]:
        stamp = self.now().isoformat(timespec="seconds")
        return {"spec": {"template": {"metadata": {"annotations": {RESTART_ANNOTATION: stamp}}}}}


_RESOURCE_FIELDS = {
    "cpu_request": ("requests", "cpu", parse_cpu),
    "memory_request": ("requests", "memory", parse_memory),
    "cpu_limit": ("limits", "cpu", parse_cpu),
    "memory_limit": ("limits", "memory", parse_memory),
}


class ApplyResources:
    """Change requests/limits d'un conteneur. Champ absent : inchangé. Chaîne vide : retiré."""

    name = "apply_resources"

    def plan(self, gw: KubeGateway, args: dict[str, Any]) -> Plan:
        kind, namespace, name = target(args)
        asked = {f: args[f] for f in _RESOURCE_FIELDS if args.get(f) is not None}
        if not asked:
            raise InvalidRequestError("Aucune valeur à changer.")
        current = gw.get_workload(kind, namespace, name)
        container = next((c for c in current.containers if c.name == args["container"]), None)
        if container is None:
            names = [c.name for c in current.containers]
            raise InvalidRequestError(
                f"Conteneur « {args['container']} » absent. Présents : {names}."
            )

        before = {"requests": dict(container.requests), "limits": dict(container.limits)}
        after = {"requests": dict(container.requests), "limits": dict(container.limits)}
        inverse = {}
        for field, value in asked.items():
            section, key, parse = _RESOURCE_FIELDS[field]
            inverse[field] = before[section].get(key, "")
            if value == "":
                after[section].pop(key, None)
            else:
                parse(value)  # lève si la quantité est illisible
                after[section][key] = value
        if before == after:
            raise InvalidRequestError("Les valeurs demandées sont déjà en place.")
        for key, parse in (("cpu", parse_cpu), ("memory", parse_memory)):
            request, limit = after["requests"].get(key), after["limits"].get(key)
            if request and limit and parse(request) > parse(limit):
                raise InvalidRequestError(
                    f"Request {key} ({request}) supérieure à la limite ({limit})."
                )

        gw.patch_workload(kind, namespace, name, self._patch(args), dry_run=True)
        return Plan(
            summary=f"Ressources du conteneur « {container.name} » de {kind} {namespace}/{name}.",
            before=before,
            after=after,
            warnings=["Les pods sont recréés un par un avec les nouvelles valeurs."],
            rollback={
                "tool": self.name,
                "args": _ref(args) | {"container": container.name} | inverse,
            },
        )

    def execute(self, gw: KubeGateway, args: dict[str, Any]) -> dict[str, Any]:
        kind, namespace, name = target(args)
        gw.patch_workload(kind, namespace, name, self._patch(args))
        return {"container": args["container"]}

    @staticmethod
    def _patch(args: dict[str, Any]) -> dict[str, Any]:
        resources: dict[str, dict[str, str | None]] = {}
        for field, (section, key, _) in _RESOURCE_FIELDS.items():
            value = args.get(field)
            if value is not None:
                resources.setdefault(section, {})[key] = value or None  # None retire la clé
        container = {"name": args["container"], "resources": resources}
        return {"spec": {"template": {"spec": {"containers": [container]}}}}


class MoveToNodePool:
    """Pose (ou retire) un nodeSelector pour déplacer la charge vers un pool de nœuds."""

    name = "move_to_node_pool"

    def plan(self, gw: KubeGateway, args: dict[str, Any]) -> Plan:
        kind, namespace, name = target(args)
        key, value = args.get("label_key", "pool"), args.get("label_value")
        current = gw.get_workload(kind, namespace, name)
        previous = current.node_selector.get(key)
        if previous == value:
            raise InvalidRequestError("La charge est déjà placée ainsi.")

        warnings = []
        if value is not None:
            nodes = [n for n in gw.list_nodes() if n.labels.get(key) == value]
            usable = [n for n in nodes if n.ready and not n.unschedulable]
            if not usable:
                raise InvalidRequestError(
                    f"Aucun nœud prêt ne porte {key}={value} : les pods resteraient en attente."
                )
            warnings += [
                f"Le nœud {n.name} signale {', '.join(n.pressures)}." for n in usable if n.pressures
            ]
        gw.patch_workload(kind, namespace, name, self._patch(args), dry_run=True)
        after = dict(current.node_selector)
        if value is None:
            after.pop(key, None)
        else:
            after[key] = value
        return Plan(
            summary=f"{kind} {namespace}/{name} : nodeSelector {key}={previous} → {value}.",
            before={"node_selector": current.node_selector},
            after={"node_selector": after},
            warnings=warnings + ["Les pods sont recréés sur les nœuds visés."],
            rollback={
                "tool": self.name,
                "args": _ref(args) | {"label_key": key, "label_value": previous},
            },
        )

    def execute(self, gw: KubeGateway, args: dict[str, Any]) -> dict[str, Any]:
        kind, namespace, name = target(args)
        gw.patch_workload(kind, namespace, name, self._patch(args))
        return {"node_selector": {args.get("label_key", "pool"): args.get("label_value")}}

    @staticmethod
    def _patch(args: dict[str, Any]) -> dict[str, Any]:
        selector = {args.get("label_key", "pool"): args.get("label_value")}
        return {"spec": {"template": {"spec": {"nodeSelector": selector}}}}
