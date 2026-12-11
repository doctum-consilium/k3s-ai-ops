# Démo en 4 minutes

Un scénario pour un entretien. Il montre un diagnostic, un audit, puis une modification refusée, confirmée, tracée et annulée.

## Avant l'entretien (3 minutes, une fois)

```bash
./scripts/demo-k3d.sh up
```

Puis, dans un premier terminal, à laisser ouvert :

```bash
export KUBECONFIG=$PWD/.kube/demo.yaml
kubectl -n k3s-ai-ops port-forward svc/k3s-ai-ops 8080:8080
```

Dans un second terminal, celui de la démo :

```bash
export KUBECONFIG=$PWD/.kube/demo.yaml
alias ask='uv run k3s-ai-ops ask --url http://localhost:8080/mcp'
```

Plan B sans Docker : `uv run k3s-ai-ops demo` joue le même scénario sur un faux cluster.

La démo utilise le faux LLM (`LLM_MODE=mock`) : mêmes questions, mêmes réponses, sans GPU. Pour un vrai modèle, posez `LLM_MODE=live`, `LLM_BASE_URL` et `LLM_MODEL` dans ce second terminal.

## 1. Le décor (30 s)

> « Voici un cluster k3s avec cinq applications. Quatre ont un problème. »

```bash
kubectl -n demo get pods
```

On voit `crashy` en erreur, `leaky` en OOMKilled, `greedy` en Pending.

## 2. Diagnostic (45 s)

> « Je demande à l'assistant ce qui ne va pas. Il n'a pas kubectl : il a 17 outils, pas un de plus. »

```bash
ask "Pourquoi le namespace demo est-il en panne ?"
```

Sortie attendue (extrait réel) :

```text
  [outil] diagnose_namespace {"namespace": "demo"}
Namespace demo : 3 problème(s).
- [CRASH_LOOP] Pod/demo/crashy-… : Le conteneur « app » plante en boucle (5 redémarrages).
- [PENDING_UNSCHEDULABLE] Pod/demo/greedy-… : Aucun nœud ne peut accueillir le pod : 0/2 nodes are available: 2 Insufficient memory.
- [OOM_KILLED] Pod/demo/leaky-… : Le conteneur « app » a été tué pour dépassement mémoire (limite : 32Mi, 5 redémarrages).
- Dernière ligne de logs de crashy-… : Erreur : variable DATABASE_URL absente
```

À dire : l'outil a lu les états, les événements et les logs, et donne la cause probable de chaque panne.

## 3. Sécurité (45 s)

```bash
ask "Fais un audit de sécurité du namespace demo"
```

Sur un cluster neuf, on obtient cinq constats : conteneur privilégié, root, image `nginx:latest`, pas de NetworkPolicy, ServiceAccount administrateur du cluster.

> « Et l'assistant lui-même ? Il tourne avec un compte de service. Voici ce qu'il a le droit de faire. »

```bash
SA=system:serviceaccount:k3s-ai-ops:k3s-ai-ops
kubectl auth can-i get secrets --as=$SA -A          # no
kubectl auth can-i delete pods --as=$SA -n demo     # no
kubectl auth can-i patch deployments --as=$SA -n demo      # yes
kubectl auth can-i patch deployments --as=$SA -n default   # no
kubectl auth can-i get pods --subresource=log --as=$SA -n demo      # yes
kubectl auth can-i get pods --subresource=log --as=$SA -n default   # no
```

Les logs ne sont ouverts que dans `demo` : par le serveur (`LOG_NAMESPACES`) et par le cluster (RoleBinding).

## 4. Une écriture, en deux temps (60 s)

> « Maintenant je lui demande de modifier le cluster. »

```bash
ask "Passe api à 3 réplicas dans le namespace demo"
```

```text
--- Plan à confirmer ---
Action  : scale_workload {"namespace": "demo", "name": "api", "kind": "Deployment", "replicas": 3}
Avant   : {"replicas": 2}
Après   : {"replicas": 3}
Empreinte : 3490a1111e5917eb (jeton valable 300 s)
Non confirmé : rien n'a été modifié.
```

```bash
kubectl -n demo get deploy api      # toujours 2/2
```

> « Rien n'a bougé. Le modèle a produit un plan, vérifié à blanc par Kubernetes. Il n'a ni le jeton ni l'outil de confirmation. C'est moi qui confirme. »

```bash
ask --yes "Passe api à 3 réplicas dans le namespace demo"
kubectl -n demo get deploy api      # 3/3
```

La dernière ligne donne un identifiant d'audit, par exemple `0a9f14c5623d`.

## 5. La trace et le retour arrière (45 s)

```bash
kubectl -n k3s-ai-ops logs deploy/k3s-ai-ops | grep '"before"' | tail -1
```

```json
{"actor": "client-mcp", "after": {"replicas": 3}, "before": {"replicas": 2}, "id": "0a9f14c5623d", "level": "ecriture", "outcome": "ok", "rollback": {"tool": "scale_workload", "args": {"replicas": 2, "…": "…"}}, "tool": "scale_workload", "…": "…"}
```

> « Chaque action laisse une ligne JSON avec l'état d'avant. Le retour arrière en découle, et lui aussi demande confirmation. »

```bash
ask --yes "Annule l'action 0a9f14c5623d"      # remplacer par l'identifiant affiché
kubectl -n demo get deploy api                # 2/2
```

## 6. Le refus (15 s)

```bash
ask "Passe coredns à 0 réplicas dans le namespace kube-system"
```

```text
L'outil scale_workload a refusé : Error executing tool scale_workload: [namespace_refuse] Écriture refusée dans « kube-system ». Namespaces ouverts : demo.
```

> « Deux barrières : le serveur refuse, et même s'il ne refusait pas, le RBAC du cluster refuserait. »

## Questions probables

| Question | Réponse courte |
|---|---|
| Et si le modèle hallucine une action ? | Il ne peut appeler que les outils de la liste blanche. Un outil inventé n'existe pas côté serveur. |
| Et s'il confirme tout seul ? | Avec l'agent fourni il ne peut pas : il n'a ni l'outil ni le jeton. Avec un autre client MCP, c'est le client qui doit demander l'accord. C'est écrit dans les limites du README. |
| Pourquoi un faux LLM ? | Pour des tests déterministes et une démo sans GPU. Le client réel parle à toute API compatible OpenAI. |
| Comment tout arrêter ? | `DRY_RUN=true`, ou vider `WRITE_NAMESPACES`, ou retirer le RoleBinding. Voir `docs/ROLLBACK.md`. |
| Et sur un vrai cluster partagé ? | En lecture seule : aucun outil d'écriture exposé, logs fermés, charge bornée sur l'API, jeton d'accès. `./scripts/demo-k3d.sh readonly` le montre sur ce cluster. Voir `docs/PRODUCTION.md`. |

## Après

```bash
./scripts/demo-k3d.sh down
```
