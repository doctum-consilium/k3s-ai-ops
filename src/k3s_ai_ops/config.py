"""Réglages lus dans les variables d'environnement."""

from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

SYSTEM_NAMESPACES = frozenset({"kube-system", "kube-public", "kube-node-lease"})


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore")

    # LLM : toute API compatible OpenAI (LiteLLM, Ollama, llama.cpp, API externe).
    llm_base_url: str = "http://localhost:11434/v1"
    llm_model: str = "local-model"
    llm_api_key: str = ""
    llm_mode: Literal["mock", "live"] = "mock"

    # Cluster : « real » parle à l'API Kubernetes, « fake » à un cluster en mémoire.
    kube_mode: Literal["real", "fake"] = "real"
    prometheus_url: str = ""

    # Garde-fous.
    dry_run: bool = False
    write_namespaces: str = ""  # liste séparée par des virgules ; vide = aucune écriture
    own_namespace: str = "k3s-ai-ops"
    confirmation_ttl_seconds: int = 300
    max_replicas: int = 20
    audit_log_path: Path = Path("audit.jsonl")
    actor: str = "client-mcp"

    # Serveur HTTP.
    host: str = "127.0.0.1"
    port: int = 8080
    allowed_hosts: str = ""  # en-têtes Host acceptés en plus de localhost

    @property
    def writable_namespaces(self) -> frozenset[str]:
        asked = {n.strip() for n in self.write_namespaces.split(",") if n.strip()}
        return frozenset(asked - SYSTEM_NAMESPACES - {self.own_namespace})
