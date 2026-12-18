# pylinode-vlan-attacher

Python controller for the `universal-lke-vlan-controller` chart using the Kubernetes API + Linode API (`linode_api4`).

It supports both LKE Enterprise network-interface models:

- **Configuration profile** (Kubernetes <=1.34): interfaces live in
  `/v4/linode/instances/{id}/configs`; the controller uses `config-update`.
- **Linode Interfaces** (Kubernetes >=1.35): the config profile has
  `interfaces: null` and the real interfaces live at
  `/v4beta/linode/instances/{id}/interfaces`; the controller creates the VLAN
  interface with `POST` while the Linode is powered off.

The model is detected per node. VLAN IP tracking reads both sources so mixed
clusters cannot allocate a duplicate address, and a failed attach after
shutdown always restores power to the Linode.

It supports active/standby operation with a Kubernetes `Lease`:
- leader acquires/renews `LEASE_NAME` and runs reconcile loop
- standby instances keep polling the lease and take over on expiry
- leader is sticky: standby does not preempt a healthy leader

## Local run

Prereqs:
- Python managed by `uv`
- kubeconfig pointing to the target cluster
- Linode personal access token with Linodes read/write

Install deps:

```bash
uv sync
```

Run with environment variables:

```bash
export LINODE_TOKEN="<token>"
export VLAN_NAME="my-private-vlan"
export VLAN_CIDR="172.16.1.0/24"
export EXCLUDED_IPS="172.16.1.1 172.16.1.2"
export MY_NAMESPACE="lke-vlan-controller"
# Optional; defaults to local-dev-<pid>
export MY_POD_NAME="local-dev-1"
export LEASE_NAME="pylinode-vlan-attacher-leader"
export LEASE_DURATION_SECONDS="30"
export RENEW_INTERVAL_SECONDS="10"
export POLL_INTERVAL_SECONDS="60"
export NODE_SELECTOR="vlan=enabled"
export APPLY_CHANGES="false"
export CREATE_NAMESPACE_IF_MISSING="false"
# Drain before shutdown (default true)
export DRAIN_ENABLED="true"
export DRAIN_TIMEOUT="120"
# Exclude nodes by label (empty disables)
export EXCLUDE_LABEL_KEY="lke-vlan-exclude"
# Wait timeouts (seconds)
export BOOT_WAIT_TIMEOUT="600"
export LINODE_WAIT_TIMEOUT="300"
export NOT_READY_WAIT_TIMEOUT="180"
# Cooldown after a failed attach before retrying (default 300)
export ATTACH_RETRY_SECONDS="300"

uv run pylinode-vlan-attacher
```

If the namespace does not exist, create it first:

```bash
kubectl create namespace lke-vlan-controller
```

To simulate standby mode locally, open a second terminal with a different `MY_POD_NAME` and run the same command. One process should log `leader mode`, the other `standby mode`.

## Docker

Image version is sourced from `pylinode-vlan-attacher/VERSION` in CI. The GitHub Actions workflow publishes both `:latest` and `:<VERSION>` tags to GHCR.

Published package:
- `ghcr.io/ram-pi/pylinode-vlan-attacher`
- https://github.com/ram-pi/linode-charts/pkgs/container/pylinode-vlan-attacher

Build image:

```bash
docker build -t pylinode-vlan-attacher:dev .
```

Run against local kubeconfig:

```bash
docker run --rm -it \
  -e LINODE_TOKEN="<token>" \
  -e VLAN_NAME="my-private-vlan" \
  -e VLAN_CIDR="172.16.1.0/24" \
  -e EXCLUDED_IPS="172.16.1.1 172.16.1.2" \
  -e MY_NAMESPACE="lke-vlan-controller" \
  -e MY_POD_NAME="docker-dev-1" \
  -e LEASE_NAME="pylinode-vlan-attacher-leader" \
  -e LEASE_DURATION_SECONDS="30" \
  -e RENEW_INTERVAL_SECONDS="10" \
  -e POLL_INTERVAL_SECONDS="60" \
  -e NODE_SELECTOR="vlan=enabled" \
  -e APPLY_CHANGES="false" \
  -e CREATE_NAMESPACE_IF_MISSING="false" \
  -e DRAIN_ENABLED="true" \
  -e DRAIN_TIMEOUT="120" \
  -e EXCLUDE_LABEL_KEY="lke-vlan-exclude" \
  -e BOOT_WAIT_TIMEOUT="600" \
  -e LINODE_WAIT_TIMEOUT="300" \
  -e NOT_READY_WAIT_TIMEOUT="180" \
  -e ATTACH_RETRY_SECONDS="300" \
  -e KUBECONFIG="/kube/config" \
  -v "$HOME/.kube/config:/kube/config:ro" \
  pylinode-vlan-attacher:dev
```

To test standby with Docker, run a second container with another `MY_POD_NAME` (for example `docker-dev-2`).

Run directly from GHCR (no local build):

```bash
docker run --rm -it \
  -e LINODE_TOKEN="<token>" \
  -e VLAN_NAME="my-private-vlan" \
  -e VLAN_CIDR="172.16.1.0/24" \
  -e EXCLUDED_IPS="172.16.1.1 172.16.1.2" \
  -e MY_NAMESPACE="lke-vlan-controller" \
  -e MY_POD_NAME="docker-ghcr-1" \
  -e LEASE_NAME="pylinode-vlan-attacher-leader" \
  -e LEASE_DURATION_SECONDS="30" \
  -e RENEW_INTERVAL_SECONDS="10" \
  -e POLL_INTERVAL_SECONDS="60" \
  -e NODE_SELECTOR="vlan=enabled" \
  -e APPLY_CHANGES="false" \
  -e CREATE_NAMESPACE_IF_MISSING="false" \
  -e DRAIN_ENABLED="true" \
  -e DRAIN_TIMEOUT="120" \
  -e EXCLUDE_LABEL_KEY="lke-vlan-exclude" \
  -e BOOT_WAIT_TIMEOUT="600" \
  -e LINODE_WAIT_TIMEOUT="300" \
  -e NOT_READY_WAIT_TIMEOUT="180" \
  -e ATTACH_RETRY_SECONDS="300" \
  -e KUBECONFIG="/kube/config" \
  -v "$HOME/.kube/config:/kube/config:ro" \
  ghcr.io/ram-pi/pylinode-vlan-attacher:latest
```

## Rolling attach test

1. Start in observe mode and verify pending nodes:

```bash
export APPLY_CHANGES="false"
uv run pylinode-vlan-attacher
```

2. Stop the process, then enable mutation mode:

```bash
export APPLY_CHANGES="true"
uv run pylinode-vlan-attacher
```

3. Watch the logs. The controller processes one node at a time:
- cordon node
- shutdown Linode
- attach the VLAN using the node's interface model (`config-update` on <=1.34,
  `POST /v4beta/linode/instances/{id}/interfaces` on >=1.35)
- boot Linode
- wait for Kubernetes node `Ready=True`
- label node and uncordon

4. Verify outcomes:

```bash
kubectl get nodes --show-labels | grep vlan-ip
```

5. Optional cleanup of reboot-generated failed pods (recommended during iterative tests):

```bash
# Capture state first (debug snapshot)
kubectl get pods -A --field-selector=status.phase=Failed -o wide
kubectl get events -A --sort-by=.lastTimestamp

# Remove reboot leftovers
kubectl delete pod -A --field-selector=status.phase=Failed
```

Failed/Error pod objects are commonly created during node reboot cycles. They often disappear later via normal controller/GC behavior, but not always quickly, so manual cleanup keeps test signal clear.

## Notes

- IP allocation is first-free host order within `VLAN_CIDR`.
- The allocator excludes IPs already used on the target VLAN and all IPs from `EXCLUDED_IPS`.
- `NODE_SELECTOR` is optional and filters target nodes by labels (`key=value,key2=value2`).
- `EXCLUDE_LABEL_KEY` skips any node carrying that label with a non-empty value (empty string disables). Default empty for local dev.
- `DRAIN_ENABLED=true` (default) evicts non-DaemonSet pods before shutdown; `DRAIN_TIMEOUT` bounds the wait.
- Controller status label uses `lke-vlan-controller-status=pending_boot` during in-flight work (legacy `pending_reboot` is still recognized for recovery).
- On each iteration the leader cleans up orphaned cordons (Ready nodes left cordoned by a crashed predecessor) and deletes `Failed` pods on cycled nodes.
- Linode inventory is resolved via per-node server-side label filter (`Instance.label == name`); falls back to a full account scan only if the per-node lookup misses.
- `APPLY_CHANGES=false` is the default and runs observe-only mode (safe for local testing).
- Set `APPLY_CHANGES=true` only when mutation steps are implemented and validated.
- Current implementation supports rolling VLAN attachment with leader election.
- It already uses `client.networking.vlans()` when available, with API fallback for compatibility.
