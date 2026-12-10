"""Confirmation en deux temps.

Une écriture n'est jamais exécutée au premier appel : le serveur garde la demande
(outil + arguments exacts) et rend un jeton. Seul `confirm_action(jeton)` exécute,
et il exécute ce qui a été gardé, pas ce que l'appelant redirait. Un jeton ne peut
donc pas servir à une autre action que celle montrée à l'humain.
"""

import hashlib
import json
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..errors import ConfirmationError


def fingerprint(tool: str, args: dict[str, Any]) -> str:
    """Empreinte courte de la demande, affichée dans le plan et dans l'audit."""
    canonical = json.dumps({"tool": tool, "args": args}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


@dataclass(frozen=True)
class Pending:
    token: str
    tool: str
    args: dict[str, Any]
    fingerprint: str
    expires_at: float


class ConfirmationStore:
    """Jetons en mémoire : usage unique, durée de vie limitée."""

    def __init__(self, ttl_seconds: int = 300, clock: Callable[[], float] = time.monotonic):
        self.ttl_seconds = ttl_seconds
        self._clock = clock
        self._pending: dict[str, Pending] = {}

    def issue(self, tool: str, args: dict[str, Any]) -> Pending:
        self._purge()
        pending = Pending(
            token=secrets.token_urlsafe(24),
            tool=tool,
            args=json.loads(json.dumps(args)),  # copie figée, indépendante de l'appelant
            fingerprint=fingerprint(tool, args),
            expires_at=self._clock() + self.ttl_seconds,
        )
        self._pending[pending.token] = pending
        return pending

    def consume(self, token: str) -> Pending:
        """Rend la demande gardée et détruit le jeton. Lève ConfirmationError sinon."""
        pending = self._pending.pop(token, None)  # retiré d'abord : jamais rejouable
        if pending is None:
            raise ConfirmationError("Jeton inconnu ou déjà utilisé.")
        if self._clock() > pending.expires_at:
            raise ConfirmationError("Jeton expiré : redemandez le plan.")
        return pending

    def _purge(self) -> None:
        now = self._clock()
        for token in [t for t, p in self._pending.items() if now > p.expires_at]:
            del self._pending[token]

    def __len__(self) -> int:
        self._purge()
        return len(self._pending)
