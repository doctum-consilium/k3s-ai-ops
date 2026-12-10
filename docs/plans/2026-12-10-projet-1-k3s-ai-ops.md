# Plan — Projet 1 : `k3s-ai-ops`, assistant IA d'exploitation k3s

## Contexte

Donner `kubectl` à un agent IA lui donne tous les droits du kubeconfig. Un agent en lecture seule, lui, diagnostique mais ne répare rien. Ce projet cherche la voie du milieu : une liste fermée d'actions utiles, réversibles, confirmées et tracées.

Résultat attendu : un dépôt public, testé, avec une démo de 3 à 5 minutes qui tourne sur un poste sans GPU, et où chaque garde-fou annoncé est prouvé par un test.

## Versant fonctionnel : ce que l'outil fait

Un assistant IA (Claude Code, ou l'agent fourni dans le dépôt) pose des questions à un cluster k3s et propose des actions. Il passe par un serveur MCP, c'est-à-dire un service qui expose à l'IA une liste fermée d'outils.

| Domaine | Ce que l'assistant peut faire | Écrit dans le cluster ? |
|---|---|---|
| Diagnostic | Lister pods et nœuds, lire logs et événements, détecter CrashLoopBackOff, OOMKilled, pods Pending, nœuds sous pression | Non |
| Optimisation | Recommander requests/limits d'après les mesures, puis mettre à l'échelle, redémarrer, changer les ressources, déplacer vers un autre pool de nœuds | Oui, après confirmation |
| Sécurité | Auditer la posture (pods privilégiés, conteneurs root, pas de NetworkPolicy, images `:latest`, ServiceAccount trop permissifs), générer une NetworkPolicy par défaut et des politiques Gatekeeper | Génération : non. Application d'une NetworkPolicy : oui, après confirmation |

Parcours d'une action qui écrit, vu par l'utilisateur :

1. L'assistant appelle l'outil (par exemple « passer `api` à 3 réplicas »).
2. Le serveur n'exécute rien. Il renvoie le plan : état actuel, état visé, résultat de l'essai à blanc fait par Kubernetes, commande de retour arrière, et un jeton de confirmation.
3. L'humain lit le plan et dit oui. L'assistant appelle `confirm_action` avec le jeton.
4. Le serveur exécute, écrit une ligne dans le journal d'audit et renvoie le résultat.

Aucun outil ne supprime quoi que ce soit, ne lit un Secret, ni n'ouvre un shell dans un pod.

## Versant architectural

```text
  Client MCP (Claude Code)          Agent fourni (CLI `k3s-ai-ops ask`)
          |                                   |  API compatible OpenAI
          |                                   |  LLM_BASE_URL / LLM_MODEL
          |                                   |  ou LLM_MODE=mock (déterministe)
          +----------------+------------------+
                           | MCP (stdio ou HTTP)
                 +---------v----------+
                 |   Serveur MCP      |   /healthz, /metrics (Prometheus)
                 +---------+----------+
                           |
                 +---------v----------+     +--------------------+
                 |    Garde-fous      |---->| Journal d'audit    |
                 | 1 liste blanche    |     | JSON, 1 ligne par  |
                 | 2 dry-run          |     | appel (stdout +    |
                 | 3 jeton en 2 temps |     | fichier)           |
                 +---------+----------+     +--------------------+
                           |
      +--------------------+--------------------+
      |                    |                    |
+-----v------+      +------v-------+     +------v------+
| Diagnostic |      | Optimisation |     |  Sécurité   |
+-----+------+      +------+-------+     +------+------+
      +--------------------+--------------------+
                           |
                 +---------v----------+
                 | Passerelle Kube    |  interface unique, 2 implémentations :
                 | (KubeGateway)      |  vrai client `kubernetes` / faux cluster
                 +---------+----------+  en mémoire (tests et démo hors cluster)
                           |
              API k3s, sous un ServiceAccount à droits minimaux
              (+ metrics-server, Prometheus si PROMETHEUS_URL est posé)
```

### Choix structurants

| Sujet | Choix | Raison |
|---|---|---|
| Langue | Identifiants et noms d'outils en anglais (`scale_workload`), README, DEMO, descriptions d'outils et messages en français | Usage courant pour un dépôt public, lisible par un lecteur francophone |
| Serveur | SDK officiel `mcp` (FastMCP), transport stdio pour un client local et HTTP pour le pod ; monté dans une petite appli FastAPI pour `/healthz` et `/metrics` | Respecte la pile demandée sans couche inutile |
| Accès au cluster | Une interface `KubeGateway`, tous les modules passent par elle | Un seul point à simuler pour les tests, un seul point où le dry-run s'applique |
| Liste blanche | Un registre unique : nom d'outil → niveau (`lecture`, `ecriture`). Un outil absent du registre ne peut pas être enregistré dans le serveur | La liste des actions permises se lit en un fichier et se teste |
| Confirmation | Jeton aléatoire gardé côté serveur : usage unique, durée de vie 5 minutes, lié à l'outil et à ses arguments exacts | Un jeton ne peut pas servir à une autre action que celle montrée à l'humain |
| Dry-run | Variable `DRY_RUN=true` : aucune écriture, même avec un jeton valide. Dans tous les cas, l'étape 1 fait un essai à blanc côté serveur Kubernetes (`dryRun=All`) | Le plan montré est vérifié par le cluster lui-même |
| Retour arrière | L'état d'avant est enregistré dans le journal d'audit à chaque écriture ; outil `rollback_action(audit_id)` qui passe lui aussi par la confirmation ; `docs/ROLLBACK.md` donne aussi la voie manuelle `kubectl` | Procédure documentée et outillée |
| RBAC | ClusterRole en lecture seule (sans `secrets`, sans `*`) ; droits d'écriture par un Role posé seulement dans les namespaces choisis : `patch` sur deployments/statefulsets et leur `scale`, `create/patch` sur networkpolicies. Ni `delete`, ni `pods/exec` | Moindre privilège, vérifiable |
| Mesures | metrics-server par défaut (fourni avec k3s), Prometheus si configuré (p95 sur 7 jours). La recommandation indique sa confiance : faible avec une mesure instantanée | Démo possible sans Prometheus, honnête sur la qualité |
| LLM | Client HTTP minimal vers une API compatible OpenAI ; `LLM_MODE=mock` rejoue des réponses fixes | Tests déterministes, démo sans GPU |
| Politiques OPA | Gabarits Gatekeeper (ConstraintTemplate + Constraint) pour : pas de privilégié, pas de `:latest`, pas de root. Leur Rego est testé par `opa test` en CI | Les politiques générées sont prouvées, sans installer Gatekeeper dans le test e2e |
| Déploiement | kustomize (`base` + overlay `k3d`), intégré à `kubectl` | Pas d'outil de plus à installer |

### Outils exposés (liste blanche complète)

| Niveau | Outils |
|---|---|
| Lecture | `list_pods`, `list_nodes`, `get_logs`, `get_events`, `diagnose_namespace`, `recommend_resources`, `audit_security`, `generate_network_policy`, `generate_gatekeeper_policies`, `read_audit_log` |
| Écriture (2 temps) | `scale_workload`, `restart_workload`, `apply_resources`, `move_to_node_pool`, `apply_network_policy`, `rollback_action` |
| Confirmation | `confirm_action(token)` |

### Arborescence

```text
k3s-ai-ops/
  src/k3s_ai_ops/
    config.py            réglages par variables d'environnement
    registry.py          liste blanche
    guardrails/          confirmation.py, audit.py, dryrun.py
    kube/                gateway.py (interface), real.py, fake.py
    diagnostic/          detectors.py, tools.py
    optimization/        recommend.py, actions.py
    security/            posture.py, netpol.py, gatekeeper.py, policies/*.rego
    llm/                 client.py, mock.py, agent.py
    server.py            serveur MCP + /healthz + /metrics
    cli.py               `serve`, `ask`, `demo`
  tests/unit/  tests/e2e/
  deploy/kustomize/base/ (namespace, ServiceAccount, RBAC, Deployment, Service, NetworkPolicy)
  deploy/kustomize/overlays/k3d/
  deploy/demo/           charges volontairement cassées (crashloop, OOM, pending, privilégié, :latest)
  scripts/demo-k3d.sh    démarrage en une commande
  docs/ROLLBACK.md  docs/plans/
  .github/workflows/ci.yml   Dockerfile   README.md   DEMO.md   LICENSE (MIT)
```

Le dépôt ne dépend d'aucun autre dépôt.

## Découpage en lots

Un lot = un ou quelques commits lisibles, tests verts avant de passer au suivant. Rien n'est publié avant la fin du lot 7.

| Lot | Contenu | Preuve |
|---|---|---|
| 0. Squelette | `git init`, `pyproject.toml` (uv, Python 3.12), ruff, pytest, licence MIT, CI minimale, copie de ce plan dans `docs/plans/` | `ruff check` et `pytest` passent |
| 1. Garde-fous | Registre, jeton de confirmation, journal d'audit, dry-run | Tests : outil hors liste refusé ; jeton expiré, rejoué ou utilisé avec d'autres arguments refusé ; `DRY_RUN` bloque l'écriture ; chaque appel laisse une ligne d'audit |
| 2. Passerelle et diagnostic | `KubeGateway`, faux cluster, détecteurs | Tests : chaque panne du faux cluster est détectée, un cluster sain ne lève rien |
| 3. Optimisation | Recommandations, 4 actions d'écriture, rollback | Tests : calcul des recommandations sur des mesures fixes ; aucune écriture sans confirmation ; rollback restaure l'état |
| 4. Sécurité | Audit de posture, NetworkPolicy, Gatekeeper | Tests : chaque défaut trouvé ; YAML généré valide ; `opa test` sur le Rego |
| 5. Serveur et agent | Serveur MCP, client LLM, mode mock, CLI | Test : un client MCP en mémoire déroule diagnostic → plan → confirmation ; agent en mode mock identique d'un run à l'autre |
| 6. Déploiement | Dockerfile, kustomize, RBAC, script k3d, test e2e, CI complète | Test des manifestes RBAC (pas de `secrets`, pas de `*`, pas de `delete`) ; e2e sur k3d : pannes détectées, `kubectl auth can-i get secrets` = non, mise à l'échelle en deux temps, lignes d'audit présentes |
| 7. Vitrine | README (problème, diagramme Mermaid, garde-fous, démarrage en une commande, « Limites et prochaines étapes »), DEMO.md, ROLLBACK.md | Je déroule moi-même DEMO.md de bout en bout sur k3d |

Puis : création du dépôt public, premier push, contrôle de la CI verte sur GitHub.

## Outils nécessaires

`docker`, `k3d`, `kubectl`, `uv` et `opa`. Un cluster k3d à un serveur et un agent consomme environ 1,5 Go de mémoire. Tout le développement se fait avec le faux LLM : aucun modèle n'est lancé.

## Limites connues dès maintenant (iront dans le README)

- Jetons gardés en mémoire : un seul réplica du serveur, un redémarrage annule les jetons en attente.
- Gatekeeper n'est pas installé dans le test e2e : les politiques sont prouvées par `opa test`, pas par un refus réel du cluster.
- Recommandations fondées sur metrics-server : mesure instantanée, confiance faible sans Prometheus.
- Pas d'authentification des clients MCP en HTTP dans le MVP : le service reste interne au cluster (NetworkPolicy), accès par `port-forward`.

## Vérification de bout en bout

1. `uv run ruff check . && uv run pytest` : tests unitaires verts.
2. `opa test src/k3s_ai_ops/security/policies/` : politiques vertes.
3. `./scripts/demo-k3d.sh` : crée le cluster, charge l'image, déploie le serveur et les charges cassées.
4. `uv run pytest tests/e2e` contre ce cluster.
5. `k3s-ai-ops ask "Pourquoi le namespace demo est-il en panne ?"` en `LLM_MODE=mock`, puis une mise à l'échelle confirmée, puis lecture du journal d'audit et rollback.
6. Après push : la CI GitHub Actions (lint, tests, opa, e2e k3d, build de l'image) est verte.

## Écarts constatés à la réalisation

- `guardrails/dryrun.py` n'existe pas : le dry-run est un réglage lu par `guardrails/guard.py`, qui porte tous les contrôles.
- Le RBAC n'utilise pas la sous-ressource `scale` : `patch` sur les Deployments et StatefulSets suffit, ce qui fait un droit de moins.
- Le journal d'audit va sur la sortie d'erreur et non la sortie standard : en transport stdio, la sortie standard porte le protocole MCP.
- Une couche `ops.py` porte les 17 outils côté métier ; `server.py` ne fait que les exposer.
