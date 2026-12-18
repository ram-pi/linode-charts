"""Linode API helpers using linode_api4 client."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from linode_api4 import Instance, LinodeClient
from linode_api4.errors import ApiError


BETA_BASE_URL = "https://api.linode.com/v4beta"


@dataclass
class LinodeAPI:
    token: str

    def __post_init__(self) -> None:
        self.client = LinodeClient(self.token)
        # Linode Interfaces are exposed on the beta API.  Keep a second client
        # so the stable endpoints used for configs/power continue to work.
        self.beta_client = LinodeClient(self.token, base_url=BETA_BASE_URL)

    def list_lke_nodes(self) -> list[dict[str, Any]]:
        nodes: list[dict[str, Any]] = []
        for inst in self.client.linode.instances():
            nodes.append({"id": inst.id, "label": inst.label, "status": getattr(inst, "status", "")})
        return nodes

    def find_lke_node_by_label(self, label: str) -> dict[str, Any] | None:
        """Return the single Linode matching ``label`` via server-side filter.

        Avoids fetching the entire account inventory when only one node's ID
        is needed.  Returns None when no Linode carries the given label.
        """
        instances = list(self.client.linode.instances(Instance.label == label))
        if not instances:
            return None
        inst = instances[0]
        return {"id": inst.id, "label": inst.label, "status": getattr(inst, "status", "")}

    def list_vlans(self) -> list[dict[str, Any]]:
        networking = getattr(self.client, "networking", None)
        if networking and hasattr(networking, "vlans"):
            result: list[dict[str, Any]] = []
            for vlan in networking.vlans():
                result.append(
                    {
                        "id": getattr(vlan, "id", None),
                        "label": getattr(vlan, "label", None),
                        "linodes": list(getattr(vlan, "linodes", []) or []),
                    }
                )
            return result

        data = self.client.get("/networking/vlans")
        return data.get("data", [])

    def config_view(self, linode_id: int, config_id: int) -> dict[str, Any]:
        return self.client.get(f"/linode/instances/{linode_id}/configs/{config_id}")

    def configs_list(self, linode_id: int) -> list[dict[str, Any]]:
        data = self.client.get(f"/linode/instances/{linode_id}/configs")
        return data.get("data", [])

    def config_update(self, linode_id: int, config_id: int, payload: dict[str, Any]) -> None:
        self.client.put(f"/linode/instances/{linode_id}/configs/{config_id}", data=payload)

    def interfaces_list(self, linode_id: int) -> list[dict[str, Any]]:
        """Return the Linode Interfaces for a Linode (empty for legacy nodes)."""
        try:
            data = self.beta_client.get(f"/linode/instances/{linode_id}/interfaces")
        except ApiError as exc:
            if exc.status == 404:
                return []
            raise
        if isinstance(data, dict):
            data = data.get("interfaces", [])
        return data if isinstance(data, list) else []

    def interface_create_vlan(self, linode_id: int, vlan_label: str, ipam_address: str) -> None:
        """Attach a VLAN interface to a powered-off Linode using Linode Interfaces."""
        self.beta_client.post(
            f"/linode/instances/{linode_id}/interfaces",
            data={"vlan": {"vlan_label": vlan_label, "ipam_address": ipam_address}},
        )

    def shutdown(self, linode_id: int) -> None:
        self.client.post(f"/linode/instances/{linode_id}/shutdown")

    def boot(self, linode_id: int) -> None:
        self.client.post(f"/linode/instances/{linode_id}/boot")

    def reboot(self, linode_id: int) -> None:
        self.client.post(f"/linode/instances/{linode_id}/reboot")

    def status(self, linode_id: int) -> str:
        data = self.client.get(f"/linode/instances/{linode_id}")
        return str(data.get("status", ""))
