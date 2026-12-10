"""Lecture et écriture des quantités Kubernetes (CPU en millicœurs, mémoire en octets)."""

import math

from ..errors import InvalidRequestError

_MEMORY_UNITS = {
    "Ki": 2**10,
    "Mi": 2**20,
    "Gi": 2**30,
    "Ti": 2**40,
    "k": 10**3,
    "K": 10**3,
    "M": 10**6,
    "G": 10**9,
    "T": 10**12,
}
_CPU_UNITS = {"n": 1e-6, "u": 1e-3, "m": 1.0}


def parse_cpu(value: str) -> int:
    """« 250m » → 250, « 1 » → 1000, « 1500000n » → 2 (arrondi au millicœur supérieur)."""
    value = str(value).strip()
    try:
        if value and value[-1] in _CPU_UNITS:
            return math.ceil(float(value[:-1]) * _CPU_UNITS[value[-1]])
        return math.ceil(float(value) * 1000)
    except ValueError as exc:
        raise InvalidRequestError(f"Quantité CPU illisible : « {value} ».") from exc


def parse_memory(value: str) -> int:
    """« 128Mi » → 134217728."""
    value = str(value).strip()
    try:
        for suffix in sorted(_MEMORY_UNITS, key=len, reverse=True):
            if value.endswith(suffix):
                return int(float(value[: -len(suffix)]) * _MEMORY_UNITS[suffix])
        return int(float(value))
    except ValueError as exc:
        raise InvalidRequestError(f"Quantité mémoire illisible : « {value} ».") from exc


def format_cpu(millicores: int) -> str:
    return f"{millicores}m"


def format_memory(num_bytes: int) -> str:
    """Arrondi au Mi supérieur."""
    return f"{math.ceil(num_bytes / 2**20)}Mi"
