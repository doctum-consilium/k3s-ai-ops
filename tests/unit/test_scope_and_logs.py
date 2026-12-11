"""Périmètre de lecture, logs fermés par défaut, masquage des secrets."""

import pytest

from k3s_ai_ops.config import Settings
from k3s_ai_ops.errors import LogsNotAllowedError, NamespaceNotAllowedError
from k3s_ai_ops.guardrails.redact import MASK, bound_logs, redact
from k3s_ai_ops.kube.gateway import Event, Pod
from k3s_ai_ops.ops import Ops

from .conftest import outcomes

POD = "crashy-5d9c7b6f4-aaaaa"


def make(kube, tmp_path, **overrides) -> Ops:
    defaults = {"kube_mode": "fake", "cache_ttl_seconds": 0, "rate_limit_per_minute": 0}
    return Ops(Settings(**(defaults | overrides)), kube)


# --- logs : fermés par défaut -------------------------------------------------------------


def test_logs_are_closed_by_default(kube, tmp_path):
    ops = make(kube, tmp_path)
    assert Settings().log_namespaces == ""
    with pytest.raises(LogsNotAllowedError) as refusal:
        ops.get_logs("demo", POD)
    assert refusal.value.code == "logs_refuses"
    assert "LOG_NAMESPACES" in str(refusal.value)


def test_log_refusal_is_audited(kube, tmp_path):
    ops = make(kube, tmp_path)
    with pytest.raises(LogsNotAllowedError):
        ops.get_logs("demo", POD)
    entry = ops.audit.read()[-1]
    assert (entry["tool"], entry["outcome"], entry["error"]) == (
        "get_logs",
        "refuse",
        "logs_refuses",
    )
    assert entry["args"]["namespace"] == "demo"


def test_logs_readable_only_in_listed_namespaces(kube, tmp_path):
    kube.logs[("default", "web-1")] = "bonjour\n"
    ops = make(kube, tmp_path, log_namespaces="demo")
    assert "DATABASE_URL" in ops.get_logs("demo", POD)["logs"]
    with pytest.raises(LogsNotAllowedError):
        ops.get_logs("default", "web-1")


def test_denied_namespace_wins_over_log_namespaces(kube, tmp_path):
    ops = make(kube, tmp_path, log_namespaces="demo", deny_namespaces="demo")
    with pytest.raises(NamespaceNotAllowedError):
        ops.get_logs("demo", POD)


def test_diagnosis_works_without_logs_and_says_so(kube, tmp_path):
    ops = make(kube, tmp_path)
    report = ops.diagnose_namespace("demo")
    assert {"CRASH_LOOP", "OOM_KILLED"} <= {f["code"] for f in report["findings"]}
    assert report["logs"] == {}
    assert "LOG_NAMESPACES" in report["logs_note"]


def test_no_module_can_read_logs_around_the_scope(kube, tmp_path):
    """Les modules métier ne tiennent que la passerelle gouvernée."""
    ops = make(kube, tmp_path)
    with pytest.raises(LogsNotAllowedError):
        ops.gw.get_logs("demo", POD)
    assert ops.guard.gw is ops.gw


# --- périmètre de lecture -----------------------------------------------------------------


def test_denied_namespace_is_refused_and_audited(kube, tmp_path):
    ops = make(kube, tmp_path, deny_namespaces="kube-system, demo")
    for call in (
        lambda: ops.list_pods("demo"),
        lambda: ops.get_events("demo"),
        lambda: ops.diagnose_namespace("demo"),
        lambda: ops.recommend_resources("demo"),
        lambda: ops.audit_security("demo"),
    ):
        with pytest.raises(NamespaceNotAllowedError, match="Lecture refusée"):
            call()
    assert set(outcomes(ops)) == {
        (tool, "refuse")
        for tool in (
            "list_pods",
            "get_events",
            "diagnose_namespace",
            "recommend_resources",
            "audit_security",
        )
    }


def test_read_namespaces_is_an_allowlist(kube, tmp_path):
    kube.pods.append(Pod("default", "web-1", "Running"))
    ops = make(kube, tmp_path, read_namespaces="default")
    assert [p["name"] for p in ops.list_pods()["pods"]] == ["web-1"]
    assert ops.list_pods("default")["pods"]
    with pytest.raises(NamespaceNotAllowedError):
        ops.list_pods("demo")


def test_listing_everything_hides_denied_namespaces(kube, tmp_path):
    kube.pods.append(Pod("default", "web-1", "Running"))
    ops = make(kube, tmp_path, deny_namespaces="demo")
    assert {p["namespace"] for p in ops.list_pods()["pods"]} == {"default"}
    assert ops.audit_security()["namespaces"] == ["default"]


def test_everything_is_readable_by_default_except_logs(kube, tmp_path):
    ops = make(kube, tmp_path)
    assert len(ops.list_pods()["pods"]) == len(kube.pods)


def test_write_refused_in_a_denied_namespace(kube, tmp_path):
    ops = make(kube, tmp_path, write_namespaces="demo", deny_namespaces="demo")
    assert ops.settings.writable_namespaces == frozenset()
    with pytest.raises(NamespaceNotAllowedError):
        ops.scale_workload("demo", "api", 3)


# --- masquage -------------------------------------------------------------------------------

# Valeurs factices, assemblées ici pour qu'aucune ne ressemble à un vrai secret dans le dépôt.
FAKE_AWS_KEY = "AKIA" + "EXEMPLEFACTICE00"
FAKE_JWT = ".".join(["eyJ" + "hbGciOiJub25lIn0", "eyJ" + "zdWIiOiJmYWN0aWNlIn0", "c2lnbmF0dXJl"])
FAKE_BEARER = "jeton-factice-0123456789"

EXAMPLES = [
    (f"Authorization: Bearer {FAKE_BEARER}", FAKE_BEARER),
    ("connexion avec password=motdepasse-factice ok", "motdepasse-factice"),
    ('{"user": "app", "password": "motdepasse-factice"}', "motdepasse-factice"),
    ("DB_PASSWORD: motdepasse-factice", "motdepasse-factice"),
    ("api_key=cle-factice-123 envoyée", "cle-factice-123"),
    ("client_secret = 'secret-factice'", "secret-factice"),
    (f"aws_access_key_id {FAKE_AWS_KEY}", FAKE_AWS_KEY),
    (f"jeton reçu : {FAKE_JWT}", FAKE_JWT),
    ("postgresql://app:motdepasse-factice@db.interne:5432/base", "motdepasse-factice"),
    ("redis://:motdepasse-factice@cache:6379/0", "motdepasse-factice"),
    ("mongodb+srv://app:motdepasse-factice@mongo/base", "motdepasse-factice"),
    ("-----BEGIN RSA PRIVATE KEY-----\nMIIfactice\n-----END RSA PRIVATE KEY-----", "MIIfactice"),
    ("token ghp_" + "factice0123456789ABCDEF", "factice0123456789ABCDEF"),
]


@pytest.mark.parametrize(("line", "secret"), EXAMPLES)
def test_redaction_examples(line, secret):
    masked, count = redact(line)
    assert secret not in masked
    assert MASK in masked and count >= 1


@pytest.mark.parametrize(
    "line",
    [
        "Erreur : variable DATABASE_URL absente",
        "GET /healthz 200 12ms",
        "connexion à https://api.interne:8443/v1/items réussie",
        "2026-12-11T10:00:00Z INFO démarrage du service en 1.2 s",
    ],
)
def test_ordinary_lines_are_left_alone(line):
    assert redact(line) == (line, 0)


def test_connection_string_keeps_what_helps_the_diagnosis():
    masked, _ = redact("postgresql://app:motdepasse-factice@db.interne:5432/base")
    assert masked == f"postgresql://app:{MASK}@db.interne:5432/base"


def test_logs_returned_by_the_tool_are_masked(kube, tmp_path):
    kube.logs[("demo", POD)] = f"démarrage\npassword=motdepasse-factice\nBearer {FAKE_BEARER}\n"
    ops = make(kube, tmp_path, log_namespaces="demo")
    logs = ops.get_logs("demo", POD)["logs"]
    assert "motdepasse-factice" not in logs and FAKE_BEARER not in logs
    assert "démarrage" in logs
    # Le diagnostic lit les logs par le même chemin.
    assert "motdepasse-factice" not in str(ops.diagnose_namespace("demo")["logs"])


def test_event_messages_are_masked(kube, tmp_path):
    kube.events.append(Event("demo", "Warning", "Failed", "env TOKEN=jeton-factice-123", "Pod/x"))
    ops = make(kube, tmp_path)
    assert "jeton-factice-123" not in str(ops.get_events("demo"))


# --- bornage des logs -----------------------------------------------------------------------


def test_bound_logs_keeps_the_last_lines():
    text = "\n".join(f"ligne {i}" for i in range(1000))
    kept, cut = bound_logs(text, max_lines=3, max_bytes=10_000)
    assert kept.splitlines() == ["ligne 997", "ligne 998", "ligne 999"] and cut


def test_bound_logs_keeps_the_last_bytes_on_a_line_boundary():
    text = "\n".join("x" * 100 for _ in range(50))
    kept, cut = bound_logs(text, max_lines=100, max_bytes=250)
    assert cut and len(kept.encode()) <= 250
    assert set(kept.splitlines()) == {"x" * 100}


def test_short_logs_are_untouched():
    assert bound_logs("a\nb", 10, 100) == ("a\nb", False)


def test_tool_logs_are_bounded_in_lines_and_bytes(kube, tmp_path):
    kube.logs[("demo", POD)] = "\n".join(f"ligne {i:05d} " + "x" * 80 for i in range(5000))
    ops = make(kube, tmp_path, log_namespaces="demo", log_max_lines=50, log_max_bytes=1000)
    result = ops.get_logs("demo", POD, tail=100_000)
    assert len(result["logs"].encode()) <= 1000
    assert result["logs"].splitlines()[-1].startswith("ligne 04999")
    assert result["truncated"] is True
    assert ops.audit.read()[-1]["truncated"] is True
