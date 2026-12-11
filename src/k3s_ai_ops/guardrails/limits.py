"""Bornes qui empêchent le serveur de peser sur le cluster ou sur le client :
cache court, débit par client, taille des réponses, signalement des troncatures."""

import contextlib
import json
import threading
import time
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from prometheus_client import Counter, Histogram

from ..errors import RateLimitedError

TOOL_DURATION = Histogram(
    "k3s_ai_ops_tool_duration_seconds",
    "Durée d'un appel d'outil.",
    ["tool"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30),
)
REFUSALS = Counter("k3s_ai_ops_refusals_total", "Refus, par motif.", ["reason"])
TRUNCATIONS = Counter("k3s_ai_ops_truncations_total", "Réponses tronquées, par outil.", ["tool"])
KUBE_REQUESTS = Counter(
    "k3s_ai_ops_kube_requests_total",
    "Lectures demandées à la passerelle Kubernetes : servies par l'API, par le cache, ou en erreur.",
    ["operation", "outcome"],
)

# Identité de l'appelant, posée par la couche HTTP pour la durée d'une requête.
ACTOR: ContextVar[str | None] = ContextVar("actor", default=None)
CLIENT: ContextVar[str | None] = ContextVar("client", default=None)


@dataclass
class Call:
    """État d'un appel d'outil en lecture : troncatures constatées, droit au cache."""

    notes: list[str] = field(default_factory=list)


_CALL: ContextVar[Call | None] = ContextVar("call", default=None)


@contextlib.contextmanager
def reading() -> Iterator[Call]:
    """Ouvre un appel en lecture : le cache est permis, les troncatures sont notées."""
    call = Call()
    token = _CALL.set(call)
    try:
        yield call
    finally:
        _CALL.reset(token)


def in_read() -> bool:
    return _CALL.get() is not None


def note_truncation(message: str) -> None:
    call = _CALL.get()
    if call is not None and message not in call.notes:
        call.notes.append(message)


class TTLCache:
    """Cache en mémoire, à durée de vie courte et taille bornée."""

    def __init__(self, ttl: float, clock: Callable[[], float] = time.monotonic, max_entries=256):
        self.ttl = ttl
        self._clock = clock
        self._max = max_entries
        self._data: dict[Any, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def get(self, key: Any) -> tuple[bool, Any]:
        with self._lock:
            hit = self._data.get(key)
            if hit is None or self._clock() >= hit[0]:
                self._data.pop(key, None)
                return False, None
            return True, hit[1]

    def put(self, key: Any, value: Any) -> None:
        if self.ttl <= 0:
            return
        with self._lock:
            if len(self._data) >= self._max:
                now = self._clock()
                self._data = {k: v for k, v in self._data.items() if v[0] > now}
                if len(self._data) >= self._max:
                    self._data.clear()
            self._data[key] = (self._clock() + self.ttl, value)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


class RateLimiter:
    """Seau à jetons par client : `per_minute` appels par minute, rafale d'un tiers."""

    def __init__(self, per_minute: int, clock: Callable[[], float] = time.monotonic):
        self.per_minute = per_minute
        self.burst = max(1.0, per_minute / 3)
        self._clock = clock
        self._buckets: dict[str, tuple[float, float]] = {}  # client → (jetons, instant)
        self._lock = threading.Lock()

    def check(self, client: str) -> None:
        if self.per_minute <= 0:
            return
        now = self._clock()
        with self._lock:
            if len(self._buckets) > 1000:  # clients oubliés : on repart de zéro
                self._buckets.clear()
            tokens, last = self._buckets.get(client, (self.burst, now))
            tokens = min(self.burst, tokens + (now - last) * self.per_minute / 60)
            if tokens < 1:
                self._buckets[client] = (tokens, now)
                wait = (1 - tokens) * 60 / self.per_minute
                raise RateLimitedError(
                    f"Trop d'appels : {self.per_minute} par minute au plus pour « {client} ». "
                    f"Réessayez dans {wait:.0f} s."
                )
            self._buckets[client] = (tokens - 1, now)


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, default=str).encode())


def bound_result(result: Any, max_items: int, max_bytes: int) -> tuple[Any, list[str]]:
    """Borne une réponse d'outil : listes coupées à `max_items`, puis réduites tant que
    la réponse dépasse `max_bytes`. Rend la réponse et la liste de ce qui a été coupé."""
    if not isinstance(result, dict):
        return result, []
    out = dict(result)
    cut: dict[str, tuple[int, int]] = {}  # clé → (rendus, total)
    for key, value in out.items():
        if isinstance(value, list) and len(value) > max_items:
            cut[key] = (max_items, len(value))
            out[key] = value[:max_items]
    notes = []
    while _size(out) > max_bytes:
        lists = [k for k, v in out.items() if isinstance(v, list) and v]
        if not lists:
            notes.append(f"réponse de plus de {max_bytes} octets : contenu retiré")
            out = {k: v for k, v in out.items() if _size(v) <= 200}
            break
        key = max(lists, key=lambda k: _size(out[k]))
        total = cut.get(key, (0, len(out[key])))[1]
        out[key] = out[key][: len(out[key]) // 2]
        cut[key] = (len(out[key]), total)
    notes = [f"{key} : {shown} rendus sur {total}" for key, (shown, total) in cut.items()] + notes
    return out, notes
