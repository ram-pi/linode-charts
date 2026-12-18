"""Unit tests for the interface-model helpers (no cluster or API needed)."""

from __future__ import annotations

import copy
import unittest

from pylinode_vlan_attacher.network import (
    MODE_CONFIG,
    MODE_LINODE_INTERFACE,
    build_updated_config,
    collect_vlan_ipam,
    detect_interface_mode,
    extract_vlan_ipam,
    has_public_or_vpc,
    has_vlan,
)

VLAN = "test-vlan"

LEGACY_CONFIG = {
    "id": 1,
    "kernel": "linode/latest-64bit",
    "helpers": {"network": True},
    "interfaces": [
        {"purpose": "public", "ipam_address": None, "label": None, "id": 10, "active": True},
        {
            "purpose": "vpc",
            "vpc_id": 42,
            "subnet_id": 7,
            "ipv4": {"addresses": [{"address": "10.0.0.2"}]},
            "ipv6": {"is_public": False},
            "id": 11,
            "active": True,
        },
    ],
}

LINODE_INTERFACES = [
    {"id": 100, "public": None, "vpc": {"vpc_id": 42, "subnet_id": 7, "ipv6": None}, "vlan": None},
    {"id": 101, "public": {"ipv4": {"addresses": [{"address": "172.238.1.1"}]}}, "vpc": None, "vlan": None},
]

LINODE_INTERFACES_WITH_VLAN = LINODE_INTERFACES + [
    {"id": 102, "public": None, "vpc": None, "vlan": {"vlan_label": VLAN, "ipam_address": "192.168.135.10/24"}}
]


class DetectInterfaceModeTest(unittest.TestCase):
    def test_legacy_config_interfaces(self) -> None:
        self.assertEqual(detect_interface_mode(LEGACY_CONFIG, []), MODE_CONFIG)

    def test_linode_interfaces(self) -> None:
        config = {"interfaces": None}
        self.assertEqual(detect_interface_mode(config, LINODE_INTERFACES), MODE_LINODE_INTERFACE)

    def test_empty_sources_default_to_config(self) -> None:
        self.assertEqual(detect_interface_mode({"interfaces": None}, []), MODE_CONFIG)
        self.assertEqual(detect_interface_mode({}, None), MODE_CONFIG)

    def test_non_empty_config_wins_on_inconsistent_payload(self) -> None:
        self.assertEqual(detect_interface_mode(LEGACY_CONFIG, LINODE_INTERFACES), MODE_CONFIG)


class HasVlanTest(unittest.TestCase):
    def test_legacy(self) -> None:
        config = {
            "interfaces": [
                {"purpose": "public"},
                {"purpose": "vlan", "label": VLAN, "ipam_address": "192.168.135.2/24"},
            ]
        }
        self.assertTrue(has_vlan(MODE_CONFIG, config, [], VLAN))
        self.assertFalse(has_vlan(MODE_CONFIG, config, [], "other"))

    def test_linode_interfaces(self) -> None:
        self.assertTrue(has_vlan(MODE_LINODE_INTERFACE, {"interfaces": None}, LINODE_INTERFACES_WITH_VLAN, VLAN))
        self.assertFalse(has_vlan(MODE_LINODE_INTERFACE, {"interfaces": None}, LINODE_INTERFACES, VLAN))

    def test_null_config_interfaces_does_not_raise(self) -> None:
        self.assertFalse(has_vlan(MODE_CONFIG, {"interfaces": None}, [], VLAN))


class HasPublicOrVpcTest(unittest.TestCase):
    def test_legacy(self) -> None:
        self.assertTrue(has_public_or_vpc(MODE_CONFIG, LEGACY_CONFIG, []))

    def test_linode_interfaces(self) -> None:
        self.assertTrue(has_public_or_vpc(MODE_LINODE_INTERFACE, {"interfaces": None}, LINODE_INTERFACES))

    def test_missing(self) -> None:
        self.assertFalse(has_public_or_vpc(MODE_CONFIG, {"interfaces": []}, []))
        self.assertFalse(has_public_or_vpc(MODE_LINODE_INTERFACE, {}, []))


class ExtractIpamTest(unittest.TestCase):
    def test_legacy(self) -> None:
        config = {"interfaces": [{"purpose": "vlan", "label": VLAN, "ipam_address": "192.168.135.2/24"}]}
        self.assertEqual(extract_vlan_ipam(MODE_CONFIG, config, [], VLAN), "192.168.135.2/24")

    def test_linode_interfaces(self) -> None:
        self.assertEqual(
            extract_vlan_ipam(MODE_LINODE_INTERFACE, {"interfaces": None}, LINODE_INTERFACES_WITH_VLAN, VLAN),
            "192.168.135.10/24",
        )

    def test_missing(self) -> None:
        self.assertEqual(extract_vlan_ipam(MODE_CONFIG, {"interfaces": None}, [], VLAN), "")


class CollectIpamTest(unittest.TestCase):
    def test_union_of_both_models(self) -> None:
        configs = [
            {"interfaces": [{"purpose": "vlan", "label": VLAN, "ipam_address": "192.168.135.2/24"}]},
            {"interfaces": None},
        ]
        self.assertEqual(
            collect_vlan_ipam(configs, LINODE_INTERFACES_WITH_VLAN, VLAN),
            {"192.168.135.2", "192.168.135.10"},
        )

    def test_ignores_other_vlans_and_missing_ipam(self) -> None:
        interfaces = [{"vlan": {"vlan_label": "other", "ipam_address": "192.168.135.99/24"}},
                      {"vlan": {"vlan_label": VLAN, "ipam_address": None}}]
        self.assertEqual(collect_vlan_ipam([], interfaces, VLAN), set())

    def test_null_inputs(self) -> None:
        self.assertEqual(collect_vlan_ipam(None, None, VLAN), set())


class BuildUpdatedConfigTest(unittest.TestCase):
    def test_null_interfaces_adds_public_and_vlan(self) -> None:
        result = build_updated_config({"interfaces": None}, VLAN, "192.168.135.2/24")
        self.assertEqual(
            result["interfaces"],
            [
                {"purpose": "public"},
                {"purpose": "vlan", "label": VLAN, "ipam_address": "192.168.135.2/24"},
            ],
        )

    def test_preserves_vpc_and_forces_public_ipv6(self) -> None:
        result = build_updated_config(LEGACY_CONFIG, VLAN, "192.168.135.2/24")
        purposes = [i["purpose"] for i in result["interfaces"]]
        self.assertEqual(purposes, ["public", "vpc", "vlan"])
        vpc = next(i for i in result["interfaces"] if i["purpose"] == "vpc")
        self.assertTrue(vpc["ipv6"]["is_public"])
        self.assertNotIn("id", vpc)
        self.assertNotIn("vpc_id", vpc)

    def test_does_not_mutate_input(self) -> None:
        original = copy.deepcopy(LEGACY_CONFIG)
        build_updated_config(LEGACY_CONFIG, VLAN, "192.168.135.2/24")
        self.assertEqual(LEGACY_CONFIG, original)

    def test_replaces_existing_vlan(self) -> None:
        config = {
            "interfaces": [
                {"purpose": "public"},
                {"purpose": "vlan", "label": VLAN, "ipam_address": "192.168.135.9/24"},
            ]
        }
        result = build_updated_config(config, VLAN, "192.168.135.2/24")
        vlans = [i for i in result["interfaces"] if i["purpose"] == "vlan"]
        self.assertEqual(len(vlans), 1)
        self.assertEqual(vlans[0]["ipam_address"], "192.168.135.2/24")


if __name__ == "__main__":
    unittest.main()
