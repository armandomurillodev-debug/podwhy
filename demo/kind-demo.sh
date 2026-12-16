#!/usr/bin/env bash
# Spin up a throwaway kind cluster, deploy ten broken workloads (and one healthy
# one), and let podwhy explain each failure.
#
# Needs: docker, kind, kubectl, and podwhy installed (pip install -e .)
set -euo pipefail

CLUSTER="${CLUSTER:-podwhy-demo}"
WAIT="${WAIT:-90}"
cd "$(dirname "$0")/.."

if ! kind get clusters 2>/dev/null | grep -qx "$CLUSTER"; then
  kind create cluster --name "$CLUSTER"
fi
kubectl config use-context "kind-$CLUSTER" >/dev/null

kubectl apply -f examples/broken/00-namespace.yaml
kubectl apply -f examples/broken/

echo "Waiting ${WAIT}s for the workloads to fail in interesting ways..."
sleep "$WAIT"

kubectl -n podwhy-demo get pods
echo
podwhy -n podwhy-demo || true

echo
echo "Done. Delete the cluster with: kind delete cluster --name $CLUSTER"
