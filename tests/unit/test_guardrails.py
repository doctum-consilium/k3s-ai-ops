"""Les cinq garde-fous : liste blanche, namespaces, confirmation, dry-run, audit."""

import inspect
import json

import pytest

from k3s_ai_ops.config import Settings
from k3s_ai_ops.errors import (
    ConfirmationError,
    InvalidRequestError,
    NamespaceNotAllowedError,
    ToolNotAllowedError,
)
from k3s_ai_ops.guardrails.confirmation import ConfirmationStore
from k3s_ai_ops.kube.gateway import KubeGateway
from k3s_ai_ops.ops import Ops
from k3s_ai_ops.registry import ALLOWLIST, Level, require

from .conftest import outcomes

# --- liste blanche ---------------------------------------------------------------


def test_unknown_tool_is_refused(ops):
    with pytest.raises(ToolNotAllowedError):
        ops.guard.read("delete_namespace", {}, lambda: "jamais exécuté")
    assert outcomes(ops) == [("delete_namespace", "refuse")]


def test_write_tool_cannot_run_as_a_read(ops):
    with pytest.raises(ToolNotAllowedError):
        ops.guard.read("scale_workload", {}, lambda: "jamais exécuté")


def test_action_outside_allowlist_cannot_be_registered(ops):
    class DeletePods:
        name = "delete_pods"

    with pytest.raises(ToolNotAllowedError):
        ops.guard.register(DeletePods())


def test_every_allowlisted_tool_exists_on_ops_and_nothing_else():
    public = {n for n, _ in inspect.getmembers(Ops, inspect.isfunction) if not n.startswith("_")}
    assert public == set(ALLOWLIST)


def test_allowlist_has_no_destructive_or_secret_tool():
    for name in ALLOWLIST:
        assert not any(word in name for word in ("delete", "secret", "exec"))


def test_gateway_cannot_delete_or_read_secrets():
    methods = [n for n in dir(KubeGateway) if not n.startswith("_")]
    assert not any(word in m for m in methods for word in ("delete", "secret", "exec"))


def test_require_checks_level():
    require("list_pods", Level.READ)
    with pytest.raises(ToolNotAllowedError):
        require("list_pods", Level.WRITE)


# --- namespaces ouverts à l'écriture -----------------------------------------------


def test_write_refused_outside_write_namespaces(ops):
    with pytest.raises(NamespaceNotAllowedError):
        ops.scale_workload("default", "api", 3)
    assert outcomes(ops) == [("scale_workload", "refuse")]


def test_system_and_own_namespaces_never_writable():
    settings = Settings(write_namespaces="demo, kube-system,k3s-ai-ops")
    assert settings.writable_namespaces == {"demo"}


def test_no_write_namespace_by_default():
    assert Settings(write_namespaces="").writable_namespaces == frozenset()


# --- confirmation en deux temps ------------------------------------------------------


def test_write_does_nothing_before_confirmation(ops, kube):
    plan = ops.scale_workload("demo", "api", 3)
    assert plan["status"] == "confirmation_requise"
    assert plan["plan"]["before"] == {"replicas": 2}
    assert kube.writes == []
    assert kube.get_workload("Deployment", "demo", "api").replicas == 2


def test_confirmation_executes_and_token_is_single_use(ops, kube):
    token = ops.scale_workload("demo", "api", 3)["token"]
    assert ops.confirm_action(token)["status"] == "execute"
    assert kube.get_workload("Deployment", "demo", "api").replicas == 3
    with pytest.raises(ConfirmationError):
        ops.confirm_action(token)
    assert len(kube.writes) == 1


def test_unknown_token_is_refused(ops, kube):
    with pytest.raises(ConfirmationError):
        ops.confirm_action("jeton-invente")
    assert kube.writes == []
    assert outcomes(ops) == [("confirm_action", "refuse")]


def test_expired_token_is_refused():
    now = [0.0]
    store = ConfirmationStore(ttl_seconds=300, clock=lambda: now[0])
    token = store.issue("scale_workload", {"replicas": 3}).token
    now[0] = 301
    with pytest.raises(ConfirmationError, match="expiré"):
        store.consume(token)


def test_token_runs_the_stored_request_not_a_later_one(ops, kube):
    """Le jeton est lié aux arguments exacts : les modifier après coup ne change rien."""
    args = {"namespace": "demo", "name": "api", "kind": "Deployment", "replicas": 3}
    plan = ops.guard.plan_write("scale_workload", args)
    args["replicas"] = 20  # l'appelant triche après avoir obtenu le jeton
    ops.confirm_action(plan["token"])
    assert kube.get_workload("Deployment", "demo", "api").replicas == 3


def test_two_plans_give_two_distinct_tokens(ops):
    first = ops.scale_workload("demo", "api", 3)
    second = ops.scale_workload("demo", "api", 4)
    assert first["token"] != second["token"]
    assert first["fingerprint"] != second["fingerprint"]


# --- dry-run -------------------------------------------------------------------------


def test_dry_run_blocks_writes_even_with_valid_token(settings, kube):
    ops = Ops(settings.model_copy(update={"dry_run": True}), kube)
    token = ops.scale_workload("demo", "api", 3)["token"]
    result = ops.confirm_action(token)
    assert result["status"] == "dry_run"
    assert kube.writes == []
    assert outcomes(ops)[-1] == ("scale_workload", "dry_run")


def test_plan_runs_a_server_side_dry_run(ops, kube, monkeypatch):
    seen = []
    original = kube.patch_workload

    def spy(*args, dry_run=False, **kwargs):
        seen.append(dry_run)
        return original(*args, dry_run=dry_run, **kwargs)

    monkeypatch.setattr(kube, "patch_workload", spy)
    ops.scale_workload("demo", "api", 3)
    assert seen == [True]


# --- journal d'audit -------------------------------------------------------------------


def test_every_call_leaves_one_json_line(ops, settings):
    ops.list_nodes()
    token = ops.scale_workload("demo", "api", 3)["token"]
    ops.confirm_action(token)
    with pytest.raises(NamespaceNotAllowedError):
        ops.restart_workload("kube-system", "coredns")

    lines = settings.audit_log_path.read_text().splitlines()
    entries = [json.loads(line) for line in lines]
    assert [(e["tool"], e["outcome"]) for e in entries] == [
        ("list_nodes", "ok"),
        ("scale_workload", "planifie"),
        ("scale_workload", "ok"),
        ("restart_workload", "refuse"),
    ]
    assert all({"id", "ts", "actor", "tool", "level", "args", "outcome"} <= set(e) for e in entries)


def test_executed_write_records_previous_state_and_rollback(ops):
    ops.confirm_action(ops.scale_workload("demo", "api", 3)["token"])
    entry = ops.audit.read()[-1]
    assert entry["before"] == {"replicas": 2}
    assert entry["after"] == {"replicas": 3}
    assert entry["rollback"]["args"]["replicas"] == 2


def test_audit_never_stores_tokens(ops, settings):
    token = ops.scale_workload("demo", "api", 3)["token"]
    ops.confirm_action(token)
    assert token not in settings.audit_log_path.read_text()


# --- retour arrière ----------------------------------------------------------------------


def test_rollback_restores_previous_state_after_its_own_confirmation(ops, kube):
    done = ops.confirm_action(ops.scale_workload("demo", "api", 5)["token"])
    plan = ops.rollback_action(done["audit_id"])
    assert plan["status"] == "confirmation_requise"
    assert kube.get_workload("Deployment", "demo", "api").replicas == 5  # pas encore
    ops.confirm_action(plan["token"])
    assert kube.get_workload("Deployment", "demo", "api").replicas == 2


def test_rollback_refused_for_a_read_or_unknown_entry(ops):
    ops.list_nodes()
    read_id = ops.audit.read()[-1]["id"]
    with pytest.raises(InvalidRequestError):
        ops.rollback_action(read_id)
    with pytest.raises(Exception, match="Aucune entrée"):
        ops.rollback_action("inconnu")


def test_restart_has_no_tool_rollback_but_documents_the_manual_one(ops):
    done = ops.confirm_action(ops.restart_workload("demo", "api")["token"])
    assert "rollout undo" in done["rollback"]
    with pytest.raises(InvalidRequestError, match="rollout undo"):
        ops.rollback_action(done["audit_id"])
