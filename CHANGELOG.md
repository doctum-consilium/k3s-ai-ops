# Journal des changements

Format inspiré de [Keep a Changelog](https://keepachangelog.com/fr/1.1.0/). Versions selon [SemVer](https://semver.org/lang/fr/).

## [0.2.0] — non publiée

Début d'industrialisation : le serveur peut tourner en lecture seule sur un cluster partagé. Mode d'emploi : [docs/PRODUCTION.md](docs/PRODUCTION.md).

### Ajouté

- Périmètre de lecture : `READ_NAMESPACES`, `DENY_NAMESPACES`.
- Logs fermés par défaut : `LOG_NAMESPACES`, bornes `LOG_MAX_LINES` et `LOG_MAX_BYTES`, masquage de ce qui ressemble à un secret.
- Bornes sur l'API Kubernetes : délai par appel, listes paginées et plafonnées, cache court, appels simultanés bornés, débit par client.
- Réponses d'outils bornées (`MAX_ITEMS`, `MAX_RESPONSE_BYTES`), avec la mention `truncated`.
- Mode lecture seule franc : sans `WRITE_NAMESPACES`, les outils d'écriture ne sont pas exposés (`EXPOSE_WRITE_TOOLS`).
- Authentification HTTP par jeton Bearer (`MCP_AUTH_TOKEN`) ; acteur de l'audit lu dans `TRUSTED_USER_HEADER`.
- `/readyz` (l'API Kubernetes répond) et `/version` ; métriques de durée, de refus et de troncature ; journaux JSON.
- Overlay `deploy/kustomize/overlays/production-example` : priorité basse, quota, réseau fermé.
- CI : `pip-audit`, Trivy, SBOM ; publication de l'image sur GHCR par tag, avec attestation de provenance.
- Tableau de bord web en lecture seule, servi à `/` : nœuds, diagnostic, audit de sécurité, recommandations, garde-fous actifs, journal d'audit. Son API (`/ui/api/...`, GET seulement) passe par les garde-fous des outils, n'a aucune route d'écriture et ne lit aucun log. En-têtes de sécurité, dont une Content-Security-Policy `default-src 'self'`.
- Outil de lecture `list_namespaces` : les namespaces du périmètre de lecture.

### Changé

- **Les logs ne sont plus lisibles par défaut.** Poser `LOG_NAMESPACES`, et un RoleBinding vers le ClusterRole `k3s-ai-ops-logs` dans chaque namespace ouvert.
- **Le journal d'audit n'écrit plus de fichier par défaut.** Il sort sur la sortie standard du serveur HTTP (sortie d'erreur en transport stdio) et reste en mémoire (1 000 lignes). `AUDIT_LOG_PATH` rétablit le fichier.
- Le ClusterRole d'écriture quitte la base kustomize pour `deploy/kustomize/write` : la base est en lecture seule.
- La base kustomize ne monte plus de volume ; le conteneur a une limite CPU.
- Sans namespace ouvert à l'écriture, le serveur expose 11 outils de lecture au lieu de 10 (`list_namespaces`).
- `/healthz` rend aussi `read_only`. La sonde de disponibilité du pod passe à `/readyz`.

## [0.1.0] — 2026-12-10

Première version : serveur MCP de diagnostic, d'optimisation et d'audit de sécurité pour k3s, avec garde-fous (liste blanche, confirmation en deux temps, essai à blanc, dry-run, audit, retour arrière).
