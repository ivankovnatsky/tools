"""Fixes and file-based secrets in the standalone packages/*-mgmt programs."""

import importlib.util
import json
import os
import shutil
import stat
import sys
import tempfile
import types
import unittest
from unittest import mock

import trash_fake

PACKAGES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "packages")
# Top-level module names the packages share (each has its own sync.py, client.py, ...).
SHARED = {"sync", "client", "clients", "commands", "utils", "auth", "constants", "display", "cli"}

setUpModule = trash_fake.start
tearDownModule = trash_fake.stop

try:
    import requests  # noqa: F401
except ImportError:
    # Only the exception types are touched; every HTTP call is faked.
    _stub = types.ModuleType("requests")
    _stub.exceptions = types.SimpleNamespace(
        RequestException=type("RequestException", (Exception,), {}),
        JSONDecodeError=type("JSONDecodeError", (ValueError,), {}),
    )
    sys.modules["requests"] = _stub

try:
    import bcrypt
except ImportError:
    bcrypt = None


def load(package, *files):
    """Load `files` of one package as isolated modules: {stem: module}."""
    directory = os.path.join(PACKAGES, package)
    saved = {n: sys.modules.pop(n) for n in list(sys.modules) if n in SHARED}
    sys.path.insert(0, directory)
    try:
        out = {}
        for file in files:
            stem = file[: -len(".py")]
            name = stem if stem in SHARED else stem.replace("-", "_")
            spec = importlib.util.spec_from_file_location(name, os.path.join(directory, file))
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
            out[stem] = module
        return out
    finally:
        sys.path.remove(directory)
        for n in list(sys.modules):
            if n in SHARED:
                del sys.modules[n]
        sys.modules.update(saved)


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        env = {"HOME": self.tmp, "TMPDIR": self.tmp, "XDG_CONFIG_HOME": f"{self.tmp}/.config"}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def file(self, name, text):
        path = os.path.join(self.tmp, name)
        with open(path, "w") as f:
            f.write(text)
        return path


@unittest.skipUnless(os.path.isdir(PACKAGES), "packages/ not in this source tree")
class JellyfinTest(Case):
    def setUp(self):
        super().setUp()
        m = load("jellyfin-mgmt", "client.py", "sync.py")
        self.client_mod, self.sync = m["client"], m["sync"]

    def test_api_key_file(self):
        path = self.file("key", "secret\n")
        self.assertEqual(self.sync.read_api_key({"apiKeyFile": path}), "secret")
        self.assertEqual(self.sync.read_api_key({"apiKey": "inline"}), "inline")

    def test_empty_library_list_does_not_crash(self):
        client = mock.Mock()
        client.list_libraries.return_value = [{"Name": "Old", "Locations": []}]
        self.sync._sync_libraries(client, [], dry_run=False)
        client.create_library.assert_not_called()

    def test_paths_are_added_before_removed(self):
        client = self.client_mod.JellyfinClient("http://j", "k")
        calls = []
        client._api_call = lambda method, endpoint, data=None, params=None: calls.append(
            (method, (data or params)["Path" if data else "path"])
        )
        client.update_library_paths("Movies", ["/a"], ["/b"])
        self.assertEqual(calls, [("POST", "/b"), ("DELETE", "/a")])

    def test_failed_add_keeps_old_paths(self):
        client = self.client_mod.JellyfinClient("http://j", "k")
        client.add_media_path = mock.Mock(side_effect=Exception("boom"))
        client.remove_media_path = mock.Mock()
        with self.assertRaises(Exception):
            client.update_library_paths("Movies", ["/a"], ["/b"])
        client.remove_media_path.assert_not_called()


@unittest.skipUnless(os.path.isdir(PACKAGES), "packages/ not in this source tree")
class ArrTest(Case):
    def setUp(self):
        super().setUp()
        self.sync = load("arr-mgmt", "clients.py", "sync.py")["sync"]

    def test_secret_files_are_read(self):
        key = self.file("key", "k\n")
        user = self.file("user", "u")
        config = {
            "radarr": {
                "apiKeyFile": key,
                "downloadClients": [{"name": "T", "usernameFile": user, "passwordFile": key}],
            }
        }
        out = self.sync.resolve_secret_files(config)["radarr"]
        self.assertEqual(out["apiKey"], "k")
        self.assertEqual(out["downloadClients"][0], {"name": "T", "username": "u", "password": "k"})

    def test_download_client_update_keeps_unmanaged_fields(self):
        client = mock.Mock()
        client.list_downloadclients.return_value = [
            {
                "id": 1,
                "name": "T",
                "fields": [
                    {"name": "host", "value": "old"},
                    {"name": "movieDirectory", "value": "/keep"},
                ],
            }
        ]
        desired = [{"name": "T", "host": "new", "username": "u", "password": "p"}]
        self.sync._sync_downloadclients(client, desired, "radarr", dry_run=False)
        sent = client.update_downloadclient.call_args.args[1]["fields"]
        fields = {f["name"]: f["value"] for f in sent}
        self.assertEqual(fields["movieDirectory"], "/keep")
        self.assertEqual(fields["host"], "new")
        self.assertEqual(fields["password"], "p")

    def test_application_update_keeps_unmanaged_fields_and_default_sync_level(self):
        client = mock.Mock()
        client.list_applications.return_value = [
            {
                "id": 2,
                "name": "Radarr",
                "syncLevel": "fullSync",
                "fields": [{"name": "baseUrl", "value": "u"}, {"name": "x", "value": 1}],
            }
        ]
        desired = [{"name": "Radarr", "baseUrl": "u", "apiKey": "k"}]
        self.sync._sync_applications(client, desired, dry_run=False)
        sent = client.update_application.call_args.args[1]
        self.assertEqual(sent["syncLevel"], "fullSync")
        self.assertIn({"name": "x", "value": 1}, sent["fields"])


@unittest.skipUnless(os.path.isdir(PACKAGES), "packages/ not in this source tree")
class BeszelTest(Case):
    def setUp(self):
        super().setUp()
        m = load("beszel-mgmt", "auth.py", "constants.py", "client.py", "commands.py", "cli.py")
        self.client_mod, self.cli = m["client"], m["cli"]

    def test_systems_are_listed_across_pages(self):
        client = self.client_mod.BeszelClient.__new__(self.client_mod.BeszelClient)
        pages = {
            1: {"items": [{"name": "a"}], "totalPages": 2},
            2: {"items": [{"name": "b"}], "totalPages": 2},
        }
        client._api_call = lambda method, endpoint, data=None: pages[
            int(endpoint.split("page=")[1].split("&")[0])
        ]
        self.assertEqual([s["name"] for s in client.list_systems()], ["a", "b"])

    def test_invalid_webhook_url_is_not_printed(self):
        client = self.client_mod.BeszelClient.__new__(self.client_mod.BeszelClient)
        with self.assertRaises(Exception) as raised:
            client.setup_discord_notification("https://example.invalid/fake-token")
        self.assertNotIn("fake-token", str(raised.exception))

    def test_sync_reads_secret_files_and_base_url_files(self):
        from click.testing import CliRunner

        config = self.file(
            "c.json",
            json.dumps(
                {
                    "base_url": "https://beszel.@DOMAIN@",
                    "base_url_files": {"DOMAIN": self.file("domain", "example.org\n")},
                    "email_file": self.file("email", "me@x\n"),
                    "password_file": self.file("pw", "pw"),
                    "discord_webhook_file": self.file("hook", "https://discord.com/x"),
                    "systems": [],
                }
            ),
        )
        with (
            mock.patch.object(self.cli, "BeszelClient") as client,
            mock.patch.object(self.cli, "cmd_sync") as sync,
        ):
            result = CliRunner().invoke(self.cli.main, ["sync", "--config-file", config])
        self.assertEqual(result.exit_code, 0, result.output)
        client.assert_called_once_with("https://beszel.example.org", "me@x", "pw")
        self.assertEqual(sync.call_args.args[2], "https://discord.com/x")


@unittest.skipUnless(os.path.isdir(PACKAGES), "packages/ not in this source tree")
class NextdnsTest(Case):
    def setUp(self):
        super().setUp()
        self.nd = load("nextdns-mgmt", "nextdns-mgmt.py")["nextdns-mgmt"]

    def test_vars_replace_inside_strings_only(self):
        path = self.file("domain", 'evil".com\n')
        variables = self.nd.parse_vars(["ip=1.2.3.4"], [f"domain={path}"])
        profile = {"rewrites": [{"name": "x.@domain@", "content": "@ip@"}], "n": 1}
        self.assertEqual(
            self.nd.substitute(profile, variables),
            {"rewrites": [{"name": 'x.evil".com', "content": "1.2.3.4"}], "n": 1},
        )

    def test_failed_section_exits_nonzero(self):
        from click.testing import CliRunner

        profile = self.file("p.json", json.dumps({"data": {"settings": {"web3": "@v@"}}}))
        client = mock.Mock()
        client._api_call.side_effect = Exception("400")
        with mock.patch.object(self.nd, "NextDNSClient", return_value=client):
            result = CliRunner().invoke(
                self.nd.cli,
                ["update", "--profile-file", profile, "--var", "v=true"]
                + ["--api-key-file", self.file("k", "key")]
                + ["--profile-id-file", self.file("id", "abc")],
            )
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertNotIn("successfully", result.output)
        client._api_call.assert_called_once_with(
            "PATCH", "/profiles/abc/settings", data={"web3": "true"}
        )


@unittest.skipUnless(os.path.isdir(PACKAGES), "packages/ not in this source tree")
class ForgejoTest(Case):
    def setUp(self):
        super().setUp()
        self.fj = load("forgejo-mgmt", "forgejo-mgmt.py")["forgejo-mgmt"]
        self.requests = mock.Mock()
        self.requests.exceptions = sys.modules["requests"].exceptions
        self.requests.post.return_value = mock.Mock(
            status_code=201, json=lambda: {"sha1": "tok123"}
        )
        self.requests.get.return_value = mock.Mock(
            status_code=200,
            json=lambda: [
                {"id": 1, "name": "forgejo-mgmt"},
                {"id": 2, "name": "other"},
                {"id": 3, "name": self.requests.post.call_args.kwargs["json"]["name"]},
            ],
        )
        patcher = mock.patch.object(self.fj, "requests", self.requests)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_rotate_token_uses_unique_name_and_private_file(self):
        path = os.path.join(self.tmp, "token")
        token = self.fj.rotate_token("http://f", "admin", "pw", "forgejo-mgmt", path)
        self.assertEqual(token, "tok123")
        name = self.requests.post.call_args.kwargs["json"]["name"]
        self.assertRegex(name, r"^forgejo-mgmt-[0-9a-f]{8}$")
        with open(path) as f:
            self.assertEqual(f.read(), "tok123")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        deleted = [c.args[0] for c in self.requests.delete.call_args_list]
        self.assertEqual(deleted, ["http://f/api/v1/users/admin/tokens/1"])

    def test_user_token_file_is_written_not_printed(self):
        token_file = os.path.join(self.tmp, "user-token")
        user = {
            "username": "alice",
            "passwordFile": self.file("pw", "pw"),
            "tokenFile": token_file,
        }
        client = mock.Mock()
        client.user_exists.return_value = True
        with mock.patch.object(self.fj.click, "echo") as echo:
            self.fj.sync_users(client, [user], "http://f")
        self.assertNotIn("tok123", " ".join(str(c.args[0]) for c in echo.call_args_list))
        with open(token_file) as f:
            self.assertEqual(f.read(), "tok123")

        self.requests.post.reset_mock()
        self.fj.sync_users(client, [user], "http://f")
        self.requests.post.assert_not_called()

    def test_rotate_token_revokes_on_write_failure(self):
        self.requests.post.return_value = mock.Mock(
            status_code=201, json=lambda: {"id": 99, "sha1": "tok123"}
        )
        with (
            mock.patch.object(self.fj, "write_private", side_effect=OSError("disk full")),
            self.assertRaises(OSError),
        ):
            self.fj.rotate_token("http://f", "admin", "pw", "forgejo-mgmt", "/nope/tok")
        deleted = [c.args[0] for c in self.requests.delete.call_args_list]
        self.assertEqual(deleted, ["http://f/api/v1/users/admin/tokens/99"])

    def test_rotate_token_revokes_by_name_lookup_when_post_omits_id(self):
        with (
            mock.patch.object(self.fj, "write_private", side_effect=OSError("disk full")),
            self.assertRaises(OSError),
        ):
            self.fj.rotate_token("http://f", "admin", "pw", "forgejo-mgmt", "/nope/tok")
        deleted = [c.args[0] for c in self.requests.delete.call_args_list]
        self.assertEqual(deleted, ["http://f/api/v1/users/admin/tokens/3"])

    def test_ensure_admin_user_fails_on_nonzero_list_exit(self):
        self.fj.CHANGES.clear()
        failed = mock.Mock(returncode=1, stdout="", stderr="bad config")
        with (
            mock.patch.object(self.fj.subprocess, "run", return_value=failed),
            self.assertRaises(SystemExit) as exit_,
        ):
            self.fj.ensure_admin_user("/bin/forgejo", "/bad", "/w", "a", "a@x", "pw", dry_run=True)
        self.assertEqual(exit_.exception.code, 1)
        self.assertEqual(self.fj.CHANGES, [])


class FakeSyncthing:
    def __init__(self, devices=(), folders=(), ignores=None, gui=None):
        self.devices = [dict(d) for d in devices]
        self.folders = [dict(f) for f in folders]
        self.ignores = ignores or {}
        self.gui = gui or {}
        self.calls = []

    def get_system_status(self):
        return {"myID": "LOCAL"}

    def get_devices(self):
        return self.devices

    def get_folders(self):
        return self.folders

    def get_folder_ignores(self, folder_id):
        return {"ignore": self.ignores.get(folder_id)}

    def get_gui_config(self):
        return self.gui

    def __getattr__(self, name):
        return lambda *args, **kwargs: self.calls.append((name, args, kwargs))


@unittest.skipUnless(os.path.isdir(PACKAGES), "packages/ not in this source tree")
@unittest.skipIf(bcrypt is None, "bcrypt not installed")
class SyncthingTest(Case):
    def setUp(self):
        super().setUp()
        self.sync = load("syncthing-mgmt", "client.py", "utils.py", "sync.py")["sync"]

    def test_resolve_config_reads_files_and_filters_registry(self):
        registry = self.file("devices.json", json.dumps({"a": "AAA", "b": "BBB", "c": "CCC"}))
        config = {
            "gui": {
                "usernameFile": self.file("u", "admin\n"),
                "passwordFile": self.file("p", "pw"),
            },
            "deviceDefinitionsFile": registry,
            "devices": ["a"],
            "folders": {"F": {"path": "/f", "devices": ["b"]}},
        }
        out = self.sync.resolve_config(config)
        self.assertEqual(out["gui"], {"username": "admin", "password": "pw"})
        self.assertEqual(out["devices"], {"a": "AAA", "b": "BBB"})

    def test_unknown_device_name_is_an_error(self):
        registry = self.file("devices.json", json.dumps({"a": "AAA"}))
        with self.assertRaisesRegex(ValueError, "devices not in .*: zz"):
            self.sync.resolve_config({"deviceDefinitionsFile": registry, "devices": ["zz"]})

    def test_local_device_is_never_removed(self):
        client = FakeSyncthing(devices=[{"deviceID": "LOCAL", "name": "me"}])
        self.sync.sync_devices(client, {}, dry_run=False)
        self.assertEqual(client.calls, [])

    def test_folder_keeps_local_device_and_entry_settings(self):
        client = FakeSyncthing(
            folders=[
                {
                    "id": "F",
                    "label": "F",
                    "path": "/f",
                    "devices": [
                        {"deviceID": "LOCAL"},
                        {"deviceID": "AAA", "encryptionPassword": "keep"},
                    ],
                }
            ]
        )
        folders = {"F": {"path": "/f", "devices": ["a"]}}
        self.sync.sync_folders(client, folders, {"a": "AAA"}, dry_run=False)
        self.assertEqual(client.calls, [])

        folders = {"F": {"path": "/f", "devices": ["a", "b"]}}
        self.sync.sync_folders(client, folders, {"a": "AAA", "b": "BBB"}, dry_run=False)
        ((name, args, _),) = client.calls
        self.assertEqual(name, "update_folder")
        self.assertEqual(
            args[1]["devices"],
            [
                {"deviceID": "AAA", "encryptionPassword": "keep"},
                {"deviceID": "BBB"},
                {"deviceID": "LOCAL"},
            ],
        )

    def test_absent_ignore_patterns_leave_stignore_alone(self):
        client = FakeSyncthing(
            folders=[{"id": "F", "label": "F", "path": "/f", "devices": [{"deviceID": "LOCAL"}]}],
            ignores={"F": ["keep"]},
        )
        self.sync.sync_folders(client, {"F": {"path": "/f"}}, {}, dry_run=False)
        self.sync.sync_folders(
            client, {"F": {"path": "/f", "ignorePatterns": None}}, {}, dry_run=False
        )
        self.assertEqual(client.calls, [])

    def test_null_ignores_match_empty_list(self):
        client = FakeSyncthing(
            folders=[{"id": "F", "label": "F", "path": "/f", "devices": [{"deviceID": "LOCAL"}]}],
        )
        self.sync.sync_folders(client, {"F": {"path": "/f", "ignorePatterns": []}}, {}, False)
        self.assertEqual(client.calls, [])

    def test_unchanged_gui_credentials_are_not_written(self):
        remote = bcrypt.hashpw(b"pw", bcrypt.gensalt(rounds=4)).decode()
        self.assertTrue(self.sync._password_matches("pw", remote))
        self.assertFalse(self.sync._password_matches("other", remote))
        self.assertTrue(self.sync._password_matches(remote, remote))
        self.assertFalse(self.sync._password_matches("pw", ""))

    def test_empty_gui_username_does_not_wipe_user(self):
        remote = bcrypt.hashpw(b"pw", bcrypt.gensalt(rounds=4)).decode()
        client = FakeSyncthing(gui={"user": "admin", "password": remote})
        config = {
            "gui": {
                "usernameFile": self.file("empty-u", ""),
                "passwordFile": self.file("pw", "pw"),
            }
        }
        path = self.file("gui.json", json.dumps(config))
        with mock.patch.object(self.sync, "get_client", return_value=client):
            self.sync.cmd_sync("http://s", None, "/x", path, dry_run=True)
            self.sync.cmd_sync("http://s", None, "/x", path, dry_run=False)
        self.assertEqual(client.calls, [])


def _invoke(command, args):
    from click.testing import CliRunner

    return CliRunner().invoke(command, args)


@unittest.skipUnless(os.path.isdir(PACKAGES), "packages/ not in this source tree")
class DryRunExitTest(Case):
    """`--dry-run` exits 0 when converged and 10 when it would change something."""

    def test_jellyfin(self):
        m = load("jellyfin-mgmt", "client.py", "sync.py", "commands.py")
        client = mock.Mock()
        client.get_network_config.return_value = {"LocalNetworkAddresses": ["0.0.0.0"]}
        client.list_libraries.return_value = [{"Name": "M", "Locations": ["/m"]}]
        client.get_library_options.return_value = {"AutomaticRefreshIntervalDays": 7}
        libraries = [{"name": "M", "paths": ["/m"], "libraryOptions": {}}]
        config = {
            "baseUrl": "http://j",
            "apiKeyFile": self.file("k", "key"),
            "networkConfig": {"localNetworkAddresses": ["0.0.0.0"]},
            "libraries": libraries,
        }
        path = self.file("c.json", json.dumps(config))
        args = ["sync", "--config-file", path, "--dry-run"]
        with mock.patch.object(m["sync"], "JellyfinClient", return_value=client):
            self.assertEqual(_invoke(m["commands"].main, args).exit_code, 0)
            libraries[0]["paths"] = ["/m", "/n"]
            with open(path, "w") as f:
                json.dump(config, f)
            self.assertEqual(_invoke(m["commands"].main, args).exit_code, 10)
        client.add_media_path.assert_not_called()
        client.update_library_paths.assert_not_called()

    def test_arr_masked_secret_alone_is_not_pending(self):
        m = load("arr-mgmt", "clients.py", "sync.py", "arr-mgmt.py")
        client = mock.Mock()
        client.get_host_config.return_value = {"bindAddress": "*"}
        client.list_downloadclients.return_value = [
            {
                "id": 1,
                "name": "T",
                "fields": [
                    {"name": "host", "value": "h"},
                    {"name": "password", "value": "********"},
                ],
            }
        ]
        client.list_rootfolders.return_value = [{"id": 1, "path": "/m"}]
        dc = {"name": "T", "host": "h", "usernameFile": self.file("u", "u")}
        dc["passwordFile"] = self.file("p", "p")
        config = {
            "radarr": {
                "baseUrl": "http://r",
                "apiKeyFile": self.file("k", "k"),
                "hostConfig": {"bindAddress": "*"},
                "downloadClients": [dc],
                "rootFolders": ["/m"],
            }
        }
        path = self.file("c.json", json.dumps(config))
        args = ["sync", "--config-file", path, "--dry-run"]
        with mock.patch.object(m["sync"], "ArrClient", return_value=client):
            self.assertEqual(_invoke(m["arr-mgmt"].cli, args).exit_code, 0)
            config["radarr"]["rootFolders"] = ["/m", "/n"]
            with open(path, "w") as f:
                json.dump(config, f)
            self.assertEqual(_invoke(m["arr-mgmt"].cli, args).exit_code, 10)
        client.update_downloadclient.assert_not_called()
        client.create_rootfolder.assert_not_called()

    def test_beszel_settings_and_webhook_are_previewed(self):
        m = load("beszel-mgmt", "auth.py", "constants.py", "client.py", "commands.py")
        client = m["client"].BeszelClient.__new__(m["client"].BeszelClient)
        client.changes = []
        client.user_id = "u1"
        client.list_systems = mock.Mock(return_value=[{"name": "a", "host": "h", "port": "1"}])
        hook = "https://discord.com/api/webhooks/1/tok"
        settings = {"chartTime": "12h", "webhooks": ["discord://tok@1"]}
        client.get_user_settings = mock.Mock(return_value={"id": "s", "settings": settings})
        client._api_call = mock.Mock()
        config = {
            "systems": [{"name": "a", "host": "h", "port": "1"}],
            "user_settings": {"chartTime": "12h"},
        }
        path = self.file("c.json", json.dumps(config))
        m["commands"].cmd_sync(path, True, hook, client)
        self.assertEqual(client.changes, [])

        config["user_settings"] = {"chartTime": "1w"}
        with open(path, "w") as f:
            json.dump(config, f)
        with self.assertRaises(SystemExit) as exit_:
            m["commands"].cmd_sync(path, True, hook + "x", client)
        self.assertEqual(exit_.exception.code, 10)
        self.assertEqual(len(client.changes), 2)
        client._api_call.assert_not_called()

    def test_nextdns(self):
        nd = load("nextdns-mgmt", "nextdns-mgmt.py")["nextdns-mgmt"]
        current = {
            "security": {"threatIntelligenceFeeds": True, "tlds": [{"id": "zip"}]},
            "privacy": {"blocklists": [{"id": "oisd", "name": "OISD", "entries": 5}]},
            "denylist": [{"id": "a.com", "active": True}, {"id": "zip", "active": True}],
            "rewrites": [{"id": "r1", "name": "x.lan", "content": "1.2.3.4"}],
            "settings": {"logs": {"enabled": True, "retention": 7}},
        }
        profile = {
            "security": {"threatIntelligenceFeeds": True},
            "privacy": {"blocklists": [{"id": "oisd", "name": "OISD"}]},
            "denylist": [
                {"id": "a.com", "active": True},
                {"id": "b.com", "active": False},
                {"id": "zip", "active": True},
            ],
            "rewrites": [{"name": "x.lan", "content": "1.2.3.4"}],
            "settings": {"logs": {"enabled": True}},
        }
        self.assertEqual(nd.plan_profile(current, profile), [])
        changed = json.loads(json.dumps(profile))
        changed["security"]["threatIntelligenceFeeds"] = False
        changed["denylist"] = [{"id": "a.com"}, {"id": "c.com"}, {"id": "mov"}]
        self.assertEqual(
            nd.plan_profile(current, changed),
            ["  Would update security", "  Would sync denylist: +['c.com', 'mov'] -['zip']"],
        )

        client = mock.Mock()
        client.get_profile.return_value = {"data": current}
        path = self.file("p.json", json.dumps({"data": profile}))
        args = ["update", "--profile-file", path, "--dry-run"]
        args += ["--api-key-file", self.file("k", "key"), "--profile-id-file", self.file("i", "x")]
        with mock.patch.object(nd, "NextDNSClient", return_value=client):
            self.assertEqual(_invoke(nd.cli, args).exit_code, 0)
            with open(path, "w") as f:
                json.dump({"data": changed}, f)
            self.assertEqual(_invoke(nd.cli, args).exit_code, 10)
        client._api_call.assert_not_called()

    def test_nextdns_update_syncs_tlds_as_denylist_entries(self):
        nd = load("nextdns-mgmt", "nextdns-mgmt.py")["nextdns-mgmt"]
        profile = {
            "security": {"typosquatting": True},
            "denylist": [{"id": "a.com", "active": True}, {"id": "ru", "active": True}],
        }
        client = mock.Mock()
        client._api_call.return_value = {"data": [{"id": "a.com"}, {"id": "zip"}]}
        path = self.file("p.json", json.dumps({"data": profile}))
        args = ["update", "--profile-file", path]
        args += ["--api-key-file", self.file("k", "key"), "--profile-id-file", self.file("i", "x")]
        with mock.patch.object(nd, "NextDNSClient", return_value=client):
            self.assertEqual(_invoke(nd.cli, args).exit_code, 0)
        calls = [c.args + tuple(c.kwargs.values()) for c in client._api_call.call_args_list]
        self.assertIn(("PATCH", "/profiles/x/security", {"typosquatting": True}), calls)
        self.assertIn(("POST", "/profiles/x/denylist", {"id": "ru", "active": True}), calls)
        self.assertIn(("DELETE", "/profiles/x/denylist/zip"), calls)
        self.assertNotIn("PATCH", [c[0] for c in calls if c[1] == "/profiles/x"])

    def test_nextdns_update_reactivates_inactive_denylist_entry(self):
        nd = load("nextdns-mgmt", "nextdns-mgmt.py")["nextdns-mgmt"]
        profile = {"denylist": [{"id": "ru", "active": True}]}
        client = mock.Mock()
        client._api_call.return_value = {"data": [{"id": "ru", "active": False}]}
        path = self.file("p.json", json.dumps({"data": profile}))
        args = ["update", "--profile-file", path]
        args += ["--api-key-file", self.file("k", "key"), "--profile-id-file", self.file("i", "x")]
        with mock.patch.object(nd, "NextDNSClient", return_value=client):
            self.assertEqual(_invoke(nd.cli, args).exit_code, 0)
        calls = [c.args + tuple(c.kwargs.values()) for c in client._api_call.call_args_list]
        self.assertIn(("PATCH", "/profiles/x/denylist/ru", {"active": True}), calls)
        self.assertNotIn("DELETE", [c[0] for c in calls])
        current = {"denylist": [{"id": "ru", "active": False}]}
        self.assertEqual(
            nd.plan_profile(current, profile), ["  Would activate in denylist: ['ru']"]
        )

    def test_nextdns_rejects_empty_security_tlds(self):
        nd = load("nextdns-mgmt", "nextdns-mgmt.py")["nextdns-mgmt"]
        for tlds in ([], None):
            with self.subTest(tlds=tlds):
                with self.assertRaises(ValueError):
                    nd.check_no_security_tlds({"security": {"tlds": tlds}})

    def test_nextdns_rejects_security_tlds(self):
        nd = load("nextdns-mgmt", "nextdns-mgmt.py")["nextdns-mgmt"]
        profile = {"security": {"tlds": [{"id": "zip"}]}, "denylist": []}
        path = self.file("p.json", json.dumps({"data": profile}))
        base = ["update", "--profile-file", path]
        base += ["--api-key-file", self.file("k", "key"), "--profile-id-file", self.file("i", "x")]
        client = mock.Mock()
        with mock.patch.object(nd, "NextDNSClient", return_value=client):
            for args in (base, base + ["--dry-run"]):
                result = _invoke(nd.cli, args)
                self.assertEqual(result.exit_code, 1)
                self.assertIn("add ['zip'] to the full denylist", result.output)
        client._api_call.assert_not_called()
        client.get_profile.assert_not_called()

    def test_nextdns_export_drops_security_tlds(self):
        nd = load("nextdns-mgmt", "nextdns-mgmt.py")["nextdns-mgmt"]
        client = nd.NextDNSClient.__new__(nd.NextDNSClient)
        data = {"security": {"dga": True, "tlds": [{"id": "zip"}]}, "denylist": [{"id": "zip"}]}
        with mock.patch.object(nd.NextDNSClient, "get_profile", return_value={"data": data}):
            exported = json.loads(client.export_profile_filtered("x"))["data"]
        self.assertEqual(exported["security"], {"dga": True})
        self.assertEqual(exported["denylist"], [{"id": "zip"}])

    def test_forgejo(self):
        fj = load("forgejo-mgmt", "forgejo-mgmt.py")["forgejo-mgmt"]
        client = mock.Mock()
        client.user_exists.return_value = True
        client.get_repo.return_value = {"description": "", "private": True}
        config = {
            "baseUrl": "http://f",
            "forgejoBin": "/bin/forgejo",
            "configFile": "/app.ini",
            "workPath": "/w",
            "users": [
                {
                    "username": "admin",
                    "admin": True,
                    "emailFile": self.file("e", "a@x"),
                    "passwordFile": self.file("p", "pw"),
                },
                {"username": "bob", "passwordFile": self.file("p2", "pw")},
            ],
            "repositories": [{"name": "home", "owner": "bob"}],
        }
        path = self.file("c.json", json.dumps(config))
        args = ["sync", "--config-file", path, "--dry-run"]
        with (
            mock.patch.object(fj, "wait_for_api"),
            mock.patch.object(fj, "ensure_admin_user") as admin,
            mock.patch.object(fj, "ensure_token", return_value="t"),
            mock.patch.object(fj, "ForgejoClient", return_value=client),
        ):
            self.assertEqual(_invoke(fj.cli, args).exit_code, 0)
            self.assertTrue(admin.call_args.args[-1])
            client.get_repo.return_value = None
            self.assertEqual(_invoke(fj.cli, args).exit_code, 10)
        client.create_repo_for_user.assert_not_called()
        client.create_user.assert_not_called()

    def test_forgejo_without_token_file_mints_without_pending(self):
        fj = load("forgejo-mgmt", "forgejo-mgmt.py")["forgejo-mgmt"]
        fj.CHANGES.clear()
        self.assertIsNone(fj.ensure_token("http://f", "admin", "pw", "", dry_run=True))
        self.assertEqual(fj.CHANGES, [])
        missing = os.path.join(self.tmp, "absent-token")
        self.assertIsNone(fj.ensure_token("http://f", "admin", "pw", missing, dry_run=True))
        self.assertEqual(fj.CHANGES, ["  CREATE: admin API token"])

    def test_forgejo_user_token_failure_does_not_stop_the_sync(self):
        fj = load("forgejo-mgmt", "forgejo-mgmt.py")["forgejo-mgmt"]
        client = mock.Mock()
        client.user_exists.return_value = True
        users = [
            {"username": "a", "passwordFile": self.file("p", "pw"), "tokenFile": f"{self.tmp}/ta"},
            {"username": "b", "passwordFile": self.file("p", "pw")},
        ]
        fj.FAILURES.clear()
        with mock.patch.object(fj, "rotate_token", side_effect=RuntimeError("HTTP 500")):
            fj.sync_users(client, users, "http://f")
        self.assertEqual(fj.FAILURES, ["a"])
        self.assertEqual(client.user_exists.call_count, 2)

    @unittest.skipIf(bcrypt is None, "bcrypt not installed")
    def test_syncthing(self):
        sync = load("syncthing-mgmt", "client.py", "utils.py", "sync.py")["sync"]
        client = FakeSyncthing(
            devices=[{"deviceID": "LOCAL", "name": "me"}, {"deviceID": "AAA", "name": "a"}],
            folders=[
                {
                    "id": "F",
                    "label": "F",
                    "path": "/f",
                    "devices": [{"deviceID": "LOCAL"}, {"deviceID": "AAA"}],
                }
            ],
        )
        config = {
            "localDeviceName": "me",
            "devices": {"me": "LOCAL", "a": "AAA"},
            "folders": {"F": {"path": "/f", "label": "F", "devices": ["a"]}},
        }
        path = self.file("c.json", json.dumps(config))
        with mock.patch.object(sync, "get_client", return_value=client):
            sync.cmd_sync("http://s", None, "/x", path, dry_run=True)
            config["folders"]["F"]["path"] = "/g"
            with open(path, "w") as f:
                json.dump(config, f)
            with self.assertRaises(SystemExit) as exit_:
                sync.cmd_sync("http://s", None, "/x", path, dry_run=True)
        self.assertEqual(exit_.exception.code, 10)
        self.assertEqual(client.calls, [])

    def test_forgejo_create_token_is_previewed_until_it_exists(self):
        fj = load("forgejo-mgmt", "forgejo-mgmt.py")["forgejo-mgmt"]
        client = mock.Mock()
        client.user_exists.return_value = True
        user = {"username": "a", "passwordFile": self.file("p", "pw"), "createToken": True}
        fj.CHANGES.clear()
        with (
            mock.patch.object(fj, "has_token", return_value=False),
            mock.patch.object(fj, "create_user_token") as create,
        ):
            fj.sync_users(client, [user], "http://f", dry_run=True)
            create.assert_not_called()
            self.assertEqual(fj.CHANGES, ["  CREATE: token for a"])
        fj.CHANGES.clear()
        with (
            mock.patch.object(fj, "has_token", return_value=True),
            mock.patch.object(fj, "create_user_token") as create,
        ):
            fj.sync_users(client, [user], "http://f")
            create.assert_not_called()
        self.assertEqual(fj.CHANGES, [])

    @unittest.skipIf(bcrypt is None, "bcrypt not installed")
    def test_syncthing_restarts_only_after_changes(self):
        sync = load("syncthing-mgmt", "client.py", "utils.py", "sync.py")["sync"]
        client = FakeSyncthing(devices=[{"deviceID": "LOCAL", "name": "me"}])
        path = self.file("c.json", json.dumps({"devices": {"me": "LOCAL"}}))
        with mock.patch.object(sync, "get_client", return_value=client):
            sync.cmd_sync("http://s", None, "/x", path, restart=True)
            self.assertEqual(client.calls, [])
            with open(path, "w") as f:
                json.dump({"devices": {"me": "LOCAL", "b": "BBB"}}, f)
            sync.cmd_sync("http://s", None, "/x", path, restart=True)
        self.assertEqual([c[0] for c in client.calls], ["add_device", "restart_syncthing"])

    @unittest.skipIf(bcrypt is None, "bcrypt not installed")
    def test_syncthing_registry_without_devices_keeps_peers(self):
        sync = load("syncthing-mgmt", "client.py", "utils.py", "sync.py")["sync"]
        registry = self.file("devices.json", json.dumps({"a": "AAA"}))
        out = sync.resolve_config(
            {"deviceDefinitionsFile": registry, "folders": {"F": {"path": "/f", "devices": ["a"]}}}
        )
        self.assertNotIn("devices", out)
        self.assertEqual(out["deviceNames"], {"a": "AAA"})


if __name__ == "__main__":
    unittest.main()
