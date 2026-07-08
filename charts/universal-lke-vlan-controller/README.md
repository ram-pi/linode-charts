# universal-lke-vlan-controller

Python-based VLAN controller for both standard and Enterprise LKE clusters.

- Uses the `pylinode-vlan-attacher` controller image.
- Keeps Kubernetes Lease-based leader election (active + standby).
- Runs rolling VLAN attachment one node at a time and waits for `Ready=True`.
- Supports graceful node drain before shutdown (`boot.drain.enabled`).
- Cleans up stale `Failed` pods and orphaned cordons left by crashed leaders.
- Excludes nodes carrying the `lke-vlan-exclude` label (configurable).
- Preserves the Linode Network Helper and ensures VPC IPv6 remains routable
  (`ipv6.is_public = true`) on LKE Enterprise nodes.

> The chart **does not create** the VLAN itself. Create the VLAN in the Linode
> Cloud Manager (or via `linode-cli networking vlans create`) and provide its
> label + CIDR via `values.yaml`.

---

## Requirements

### 1. Linode API token

Create a Personal Access Token in the [Linode Cloud Manager](https://cloud.linode.com/profile/tokens) with the following scope:

| Scope | Access |
|---|---|
| **Linodes** | Read/Write |

The token needs enough privileges to list configs, update configs, shut down, and boot Linodes.

### 2. Existing VLAN + CIDR

The VLAN already exists in the target region. You will supply:

1. The VLAN label (e.g. `my-private-vlan`).
2. The CIDR block whose addresses should be assigned to cluster nodes (e.g. `192.168.128.0/17`).

### 3. Kubernetes cluster

- Kubernetes **1.31+**
- Helm **3.x**
- Nodes must have a label that matches the Linode instance label (LKE already provides this)
- The controller pod needs outbound access to Linode's API (https://api.linode.com)

---

## Installation

### From source

```bash
helm upgrade --install universal-lke-vlan-controller charts/universal-lke-vlan-controller \
  --namespace lke-vlan-controller \
  --create-namespace \
  --set vlan.name=my-private-vlan \
  --set vlan.cidr=172.20.200.0/24 \
  --set linodeToken=<YOUR_LINODE_TOKEN>
```

### Using an existing Secret

```bash
kubectl create secret generic linode-token \
  --namespace lke-vlan-controller \
  --from-literal=token=<YOUR_LINODE_TOKEN> \
  --dry-run=client -o yaml | kubectl apply -f -

helm upgrade --install universal-lke-vlan-controller charts/universal-lke-vlan-controller \
  --namespace lke-vlan-controller \
  --create-namespace \
  --set vlan.name=my-private-vlan \
  --set vlan.cidr=172.20.200.0/24 \
  --set existingSecret=linode-token \
  --set namespace.create=false
```

---

## Configuration

| Parameter | Description | Default |
|---|---|---|
| `vlan.name` | **Required.** VLAN label to attach | `""` |
| `vlan.cidr` | **Required.** CIDR to allocate IPs from | `""` |
| `vlan.excludedIPs` | IPs within the CIDR that the controller must never assign | `[]` |
| `linodeToken` | Inline Linode API token; mutually exclusive with `existingSecret` | `""` |
| `existingSecret` | Name of a pre-existing Secret that holds the token | `""` |
| `secretKey` | Key within the Secret that stores the token | `token` |
| `deployment.replicas` | Number of controller replicas; only the leader is active | `2` |
| `deployment.image` | Controller image repository/tag/pull policy | `ghcr.io/ram-pi/pylinode-vlan-attacher:0.2.0`, `IfNotPresent` |
| `deployment.resources` | Resource requests/limits for the controller pod | `cpu: 50m / 200m`, `memory: 64Mi / 256Mi` |
| `deployment.nodeSelector` | Node selector for the controller pod | `{}` |
| `deployment.tolerations` | Tolerations for the controller pod | `[]` |
| `boot.waitTimeoutSeconds` | Seconds to wait for the node to return to Ready after boot | `600` |
| `boot.drain.enabled` | Evict non-DaemonSet pods before shutdown | `true` |
| `boot.drain.timeoutSeconds` | Seconds to wait for drain completion before proceeding | `120` |
| `exclusion.labelKey` | Label key that marks a node as excluded from VLAN assignment; any non-empty value skips the node; set to `""` to disable | `lke-vlan-exclude` |
| `controller.applyChanges` | If true, allow mutating node/Linode state. Set false for observe-only mode | `true` |
| `controller.createNamespaceIfMissing` | If true, controller creates MY_NAMESPACE when missing | `false` |
| `controller.pollIntervalSeconds` | Reconcile interval in seconds | `60` |
| `controller.nodeSelector` | Optional node label selector for target nodes only (map rendered to `key=value,key2=value2`) | `{}` |
| `serviceAccount.create` | Create a ServiceAccount for the controller | `true` |
| `leaderElection.leaseDurationSeconds` | Seconds a Lease is valid without renewal; standby takes over after expiry | `30` |
| `leaderElection.renewIntervalSeconds` | How often the leader renews the Lease | `10` |
| `commonLabels` | Labels added to all resources | `{}` |
| `commonAnnotations` | Annotations added to all resources | `{}` |

When `deployment.replicas > 1`, the chart also renders a PodDisruptionBudget with `minAvailable: 1`. Single-replica installs intentionally omit the PDB so voluntary disruptions remain possible during maintenance.

---

## Excluding nodes

To prevent the controller from attaching a VLAN interface to specific nodes, label them with `lke-vlan-exclude`:

```bash
# Exclude a single node (useful for testing)
kubectl label node <node-name> lke-vlan-exclude=true

# Remove the exclusion (node will be processed on the next iteration)
kubectl label node <node-name> lke-vlan-exclude-
```

The label value is not significant — any non-empty value causes the node to be skipped. To disable the feature entirely for all nodes, set `exclusion.labelKey: ""` in `values.yaml`.

---

## How it works

1. **Leader election** — on startup each replica races to acquire a Kubernetes Lease. Only one pod becomes leader; the others loop in standby and take over within `leaseDurationSeconds` if the leader crashes.
2. **Node inventory** — the leader lists all nodes via the Kubernetes API and resolves each to its backing Linode via a server-side label filter (one API call per node returning a single result, avoiding full-account inventory scans).
3. **Classification** — each node is classified as:
   - `needs_config` — VLAN interface absent from the Linode config
   - `needs_reboot` — VLAN in config, `vlan-ip` label absent from the K8s node
   - `done` — VLAN in config AND `vlan-ip` label present
4. **Region-wide IP tracking** — calls the Linode VLAN API, gathers every `ipam_address` already assigned to that VLAN, and avoids collisions with VMs outside the cluster.
5. **Serialised attachment** — for each pending node the leader:
   - picks the first free IP from the configured CIDR
   - read-modify-writes the Linode config, preserving all existing interfaces and the Network Helper
   - ensures VPC interface IPv6 remains routable (`ipv6.is_public = true`) on LKE Enterprise
   - (if enabled) drains non-DaemonSet pods, shuts down the Linode, updates the config, and boots it
   - waits for `Ready=true` before the next node
   - sets the `vlan-ip` label only after the node is back to Ready — this is the stateless completion marker
6. **Deadlock prevention** — the controller's own node is always processed last. By the time the pod migrates, all other nodes are Ready and uncordoned.
7. **Crash recovery** — on each iteration the leader cleans up orphaned cordons (Ready nodes left cordoned by a crashed predecessor) and resumes in-progress nodes (those marked `pending_boot` or `pending_reboot`).
8. **Stale-pod cleanup** — after a node returns to Ready, the controller deletes `Failed` pods left on the node so they don't clutter `kubectl` output.

The chart renders a PodDisruptionBudget only when `deployment.replicas > 1`. This preserves disruption protection for HA installs while avoiding `minAvailable: 1` blocking behavior when operators intentionally run a single controller replica.

---

## Observability

The controller sets a `lke-vlan-controller-status` label on each node:

| Value | Meaning |
|---|---|
| `pending_boot` | VLAN attach in progress (shutdown → update → boot) |
| `pending_reboot` | Legacy marker recognized for recovery from older chart versions |
| `cordon_cleaned` | Orphaned cordon removed by a new leader |
| `completed` | Node booted, VLAN active, `vlan-ip` label set |

```bash
kubectl get nodes -L lke-vlan-controller-status,vlan-ip
```

---

## Troubleshooting

**Controller pod crash loops**

```bash
kubectl logs -l app.kubernetes.io/name=universal-lke-vlan-controller -n lke-vlan-controller
```

Common causes:

- Missing `vlan.name` or `vlan.cidr` (the chart fails to render explicitly)
- Linode token lacks Linodes scope or is invalid
- Linode config update fails because the config has unexpected fields — inspect the logs for the `linode_api4` error output

**Check leader election status**

```bash
kubectl get lease -n lke-vlan-controller
```

The `HOLDER` column shows which pod is currently the leader.

**Verify VLAN assignment via `linode-cli`**

```bash
linode-cli linodes configs-list <LINODE_ID>
```

Confirm the output includes an interface with `purpose: vlan`, `label: <VLAN_NAME>`, and the assigned `ipam_address`. Also confirm `helpers.network` is `true` (Network Helper must remain enabled) and that the VPC interface IPv6 block lists `slaac` and `ipv6.is_public=true` when the node requires routable IPv6.