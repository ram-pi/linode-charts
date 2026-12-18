"""Helpers for the two Linode network-interface models.

LKE Enterprise clusters before Kubernetes v1.35 use *configuration profile
interfaces*: interfaces live in ``GET /v4/linode/instances/{id}/configs`` and
are applied on boot.  From v1.35, LKE Enterprise worker nodes use *Linode
Interfaces*: the configuration profile has ``interfaces: null`` and the real
interfaces live in ``GET /v4beta/linode/instances/{id}/interfaces``.

The helpers in this module are deliberately pure so they can be unit tested
without a cluster or a Linode API token.
"""

from __future__ import annotations

import copy
from typing import Any, Iterable

MODE_CONFIG = "config"
MODE_LINODE_INTERFACE = "linode_interface"


def as_list(value: Any) -> list[Any]:
    """Return ``value`` when it is a list, otherwise an empty list.

    The Linode API returns ``interfaces: null`` for configuration profiles on
    Linode-Interfaces instances, which makes a plain ``.get("interfaces", [])``
    return ``None`` and break iteration.
    """
    return value if isinstance(value, list) else []


def detect_interface_mode(
    config: dict[str, Any] | None,
    linode_interfaces: Iterable[dict[str, Any]] | None,
) -> str:
    """Classify a Linode as using config-profile or Linode Interfaces.

    A Linode cannot mix the two models.  Linode Interfaces are authoritative
    when they exist and the configuration profile has no interfaces.
    """
    config_interfaces = as_list((config or {}).get("interfaces"))
    interfaces = as_list(linode_interfaces)
    if interfaces and not config_interfaces:
        return MODE_LINODE_INTERFACE
    return MODE_CONFIG


def has_vlan(
    mode: str,
    config: dict[str, Any] | None,
    linode_interfaces: Iterable[dict[str, Any]] | None,
    vlan_name: str,
) -> bool:
    if mode == MODE_LINODE_INTERFACE:
        for interface in as_list(linode_interfaces):
            vlan = interface.get("vlan") or {}
            if vlan.get("vlan_label") == vlan_name:
                return True
        return False

    for interface in as_list((config or {}).get("interfaces")):
        if interface.get("purpose") == "vlan" and interface.get("label") == vlan_name:
            return True
    return False


def has_public_or_vpc(
    mode: str,
    config: dict[str, Any] | None,
    linode_interfaces: Iterable[dict[str, Any]] | None,
) -> bool:
    if mode == MODE_LINODE_INTERFACE:
        return any(
            interface.get("public") is not None or interface.get("vpc") is not None
            for interface in as_list(linode_interfaces)
        )

    return any(
        interface.get("purpose") in {"public", "vpc"}
        for interface in as_list((config or {}).get("interfaces"))
    )


def extract_vlan_ipam(
    mode: str,
    config: dict[str, Any] | None,
    linode_interfaces: Iterable[dict[str, Any]] | None,
    vlan_name: str,
) -> str:
    if mode == MODE_LINODE_INTERFACE:
        for interface in as_list(linode_interfaces):
            vlan = interface.get("vlan") or {}
            if vlan.get("vlan_label") == vlan_name:
                return str(vlan.get("ipam_address") or "")
        return ""

    for interface in as_list((config or {}).get("interfaces")):
        if interface.get("purpose") == "vlan" and interface.get("label") == vlan_name:
            return str(interface.get("ipam_address") or "")
    return ""


def collect_vlan_ipam(
    configs: Iterable[dict[str, Any]] | None,
    linode_interfaces: Iterable[dict[str, Any]] | None,
    vlan_name: str,
) -> set[str]:
    """Return every IP currently assigned on ``vlan_name`` for one Linode.

    Both interface models are inspected because a VLAN can contain a mix of
    legacy and Linode-Interfaces members.  The result is a set of bare IPv4
    addresses (prefix removed).
    """
    used: set[str] = set()

    for config in as_list(configs):
        for interface in as_list((config or {}).get("interfaces")):
            if interface.get("purpose") != "vlan":
                continue
            if interface.get("label") != vlan_name:
                continue
            ipam = str(interface.get("ipam_address") or "")
            if ipam:
                used.add(ipam.split("/")[0])

    for interface in as_list(linode_interfaces):
        vlan = interface.get("vlan") or {}
        if vlan.get("vlan_label") != vlan_name:
            continue
        ipam = str(vlan.get("ipam_address") or "")
        if ipam:
            used.add(ipam.split("/")[0])

    return used


def build_updated_config(
    current: dict[str, Any],
    vlan_name: str,
    ipam_address: str,
) -> dict[str, Any]:
    """Build a configuration-profile update that adds one VLAN interface.

    Only used for legacy (pre-v1.35) nodes.  ``interfaces`` may be ``None``
    (Linode-Interfaces nodes), in which case the result is a config with only
    the VLAN interface plus a public interface if none was present.
    """
    interfaces: list[dict[str, Any]] = []
    for interface in as_list(current.get("interfaces")):
        if interface.get("purpose") == "vlan" and interface.get("label") == vlan_name:
            continue
        cleaned = copy.deepcopy(interface)
        for key in ("id", "active", "vpc_id"):
            cleaned.pop(key, None)
        if cleaned.get("purpose") == "vpc" and isinstance(cleaned.get("ipv6"), dict):
            cleaned["ipv6"]["is_public"] = True
        interfaces.append(cleaned)

    has_public = any(interface.get("purpose") == "public" for interface in interfaces)
    has_vpc = any(interface.get("purpose") == "vpc" for interface in interfaces)
    if not has_public and not has_vpc:
        interfaces.insert(0, {"purpose": "public"})

    interfaces.append({"purpose": "vlan", "label": vlan_name, "ipam_address": ipam_address})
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
