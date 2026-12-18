"""Unit tests for the Linode Interfaces API wrapper and config validation."""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from linode_api4.errors import ApiError

from pylinode_vlan_attacher.config import Config
from pylinode_vlan_attacher.linode_api import LinodeAPI


class FakeClient:
    def __init__(self, result):
        self.result = result

    def get(self, path: str):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def make_api(result) -> LinodeAPI:
    api = object.__new__(LinodeAPI)
    api.beta_client = FakeClient(result)
    return api


class InterfacesListTest(unittest.TestCase):
    def test_dict_response(self) -> None:
        api = make_api({"interfaces": [{"id": 1}]})
        self.assertEqual(api.interfaces_list(5), [{"id": 1}])

    def test_list_response(self) -> None:
        api = make_api([{"id": 1}])
        self.assertEqual(api.interfaces_list(5), [{"id": 1}])

    def test_404_returns_empty(self) -> None:
        api = make_api(ApiError("not found", status=404))
        self.assertEqual(api.interfaces_list(5), [])

    def test_other_errors_propagate(self) -> None:
        api = make_api(ApiError("server error", status=500))
        with self.assertRaises(ApiError):
            api.interfaces_list(5)


class ConfigValidationTest(unittest.TestCase):
    BASE = {
        "LINODE_TOKEN": "t",
        "VLAN_NAME": "v",
        "VLAN_CIDR": "192.168.135.0/24",
    }

    def test_renew_interval_must_be_lower_than_lease(self) -> None:
        env = {**self.BASE, "LEASE_DURATION_SECONDS": "10", "RENEW_INTERVAL_SECONDS": "10"}
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaises(ValueError):
                Config.from_env()

    def test_defaults_are_valid(self) -> None:
        with patch.dict(os.environ, self.BASE, clear=True):
            cfg = Config.from_env()
        self.assertEqual(cfg.lease_duration_seconds, 30)
        self.assertEqual(cfg.renew_interval_seconds, 10)
        self.assertEqual(cfg.poll_interval_seconds, 60)


if __name__ == "__main__":
    unittest.main()
