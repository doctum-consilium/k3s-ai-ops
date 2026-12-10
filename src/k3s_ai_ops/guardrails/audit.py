"""Journal d'audit : une ligne JSON par appel d'outil, dans un fichier et sur stderr.

stderr et non stdout : en transport stdio, stdout porte le protocole MCP.
"""

import json
import sys
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from prometheus_client import Counter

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
    def __init__(self, path: Path, actor: str = "client-mcp", stream: TextIO | None = None):
        self.path = Path(path)
        self.actor = actor
        self.stream = stream if stream is not None else sys.stderr
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def record(
        self, tool: str, level: str, args: dict[str, Any], outcome: str, **extra: Any
    ) -> str:
        entry = {
            "id": uuid.uuid4().hex[:12],
            "ts": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "actor": self.actor,
            "tool": tool,
            "level": level,
            "args": args,
            "outcome": outcome,
            **{k: v for k, v in extra.items() if v is not None},
        }
        line = json.dumps(entry, ensure_ascii=False, sort_keys=True, default=str)
        with self._lock:
            with self.path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
            print(line, file=self.stream, flush=True)
        TOOL_CALLS.labels(tool=tool, level=level, outcome=outcome).inc()
        return entry["id"]

    def read(self, limit: int = 50) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        lines = self.path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines[-limit:] if line.strip()]

    def get(self, audit_id: str) -> dict[str, Any] | None:
        for entry in reversed(self.read(limit=10_000)):
            if entry["id"] == audit_id:
                return entry
        return None
