# Plan — Début d'industrialisation de `k3s-ai-ops`

## Contexte

La version 0.1.0 est un démonstrateur : elle tourne sur un cluster jetable, lit tout le cluster, logs compris, et n'a ni authentification ni bornes. Elle ne peut pas être posée telle quelle sur un cluster que d'autres utilisent.

But de ce lot : que le serveur tourne **en un seul exemplaire, en lecture seule**, sur un cluster k3s de production partagé d'environ 250 pods et 50 namespaces, **sans jamais le gêner ni exposer de données sensibles**. Petit, solide, testé.

Ce n'est pas la fin de l'industrialisation. Ce qui reste est listé en bas.

## Versant fonctionnel : ce qui change pour qui déploie

| Avant | Après |
|---|---|
| Tout le cluster est lisible, logs compris | `READ_NAMESPACES`, `DENY_NAMESPACES` ; logs lisibles seulement dans `LOG_NAMESPACES`, vide par défaut, bornés et masqués |
| Listes entières, sans délai ni plafond | Délai par appel, pages, plafonds, cache court, concurrence et débit bornés ; réponses bornées et marquées `truncated` |
| Outils d'écriture toujours présentés au modèle | Absents tant que `WRITE_NAMESPACES` est vide |
| Aucune authentification | Jeton Bearer facultatif ; acteur de l'audit lu dans un en-tête de confiance |
| `/healthz` seul | `/healthz`, `/readyz`, `/version`, métriques de durée, de refus et de troncature, journaux JSON, arrêt propre |
| Manifestes de démo | Overlay `production-example` : lecture seule, petite enveloppe, priorité basse, quota, réseau fermé |
| Tests seulement en CI | Faille des dépendances et de l'image, SBOM, publication par tag avec provenance |

## Versant architectural

Une seule pièce nouvelle porte l'essentiel : la **passerelle gouvernée**. Elle entoure la passerelle Kubernetes, et les modules métier ne voient qu'elle.

```text
   Client MCP ──HTTP──▶ Porte HTTP ─────────────▶ Serveur MCP
                        jeton Bearer              outils exposés selon le mode
                        acteur (en-tête)          (lecture seule : 10 sur 17)
                                                        │
                                                  ┌─────▼──────┐
                                                  │ Garde-fous │──▶ audit (sortie standard
                                                  │ débit par  │    + mémoire, fichier
                                                  │ client     │    facultatif)
                                                  │ réponse    │
                                                  │ bornée     │
                                                  └─────┬──────┘
                              Diagnostic · Optimisation · Sécurité
                                                        │
                                           ┌────────────▼─────────────┐
                                           │   Passerelle gouvernée   │
                                           │ 1 périmètre de lecture   │
                                           │ 2 cache de 5 s           │
                                           │ 3 appels simultanés ≤ 4  │
                                           │ 4 logs bornés et masqués │
                                           └────────────┬─────────────┘
                                           ┌────────────▼─────────────┐
                                           │   Passerelle Kubernetes  │
                                           │ délai sur chaque appel   │
                                           │ listes par pages         │
                                           │ plafond d'objets         │
                                           └────────────┬─────────────┘
                                 API k3s, ServiceAccount en lecture seule,
                                 sans Secrets, logs par RoleBinding seulement
```

Choix faits, et pourquoi :

- **Le périmètre est posé sur la passerelle, pas sur chaque outil.** Un outil futur, ou un module qui lit des logs en interne (le diagnostic), ne peut pas l'oublier.
- **Deux barrières pour les logs.** Le serveur refuse hors de `LOG_NAMESPACES`, et le cluster refuse sans RoleBinding : `pods/log` a quitté le rôle de lecture global.
- **Le cache ne sert que les lectures d'outils.** Le plan d'une écriture relit toujours l'état réel.
- **La troncature se dit.** Un plafond silencieux ferait conclure le modèle sur une vue partielle.
- **La base kustomize devient la lecture seule.** L'écriture est un ajout explicite (`deploy/kustomize/write`), plus un retrait à ne pas oublier.
- **L'overlay de production est celui que le test de bout en bout joue.** L'overlay `k3d-readonly` n'en change que l'image, le pool de nœuds, la plage d'adresses des nœuds et le débit permis aux tests.

## Découpage en lots

| Lot | Contenu | Preuve |
|---|---|---|
| 1. Périmètre et logs | `READ_NAMESPACES`, `DENY_NAMESPACES`, `LOG_NAMESPACES`, bornes et masquage des logs | `tests/unit/test_scope_and_logs.py` : refus audité, 13 exemples de masquage, bornes |
| 2. Charge sur l'API | Délais, pages, plafonds, cache, concurrence, débit, réponses bornées | `tests/unit/test_limits.py` |
| 3. Lecture seule | Outils d'écriture non exposés, description du serveur, RBAC sans verbe d'écriture | `test_read_only_server_exposes_no_write_tool`, `test_read_only_overlays_hold_no_write_verb` |
| 4. Authentification | `MCP_AUTH_TOKEN`, `TRUSTED_USER_HEADER` | `tests/unit/test_http_and_readonly.py` |
| 5. Exploitation | Journaux JSON, `/version`, `/readyz`, arrêt propre, métriques, conteneur sans écriture disque | `tests/unit/test_process.py` lance le vrai processus |
| 6. Manifestes | Overlay `production-example` | `tests/unit/test_manifests.py` rend les overlays |
| 7. Chaîne logicielle | `pip-audit`, Trivy, SBOM, Dependabot, publication par tag avec provenance | CI ; au poste : `pip-audit` et Trivy |
| 8. Documentation | `docs/PRODUCTION.md`, README, `SECURITY.md`, `CHANGELOG.md` | Relecture ; commandes du guide jouées sur k3d |

## Vérification de bout en bout

1. `uv run ruff check . && uv run ruff format --check . && uv run pytest` : 225 tests unitaires.
2. `opa test --v0-compatible src/k3s_ai_ops/security/policies/` : 14 tests.
3. `./scripts/demo-k3d.sh up`, port-forward, `uv run pytest tests/e2e -m e2e` : 17 tests, écriture ouverte dans `demo`.
4. `./scripts/demo-k3d.sh readonly`, port-forward, `uv run pytest tests/e2e -m e2e_readonly` : 12 tests sur l'overlay de production.
5. Mesure sur k3d avec 263 pods et 56 namespaces : voir le dimensionnement dans [PRODUCTION.md](../PRODUCTION.md).
6. Image : Trivy sans faille HIGH ou CRITICAL corrigeable ; démarrage sur une racine en lecture seule.

## Écarts constatés à la réalisation

- **La mémoire au repos est de 99 Mi**, au niveau des 96 Mi demandés et non en dessous. Le client Kubernetes officiel charge tous ses modèles au démarrage. La limite de 192 Mi tient (pic mesuré : 147 Mi sous une rafale de 8 clients).
- **Le journal d'audit sort sur la sortie standard en HTTP seulement.** En transport stdio, la sortie standard porte le protocole MCP : l'audit reste sur la sortie d'erreur.
- **`pods/log` a quitté le rôle de lecture global**, ce que le plan ne demandait pas : c'est la seconde barrière des logs.
- **L'audit de tout le cluster lisait les pods namespace par namespace** (50 appels) : il lit maintenant une seule liste paginée.
- **uvicorn se renvoie le signal reçu après son arrêt propre** : le processus finit ses requêtes, ferme l'appli, puis sort sur SIGTERM. Dans un conteneur, le code de sortie est 0.
- **L'image pèse 463 Mo**, dont 119 Mo pour le client Kubernetes officiel.

## Ce qui reste après ce lot

- OAuth 2.1 par le SDK MCP, pour une identité par personne sans proxy.
- Confirmation des écritures par l'élicitation MCP (hors périmètre de la lecture seule).
- Un client Kubernetes plus léger, pour passer sous 96 Mi au repos et alléger l'image.
- Actions GitHub épinglées par empreinte plutôt que par tag.
- Première publication par tag, puis vérification de l'attestation de provenance.
- Mesure sur un vrai cluster de la taille visée.
