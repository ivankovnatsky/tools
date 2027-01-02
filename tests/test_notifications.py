import importlib.util
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

from click.testing import CliRunner

SOURCE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "packages/notifications/notifications.py",
)


@unittest.skipUnless(os.path.isfile(SOURCE), "packages/ not in this source tree")
class NotificationsSendTest(unittest.TestCase):
    def setUp(self):
        self.post = mock.Mock(return_value=True)
        fakes = {
            "battery": types.ModuleType("battery"),
            "digest": types.ModuleType("digest"),
            "discord": types.SimpleNamespace(send_discord=self.post),
        }
        spec = importlib.util.spec_from_file_location("notifications_cli", SOURCE)
        self.module = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, fakes):
            spec.loader.exec_module(self.module)
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write("https://example.invalid/hook\n")
        self.addCleanup(os.unlink, f.name)
        self.webhook = f.name

    def send(self, text, *args):
        args = ["send", "--webhook-file", self.webhook, *args]
        return CliRunner().invoke(self.module.cli, args, input=text)

    def test_posts_stdin_to_the_webhook(self):
        self.assertEqual(self.send("a\nb\n", "--source", "s").exit_code, 0)
        self.assertEqual(self.post.call_args.args, ("https://example.invalid/hook", "a\nb"))
        self.assertEqual(self.post.call_args.kwargs["source"], "s")
        self.send("x" * 3000)
        self.assertEqual(len(self.post.call_args.args[1]), 1900)

    def test_failed_post_fails(self):
        self.post.return_value = False
        self.assertEqual(self.send("a").exit_code, 1)

    def test_empty_text_and_dry_run_post_nothing(self):
        self.assertEqual(self.send("\n").exit_code, 0)
        self.assertEqual(self.send("a", "--dry-run").output, "a\n")
        self.post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
