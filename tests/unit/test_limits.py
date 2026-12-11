"""Ne pas peser sur l'API Kubernetes : délais, pages, plafonds, cache, concurrence, débit."""

import ast
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from prometheus_client import REGISTRY

from k3s_ai_ops.config import Settings
from k3s_ai_ops.errors import BusyError, RateLimitedError
from k3s_ai_ops.guardrails import limits
from k3s_ai_ops.guardrails.limits import RateLimiter, TTLCache, bound_result
from k3s_ai_ops.kube import real
from k3s_ai_ops.kube.gateway import Event, Pod
from k3s_ai_ops.kube.governed import GovernedKube
from k3s_ai_ops.ops import Ops

REAL = Path(real.__file__)


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def make(kube, **overrides) -> Ops:
    defaults = {"kube_mode": "fake", "cache_ttl_seconds": 0, "rate_limit_per_minute": 0}
    return Ops(Settings(**(defaults | overrides)), kube)


def count_calls(kube, method: str) -> list:
    """Compte les appels qui atteignent vraiment le cluster."""
    seen = []
    original = getattr(kube, method)

    def spy(*args, **kwargs):
        seen.append(args)
        return original(*args, **kwargs)

    setattr(kube, method, spy)
    return seen


# --- délai et pagination ------------------------------------------------------------------


def paged_kube(pages: int, per_page: int, **attrs) -> tuple[real.RealKube, list[dict]]:
    """Une passerelle réelle sans cluster : seule la lecture par pages est exercée."""
    kube = real.RealKube.__new__(real.RealKube)
    kube.timeout, kube.page_size, kube.max_objects = 7, per_page, 1000
    for name, value in attrs.items():
        setattr(kube, name, value)
    calls: list[dict] = []

    def api_list(**kwargs):
        calls.append(kwargs)
        page = len(calls)
        token = f"suite-{page}" if page < pages else None
        items = [f"objet-{page}-{i}" for i in range(kwargs["limit"])]
        return SimpleNamespace(items=items, metadata=SimpleNamespace(_continue=token))

    kube.api_list = api_list
    return kube, calls


def test_lists_are_read_page_by_page_with_a_timeout():
    kube, calls = paged_kube(pages=3, per_page=50)
    items = kube._list("pods", kube.api_list)
    assert len(items) == 150
    assert [c["limit"] for c in calls] == [50, 50, 50]
    assert [c["_continue"] for c in calls] == [None, "suite-1", "suite-2"]
    assert all(c["_request_timeout"] == 7 for c in calls)


def test_a_list_stops_at_the_object_ceiling_and_says_so():
    kube, calls = paged_kube(pages=100, per_page=50, max_objects=120)
    with limits.reading() as call:
        items = kube._list("pods", kube.api_list)
    assert len(items) == 120 and len(calls) == 3  # 50 + 50 + 20, puis arrêt
    assert call.notes == ["pods : lecture arrêtée à 120 objets (KUBE_MAX_OBJECTS)"]


def test_every_kubernetes_call_carries_a_timeout():
    """Dans kube/real.py, tout appel direct d'une API porte `_request_timeout` ;
    les listes passent par `_list`, qui le pose."""
    apis = {"core", "apps", "net", "rbac", "custom", "version"}
    direct = []
    for node in ast.walk(ast.parse(REAL.read_text())):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Attribute)
            and node.func.value.attr in apis
        ):
            direct.append(node)
            assert "_request_timeout" in {k.arg for k in node.keywords}, node.func.attr
            assert not node.func.attr.startswith("list_") or "custom" in node.func.value.attr
    assert len(direct) >= 4
    assert "_request_timeout=self.timeout" in REAL.read_text()


def test_timeouts_become_a_clear_refusal():
    import urllib3

    from k3s_ai_ops.errors import ApiUnavailableError

    @real._translate
    def slow():
        raise urllib3.exceptions.ReadTimeoutError(None, "/api", "trop lent")

    with pytest.raises(ApiUnavailableError, match="délai"):
        slow()


# --- plafond des réponses -----------------------------------------------------------------


def test_lists_are_capped_and_marked_truncated(kube):
    ops = make(kube, max_items=2)
    result = ops.list_pods("demo")
    assert len(result["pods"]) == 2
    assert result["truncated"] is True
    assert result["truncated_detail"] == [f"pods : 2 rendus sur {len(kube.pods)}"]
    assert ops.audit.read()[-1]["truncated"] is True


def test_small_answers_are_not_marked(kube):
    assert "truncated" not in make(kube).list_pods("demo")


def test_answers_are_bounded_in_bytes(kube):
    kube.events = [Event("demo", "Warning", "R", "m" * 500, f"Pod/p{i}") for i in range(90)]
    ops = make(kube, max_items=1000, max_response_bytes=8000)
    result = ops.get_events("demo")
    assert len(json.dumps(result, ensure_ascii=False).encode()) <= 8000 + 200  # + la mention
    assert 0 < len(result["events"]) < 90 and result["truncated"] is True
    assert "rendus sur 90" in result["truncated_detail"][0]


def test_bound_result_units():
    assert bound_result({"a": [1, 2, 3], "n": 1}, 2, 10_000) == (
        {"a": [1, 2], "n": 1},
        ["a : 2 rendus sur 3"],
    )
    assert bound_result({"a": [1]}, 5, 10_000) == ({"a": [1]}, [])
    big, notes = bound_result({"yaml": "x" * 5000, "ok": 1}, 5, 1000)
    assert big == {"ok": 1} and "1000 octets" in notes[0]


def test_truncations_are_counted(kube):
    def value() -> float:
        return REGISTRY.get_sample_value("k3s_ai_ops_truncations_total", {"tool": "list_pods"}) or 0

    before = value()
    make(kube, max_items=1).list_pods("demo")
    assert value() == before + 1


def test_diagnosis_reads_logs_of_a_few_pods_only(kube):
    template = next(p for p in kube.pods if p.name.startswith("crashy"))
    for i in range(20):
        kube.pods.append(Pod("demo", f"crashy-x-{i}", "Running", containers=template.containers))
    reads = count_calls(kube, "get_logs")
    report = make(kube, log_namespaces="demo").diagnose_namespace("demo")
    assert len(report["logs"]) == 5 and "5 pods" in report["logs_note"]
    assert len(reads) <= 10


def test_cluster_wide_audit_lists_pods_once_not_once_per_namespace(kube):
    kube.namespaces += [f"equipe-{i}" for i in range(50)]
    calls = count_calls(kube, "list_pods")
    make(kube).audit_security()
    assert calls == [(None,)]


# --- cache --------------------------------------------------------------------------------


def test_ttl_cache_expires():
    clock = Clock()
    cache = TTLCache(5, clock)
    cache.put("k", 1)
    assert cache.get("k") == (True, 1)
    clock.now = 5.1
    assert cache.get("k") == (False, None)


def test_repeated_reads_hit_the_cluster_once(kube):
    ops = make(kube, cache_ttl_seconds=5)
    pods, nodes = count_calls(kube, "list_pods"), count_calls(kube, "list_nodes")
    for _ in range(5):
        ops.diagnose_namespace("demo")
        ops.list_pods("demo")
    assert len(pods) == 1 and len(nodes) == 1


def test_cache_expires_after_its_ttl(kube):
    clock = Clock()
    gw = GovernedKube(kube, Settings(cache_ttl_seconds=5), clock)
    calls = count_calls(kube, "list_nodes")
    with limits.reading():
        gw.list_nodes()
        gw.list_nodes()
        clock.now = 6
        gw.list_nodes()
    assert len(calls) == 2


def test_a_write_plan_never_reads_the_cache(kube):
    """Le plan d'une écriture montre l'état réel, pas un état gardé."""
    ops = make(kube, cache_ttl_seconds=60, write_namespaces="demo")
    calls = count_calls(kube, "list_network_policies")
    ops.audit_security("demo")  # met la liste en cache
    ops.apply_network_policy("demo")
    ops.apply_network_policy("demo")
    assert len(calls) == 3


def test_a_write_empties_the_cache(kube):
    ops = make(kube, cache_ttl_seconds=60, write_namespaces="demo")
    ops.recommend_resources("demo")
    ops.confirm_action(ops.scale_workload("demo", "api", 3)["token"])
    api = next(r for r in ops.recommend_resources("demo")["recommendations"] if r["name"] == "api")
    assert api["replicas"] == 3


# --- concurrence --------------------------------------------------------------------------


def test_simultaneous_kubernetes_calls_are_bounded(kube):
    gw = GovernedKube(kube, Settings(kube_max_concurrency=2, cache_ttl_seconds=0))
    running, peak, lock = 0, 0, threading.Lock()

    def slow_list_nodes():
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.05)
        with lock:
            running -= 1
        return []

    kube.list_nodes = slow_list_nodes
    threads = [threading.Thread(target=gw.list_nodes) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert peak == 2


def test_a_call_that_cannot_get_a_slot_is_refused_not_queued_forever(kube):
    gw = GovernedKube(kube, Settings(kube_max_concurrency=1, kube_timeout_seconds=0.05))
    release = threading.Event()
    kube.list_nodes = lambda: release.wait(2) and []
    holder = threading.Thread(target=gw.list_nodes)
    holder.start()
    time.sleep(0.02)
    with pytest.raises(BusyError):
        gw.list_nodes()
    release.set()
    holder.join()


# --- débit par client ---------------------------------------------------------------------


def test_rate_limiter_allows_a_burst_then_refuses_then_refills():
    clock = Clock()
    limiter = RateLimiter(60, clock)  # rafale de 20, puis 1 par seconde
    for _ in range(20):
        limiter.check("alice")
    with pytest.raises(RateLimitedError, match="60 par minute"):
        limiter.check("alice")
    limiter.check("bob")  # un autre client n'est pas pénalisé
    clock.now = 2
    limiter.check("alice")
    limiter.check("alice")
    with pytest.raises(RateLimitedError):
        limiter.check("alice")


def test_rate_limiter_can_be_disabled():
    limiter = RateLimiter(0)
    for _ in range(1000):
        limiter.check("alice")


def test_too_many_tool_calls_are_refused_and_audited(kube):
    ops = make(kube, rate_limit_per_minute=6, write_namespaces="demo")  # rafale de 2
    ops.list_nodes()
    ops.list_nodes()
    with pytest.raises(RateLimitedError):
        ops.list_nodes()
    with pytest.raises(RateLimitedError):
        ops.scale_workload("demo", "api", 3)
    entries = ops.audit.read()[-2:]
    assert [(e["tool"], e["outcome"], e["error"]) for e in entries] == [
        ("list_nodes", "refuse", "debit_depasse"),
        ("scale_workload", "refuse", "debit_depasse"),
    ]


def test_each_client_has_its_own_budget(kube):
    ops = make(kube, rate_limit_per_minute=3)  # rafale de 1
    for client in ("alice", "bob"):
        token = limits.CLIENT.set(client)
        try:
            ops.list_nodes()
            with pytest.raises(RateLimitedError):
                ops.list_nodes()
        finally:
            limits.CLIENT.reset(token)


def test_refusals_are_counted_by_reason(kube):
    def value() -> float:
        return (
            REGISTRY.get_sample_value("k3s_ai_ops_refusals_total", {"reason": "logs_refuses"}) or 0
        )

    before = value()
    with pytest.raises(Exception, match="Logs refusés"):
        make(kube).get_logs("demo", "x")
    assert value() == before + 1
