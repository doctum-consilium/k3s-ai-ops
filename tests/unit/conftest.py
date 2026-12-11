import pytest

from k3s_ai_ops.config import Settings
from k3s_ai_ops.kube.fake import FakeKube, demo_cluster
from k3s_ai_ops.ops import Ops


@pytest.fixture
def kube() -> FakeKube:
    return demo_cluster()


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        kube_mode="fake",
        llm_mode="mock",
        write_namespaces="demo",
        log_namespaces="demo",
        cache_ttl_seconds=0,
        rate_limit_per_minute=0,
        audit_log_path=tmp_path / "audit.jsonl",
        dry_run=False,
    )


@pytest.fixture
def ops(settings, kube) -> Ops:
    return Ops(settings, kube)


def outcomes(ops: Ops) -> list[tuple[str, str]]:
    return [(e["tool"], e["outcome"]) for e in ops.audit.read()]
