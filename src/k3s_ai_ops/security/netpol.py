"""NetworkPolicy par défaut : génération (lecture) et application (écriture confirmée).

L'agent ne peut pas appliquer un manifeste libre : seulement cette politique,
dans l'un de ses deux modes.
"""

from typing import Any

import yaml

from ..errors import InvalidRequestError
from ..guardrails.guard import Plan
from ..kube.gateway import KubeGateway

POLICY_NAME = "k3s-ai-ops-default"
DENY = "default-deny"
ALLOW = "allow-all"  # neutralise la politique sans la supprimer : c'est le retour arrière
_DNS = {"ports": [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}]}
_SAME_NAMESPACE = [{"podSelector": {}}]


def build_policy(namespace: str, mode: str = DENY, deny_egress: bool = False) -> dict[str, Any]:
    if mode == ALLOW:
        spec: dict[str, Any] = {
            "podSelector": {},
            "policyTypes": ["Ingress", "Egress"],
            "ingress": [{}],
            "egress": [{}],
        }
    elif mode == DENY:
        # Entrant : seuls les pods du même namespace. Tout le reste est refusé.
        spec = {
            "podSelector": {},
            "policyTypes": ["Ingress"],
            "ingress": [{"from": _SAME_NAMESPACE}],
        }
        if deny_egress:
            # Sortant : même namespace et DNS seulement.
            spec["policyTypes"].append("Egress")
            spec["egress"] = [{"to": _SAME_NAMESPACE}, _DNS]
    else:
        raise InvalidRequestError(f"Mode « {mode} » inconnu. Modes : {DENY}, {ALLOW}.")
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {
            "name": POLICY_NAME,
            "namespace": namespace,
            "labels": {"app.kubernetes.io/managed-by": "k3s-ai-ops"},
        },
        "spec": spec,
    }


def to_yaml(manifest: dict[str, Any]) -> str:
    return yaml.safe_dump(manifest, sort_keys=False, allow_unicode=True)


def _args_for(namespace: str, spec: dict[str, Any]) -> dict[str, Any]:
    """Retrouve les arguments qui ont produit une politique déjà en place."""
    if spec.get("ingress") == [{}]:
        return {"namespace": namespace, "mode": ALLOW, "deny_egress": False}
    return {
        "namespace": namespace,
        "mode": DENY,
        "deny_egress": "Egress" in spec.get("policyTypes", []),
    }


class ApplyNetworkPolicy:
    name = "apply_network_policy"

    def plan(self, gw: KubeGateway, args: dict[str, Any]) -> Plan:
        namespace = args["namespace"]
        manifest = self._manifest(args)
        existing = {p["name"]: p["spec"] for p in gw.list_network_policies(namespace)}
        previous = existing.get(POLICY_NAME)
        if previous is not None and _args_for(namespace, previous) == _args_for(
            namespace, manifest["spec"]
        ):
            raise InvalidRequestError("Cette politique est déjà en place.")
        gw.apply_network_policy(namespace, manifest, dry_run=True)

        warnings = []
        if args.get("mode", DENY) == DENY:
            warnings.append(
                "Le trafic entrant venu d'autres namespaces sera coupé "
                "(ingress controller, supervision…)."
            )
            if args.get("deny_egress"):
                warnings.append("Le trafic sortant hors du namespace sera coupé, sauf le DNS.")
        inverse = (
            _args_for(namespace, previous)
            if previous is not None
            else {"namespace": namespace, "mode": ALLOW, "deny_egress": False}
        )
        return Plan(
            summary=f"NetworkPolicy {namespace}/{POLICY_NAME} en mode {args.get('mode', DENY)}.",
            before={"spec": previous},
            after={"spec": manifest["spec"]},
            warnings=warnings,
            rollback={"tool": self.name, "args": inverse},
            manual_rollback=f"kubectl delete networkpolicy {POLICY_NAME} -n {namespace}",
        )

    def execute(self, gw: KubeGateway, args: dict[str, Any]) -> dict[str, Any]:
        outcome = gw.apply_network_policy(args["namespace"], self._manifest(args))
        return {"policy": POLICY_NAME, "outcome": outcome}

    @staticmethod
    def _manifest(args: dict[str, Any]) -> dict[str, Any]:
        return build_policy(
            args["namespace"], args.get("mode", DENY), bool(args.get("deny_egress", False))
        )
