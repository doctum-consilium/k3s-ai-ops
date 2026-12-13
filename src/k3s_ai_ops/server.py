"""Serveur MCP : expose les outils de la liste blanche, et rien d'autre."""

import contextlib
import functools
import hmac
import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from importlib import metadata
from typing import Any

from fastapi import FastAPI, Response
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from . import dashboard
from .config import Settings
from .errors import OpsError, ToolNotAllowedError
from .guardrails.limits import ACTOR, CLIENT, REFUSALS, TOOL_DURATION
from .ops import Ops
from .registry import ALLOWLIST, exposed_tools

log = logging.getLogger("k3s_ai_ops")

READ_WRITE = """\
Assistant d'exploitation d'un cluster k3s.
Les outils de lecture répondent tout de suite. Les outils d'écriture ne modifient rien :
ils rendent un plan et un jeton. Montrez le plan à l'utilisateur et n'appelez
confirm_action qu'après son accord explicite. Aucun outil ne lit de Secret ni ne supprime
d'objet."""

READ_ONLY = """\
Assistant d'exploitation d'un cluster k3s, en LECTURE SEULE.
Ce serveur n'expose aucun outil d'écriture : il diagnostique, recommande et audite, mais
ne modifie rien. Présentez les corrections comme des propositions à appliquer par
l'équipe d'exploitation. Aucun outil ne lit de Secret ni ne supprime d'objet."""

COMMON = """
Les logs ne sont lisibles que dans les namespaces ouverts par l'exploitant ; ce qui
ressemble à un secret y est masqué. Une réponse marquée « truncated » est partielle :
restreignez la demande à un namespace."""

# Chemins servis sans jeton : les sondes du kubelet.
OPEN_PATHS = frozenset({"/healthz", "/readyz"})


def instructions(settings: Settings) -> str:
    return (READ_WRITE if settings.write_tools_exposed else READ_ONLY) + COMMON


def version() -> str:
    try:
        return metadata.version("k3s-ai-ops")
    except metadata.PackageNotFoundError:
        return "inconnue"


# Descriptions lues par le modèle : une par outil de la liste blanche.
DESCRIPTIONS = {
    "list_pods": "Liste les pods d'un namespace (ou de tous) avec leur état.",
    "list_nodes": "Liste les nœuds : prêts ou non, pressions, labels, capacité.",
    "list_namespaces": "Liste les namespaces lisibles : ceux du périmètre de lecture.",
    "get_logs": "Rend les dernières lignes de logs d'un pod, secrets masqués. Refusé hors des "
    "namespaces ouverts aux logs. previous=true : lancement précédent.",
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
    mcp = MCPServer("k3s-ai-ops", instructions=instructions(ops.settings))
    for name in exposed_tools(ops.settings.write_tools_exposed):
        expose(mcp, getattr(ops, name))
    return mcp


def expose(mcp: MCPServer, fn: Callable[..., Any]) -> None:
    """Enregistre un outil, à condition qu'il soit dans la liste blanche."""
    name = fn.__name__
    if name not in ALLOWLIST:
        raise ToolNotAllowedError(f"Outil « {name} » absent de la liste blanche.")

    @functools.wraps(fn)
    def tool(*args: Any, **kwargs: Any) -> Any:
        start = time.perf_counter()
        try:
            return fn(*args, **kwargs)
        except OpsError as exc:
            # Refus d'un garde-fou : le message est fait pour être lu par le modèle.
            raise ToolError(f"[{exc.code}] {exc}") from exc
        finally:
            TOOL_DURATION.labels(tool=name).observe(time.perf_counter() - start)

    mcp.add_tool(tool, name=name, description=DESCRIPTIONS[name])


class Gate:
    """Porte d'entrée HTTP : jeton Bearer facultatif, et identité de l'appelant.

    L'identité vient d'un en-tête posé par un proxy d'authentification placé devant le
    serveur (`TRUSTED_USER_HEADER`). Elle n'a de valeur que si seul ce proxy peut joindre
    le serveur : c'est le rôle de la NetworkPolicy.
    """

    def __init__(self, app: Any, settings: Settings):
        self.app = app
        self.token = settings.mcp_auth_token.encode()
        self.user_header = settings.trusted_user_header.lower().encode()

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope["headers"])
        if self.token and scope["path"] not in OPEN_PATHS and not self._authorized(headers):
            REFUSALS.labels(reason="authentification").inc()
            log.warning("requête refusée : jeton absent ou faux", extra={"path": scope["path"]})
            await _unauthorized(send)
            return
        actor = None
        if self.user_header:
            raw = headers.get(self.user_header, b"").decode("latin-1").strip()
            actor = "".join(c for c in raw if c.isprintable())[:128] or "inconnu"
        peer = scope.get("client")
        tokens = (ACTOR.set(actor), CLIENT.set(actor or (peer[0] if peer else None)))
        try:
            await self.app(scope, receive, send)
        finally:
            ACTOR.reset(tokens[0])
            CLIENT.reset(tokens[1])

    def _authorized(self, headers: dict[bytes, bytes]) -> bool:
        scheme, _, given = headers.get(b"authorization", b"").partition(b" ")
        # Comparaison à temps constant : la durée ne dit rien du jeton attendu.
        return scheme.lower() == b"bearer" and hmac.compare_digest(given.strip(), self.token)


async def _unauthorized(send: Any) -> None:
    body = json.dumps({"error": "non_autorise", "detail": "Jeton Bearer requis."}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"application/json"),
                (b"www-authenticate", b"Bearer"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


def build_http_app(ops: Ops, settings: Settings) -> FastAPI:
    """Appli HTTP : /mcp (protocole MCP), /healthz, /readyz, /version, /metrics, et le
    tableau de bord en lecture (/, /ui/static, /ui/api)."""
    mcp = build_server(ops)
    extra_hosts = [h.strip() for h in settings.allowed_hosts.split(",") if h.strip()]
    allowed_hosts = ["127.0.0.1:*", "localhost:*", *extra_hosts]
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=["http://127.0.0.1:*", "http://localhost:*"],
    )
    mcp_app = mcp.streamable_http_app(
        json_response=True, stateless_http=True, transport_security=security, host=settings.host
    )

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        log.info(
            "démarrage",
            extra={
                "version": version(),
                "read_only": settings.read_only,
                "tools": len(exposed_tools(settings.write_tools_exposed)),
                "auth": bool(settings.mcp_auth_token),
            },
        )
        async with mcp.session_manager.run():
            yield
        log.info("arrêt propre : requêtes en cours terminées")

    app = FastAPI(title="k3s-ai-ops", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.add_middleware(Gate, settings=settings)
    # Ajouté après la porte, donc autour d'elle : un 401 du tableau de bord porte aussi
    # les en-têtes de sécurité.
    app.add_middleware(dashboard.SecurityHeaders)

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        """Vivant : le processus répond. Ne touche pas au cluster."""
        return {
            "status": "ok",
            "dry_run": settings.dry_run,
            "kube_mode": settings.kube_mode,
            "read_only": settings.read_only,
        }

    @app.get("/readyz")
    def readyz(response: Response) -> dict[str, Any]:
        """Prêt : l'API Kubernetes répond (résultat gardé quelques secondes)."""
        ready = ops.gw.ping()
        if not ready:
            response.status_code = 503
        return {"status": "ok" if ready else "api_kubernetes_injoignable"}

    @app.get("/version")
    def get_version() -> dict[str, Any]:
        return {
            "name": "k3s-ai-ops",
            "version": version(),
            "read_only": settings.read_only,
            "tools": exposed_tools(settings.write_tools_exposed),
        }

    @app.get("/metrics")
    def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    app.include_router(dashboard.build_router(ops, settings, version(), allowed_hosts))
    app.mount("/", mcp_app)
    return app
