"""Liste blanche des outils exposés à l'agent.

C'est la seule source de vérité : un outil absent d'ici ne peut ni être enregistré
dans le serveur MCP, ni être exécuté par les garde-fous.
"""

from enum import StrEnum

from .errors import ToolNotAllowedError


class Level(StrEnum):
    READ = "lecture"
    WRITE = "ecriture"  # passe toujours par un jeton de confirmation
    CONFIRM = "confirmation"


ALLOWLIST: dict[str, Level] = {
    # Diagnostic
    "list_pods": Level.READ,
    "list_nodes": Level.READ,
    "list_namespaces": Level.READ,
    "get_logs": Level.READ,
    "get_events": Level.READ,
    "diagnose_namespace": Level.READ,
    # Optimisation
    "recommend_resources": Level.READ,
    "scale_workload": Level.WRITE,
    "restart_workload": Level.WRITE,
    "apply_resources": Level.WRITE,
    "move_to_node_pool": Level.WRITE,
    # Sécurité
    "audit_security": Level.READ,
    "generate_network_policy": Level.READ,
    "generate_gatekeeper_policies": Level.READ,
    "apply_network_policy": Level.WRITE,
    # Garde-fous
    "read_audit_log": Level.READ,
    "rollback_action": Level.WRITE,
    "confirm_action": Level.CONFIRM,
}


def require(tool: str, level: Level) -> None:
    """Lève ToolNotAllowedError si l'outil n'est pas autorisé à ce niveau."""
    actual = ALLOWLIST.get(tool)
    if actual is None:
        raise ToolNotAllowedError(f"Outil « {tool} » absent de la liste blanche.")
    if actual is not level:
        raise ToolNotAllowedError(
            f"Outil « {tool} » autorisé au niveau « {actual} », pas « {level} »."
        )


def exposed_tools(write_tools: bool) -> list[str]:
    """Outils que le serveur présente. Sans écriture possible, ni les outils d'écriture
    ni la confirmation ne sont présentés : le modèle ne les voit pas."""
    return [name for name, level in ALLOWLIST.items() if write_tools or level is Level.READ]
