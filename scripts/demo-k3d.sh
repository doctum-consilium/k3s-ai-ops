#!/usr/bin/env bash
# Démo complète sur un cluster k3d jetable.
#   ./scripts/demo-k3d.sh up        crée le cluster, construit l'image, déploie tout
#   ./scripts/demo-k3d.sh readonly  rebascule le serveur sur l'overlay de production,
#                                   en lecture seule (après « up »)
#   ./scripts/demo-k3d.sh down      supprime le cluster
#
# Le script n'écrit jamais dans votre ~/.kube/config : il range l'accès au
# cluster de démo dans .kube/demo.yaml, et toutes les commandes l'utilisent.
set -euo pipefail

CLUSTER="${CLUSTER:-k3s-ai-ops}"
IMAGE="k3s-ai-ops:dev"
TOOL="${CONTAINER_TOOL:-docker}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BUILD_DIR="${BUILD_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/k3s-ai-ops-build}"
TOKEN_FILE="$ROOT/.kube/demo-token"
export KUBECONFIG="$ROOT/.kube/demo.yaml"

# Garde : ce script ne parle qu'à un cluster k3d, jamais au cluster par défaut du poste.
only_k3d() {
  local context
  context="$(kubectl config current-context 2>/dev/null || true)"
  if [[ "$context" != k3d-* ]]; then
    echo "refus : le contexte est « $context », un cluster k3d est attendu" >&2
    exit 1
  fi
}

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
  only_k3d

  "$TOOL" build -t "$IMAGE" "$ROOT"
  mkdir -p "$BUILD_DIR"
  tarball="$(mktemp --tmpdir="$BUILD_DIR" --suffix=.tar)"
  "$TOOL" save "$IMAGE" -o "$tarball"
  k3d image import "$tarball" -c "$CLUSTER"
  rm -f "$tarball"

  # Après un passage par « readonly » : son quota refuserait le pod de la démo.
  kubectl -n k3s-ai-ops delete resourcequota,limitrange k3s-ai-ops --ignore-not-found 2>/dev/null || true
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

# Même cluster, mais le serveur tel qu'en production : lecture seule, jeton exigé,
# réseau fermé, petite enveloppe de ressources. Les droits d'écriture et de lecture
# des logs posés par « up » sont retirés. Le jeton de démo est tiré au hasard et
# rangé dans .kube/demo-token (hors du dépôt), jamais affiché.
readonly_mode() {
  only_k3d
  kubectl -n demo delete rolebinding k3s-ai-ops-write k3s-ai-ops-logs --ignore-not-found
  kubectl delete clusterrole k3s-ai-ops-write --ignore-not-found
  if [[ ! -s "$TOKEN_FILE" ]]; then
    (umask 077 && head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n' > "$TOKEN_FILE")
  fi
  kubectl -n k3s-ai-ops create secret generic k3s-ai-ops-auth \
    --from-file=token="$TOKEN_FILE" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
  kubectl apply -k "$ROOT/deploy/kustomize/overlays/k3d-readonly"
  kubectl -n k3s-ai-ops rollout restart deployment/k3s-ai-ops >/dev/null
  kubectl -n k3s-ai-ops rollout status deployment/k3s-ai-ops --timeout=180s
  cat <<MSG

Serveur en lecture seule, jeton exigé. Dans un terminal :
  export KUBECONFIG=$KUBECONFIG
  kubectl -n k3s-ai-ops port-forward svc/k3s-ai-ops 8080:8080
Dans un autre :
  export MCP_AUTH_TOKEN=\$(cat $TOKEN_FILE)
  uv run k3s-ai-ops chat --url http://localhost:8080/mcp
MSG
}

down() {
  k3d cluster delete "$CLUSTER"
  rm -f "$KUBECONFIG" "$TOKEN_FILE"
}

case "${1:-up}" in
  up) up ;;
  readonly) readonly_mode ;;
  down) down ;;
  *) echo "usage : $0 [up|readonly|down]" >&2; exit 2 ;;
esac
