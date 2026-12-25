import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import unittest
from unittest import mock

import trash_fake

from tools import cli, mgmt, selection
from tools import diff as diff_mod
from tools.config import null_section_errors

setUpModule = trash_fake.start
tearDownModule = trash_fake.stop

# Records argv and the --config-file payload, sleeps $FAKE_SLEEP_<SERVICE> (0), prints a
# line, exits $FAKE_EXIT_<SERVICE> (0); a --dry-run exits $FAKE_DRY_EXIT_<SERVICE> if set.
FAKE = """#!{python}
import json, os, sys, time
argv = sys.argv[1:]
payload = None
if "--config-file" in argv:
    path = argv[argv.index("--config-file") + 1]
    payload = json.load(open(path))
    payload_mode = oct(os.stat(path).st_mode & 0o777)
else:
    payload_mode = None
name = os.path.basename(sys.argv[0])
with open(os.path.join(os.environ["FAKE_LOG"], name + ".jsonl"), "a") as f:
    f.write(json.dumps({{"argv": argv, "payload": payload, "mode": payload_mode}}) + "\\n")
time.sleep(float(os.environ.get("FAKE_SLEEP_" + name.split("-")[0].upper(), "0")))
print(f"  UPDATE: something in {{name}}")
svc = name.split("-")[0].upper()
if "--dry-run" in argv and "FAKE_DRY_EXIT_" + svc in os.environ:
    sys.exit(int(os.environ["FAKE_DRY_EXIT_" + svc]))
sys.exit(int(os.environ.get("FAKE_EXIT_" + svc, "0")))
"""

SERVICES = ("arr", "beszel", "forgejo", "jellyfin", "nextdns", "syncthing")


def server_config():
    """The shape a server's machine file uses (values made up)."""
    return {
        "arr": {
            "radarr": {
                "baseUrl": "http://127.0.0.1:7878",
                "apiKeyFile": "/s/radarr",
                "bindAddress": "*",
                "downloadClients": [
                    {
                        "name": "Transmission",
                        "host": "127.0.0.1",
                        "usernameFile": "/s/tu",
                        "passwordFile": "/s/tp",
                        "category": "radarr",
                    }
                ],
                "rootFolders": ["/media/Movies"],
            },
            "prowlarr": {
                "baseUrl": "http://127.0.0.1:9696",
                "apiKeyFile": "/s/prowlarr",
                "indexers": [{"name": "X", "definitionName": "x", "usernameFile": "/s/xu"}],
                "applications": [{"name": "Radarr", "baseUrl": "u", "apiKeyFile": "/s/radarr"}],
            },
        },
        "beszel": {
            "baseUrl": "https://beszel.@DOMAIN@",
            "baseUrlFiles": {"DOMAIN": "/s/domain"},
            "emailFile": "/s/email",
            "passwordFile": "/s/password",
            "discordWebhookFile": "/s/hook",
            "userSettings": {"chartTime": "12h"},
            "systems": [{"name": "server", "host": "127.0.0.1", "port": 45876}],
        },
        "forgejo": {
            "baseUrl": "http://127.0.0.1:3300",
            "forgejoBin": "/opt/homebrew/bin/forgejo",
            "configFile": "/r/app.ini",
            "workPath": "~/forgejo",
            "tokenFile": "~/forgejo/mgmt-token",
            "users": [
                {
                    "usernameFile": "/s/u",
                    "admin": True,
                    "emailFile": "/s/e",
                    "passwordFile": "/s/p",
                },
                {"usernameFile": "/s/u2", "passwordFile": "/s/p2", "tokenFile": "tok"},
            ],
            "repositories": [{"name": "home", "ownerFile": "/s/u2"}],
        },
        "jellyfin": {
            "baseUrl": "http://127.0.0.1:8096",
            "apiKeyFile": "/s/jellyfin",
            "bindAddress": "0.0.0.0",
            "libraries": [
                {
                    "name": "Movies",
                    "type": "movies",
                    "paths": ["/media/Movies"],
                    "enableRealtimeMonitor": True,
                    "automaticRefreshIntervalDays": 7,
                },
                {"name": "Shows", "type": "tvshows", "paths": ["/media/TV"]},
            ],
        },
        "nextdns": {
            "profiles": {
                "pro": {
                    "profileFile": "templates/nextdns-profile.json",
                    "apiKeyFile": "/s/nextdns",
                    "profileIdFile": "/s/pro-id",
                    "vars": {"serverIp": "192.0.2.10"},
                    "varsFiles": {"externalDomain": "/s/domain"},
                },
                "laptop": {
                    "profileFile": "templates/nextdns-profile.json",
                    "apiKeyFile": "/s/nextdns",
                },
            }
        },
        "syncthing": {
            "baseUrl": "http://127.0.0.1:8384",
            "configDir": "~/Library/Application Support/Syncthing",
            "localDeviceName": "server",
            "deviceDefinitionsFile": "/s/devices",
            "devices": ["server", "laptop"],
            "folders": {"Notes": {"path": "~/Notes", "devices": ["server", "laptop"]}},
            "restart": False,
        },
    }


class PlanTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home)
        patcher = mock.patch.dict(os.environ, {"HOME": self.home})
        patcher.start()
        self.addCleanup(patcher.stop)

    def jobs(self, config):
        jobs, errors = mgmt.plan(config, "/cfg")
        self.assertEqual(errors, [])
        return {j.label: j for j in jobs}

    def test_server_shape_maps_onto_each_package(self):
        jobs = self.jobs(server_config())
        self.assertEqual(
            sorted(jobs),
            ["arr", "beszel", "forgejo", "jellyfin", "nextdns laptop", "nextdns pro", "syncthing"],
        )

        arr = jobs["arr"].payload
        self.assertEqual(jobs["arr"].argv, ["sync"])
        self.assertEqual(arr["radarr"]["hostConfig"], {"bindAddress": "*"})
        self.assertNotIn("bindAddress", arr["radarr"])
        self.assertEqual(arr["radarr"]["downloadClients"][0]["passwordFile"], "/s/tp")
        self.assertEqual(arr["prowlarr"]["baseUrl"], "http://127.0.0.1:9696")

        beszel = jobs["beszel"].payload
        self.assertEqual(beszel["base_url"], "https://beszel.@DOMAIN@")
        self.assertEqual(beszel["base_url_files"], {"DOMAIN": "/s/domain"})
        self.assertEqual(beszel["email_file"], "/s/email")
        self.assertEqual(beszel["discord_webhook_file"], "/s/hook")
        self.assertEqual(beszel["user_settings"], {"chartTime": "12h"})
        self.assertEqual(beszel["systems"][0]["port"], "45876")

        forgejo = jobs["forgejo"]
        self.assertEqual(forgejo.payload["workPath"], f"{self.home}/forgejo")
        self.assertEqual(forgejo.payload["tokenFile"], f"{self.home}/forgejo/mgmt-token")
        self.assertEqual(forgejo.payload["users"][1]["tokenFile"], "/cfg/tok")
        self.assertEqual(forgejo.payload["forgejoBin"], "/opt/homebrew/bin/forgejo")

        jf = jobs["jellyfin"].payload
        self.assertEqual(jf["networkConfig"], {"localNetworkAddresses": ["0.0.0.0"]})
        self.assertEqual(
            jf["libraries"][0],
            {
                "name": "Movies",
                "type": "movies",
                "paths": ["/media/Movies"],
                "libraryOptions": {
                    "enableRealtimeMonitor": True,
                    "automaticRefreshIntervalDays": 7,
                },
            },
        )
        self.assertNotIn("libraryOptions", jf["libraries"][1])

        pro = jobs["nextdns pro"]
        self.assertIsNone(pro.payload)
        self.assertEqual(
            pro.argv,
            ["update", "--name", "pro", "--profile-file", "/cfg/templates/nextdns-profile.json"]
            + ["--api-key-file", "/s/nextdns", "--profile-id-file", "/s/pro-id"]
            + ["--var", "serverIp=192.0.2.10", "--var-file", "externalDomain=/s/domain"],
        )
        self.assertNotIn("--profile-id-file", jobs["nextdns laptop"].argv)

        st = jobs["syncthing"]
        self.assertEqual(
            st.argv,
            ["declarative", "--base-url", "http://127.0.0.1:8384", "--config-xml"]
            + [f"{self.home}/Library/Application Support/Syncthing/config.xml"],
        )
        self.assertEqual(st.payload["deviceDefinitionsFile"], "/s/devices")
        self.assertEqual(st.payload["devices"], ["server", "laptop"])
        self.assertEqual(st.payload["folders"]["Notes"]["path"], "~/Notes")

    def test_syncthing_restart_flag(self):
        config = {"syncthing": {"baseUrl": "u", "configDir": "/st", "restart": True}}
        self.assertIn("--restart", self.jobs(config)["syncthing"].argv)

    def test_errors_hold_only_their_service(self):
        config = {
            "jellyfin": {"apiKey": "inline"},
            "beszel": {"baseUrl": "u", "systems": [], "typo": 1},
            "bogus": {},
            "arr": None,
            "syncthing": {"baseUrl": "u", "configDir": "/st"},
        }
        jobs, errors = mgmt.plan(config, "/cfg")
        self.assertEqual([j.label for j in jobs], ["syncthing"])
        self.assertEqual(
            dict(errors),
            {
                "jellyfin": "jellyfin: inline secret 'apiKey' is not allowed; use apiKeyFile",
                "beszel": "beszel: unknown key(s) typo",
                "bogus": "unknown service 'bogus'",
            },
        )

    def test_nested_inline_secret_is_rejected(self):
        config = {"arr": {"prowlarr": {"applications": [{"name": "R", "apiKey": "k"}]}}}
        _, errors = mgmt.plan(config, "/cfg")
        self.assertIn("arr.prowlarr.applications[0]: inline secret 'apiKey'", errors[0][1])

    def test_required_keys(self):
        for config, msg in (
            ({"beszel": {"baseUrl": "u"}}, "beszel: baseUrl and systems are required"),
            ({"syncthing": {"baseUrl": "u"}}, "syncthing.configDir is required"),
            ({"syncthing": {"baseUrl": "u", "configDir": ""}}, "syncthing.configDir is required"),
            ({"nextdns": {"profiles": {"p": {}}}}, "nextdns.profiles.p.profileFile is required"),
            (
                {"nextdns": {"profiles": {"p": {"profileFile": ""}}}},
                "nextdns.profiles.p.profileFile is required",
            ),
        ):
            with self.subTest(msg):
                _, errors = mgmt.plan(config, "/cfg")
                self.assertIn(msg, errors[0][1])

    def test_empty_optional_file_paths_stay_empty(self):
        config = {
            "nextdns": {
                "profiles": {"p": {"profileFile": "p.json", "apiKeyFile": "", "profileIdFile": ""}}
            },
            "jellyfin": {"baseUrl": "u", "apiKeyFile": ""},
            "beszel": {"baseUrl": "u", "systems": [], "discordWebhookFile": ""},
        }
        jobs = self.jobs(config)
        self.assertEqual(
            jobs["nextdns p"].argv, ["update", "--name", "p", "--profile-file", "/cfg/p.json"]
        )
        self.assertNotIn("apiKeyFile", jobs["jellyfin"].payload)
        self.assertNotIn("discord_webhook_file", jobs["beszel"].payload)

    def test_arr_null_fields_are_unmanaged(self):
        config = {
            "arr": {
                "radarr": {
                    "baseUrl": "r",
                    "apiKeyFile": "/s/radarr",
                    "bindAddress": None,
                    "downloadClients": None,
                    "rootFolders": None,
                },
                "prowlarr": {
                    "baseUrl": "p",
                    "apiKeyFile": "/s/prowlarr",
                    "indexers": None,
                    "applications": [],
                },
            }
        }
        arr = self.jobs(config)["arr"].payload
        self.assertEqual(arr["radarr"], {"apiKeyFile": "/s/radarr", "baseUrl": "r"})
        self.assertEqual(
            arr["prowlarr"], {"apiKeyFile": "/s/prowlarr", "baseUrl": "p", "applications": []}
        )

    def test_missing_base_url_or_forgejo_bin_is_an_error(self):
        for config, msg in (
            ({"arr": {"lidarr": {"apiKeyFile": "/s/l"}}}, "arr.lidarr.baseUrl is required"),
            ({"arr": {"radarr": {"baseUrl": None}}}, "arr.radarr.baseUrl is required"),
            ({"jellyfin": {"baseUrl": None}}, "jellyfin.baseUrl is required"),
            ({"syncthing": {"configDir": "/st"}}, "syncthing.baseUrl is required"),
            (
                {"forgejo": {"forgejoBin": "/bin/forgejo"}},
                "forgejo: baseUrl and forgejoBin are required",
            ),
            ({"forgejo": {"baseUrl": "u"}}, "forgejo: baseUrl and forgejoBin are required"),
        ):
            with self.subTest(msg):
                jobs, errors = mgmt.plan(config, "/cfg")
                self.assertEqual(jobs, [])
                self.assertIn(msg, errors[0][1])

    def test_only_selected_service_is_marked_and_checked(self):
        config = {
            "jellyfin": {"baseUrl": "u", "onlySelected": True},
            "syncthing": {"baseUrl": "u", "configDir": "/st", "onlySelected": False},
        }
        jobs, errors = mgmt.plan(config, "/cfg")
        self.assertEqual(
            [(j.service, j.only_selected) for j in jobs], [("jellyfin", True), ("syncthing", False)]
        )
        self.assertEqual(errors, [])
        for raw, msg in (
            ({"apiKey": "x", "onlySelected": True}, "inline secret"),
            ({"baseUrl": "u", "onlySelected": "yes"}, "jellyfin.onlySelected must be"),
        ):
            with self.subTest(msg):
                jobs, errors = mgmt.plan({"jellyfin": raw}, "/cfg")
                self.assertEqual(jobs, [])
                self.assertIn(msg, errors[0][1])

    def test_malformed_section(self):
        self.assertEqual(mgmt.plan(["x"], "/cfg"), ([], [("mgmt", "mgmt must be a mapping")]))

    def test_has_work(self):
        self.assertFalse(mgmt.has_work(None))
        self.assertFalse(mgmt.has_work({}))
        self.assertFalse(mgmt.has_work({"arr": None}))
        self.assertTrue(mgmt.has_work({"arr": {}}))
        self.assertTrue(mgmt.has_work(["x"]))
        for malformed in ([], False, "", 0):
            self.assertTrue(mgmt.has_work(malformed), malformed)

    def test_non_mapping_nextdns_profiles_is_an_error(self):
        for profiles in ([], "", False, None):
            with self.subTest(profiles=profiles):
                jobs, errors = mgmt.plan({"nextdns": {"profiles": profiles}}, "/cfg")
                self.assertEqual(jobs, [])
                self.assertIn("nextdns.profiles must be a mapping", errors[0][1])
        self.assertEqual(mgmt.plan({"nextdns": {}}, "/cfg"), ([], []))

    def test_fingerprint_takes_mixed_key_types(self):
        job = mgmt.Job("syncthing", "syncthing", ["declarative"], {"folders": {1: "a", "b": 2}})
        self.assertEqual(len(job.fingerprint()), 64)


class RunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.bin = os.path.join(self.tmp, "bin")
        self.log = os.path.join(self.tmp, "log")
        self.tmpdir = os.path.join(self.tmp, "tmp")
        for d in (self.bin, self.log, self.tmpdir, os.path.join(self.tmp, "home")):
            os.makedirs(d)
        for service in SERVICES:
            path = os.path.join(self.bin, f"{service}-mgmt")
            with open(path, "w") as f:
                f.write(FAKE.format(python=sys.executable))
            os.chmod(path, stat.S_IRWXU)
        env = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "FAKE_LOG": self.log,
            "HOME": os.path.join(self.tmp, "home"),
            "TMPDIR": self.tmpdir,
            "XDG_CONFIG_HOME": os.path.join(self.tmp, "home", ".config"),
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        tempfile.tempdir = None
        self.addCleanup(setattr, tempfile, "tempdir", None)

    def calls(self, service):
        path = os.path.join(self.log, f"{service}-mgmt.jsonl")
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return [json.loads(line) for line in f]

    def test_deploy_runs_each_package_and_cleans_up(self):
        state = {"mgmt": {"arr": "old"}}
        self.assertTrue(mgmt.install_mgmt(server_config(), "/cfg", state))
        self.assertEqual(
            list(state["mgmt"]),
            ["arr", "beszel", "forgejo", "jellyfin", "nextdns pro", "nextdns laptop", "syncthing"],
        )
        arr = self.calls("arr")
        self.assertEqual(len(arr), 1)
        self.assertEqual(arr[0]["argv"][:2], ["sync", "--config-file"])
        self.assertNotIn("--dry-run", arr[0]["argv"])
        self.assertEqual(arr[0]["mode"], "0o600")
        self.assertEqual(arr[0]["payload"]["radarr"]["apiKeyFile"], "/s/radarr")
        self.assertEqual(len(self.calls("nextdns")), 2)
        self.assertEqual(os.listdir(self.tmpdir), [])

    def test_one_failure_does_not_stop_the_others(self):
        with mock.patch.dict(os.environ, {"FAKE_EXIT_BESZEL": "3"}):
            with mock.patch("tools.mgmt.log") as log:
                self.assertFalse(mgmt.install_mgmt(server_config(), "/cfg", {}))
        logged = " ".join(str(c.args[0]) for c in log.call_args_list)
        self.assertIn("beszel: beszel-mgmt failed (exit 3)", logged)
        for service in SERVICES:
            self.assertTrue(self.calls(service), service)

    def test_concurrent_jobs_print_grouped_in_config_order(self):
        config = {
            "jellyfin": {"baseUrl": "u"},
            "syncthing": {"baseUrl": "u", "configDir": "/st"},
            "beszel": {"baseUrl": "u", "systems": []},
        }
        env = {"TOOLS_JOBS": "3", "FAKE_SLEEP_JELLYFIN": "0.3", "FAKE_EXIT_SYNCTHING": "2"}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
            self.assertFalse(mgmt.install_mgmt(config, "/cfg", {}))
        lines = [re.sub(r"\033\[\d+m", "", line) for line in out.getvalue().splitlines()]
        self.assertEqual(
            lines[:7],
            [
                "mgmt: jellyfin",
                "  UPDATE: something in jellyfin-mgmt",
                "mgmt: syncthing",
                "  UPDATE: something in syncthing-mgmt",
                "mgmt: syncthing: syncthing-mgmt failed (exit 2)",
                "mgmt: beszel",
                "  UPDATE: something in beszel-mgmt",
            ],
        )
        for service in ("jellyfin", "syncthing", "beszel"):
            self.assertEqual(len(self.calls(service)), 1, service)

    def test_config_error_fails_but_others_run(self):
        config = {"jellyfin": {"apiKey": "x"}, "syncthing": {"baseUrl": "u", "configDir": "/st"}}
        with mock.patch("tools.mgmt.log"):
            self.assertFalse(mgmt.install_mgmt(config, "/cfg", {}))
        self.assertEqual(self.calls("jellyfin"), [])
        self.assertEqual(len(self.calls("syncthing")), 1)

    def test_missing_binary_fails(self):
        os.remove(os.path.join(self.bin, "jellyfin-mgmt"))
        with (
            mock.patch("tools.mgmt.log") as log,
            mock.patch.object(sys, "argv", [os.path.join(self.tmp, "nowhere", "tools")]),
        ):
            self.assertFalse(
                mgmt.install_mgmt({"jellyfin": {"baseUrl": "u", "apiKeyFile": "/k"}}, "/c", {})
            )
        logged = " ".join(str(c.args[0]) for c in log.call_args_list)
        self.assertIn("jellyfin-mgmt not found", logged)
        self.assertEqual(os.listdir(self.tmpdir), [])

    def test_binary_next_to_tools_when_not_on_path(self):
        with (
            mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}),
            mock.patch.object(sys, "argv", [os.path.join(self.bin, "tools")]),
        ):
            self.assertEqual(mgmt.binary("arr"), os.path.join(self.bin, "arr-mgmt"))
            self.assertTrue(mgmt.install_mgmt({"arr": {"radarr": {"baseUrl": "u"}}}, "/c", {}))
        self.assertEqual(len(self.calls("arr")), 1)

    def test_diff_shows_only_pending_services(self):
        pending = {"FAKE_EXIT_JELLYFIN": "10", "FAKE_EXIT_FORGEJO": "10"}
        with mock.patch.dict(os.environ, pending):
            rows = dict(mgmt.diff_mgmt(server_config(), "/cfg", {}))
        self.assertEqual(
            rows,
            {
                "jellyfin": ["      UPDATE: something in jellyfin-mgmt"],
                "forgejo": ["      UPDATE: something in forgejo-mgmt"],
                "arr": ["    ~ run (a *File it names cannot be read)"],
            },
        )
        for service in SERVICES:
            calls = self.calls(service)
            self.assertTrue(calls, service)
            for call in calls:
                self.assertEqual(call["argv"][-1], "--dry-run", service)
        self.assertEqual(os.listdir(self.tmpdir), [])

    def test_diff_reports_failures(self):
        with mock.patch.dict(os.environ, {"FAKE_EXIT_JELLYFIN": "1"}):
            rows = dict(mgmt.diff_mgmt({"jellyfin": {"baseUrl": "u"}, "bogus": {}}, "/cfg", {}))
        self.assertEqual(rows["jellyfin"][-1], "    ! jellyfin-mgmt dry-run failed (exit 1)")
        self.assertEqual(rows["bogus"], ["    ! unknown service 'bogus'"])

    def test_show_diff_is_clean_when_packages_converged(self):
        config = {"stateFile": f"{self.tmp}/state.json", "mgmt": {"jellyfin": {"baseUrl": "u"}}}
        with mock.patch.object(diff_mod, "log") as log:
            self.assertTrue(diff_mod.show_diff(config, self.tmp, ("mgmt",)))
        self.assertNotIn("mgmt:", [c.args[0] for c in log.call_args_list])
        with mock.patch.dict(os.environ, {"FAKE_EXIT_JELLYFIN": "10"}):
            self.assertFalse(diff_mod.show_diff(config, self.tmp, ("mgmt",)))
        self.assertEqual(len(self.calls("jellyfin")), 2)

    def test_payload_write_failure_holds_only_that_service(self):
        real = mgmt.tempfile.mkstemp

        def mkstemp(prefix="", suffix=""):
            if prefix.startswith("jellyfin"):
                raise OSError(28, "No space left on device")
            return real(prefix=prefix, suffix=suffix)

        config = {"jellyfin": {"baseUrl": "u"}, "syncthing": {"baseUrl": "u", "configDir": "/st"}}
        with mock.patch.object(mgmt.tempfile, "mkstemp", side_effect=mkstemp):
            with mock.patch("tools.mgmt.log") as log:
                self.assertFalse(mgmt.install_mgmt(config, "/cfg", {}))
        logged = " ".join(str(c.args[0]) for c in log.call_args_list)
        self.assertIn("jellyfin-mgmt: No space left on device", logged)
        self.assertEqual(len(self.calls("syncthing")), 1)


class StateTest(unittest.TestCase):
    setUp = RunTest.setUp
    calls = RunTest.calls

    def install(self, config, state):
        with mock.patch("tools.mgmt.log") as log:
            ok = mgmt.install_mgmt(config, "/cfg", state)
        return ok, " ".join(str(c.args[0]) for c in log.call_args_list)

    def test_records_a_fingerprint_per_service_and_profile(self):
        state = {}
        self.install(server_config(), state)
        applied = state["mgmt"]
        self.assertEqual(len({*applied.values()}), 7)
        config = server_config()
        config["nextdns"]["profiles"]["laptop"]["vars"] = {"x": "changed"}
        before = dict(applied)
        self.install(config, state)
        changed = {k for k, v in state["mgmt"].items() if before[k] != v}
        self.assertEqual(changed, {"nextdns laptop"})

    def runs(self, service):
        """(dry runs, real runs) of a service's package."""
        calls = self.calls(service)
        dry = sum("--dry-run" in c["argv"] for c in calls)
        return dry, len(calls) - dry

    def test_recorded_converged_job_is_skipped(self):
        config = {
            "jellyfin": {"baseUrl": "u"},
            "nextdns": {"profiles": {"p": {"profileFile": "/f"}}},
        }
        state = {}
        self.assertTrue(self.install(config, state)[0])
        self.assertEqual((self.runs("jellyfin"), self.runs("nextdns")), ((0, 1), (0, 1)))
        self.assertTrue(self.install(config, state)[0])
        self.assertEqual((self.runs("jellyfin"), self.runs("nextdns")), ((1, 1), (1, 1)))
        self.assertEqual(set(state["mgmt"]), {"jellyfin", "nextdns p"})

    def test_pending_or_failed_dry_run_runs_the_job(self):
        config = {"jellyfin": {"baseUrl": "u"}, "beszel": {"baseUrl": "u", "systems": []}}
        state = {}
        self.install(config, state)
        env = {"FAKE_DRY_EXIT_JELLYFIN": "10", "FAKE_DRY_EXIT_BESZEL": "3"}
        with mock.patch.dict(os.environ, env):
            self.assertTrue(self.install(config, state)[0])
        self.assertEqual((self.runs("jellyfin"), self.runs("beszel")), ((1, 2), (1, 2)))

    def test_changed_input_runs_without_a_dry_run(self):
        state = {}
        self.install({"jellyfin": {"baseUrl": "u"}}, state)
        self.install({"jellyfin": {"baseUrl": "v"}}, state)
        self.assertEqual(self.runs("jellyfin"), (0, 2))

    def arr_config(self, password="pw"):
        secrets_dir = os.path.join(self.tmp, "secrets")
        os.makedirs(secrets_dir, exist_ok=True)
        for name, value in (("radarr", "key"), ("tp", password)):
            with open(os.path.join(secrets_dir, name), "w") as f:
                f.write(value)
        radarr = {
            "baseUrl": "u",
            "apiKeyFile": "secrets/radarr",
            "downloadClients": [{"name": "t", "passwordFile": "secrets/tp"}],
        }
        return {"arr": {"radarr": radarr}, "jellyfin": {"baseUrl": "u"}}

    def install_at(self, config, state, update=False):
        with mock.patch("tools.mgmt.log"):
            return mgmt.install_mgmt(config, self.tmp, state, update=update)

    def test_hashed_service_skips_unchanged_input_without_a_dry_run(self):
        config, state = self.arr_config(), {}
        self.assertEqual(
            dict(mgmt.diff_mgmt(config, self.tmp, state))["arr"],
            ["    ~ run (not applied yet)"],
        )
        self.assertTrue(self.install_at(config, state))
        salt, record = state[mgmt.SALT_KEY], state["mgmt"]["arr"]
        self.assertEqual(len(bytes.fromhex(salt)), 32)
        self.assertNotEqual(record, mgmt.plan(config, self.tmp)[0][0].fingerprint())
        self.assertTrue(self.install_at(config, state))
        self.assertEqual(self.runs("arr"), (1, 1))  # the dry run is the first diff's
        self.assertEqual(mgmt.diff_mgmt(config, self.tmp, state), [])
        self.assertEqual(self.runs("arr"), (1, 1))
        self.assertEqual((state[mgmt.SALT_KEY], state["mgmt"]["arr"]), (salt, record))
        self.assertEqual(
            mgmt.diff_mgmt(config, self.tmp, state, update=True),
            [(s, ["    ~ run again (--update)"]) for s in ("arr", "jellyfin")],
        )
        self.assertTrue(self.install_at(config, state, update=True))
        self.assertEqual(self.runs("arr"), (2, 2))

    def test_changed_secret_file_reruns_and_rerecords(self):
        state = {}
        self.install_at(self.arr_config(), state)
        record = state["mgmt"]["arr"]
        config = self.arr_config(password="rotated")
        self.assertEqual(
            dict(mgmt.diff_mgmt(config, self.tmp, state))["arr"],
            ["    ~ run (input changed since last apply)"],
        )
        self.install_at(config, state)
        self.assertEqual(self.runs("arr")[1], 2)
        self.assertNotEqual(state["mgmt"]["arr"], record)

    def test_hashed_record_holds_no_plain_or_unsalted_secret(self):
        state = {}
        self.install_at(self.arr_config(password="hunter2"), state)
        dumped = json.dumps(state)
        self.assertNotIn("hunter2", dumped)
        for secret in (b"hunter2", b"key"):
            self.assertNotIn(hashlib.sha256(secret).hexdigest(), dumped)
        other = {}
        self.install_at(self.arr_config(password="hunter2"), other)
        self.assertNotEqual(other["mgmt"]["arr"], state["mgmt"]["arr"])

    def test_hashed_service_failure_or_unreadable_file_records_nothing_to_skip(self):
        config, state = self.arr_config(), {}
        with mock.patch.dict(os.environ, {"FAKE_EXIT_ARR": "1"}):
            self.assertFalse(self.install_at(config, state))
        self.assertNotIn("arr", state.get("mgmt", {}))
        os.remove(os.path.join(self.tmp, "secrets", "tp"))
        self.assertTrue(self.install_at(config, state))
        self.assertTrue(self.install_at(config, state))
        self.assertEqual(self.runs("arr"), (0, 3))

    def test_failed_hashed_run_drops_its_record(self):
        config, state = self.arr_config(), {}
        self.install_at(config, state)
        with mock.patch.dict(os.environ, {"FAKE_EXIT_ARR": "1"}):
            self.assertFalse(self.install_at(self.arr_config(password="b"), state))
        self.assertNotIn("arr", state.get("mgmt", {}))
        self.install_at(self.arr_config(), state)
        self.assertEqual(self.runs("arr"), (0, 3))

    def test_interrupted_hashed_run_drops_its_record_before_it_starts(self):
        config, state = self.arr_config(), {}
        self.install_at(config, state)
        persisted = []

        def run(job, dry_run, capture=False):
            raise KeyboardInterrupt

        with (
            mock.patch.object(mgmt, "_run", side_effect=run),
            mock.patch("tools.mgmt.log"),
            self.assertRaises(KeyboardInterrupt),
        ):
            mgmt.install_mgmt(
                self.arr_config(password="b"),
                self.tmp,
                state,
                persist=lambda: persisted.append(json.loads(json.dumps(state))),
            )
        self.assertNotIn("arr", state.get("mgmt", {}))
        self.assertNotIn("arr", persisted[0].get("mgmt", {}))
        self.install_at(config, state)
        self.assertEqual(self.runs("arr"), (0, 2))

    def test_non_ascii_record_is_a_mismatch(self):
        config = self.arr_config()
        for record in ("\u00e9", 5):
            with self.subTest(record=record):
                state = {"mgmt": {"arr": record}, mgmt.SALT_KEY: "ab" * 32}
                self.assertEqual(
                    dict(mgmt.diff_mgmt(config, self.tmp, state))["arr"],
                    ["    ~ run (input changed since last apply)"],
                )
                self.assertTrue(self.install_at(config, state))
                self.assertEqual(len(state["mgmt"]["arr"]), 64)

    def test_nul_byte_in_a_file_path_is_unreadable(self):
        config = self.arr_config()
        config["arr"]["radarr"]["apiKeyFile"] = "secrets/a\0b"
        self.assertEqual(
            dict(mgmt.diff_mgmt(config, self.tmp, {}))["arr"],
            ["    ~ run (a *File it names cannot be read)"],
        )
        self.assertTrue(self.install_at(config, {}))

    def test_malformed_salt_is_replaced(self):
        config, state = self.arr_config(), {mgmt.SALT_KEY: "nothex"}
        self.install_at(config, state)
        self.assertEqual(len(bytes.fromhex(state[mgmt.SALT_KEY])), 32)
        self.install_at(config, state)
        self.assertEqual(self.runs("arr"), (0, 1))

    def test_release_drops_the_salt(self):
        state = {}
        self.install_at(self.arr_config(), state)
        with mock.patch("tools.mgmt.log"):
            mgmt.release_mgmt(state)
        self.assertNotIn(mgmt.SALT_KEY, state)

    def test_update_skips_the_dry_run_check(self):
        config = {"jellyfin": {"baseUrl": "u"}}
        state = {}
        self.install(config, state)
        self.install(config, state)
        with mock.patch("tools.mgmt.log"):
            self.assertTrue(mgmt.install_mgmt(config, "/cfg", state, update=True))
        self.assertEqual(self.runs("jellyfin"), (1, 2))

    def test_failed_job_keeps_its_old_record(self):
        state = {"mgmt": {"jellyfin": "old"}}
        with mock.patch.dict(os.environ, {"FAKE_EXIT_JELLYFIN": "1", "FAKE_EXIT_BESZEL": "1"}):
            ok, _ = self.install(
                {"jellyfin": {"baseUrl": "u"}, "beszel": {"baseUrl": "u", "systems": []}}, state
            )
        self.assertFalse(ok)
        self.assertEqual(state["mgmt"], {"jellyfin": "old"})

    def test_removed_service_and_profile_are_forgotten_not_deleted(self):
        state = {}
        self.install(server_config(), state)
        config = server_config()
        del config["forgejo"]
        del config["nextdns"]["profiles"]["laptop"]
        with mock.patch.dict(os.environ, {"FAKE_EXIT_JELLYFIN": "10"}):
            rows = dict(mgmt.diff_mgmt(config, "/cfg", state))
        forget = [f"    ~ forget ({mgmt.FORGET})"]
        self.assertEqual(rows["forgejo"], forget)
        self.assertEqual(rows["nextdns laptop"], forget)
        self.assertEqual(rows["arr"], ["    ~ run (a *File it names cannot be read)"])
        self.assertEqual(len(rows), 4)
        forgejo_calls = len(self.calls("forgejo"))
        ok, logged = self.install(config, state)
        self.assertTrue(ok)
        self.assertIn("mgmt: forget forgejo", logged)
        self.assertIn("mgmt: forget nextdns laptop", logged)
        self.assertNotIn("forgejo", state["mgmt"])
        self.assertNotIn("nextdns laptop", state["mgmt"])
        self.assertIn("nextdns pro", state["mgmt"])
        self.assertEqual(len(self.calls("forgejo")), forgejo_calls)

    def test_service_with_config_errors_keeps_its_records(self):
        state = {"mgmt": {"jellyfin": "j", "nextdns laptop": "n"}}
        config = {"jellyfin": {"apiKey": "x"}, "nextdns": {"profiles": {"laptop": {}}}}
        self.assertEqual(
            {k for k, rows in mgmt.diff_mgmt(config, "/cfg", state) if "forget" in rows[0]},
            set(),
        )
        self.install(config, state)
        self.assertEqual(state["mgmt"], {"jellyfin": "j", "nextdns laptop": "n"})
        self.install(["x"], state)
        self.assertEqual(state["mgmt"], {"jellyfin": "j", "nextdns laptop": "n"})

    def test_only_selected_service_keeps_its_records_unrun(self):
        state = {"mgmt": {"jellyfin": "j"}}
        self.install({"jellyfin": {"baseUrl": "u", "onlySelected": True}}, state)
        self.assertEqual(state["mgmt"], {"jellyfin": "j"})
        self.assertEqual(self.calls("jellyfin"), [])

    def test_null_nextdns_profiles_is_held(self):
        errors = null_section_errors({"mgmt": {"nextdns": {"profiles": None}}})
        self.assertIn("mgmt.nextdns.profiles must be a mapping", errors["mgmt"][0])

    def test_malformed_section_or_profiles_keep_records(self):
        recorded = {"jellyfin": "j", "nextdns laptop": "n"}
        for config in ([], False, {"nextdns": {"profiles": []}, "jellyfin": {"apiKey": "x"}}):
            with self.subTest(config=config):
                state = {"mgmt": dict(recorded)}
                self.assertEqual(
                    [
                        r
                        for _k, rows in mgmt.diff_mgmt(config, "/cfg", state)
                        for r in rows
                        if "forget" in r
                    ],
                    [],
                )
                ok, _ = self.install(config, state)
                self.assertFalse(ok)
                self.assertEqual(state["mgmt"], recorded)

    def test_deploy_with_malformed_section_fails_and_keeps_records(self):
        for config in ([], False):
            with self.subTest(config=config):
                state = {"mgmt": {"jellyfin": "j"}}
                with (
                    mock.patch.object(cli, "load_json", return_value=state),
                    mock.patch.object(cli, "migrate_state_file"),
                    mock.patch.object(cli, "save_state"),
                    mock.patch.object(cli, "state_lock"),
                    mock.patch("tools.mgmt.log"),
                ):
                    self.assertFalse(cli._deploy({"mgmt": config}, "/tmp", ("mgmt",)))
                self.assertEqual(state["mgmt"], {"jellyfin": "j"})

    def test_interrupt_keeps_records_of_finished_jobs(self):
        config = {"jellyfin": {"baseUrl": "u"}, "syncthing": {"baseUrl": "u", "configDir": "/st"}}
        real = mgmt._run

        def run(job, dry_run, capture=False):
            if job.service == "syncthing":
                raise KeyboardInterrupt
            return real(job, dry_run, capture)

        state = {}
        with (
            mock.patch.dict(os.environ, {"TOOLS_JOBS": "1"}),
            mock.patch.object(mgmt, "_run", side_effect=run),
            mock.patch("tools.mgmt.log"),
            self.assertRaises(KeyboardInterrupt),
        ):
            mgmt.install_mgmt(config, "/cfg", state)
        self.assertEqual(list(state["mgmt"]), ["jellyfin"])

    def test_release_forgets_everything(self):
        state = {"mgmt": {"jellyfin": "j"}}
        self.assertEqual(
            mgmt.diff_mgmt({}, "/cfg", state), [("jellyfin", [f"    ~ forget ({mgmt.FORGET})"])]
        )
        with mock.patch("tools.mgmt.log") as log:
            mgmt.release_mgmt(state)
        self.assertNotIn("mgmt", state)
        self.assertIn("mgmt: forget jellyfin", log.call_args.args[0])

    def test_show_diff_reports_records_of_an_emptied_section(self):
        path = f"{self.tmp}/state.json"
        with open(path, "w") as f:
            json.dump({"mgmt": {"jellyfin": "j"}}, f)
        with mock.patch.object(diff_mod, "log"):
            self.assertFalse(diff_mod.show_diff({"stateFile": path}, self.tmp, ("mgmt",)))
            self.assertTrue(diff_mod.show_diff({"stateFile": path}, self.tmp, ("files",)))


class OnlyTest(unittest.TestCase):
    setUp = RunTest.setUp
    calls = RunTest.calls

    def config(self):
        return {
            "stateFile": f"{self.tmp}/state.json",
            "mgmt": {
                "jellyfin": {"baseUrl": "u"},
                "nextdns": {
                    "onlySelected": True,
                    "profiles": {"a": {"profileFile": "/p"}, "b": {"profileFile": "/p"}},
                },
            },
        }

    def deploy(self, *only):
        parsed = selection.parse(only)
        config = self.config()
        self.assertEqual(selection.unmatched(parsed, config, self.tmp), [])
        with mock.patch("tools.mgmt.log"):
            scope = selection.combine(() if parsed else ("mgmt",), parsed)
            return cli._deploy(config, self.tmp, scope, only=parsed)

    def test_whole_section_skips_only_selected_service(self):
        self.assertTrue(self.deploy())
        self.assertEqual(len(self.calls("jellyfin")), 1)
        self.assertEqual(self.calls("nextdns"), [])

    def test_only_runs_the_selected_service(self):
        self.assertTrue(self.deploy("mgmt:nextdns"))
        self.assertEqual(len(self.calls("nextdns")), 2)
        self.assertEqual(self.calls("jellyfin"), [])
        self.assertTrue(self.deploy("mgmt:jellyfin"))
        self.assertEqual(len(self.calls("jellyfin")), 1)
        self.assertEqual(len(self.calls("nextdns")), 2)

    def test_narrowed_run_keeps_unselected_records(self):
        self.assertTrue(self.deploy("mgmt:nextdns"))
        self.assertTrue(self.deploy("mgmt:jellyfin"))
        with open(f"{self.tmp}/state.json") as f:
            applied = json.load(f)["mgmt"]
        self.assertEqual(set(applied), {"jellyfin", "nextdns a", "nextdns b"})
        stale = {**applied, "gone": "x", "nextdns c": "y"}
        with open(f"{self.tmp}/state.json", "w") as f:
            json.dump({"mgmt": stale}, f)
        self.assertTrue(self.deploy("mgmt:jellyfin"))
        with open(f"{self.tmp}/state.json") as f:
            self.assertEqual(json.load(f)["mgmt"], stale)
        self.assertTrue(self.deploy("mgmt:nextdns"))
        with open(f"{self.tmp}/state.json") as f:
            self.assertEqual(set(json.load(f)["mgmt"]), set(applied) | {"gone"})
        self.assertTrue(self.deploy())
        with open(f"{self.tmp}/state.json") as f:
            self.assertEqual(set(json.load(f)["mgmt"]), set(applied))

    def test_narrowed_run_keeps_the_salt_of_unselected_records(self):
        salt = "ab" * 32
        with open(f"{self.tmp}/state.json", "w") as f:
            json.dump({"mgmt": {"arr": "h"}, mgmt.SALT_KEY: salt}, f)
        self.assertTrue(self.deploy("mgmt:jellyfin"))
        with open(f"{self.tmp}/state.json") as f:
            state = json.load(f)
        self.assertEqual(state["mgmt"]["arr"], "h")
        self.assertEqual(state[mgmt.SALT_KEY], salt)

    def test_malformed_state_refuses_a_narrowed_run(self):
        state = {"mgmt": ["x"]}
        errors = selection.state_errors(
            selection.parse(["mgmt:jellyfin"]), self.config(), self.tmp, state
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("state for mgmt is malformed", errors[0])

    def test_diff_with_only(self):
        parsed = selection.parse(["mgmt:nextdns"])
        with mock.patch.dict(os.environ, {"FAKE_EXIT_NEXTDNS": "10"}):
            with mock.patch.object(diff_mod, "log"):
                self.assertFalse(
                    diff_mod.show_diff(self.config(), self.tmp, ("mgmt",), only=parsed)
                )
        self.assertEqual(len(self.calls("nextdns")), 2)
        self.assertEqual(self.calls("jellyfin"), [])

    def test_null_service_refuses_any_narrowed_mgmt_run(self):
        config = self.config()
        config["mgmt"]["syncthing"] = None
        for name in ("syncthing", "nextdns"):
            with self.subTest(name):
                errors = selection.unmatched({"mgmt": frozenset({name})}, config, self.tmp)
                self.assertEqual(len(errors), 1)
                self.assertIn("fix the mgmt config first: mgmt.syncthing", errors[0])

    def test_unknown_service_is_unmatched(self):
        config = self.config()
        for name, cfg in (("arr", config), ("nextdns", {})):
            with self.subTest(name):
                self.assertEqual(
                    selection.unmatched({"mgmt": frozenset({name})}, cfg, self.tmp),
                    [f"--only mgmt:{name}: no such item in the mgmt config"],
                )


class GatingTest(unittest.TestCase):
    def _deploy(self, config, state):
        with (
            mock.patch.object(cli, "load_json", return_value=state),
            mock.patch.object(cli, "migrate_state_file"),
            mock.patch.object(cli, "save_state"),
            mock.patch.object(cli, "state_lock"),
            mock.patch.object(cli, "install_mgmt", return_value=True) as install,
        ):
            cli._deploy(config, "/tmp")
        return install

    def test_absent_section_is_a_no_op(self):
        self._deploy({}, {}).assert_not_called()

    def test_empty_section_is_a_no_op_and_forgets_old_state(self):
        state = {"mgmt": {"arr": "x"}}
        self._deploy({"mgmt": {}}, state).assert_not_called()
        self.assertNotIn("mgmt", state)

    def test_configured_section_runs(self):
        install = self._deploy({"mgmt": {"jellyfin": {}}}, {})
        install.assert_called_once()
        self.assertEqual(install.call_args.args[:2], ({"jellyfin": {}}, "/tmp"))


if __name__ == "__main__":
    unittest.main()
