"""Tableau de bord web : une page (`/`) et une API JSON de lecture (`/ui/api/...`).

L'API n'a aucun accès propre au cluster. Chaque route appelle un outil de lecture de
la liste blanche, par le même garde que le serveur MCP : périmètre de lecture, limite
de débit, cache, bornes des réponses, ligne d'audit. Elle ne porte aucune route
d'écriture, quel que soit le réglage du serveur, et ne rend jamais de log.
"""

import logging
import time
from collections.abc import Callable
from importlib import resources
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse, Response

from .config import Settings
from .diagnostic.detectors import diagnose
from .errors import OpsError
from .guardrails import audit as au
from .guardrails.limits import ACTOR, TOOL_DURATION
from .ops import Ops
from .registry import Level, require

log = logging.getLogger("k3s_ai_ops")

# Fichiers servis, et rien d'autre : pas de parcours de répertoire.
ASSETS = {
    "index.html": "text/html; charset=utf-8",
    "app.css": "text/css; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "favicon.svg": "image/svg+xml",
}

# Posés sur `/` et `/ui/*`, refus compris. Aucun script ni style en ligne, aucune
# ressource d'un autre site, aucune inclusion dans une autre page.
SECURITY_HEADERS = {
    "content-security-policy": (
        "default-src 'self'; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'none'; object-src 'none'"
    ),
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "x-frame-options": "DENY",
    "cross-origin-resource-policy": "same-origin",
    "cache-control": "no-store",
}

# Outil de la liste blanche derrière chaque route de l'API. `None` : la route ne lit
# que la configuration du serveur.
API_TOOLS: dict[str, str | None] = {
    "/ui/api/guardrails": None,
    "/ui/api/namespaces": "list_namespaces",
    "/ui/api/nodes": "list_nodes",
    "/ui/api/namespaces/{namespace}/diagnostic": "diagnose_namespace",
    "/ui/api/namespaces/{namespace}/security": "audit_security",
    "/ui/api/namespaces/{namespace}/resources": "recommend_resources",
    "/ui/api/audit": "read_audit_log",
}

# Code HTTP d'un refus, d'après le code stable de l'erreur métier.
STATUS = {
    "namespace_refuse": 403,
    "logs_refuses": 403,
    "outil_refuse": 403,
    "introuvable": 404,
    "debit_depasse": 429,
    "serveur_occupe": 503,
    "api_indisponible": 503,
}

AUDIT_NAME = "ui_guardrails"  # nom de la lecture de configuration dans le journal d'audit
Namespace = Path(min_length=1, max_length=63)


def asset(name: str) -> bytes:
    return (resources.files("k3s_ai_ops") / "web" / name).read_bytes()


def concerns(path: str) -> bool:
    return path == "/" or path.startswith("/ui/")


class SecurityHeaders:
    """Pose les en-têtes de sécurité sur toute réponse du tableau de bord."""

    def __init__(self, app: Any):
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http" or not concerns(scope["path"]):
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                kept = [
                    (k, v)
                    for k, v in message.get("headers", [])
                    if k.decode() not in SECURITY_HEADERS
                ]
                added = [(k.encode(), v.encode()) for k, v in SECURITY_HEADERS.items()]
                message = message | {"headers": kept + added}
            await send(message)

        await self.app(scope, receive, send_with_headers)


def host_allowed(host: str, allowed: list[str]) -> bool:
    """Même règle que `/mcp` : nom exact, ou « nom:* » pour tout port."""
    return any(host == a or (a.endswith(":*") and host.startswith(a[:-1])) for a in allowed if a)


def guardrails(settings: Settings, version: str) -> dict[str, Any]:
    """Ce que cette instance permet et refuse, lu dans sa configuration."""
    scope = settings.scope
    return {
        "version": version,
        "kube_mode": settings.kube_mode,
        "read_only": settings.read_only,
        "write_tools_exposed": settings.write_tools_exposed,
        "write_namespaces": sorted(settings.writable_namespaces),
        "dry_run": settings.dry_run,
        "read_namespaces": sorted(n for n in scope.read if scope.readable(n)),
        "deny_namespaces": sorted(scope.deny),
        "log_namespaces": sorted(n for n in scope.logs if scope.readable(n)),
        "rate_limit_per_minute": settings.rate_limit_per_minute,
        "cache_ttl_seconds": settings.cache_ttl_seconds,
        "max_items": settings.max_items,
        "max_response_bytes": settings.max_response_bytes,
        "token_required": bool(settings.mcp_auth_token),
        "trusted_user_header": settings.trusted_user_header or None,
        "actor": ACTOR.get() or settings.actor,
        # Le tableau de bord lui-même, quels que soient les réglages ci-dessus.
        "dashboard": {"writes": False, "logs": False},
    }


def build_router(ops: Ops, settings: Settings, version: str, allowed_hosts: list[str]) -> APIRouter:
    for tool in API_TOOLS.values():
        if tool is not None:
            require(tool, Level.READ)  # une route vers un outil d'écriture ne démarre pas

    def check_host(request: Request) -> None:
        if not host_allowed(request.headers.get("host", ""), allowed_hosts):
            raise HTTPException(421, "Hôte non autorisé : voir ALLOWED_HOSTS.")

    router = APIRouter(dependencies=[Depends(check_host)])

    def run(tool: str, fn: Callable[[], dict[str, Any]]) -> Response:
        """Appelle un outil de lecture ; un refus d'un garde-fou devient une réponse lisible."""
        start = time.perf_counter()
        try:
            return JSONResponse(fn())
        except OpsError as exc:
            body = {"error": exc.code, "detail": str(exc)}
            return JSONResponse(body, status_code=STATUS.get(exc.code, 400))
        except Exception:
            log.exception("tableau de bord : échec de %s", tool)
            body = {"error": au.ERROR, "detail": "Erreur du serveur : voir ses journaux."}
            return JSONResponse(body, status_code=500)
        finally:
            TOOL_DURATION.labels(tool=tool).observe(time.perf_counter() - start)

    @router.get("/")
    def page() -> Response:
        return Response(asset("index.html"), media_type=ASSETS["index.html"])

    @router.get("/ui/static/{name}")
    def static(name: str) -> Response:
        if name not in ASSETS or name == "index.html":
            raise HTTPException(404, "Fichier inconnu.")
        return Response(asset(name), media_type=ASSETS[name])

    @router.get("/ui/api/guardrails")
    def get_guardrails() -> dict[str, Any]:
        ops.audit.record(AUDIT_NAME, Level.READ, {}, au.OK)
        return guardrails(settings, version)

    @router.get("/ui/api/namespaces")
    def get_namespaces() -> Response:
        return run("list_namespaces", ops.list_namespaces)

    @router.get("/ui/api/nodes")
    def get_nodes() -> Response:
        return run("list_nodes", ops.list_nodes)

    @router.get("/ui/api/namespaces/{namespace}/diagnostic")
    def get_diagnostic(namespace: str = Namespace) -> Response:
        def without_logs() -> dict[str, Any]:
            # Même outil et même garde que par MCP, mais aucun log n'est lu ni rendu,
            # même dans un namespace de LOG_NAMESPACES.
            result = ops.guard.read(
                "diagnose_namespace",
                {"namespace": namespace, "logs": False},
                lambda: diagnose(ops.gw, namespace, with_logs=False),
            )
            return {k: v for k, v in result.items() if k not in ("logs", "logs_note")}

        return run("diagnose_namespace", without_logs)

    @router.get("/ui/api/namespaces/{namespace}/security")
    def get_security(namespace: str = Namespace) -> Response:
        return run("audit_security", lambda: ops.audit_security(namespace))

    @router.get("/ui/api/namespaces/{namespace}/resources")
    def get_resources(namespace: str = Namespace) -> Response:
        return run("recommend_resources", lambda: ops.recommend_resources(namespace))

    @router.get("/ui/api/audit")
    def get_audit(limit: int = Query(20, ge=1, le=200)) -> Response:
        return run("read_audit_log", lambda: ops.read_audit_log(limit))

    return router
