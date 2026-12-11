# Retour arrière

Deux voies : par l'outil, ou à la main avec `kubectl`. La voie manuelle marche même si le serveur est arrêté.

## Par l'outil

1. Retrouver l'identifiant d'audit de l'action. Il est rendu à la confirmation, et il est dans le journal :

   ```bash
   kubectl -n k3s-ai-ops logs deploy/k3s-ai-ops | grep '"outcome": "ok"' | grep '"before"'
   ```

   L'outil `read_audit_log` rend les mêmes lignes.

2. Appeler `rollback_action(audit_id)`. Le serveur rend un plan : l'action inverse, calculée depuis l'état d'avant gardé dans le journal.

3. Confirmer avec `confirm_action(token)`.

Le retour arrière est une écriture comme une autre : même liste blanche, même confirmation, même ligne d'audit.

## Action par action

| Action | Retour arrière par l'outil | À la main |
|---|---|---|
| `scale_workload` | Oui : remet l'ancien nombre de réplicas. | `kubectl -n NS scale deployment/NOM --replicas=N` |
| `apply_resources` | Oui : remet les anciennes requests et limits, et retire celles qui n'existaient pas. | `kubectl -n NS rollout undo deployment/NOM` |
| `move_to_node_pool` | Oui : remet l'ancien nodeSelector, ou le retire. | `kubectl -n NS rollout undo deployment/NOM` |
| `apply_network_policy` | Oui : remet la politique d'avant. Si elle n'existait pas, elle est neutralisée (mode `allow-all`), pas supprimée : l'outil n'a pas le droit de supprimer. | `kubectl -n NS delete networkpolicy k3s-ai-ops-default` |
| `restart_workload` | Non : un redémarrage ne s'annule pas. | Si les nouveaux pods échouent : `kubectl -n NS rollout undo deployment/NOM` |

L'état d'avant de chaque écriture est dans le champ `before` de sa ligne d'audit. C'est la référence si un retour manuel est nécessaire.

## Tout arrêter

Du plus doux au plus radical.

| Geste | Effet |
|---|---|
| `DRY_RUN=true` sur le Deployment | Les plans restent possibles, plus rien n'est écrit. |
| `WRITE_NAMESPACES=""` | Toute écriture est refusée par le serveur. |
| `kubectl -n NS delete rolebinding k3s-ai-ops-write` | Le cluster lui-même refuse les écritures dans ce namespace, quoi que fasse le serveur. |
| `kubectl -n k3s-ai-ops scale deployment/k3s-ai-ops --replicas=0` | Le serveur est arrêté. Les jetons en attente sont perdus. |
| `kubectl delete -k deploy/kustomize/overlays/k3d` (ou votre overlay) | Désinstallation complète, RBAC compris. |

## Limites

- Le plan est refait à la confirmation : si l'état a changé entre le plan et la confirmation, c'est l'état lu à la confirmation qui est gardé pour le retour arrière.
- Un retour arrière remet l'état d'avant l'action visée. Si d'autres actions ont eu lieu depuis sur le même objet, elles sont écrasées. Le plan montre l'avant et l'après : le lire avant de confirmer.
- Le serveur garde en mémoire les 1 000 dernières lignes du journal. Après un redémarrage du pod, `rollback_action` ne retrouve plus les anciennes entrées : utiliser la voie manuelle, avec les lignes gardées par la collecte de logs. Poser `AUDIT_LOG_PATH` sur un volume persistant évite cette perte.
- En lecture seule, `rollback_action` n'est pas exposé : il n'y a rien à annuler. Voir [PRODUCTION.md](PRODUCTION.md) pour le retour arrière du serveur lui-même.
