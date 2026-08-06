"""Controller loop with leader/standby behavior."""

from __future__ import annotations

from ipaddress import ip_address, ip_network
import logging
import os
import threading
import time
from typing import Any

from kubernetes import client, config
from kubernetes.client.exceptions import ApiException

from .config import Config
from .lease import LeaseManager
from .linode_api import LinodeAPI


LOGGER = logging.getLogger(__name__)
STATUS_LABEL = "lke-vlan-controller-status"
STATUS_PENDING_BOOT = "pending_boot"
STATUS_PENDING_REBOOT = "pending_reboot"
STATUS_COMPLETED = "completed"


class VLANAttacherController:
    """Leader-elected controller for VLAN attachment workflows."""

    def __init__(self, cfg: Config, stop_event: threading.Event | None = None) -> None:
        self.cfg = cfg
        self.stop_event = stop_event or threading.Event()
        self._load_kube_config()
        self.core = client.CoreV1Api()
        self.coord = client.CoordinationV1Api()
        self._ensure_namespace_exists()
        self.linode = LinodeAPI(cfg.linode_token)
        self.lease = LeaseManager(
            api=self.coord,
            namespace=cfg.namespace,
            lease_name=cfg.lease_name,
            holder_identity=cfg.pod_name,
            lease_duration_seconds=cfg.lease_duration_seconds,
        )

    @staticmethod
    def _load_kube_config() -> None:
        try:
            config.load_incluster_config()
            return
        except config.ConfigException:
            pass
        config.load_kube_config()

    def _touch_health(self) -> None:
        """Write the health file used by liveness/readiness probes."""
        try:
            with open(self.cfg.health_file, "w") as fh:
                fh.write("ok\n")
        except OSError:
            LOGGER.warning("could not write health file %s", self.cfg.health_file)

    def run(self) -> None:
        _ = ip_network(self.cfg.vlan_cidr, strict=False)
        LOGGER.info("starting controller pod=%s lease=%s", self.cfg.pod_name, self.cfg.lease_name)
        if not self.cfg.apply_changes:
            LOGGER.warning("APPLY_CHANGES=false: running in observe-only mode (no Linode or node mutations)")
        last_mode = ""
        while not self.stop_event.is_set():
            self._touch_health()
            try:
                have_lease = self.lease.try_acquire_or_renew()
            except Exception:  # noqa: BLE001
                LOGGER.exception("lease check failed")
                self._sleep_with_stop(self.cfg.renew_interval_seconds)
                continue

            if have_lease:
                if last_mode != "leader":
                    LOGGER.info("leader mode: lease acquired by %s", self.cfg.pod_name)
                    last_mode = "leader"
                self._leader_loop()
                continue

            if last_mode != "standby":
                holder = "unknown"
                try:
                    holder = self.lease.current_holder() or "<none>"
                except Exception:  # noqa: BLE001
                    LOGGER.exception("failed to read current lease holder")
                LOGGER.info(
                    "standby mode: lease currently held by %s. "
                    "This instance will take over only after lease expiry.",
                    holder,
                )
                last_mode = "standby"
            self._sleep_with_stop(self.cfg.renew_interval_seconds)

        LOGGER.info("shutdown requested, exiting controller")

    def _ensure_namespace_exists(self) -> None:
        try:
            self.core.read_namespace(self.cfg.namespace)
        except ApiException as exc:
            if exc.status == 403:
                if self.cfg.create_namespace_if_missing:
                    raise RuntimeError(
                        "CREATE_NAMESPACE_IF_MISSING=true but ServiceAccount lacks permissions "
                        f"to get/create namespace '{self.cfg.namespace}'."
                    ) from exc
                LOGGER.info(
                    "namespace read forbidden for %s; continuing because runtime namespace creation is disabled",
                    self.cfg.namespace,
                )
                return
            if exc.status == 404:
                if self.cfg.create_namespace_if_missing:
                    LOGGER.info("namespace %s not found, creating it", self.cfg.namespace)
                    body = client.V1Namespace(metadata=client.V1ObjectMeta(name=self.cfg.namespace))
                    self.core.create_namespace(body)
                    return
                raise RuntimeError(
                    f"Namespace '{self.cfg.namespace}' not found. "
                    f"Create it first: kubectl create namespace {self.cfg.namespace} "
                    f"or set CREATE_NAMESPACE_IF_MISSING=true"
                ) from exc
            raise

    def _leader_loop(self) -> None:
        while not self.stop_event.is_set():
            self._touch_health()
            if not self.lease.try_acquire_or_renew():
                LOGGER.info("lease lost, moving to standby mode")
                return
            try:
                self.reconcile_once()
            except Exception:  # noqa: BLE001
                LOGGER.exception("reconcile iteration failed")
            self._sleep_with_stop(self.cfg.poll_interval_seconds)

    def reconcile_once(self) -> None:
        nodes = self._k8s_nodes()
        linodes = self._resolve_linodes(nodes)
        vlan_nodes = self._vlan_linode_ids()
        used_ips = self._used_vlan_ips(vlan_nodes)
        used_ips.update(self.cfg.excluded_ips)
        cidr = ip_network(self.cfg.vlan_cidr, strict=False)
        prefix = cidr.prefixlen

        if self.cfg.excluded_ips:
            LOGGER.info("excluded IPs configured count=%s", len(self.cfg.excluded_ips))
            for excluded in self.cfg.excluded_ips:
                if ip_address(excluded) not in cidr:
                    LOGGER.warning("excluded IP %s is outside VLAN_CIDR %s", excluded, self.cfg.vlan_cidr)

        self._cleanup_orphaned_cordons()

        pending: list[dict[str, Any]] = []
        for node_name in nodes:
            candidate = self._build_candidate(node_name, linodes)
            if candidate is None:
                continue
            if not self._has_vlan(candidate["config"], self.cfg.vlan_name):
                pending.append(candidate)

        LOGGER.info(
            "reconcile complete: nodes=%s vlan_known_linode_ids=%s pending_vlan_attach=%s apply_changes=%s",
            len(nodes),
            len(vlan_nodes),
            len(pending),
            self.cfg.apply_changes,
        )

        if not pending:
            LOGGER.info("no pending nodes require VLAN attachment")
            return

        if not self.cfg.apply_changes and pending:
            sample = ", ".join(f"{p['node']}:{p['linode_id']}" for p in pending[:3])
            LOGGER.info("observe-only pending sample: %s", sample)
            return

        if self._recover_in_progress_node(nodes, linodes, cidr, used_ips, prefix):
            return

        for candidate in pending:
            if not self.lease.try_acquire_or_renew():
                LOGGER.info("lease lost before applying changes")
                return
            node_name = str(candidate["node"])
            linode_id = int(candidate["linode_id"])
            config_id = int(candidate["config_id"])
            config_data = dict(candidate["config"])

            if self._handoff_if_target_is_self(node_name):
                return

            if not self._cluster_all_ready(excluding=node_name):
                LOGGER.warning("cluster not healthy enough to cycle node=%s, deferring", node_name)
                self._log_cluster_readiness(excluding=node_name)
                return

            next_ip = self._next_available_ip(cidr, used_ips)
            if next_ip is None:
                raise RuntimeError(f"No available IP left in {self.cfg.vlan_cidr}")
            used_ips.add(next_ip)
            ipam = f"{next_ip}/{prefix}"

            LOGGER.info("attaching vlan to node=%s linode=%s ipam=%s", node_name, linode_id, ipam)
            self._label_node(node_name, STATUS_LABEL, STATUS_PENDING_BOOT)
            self._cordon(node_name, True)

            if self.cfg.drain_enabled:
                self._drain_node(node_name, self.cfg.drain_timeout_seconds)

            payload = self._build_updated_config(config_data, ipam)
            LOGGER.info("node=%s using unified flow (shutdown -> update -> boot)", node_name)
            self.linode.shutdown(linode_id)
            self._wait_linode_status(linode_id, "offline", timeout_seconds=self.cfg.linode_wait_timeout_seconds)
            self.linode.config_update(linode_id, config_id, payload)
            self.linode.boot(linode_id)

            self._wait_node_not_ready(node_name, timeout_seconds=self.cfg.not_ready_wait_timeout_seconds)
            self._wait_node_ready(node_name, timeout_seconds=self.cfg.boot_wait_timeout_seconds)
            self._cleanup_stale_pods(node_name)

            self._label_node(node_name, "vlan-ip", ipam.replace("/", "_"))
            self._label_node(node_name, STATUS_LABEL, STATUS_COMPLETED)
            self._cordon(node_name, False)
            LOGGER.info("node=%s completed vlan attach", node_name)

    def _resolve_linodes(self, node_names: list[str]) -> dict[str, dict[str, Any]]:
        """Resolve Kubernetes node names to Linode records via per-node label filter.

        Uses server-side filtering (one API call per node returning a single
        result) instead of fetching the entire account inventory every cycle.
        Falls back to the full account scan only if the per-node lookup fails.
        """
        result: dict[str, dict[str, Any]] = {}
        for name in node_names:
            try:
                match = self.linode.find_lke_node_by_label(name)
            except Exception:  # noqa: BLE001
                LOGGER.exception("per-node Linode lookup failed for node=%s, will fall back", name)
                match = None
            if match is not None:
                result[name] = match
        if len(result) < len(node_names):
            missing = set(node_names) - set(result.keys())
            LOGGER.info("falling back to full account scan for missing nodes=%s", missing)
            all_nodes = self.linode.list_lke_nodes()
            for ln in all_nodes:
                if ln["label"] in missing:
                    result[ln["label"]] = ln
        return result

    def _drain_node(self, node_name: str, timeout_seconds: int) -> None:
        """Evict non-DaemonSet, non-mirror pods from a node before shutdown."""
        LOGGER.info("draining node=%s (timeout=%ss)", node_name, timeout_seconds)
        try:
            pods = self.core.list_namespaced_pod(
                "",
                field_selector=f"spec.nodeName={node_name},status.phase!=Succeeded,status.phase!=Failed",
            )
        except ApiException:
            LOGGER.exception("failed to list pods for drain on node=%s", node_name)
            return

        evicted = 0
        for pod in pods.items:
            if not pod.metadata or not pod.metadata.name:
                continue
            owner_refs = pod.metadata.owner_references or []
            if any(ref.kind == "DaemonSet" for ref in owner_refs):
                continue
            annotations = pod.metadata.annotations or {}
            if "kubernetes.io/config.mirror" in annotations:
                continue
            ns = pod.metadata.namespace or ""
            name = pod.metadata.name
            LOGGER.info("evicting pod=%s/%s on node=%s", ns, name, node_name)
            try:
                body = client.V1Eviction(
                    metadata=client.V1ObjectMeta(name=name, namespace=ns),
                )
                self.core.create_namespaced_pod_eviction(name, ns, body)
                evicted += 1
            except ApiException as exc:
                if exc.status == 404:
                    continue
                LOGGER.warning("eviction failed for pod=%s/%s: %s", ns, name, exc)

        if evicted == 0:
            LOGGER.info("no evictable pods on node=%s", node_name)
            return

        LOGGER.info("evicted %s pod(s) on node=%s, waiting for termination", evicted, node_name)
        elapsed = 0
        interval = 5
        while elapsed < timeout_seconds:
            if self.stop_event.is_set():
                return
            if not self.lease.try_acquire_or_renew():
                LOGGER.warning("lost lease during drain on node=%s", node_name)
                return
            time.sleep(interval)
            elapsed += interval
            try:
                remaining = self.core.list_namespaced_pod(
                    "",
                    field_selector=f"spec.nodeName={node_name},status.phase=Running",
                )
            except ApiException:
                continue
            still_running = [
                p for p in remaining.items
                if p.metadata
                and not any(
                    (ref.kind == "DaemonSet" for ref in (p.metadata.owner_references or []))
                )
            ]
            if not still_running:
                LOGGER.info("drain complete for node=%s (%ss)", node_name, elapsed)
                return
            LOGGER.info(
                "%s non-DaemonSet pod(s) still running on node=%s (%ss elapsed)",
                len(still_running),
                node_name,
                elapsed,
            )
        LOGGER.warning("drain timeout reached for node=%s, proceeding", node_name)

    def _cleanup_stale_pods(self, node_name: str) -> None:
        """Delete Failed pods left on a node after a boot cycle."""
        try:
            pods = self.core.list_namespaced_pod(
                "",
                field_selector=f"spec.nodeName={node_name},status.phase=Failed",
            )
        except ApiException:
            return
        deleted = 0
        for pod in pods.items:
            if not pod.metadata or not pod.metadata.name:
                continue
            ns = pod.metadata.namespace or ""
            name = pod.metadata.name
            try:
                self.core.delete_namespaced_pod(name, ns)
                deleted += 1
            except ApiException as exc:
                if exc.status == 404:
                    continue
                LOGGER.warning("failed to delete stale pod=%s/%s: %s", ns, name, exc)
        if deleted:
            LOGGER.info("cleaned up %s stale pod(s) on node=%s", deleted, node_name)

    def _cleanup_orphaned_cordons(self) -> None:
        """Uncordon Ready nodes left cordoned by a crashed previous leader.

        Only uncordons nodes that are Ready so an in-progress shutdown/boot
        sequence is not disturbed.
        """
        try:
            data = self.core.list_node()
        except ApiException:
            return
        for node in data.items:
            if not node.metadata or not node.metadata.name:
                continue
            if not getattr(node.spec, "unschedulable", False):
                continue
            conditions = node.status.conditions or []
            ready = next((c for c in conditions if c.type == "Ready"), None)
            if ready is None or ready.status != "True":
                continue
            node_name = node.metadata.name
            LOGGER.info("cleaning up orphaned cordon on node=%s", node_name)
            self._cordon(node_name, False)
            self._label_node(node_name, STATUS_LABEL, "cordon_cleaned")

    def _recover_in_progress_node(
        self,
        nodes: list[str],
        linodes: dict[str, dict[str, Any]],
        cidr: Any,
        used_ips: set[str],
        prefix: int,
    ) -> bool:
        for node_name in nodes:
            status = self._node_label_value(node_name, STATUS_LABEL)
            if status not in {STATUS_PENDING_BOOT, STATUS_PENDING_REBOOT}:
                continue

            LOGGER.info("recovery mode: node=%s status=%s", node_name, status)
            candidate = self._build_candidate(node_name, linodes)
            if candidate is None:
                return True

            config_data = dict(candidate["config"])
            linode_id = int(candidate["linode_id"])
            config_id = int(candidate["config_id"])

            if self._has_vlan(config_data, self.cfg.vlan_name):
                LOGGER.info("recovery mode: vlan already present for node=%s, waiting for Ready", node_name)
                self._wait_node_ready(node_name, timeout_seconds=self.cfg.boot_wait_timeout_seconds)
                ipam = self._extract_vlan_ipam(config_data)
                if ipam:
                    self._label_node(node_name, "vlan-ip", ipam.replace("/", "_"))
                self._label_node(node_name, STATUS_LABEL, STATUS_COMPLETED)
                self._cordon(node_name, False)
                return True

            next_ip = self._next_available_ip(cidr, used_ips)
            if next_ip is None:
                raise RuntimeError(f"No available IP left in {self.cfg.vlan_cidr} during recovery")
            used_ips.add(next_ip)
            ipam = f"{next_ip}/{prefix}"

            linode_status = self.linode.status(linode_id)
            if linode_status in {"booting", "running"} and not self._is_node_ready(node_name):
                LOGGER.info(
                    "recovery mode: node=%s linode=%s status=%s, waiting for node readiness before forcing shutdown",
                    node_name,
                    linode_id,
                    linode_status,
                )
                self._wait_node_ready(node_name, timeout_seconds=self.cfg.linode_wait_timeout_seconds)
                return True

            LOGGER.info("recovery mode: resuming attach for node=%s ipam=%s", node_name, ipam)
            self._cordon(node_name, True)
            if self.cfg.drain_enabled:
                self._drain_node(node_name, self.cfg.drain_timeout_seconds)
            payload = self._build_updated_config(config_data, ipam)
            if linode_status == "shutting_down":
                self._wait_linode_status(linode_id, "offline", timeout_seconds=self.cfg.linode_wait_timeout_seconds)
            elif linode_status != "offline":
                self.linode.shutdown(linode_id)
                self._wait_linode_status(linode_id, "offline", timeout_seconds=self.cfg.linode_wait_timeout_seconds)
            self.linode.config_update(linode_id, config_id, payload)
            self.linode.boot(linode_id)
            self._wait_node_not_ready(node_name, timeout_seconds=self.cfg.not_ready_wait_timeout_seconds)
            self._wait_node_ready(node_name, timeout_seconds=self.cfg.boot_wait_timeout_seconds)
            self._cleanup_stale_pods(node_name)
            self._label_node(node_name, "vlan-ip", ipam.replace("/", "_"))
            self._label_node(node_name, STATUS_LABEL, STATUS_COMPLETED)
            self._cordon(node_name, False)
            return True
        return False

    def _handoff_if_target_is_self(self, target_node_name: str) -> bool:
        if not self.cfg.node_name or target_node_name != self.cfg.node_name:
            return False

        if not self._has_alternate_ready_node(excluding=target_node_name):
            LOGGER.warning(
                "target node is where controller is running (%s) and no alternate Ready node exists; continuing in-place",
                target_node_name,
            )
            return False

        LOGGER.info(
            "target node %s hosts current controller pod; cordoning and handing over leadership before reboot",
            target_node_name,
        )
        self._label_node(target_node_name, STATUS_LABEL, STATUS_PENDING_BOOT)
        self._cordon(target_node_name, True)
        if self.cfg.drain_enabled:
            self._drain_node(target_node_name, self.cfg.drain_timeout_seconds)
        self._delete_self_pod()
        return True

    def _build_candidate(self, node_name: str, linodes: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
        match = linodes.get(node_name)
        if not match:
            LOGGER.warning("no Linode found for node=%s", node_name)
            return None
        configs = self.linode.configs_list(int(match["id"]))
        if not configs:
            LOGGER.warning("no config found for node=%s linode=%s", node_name, match["id"])
            return None
        config0 = configs[0]
        return {"node": node_name, "linode_id": int(match["id"]), "config_id": int(config0["id"]), "config": config0}

    def _node_label_value(self, node_name: str, key: str) -> str:
        node = self.core.read_node(node_name)
        if not node.metadata or not node.metadata.labels:
            return ""
        return str(node.metadata.labels.get(key, ""))

    def _extract_vlan_ipam(self, config_data: dict[str, Any]) -> str:
        for iface in config_data.get("interfaces", []):
            if iface.get("purpose") == "vlan" and iface.get("label") == self.cfg.vlan_name:
                return str(iface.get("ipam_address", ""))
        return ""

    def _delete_self_pod(self) -> None:
        if not self.cfg.pod_name:
            raise RuntimeError("MY_POD_NAME must be set to delete current pod for handoff")
        LOGGER.info("deleting current pod %s/%s for leader handoff", self.cfg.namespace, self.cfg.pod_name)
        self.core.delete_namespaced_pod(self.cfg.pod_name, self.cfg.namespace)
        self.stop_event.set()

    def _has_alternate_ready_node(self, excluding: str) -> bool:
        data = self.core.list_node()
        for node in data.items:
            if not node.metadata or not node.metadata.name:
                continue
            if node.metadata.name == excluding:
                continue
            if getattr(node.spec, "unschedulable", False):
                continue
            conditions = node.status.conditions or []
            ready = next((c for c in conditions if c.type == "Ready"), None)
            if ready is not None and ready.status == "True":
                return True
        return False

    def _k8s_nodes(self) -> list[str]:
        data = self.core.list_node()
        selected: list[str] = []
        for item in data.items:
            if not item.metadata or not item.metadata.name:
                continue
            labels = item.metadata.labels or {}
            if self.cfg.exclude_label_key:
                if labels.get(self.cfg.exclude_label_key):
                    LOGGER.info(
                        "node=%s excluded (%s=%s) -- skipping",
                        item.metadata.name,
                        self.cfg.exclude_label_key,
                        labels[self.cfg.exclude_label_key],
                    )
                    continue
            if self.cfg.node_selector and not self._labels_match_selector(labels):
                continue
            selected.append(item.metadata.name)
        if self.cfg.node_selector:
            LOGGER.info("node selector=%s matched nodes=%s", self.cfg.node_selector, len(selected))
        return selected

    def _labels_match_selector(self, labels: dict[str, str]) -> bool:
        for key, expected in self.cfg.node_selector.items():
            if labels.get(key) != expected:
                return False
        return True

    def _vlan_linode_ids(self) -> set[int]:
        ids: set[int] = set()
        vlans = self.linode.list_vlans()
        LOGGER.info("discovered vlan objects=%s", len(vlans))
        for vlan in vlans:
            if vlan.get("label") != self.cfg.vlan_name:
                continue
            for linode_id in vlan.get("linodes", []):
                ids.add(int(linode_id))
        return ids

    def _used_vlan_ips(self, vlan_linode_ids: set[int]) -> set[str]:
        used: set[str] = set()
        for linode_id in vlan_linode_ids:
            for conf in self.linode.configs_list(linode_id):
                for iface in conf.get("interfaces", []):
                    if iface.get("purpose") != "vlan":
                        continue
                    if iface.get("label") != self.cfg.vlan_name:
                        continue
                    ipam = str(iface.get("ipam_address", ""))
                    if not ipam:
                        continue
                    used.add(ipam.split("/")[0])
        return used

    @staticmethod
    def _next_available_ip(cidr: Any, used_ips: set[str]) -> str | None:
        for host in cidr.hosts():
            candidate = str(host)
            if candidate in used_ips:
                continue
            return candidate
        return None

    def _label_node(self, node_name: str, key: str, value: str) -> None:
        body = {"metadata": {"labels": {key: value}}}
        self.core.patch_node(node_name, body)

    def _cordon(self, node_name: str, unschedulable: bool) -> None:
        body = {"spec": {"unschedulable": unschedulable}}
        self.core.patch_node(node_name, body)

    def _is_node_ready(self, node_name: str) -> bool:
        node = self.core.read_node(node_name)
        conditions = node.status.conditions or []
        for condition in conditions:
            if condition.type == "Ready":
                return condition.status == "True"
        return False

    def _wait_node_ready(self, node_name: str, timeout_seconds: int) -> None:
        elapsed = 0
        interval = 15
        while elapsed < timeout_seconds:
            if self.stop_event.is_set():
                raise RuntimeError("Shutdown requested while waiting for node readiness")
            if not self.lease.try_acquire_or_renew():
                raise RuntimeError("Lost leader lease while waiting for node readiness")
            self._touch_health()
            if self._is_node_ready(node_name):
                LOGGER.info("node=%s is Ready", node_name)
                return
            time.sleep(interval)
            elapsed += interval
        raise TimeoutError(f"Node {node_name} did not become Ready within {timeout_seconds}s")

    def _wait_node_not_ready(self, node_name: str, timeout_seconds: int) -> None:
        elapsed = 0
        interval = 10
        while elapsed < timeout_seconds:
            if self.stop_event.is_set():
                raise RuntimeError("Shutdown requested while waiting for node NotReady")
            if not self.lease.try_acquire_or_renew():
                raise RuntimeError("Lost leader lease while waiting for node NotReady")
            self._touch_health()
            if not self._is_node_ready(node_name):
                LOGGER.info("node=%s is NotReady", node_name)
                return
            time.sleep(interval)
            elapsed += interval
        LOGGER.warning("node=%s did not transition to NotReady within %ss", node_name, timeout_seconds)

    def _wait_linode_status(self, linode_id: int, desired_status: str, timeout_seconds: int) -> None:
        elapsed = 0
        interval = 10
        while elapsed < timeout_seconds:
            if self.stop_event.is_set():
                raise RuntimeError("Shutdown requested while waiting for Linode status")
            if not self.lease.try_acquire_or_renew():
                raise RuntimeError("Lost leader lease while waiting for Linode status")
            self._touch_health()
            status = self.linode.status(linode_id)
            if status == desired_status:
                return
            time.sleep(interval)
            elapsed += interval
        raise TimeoutError(f"Linode {linode_id} did not reach status {desired_status} in {timeout_seconds}s")

    def _cluster_all_ready(self, excluding: str) -> bool:
        data = self.core.list_node()
        for node in data.items:
            if not node.metadata or not node.metadata.name:
                continue
            if node.metadata.name == excluding:
                continue
            # Nodes being actively cycled are expected to be degraded — skip them.
            status = (node.metadata.labels or {}).get(STATUS_LABEL, "")
            if status in {STATUS_PENDING_BOOT, STATUS_PENDING_REBOOT}:
                continue
            if getattr(node.spec, "unschedulable", False):
                return False
            conditions = node.status.conditions or []
            ready = next((c for c in conditions if c.type == "Ready"), None)
            if ready is None or ready.status != "True":
                return False
        return True

    def _log_cluster_readiness(self, excluding: str) -> None:
        data = self.core.list_node()
        for node in data.items:
            if not node.metadata or not node.metadata.name:
                continue
            node_name = node.metadata.name
            if node_name == excluding:
                continue
            unschedulable = bool(getattr(node.spec, "unschedulable", False))
            conditions = node.status.conditions or []
            ready = next((c for c in conditions if c.type == "Ready"), None)
            ready_value = ready.status if ready is not None else "Unknown"
            LOGGER.info(
                "cluster node status: node=%s ready=%s unschedulable=%s",
                node_name,
                ready_value,
                unschedulable,
            )

    def _build_updated_config(self, current: dict[str, Any], ipam: str) -> dict[str, Any]:
        interfaces: list[dict[str, Any]] = []
        for interface in current.get("interfaces", []):
            if interface.get("purpose") == "vlan" and interface.get("label") == self.cfg.vlan_name:
                continue
            cleaned = {k: v for k, v in interface.items() if k not in {"id", "active", "vpc_id"}}
            if cleaned.get("purpose") == "vpc" and isinstance(cleaned.get("ipv6"), dict):
                cleaned["ipv6"]["is_public"] = True
            interfaces.append(cleaned)

        has_public = any(iface.get("purpose") == "public" for iface in interfaces)
        has_vpc = any(iface.get("purpose") == "vpc" for iface in interfaces)
        if not has_public and not has_vpc:
            interfaces.insert(0, {"purpose": "public"})

        interfaces.append({"purpose": "vlan", "label": self.cfg.vlan_name, "ipam_address": ipam})
        return {
            "kernel": current.get("kernel"),
            "run_level": current.get("run_level"),
            "virt_mode": current.get("virt_mode"),
            "root_device": current.get("root_device"),
            "helpers": current.get("helpers"),
            "devices": current.get("devices"),
            "memory_limit": current.get("memory_limit"),
            "comments": current.get("comments", ""),
            "interfaces": interfaces,
        }

    def _sleep_with_stop(self, seconds: int) -> None:
        self.stop_event.wait(timeout=max(1, seconds))

    @staticmethod
    def _has_vlan(config: dict[str, Any], vlan_name: str) -> bool:
        for iface in config.get("interfaces", []):
            if iface.get("purpose") == "vlan" and iface.get("label") == vlan_name:
                return True
        return False
