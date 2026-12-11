"""Point de passage obligé de tous les appels d'outils.

Ordre des contrôles pour une écriture :
  1. liste blanche (registry)        4. jeton de confirmation
  2. namespace ouvert à l'écriture   5. mode dry-run
  3. plan + essai à blanc Kubernetes 6. exécution + ligne d'audit avec l'état d'avant

Toute lecture ou écriture passe d'abord par la limite de débit du client. Une lecture
rend une réponse bornée (nombre d'objets, octets) qui dit si elle a été tronquée.
"""

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

from ..config import Settings
from ..errors import InvalidRequestError, NamespaceNotAllowedError, NotFoundError, OpsError
from ..kube.gateway import KubeGateway
from ..registry import ALLOWLIST, Level, require
from . import audit as au
from . import limits
from .confirmation import ConfirmationStore


@dataclass
class Plan:
    """Ce que l'humain lit avant de confirmer."""

    summary: str
    before: dict[str, Any]
    after: dict[str, Any]
    warnings: list[str] = field(default_factory=list)
    # Action inverse, exprimée comme un autre appel de la liste blanche.
    rollback: dict[str, Any] | None = None
    # Quand aucune action inverse n'existe dans la liste blanche.
    manual_rollback: str | None = None


class WriteAction(Protocol):
    name: str

    def plan(self, gw: KubeGateway, args: dict[str, Any]) -> Plan:
        """Lit l'état, valide, fait l'essai à blanc. N'écrit rien."""

    def execute(self, gw: KubeGateway, args: dict[str, Any]) -> dict[str, Any]:
        """Écrit dans le cluster."""


class Guard:
    def __init__(
        self,
        settings: Settings,
        gw: KubeGateway,
        audit: au.AuditLog,
        confirmations: ConfirmationStore,
    ):
        self.settings = settings
        self.gw = gw
        self.audit = audit
        self.confirmations = confirmations
        self.rate = limits.RateLimiter(settings.rate_limit_per_minute)
        self.actions: dict[str, WriteAction] = {}

    def register(self, action: WriteAction) -> None:
        require(action.name, Level.WRITE)
        self.actions[action.name] = action

    # --- lecture -----------------------------------------------------------------

    def read(self, tool: str, args: dict[str, Any], fn: Callable[[], Any]) -> Any:
        try:
            require(tool, Level.READ)
            self._throttle()
            with limits.reading() as call:
                result = fn()
        except OpsError as exc:
            self.audit.record(
                tool, self._level(tool), args, au.REFUSED, error=exc.code, detail=str(exc)
            )
            raise
        except Exception as exc:
            self.audit.record(tool, self._level(tool), args, au.ERROR, detail=repr(exc))
            raise
        result, cut = limits.bound_result(
            result, self.settings.max_items, self.settings.max_response_bytes
        )
        notes = call.notes + cut
        if notes:
            result = result | {"truncated": True, "truncated_detail": notes}
            limits.TRUNCATIONS.labels(tool=tool).inc()
        self.audit.record(tool, Level.READ, args, au.OK, truncated=True if notes else None)
        return result

    # --- écriture, temps 1 : le plan ---------------------------------------------

    def plan_write(self, tool: str, args: dict[str, Any], **audit_extra: Any) -> dict[str, Any]:
        try:
            self._throttle()
            plan = self._plan(tool, args)
        except OpsError as exc:
            self.audit.record(
                tool,
                self._level(tool),
                args,
                au.REFUSED,
                error=exc.code,
                detail=str(exc),
                **audit_extra,
            )
            raise
        pending = self.confirmations.issue(tool, args)
        self.audit.record(
            tool, Level.WRITE, args, au.PLANNED, fingerprint=pending.fingerprint, **audit_extra
        )
        return {
            "status": "confirmation_requise",
            "message": (
                "Rien n'a été modifié. Montrez ce plan à l'utilisateur ; s'il accepte, "
                "appelez confirm_action avec le jeton."
            ),
            "tool": tool,
            "args": pending.args,
            "plan": asdict(plan),
            "token": pending.token,
            "expires_in_seconds": self.confirmations.ttl_seconds,
            "fingerprint": pending.fingerprint,
            "dry_run_mode": self.settings.dry_run,
        }

    def plan_rollback(self, audit_id: str) -> dict[str, Any]:
        """Prépare l'action inverse d'une écriture passée. Elle aussi devra être confirmée."""
        args = {"audit_id": audit_id}
        try:
            require("rollback_action", Level.WRITE)
            entry = self.audit.get(audit_id)
            if entry is None:
                raise NotFoundError(f"Aucune entrée d'audit « {audit_id} ».")
            if entry.get("outcome") != au.OK or entry.get("level") != Level.WRITE:
                raise InvalidRequestError("Cette entrée n'est pas une écriture exécutée.")
            inverse = entry.get("rollback")
            if not inverse:
                manual = entry.get("manual_rollback") or "voir docs/ROLLBACK.md"
                raise InvalidRequestError(f"Pas de retour arrière outillé. À la main : {manual}")
        except OpsError as exc:
            self.audit.record(
                "rollback_action", Level.WRITE, args, au.REFUSED, error=exc.code, detail=str(exc)
            )
            raise
        return self.plan_write(inverse["tool"], inverse["args"], rollback_of=audit_id)

    # --- écriture, temps 2 : la confirmation -------------------------------------

    def confirm(self, token: str) -> dict[str, Any]:
        try:
            self._throttle()
            pending = self.confirmations.consume(token)
        except OpsError as exc:
            self.audit.record(
                "confirm_action", Level.CONFIRM, {}, au.REFUSED, error=exc.code, detail=str(exc)
            )
            raise
        tool, args = pending.tool, pending.args
        try:
            # Le plan est refait : l'état a pu changer depuis le temps 1, et c'est
            # l'état lu maintenant qui sert au retour arrière.
            plan = self._plan(tool, args)
            if self.settings.dry_run:
                self.audit.record(
                    tool,
                    Level.WRITE,
                    args,
                    au.DRY_RUN,
                    fingerprint=pending.fingerprint,
                    before=plan.before,
                    after=plan.after,
                )
                return {
                    "status": "dry_run",
                    "message": "Mode dry-run : la demande est valide mais rien n'a été écrit.",
                    "plan": asdict(plan),
                }
            result = self.actions[tool].execute(self.gw, args)
        except OpsError as exc:
            self.audit.record(
                tool,
                Level.WRITE,
                args,
                au.REFUSED,
                error=exc.code,
                detail=str(exc),
                fingerprint=pending.fingerprint,
            )
            raise
        except Exception as exc:
            self.audit.record(
                tool, Level.WRITE, args, au.ERROR, detail=repr(exc), fingerprint=pending.fingerprint
            )
            raise
        audit_id = self.audit.record(
            tool,
            Level.WRITE,
            args,
            au.OK,
            fingerprint=pending.fingerprint,
            before=plan.before,
            after=plan.after,
            rollback=plan.rollback,
            manual_rollback=plan.manual_rollback,
        )
        return {
            "status": "execute",
            "tool": tool,
            "result": result,
            "audit_id": audit_id,
            "rollback": (
                f"rollback_action(audit_id='{audit_id}')" if plan.rollback else plan.manual_rollback
            ),
        }

    # --- interne -----------------------------------------------------------------

    def _throttle(self) -> None:
        self.rate.check(limits.CLIENT.get() or limits.ACTOR.get() or self.settings.actor)

    def _plan(self, tool: str, args: dict[str, Any]) -> Plan:
        require(tool, Level.WRITE)
        action = self.actions.get(tool)
        if action is None:
            raise InvalidRequestError(f"Aucune action enregistrée pour « {tool} ».")
        namespace = args.get("namespace", "")
        if namespace not in self.settings.writable_namespaces:
            allowed = ", ".join(sorted(self.settings.writable_namespaces)) or "aucun"
            raise NamespaceNotAllowedError(
                f"Écriture refusée dans « {namespace} ». Namespaces ouverts : {allowed}."
            )
        return action.plan(self.gw, args)

    @staticmethod
    def _level(tool: str) -> str:
        return ALLOWLIST.get(tool, "inconnu")
