from k3s_ai_ops.diagnostic.detectors import detect_node_issues, detect_pod_issues, diagnose
from k3s_ai_ops.kube.gateway import Container, Node, Pod


def codes(findings) -> set[str]:
    return {f.code for f in findings}


def pod(**container) -> Pod:
    return Pod("demo", "p", "Running", containers=[Container("app", "busybox:1.36", **container)])


def test_crash_loop_detected():
    found = detect_pod_issues([pod(waiting_reason="CrashLoopBackOff", restart_count=7)])
    assert codes(found) == {"CRASH_LOOP"}
    assert "7 redémarrages" in found[0].message


def test_crash_loop_detected_between_two_restarts():
    """Vu sur k3d : entre deux relances, l'état est « terminé : Error », sans CrashLoopBackOff."""
    between = pod(ready=False, restart_count=4, terminated_reason="Error")
    assert codes(detect_pod_issues([between])) == {"CRASH_LOOP"}


def test_one_failed_start_is_not_yet_a_crash_loop():
    assert detect_pod_issues([pod(ready=False, restart_count=1, terminated_reason="Error")]) == []


def test_oom_wins_over_crash_loop_and_reports_the_limit():
    found = detect_pod_issues(
        [
            pod(
                waiting_reason="CrashLoopBackOff",
                last_terminated_reason="OOMKilled",
                limits={"memory": "32Mi"},
            )
        ]
    )
    assert codes(found) == {"OOM_KILLED"}
    assert "32Mi" in found[0].message


def test_pending_unschedulable_detected():
    p = Pod("demo", "p", "Pending", unschedulable_message="0/3 nodes: Insufficient memory")
    assert codes(detect_pod_issues([p])) == {"PENDING_UNSCHEDULABLE"}


def test_pending_while_starting_is_not_a_problem():
    assert detect_pod_issues([Pod("demo", "p", "Pending")]) == []


def test_image_pull_detected():
    assert codes(detect_pod_issues([pod(waiting_reason="ImagePullBackOff")])) == {"IMAGE_PULL"}


def test_healthy_pod_raises_nothing():
    assert detect_pod_issues([pod()]) == []


def test_node_pressure_and_not_ready_detected():
    nodes = [Node("a"), Node("b", ready=False), Node("c", pressures=["DiskPressure"])]
    found = detect_node_issues(nodes)
    assert [(f.target, f.code) for f in found] == [
        ("Node/b", "NODE_NOT_READY"),
        ("Node/c", "NODE_PRESSURE"),
    ]


def test_diagnose_demo_cluster_finds_every_planted_failure(kube):
    report = diagnose(kube, "demo")
    assert report["healthy"] is False
    assert {f["code"] for f in report["findings"]} == {
        "CRASH_LOOP",
        "OOM_KILLED",
        "PENDING_UNSCHEDULABLE",
        "NODE_PRESSURE",
    }
    assert "DATABASE_URL" in report["logs"]["crashy-5d9c7b6f4-aaaaa"]
    assert all(e["type"] == "Warning" for e in report["warning_events"])
    assert report["warning_events"][0]["reason"] == "BackOff"  # trié par fréquence


def test_diagnose_healthy_namespace(kube):
    kube.nodes = [Node("a")]
    kube.pods = [p for p in kube.pods if p.workload_name == "api"]
    assert diagnose(kube, "demo")["healthy"] is True


def test_purged_previous_logs_fall_back_to_current_ones(kube, monkeypatch):
    """Vu sur k3d : le kubelet répond 200 avec un message d'excuse, pas avec des logs."""

    def get_logs(namespace, pod, container=None, tail=50, previous=False):
        if previous:
            return "unable to retrieve container logs for containerd://0d3a84"
        return "Erreur : variable DATABASE_URL absente"

    monkeypatch.setattr(kube, "get_logs", get_logs)
    logs = diagnose(kube, "demo")["logs"]
    assert logs["crashy-5d9c7b6f4-aaaaa"] == "Erreur : variable DATABASE_URL absente"
