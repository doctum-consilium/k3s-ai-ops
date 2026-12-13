# k3s-ai-ops

[![CI](https://github.com/doctum-consilium/k3s-ai-ops/actions/workflows/ci.yml/badge.svg)](https://github.com/doctum-consilium/k3s-ai-ops/actions/workflows/ci.yml)

Un assistant IA d'exploitation pour k3s, qui ne peut rien casser sans votre accord.

C'est un serveur MCP (Model Context Protocol : le protocole par lequel un assistant IA appelle des outils). Il donne à un assistant comme Claude Code 18 outils pour diagnostiquer un cluster, optimiser ses charges et auditer sa sécurité. Les outils qui modifient le cluster ne font rien au premier appel : ils rendent un plan, qu'un humain doit confirmer.

Il peut aussi tourner **en lecture seule sur un cluster de production partagé** : périmètre de lecture, logs fermés par défaut, charge bornée sur l'API Kubernetes, jeton d'accès. Voir [docs/PRODUCTION.md](docs/PRODUCTION.md).

Le serveur HTTP sert aussi un [tableau de bord](#tableau-de-bord) en lecture seule : nœuds, diagnostic, audit de sécurité, recommandations, garde-fous actifs, journal d'audit.

## Le problème

Donner `kubectl` à un agent IA, c'est lui donner tous les droits de votre kubeconfig. Il peut lire les Secrets, supprimer un namespace, ou appliquer un manifeste qu'il vient d'inventer. À l'inverse, un agent en lecture seule diagnostique mais ne répare rien.

`k3s-ai-ops` prend la voie du milieu : une liste fermée d'actions utiles, chacune réversible, chacune soumise à confirmation, chacune tracée.

## Ce que l'assistant peut faire

| Domaine | Outils | Modifie le cluster ? |
|---|---|---|
| Diagnostic | `diagnose_namespace`, `list_pods`, `list_nodes`, `list_namespaces`, `get_logs`, `get_events` | Non |
| Optimisation | `recommend_resources` | Non |
| | `scale_workload`, `restart_workload`, `apply_resources`, `move_to_node_pool` | Oui, après confirmation |
| Sécurité | `audit_security`, `generate_network_policy`, `generate_gatekeeper_policies` | Non |
| | `apply_network_policy` | Oui, après confirmation |
| Garde-fous | `read_audit_log` | Non |
| | `rollback_action` | Oui, après confirmation |
| | `confirm_action` | Exécute un plan déjà montré |

Le diagnostic reconnaît : conteneur qui plante en boucle (CrashLoopBackOff), conteneur tué pour dépassement mémoire (OOMKilled), pod qu'aucun nœud ne peut accueillir (Pending), image introuvable, nœud non prêt ou sous pression.

L'audit de sécurité signale : conteneurs privilégiés, conteneurs root, images non épinglées (`:latest`), réseau du nœud partagé, absence de NetworkPolicy, ServiceAccount trop permissifs ou lisant les Secrets.

Aucun outil ne supprime un objet, ne lit un Secret, ni n'ouvre un shell dans un pod. Les logs ne sont lisibles que dans les namespaces listés dans `LOG_NAMESPACES`, vide par défaut. Tant qu'aucun namespace n'est ouvert à l'écriture, seuls les 11 outils de lecture sont exposés.

## Architecture

```mermaid
flowchart TD
    C["Client MCP<br/>(Claude Code…)"] -->|MCP stdio ou HTTP| S
    A["Agent fourni<br/>k3s-ai-ops chat"] -->|MCP| S
    A -.->|API compatible OpenAI<br/>ou mode mock| L[(LLM)]
    S["Serveur MCP<br/>jeton Bearer facultatif<br/>/mcp /healthz /readyz /version /metrics"] --> G

    subgraph G["Garde-fous"]
        direction LR
        G0["Débit<br/>par client"] --> G1["1. Liste blanche"] --> G2["2. Namespace<br/>ouvert à l'écriture"] --> G3["3. Plan + essai<br/>à blanc"] --> G4["4. Jeton de<br/>confirmation"] --> G5["5. Dry-run"]
    end

    G --> J[("Journal d'audit<br/>JSON")]
    G --> D["Diagnostic"]
    G --> O["Optimisation"]
    G --> X["Sécurité"]
    D --> P
    O --> P
    X --> P
    P["Passerelle gouvernée<br/>périmètre de lecture, cache,<br/>concurrence, logs masqués"] --> K
    K["Passerelle Kubernetes<br/>2 écritures, 0 suppression<br/>délai, pages, plafonds"] -->|ServiceAccount<br/>RBAC minimal| API[("API k3s<br/>metrics-server<br/>Prometheus")]
```

Tous les modules passent par une seule interface, `KubeGateway`. Elle a deux formes : le client Kubernetes officiel, et un faux cluster en mémoire qui sert aux tests et à la démo sans cluster. Entre les modules et elle, la passerelle gouvernée ([`kube/governed.py`](src/k3s_ai_ops/kube/governed.py)) applique le périmètre de lecture et les bornes : aucun module n'a d'autre accès au cluster.

## Les garde-fous, et le test qui prouve chacun

| Garde-fou | Ce qu'il garantit | Preuve |
|---|---|---|
| Liste blanche | Un outil absent de [`registry.py`](src/k3s_ai_ops/registry.py) ne peut ni être exposé par le serveur, ni être exécuté. | `test_server_exposes_exactly_the_allowlist`, `test_function_outside_allowlist_cannot_be_exposed` |
| RBAC minimal | Le compte de service lit le cluster sans les Secrets ni les logs. Il n'écrit que `patch` et `create`, et ne lit les logs, que dans les namespaces où un RoleBinding est posé. Ni `delete`, ni `exec`, ni joker. | `test_no_overlay_grants_secrets_wildcards_delete_or_exec`, `test_logs_are_never_readable_cluster_wide` sur les manifestes rendus ; `kubectl auth can-i` sur k3d dans `tests/e2e` |
| Namespaces d'écriture | En plus du RBAC, le serveur refuse d'écrire hors de `WRITE_NAMESPACES`. Les namespaces système en sont toujours exclus. Par défaut la liste est vide. | `test_write_refused_outside_write_namespaces`, `test_no_write_namespace_by_default` |
| Confirmation en deux temps | Une écriture rend un plan et un jeton. Le jeton sert une fois, vit 5 minutes, et exécute la demande gardée par le serveur, pas ce que l'appelant redirait. | `test_write_does_nothing_before_confirmation`, `test_expired_token_is_refused`, `test_token_runs_the_stored_request_not_a_later_one` |
| Essai à blanc | Avant de rendre un plan, le serveur fait valider le changement par Kubernetes (`dryRun=All`). | `test_plan_runs_a_server_side_dry_run` |
| Mode dry-run | Avec `DRY_RUN=true`, rien n'est écrit, même avec un jeton valide. | `test_dry_run_blocks_writes_even_with_valid_token` |
| Journal d'audit | Chaque appel laisse une ligne JSON : qui, quoi, quand, issue. Une écriture y garde l'état d'avant. Les jetons n'y figurent jamais. | `test_every_call_leaves_one_json_line`, `test_audit_never_stores_tokens` |
| Retour arrière | Chaque écriture sait son inverse. `rollback_action` la prépare, et passe elle aussi par la confirmation. | `test_rollback_restores_previous_state_after_its_own_confirmation` ; voir [docs/ROLLBACK.md](docs/ROLLBACK.md) |
| Agent sans pouvoir de confirmer | L'agent fourni ne donne au modèle ni l'outil `confirm_action` ni les jetons. | `test_model_gets_neither_the_confirm_tool_nor_the_token` |
| Périmètre de lecture | `DENY_NAMESPACES` ferme des namespaces à toute lecture ; `READ_NAMESPACES`, si posée, est la seule liste lisible. Le refus est tracé. | `test_denied_namespace_is_refused_and_audited`, `test_read_namespaces_is_an_allowlist`, `test_listing_everything_hides_denied_namespaces` |
| Logs fermés par défaut | Les logs ne sont lisibles que dans `LOG_NAMESPACES`, vide par défaut. Le diagnostic marche sans eux, et le dit. | `test_logs_are_closed_by_default`, `test_log_refusal_is_audited`, `test_diagnosis_works_without_logs_and_says_so` |
| Logs bornés et masqués | Au plus 200 lignes et 16 Ko, la fin gardée. Jetons Bearer, `password=…`, clés AWS, JWT, chaînes de connexion et clés privées sont masqués. | `test_redaction_examples` (13 exemples), `test_tool_logs_are_bounded_in_lines_and_bytes` |
| Charge bornée sur l'API | Délai sur chaque appel, listes par pages et plafonnées, cache de 5 s, 4 appels simultanés au plus, 60 appels d'outils par minute et par client. | `test_every_kubernetes_call_carries_a_timeout`, `test_lists_are_read_page_by_page_with_a_timeout`, `test_repeated_reads_hit_the_cluster_once`, `test_simultaneous_kubernetes_calls_are_bounded`, `test_too_many_tool_calls_are_refused_and_audited` |
| Réponses bornées | Au plus 100 objets par liste et 64 Ko par réponse. Une réponse coupée porte `truncated` et dit ce qui manque. | `test_lists_are_capped_and_marked_truncated`, `test_answers_are_bounded_in_bytes` |
| Lecture seule franche | Sans namespace ouvert à l'écriture, aucun outil d'écriture n'est exposé, et la base kustomize ne contient aucun verbe d'écriture. | `test_read_only_server_exposes_no_write_tool`, `test_read_only_overlays_hold_no_write_verb` ; sur k3d : `tests/e2e/test_readonly.py` |
| Jeton d'accès | Avec `MCP_AUTH_TOKEN`, tout sauf les sondes exige un jeton Bearer, comparé à temps constant. | `test_token_required_everywhere_but_the_probes`, `test_token_is_compared_in_constant_time` |
| Tableau de bord en lecture | La page et son API n'ont aucune route d'écriture, même quand le serveur MCP expose les siennes, ne lisent aucun log, et passent par le périmètre, le débit, le cache et l'audit des outils. | `test_no_write_route_under_the_api_even_with_write_tools_exposed`, `test_dashboard_never_reads_nor_returns_logs`, `test_denied_namespace_is_refused_and_audited`, `test_every_api_call_leaves_one_audit_line` |
| Conteneur durci | Racine en lecture seule, non root, aucune capacité, aucun volume, limites posées. | `test_container_is_locked_down_and_has_limits` ; sur k3d : `test_pod_runs_locked_down_with_the_production_envelope` |

## Démarrage en une commande

Sans cluster, sans GPU, sans réseau (faux cluster, faux LLM déterministe) :

```bash
uv run k3s-ai-ops demo
```

Sur un vrai cluster k3d jetable (il faut `docker`, `k3d`, `kubectl`, `uv`) :

```bash
./scripts/demo-k3d.sh up
```

Le script crée le cluster, construit l'image, déploie le serveur et cinq charges volontairement défectueuses. Il ne modifie pas votre `~/.kube/config`, et refuse de parler à un cluster qui n'est pas k3d. Il affiche ensuite les deux commandes pour dialoguer avec l'agent. `./scripts/demo-k3d.sh readonly` rebascule le serveur sur l'overlay de production, en lecture seule. `./scripts/demo-k3d.sh down` supprime tout.

Le scénario complet est dans [DEMO.md](DEMO.md).

## Tableau de bord

Le serveur HTTP sert une page à `/` : état des nœuds, diagnostic, audit de sécurité et recommandations de ressources d'un namespace choisi parmi les namespaces lisibles, encart « Garde-fous actifs » lu dans la configuration, et dernières lignes du journal d'audit. La page est faite de fichiers statiques embarqués dans le paquet (HTML, CSS, JavaScript sans framework), sans aucune ressource externe, en thème clair ou sombre selon le navigateur.

L'essayer sans cluster, sur le faux cluster de la démo :

```bash
KUBE_MODE=fake PORT=8080 DENY_NAMESPACES=kube-system \
  TRUSTED_USER_HEADER=X-Auth-Request-Email LOG_FORMAT=text \
  uv run k3s-ai-ops serve --transport http
# puis ouvrir http://127.0.0.1:8080/#demo
```

La page lit une API JSON sous `/ui/api/` :

| Route (GET seulement) | Outil appelé |
|---|---|
| `/ui/api/guardrails` | aucun : configuration du serveur |
| `/ui/api/namespaces` | `list_namespaces` |
| `/ui/api/nodes` | `list_nodes` |
| `/ui/api/namespaces/{namespace}/diagnostic` | `diagnose_namespace`, sans lecture de logs |
| `/ui/api/namespaces/{namespace}/security` | `audit_security` |
| `/ui/api/namespaces/{namespace}/resources` | `recommend_resources` |
| `/ui/api/audit?limit=20` | `read_audit_log` |

Ce que l'API garantit :

- chaque route appelle un outil de lecture de la liste blanche par le même garde que le serveur MCP : périmètre de lecture, limite de débit, cache, réponses bornées, une ligne d'audit par appel ;
- aucune route d'écriture, même avec `WRITE_NAMESPACES` ou `EXPOSE_WRITE_TOOLS=always` ; aucun log lu ni rendu, même dans un namespace de `LOG_NAMESPACES` ; aucun Secret, que la passerelle ne sait pas lire ;
- `/` et `/ui/*` suivent les règles d'accès de `/mcp` : jeton Bearer si `MCP_AUTH_TOKEN` est posé, acteur lu dans `TRUSTED_USER_HEADER`, en-tête `Host` parmi `ALLOWED_HOSTS` ;
- en-têtes de sécurité sur chaque réponse : `Content-Security-Policy: default-src 'self'` (ni script ni style en ligne), `X-Content-Type-Options`, `Referrer-Policy`, `X-Frame-Options`.

Un navigateur n'envoie pas de jeton Bearer : en production, la page se place derrière un proxy d'authentification. Voir [docs/PRODUCTION.md](docs/PRODUCTION.md#ouvrir-le-tableau-de-bord).

## Brancher un client MCP

Pour Claude Code, dans `.mcp.json` :

```json
{
  "mcpServers": {
    "k3s-ai-ops": {
      "command": "uv",
      "args": ["run", "--directory", "/chemin/vers/k3s-ai-ops", "k3s-ai-ops", "serve"],
      "env": { "WRITE_NAMESPACES": "demo", "LOG_NAMESPACES": "demo" }
    }
  }
}
```

Le serveur utilise alors votre kubeconfig courant. Réglez votre client pour qu'il demande toujours votre accord avant `confirm_action` : c'est ce clic qui est la confirmation humaine.

Pour un serveur déployé dans un cluster, joint par `kubectl port-forward` avec un jeton : voir [docs/PRODUCTION.md](docs/PRODUCTION.md#se-brancher-depuis-un-poste).

## Réglages

Périmètre et écriture :

| Variable | Défaut | Rôle |
|---|---|---|
| `READ_NAMESPACES` | vide | Namespaces lisibles, séparés par des virgules. Vide : tous, sauf ceux de `DENY_NAMESPACES`. |
| `DENY_NAMESPACES` | vide | Namespaces jamais lus ni écrits, quoi que disent les autres listes. |
| `LOG_NAMESPACES` | vide | Seuls namespaces dont les logs sont lisibles. Vide : aucun. |
| `LOG_MAX_LINES`, `LOG_MAX_BYTES` | `200`, `16384` | Bornes des logs rendus. La fin est gardée. |
| `WRITE_NAMESPACES` | vide | Namespaces ouverts à l'écriture. Vide : lecture seule. |
| `EXPOSE_WRITE_TOOLS` | `auto` | `auto` : les outils d'écriture ne sont exposés que si un namespace est ouvert à l'écriture. `always` : toujours exposés. |
| `DRY_RUN` | `false` | `true` : aucune écriture, même confirmée. |
| `CONFIRMATION_TTL_SECONDS` | `300` | Durée de vie d'un jeton de confirmation. |
| `MAX_REPLICAS` | `20` | Plafond de `scale_workload`. |

Charge sur l'API Kubernetes et taille des réponses :

| Variable | Défaut | Rôle |
|---|---|---|
| `KUBE_TIMEOUT_SECONDS` | `10` | Délai de chaque appel à l'API. |
| `KUBE_PAGE_SIZE` | `100` | Objets demandés par page de liste. |
| `KUBE_MAX_OBJECTS` | `1000` | Objets lus au plus par liste. |
| `KUBE_MAX_CONCURRENCY` | `4` | Appels simultanés à l'API. |
| `CACHE_TTL_SECONDS` | `5` | Durée de vie du cache des listes. `0` : pas de cache. |
| `RATE_LIMIT_PER_MINUTE` | `60` | Appels d'outils par minute et par client, avec une rafale d'un tiers. `0` : sans limite. |
| `MAX_ITEMS` | `100` | Objets rendus au plus par liste d'une réponse. |
| `MAX_RESPONSE_BYTES` | `65536` | Taille maximale d'une réponse d'outil. |

Serveur HTTP et exploitation :

| Variable | Défaut | Rôle |
|---|---|---|
| `MCP_AUTH_TOKEN` | vide | Jeton Bearer exigé sur tout sauf `/healthz` et `/readyz`. Vide : pas d'authentification. Lu aussi par `ask` et `chat` pour joindre un serveur distant. |
| `TRUSTED_USER_HEADER` | vide | En-tête posé par un proxy d'authentification : sa valeur devient l'acteur de l'audit. |
| `ALLOWED_HOSTS` | vide | En-têtes `Host` acceptés en plus de `localhost`. |
| `HOST`, `PORT` | `127.0.0.1`, `8080` | Adresse d'écoute. |
| `LOG_FORMAT` | `json` | `text` : journaux lisibles au terminal. |
| `AUDIT_LOG_PATH` | vide | Fichier du journal d'audit, facultatif. Sans lui, l'audit sort sur la sortie standard (sortie d'erreur en transport stdio) et les 1 000 dernières lignes restent en mémoire. |
| `ACTOR` | `client-mcp` | Acteur de l'audit quand aucun en-tête de confiance ne le donne. |

Cluster et modèle :

| Variable | Défaut | Rôle |
|---|---|---|
| `KUBE_MODE` | `real` | `fake` : faux cluster en mémoire. |
| `PROMETHEUS_URL` | vide | Si posée, les recommandations lisent le 95e centile sur 7 jours au lieu de metrics-server. |
| `LLM_MODE` | `mock` | `live` : l'agent appelle `LLM_BASE_URL`. |
| `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY` | Ollama local | Toute API compatible OpenAI : LiteLLM, Ollama, llama.cpp, API externe. |

Points d'accès HTTP : `/mcp` (protocole MCP), `/healthz` (le processus répond), `/readyz` (l'API Kubernetes répond), `/version` (version, mode, outils exposés), `/metrics` (Prometheus), `/` et `/ui/*` ([tableau de bord](#tableau-de-bord)).

## Tests

```bash
uv run ruff check . && uv run pytest                          # 267 tests unitaires
opa test --v0-compatible src/k3s_ai_ops/security/policies/    # 14 tests des politiques
./scripts/demo-k3d.sh up                                      # puis, avec le port-forward ouvert :
uv run pytest tests/e2e -m e2e                                # 17 tests, écriture ouverte dans « demo »
./scripts/demo-k3d.sh readonly                                # puis, port-forward rouvert :
uv run pytest tests/e2e -m e2e_readonly                       # 12 tests, overlay de production
```

Les tests de bout en bout n'utilisent que `.kube/demo.yaml` et refusent tout cluster qui n'est pas k3d.

La CI GitHub Actions lance le tout. Elle audite aussi les dépendances (`pip-audit`), scanne l'image (Trivy, échec sur une faille HIGH ou CRITICAL corrigeable) et garde un SBOM. Voir [SECURITY.md](SECURITY.md) et [CHANGELOG.md](CHANGELOG.md).

## Limites et prochaines étapes

Ce dépôt est un début d'industrialisation, pas un produit fini. Voici ce qu'il ne fait pas, ou pas encore bien.

- **La confirmation dépend du client.** Avec l'agent fourni, le modèle ne peut pas confirmer seul. Avec un client MCP quelconque, `confirm_action` est un outil comme un autre : si le client l'autorise sans demander, le modèle peut enchaîner plan et confirmation. Prochaine étape : demander l'accord par l'élicitation MCP, c'est-à-dire une question posée par le serveur directement à l'humain. En lecture seule, la question ne se pose pas : l'outil n'existe pas.
- **Authentification par jeton partagé.** `MCP_AUTH_TOKEN` dit qu'un appelant a le droit d'entrer, pas qui il est. L'identité par personne demande un proxy d'authentification devant le serveur (`TRUSTED_USER_HEADER`). Prochaine étape : OAuth 2.1, que le SDK MCP sait porter.
- **Tableau de bord non essayé derrière un vrai proxy.** La page et son API sont testées en mémoire et sur le faux cluster. Le montage avec un proxy d'authentification et un Ingress est décrit, pas joué ; aucun test ne pilote un navigateur.
- **Un seul réplica.** Jetons de confirmation, cache, limites de débit et journal vivent en mémoire. Un redémarrage du pod annule les plans en attente.
- **Journal d'audit non persistant dans le pod.** Il sort sur la sortie standard : c'est à la collecte de logs du cluster de le garder. Le serveur ne garde que les 1 000 dernières lignes ; après un redémarrage, `rollback_action` ne retrouve plus les anciennes écritures.
- **Le masquage des logs n'est pas exhaustif.** Il reconnaît des formes courantes de secrets. La vraie barrière est `LOG_NAMESPACES`.
- **Mémoire au repos : 99 Mi**, au niveau des 96 Mi demandés par l'overlay de production. Le client Kubernetes officiel charge tous ses modèles ; il pèse aussi 119 Mo dans une image de 463 Mo.
- **Mesures faites sur k3d**, avec 263 pods dont 250 en attente. Pas encore sur un vrai cluster de cette taille.
- **Publication par tag non jouée.** Le workflow est écrit ; aucune image n'est encore publiée. Les actions GitHub sont désignées par tag, pas par empreinte.
- **Recommandations simples.** Avec metrics-server, c'est une mesure instantanée : la confiance est annoncée « faible ». La lecture Prometheus est testée contre une réponse HTTP simulée, pas contre un vrai Prometheus.
- **LLM réel non testé en CI.** Le client compatible OpenAI est testé contre un transport simulé. Les tests et la démo tournent avec le faux LLM, qui choisit l'outil par mots-clés : il ne raisonne pas.
- **Gatekeeper non installé dans le test de bout en bout.** Les politiques générées sont prouvées par `opa test`, pas par un refus réel du cluster.
- **Pression sur un nœud** : détectée dans les tests unitaires, non reproduite sur k3d.
- **Deployments et StatefulSets seulement.** Pas de DaemonSet, pas de HPA.

## Licence

MIT. Voir [LICENSE](LICENSE).
