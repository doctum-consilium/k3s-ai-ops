"""Masque ce qui ressemble à un secret dans un texte rendu au modèle, et borne les logs.

Ce filtre est une seconde barrière : la première est LOG_NAMESPACES. Il reconnaît
des formes courantes, pas tous les secrets possibles.
"""

import re

MASK = "[MASQUÉ]"

_KEYWORDS = (
    r"pass(?:word|wd)?|pwd|secret|token|api[_-]?key|apikey|access[_-]?key|private[_-]?key"
    r"|authorization|credential"
)
_RULES: list[tuple[re.Pattern[str], str]] = [
    # Clé privée au format PEM, sur une ou plusieurs lignes.
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S
        ),
        MASK,
    ),
    # Jeton Bearer.
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{8,}"), rf"\1 {MASK}"),
    # JWT : trois segments en base64url, le premier commence par {" encodé.
    (re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*"), MASK),
    # Identifiant de clé d'accès AWS.
    (re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"), MASK),
    # Jetons à préfixe connu (forges, fournisseurs d'API).
    (re.compile(r"\b(?:gh[pousr]_|glpat-|sk-|xox[abp]-)[A-Za-z0-9_-]{16,}"), MASK),
    # Chaîne de connexion : schéma://utilisateur:motdepasse@hôte
    (re.compile(r"\b([a-z][a-z0-9+.-]*://[^\s:/@]*):[^\s@/]+@"), rf"\1:{MASK}@"),
    # clé=valeur, clé: valeur, "clé": "valeur" quand la clé évoque un secret.
    (
        re.compile(
            rf"(?i)([\w.-]*(?:{_KEYWORDS})[\w.-]*[\"']?\s*[=:]\s*[\"']?)(?!\[MASQUÉ\])[^\s\"',;&]+"
        ),
        rf"\1{MASK}",
    ),
]


def redact(text: str) -> tuple[str, int]:
    """Rend le texte masqué et le nombre de masquages faits."""
    total = 0
    for pattern, replacement in _RULES:
        text, count = pattern.subn(replacement, text)
        total += count
    return text, total


def bound_logs(text: str, max_lines: int, max_bytes: int) -> tuple[str, bool]:
    """Garde la fin des logs : au plus `max_lines` lignes et `max_bytes` octets."""
    lines = text.splitlines()
    cut = len(lines) > max_lines
    kept = "\n".join(lines[-max_lines:])
    raw = kept.encode()
    if len(raw) > max_bytes:
        cut = True
        kept = raw[-max_bytes:].decode(errors="ignore")
        if "\n" in kept:  # la première ligne est sans doute coupée : on la retire
            kept = kept.split("\n", 1)[1]
    return kept, cut
