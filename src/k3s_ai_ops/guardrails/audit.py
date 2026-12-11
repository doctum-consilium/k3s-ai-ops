"""Journal d'audit : une ligne JSON par appel d'outil.

Les lignes vont sur un flux (sortie standard du serveur HTTP ; sortie d'erreur en
transport stdio, où la sortie standard porte le protocole MCP) et restent en mémoire
pour `read_audit_log` et `rollback_action`. Le fichier est facultatif.
"""

import json
import sys
import threading
import uuid
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from prometheus_client import Counter

from .limits import ACTOR, REFUSALS

MEMORY_ENTRIES = 1000

TOOL_CALLS = Counter(
    "k3s_ai_ops_tool_calls_total",
    "Appels d'outils, par outil, niveau et issue.",
    ["tool", "level", "outcome"],
)

# Issues possibles d'un appel.
OK = "ok"  # lecture faite, ou écriture exécutée
PLANNED = "planifie"  # écriture préparée, en attente de confirmation
DRY_RUN = "dry_run"  # confirmation reçue mais mode dry-run : rien d'écrit
REFUSED = "refuse"  # bloqué par un garde-fou
ERROR = "erreur"


class AuditLog:
    def __init__(
        self, path: Path | None = None, actor: str = "client-mcp", stream: TextIO | None = None
    ):
        self.path = Path(path) if path else None
        self.actor = actor
        self.stream = stream if stream is not None else sys.stderr
        self._lock = threading.Lock()
        self._recent: deque[dict[str, Any]] = deque(maxlen=MEMORY_ENTRIES)
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.exists():  # reprise après redémarrage : le retour arrière reste possible
                lines = self.path.read_text(encoding="utf-8").splitlines()[-MEMORY_ENTRIES:]
                self._recent.extend(json.loads(line) for line in lines if line.strip())

    def record(
        self, tool: str, level: str, args: dict[str, Any], outcome: str, **extra: Any
    ) -> str:
        entry = {
            "id": uuid.uuid4().hex[:12],
            "ts": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "actor": ACTOR.get() or self.actor,
            "tool": tool,
            "level": level,
            "args": args,
            "outcome": outcome,
            **{k: v for k, v in extra.items() if v is not None},
        }
        line = json.dumps(entry, ensure_ascii=False, sort_keys=True, default=str)
        with self._lock:
            self._recent.append(json.loads(line))
            if self.path:
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(line + "\n")
            print(line, file=self.stream, flush=True)
        TOOL_CALLS.labels(tool=tool, level=level, outcome=outcome).inc()
        if outcome == REFUSED:
            REFUSALS.labels(reason=extra.get("error") or "autre").inc()
        return entry["id"]

    def read(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._recent)[-limit:]

    def get(self, audit_id: str) -> dict[str, Any] | None:
        for entry in reversed(self.read(limit=MEMORY_ENTRIES)):
            if entry["id"] == audit_id:
                return entry
        return None
