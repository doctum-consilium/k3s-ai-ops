"""Génère des politiques OPA/Gatekeeper (ConstraintTemplate + Constraint).

Le Rego vit dans `policies/*.rego` et il est testé par `opa test`. Rien n'est
appliqué par l'outil : le YAML est rendu à l'humain, qui le pose lui-même.
"""

from importlib import resources
from typing import Any

import yaml

from ..errors import InvalidRequestError

ENFORCEMENTS = ("dryrun", "warn", "deny")

# kind de la contrainte → (fichier Rego, description)
POLICIES = {
    "K8sDisallowPrivileged": ("disallow_privileged.rego", "Interdit les conteneurs privilégiés."),
    "K8sDisallowLatest": ("disallow_latest.rego", "Interdit les images non épinglées."),
    "K8sRequireNonRoot": ("require_non_root.rego", "Impose des conteneurs non root."),
}


def load_rego(filename: str) -> str:
    return resources.files(__package__).joinpath("policies", filename).read_text(encoding="utf-8")


def build(namespaces: list[str] | None = None, enforcement: str = "dryrun") -> list[dict[str, Any]]:
    """`dryrun` par défaut : Gatekeeper signale les écarts sans rien bloquer."""
    if enforcement not in ENFORCEMENTS:
        raise InvalidRequestError(f"enforcement doit être l'un de {ENFORCEMENTS}.")
    match: dict[str, Any] = {"kinds": [{"apiGroups": [""], "kinds": ["Pod"]}]}
    if namespaces:
        match["namespaces"] = sorted(namespaces)
    else:
        match["excludedNamespaces"] = ["kube-system", "gatekeeper-system"]

    documents = []
    for kind, (filename, description) in POLICIES.items():
        documents.append(
            {
                "apiVersion": "templates.gatekeeper.sh/v1",
                "kind": "ConstraintTemplate",
                "metadata": {"name": kind.lower(), "annotations": {"description": description}},
                "spec": {
                    "crd": {"spec": {"names": {"kind": kind}}},
                    "targets": [
                        {"target": "admission.k8s.gatekeeper.sh", "rego": load_rego(filename)}
                    ],
                },
            }
        )
        documents.append(
            {
                "apiVersion": "constraints.gatekeeper.sh/v1beta1",
                "kind": kind,
                "metadata": {"name": kind.lower()},
                "spec": {"enforcementAction": enforcement, "match": match},
            }
        )
    return documents


def to_yaml(documents: list[dict[str, Any]]) -> str:
    return yaml.safe_dump_all(documents, sort_keys=False, allow_unicode=True)
