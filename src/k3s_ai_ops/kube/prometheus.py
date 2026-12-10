"""Consommation au 95e centile sur 7 jours, lue dans Prometheus (facultatif)."""

import re

import httpx

from ..errors import InvalidRequestError
from .gateway import Usage

_DNS_LABEL = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
_SELECTOR = 'namespace="{ns}",container!="",container!="POD"'
_CPU = (
    "quantile_over_time(0.95, sum by (pod, container) "
    "(rate(container_cpu_usage_seconds_total{{" + _SELECTOR + "}}[5m]))[7d:5m])"
)
_MEMORY = (
    "quantile_over_time(0.95, sum by (pod, container) "
    "(container_memory_working_set_bytes{{" + _SELECTOR + "}})[7d:5m])"
)


def p95_usage(base_url: str, namespace: str, client: httpx.Client | None = None) -> list[Usage]:
    if not _DNS_LABEL.match(namespace):  # le nom entre dans une requête PromQL
        raise InvalidRequestError(f"Nom de namespace invalide : « {namespace} ».")
    http = client or httpx.Client(timeout=10)
    cpu = _query(http, base_url, _CPU.format(ns=namespace))
    memory = _query(http, base_url, _MEMORY.format(ns=namespace))
    return [
        Usage(
            namespace,
            pod,
            container,
            round(cores * 1000),
            int(memory.get((pod, container), 0)),
            source="prometheus-p95-7j",
        )
        for (pod, container), cores in sorted(cpu.items())
    ]


def _query(http: httpx.Client, base_url: str, promql: str) -> dict[tuple[str, str], float]:
    response = http.get(f"{base_url.rstrip('/')}/api/v1/query", params={"query": promql})
    response.raise_for_status()
    return {
        (r["metric"].get("pod", ""), r["metric"].get("container", "")): float(r["value"][1])
        for r in response.json()["data"]["result"]
    }
