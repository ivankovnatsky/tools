"""Tests for arr-mgmt sync logic (the Prowlarr client is faked)."""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sync  # noqa: E402


class FakeProwlarr:
    def __init__(self, indexers):
        self.indexers = indexers
        self.updates = []

    def list_indexers(self):
        return self.indexers

    def update_indexer(self, indexer_id, data):
        self.updates.append((indexer_id, data))


class SyncIndexerCredentialsTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(sync, "CHANGES", [])
        patcher.start()
        self.addCleanup(patcher.stop)

    def sync(self, current_fields, desired):
        client = FakeProwlarr(
            [
                {
                    "id": 7,
                    "name": "idx",
                    "enable": True,
                    "priority": 25,
                    "fields": current_fields,
                }
            ]
        )
        with mock.patch("click.echo"):
            sync._sync_indexers(client, [{"name": "idx", **desired}], dry_run=False)
        self.assertEqual(len(client.updates), 1)
        indexer_id, data = client.updates[0]
        self.assertEqual(indexer_id, 7)
        return {f["name"]: f.get("value") for f in data["fields"]}

    def test_missing_credential_fields_are_sent(self):
        fields = self.sync(
            [{"name": "baseUrl", "value": "https://x"}],
            {"username": "u", "password": "p"},
        )
        self.assertEqual(
            fields, {"baseUrl": "https://x", "username": "u", "password": "p"}
        )

    def test_existing_credential_fields_are_updated(self):
        fields = self.sync(
            [
                {"name": "baseUrl", "value": "https://x"},
                {"name": "username", "value": "old"},
                {"name": "password", "value": "********"},
            ],
            {"username": "u", "password": "p"},
        )
        self.assertEqual(
            fields, {"baseUrl": "https://x", "username": "u", "password": "p"}
        )

    def test_masked_password_placeholder_is_not_sent(self):
        fields = self.sync(
            [
                {"name": "username", "value": "old"},
                {"name": "password", "value": "secret"},
            ],
            {"username": "u", "password": "********"},
        )
        self.assertEqual(fields, {"username": "u", "password": "secret"})

    def test_no_current_fields(self):
        self.assertEqual(self.sync([], {"username": "u"}), {"username": "u"})


class FakeArr:
    def __init__(self, items):
        self.items = items
        self.updates = []

    def list_downloadclients(self):
        return self.items

    def list_applications(self):
        return self.items

    def update_downloadclient(self, item_id, data):
        self.updates.append((item_id, data))

    def update_application(self, item_id, data):
        self.updates.append((item_id, data))


class SyncMaskedSecretTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(sync, "CHANGES", [])
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_downloadclient_update_keeps_masked_password(self):
        current = {
            "id": 3,
            "name": "tx",
            "fields": [
                {"name": "host", "value": "old-host"},
                {"name": "username", "value": "u"},
                {"name": "password", "value": "real"},
            ],
        }
        client = FakeArr([current])
        desired = {"name": "tx", "host": "new-host", "username": "u"}
        desired["password"] = "********"
        with mock.patch("click.echo"):
            sync._sync_downloadclients(client, [desired], "radarr", dry_run=False)
        self.assertEqual(len(client.updates), 1)
        fields = {f["name"]: f["value"] for f in client.updates[0][1]["fields"]}
        self.assertEqual(fields["host"], "new-host")
        self.assertEqual(fields["password"], "real")

    def test_application_update_keeps_masked_api_key(self):
        current = {
            "id": 4,
            "name": "Radarr",
            "syncLevel": "addOnly",
            "fields": [
                {"name": "baseUrl", "value": "http://r"},
                {"name": "apiKey", "value": "real"},
            ],
        }
        client = FakeArr([current])
        desired = {"name": "Radarr", "baseUrl": "http://r", "apiKey": "********"}
        with mock.patch("click.echo"):
            sync._sync_applications(client, [desired], dry_run=False)
        self.assertEqual(len(client.updates), 1)
        fields = {f["name"]: f["value"] for f in client.updates[0][1]["fields"]}
        self.assertEqual(fields["apiKey"], "real")


class SyncProwlarrAppIndexersTest(unittest.TestCase):
    def setUp(self):
        for name in ("CHANGES", "ERRORS"):
            patcher = mock.patch.object(sync, name, [])
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(sync.time, "sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_sync(self, config, dry_run, statuses=("completed",)):
        client = mock.Mock()
        client.list_applications.return_value = []
        client.sync_app_indexers.return_value = {"id": 7, "status": "queued"}
        client.get_command.side_effect = [
            {"id": 7, "status": s, "message": "boom"} for s in statuses
        ]
        with mock.patch.object(sync, "ProwlarrClient", return_value=client):
            with mock.patch("click.echo"):
                sync.sync_prowlarr(config, dry_run=dry_run)
        return client

    def test_forces_app_indexer_sync_after_applications(self):
        client = self.run_sync({"baseUrl": "u", "apiKey": "k", "applications": []}, False)
        client.sync_app_indexers.assert_called_once_with()
        client.get_command.assert_called_once_with(7)
        self.assertEqual(sync.ERRORS, [])

    def test_failed_app_indexer_sync_is_an_error(self):
        config = {"baseUrl": "u", "apiKey": "k", "applications": []}
        client = self.run_sync(config, False, statuses=("started", "failed"))
        self.assertEqual(client.get_command.call_count, 2)
        self.assertEqual(sync.ERRORS, ["  ERROR: app indexer sync failed: boom"])

    def test_unreachable_downstream_app_is_an_error(self):
        apps = [
            {"name": "Radarr", "baseUrl": "http://r", "apiKey": "rk"},
            {"name": "Lidarr", "baseUrl": "http://l", "apiKey": "lk"},
            {"name": "Sonarr", "baseUrl": "http://s", "apiKey": "sk", "enable": False},
            {"name": "Sonarr2", "baseUrl": "http://s2", "apiKey": "sk", "syncLevel": "disabled"},
            {"name": "Radarr2", "baseUrl": "http://r2", "apiKey": sync.MASKED},
        ]
        made = []

        def arr_client(base_url, api_key, timeout, api_version):
            made.append((base_url, api_version))
            client = mock.Mock()
            if base_url == "http://r":
                client.system_status.side_effect = Exception("Network error: refused")
            return client

        with mock.patch.object(sync, "ArrClient", side_effect=arr_client):
            self.run_sync({"baseUrl": "u", "apiKey": "k", "applications": apps}, False)
        self.assertEqual(made, [("http://r", 3), ("http://l", 1)])
        self.assertEqual(
            sync.ERRORS,
            ["  ERROR: Radarr not reachable at http://r: Network error: refused"],
        )

    def test_dry_run_does_not_check_downstream_apps(self):
        apps = [{"name": "Radarr", "baseUrl": "http://r", "apiKey": "rk"}]
        with mock.patch.object(sync, "ArrClient") as arr_client:
            self.run_sync({"baseUrl": "u", "apiKey": "k", "applications": apps}, True)
        arr_client.assert_not_called()

    def test_app_indexer_sync_timeout_is_an_error(self):
        config = {"baseUrl": "u", "apiKey": "k", "applications": []}
        with mock.patch.object(sync, "COMMAND_TIMEOUT", 0):
            self.run_sync(config, False, statuses=())
        self.assertEqual(sync.ERRORS, ["  ERROR: app indexer sync still queued after 0s"])

    def test_dry_run_skips_app_indexer_sync(self):
        client = self.run_sync({"baseUrl": "u", "apiKey": "k", "applications": []}, True)
        client.sync_app_indexers.assert_not_called()

    def test_no_applications_skips_app_indexer_sync(self):
        client = self.run_sync({"baseUrl": "u", "apiKey": "k"}, False)
        client.sync_app_indexers.assert_not_called()


class SyncErrorExitTest(unittest.TestCase):
    def test_indexer_error_fails_the_run_after_the_rest(self):
        import importlib.util
        import json
        import tempfile

        from click.testing import CliRunner

        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        spec = importlib.util.spec_from_file_location("arr_mgmt", f"{here}/arr-mgmt.py")
        arr_mgmt = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(arr_mgmt)
        client = mock.Mock()
        client.list_indexers.return_value = []
        client.list_indexer_schema.return_value = []
        client.list_applications.return_value = []
        client.sync_app_indexers.return_value = {"id": 1, "status": "completed"}
        config = {
            "prowlarr": {
                "baseUrl": "u",
                "apiKey": "k",
                "indexers": [{"name": "nodef"}],
                "applications": [],
            }
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json") as f:
            json.dump(config, f)
            f.flush()
            with mock.patch.object(sync, "ProwlarrClient", return_value=client):
                result = CliRunner().invoke(arr_mgmt.cli, ["sync", "--config-file", f.name])
        self.assertEqual(result.exit_code, 1, result.output)
        client.sync_app_indexers.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
