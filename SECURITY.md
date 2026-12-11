# Sécurité

## Signaler une faille

Ne pas ouvrir d'issue publique. Utiliser le signalement privé de GitHub : onglet **Security** du dépôt, puis **Report a vulnerability**. Décrire la version, la configuration (variables d'environnement, overlay) et les étapes pour reproduire.

Un accusé de réception est envoyé sous sept jours. Le correctif est publié avec une nouvelle version, et la faille est décrite dans le [CHANGELOG](CHANGELOG.md) une fois corrigée.

## Versions suivies

Seule la dernière version publiée reçoit des correctifs.

## Ce qui compte comme une faille

- Lire un Secret, ou des logs hors de `LOG_NAMESPACES`.
- Lire un namespace fermé par `DENY_NAMESPACES` ou absent de `READ_NAMESPACES`.
- Écrire dans le cluster sans plan confirmé, hors de `WRITE_NAMESPACES`, ou en mode lecture seule.
- Passer l'authentification (`MCP_AUTH_TOKEN`) ou usurper l'acteur de l'audit sans contrôler le proxy de confiance.
- Faire sortir un secret par une réponse d'outil ou par le journal d'audit.
- Faire peser le serveur sur l'API Kubernetes au-delà de ses bornes (délai, pages, appels simultanés, débit).

## Ce qui n'en est pas une

- Le filtre de masquage des logs ne reconnaît que des formes courantes de secrets. C'est une seconde barrière ; la première est de n'ouvrir les logs que là où c'est acceptable.
- Un client MCP réglé pour confirmer les plans sans demander. La confirmation humaine est du ressort du client : voir les limites du README.

## Chaîne logicielle

- Dépendances figées par `uv.lock`, auditées par `pip-audit` à chaque push.
- Image scannée par Trivy à chaque push : la CI échoue sur une faille HIGH ou CRITICAL qui a un correctif.
- SBOM CycloneDX en artefact de CI.
- Image publiée sur GHCR par tag, avec attestation de provenance (`gh attestation verify`).
- Dependabot : dépendances Python, image de base, actions GitHub.
