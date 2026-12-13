# Déployer sur un cluster de production partagé

Ce guide décrit un déploiement précis : **un seul exemplaire, en lecture seule**, sur un cluster k3s que d'autres équipes utilisent. L'assistant y diagnostique, recommande et audite. Il ne modifie rien, ne lit aucun Secret, et ne lit les logs que là où vous l'avez décidé.

L'overlay [`deploy/kustomize/overlays/production-example`](../deploy/kustomize/overlays/production-example) en est la forme prête à adapter. Les valeurs marquées « à adapter » sont des exemples : aucun registre, domaine ou compte réel n'y figure.

## Ce que le déploiement garantit

| Risque | Ce qui l'empêche | Preuve |
|---|---|---|
| Modifier le cluster | Aucun verbe d'écriture dans le RBAC ; aucun outil d'écriture exposé ; `WRITE_NAMESPACES` vide | `test_read_only_overlays_hold_no_write_verb`, `test_read_only_server_exposes_no_write_tool` ; sur k3d : `test_service_account_can_only_read`, `test_only_read_tools_are_exposed` |
| Lire un Secret | `secrets` absent de tous les rôles ; aucune méthode de la passerelle ne lit de Secret | `test_no_overlay_grants_secrets_wildcards_delete_or_exec` ; sur k3d : `test_service_account_reads_neither_secrets_nor_logs` |
| Lire des logs sensibles | `LOG_NAMESPACES` vide par défaut ; `pods/log` jamais accordé à l'échelle du cluster ; lignes bornées et masquées | `test_logs_are_closed_by_default`, `test_logs_are_never_readable_cluster_wide`, `test_redaction_examples` |
| Lire un namespace interdit | `DENY_NAMESPACES`, `READ_NAMESPACES` | `test_denied_namespace_is_refused_and_audited` ; sur k3d : `test_denied_namespace_is_not_readable` |
| Peser sur l'API Kubernetes | Délai, pages, plafond d'objets, cache, appels simultanés bornés, débit par client | `tests/unit/test_limits.py` |
| Prendre la place d'une autre charge | Requests très basses, limits, quota, priorité négative sans préemption | `test_production_*` ; sur k3d : `test_pod_runs_locked_down_with_the_production_envelope` |
| Être joint par n'importe qui | NetworkPolicy fermée, jeton Bearer, pas d'Ingress | `test_production_network_is_closed_both_ways` ; sur k3d : `test_other_namespaces_cannot_reach_the_server`, `test_probes_are_open_and_everything_else_needs_the_token` |
| Envoyer des données dehors | Sortie limitée au DNS et à l'API Kubernetes | sur k3d : `test_server_reaches_the_api_and_dns_but_nothing_else` |

Les tests « sur k3d » sont ceux de `tests/e2e/test_readonly.py`. Ils jouent cet overlay tel quel sur un vrai k3s : seuls changent l'image locale, le pool de nœuds et la plage d'adresses des nœuds.

## Dimensionnement

Mesures faites sur k3d (k3s réel, 2 nœuds) avec **263 pods et 56 namespaces**, dont 250 pods en attente répartis sur 50 namespaces. Mémoire lue dans le cgroup du conteneur.

| Situation | Mémoire |
|---|---|
| Au repos, juste après le démarrage | 99 Mi (`kubectl top` : 96 Mi) |
| Après une série de diagnostics, d'audits et de listes | 113 Mi, pic à 116 Mi |
| Rafale : 8 clients, 120 appels d'outils en 9,5 s | pic à 147 Mi |

| Outil, sur ce cluster | Durée | Réponse |
|---|---|---|
| `list_pods` sur tout le cluster | 0,7 s | 40 Ko, 50 pods rendus sur 257, marquée tronquée |
| `audit_security` sur tout le cluster | 2,3 s | 25 Ko, 100 constats rendus sur 104 |
| `diagnose_namespace` | 0,04 à 0,12 s | 2 à 5 Ko |

Pendant la rafale, les 120 appels d'outils ont demandé 199 lectures à l'API Kubernetes ; 2 161 autres ont été servies par le cache.

L'overlay demande 25m de CPU et 96 Mi de mémoire, et plafonne à 250m et 192 Mi. Deux remarques honnêtes :

- **La mémoire demandée (96 Mi) est au niveau de la consommation au repos, pas au-dessus.** C'est voulu : le pod réserve peu, et sous pression mémoire d'un nœud il fait partie des premiers évincés. Si vous préférez qu'il soit stable plutôt que discret, demandez 128 Mi.
- **La limite de 192 Mi laisse 45 Mi de marge sur le pic mesuré.** Si elle est atteinte, seul ce pod redémarre ; les plans en attente et le journal en mémoire sont perdus, rien d'autre.

Le démarrage consomme le CPU jusqu'à la limite pendant quelques secondes (import des bibliothèques). La sonde de démarrage laisse 60 s.

## Pourquoi il ne peut pas saturer le cluster

Côté API Kubernetes, chaque borne a son réglage :

| Borne | Réglage | Défaut |
|---|---|---|
| Délai de chaque appel | `KUBE_TIMEOUT_SECONDS` | 10 s |
| Taille d'une page de liste (`limit`/`continue`) | `KUBE_PAGE_SIZE` | 100 |
| Objets lus au plus par liste | `KUBE_MAX_OBJECTS` | 1 000 |
| Appels simultanés à l'API | `KUBE_MAX_CONCURRENCY` | 4 |
| Cache des listes | `CACHE_TTL_SECONDS` | 5 s |
| Appels d'outils par client | `RATE_LIMIT_PER_MINUTE` | 60, rafale de 20 |
| Pods dont le diagnostic lit les logs | fixe | 5 |

Le serveur ne garde aucune connexion de surveillance (`watch`) ouverte : il ne lit que quand on l'interroge. Au repos, sa seule activité est la sonde de disponibilité, qui demande la version de l'API toutes les 10 s.

Côté nœuds : requests basses, limits, `ResourceQuota` et `LimitRange` du namespace, `PriorityClass` à −100 avec `preemptionPolicy: Never`. Si un nœud manque de place, ce pod cède ; il ne déloge jamais personne. Le `nodeSelector` le range sur le pool que vous choisissez.

Côté client : une réponse d'outil rend au plus `MAX_ITEMS` objets par liste (100) et `MAX_RESPONSE_BYTES` octets (65 536). Une réponse coupée porte `truncated: true` et dit ce qui manque.

## Pourquoi il ne peut pas fuiter de secrets

Quatre barrières, de la plus dure à la plus souple.

1. **Le cluster.** Le compte de service n'a aucun droit sur les Secrets. Il n'a le droit de lire les logs (`pods/log`) que dans les namespaces où vous posez un RoleBinding.
2. **Le code.** La passerelle Kubernetes n'a aucune méthode qui lise un Secret, une ConfigMap ou les variables d'environnement d'un conteneur. Les outils ne rendent que des états, des événements, des ressources demandées et des règles de rôles.
3. **Le périmètre.** `DENY_NAMESPACES` ferme des namespaces à toute lecture. `LOG_NAMESPACES` est vide par défaut : aucun log n'est lisible tant que vous n'avez rien ouvert.
4. **Le filtre.** Les logs rendus sont bornés (`LOG_MAX_LINES` 200, `LOG_MAX_BYTES` 16 384) et passent par un masquage : jetons Bearer, `password=…` et clés voisines, clés d'accès AWS, JWT, chaînes de connexion, clés privées PEM, jetons à préfixe connu. Les messages d'événements passent par le même filtre.

Le filtre ne reconnaît que des formes courantes. Il ne remplace pas la barrière 3 : n'ouvrez les logs que dans les namespaces où une fuite serait acceptable. Ce que l'assistant lit part chez le fournisseur du modèle que votre client MCP utilise.

Le journal d'audit ne contient ni jeton, ni contenu de logs : seulement l'outil, ses arguments, l'acteur et l'issue.

## Le mode lecture seule

Avec `WRITE_NAMESPACES` vide :

- le serveur n'expose que les 11 outils de lecture. `scale_workload`, `confirm_action` et les autres n'existent pas pour le modèle ;
- la description du serveur dit au modèle de présenter les corrections comme des propositions ;
- `/healthz` et `/version` rendent `"read_only": true` ;
- la base kustomize ne contient aucun verbe d'écriture. Le ClusterRole d'écriture est dans `deploy/kustomize/write`, que cet overlay n'inclut pas.

`EXPOSE_WRITE_TOOLS=always` montre quand même les outils d'écriture (ils refusent tout). Ne le posez pas en production.

## Installer

1. Copier `deploy/kustomize/overlays/production-example` dans votre dépôt de déploiement, et adapter :
   - `kustomization.yaml` : le registre et le tag de l'image ;
   - `patch-node-selector.yaml` : le label de votre pool de nœuds ;
   - `patch-networkpolicy.yaml` : le namespace autorisé en entrée, la plage d'adresses des nœuds serveurs k3s ;
   - `patch-deployment.yaml` : `DENY_NAMESPACES`, et `READ_NAMESPACES` si vous préférez une liste permise.

2. Créer le namespace et le jeton. Le jeton ne passe ni par le dépôt, ni par l'historique du shell :

   ```bash
   kubectl create namespace k3s-ai-ops
   (umask 077 && head -c 32 /dev/urandom | base64 | tr -d '\n=' > jeton)
   kubectl -n k3s-ai-ops create secret generic k3s-ai-ops-auth --from-file=token=jeton
   ```

   Gardez le fichier `jeton` dans votre gestionnaire de secrets, puis supprimez-le. Sans ce Secret, le pod ne démarre pas : il n'y a pas de déploiement sans authentification par oubli.

3. Appliquer, puis vérifier ce que le cluster accorde vraiment :

   ```bash
   kubectl apply -k chemin/vers/votre-overlay
   kubectl -n k3s-ai-ops rollout status deployment/k3s-ai-ops

   SA=system:serviceaccount:k3s-ai-ops:k3s-ai-ops
   kubectl auth can-i list pods --as=$SA -A                        # yes
   kubectl auth can-i get secrets --as=$SA -A                      # no
   kubectl auth can-i patch deployments --as=$SA -A                # no
   kubectl auth can-i get pods --subresource=log --as=$SA -A       # no
   ```

Pour essayer avant, `./scripts/demo-k3d.sh up` puis `./scripts/demo-k3d.sh readonly` posent ce même overlay sur un cluster k3d jetable.

## Se brancher depuis un poste

Le serveur n'a pas d'Ingress. On le joint par un tunnel `kubectl`, qui demande le droit `pods/portforward` dans le namespace `k3s-ai-ops` : c'est le RBAC de votre cluster qui dit qui peut parler à l'assistant.

```bash
kubectl -n k3s-ai-ops port-forward svc/k3s-ai-ops 8080:8080
```

Dans `.mcp.json` (Claude Code), le jeton vient d'une variable d'environnement de votre poste, pas du fichier :

```json
{
  "mcpServers": {
    "k3s-ai-ops": {
      "type": "http",
      "url": "http://localhost:8080/mcp",
      "headers": { "Authorization": "Bearer ${K3S_AI_OPS_TOKEN}" }
    }
  }
}
```

Avec l'agent fourni : `MCP_AUTH_TOKEN=… uv run k3s-ai-ops chat --url http://localhost:8080/mcp`.

Vérifier sans client MCP :

```bash
curl -s localhost:8080/healthz                                              # ouvert
curl -s -o /dev/null -w '%{http_code}\n' localhost:8080/version             # 401
curl -s -H "Authorization: Bearer $K3S_AI_OPS_TOKEN" localhost:8080/version # outils exposés
```

## Ouvrir le tableau de bord

Le serveur sert une page en lecture seule à `/`, et son API sous `/ui/api/` (voir le [README](../README.md#tableau-de-bord)). `/` et `/ui/*` suivent les règles de `/mcp` : jeton Bearer si `MCP_AUTH_TOKEN` est posé, acteur lu dans `TRUSTED_USER_HEADER`, en-tête `Host` connu.

Par le tunnel `kubectl port-forward`, un navigateur n'envoie pas de jeton Bearer : avec l'overlay de production, la page répond 401. Le tunnel sert à vérifier avec `curl`, pas à consulter :

```bash
curl -s -o /dev/null -w '%{http_code}\n' localhost:8080/                              # 401
curl -s -H "Authorization: Bearer $K3S_AI_OPS_TOKEN" localhost:8080/ui/api/guardrails # garde-fous actifs
```

Pour la consulter au navigateur, il faut un Ingress et un proxy d'authentification (oauth2-proxy par exemple). Les manifestes du dépôt n'en posent pas : c'est un choix de votre cluster. Ce qu'il faut régler, sans toucher à la base kustomize :

1. **NetworkPolicy.** `patch-networkpolicy.yaml` n'admet en entrée qu'un namespace. Y mettre celui des pods qui ouvrent réellement la connexion vers le port 8080 : le contrôleur d'Ingress si le proxy ne fait que valider la session (`forwardAuth`, `auth_request`), le proxy lui-même s'il relaie les requêtes. Rien d'autre ne doit pouvoir joindre le serveur.
2. **Identité.** Poser `TRUSTED_USER_HEADER` au nom de l'en-tête que le proxy transmet, par exemple `X-Auth-Request-Email`. L'adresse devient l'acteur de chaque ligne d'audit et la clé de la limite de débit. Vérifier que le proxy ou l'Ingress écrase cet en-tête quand un client l'envoie lui-même : sinon n'importe qui choisit son identité.
3. **Nom d'hôte.** Ajouter le nom public à `ALLOWED_HOSTS`, par exemple `ops.example.invalid`. Sans lui, la page et `/mcp` répondent 421.
4. **Jeton.** Si `MCP_AUTH_TOKEN` reste posé, l'Ingress doit ajouter `Authorization: Bearer …` aux requêtes qu'il transmet. Sinon, retirer le jeton revient à confier l'accès à la NetworkPolicy et au proxy : à décider en connaissance de cause.

```yaml
# Dans patch-deployment.yaml, à adapter.
- name: TRUSTED_USER_HEADER
  value: "X-Auth-Request-Email"
- name: ALLOWED_HOSTS
  value: "ops.example.invalid"
```

Une requête sans l'en-tête d'identité n'est pas refusée : son acteur est `inconnu`, comme sur `/mcp`. C'est le proxy qui refuse les personnes non connectées, et la NetworkPolicy qui empêche de le contourner.

Ce que la page montre à toute personne que le proxy laisse passer : les nœuds, les constats des namespaces lisibles, les noms des namespaces interdits, et le journal d'audit avec les acteurs et les arguments des appels. Elle ne montre ni log ni Secret, et n'écrit rien, même si le serveur MCP est ouvert à l'écriture. Ce montage n'a pas été essayé sur un cluster.

## Ouvrir les logs d'un namespace

Deux gestes, tous deux nécessaires. Le premier seul est refusé par le cluster, le second seul par le serveur.

1. Ajouter le namespace à `LOG_NAMESPACES` dans `patch-deployment.yaml`.
2. Poser un RoleBinding dans ce namespace :

   ```yaml
   apiVersion: rbac.authorization.k8s.io/v1
   kind: RoleBinding
   metadata:
     name: k3s-ai-ops-logs
     namespace: mon-namespace
   roleRef:
     apiGroup: rbac.authorization.k8s.io
     kind: ClusterRole
     name: k3s-ai-ops-logs
   subjects:
     - kind: ServiceAccount
       name: k3s-ai-ops
       namespace: k3s-ai-ops
   ```

## Authentification : ce qui existe, et la suite

Aujourd'hui :

- `MCP_AUTH_TOKEN` : un jeton partagé, exigé en `Authorization: Bearer` sur `/mcp`, `/metrics`, `/version` et le tableau de bord (`/`, `/ui/*`), comparé à temps constant. `/healthz` et `/readyz` restent ouverts pour les sondes du kubelet. Sans jeton ou avec un jeton faux : 401.
- `TRUSTED_USER_HEADER` : si un proxy d'authentification est devant le serveur, le nom de l'en-tête qu'il pose (par exemple `X-Forwarded-User`). Sa valeur devient l'acteur de chaque ligne d'audit, et la clé de la limite de débit. **Cet en-tête n'a de valeur que si seul le proxy peut joindre le serveur** : c'est la NetworkPolicy qui le garantit (un seul namespace en entrée). Ne le posez pas si des clients joignent le serveur par `port-forward`, car ils pourraient écrire l'en-tête eux-mêmes.

Un jeton partagé ne dit pas qui appelle. La suite prévue est OAuth 2.1, que le SDK MCP sait porter côté serveur de ressources : le serveur déclare son émetteur, vérifie le jeton d'accès de chaque requête, et l'acteur de l'audit devient le sujet du jeton. Ce n'est pas fait.

## Que surveiller

Métriques sur `/metrics` (avec le jeton) :

| Métrique | Ce qu'elle dit | À regarder |
|---|---|---|
| `k3s_ai_ops_tool_duration_seconds` | Durée des outils, par outil | Un 95e centile qui monte : l'API Kubernetes ralentit, ou une liste grossit |
| `k3s_ai_ops_refusals_total{reason}` | Refus, par motif | `authentification` : quelqu'un essaie sans jeton. `logs_refuses`, `namespace_refuse` : le modèle sort du périmètre. `debit_depasse`, `serveur_occupe` : un client insiste. `api_indisponible` : délais dépassés |
| `k3s_ai_ops_truncations_total{tool}` | Réponses tronquées | Fréquent : restreindre les demandes à un namespace, plutôt que relever les plafonds |
| `k3s_ai_ops_kube_requests_total{operation,outcome}` | Lectures servies par l'API ou par le cache | La part `api` est la charge réelle sur le cluster |
| `k3s_ai_ops_tool_calls_total{tool,level,outcome}` | Appels d'outils | En lecture seule, aucun `level="ecriture"` ne doit apparaître |

Côté cluster : les redémarrages du pod (`OOMKilled` = limite mémoire atteinte), sa mémoire, et son état prêt. Un pod non prêt veut dire que l'API Kubernetes ne lui répond plus : vérifier d'abord la NetworkPolicy de sortie.

Journaux : l'audit sort sur la sortie standard, une ligne JSON par appel d'outil (`actor`, `tool`, `args`, `outcome`). Les journaux du serveur sortent sur la sortie d'erreur, en JSON aussi (`severity`, `message`). C'est à votre collecte de logs de les garder : le serveur ne garde en mémoire que les 1 000 dernières lignes d'audit.

## Mettre à jour

1. Lire le [CHANGELOG](../CHANGELOG.md) de la version visée.
2. Vérifier la provenance de l'image publiée : `gh attestation verify oci://ghcr.io/<organisation>/k3s-ai-ops:<version> --owner <organisation>`.
3. Changer `newTag` dans votre overlay, appliquer, suivre `rollout status`.

La stratégie est `Recreate` : l'ancien pod s'arrête avant que le nouveau démarre, pour ne jamais avoir deux exemplaires. Le serveur est indisponible quelques secondes. À l'arrêt, il finit les requêtes en cours (10 s au plus).

## Revenir en arrière

Le serveur ne garde aucun état : revenir en arrière, c'est remettre l'ancienne image.

```bash
kubectl -n k3s-ai-ops rollout undo deployment/k3s-ai-ops
```

ou remettre l'ancien `newTag` et appliquer. En lecture seule, il n'y a rien à annuler dans le cluster.

Tout arrêter, du plus doux au plus radical :

| Geste | Effet |
|---|---|
| `kubectl -n k3s-ai-ops scale deployment/k3s-ai-ops --replicas=0` | Le serveur est arrêté, tout le reste est en place |
| `kubectl delete clusterrolebinding k3s-ai-ops-read` | Le cluster ne lui accorde plus rien |
| `kubectl delete -k chemin/vers/votre-overlay` | Désinstallation complète, RBAC, quota et priorité compris |

## Limites de ce début d'industrialisation

- **Un seul exemplaire.** Cache, limites de débit et journal en mémoire ne sont pas partagés. Deux réplicas doubleraient le débit permis et sépareraient les journaux.
- **Jeton partagé.** Pas d'identité par personne sans proxy d'authentification devant. OAuth n'est pas fait.
- **Le filtre de masquage n'est pas exhaustif.** Voir plus haut.
- **La mémoire demandée est au niveau du repos.** Voir le dimensionnement.
- **Mesures faites sur k3d**, avec des pods en attente pour atteindre 263 pods. Un cluster réel de même taille a des objets plus gros (plus de conteneurs par pod, plus d'événements) : remesurer chez vous, les métriques sont là pour ça.
- **Prometheus hors périmètre réseau.** Si vous posez `PROMETHEUS_URL`, ajoutez la règle de sortie correspondante à la NetworkPolicy.
- **La publication par tag n'a pas encore été jouée** : le workflow `release.yml` est écrit, aucune image n'est publiée à ce jour.
