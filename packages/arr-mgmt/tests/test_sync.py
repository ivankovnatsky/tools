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
        patcher = mock.patch.object(sync, "CHANGES", [])
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_sync(self, config, dry_run):
        client = mock.Mock()
        client.list_applications.return_value = []
        with mock.patch.object(sync, "ProwlarrClient", return_value=client):
            with mock.patch("click.echo"):
                sync.sync_prowlarr(config, dry_run=dry_run)
        return client

    def test_forces_app_indexer_sync_after_applications(self):
        client = self.run_sync({"baseUrl": "u", "apiKey": "k", "applications": []}, False)
        client.sync_app_indexers.assert_called_once_with()

    def test_dry_run_skips_app_indexer_sync(self):
        client = self.run_sync({"baseUrl": "u", "apiKey": "k", "applications": []}, True)
        client.sync_app_indexers.assert_not_called()

    def test_no_applications_skips_app_indexer_sync(self):
        client = self.run_sync({"baseUrl": "u", "apiKey": "k"}, False)
        client.sync_app_indexers.assert_not_called()


if __name__ == "__main__":
    unittest.main()
