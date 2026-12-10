"""Serveur MCP : expose les outils de la liste blanche, et rien d'autre."""

import contextlib
import functools
from collections.abc import AsyncIterator, Callable
from typing import Any

from fastapi import FastAPI, Response
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from .config import Settings
from .errors import OpsError, ToolNotAllowedError
from .ops import Ops
from .registry import ALLOWLIST

INSTRUCTIONS = """\
Assistant d'exploitation d'un cluster k3s.
Les outils de lecture répondent tout de suite. Les outils d'écriture ne modifient rien :
ils rendent un plan et un jeton. Montrez le plan à l'utilisateur et n'appelez
confirm_action qu'après son accord explicite. Aucun outil ne lit de Secret ni ne supprime
d'objet."""

# Descriptions lues par le modèle : une par outil de la liste blanche.
DESCRIPTIONS = {
    "list_pods": "Liste les pods d'un namespace (ou de tous) avec leur état.",
    "list_nodes": "Liste les nœuds : prêts ou non, pressions, labels, capacité.",
    "get_logs": "Rend les dernières lignes de logs d'un pod. previous=true : lancement précédent.",
    "get_events": "Liste les événements d'un namespace.",
    "diagnose_namespace": "Diagnostic d'un namespace : CrashLoopBackOff, OOMKilled, pods en "
    "attente, nœuds sous pression, avec logs et événements utiles.",
    "recommend_resources": "Recommande requests/limits d'après la consommation mesurée.",
    "scale_workload": "ÉCRITURE (plan + jeton). Change le nombre de réplicas.",
    "restart_workload": "ÉCRITURE (plan + jeton). Redémarrage progressif d'une charge.",
    "apply_resources": "ÉCRITURE (plan + jeton). Change requests/limits d'un conteneur. "
    "Champ omis : inchangé. Chaîne vide : retiré.",
    "move_to_node_pool": "ÉCRITURE (plan + jeton). Déplace une charge vers un pool de nœuds "
    "par nodeSelector. label_value nul : retire la contrainte.",
    "audit_security": "Audit de posture : privilégiés, root, images non épinglées, absence de "
    "NetworkPolicy, ServiceAccount trop permissifs.",
    "generate_network_policy": "Génère le YAML d'une NetworkPolicy par défaut (n'applique rien).",
    "generate_gatekeeper_policies": "Génère des politiques OPA/Gatekeeper (n'applique rien).",
    "apply_network_policy": "ÉCRITURE (plan + jeton). Pose la NetworkPolicy par défaut. "
    "mode=allow-all la neutralise.",
    "read_audit_log": "Rend les dernières lignes du journal d'audit.",
    "rollback_action": "ÉCRITURE (plan + jeton). Prépare l'inverse d'une écriture passée, "
    "désignée par son identifiant d'audit.",
    "confirm_action": "Exécute une écriture planifiée. À n'appeler qu'après l'accord explicite "
    "de l'utilisateur sur le plan.",
}


def build_server(ops: Ops) -> MCPServer:
    mcp = MCPServer("k3s-ai-ops", instructions=INSTRUCTIONS)
    for name in ALLOWLIST:
        expose(mcp, getattr(ops, name))
    return mcp


def expose(mcp: MCPServer, fn: Callable[..., Any]) -> None:
    """Enregistre un outil, à condition qu'il soit dans la liste blanche."""
    name = fn.__name__
    if name not in ALLOWLIST:
        raise ToolNotAllowedError(f"Outil « {name} » absent de la liste blanche.")

    @functools.wraps(fn)
    def tool(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except OpsError as exc:
            # Refus d'un garde-fou : le message est fait pour être lu par le modèle.
            raise ToolError(f"[{exc.code}] {exc}") from exc

    mcp.add_tool(tool, name=name, description=DESCRIPTIONS[name])


def build_http_app(ops: Ops, settings: Settings) -> FastAPI:
    """Appli HTTP : /mcp (protocole MCP), /healthz, /metrics."""
    mcp = build_server(ops)
    extra_hosts = [h.strip() for h in settings.allowed_hosts.split(",") if h.strip()]
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["127.0.0.1:*", "localhost:*", *extra_hosts],
        allowed_origins=["http://127.0.0.1:*", "http://localhost:*"],
    )
    mcp_app = mcp.streamable_http_app(
        json_response=True, stateless_http=True, transport_security=security, host=settings.host
    )

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        async with mcp.session_manager.run():
            yield

    app = FastAPI(title="k3s-ai-ops", lifespan=lifespan, docs_url=None, redoc_url=None)

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"status": "ok", "dry_run": settings.dry_run, "kube_mode": settings.kube_mode}

    @app.get("/metrics")
    def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    app.mount("/", mcp_app)
    return app
