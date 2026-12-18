"""Unit tests for recovery, attach failure handling, and lease renewal."""

from __future__ import annotations

import time
import unittest
from ipaddress import ip_network
from types import SimpleNamespace

from pylinode_vlan_attacher.controller import (
    STATUS_ATTACH_FAILED,
    STATUS_COMPLETED,
    STATUS_LABEL,
    STATUS_PENDING_BOOT,
    RETRY_ANNOTATION,
    VLANAttacherController,
)
from pylinode_vlan_attacher.network import MODE_CONFIG, MODE_LINODE_INTERFACE

VLAN = "test-vlan"


class FakeEvent:
    def is_set(self) -> bool:
        return False

    def wait(self, timeout: float | None = None) -> bool:
        return False


class FakeLease:
    def __init__(self, results: list[bool] | None = None) -> None:
        self.results = list(results or [])
        self.calls = 0

    def try_acquire_or_renew(self) -> bool:
        self.calls += 1
        return self.results.pop(0) if self.results else True


class FakeCore:
    def __init__(self) -> None:
        self.patches: list[tuple[str, dict]] = []

    def patch_node(self, node: str, body: dict) -> None:
        self.patches.append((node, body))


class FakeLinode:
    def __init__(self, status: str = "running", fail_create: bool = False, fail_boots: int = 0) -> None:
        self._status = status
        self.fail_create = fail_create
        self.fail_boots = fail_boots
        self.boots: list[int] = []
        self.shutdowns: list[int] = []

    def status(self, linode_id: int) -> str:
        return self._status

    def shutdown(self, linode_id: int) -> None:
        self.shutdowns.append(linode_id)
        self._status = "offline"

    def boot(self, linode_id: int) -> None:
        if self.fail_boots > 0:
            self.fail_boots -= 1
            raise RuntimeError("boot failed")
        self.boots.append(linode_id)
        self._status = "booting"

    def interface_create_vlan(self, linode_id: int, vlan_label: str, ipam: str) -> None:
        if self.fail_create:
            raise RuntimeError("interface create failed")

    def config_update(self, *args) -> None:
        return None


class FakeLinodeAPI:
    def __init__(self, configs, interfaces, interfaces_error: bool = False) -> None:
        self.configs = configs
        self.interfaces = interfaces
        self.interfaces_error = interfaces_error
        self.interface_calls = 0

    def configs_list(self, linode_id: int):
        return self.configs

    def interfaces_list(self, linode_id: int):
        self.interface_calls += 1
        if self.interfaces_error:
            raise RuntimeError("v4beta unavailable")
        return self.interfaces


def make_controller(**overrides) -> VLANAttacherController:
    controller = object.__new__(VLANAttacherController)
    cfg = {
        "apply_changes": True,
        "vlan_name": VLAN,
        "vlan_cidr": "192.168.135.0/24",
        "excluded_ips": [],
        "drain_enabled": False,
        "drain_timeout_seconds": 1,
        "linode_wait_timeout_seconds": 1,
        "boot_wait_timeout_seconds": 1,
        "not_ready_wait_timeout_seconds": 1,
        "renew_interval_seconds": 10,
        "poll_interval_seconds": 60,
        "attach_retry_seconds": 300,
    }
    cfg.update(overrides)
    controller.cfg = SimpleNamespace(**cfg)
    controller.stop_event = FakeEvent()
    controller.lease = FakeLease()
    controller.core = FakeCore()
    return controller


def vlan_candidate(ipam: str = "192.168.135.5/24") -> dict:
    return {
        "node": "n1",
        "linode_id": 1,
        "mode": MODE_LINODE_INTERFACE,
        "config_id": 1,
        "config": {"interfaces": None},
        "interfaces": [{"id": 9, "vlan": {"vlan_label": VLAN, "ipam_address": ipam}}],
    }


class RecoveryTest(unittest.TestCase):
    def _recover(self, controller: VLANAttacherController, status: str):
        controller._node_label_value = lambda node, key: status
        controller._build_candidate = lambda node, linodes: vlan_candidate()
        controller._wait_node_ready = lambda node, timeout_seconds: None
        controller._annotate_node = lambda *args: None
        controller._label_node = lambda node, key, value: controller.core.patch_node(
            node, {"metadata": {"labels": {key: value}}}
        )
        controller._cordon = lambda *args: None
        return controller._recover_in_progress_node(
            ["n1"], {}, ip_network("192.168.135.0/24"), set(), 24
        )

    def test_boots_offline_linode_when_vlan_already_attached(self) -> None:
        controller = make_controller()
        controller.linode = FakeLinode(status="offline")

        self.assertTrue(self._recover(controller, STATUS_PENDING_BOOT))
        self.assertEqual(controller.linode.boots, [1], "offline Linode must be booted")
        labels = [patch["metadata"]["labels"] for _, patch in controller.core.patches]
        self.assertIn({"vlan-ip": "192.168.135.5_24"}, labels)
        self.assertIn({STATUS_LABEL: STATUS_COMPLETED}, labels)

    def test_partial_success_attach_failed_with_vlan_completes(self) -> None:
        controller = make_controller()
        controller.linode = FakeLinode(status="offline")

        self.assertTrue(self._recover(controller, STATUS_ATTACH_FAILED))
        self.assertEqual(controller.linode.boots, [1], "partial success must boot the Linode")
        labels = [patch["metadata"]["labels"] for _, patch in controller.core.patches]
        self.assertIn({STATUS_LABEL: STATUS_COMPLETED}, labels)

    def test_vlan_less_attach_failed_is_left_to_cooldown(self) -> None:
        controller = make_controller()
        controller.linode = FakeLinode(status="offline")
        controller._node_label_value = lambda node, key: STATUS_ATTACH_FAILED
        controller._build_candidate = lambda node, linodes: {
            "node": "n1", "linode_id": 1, "mode": MODE_LINODE_INTERFACE,
            "config_id": 1, "config": {"interfaces": None}, "interfaces": [],
        }

        handled = controller._recover_in_progress_node(
            ["n1"], {}, ip_network("192.168.135.0/24"), set(), 24
        )
        self.assertFalse(handled)
        self.assertEqual(controller.linode.boots, [])

    def test_does_not_mutate_in_observe_only_mode(self) -> None:
        controller = make_controller(apply_changes=False)
        controller.linode = FakeLinode(status="offline")

        self.assertFalse(self._recover(controller, STATUS_PENDING_BOOT))
        self.assertEqual(controller.linode.boots, [])


class ReconcileTest(unittest.TestCase):
    def test_runs_recovery_even_when_no_node_needs_config(self) -> None:
        controller = make_controller()
        recovery_calls: list[bool] = []

        controller._k8s_nodes = lambda: ["n1"]
        controller._resolve_linodes = lambda nodes: {"n1": {"id": 1}}
        controller._vlan_linode_ids = lambda: {1}
        controller._used_vlan_ips = lambda ids: set()
        controller._cleanup_orphaned_cordons = lambda: None
        controller._build_candidate = lambda node, linodes: vlan_candidate()
        controller._node_label_value = lambda node, key: ""
        controller._is_node_ready = lambda node: True
        controller._extract_vlan_ipam = lambda candidate: "192.168.135.5/24"
        controller._label_node = lambda *args: None
        controller._annotate_node = lambda *args: None
        controller._recover_in_progress_node = lambda *args: recovery_calls.append(True) or True

        controller.reconcile_once()

        self.assertEqual(recovery_calls, [True], "recovery must run with an empty pending list")


class BuildCandidateTest(unittest.TestCase):
    def test_legacy_node_does_not_call_beta_interfaces(self) -> None:
        controller = make_controller()
        controller.linode = FakeLinodeAPI(
            configs=[{"id": 1, "interfaces": [{"purpose": "public"}]}],
            interfaces=[],
            interfaces_error=True,
        )

        candidate = controller._build_candidate("n1", {"n1": {"id": 1}})

        self.assertIsNotNone(candidate)
        self.assertEqual(candidate["mode"], MODE_CONFIG)
        self.assertEqual(controller.linode.interface_calls, 0)

    def test_no_interfaces_in_either_model_is_skipped(self) -> None:
        controller = make_controller()
        controller.linode = FakeLinodeAPI(
            configs=[{"id": 1, "interfaces": None}],
            interfaces=[],
        )

        self.assertIsNone(controller._build_candidate("n1", {"n1": {"id": 1}}))

    def test_interface_read_error_skips_node(self) -> None:
        controller = make_controller()
        controller.linode = FakeLinodeAPI(
            configs=[{"id": 1, "interfaces": None}],
            interfaces=[],
            interfaces_error=True,
        )

        self.assertIsNone(controller._build_candidate("n1", {"n1": {"id": 1}}))


class AttachFailureTest(unittest.TestCase):
    def _run(self, controller: VLANAttacherController):
        controller._cordon = lambda *args: None
        controller._drain_node = lambda *args: None
        controller._wait_linode_status = lambda *args, **kwargs: None
        candidate = {
            "node": "n1", "linode_id": 1, "mode": MODE_LINODE_INTERFACE,
            "config_id": 1, "config": {}, "interfaces": [],
        }
        with self.assertRaises(RuntimeError):
            controller._attach_vlan(candidate, "192.168.135.5/24")

    def test_boots_when_interface_create_fails(self) -> None:
        controller = make_controller()
        controller.linode = FakeLinode(status="running", fail_create=True)

        self._run(controller)

        self.assertEqual(controller.linode.boots, [1], "failed attach must restore power")
        patch = controller.core.patches[-1][1]
        self.assertEqual(patch["metadata"]["labels"][STATUS_LABEL], STATUS_ATTACH_FAILED)
        retry_at = int(patch["metadata"]["annotations"][RETRY_ANNOTATION])
        self.assertGreater(retry_at, int(time.time()))

    def test_boot_retry_after_partial_success(self) -> None:
        controller = make_controller()
        # First boot (inside the try) fails; the recovery boot succeeds.
        controller.linode = FakeLinode(status="running", fail_boots=1)

        self._run(controller)

        self.assertEqual(controller.linode.boots, [1])
        patch = controller.core.patches[-1][1]
        self.assertEqual(patch["metadata"]["labels"][STATUS_LABEL], STATUS_ATTACH_FAILED)


class RetryBlockedTest(unittest.TestCase):
    def test_blocked_during_cooldown(self) -> None:
        controller = make_controller()
        controller._node_label_value = lambda node, key: STATUS_ATTACH_FAILED
        controller._node_annotation_value = lambda node, key: str(int(time.time()) + 100)
        self.assertTrue(controller._attach_retry_blocked("n1"))

    def test_not_blocked_after_cooldown(self) -> None:
        controller = make_controller()
        controller._node_label_value = lambda node, key: STATUS_ATTACH_FAILED
        controller._node_annotation_value = lambda node, key: str(int(time.time()) - 1)
        self.assertFalse(controller._attach_retry_blocked("n1"))

    def test_not_blocked_without_attach_failed(self) -> None:
        controller = make_controller()
        controller._node_label_value = lambda node, key: STATUS_COMPLETED
        controller._node_annotation_value = lambda node, key: ""
        self.assertFalse(controller._attach_retry_blocked("n1"))


class LeaseSleepTest(unittest.TestCase):
    def test_sleep_renewing_returns_false_when_lease_is_lost(self) -> None:
        controller = make_controller()
        controller.lease = FakeLease([True, True, False])

        self.assertFalse(controller._sleep_renewing(60))
        self.assertEqual(controller.lease.calls, 3)

    def test_sleep_renewing_keeps_renewing(self) -> None:
        controller = make_controller()
        controller.lease = FakeLease([])

        self.assertTrue(controller._sleep_renewing(60))
        self.assertEqual(controller.lease.calls, 6)


if __name__ == "__main__":
    unittest.main()
