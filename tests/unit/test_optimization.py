import httpx
import pytest

from k3s_ai_ops.errors import InvalidRequestError, NotFoundError
from k3s_ai_ops.kube.gateway import Usage
from k3s_ai_ops.kube.prometheus import p95_usage
from k3s_ai_ops.kube.quantity import format_memory, parse_cpu, parse_memory
from k3s_ai_ops.optimization.recommend import recommend


def by_name(recommendations) -> dict:
    return {r["name"]: r for r in recommendations}


# --- quantités --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "millicores"), [("250m", 250), ("1", 1000), ("0.5", 500), ("1500000n", 2)]
)
def test_parse_cpu(text, millicores):
    assert parse_cpu(text) == millicores


@pytest.mark.parametrize(
    ("text", "size"),
    [("128Mi", 128 * 2**20), ("1Gi", 2**30), ("500M", 500 * 10**6), ("1024", 1024)],
)
def test_parse_memory(text, size):
    assert parse_memory(text) == size


def test_unreadable_quantity_is_refused():
    with pytest.raises(InvalidRequestError):
        parse_memory("beaucoup")


def test_format_memory_rounds_up():
    assert format_memory(2**20 + 1) == "2Mi"


# --- recommandations ------------------------------------------------------------------------


def test_recommendation_from_metrics_server(kube):
    api = by_name(recommend(kube, "demo"))["api"]
    # pic : 42 m et 52 Mi ; marge 1,3 → 54,6 m arrondi à 60 m ; 67,6 Mi → 68 Mi ; limite × 1,5
    assert api["proposed"] == {
        "cpu_request": "60m",
        "memory_request": "68Mi",
        "memory_limit": "102Mi",
    }
    assert api["confidence"] == "faible"
    assert api["freed_if_applied"]["cpu"] == "880m"  # (500 − 60) × 2 réplicas


def test_prometheus_source_gives_smaller_margin_and_better_confidence(kube):
    kube.usages = [
        Usage("demo", "api-5d9c7b6f4-aaaaa", "api", 100, 100 * 2**20, "prometheus-p95-7j")
    ]
    api = by_name(recommend(kube, "demo"))["api"]
    assert api["proposed"]["cpu_request"] == "120m"  # 100 × 1,15 = 115 → 120
    assert api["confidence"] == "moyenne"


def test_oom_killed_container_gets_double_memory_limit(kube):
    assert by_name(recommend(kube, "demo"))["leaky"]["proposed"] == {"memory_limit": "64Mi"}


def test_no_measure_no_proposal(kube):
    assert by_name(recommend(kube, "demo"))["greedy"]["proposed"] is None


def test_minimums_are_enforced(kube):
    kube.usages = [Usage("demo", "api-5d9c7b6f4-aaaaa", "api", 1, 2**20)]
    proposed = by_name(recommend(kube, "demo"))["api"]["proposed"]
    assert proposed["cpu_request"] == "10m"
    assert proposed["memory_request"] == "16Mi"


def test_prometheus_query_is_parsed():
    def handler(request: httpx.Request) -> httpx.Response:
        is_cpu = "cpu_usage" in request.url.params["query"]
        value = "0.25" if is_cpu else str(64 * 2**20)
        metric = {"pod": "api-1", "container": "api"}
        return httpx.Response(
            200, json={"data": {"result": [{"metric": metric, "value": [0, value]}]}}
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert p95_usage("http://prom:9090", "demo", client) == [
        Usage("demo", "api-1", "api", 250, 64 * 2**20, "prometheus-p95-7j")
    ]


def test_prometheus_refuses_a_namespace_that_would_alter_the_query():
    with pytest.raises(InvalidRequestError):
        p95_usage("http://prom:9090", 'demo"} or vector(1) #')


# --- actions ------------------------------------------------------------------------------


def confirm(ops, plan):
    return ops.confirm_action(plan["token"])


def test_scale_bounds_and_no_op(ops):
    with pytest.raises(InvalidRequestError):
        ops.scale_workload("demo", "api", 21)
    with pytest.raises(InvalidRequestError):
        ops.scale_workload("demo", "api", -1)
    with pytest.raises(InvalidRequestError, match="déjà"):
        ops.scale_workload("demo", "api", 2)


def test_scale_to_zero_warns(ops):
    assert "arrêté" in ops.scale_workload("demo", "api", 0)["plan"]["warnings"][0]


def test_unknown_workload_or_kind_refused(ops):
    with pytest.raises(NotFoundError):
        ops.scale_workload("demo", "absent", 3)
    with pytest.raises(InvalidRequestError):
        ops.scale_workload("demo", "api", 3, kind="DaemonSet")


def test_restart_sets_annotation_and_warns_single_replica(ops, kube):
    plan = ops.restart_workload("demo", "legacy")
    assert "Un seul réplica" in plan["plan"]["warnings"][0]
    confirm(ops, plan)
    assert kube.get_workload("Deployment", "demo", "legacy").restarted_at is not None


def test_apply_resources_then_rollback(ops, kube):
    plan = ops.apply_resources(
        "demo", "api", "api", cpu_request="60m", memory_request="68Mi", cpu_limit="200m"
    )
    assert plan["plan"]["after"]["requests"] == {"cpu": "60m", "memory": "68Mi"}
    done = confirm(ops, plan)
    container = kube.get_workload("Deployment", "demo", "api").containers[0]
    assert container.requests == {"cpu": "60m", "memory": "68Mi"}
    assert container.limits == {"memory": "1Gi", "cpu": "200m"}

    confirm(ops, ops.rollback_action(done["audit_id"]))
    container = kube.get_workload("Deployment", "demo", "api").containers[0]
    assert container.requests == {"cpu": "500m", "memory": "512Mi"}
    assert container.limits == {"memory": "1Gi"}  # la limite CPU ajoutée est retirée


def test_apply_resources_validations(ops):
    with pytest.raises(InvalidRequestError, match="Aucune valeur"):
        ops.apply_resources("demo", "api", "api")
    with pytest.raises(InvalidRequestError, match="absent"):
        ops.apply_resources("demo", "api", "sidecar", cpu_request="10m")
    with pytest.raises(InvalidRequestError, match="supérieure"):
        ops.apply_resources("demo", "api", "api", memory_request="2Gi")
    with pytest.raises(InvalidRequestError, match="illisible"):
        ops.apply_resources("demo", "api", "api", memory_request="beaucoup")
    with pytest.raises(InvalidRequestError, match="déjà"):
        ops.apply_resources("demo", "api", "api", cpu_request="500m")


def test_move_to_pool_then_rollback(ops, kube):
    kube.nodes[2].pressures = []
    done = confirm(ops, ops.move_to_node_pool("demo", "api", "batch"))
    assert kube.get_workload("Deployment", "demo", "api").node_selector == {"pool": "batch"}
    confirm(ops, ops.rollback_action(done["audit_id"]))
    assert kube.get_workload("Deployment", "demo", "api").node_selector == {}


def test_move_refused_when_no_ready_node_has_the_label(ops, kube):
    with pytest.raises(InvalidRequestError, match="Aucun nœud"):
        ops.move_to_node_pool("demo", "api", "gpu")
    kube.nodes[2].ready = False
    with pytest.raises(InvalidRequestError, match="Aucun nœud"):
        ops.move_to_node_pool("demo", "api", "batch")


def test_move_warns_when_target_node_is_under_pressure(ops):
    warnings = ops.move_to_node_pool("demo", "api", "batch")["plan"]["warnings"]
    assert any("MemoryPressure" in w for w in warnings)
