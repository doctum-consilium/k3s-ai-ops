# k3s-ai-ops

[![CI](https://github.com/doctum-consilium/k3s-ai-ops/actions/workflows/ci.yml/badge.svg)](https://github.com/doctum-consilium/k3s-ai-ops/actions/workflows/ci.yml)

Un assistant IA d'exploitation pour k3s, qui ne peut rien casser sans votre accord.

C'est un serveur MCP (Model Context Protocol : le protocole par lequel un assistant IA appelle des outils). Il donne à un assistant comme Claude Code 17 outils pour diagnostiquer un cluster, optimiser ses charges et auditer sa sécurité. Les outils qui modifient le cluster ne font rien au premier appel : ils rendent un plan, qu'un humain doit confirmer.

## Le problème

Donner `kubectl` à un agent IA, c'est lui donner tous les droits de votre kubeconfig. Il peut lire les Secrets, supprimer un namespace, ou appliquer un manifeste qu'il vient d'inventer. À l'inverse, un agent en lecture seule diagnostique mais ne répare rien.

`k3s-ai-ops` prend la voie du milieu : une liste fermée d'actions utiles, chacune réversible, chacune soumise à confirmation, chacune tracée.

## Ce que l'assistant peut faire

| Domaine | Outils | Modifie le cluster ? |
|---|---|---|
| Diagnostic | `diagnose_namespace`, `list_pods`, `list_nodes`, `get_logs`, `get_events` | Non |
| Optimisation | `recommend_resources` | Non |
| | `scale_workload`, `restart_workload`, `apply_resources`, `move_to_node_pool` | Oui, après confirmation |
| Sécurité | `audit_security`, `generate_network_policy`, `generate_gatekeeper_policies` | Non |
| | `apply_network_policy` | Oui, après confirmation |
| Garde-fous | `read_audit_log` | Non |
| | `rollback_action` | Oui, après confirmation |
| | `confirm_action` | Exécute un plan déjà montré |

Le diagnostic reconnaît : conteneur qui plante en boucle (CrashLoopBackOff), conteneur tué pour dépassement mémoire (OOMKilled), pod qu'aucun nœud ne peut accueillir (Pending), image introuvable, nœud non prêt ou sous pression.

L'audit de sécurité signale : conteneurs privilégiés, conteneurs root, images non épinglées (`:latest`), réseau du nœud partagé, absence de NetworkPolicy, ServiceAccount trop permissifs ou lisant les Secrets.

Aucun outil ne supprime un objet, ne lit un Secret, ni n'ouvre un shell dans un pod.

## Architecture

```mermaid
flowchart TD
    C["Client MCP<br/>(Claude Code…)"] -->|MCP stdio ou HTTP| S
    A["Agent fourni<br/>k3s-ai-ops chat"] -->|MCP| S
    A -.->|API compatible OpenAI<br/>ou mode mock| L[(LLM)]
    S["Serveur MCP<br/>/mcp /healthz /metrics"] --> G

    subgraph G["Garde-fous"]
        direction LR
        G1["1. Liste blanche"] --> G2["2. Namespace<br/>ouvert à l'écriture"] --> G3["3. Plan + essai<br/>à blanc"] --> G4["4. Jeton de<br/>confirmation"] --> G5["5. Dry-run"]
    end

    G --> J[("Journal d'audit<br/>JSON")]
    G --> D["Diagnostic"]
    G --> O["Optimisation"]
    G --> X["Sécurité"]
    D --> K
    O --> K
    X --> K
    K["Passerelle Kubernetes<br/>2 écritures, 0 suppression"] -->|ServiceAccount<br/>RBAC minimal| API[("API k3s<br/>metrics-server<br/>Prometheus")]
```

Tous les modules passent par une seule interface, `KubeGateway`. Elle a deux formes : le client Kubernetes officiel, et un faux cluster en mémoire qui sert aux tests et à la démo sans cluster.

## Les garde-fous, et le test qui prouve chacun

| Garde-fou | Ce qu'il garantit | Preuve |
|---|---|---|
| Liste blanche | Un outil absent de [`registry.py`](src/k3s_ai_ops/registry.py) ne peut ni être exposé par le serveur, ni être exécuté. | `test_server_exposes_exactly_the_allowlist`, `test_function_outside_allowlist_cannot_be_exposed` |
| RBAC minimal | Le compte de service lit le cluster sans les Secrets. Il n'écrit que `patch` et `create`, et seulement dans les namespaces où un RoleBinding est posé. Ni `delete`, ni `exec`, ni joker. | `test_rbac_never_grants_secrets_wildcards_delete_or_exec` sur le manifeste ; `kubectl auth can-i` sur k3d dans `tests/e2e` |
| Namespaces d'écriture | En plus du RBAC, le serveur refuse d'écrire hors de `WRITE_NAMESPACES`. Les namespaces système en sont toujours exclus. Par défaut la liste est vide. | `test_write_refused_outside_write_namespaces`, `test_no_write_namespace_by_default` |
| Confirmation en deux temps | Une écriture rend un plan et un jeton. Le jeton sert une fois, vit 5 minutes, et exécute la demande gardée par le serveur, pas ce que l'appelant redirait. | `test_write_does_nothing_before_confirmation`, `test_expired_token_is_refused`, `test_token_runs_the_stored_request_not_a_later_one` |
| Essai à blanc | Avant de rendre un plan, le serveur fait valider le changement par Kubernetes (`dryRun=All`). | `test_plan_runs_a_server_side_dry_run` |
| Mode dry-run | Avec `DRY_RUN=true`, rien n'est écrit, même avec un jeton valide. | `test_dry_run_blocks_writes_even_with_valid_token` |
| Journal d'audit | Chaque appel laisse une ligne JSON : qui, quoi, quand, issue. Une écriture y garde l'état d'avant. Les jetons n'y figurent jamais. | `test_every_call_leaves_one_json_line`, `test_audit_never_stores_tokens` |
| Retour arrière | Chaque écriture sait son inverse. `rollback_action` la prépare, et passe elle aussi par la confirmation. | `test_rollback_restores_previous_state_after_its_own_confirmation` ; voir [docs/ROLLBACK.md](docs/ROLLBACK.md) |
| Agent sans pouvoir de confirmer | L'agent fourni ne donne au modèle ni l'outil `confirm_action` ni les jetons. | `test_model_gets_neither_the_confirm_tool_nor_the_token` |

## Démarrage en une commande

Sans cluster, sans GPU, sans réseau (faux cluster, faux LLM déterministe) :

```bash
uv run k3s-ai-ops demo
```

Sur un vrai cluster k3d jetable (il faut `docker`, `k3d`, `kubectl`, `uv`) :

```bash
./scripts/demo-k3d.sh up
```

Le script crée le cluster, construit l'image, déploie le serveur et cinq charges volontairement défectueuses. Il ne modifie pas votre `~/.kube/config`. Il affiche ensuite les deux commandes pour dialoguer avec l'agent. `./scripts/demo-k3d.sh down` supprime tout.

Le scénario complet est dans [DEMO.md](DEMO.md).

## Brancher un client MCP

Pour Claude Code, dans `.mcp.json` :

```json
{
  "mcpServers": {
    "k3s-ai-ops": {
      "command": "uv",
      "args": ["run", "--directory", "/chemin/vers/k3s-ai-ops", "k3s-ai-ops", "serve"],
      "env": { "WRITE_NAMESPACES": "demo" }
    }
  }
}
```

Le serveur utilise alors votre kubeconfig courant. Réglez votre client pour qu'il demande toujours votre accord avant `confirm_action` : c'est ce clic qui est la confirmation humaine.

## Réglages

| Variable | Défaut | Rôle |
|---|---|---|
| `WRITE_NAMESPACES` | vide | Namespaces ouverts à l'écriture, séparés par des virgules. Vide : aucune écriture. |
| `DRY_RUN` | `false` | `true` : aucune écriture, même confirmée. |
| `KUBE_MODE` | `real` | `fake` : faux cluster en mémoire. |
| `PROMETHEUS_URL` | vide | Si posée, les recommandations lisent le 95e centile sur 7 jours au lieu de metrics-server. |
| `LLM_MODE` | `mock` | `live` : l'agent appelle `LLM_BASE_URL`. |
| `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY` | Ollama local | Toute API compatible OpenAI : LiteLLM, Ollama, llama.cpp, API externe. |
| `AUDIT_LOG_PATH` | `audit.jsonl` | Fichier du journal d'audit (aussi écrit sur la sortie d'erreur). |
| `CONFIRMATION_TTL_SECONDS` | `300` | Durée de vie d'un jeton. |
| `MAX_REPLICAS` | `20` | Plafond de `scale_workload`. |

## Tests

```bash
uv run ruff check . && uv run pytest                          # 105 tests unitaires
opa test --v0-compatible src/k3s_ai_ops/security/policies/    # 14 tests des politiques
./scripts/demo-k3d.sh up                                      # puis, avec le port-forward ouvert :
KUBECONFIG=.kube/demo.yaml uv run pytest tests/e2e -m e2e     # 14 tests de bout en bout
```

La CI GitHub Actions lance les trois.

## Limites et prochaines étapes

Ce dépôt est un MVP. Voici ce qu'il ne fait pas, ou pas encore bien.

- **La confirmation dépend du client.** Avec l'agent fourni, le modèle ne peut pas confirmer seul. Avec un client MCP quelconque, `confirm_action` est un outil comme un autre : si le client l'autorise sans demander, le modèle peut enchaîner plan et confirmation. Prochaine étape : demander l'accord par l'élicitation MCP, c'est-à-dire une question posée par le serveur directement à l'humain.
- **Pas d'authentification HTTP.** Le serveur déployé n'est joignable que depuis son namespace (NetworkPolicy) ou par `kubectl port-forward`. Prochaine étape : OAuth, que le SDK MCP sait porter.
- **Un seul réplica.** Les jetons vivent en mémoire. Un redémarrage du pod annule les plans en attente.
- **Journal d'audit non persistant dans le pod.** Le fichier est dans un volume éphémère. Les lignes sont aussi sur la sortie d'erreur : c'est à la collecte de logs du cluster de les garder.
- **Recommandations simples.** Avec metrics-server, c'est une mesure instantanée : la confiance est annoncée « faible ». La lecture Prometheus est testée contre une réponse HTTP simulée, pas contre un vrai Prometheus.
- **LLM réel non testé en CI.** Le client compatible OpenAI est testé contre un transport simulé. Les tests et la démo tournent avec le faux LLM, qui choisit l'outil par mots-clés : il ne raisonne pas.
- **Gatekeeper non installé dans le test de bout en bout.** Les politiques générées sont prouvées par `opa test`, pas par un refus réel du cluster.
- **Pression sur un nœud** : détectée dans les tests unitaires, non reproduite sur k3d.
- **Deployments et StatefulSets seulement.** Pas de DaemonSet, pas de HPA.

## Licence

MIT. Voir [LICENSE](LICENSE).
