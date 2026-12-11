"""Réglages lus dans les variables d'environnement."""

from pathlib import Path
from typing import Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .guardrails.scope import ReadScope

SYSTEM_NAMESPACES = frozenset({"kube-system", "kube-public", "kube-node-lease"})


def names(value: str) -> frozenset[str]:
    """« a, b » → {a, b}."""
    return frozenset(n.strip() for n in value.split(",") if n.strip())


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

    # Périmètre de lecture. Listes séparées par des virgules.
    read_namespaces: str = ""  # vide = tous les namespaces, sauf ceux de deny_namespaces
    deny_namespaces: str = ""  # jamais lus ni écrits, quoi que disent les autres listes
    log_namespaces: str = ""  # seuls namespaces dont les logs sont lisibles ; vide = aucun
    log_max_lines: int = 200
    log_max_bytes: int = 16_384

    # Écriture.
    dry_run: bool = False
    write_namespaces: str = ""  # vide = aucune écriture : mode lecture seule
    expose_write_tools: Literal["auto", "always"] = "auto"
    own_namespace: str = "k3s-ai-ops"
    confirmation_ttl_seconds: int = 300
    max_replicas: int = 20

    # Audit. Sans fichier, le journal reste en mémoire et sur la sortie du processus.
    audit_log_path: Path | None = None
    actor: str = "client-mcp"

    # Charge imposée à l'API Kubernetes et taille des réponses.
    kube_timeout_seconds: float = 10
    kube_page_size: int = 100  # objets demandés par page (limit/continue)
    kube_max_objects: int = 1000  # objets lus au plus par liste
    kube_max_concurrency: int = 4  # appels simultanés à l'API
    cache_ttl_seconds: float = 5  # 0 = pas de cache
    rate_limit_per_minute: int = 60  # appels d'outils par client ; 0 = sans limite
    max_items: int = 100  # objets rendus au plus par liste d'une réponse
    max_response_bytes: int = 65_536

    # Serveur HTTP.
    host: str = "127.0.0.1"
    port: int = 8080
    allowed_hosts: str = ""  # en-têtes Host acceptés en plus de localhost
    mcp_auth_token: str = ""  # vide = pas d'authentification
    trusted_user_header: str = ""  # en-tête posé par un proxy d'authentification
    log_format: Literal["json", "text"] = "json"

    @field_validator("audit_log_path", mode="before")
    @classmethod
    def _empty_path_means_none(cls, value: object) -> object:
        return None if value == "" else value

    @property
    def scope(self) -> ReadScope:
        return ReadScope(
            read=names(self.read_namespaces),
            deny=names(self.deny_namespaces),
            logs=names(self.log_namespaces),
        )

    @property
    def writable_namespaces(self) -> frozenset[str]:
        asked = names(self.write_namespaces) - SYSTEM_NAMESPACES - {self.own_namespace}
        return frozenset(n for n in asked if self.scope.readable(n))

    @property
    def read_only(self) -> bool:
        return not self.writable_namespaces

    @property
    def write_tools_exposed(self) -> bool:
        return self.expose_write_tools == "always" or not self.read_only
