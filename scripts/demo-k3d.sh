#!/usr/bin/env bash
# Démo complète sur un cluster k3d jetable.
#   ./scripts/demo-k3d.sh up     crée le cluster, construit l'image, déploie tout
#   ./scripts/demo-k3d.sh down   supprime le cluster
#
# Le script n'écrit jamais dans votre ~/.kube/config : il range l'accès au
# cluster de démo dans .kube/demo.yaml, et toutes les commandes l'utilisent.
set -euo pipefail

CLUSTER="${CLUSTER:-k3s-ai-ops}"
IMAGE="k3s-ai-ops:dev"
TOOL="${CONTAINER_TOOL:-docker}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export KUBECONFIG="$ROOT/.kube/demo.yaml"

up() {
  mkdir -p "$ROOT/.kube"
  if ! k3d cluster list "$CLUSTER" >/dev/null 2>&1; then
    k3d cluster create "$CLUSTER" --agents 1 --wait \
      --kubeconfig-update-default=false \
      --k3s-node-label "pool=general@server:0" \
      --k3s-node-label "pool=batch@agent:0"
  fi
  k3d kubeconfig get "$CLUSTER" > "$KUBECONFIG"
  chmod 600 "$KUBECONFIG"

  "$TOOL" build -t "$IMAGE" "$ROOT"
  tarball="$(mktemp --suffix=.tar)"
  "$TOOL" save "$IMAGE" -o "$tarball"
  k3d image import "$tarball" -c "$CLUSTER"
  rm -f "$tarball"

  kubectl apply -k "$ROOT/deploy/kustomize/overlays/k3d"
  kubectl -n k3s-ai-ops rollout restart deployment/k3s-ai-ops >/dev/null
  kubectl -n k3s-ai-ops rollout status deployment/k3s-ai-ops --timeout=180s
  kubectl -n demo rollout status deployment/api --timeout=180s

  echo "Attente des pannes de démonstration (CrashLoopBackOff, OOMKilled)…"
  for _ in $(seq 1 60); do
    states="$(kubectl -n demo get pods -o jsonpath='{range .items[*]}{.status.containerStatuses[*].lastState.terminated.reason}{" "}{end}')"
    if [[ "$states" == *OOMKilled* && "$states" == *Error* ]]; then break; fi
    sleep 3
  done
  kubectl -n demo get pods

  cat <<MSG

Cluster prêt. Dans un terminal :
  export KUBECONFIG=$KUBECONFIG
  kubectl -n k3s-ai-ops port-forward svc/k3s-ai-ops 8080:8080
Dans un autre :
  uv run k3s-ai-ops chat --url http://localhost:8080/mcp
MSG
}

down() {
  k3d cluster delete "$CLUSTER"
  rm -f "$KUBECONFIG"
}

case "${1:-up}" in
  up) up ;;
  down) down ;;
  *) echo "usage : $0 [up|down]" >&2; exit 2 ;;
esac
