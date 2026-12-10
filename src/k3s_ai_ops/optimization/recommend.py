"""Recommandations de requests/limits à partir de la consommation observée.

Règle : request = pic observé × marge ; limite mémoire = request × 1,5.
Pas de limite CPU proposée : une limite CPU bride le conteneur sans protéger le nœud.
La marge dépend de la source : une mesure instantanée (metrics-server) est moins
sûre qu'un 95e centile sur 7 jours (Prometheus).
"""

import math
from typing import Any

from ..kube.gateway import KubeGateway
from ..kube.quantity import format_cpu, format_memory, parse_cpu, parse_memory

MARGIN = {"metrics-server": 1.3, "prometheus-p95-7j": 1.15}
CONFIDENCE = {"metrics-server": "faible", "prometheus-p95-7j": "moyenne"}
MIN_CPU_M = 10
MIN_MEMORY = 16 * 2**20
LIMIT_FACTOR = 1.5
OOM_FACTOR = 2.0


def recommend(gw: KubeGateway, namespace: str) -> list[dict[str, Any]]:
    pods = gw.list_pods(namespace)
    usages = gw.usage(namespace)
    results = []
    for w in gw.list_workloads(namespace):
        mine = [p for p in pods if (p.workload_kind, p.workload_name) == (w.kind, w.name)]
        names = {p.name for p in mine}
        for spec in w.containers:
            samples = [u for u in usages if u.pod in names and u.container == spec.name]
            oom = any(
                "OOMKilled" in (c.terminated_reason, c.last_terminated_reason)
                for p in mine
                for c in p.containers
                if c.name == spec.name
            )
            base = {
                "kind": w.kind,
                "namespace": namespace,
                "name": w.name,
                "container": spec.name,
                "replicas": w.replicas,
                "current": {"requests": spec.requests, "limits": spec.limits},
            }
            if oom:
                results.append(base | _after_oom(spec.limits.get("memory")))
            elif samples:
                results.append(base | _from_usage(spec.requests, samples, w.replicas))
            else:
                results.append(base | {"proposed": None, "reason": "Aucune mesure disponible."})
    return results


def _from_usage(requests: dict[str, str], samples: list[Any], replicas: int) -> dict[str, Any]:
    source = samples[0].source
    margin = MARGIN.get(source, 1.3)
    peak_cpu = max(s.cpu_millicores for s in samples)
    peak_memory = max(s.memory_bytes for s in samples)
    cpu = max(MIN_CPU_M, math.ceil(peak_cpu * margin / 10) * 10)
    memory = max(MIN_MEMORY, int(peak_memory * margin))
    proposed = {
        "cpu_request": format_cpu(cpu),
        "memory_request": format_memory(memory),
        "memory_limit": format_memory(int(memory * LIMIT_FACTOR)),
    }
    current_cpu = parse_cpu(requests["cpu"]) if "cpu" in requests else None
    current_memory = parse_memory(requests["memory"]) if "memory" in requests else None
    return {
        "observed": {
            "cpu_peak": format_cpu(peak_cpu),
            "memory_peak": format_memory(peak_memory),
            "source": source,
            "pods_measured": len(samples),
        },
        "proposed": proposed,
        "confidence": CONFIDENCE.get(source, "faible"),
        "freed_if_applied": {
            "cpu": format_cpu((current_cpu - cpu) * replicas) if current_cpu else None,
            "memory": (
                format_memory((current_memory - memory) * replicas)
                if current_memory and current_memory > memory
                else None
            ),
        },
        "reason": f"Pic observé × {margin} ({source}).",
    }


def _after_oom(memory_limit: str | None) -> dict[str, Any]:
    if memory_limit is None:
        return {
            "proposed": None,
            "confidence": "faible",
            "reason": "Tué pour dépassement mémoire sans limite posée : c'est le nœud qui "
            "manque de mémoire. Poser une request réaliste ou changer de pool.",
        }
    return {
        "proposed": {"memory_limit": format_memory(int(parse_memory(memory_limit) * OOM_FACTOR))},
        "confidence": "faible",
        "reason": f"Tué pour dépassement mémoire : limite × {OOM_FACTOR:g}. Le conteneur ne vit "
        "pas assez longtemps pour être mesuré ; à réajuster une fois stable.",
    }
