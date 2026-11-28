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


if __name__ == "__main__":
    unittest.main()
