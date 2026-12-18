#!/usr/bin/env bash
# verify-vlan-connectivity.sh — Verify L2 reachability between two LKE nodes
# over the VLAN interface managed by universal-lke-vlan-controller.
#
# The controller sets a `vlan-ip` label on each node once the VLAN interface is
# attached and the node has returned to Ready.  This script picks two labelled
# nodes, schedules a host-network debug pod on each, and pings the peer's
# VLAN IP via the interface that owns the node's VLAN address.
#
# Usage:
#   ./scripts/verify-vlan-connectivity.sh [options]
#
# Options:
#   --kubeconfig <path>   Kubeconfig for the target cluster (default: $KUBECONFIG)
#   --namespace <ns>      Namespace for debug pods (default: lke-vlan-controller)
#   --tier <standard|enterprise>  LKE tier (default: standard)
#   --image <image>       Debug image (default: nicolaka/netshoot)
#   --help, -h            Show this help
#
# Requirements:
#   - kubectl configured and pointing at the target cluster
#   - At least two nodes with the `vlan-ip` label set by the controller
#   - The VLAN interface is up and routable on both nodes
#
# Exit codes:
#   0  All pings succeeded
#   1  Setup or ping failure
#
# Examples:
#   ./scripts/verify-vlan-connectivity.sh
#   ./scripts/verify-vlan-connectivity.sh --kubeconfig kubeconfig-vlan-test-standard.yaml --tier standard
#   ./scripts/verify-vlan-connectivity.sh --kubeconfig kubeconfig-vlan-test-enterprise.yaml --tier enterprise

set -euo pipefail

usage() {
  sed -n '2,/^$/p' "$0" | sed 's/^# \{0,1\}//'
  exit "${1:-0}"
}

KUBECONFIG_PATH="${KUBECONFIG:-}"
NAMESPACE="lke-vlan-controller"
TIER="standard"
DEBUG_IMAGE="nicolaka/netshoot"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --kubeconfig)
      KUBECONFIG_PATH="$2"
      shift 2
      ;;
    --namespace)
      NAMESPACE="$2"
      shift 2
      ;;
    --tier)
      TIER="$2"
      shift 2
      ;;
    --image)
      DEBUG_IMAGE="$2"
      shift 2
      ;;
    -h|--help)
      usage 0
      ;;
    *)
      echo "ERROR: unknown argument: $1" >&2
      usage 1
      ;;
  esac
done

if [[ -z "$KUBECONFIG_PATH" ]]; then
  echo "ERROR: kubeconfig is required. Pass --kubeconfig <path> or export KUBECONFIG." >&2
  exit 1
fi

if [[ ! -f "$KUBECONFIG_PATH" ]]; then
  echo "ERROR: kubeconfig not found: $KUBECONFIG_PATH" >&2
  exit 1
fi

case "$TIER" in
  standard|enterprise) ;;
  *)
    echo "ERROR: --tier must be 'standard' or 'enterprise' (got: $TIER)" >&2
    exit 1
    ;;
esac

KCTL="kubectl --kubeconfig $KUBECONFIG_PATH -n $NAMESPACE"

# --- Cleanup ------------------------------------------------------------------

pods_to_cleanup=()

cleanup() {
  for p in "${pods_to_cleanup[@]}"; do
    $KCTL delete pod "$p" --ignore-not-found --wait=false >/dev/null 2>&1 || true
  done
}
trap cleanup EXIT INT TERM

# --- Helpers ------------------------------------------------------------------

echo "INFO: tier=$TIER kubeconfig=$KUBECONFIG_PATH namespace=$NAMESPACE"

# Collect nodes carrying the vlan-ip label.  The controller writes the label
# as <ip>_<prefix> (e.g. 172.20.200.3_24) because Kubernetes label values cannot
# contain slashes.
NODES_JSON="$($KCTL get nodes -L vlan-ip -o json)"
LABELLED_NODES=$(echo "$NODES_JSON" | jq -r '
  .items[]
  | select(.metadata.labels["vlan-ip"] != null and .metadata.labels["vlan-ip"] != "")
  | .metadata.name + "|" + .metadata.labels["vlan-ip"]
')

NODE_COUNT=$(echo "$LABELLED_NODES" | grep -c . || true)
if [[ "$NODE_COUNT" -lt 2 ]]; then
  echo "FAIL: need at least 2 nodes with the vlan-ip label, found $NODE_COUNT" >&2
  echo "      Nodes with label:" >&2
  while IFS= read -r line; do echo "        $line" >&2; done <<<"$LABELLED_NODES"
  exit 1
fi

echo "INFO: found $NODE_COUNT node(s) with vlan-ip label"
while IFS= read -r line; do echo "  - $line"; done <<<"$LABELLED_NODES"

# Pick the first two labelled nodes.
NODE_A=$(echo "$LABELLED_NODES" | head -1 | cut -d'|' -f1)
LABEL_A=$(echo "$LABELLED_NODES" | head -1 | cut -d'|' -f2)
NODE_B=$(echo "$LABELLED_NODES" | sed -n '2p' | cut -d'|' -f1)
LABEL_B=$(echo "$LABELLED_NODES" | sed -n '2p' | cut -d'|' -f2)

# Parse the VLAN IP from the label value (172.20.200.3_24 -> 172.20.200.3).
VLAN_IP_A=$(echo "$LABEL_A" | cut -d_ -f1)
VLAN_IP_B=$(echo "$LABEL_B" | cut -d_ -f1)

echo ""
echo "INFO: node A: $NODE_A  vlan-ip: $VLAN_IP_A  (label=$LABEL_A)"
echo "INFO: node B: $NODE_B  vlan-ip: $VLAN_IP_B  (label=$LABEL_B)"
echo ""

# --- Schedule debug pods ------------------------------------------------------

# Run a hostNetwork pod on each chosen node.  hostNetwork gives access to the
# host VLAN interface so we can ping the peer's VLAN IP directly.
run_debug_pod() {
  local pod_name="$1"
  local node_name="$2"

  $KCTL run "$pod_name" \
    --image="$DEBUG_IMAGE" \
    --restart=Never \
    --overrides "$(cat <<EOF
{
  "apiVersion": "v1",
  "spec": {
    "nodeName": "$node_name",
    "hostNetwork": true,
    "terminationGracePeriodSeconds": 0,
    "containers": [
      {
        "name": "debug",
        "image": "$DEBUG_IMAGE",
        "command": ["/bin/sh", "-c", "sleep 300"],
        "securityContext": {"privileged": true}
      }
    ]
  }
}
EOF
)" >/dev/null

  pods_to_cleanup+=("$pod_name")
  $KCTL wait pod "$pod_name" --for=condition=Ready --timeout=90s >/dev/null
}

POD_A="vlan-verify-a-$$"
POD_B="vlan-verify-b-$$"

echo "INFO: scheduling debug pod $POD_A on $NODE_A"
run_debug_pod "$POD_A" "$NODE_A"

echo "INFO: scheduling debug pod $POD_B on $NODE_B"
run_debug_pod "$POD_B" "$NODE_B"

# --- Ping checks --------------------------------------------------------------

echo ""
echo "=== VLAN L2 reachability ($TIER) ==="

ping_from() {
  local pod="$1"
  local src_node="$2"
  local dst_ip="$3"
  local dst_node="$4"
  local local_ip="$5"
  local dev

  # On LKE-E v1.35+ the VLAN is a Linode Interface and its kernel name is not
  # guaranteed to be eth1 (public/VPC/VLAN ordering varies).  Find the
  # interface that owns this node's VLAN address.
  dev=$($KCTL exec "$pod" -- ip -o -4 addr show 2>/dev/null \
    | awk -v ip="$local_ip" '$4 ~ ("^" ip "/") {print $2; exit}')

  if [[ -z "$dev" ]]; then
    echo "  $src_node ($pod) -> $dst_node ($dst_ip) ... FAIL (no interface has $local_ip)"
    return 1
  fi

  echo -n "  $src_node ($pod) -> $dst_node ($dst_ip) via $dev ... "
  if $KCTL exec "$pod" -- ping -c 3 -W 2 -I "$dev" "$dst_ip" >/dev/null 2>&1; then
    echo "PASS"
    return 0
  else
    echo "FAIL"
    return 1
  fi
}

FAIL=0
ping_from "$POD_A" "$NODE_A" "$VLAN_IP_B" "$NODE_B" "$VLAN_IP_A" || FAIL=1
ping_from "$POD_B" "$NODE_B" "$VLAN_IP_A" "$NODE_A" "$VLAN_IP_B" || FAIL=1

# --- Enterprise-only IPv6 SLAAC check ----------------------------------------

if [[ "$TIER" == "enterprise" ]]; then
  echo ""
  echo "=== IPv6 SLAAC preservation (enterprise) ==="
  for pod in "$POD_A" "$POD_B"; do
    echo -n "  $pod host global IPv6 ... "
    # The public interface is not necessarily eth0 on Linode-Interfaces nodes.
    if $KCTL exec "$pod" -- ip -6 -o addr show scope global 2>/dev/null | grep -q 'inet6'; then
      echo "PASS (non-link-local address present)"
    else
      echo "FAIL (no global IPv6 address — SLAAC may be lost)"
      FAIL=1
    fi
  done
fi

# --- Summary ------------------------------------------------------------------

echo ""
if [[ "$FAIL" -eq 0 ]]; then
  echo "PASS: VLAN connectivity verified between $NODE_A and $NODE_B over the VLAN interface"
  exit 0
else
  echo "FAIL: one or more VLAN connectivity checks failed"
  exit 1
fi