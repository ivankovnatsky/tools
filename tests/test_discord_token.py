"""A failed Discord post must not print the webhook URL, which holds its token."""

import contextlib
import importlib.util
import io
import logging
import os
import sys
import types
import unittest
from unittest import mock

PACKAGES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "packages")
TOKEN = "fake-token-abc"
PATH = f"/api/webhooks/1/{TOKEN}"
# Nothing listens on port 1.
URL = f"https://127.0.0.1:1{PATH}"


class FakeWebhook:
    """Logs and fails the way requests and urllib3 do."""

    response = None

    def __init__(self, url, **_):
        self.url = url

    def execute(self):
        logging.getLogger("urllib3.connectionpool").debug('"POST %s HTTP/1.1" 404', PATH)
        logging.getLogger("urllib3.connectionpool").warning("Retrying: %s", PATH)
        if self.response is None:
            raise ConnectionError(f"Max retries exceeded with url: {self.url}")
        logging.getLogger("discord_webhook.webhook").error("Webhook: %s", self.response.text)
        return self.response


def load(path, name, fakes):
    spec = importlib.util.spec_from_file_location(name, os.path.join(PACKAGES, path))
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, fakes):
        spec.loader.exec_module(module)
    return module


@unittest.skipUnless(os.path.isdir(PACKAGES), "packages/ not in this source tree")
class DiscordTokenTest(unittest.TestCase):
    def setUp(self):
        self.levels = {n: logging.getLogger(n).level for n in ("urllib3", "discord_webhook")}
        self.addCleanup(lambda: [logging.getLogger(n).setLevel(v) for n, v in self.levels.items()])

    def send(self, fakes):
        """Everything a failed post prints or logs, with the root logger on DEBUG."""
        discord = load("discord/discord.py", "discord_helper", fakes)
        out, root = io.StringIO(), logging.getLogger()
        handler, level = logging.StreamHandler(out), root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        try:
            with contextlib.redirect_stderr(out), contextlib.redirect_stdout(out):
                self.assertFalse(discord.send_discord(URL, "hi", timeout=5))
        finally:
            root.removeHandler(handler)
            root.setLevel(level)
        return out.getvalue()

    def fake(self, response=None):
        webhook = type("Webhook", (FakeWebhook,), {"response": response})
        return {"discord_webhook": types.SimpleNamespace(DiscordWebhook=webhook)}

    def test_connection_error(self):
        self.assertEqual(self.send(self.fake()), "Discord notification failed: ConnectionError\n")

    def test_http_error(self):
        response = types.SimpleNamespace(ok=False, status_code=404, text=f"no {PATH}")
        self.assertEqual(self.send(self.fake(response)), "Discord notification failed: HTTP 404\n")

    @unittest.skipUnless(importlib.util.find_spec("discord_webhook"), "needs discord-webhook")
    def test_real_library_on_unreachable_host(self):
        out = self.send({})
        self.assertIn("Discord notification failed: ConnectionError", out)
        self.assertNotIn(TOKEN, out)

    def test_battery_monitoring_fallback(self):
        fakes = {
            name: mock.MagicMock()
            for name in (
                "aiohttp",
                "anker_solix_api",
                "anker_solix_api.api",
                "anker_solix_api.mqtt_factory",
            )
        }
        fakes["discord"] = types.SimpleNamespace(
            send_discord=mock.Mock(side_effect=ConnectionError(URL))
        )
        module = load("battery-monitoring/battery-monitoring.py", "battery_monitoring", fakes)
        with self.assertLogs("battery-monitoring", "WARNING") as logs:
            module._notify(URL, "hi")
        self.assertEqual(
            logs.output, ["WARNING:battery-monitoring:discord notify failed: ConnectionError"]
        )


if __name__ == "__main__":
    unittest.main()
