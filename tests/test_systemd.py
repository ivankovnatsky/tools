import contextlib
import copy
import io
import os
import shutil
import tempfile
import unittest
from unittest import mock

import trash_fake

from tools import cli, fsutil, privilege
from tools.state import save_json
from tools.user import secrets_flow, systemd

setUpModule = trash_fake.start
tearDownModule = trash_fake.stop

SYSTEMCTL = "/usr/bin/systemctl"
REAL_TRASH_ARGV = fsutil.trash_argv
ANALYZE = "/usr/bin/systemd-analyze"


class FakeSystemctl:
    """Stand-in for systemctl: enabled/active/masked sets per unit, files from the dirs."""

    def __init__(self, unit_dir, vendor=()):
        self.unit_dir = unit_dir
        self.vendor = set(vendor)  # units a package ships
        self.enabled, self.active, self.masked = set(), set(), set()
        self.calls, self.envs, self.verified = [], [], []
        self.fail = set()  # (verb, unit)
        self.static = set()
        self.need_reload = set()
        self.failed = set()
        self.socket_service = {}  # socket -> its Service=
        self.reload_socket_service = {}  # socket_service entries daemon-reload loads
        self.no_start = set()  # `enable --now` links these, then their start fails
        self.accept = set()  # Accept=yes sockets: Triggers lists per-connection instances

    def _verify(self, cmd, env):
        assert "--man=no" in cmd, cmd  # man pages may be missing on the host
        cmd = [c for c in cmd if c != "--man=no"]
        assert cmd[-2] == "verify", cmd
        tmp = env["SYSTEMD_UNIT_PATH"].rstrip(os.pathsep)
        files = {}
        for root, _dirs, names in os.walk(tmp):
            for n in names:
                with open(os.path.join(root, n)) as f:
                    files[os.path.relpath(os.path.join(root, n), tmp)] = f.read()
        self.verified.append((cmd[1:], files))
        if any("BROKEN" in text for text in files.values()):
            return 1, "", f"{tmp}/x.service:2: Unknown key BROKEN"
        return 0, "", ""

    def _triggers(self, name):
        unit = os.path.join(self.unit_dir, name)
        if os.path.isfile(unit):
            with open(unit) as f:
                if "Accept=true" in f.read():
                    return ""
        return self.socket_service.get(name, name[: -len(".socket")] + ".service")

    def changing(self):
        return [c for c in self.calls if c[0] != "show"]

    def run(self, cmd, env=None):
        if cmd[0] == ANALYZE:
            return self._verify(cmd, env)
        assert cmd[0] == SYSTEMCTL, cmd
        assert not any("sudo" in c for c in cmd), cmd
        args = [c for c in cmd[1:] if c != "--user"]
        self.calls.append(args)
        self.envs.append(env)
        verb, rest = args[0], [a for a in args[1:] if not a.startswith("-")]
        name = rest[-1] if rest else None
        if (verb, name) in self.fail:
            return 1, "", f"{verb} {name} failed"
        template = systemd._template_of(name) if name else None
        known = any(
            n in self.vendor or os.path.isfile(os.path.join(self.unit_dir, n))
            for n in (name or "-", template or "-")
        )
        if "restart" in verb and not known:
            return 1, "", f"Unit {name} not found."
        socket = name and name.endswith(".socket") and known
        svc = self._triggers(name) if socket and name not in self.accept else ""
        # systemd checks the service only when it starts the socket.
        up = name in self.active
        starts = verb == "restart" or (verb == "try-restart") == up
        if verb in ("start", "restart", "try-restart") and starts and svc in self.active:
            return 1, "", f"Socket service of {name} already active, refusing."
        if verb == "start":
            self.active.add(name)
        if verb == "show":
            load = "masked" if name in self.masked else "loaded" if known else "not-found"
            state = (
                "masked"
                if name in self.masked
                else "static"
                if name in self.static
                else "enabled"
                if name in self.enabled
                else "disabled"
            )
            act = (
                "active" if name in self.active else "failed" if name in self.failed else "inactive"
            )
            need = "yes" if name in self.need_reload else "no"
            out = f"LoadState={load}\nActiveState={act}\nUnitFileState={state}\n"
            triggers = self._triggers(name) if socket else ""
            return 0, out + f"NeedDaemonReload={need}\nTriggers={triggers}\n", ""
        if verb == "daemon-reload":
            self.need_reload.clear()
            self.socket_service.update(self.reload_socket_service)
        if verb == "enable":
            if not known:
                return 1, "", "Unit file does not exist"
            self.enabled.add(name)
            if "--now" in args and name in self.no_start:
                return 1, "", f"Job for {name} failed because a dependency failed."
            if "--now" in args and starts and svc in self.active:
                return 1, "", f"Socket service of {name} already active, refusing."
            if "--now" in args:
                self.active.add(name)
        elif verb == "disable":
            self.enabled.discard(name)
            if "--now" in args:
                self.active.discard(name)
        elif verb == "stop":
            self.active.discard(name)
        elif verb == "mask":
            link = os.path.join(self.unit_dir, name)
            if os.path.lexists(link):
                return 1, "", "File exists"
            os.makedirs(self.unit_dir, exist_ok=True)
            os.symlink(os.devnull, link)
            self.masked.add(name)
        elif verb == "unmask":
            link = os.path.join(self.unit_dir, name)
            if os.path.islink(link):
                os.unlink(link)
            self.masked.discard(name)
        return 0, "", ""


def trash_as_root(path):
    """fsutil.trash as it behaves for root, without trash_fake's stand-in."""
    with (
        mock.patch.object(fsutil, "trash_argv", REAL_TRASH_ARGV),
        mock.patch.object(fsutil.os, "geteuid", return_value=0),
    ):
        return fsutil.trash(path)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tools-test-systemd-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")
        self.sysdir = os.path.join(self.tmp, "etc", "systemd", "system")
        self.runtime = os.path.join(self.tmp, "run-user")
        self.vendordir = os.path.join(self.tmp, "usr", "lib", "systemd", "system")
        os.makedirs(self.vendordir)
        os.makedirs(os.path.join(self.runtime, "1000"))
        os.makedirs(self.home)
        self.fake = FakeSystemctl(self.sysdir)
        self.state = {}

    def env(self, root=True, **kw):
        if root:
            kw.setdefault("trash", trash_as_root)
        e = systemd.Env(
            system_dir=self.sysdir,
            booted_marker=self.tmp,
            runtime_root=self.runtime,
            systemctl=SYSTEMCTL,
            analyze=ANALYZE,
            upper_dirs=(),
            vendor_dirs=(self.vendordir,),
            run=self.fake.run,
            euid=0 if root else 1000,
            uid=0 if root else 1000,
            home=self.home,
            environ={"HOME": self.home, "PATH": "/usr/bin"},
            is_linux=True,
            **kw,
        )
        if not root:
            self.fake.unit_dir = e.user_dir
        return e

    def deploy(self, raw, root=True, **kw):
        return systemd.install_systemd(raw, self.state, self.env(root), **kw)

    def diff(self, raw, root=True, **kw):
        return systemd.diff_systemd(raw, self.state, self.env(root), **kw)

    def path(self, *parts):
        return os.path.join(self.sysdir, *parts)

    def read(self, *parts):
        with open(self.path(*parts)) as f:
            return f.read()


SERVICE = {"unit": {"Service": {"Type": "oneshot", "ExecStart": "/usr/bin/true"}}}
TIMER = {
    "unit": {"Timer": {"OnCalendar": "*-*-* 22:20:00"}, "Install": {"WantedBy": "timers.target"}},
    "enable": True,
}


class RenderTest(unittest.TestCase):
    def test_mapping(self):
        text = systemd.render(
            {
                "Unit": {"Description": "x", "After": ["a.target", "b.target"]},
                "Service": {"ExecStart": ["", "/bin/x --flag"], "NoNewPrivileges": True},
                "Timer": {"RandomizedDelaySec": 30},
            },
            "w",
        ).decode()
        self.assertEqual(
            text,
            "[Unit]\nDescription=x\nAfter=a.target\nAfter=b.target\n\n"
            "[Service]\nExecStart=\nExecStart=/bin/x --flag\nNoNewPrivileges=true\n\n"
            "[Timer]\nRandomizedDelaySec=30\n",
        )

    def test_raw_text(self):
        self.assertEqual(systemd.render("[Unit]\nA=b", "w"), b"[Unit]\nA=b\n")

    def test_octal_mode_must_be_quoted(self):
        with self.assertRaisesRegex(ValueError, "quote UMask"):
            systemd.render({"Service": {"UMask": 63}}, "w")
        with self.assertRaisesRegex(ValueError, "quote StateDirectoryMode"):
            systemd.render({"Service": {"StateDirectoryMode": 448}}, "w")
        self.assertIn(b"UMask=0077", systemd.render({"Service": {"UMask": "0077"}}, "w"))

    def test_bad_values(self):
        for content in ({"Service": {"A": "x\ny"}}, {"Service": {"A": None}}, {}, []):
            with self.assertRaises(ValueError):
                systemd.render(content, "w")


class ParseTest(unittest.TestCase):
    def errors(self, raw):
        return systemd.parse_systemd(raw, "/home/u")[1]

    def test_errors(self):
        cases = {
            "valid unit name": {"system": {"foo": SERVICE}},
            "unknown keys": {"system": {"a.service": {**SERVICE, "bogus": 1}}},
            "mask can't": {"system": {"a.service": {"mask": True, "enable": True}}},
            "only for": {"system": {"a.target": {"enable": True, "restartOn": ["/x"]}}},
            "at least one": {"system": {"a.service": {}}},
            "absolute": {"user": {"a.service": {**SERVICE, "restartOn": ["rel"]}}},
            "unknown key": {"other": {}},
            "take absolute paths": {"system": {"a.service": {**SERVICE, "restartOn": ["~/x"]}}},
            "must be a mapping": {"system": None},
        }
        for want, raw in cases.items():
            with self.subTest(want):
                self.assertTrue(any(want in e for e in self.errors(raw)), self.errors(raw))

    def test_names(self):
        for name in ("a.service", "getty@tty1.service", "foo@.timer", "dev-sda1.swap", "a-b.mount"):
            self.assertTrue(systemd.valid_name(name), name)
        for name in ("a", "../a.service", "a/b.service", "-a.service", "a.scope", "x" * 300):
            self.assertFalse(systemd.valid_name(name), name)

    def test_instance_starting_with_dot_is_not_a_template(self):
        units, errors = systemd.parse_systemd({"system": {"t@.x.service": {"enable": True}}}, "/h")
        self.assertEqual(errors, [])
        self.assertEqual(systemd._template_of("t@.x.service"), "t@.service")
        self.assertTrue(systemd._template("t@.service"))

    def test_restart_on_tilde(self):
        units, errors = systemd.parse_systemd(
            {"user": {"a.service": {**SERVICE, "restartOn": ["~/c.conf"]}}}, "/home/u"
        )
        self.assertEqual(errors, [])
        self.assertEqual(units[0].restart_on, ["/home/u/c.conf"])


class SystemScopeTest(Base):
    def test_create_enable_and_noop(self):
        raw = {"system": {"backup.service": SERVICE, "backup.timer": TIMER}}
        self.assertEqual(
            self.diff(raw),
            [
                f"  + create {self.path('backup.service')}",
                f"  + create {self.path('backup.timer')}",
                "  ~ enable --now system/backup.timer",
            ],
        )
        self.assertTrue(self.deploy(raw))
        self.assertIn("OnCalendar=*-*-* 22:20:00", self.read("backup.timer"))
        self.assertEqual(
            self.fake.changing(), [["daemon-reload"], ["enable", "--now", "backup.timer"]]
        )
        recs = self.state["systemd"]["units"]
        self.assertTrue(recs["backup.timer"]["enabled"])
        self.assertNotIn("enabled", recs["backup.service"])
        self.assertIsNone(self.fake.envs[0])  # system scope: no --user env
        self.fake.calls.clear()
        self.assertTrue(self.deploy(raw))
        self.assertEqual(self.fake.changing(), [])
        self.assertEqual(self.diff(raw), [])

    def test_update_restarts_running_unit(self):
        raw = {"system": {"app.service": {**SERVICE, "enable": True}}}
        self.deploy(raw)
        self.fake.calls.clear()
        raw["system"]["app.service"] = {
            "unit": {"Service": {"ExecStart": "/usr/bin/false"}},
            "enable": True,
            "reload": True,
        }
        self.assertIn("  ~ restart system/app.service (%s changed)" % self.path("app.service"),
                      self.diff(raw))  # fmt: skip
        self.assertTrue(self.deploy(raw))
        # A changed unit file needs a restart, not a reload.
        self.assertEqual(self.fake.changing(), [["daemon-reload"], ["try-restart", "app.service"]])

    def test_restart_on_change_reloads(self):
        conf = os.path.join(self.tmp, "app.conf")
        with open(conf, "w") as f:
            f.write("a")
        raw = {"system": {"app.service": {**SERVICE, "enable": True, "restartOn": [conf],
                                          "reload": True}}}  # fmt: skip
        self.deploy(raw)
        self.fake.calls.clear()
        self.assertTrue(self.deploy(raw))
        self.assertEqual(self.fake.changing(), [])
        with open(conf, "w") as f:
            f.write("b")
        self.assertEqual(self.diff(raw), [f"  ~ reload system/app.service ({conf} changed)"])
        self.assertTrue(self.deploy(raw))
        self.assertEqual(self.fake.changing(), [["try-reload-or-restart", "app.service"]])

    def test_not_running_is_not_restarted(self):
        raw = {"system": {"app.service": SERVICE}}
        self.deploy(raw)
        raw["system"]["app.service"] = {"unit": {"Service": {"ExecStart": "/bin/x"}}}
        self.fake.calls.clear()
        self.deploy(raw)
        self.assertEqual(self.fake.changing(), [["daemon-reload"]])

    def test_foreign_file_blocked_identical_adopted(self):
        os.makedirs(self.sysdir)
        with open(self.path("a.service"), "w") as f:
            f.write("[Service]\nExecStart=/bin/other\n")
        with open(self.path("b.service"), "wb") as f:
            f.write(systemd.render(SERVICE["unit"], "w"))
        raw = {"system": {"a.service": SERVICE, "b.service": SERVICE}}
        rows = self.diff(raw)
        self.assertIn("not managed by tools", rows[0])
        self.assertEqual(rows[1], f"  ~ adopt {self.path('b.service')} (identical)")
        self.assertTrue(self.deploy(raw))
        self.assertEqual(self.read("a.service"), "[Service]\nExecStart=/bin/other\n")
        self.assertEqual(list(self.state["systemd"]["units"]), ["b.service"])

    def test_removal(self):
        raw = {"system": {"backup.service": SERVICE, "backup.timer": TIMER}}
        self.deploy(raw)
        self.fake.calls.clear()
        rows = self.diff({"system": {}})
        self.assertIn("  - stop system/backup.timer", rows)
        self.assertIn(f"  - remove {self.path('backup.timer')}", rows)
        self.assertTrue(self.deploy({"system": {}}))
        self.assertEqual(
            self.fake.changing(),
            [
                ["stop", "backup.service"],
                ["disable", "--now", "backup.timer"],
                ["daemon-reload"],
                ["reset-failed", "backup.service"],
                ["reset-failed", "backup.timer"],
            ],
        )
        self.assertFalse(os.path.exists(self.path("backup.timer")))
        self.assertNotIn("systemd", self.state)

    def test_removal_leaves_edited_file(self):
        raw = {"system": {"a.service": SERVICE}}
        self.deploy(raw)
        with open(self.path("a.service"), "a") as f:
            f.write("# edited\n")
        self.fake.calls.clear()
        before = copy.deepcopy(self.state)
        path = self.path("a.service")
        for _ in range(2):
            self.assertEqual(
                self.diff(None),
                [f"  ? not removing a.service: {path} changed since tools wrote it; still tracked"],
            )
            self.assertTrue(self.deploy(None))
            self.assertIn("# edited", self.read("a.service"))
            self.assertEqual(self.state, before)
        self.assertEqual(self.fake.changing(), [])
        os.unlink(path)
        self.assertTrue(self.deploy(None))
        self.assertNotIn("systemd", self.state)

    def test_edited_enabled_unit_is_left_alone_whole(self):
        for edited in (["a.service"], ["a.service.d", "tools.conf"]):
            with self.subTest(edited=edited):
                entry = {**SERVICE, "dropIn": {"Service": {"Nice": 1}}, "enable": True}
                self.assertTrue(self.deploy({"system": {"a.service": entry}}))
                with open(self.path(*edited), "a") as f:
                    f.write("# edited\n")
                before = copy.deepcopy(self.state)
                self.fake.calls.clear()
                self.assertTrue(self.deploy({"system": {}}))
                self.assertEqual(self.fake.changing(), [])
                self.assertEqual(self.state, before)
                self.assertTrue(os.path.exists(self.path("a.service")))
                self.assertTrue(os.path.exists(self.path("a.service.d", "tools.conf")))
                self.assertTrue({"a.service"} <= self.fake.enabled & self.fake.active)
                shutil.rmtree(self.sysdir)
                self.state.clear()

    def test_edited_drop_in_of_a_configured_unit_stays_tracked(self):
        both = {**SERVICE, "dropIn": {"Service": {"Nice": 1}}}
        self.deploy({"system": {"a.service": both}})
        original = self.read("a.service.d", "tools.conf")
        with open(self.path("a.service.d", "tools.conf"), "a") as f:
            f.write("# edited\n")
        before = copy.deepcopy(self.state)
        self.assertTrue(self.deploy({"system": {"a.service": SERVICE}}))
        self.assertIn("# edited", self.read("a.service.d", "tools.conf"))
        self.assertEqual(self.state, before)
        with open(self.path("a.service.d", "tools.conf"), "w") as f:
            f.write(original)
        self.assertTrue(self.deploy({"system": {"a.service": SERVICE}}))
        self.assertFalse(os.path.exists(self.path("a.service.d")))

    def test_root_deletes_without_the_trash(self):
        units = {
            "a.service": {**SERVICE, "dropIn": {"Service": {"Nice": 1}}, "enable": True},
            "a.timer": TIMER,
            "b.socket": {"unit": {"Socket": {"ListenStream": 1}}, "enable": True},
        }
        self.assertTrue(self.deploy({"system": units}))
        self.fake.calls.clear()
        with mock.patch.object(fsutil, "trash", side_effect=AssertionError):
            self.assertTrue(self.deploy({"system": {}}))
        self.assertEqual(os.listdir(self.sysdir), [])
        self.assertEqual(self.fake.enabled | self.fake.active, set())
        self.assertEqual(self.fake.changing().count(["daemon-reload"]), 1)
        self.assertNotIn("systemd", self.state)

    def test_file_edited_while_stopping_is_not_deleted(self):
        self.deploy({"system": {"a.service": SERVICE}})
        env = self.env()

        def run(cmd, **kw):
            if "stop" in cmd:
                with open(self.path("a.service"), "a") as f:
                    f.write("# edited\n")
            return self.fake.run(cmd, **kw)

        env.run = run
        self.assertFalse(systemd.install_systemd({"system": {}}, self.state, env))
        self.assertIn("# edited", self.read("a.service"))
        self.assertIn("unit", self.state["systemd"]["units"]["a.service"])

    def test_drop_in_dir_symlinked_while_stopping_is_not_followed(self):
        self.deploy({"system": {"a.service": {**SERVICE, "dropIn": {"Service": {"Nice": 1}}}}})
        env, moved = self.env(), os.path.join(self.tmp, "elsewhere")

        def run(cmd, **kw):
            if "stop" in cmd:
                os.rename(self.path("a.service.d"), moved)
                os.symlink(moved, self.path("a.service.d"))
            return self.fake.run(cmd, **kw)

        env.run = run
        self.assertFalse(systemd.install_systemd({"system": {}}, self.state, env))
        self.assertTrue(os.path.exists(os.path.join(moved, "tools.conf")))

    def test_instance_with_edited_drop_in_stops_with_its_template(self):
        instance = {"dropIn": {"Service": {"Nice": 1}}, "enable": True}
        self.assertTrue(self.deploy({"system": {"t@.service": SERVICE, "t@a.service": instance}}))
        with open(self.path("t@a.service.d", "tools.conf"), "a") as f:
            f.write("# edited\n")
        self.fake.fail.add(("disable", "t@a.service"))
        self.assertFalse(self.deploy({"system": {}}))
        self.fake.fail.clear()
        self.fake.vendor.add("t@a.service")  # still loaded: no reload since
        self.assertTrue(self.deploy({"system": {}}))
        self.assertEqual(self.fake.enabled | self.fake.active, set())
        self.assertFalse(os.path.exists(self.path("t@.service")))
        self.assertIn("# edited", self.read("t@a.service.d", "tools.conf"))
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {}}))
        self.assertEqual(self.fake.changing(), [])
        rec = self.state["systemd"]["units"]["t@a.service"]
        self.assertEqual(set(rec), {"dropIn", "dropInDir"})

    def test_failed_delete_is_retried(self):
        self.deploy({"system": {"a.timer": TIMER, "b.service": SERVICE}})
        real = os.unlink

        def unlink(path, *a, **kw):
            if str(path).endswith("a.timer"):
                raise OSError(30, "Read-only file system")
            return real(path, *a, **kw)

        with mock.patch.object(systemd.os, "unlink", unlink):
            self.assertFalse(self.deploy({"system": {}}))
        units = self.state["systemd"]["units"]
        self.assertEqual(list(units), ["a.timer"])
        self.assertTrue(units["a.timer"]["unit"] and units["a.timer"]["pending"])
        self.assertFalse(os.path.exists(self.path("b.service")))
        self.assertTrue(self.deploy({"system": {}}))
        self.assertFalse(os.path.exists(self.path("a.timer")))
        self.assertNotIn("systemd", self.state)

    def test_dropped_unit_whose_file_is_gone(self):
        self.deploy({"system": {"a.timer": TIMER}})
        os.unlink(self.path("a.timer"))
        self.fake.need_reload.add("a.timer")
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {}}))
        self.assertEqual(self.fake.changing(), [["daemon-reload"]])
        self.assertNotIn("systemd", self.state)

    def test_drop_in_on_vendor_unit(self):
        self.vendor("caddy.service")
        self.fake.enabled.add("caddy.service")
        self.fake.active.add("caddy.service")
        raw = {"system": {"caddy.service": {"dropIn": {"Service": {"LogsDirectory": "caddy"}},
                                            "enable": True}}}  # fmt: skip
        self.assertTrue(self.deploy(raw))
        self.assertEqual(self.read("caddy.service.d", "tools.conf"),
                         "[Service]\nLogsDirectory=caddy\n")  # fmt: skip
        rec = self.state["systemd"]["units"]["caddy.service"]
        self.assertNotIn("enabled", rec)  # enabled before tools: never disabled by tools
        self.assertTrue(rec["dropInDir"])
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {}}))
        self.assertFalse(os.path.exists(self.path("caddy.service.d")))
        self.assertEqual(
            self.fake.changing(), [["daemon-reload"], ["try-restart", "caddy.service"]]
        )
        self.assertIn("caddy.service", self.fake.enabled)

    def test_drop_in_created_and_removed_restarts_running_unit(self):
        self.fake.vendor.add("caddy.service")
        self.fake.active.add("caddy.service")
        raw = {"system": {"caddy.service": {"dropIn": {"Service": {"Nice": 5}}, "enable": True}}}
        self.fake.enabled.add("caddy.service")
        self.assertTrue(self.deploy(raw))
        self.assertEqual(
            self.fake.changing(), [["daemon-reload"], ["try-restart", "caddy.service"]]
        )
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {"caddy.service": {"enable": True}}}))
        self.assertEqual(
            self.fake.changing(), [["daemon-reload"], ["try-restart", "caddy.service"]]
        )

    def test_static_unit_is_not_enabled_again(self):
        self.fake.vendor.add("s.service")
        self.fake.static.add("s.service")
        raw = {"system": {"s.service": {"enable": True}}}
        self.assertEqual(self.diff(raw), [])
        self.assertTrue(self.deploy(raw))
        self.assertEqual(self.fake.changing(), [])

    def test_mask_then_unit(self):
        self.deploy({"system": {"a.service": {"mask": True}}})
        self.assertTrue(os.path.islink(self.path("a.service")))
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {"a.service": SERVICE}}))
        self.assertEqual(self.fake.changing(), [["unmask", "a.service"], ["daemon-reload"]])
        self.assertFalse(os.path.islink(self.path("a.service")))
        self.assertIn("ExecStart=/usr/bin/true", self.read("a.service"))
        self.assertNotIn("masked", self.state["systemd"]["units"]["a.service"])

    def test_mask_then_enable(self):
        self.fake.vendor.add("v.service")
        self.deploy({"system": {"v.service": {"mask": True}}})
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {"v.service": {"enable": True}}}))
        self.assertEqual(
            self.fake.changing(), [["unmask", "v.service"], ["enable", "--now", "v.service"]]
        )
        self.assertEqual(self.state["systemd"]["units"]["v.service"], {"enabled": True})

    def test_unit_then_mask(self):
        self.deploy({"system": {"a.service": SERVICE}})
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {"a.service": {"mask": True}}}))
        self.assertEqual(self.fake.changing(), [["daemon-reload"], ["mask", "a.service"]])
        self.assertTrue(os.path.islink(self.path("a.service")))

    def test_enabled_vendor_unit_gone(self):
        self.fake.vendor.add("x.service")
        self.deploy({"system": {"x.service": {"enable": True}}})
        self.assertTrue(self.state["systemd"]["units"]["x.service"]["enabled"])
        self.fake.vendor.discard("x.service")
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {}}))
        self.assertEqual(self.fake.changing(), [])
        self.assertNotIn("systemd", self.state)

    def test_mask_and_unmask(self):
        raw = {"system": {"sleep.target": {"mask": True}}}
        self.assertEqual(self.diff(raw), ["  ~ mask system/sleep.target"])
        self.deploy(raw)
        self.assertIn("sleep.target", self.fake.masked)
        self.fake.calls.clear()
        self.deploy(raw)
        self.assertEqual(self.fake.changing(), [])
        self.deploy({"system": {}})
        self.assertEqual(self.fake.changing(), [["unmask", "sleep.target"]])
        self.assertNotIn("systemd", self.state)

    def test_premasked_unit_is_not_unmasked(self):
        self.fake.masked.add("sleep.target")
        self.deploy({"system": {"sleep.target": {"mask": True}}})
        self.fake.calls.clear()
        self.deploy({"system": {}})
        self.assertEqual(self.fake.changing(), [])

    def test_enable_false_disables_what_tools_enabled(self):
        raw = {"system": {"app.service": {**SERVICE, "enable": True}}}
        self.deploy(raw)
        self.fake.calls.clear()
        self.deploy({"system": {"app.service": SERVICE}})
        self.assertEqual(self.fake.changing(), [["disable", "--now", "app.service"]])

    def test_failed_enable_is_retried(self):
        self.fake.fail.add(("enable", "app.service"))
        raw = {"system": {"app.service": {**SERVICE, "enable": True}}}
        self.assertFalse(self.deploy(raw))
        self.assertTrue(self.state["systemd"]["units"]["app.service"]["pending"])
        self.fake.fail.clear()
        self.fake.calls.clear()
        self.assertTrue(self.deploy(raw))
        self.assertEqual(self.fake.changing(), [["enable", "--now", "app.service"]])
        self.assertNotIn("pending", self.state["systemd"]["units"]["app.service"])

    def test_failed_restart_is_retried_for_enabled_unit(self):
        conf = os.path.join(self.tmp, "c")
        with open(conf, "w") as f:
            f.write("a")
        raw = {"system": {"app.service": {**SERVICE, "enable": True, "restartOn": [conf]}}}
        self.deploy(raw)
        with open(conf, "w") as f:
            f.write("b")
        self.fake.fail.add(("try-restart", "app.service"))
        self.assertFalse(self.deploy(raw))
        self.fake.fail.clear()
        self.fake.calls.clear()
        self.assertTrue(self.deploy(raw))
        self.assertEqual(self.fake.changing(), [["try-restart", "app.service"]])
        self.assertNotIn("pending", self.state["systemd"]["units"]["app.service"])

    def test_need_daemon_reload_is_reloaded(self):
        raw = {"system": {"app.service": SERVICE}}
        self.fake.fail.add(("daemon-reload", None))
        self.assertFalse(self.deploy(raw))
        self.fake.fail.clear()
        self.fake.need_reload.add("app.service")
        self.fake.calls.clear()
        self.assertTrue(self.deploy(raw))
        self.assertEqual(self.fake.changing(), [["daemon-reload"]])

    def test_failed_drop_in_removal_keeps_ownership(self):
        self.fake.vendor.add("v.service")
        self.deploy({"system": {"v.service": {"dropIn": {"Service": {"Nice": 1}}, "enable": True}}})
        with mock.patch.object(systemd.os, "unlink", side_effect=OSError("read-only")):
            self.assertFalse(self.deploy({"system": {"v.service": {"enable": True}}}))
        self.assertIn("dropIn", self.state["systemd"]["units"]["v.service"])
        self.assertTrue(self.deploy({"system": {"v.service": {"enable": True}}}))
        self.assertFalse(os.path.exists(self.path("v.service.d", "tools.conf")))

    def test_failed_restart_after_drop_in_removal_is_retried(self):
        self.vendor("v.service")
        self.fake.active.add("v.service")
        self.deploy({"system": {"v.service": {"dropIn": {"Service": {"Nice": 1}}}}})
        self.fake.fail.add(("try-restart", "v.service"))
        self.assertFalse(self.deploy({"system": {}}))
        self.assertIn("v.service", self.state["systemd"]["units"])
        self.fake.fail.clear()
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {}}))
        self.assertEqual(self.fake.changing(), [["try-restart", "v.service"]])
        self.assertNotIn("systemd", self.state)

    def test_skipped_mask_keeps_record(self):
        self.deploy({"system": {"a.service": SERVICE}})
        with mock.patch.object(systemd, "_remove", return_value=False):
            self.assertFalse(self.deploy({"system": {"a.service": {"mask": True}}}))
        rec = self.state["systemd"]["units"]["a.service"]
        self.assertNotIn("masked", rec)
        self.assertIn("unit", rec)
        self.assertEqual(self.fake.masked, set())

    def test_failed_daemon_reload_keeps_records(self):
        self.deploy({"system": {"a.service": SERVICE}})
        self.fake.fail.add(("daemon-reload", None))
        self.assertFalse(self.deploy({"system": {}}))
        self.assertTrue(self.state["systemd"]["units"]["a.service"]["pending"])
        self.fake.fail.clear()
        self.fake.need_reload.add("a.service")
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {}}))
        self.assertIn(["daemon-reload"], self.fake.changing())
        self.assertNotIn("systemd", self.state)

    def test_failed_restart_recovers_failed_unit(self):
        conf = os.path.join(self.tmp, "c")
        with open(conf, "w") as f:
            f.write("a")
        raw = {"system": {"app.service": {**SERVICE, "restartOn": [conf]}}}
        self.deploy(raw)
        self.fake.active.add("app.service")
        with open(conf, "w") as f:
            f.write("b")
        self.fake.fail.add(("try-restart", "app.service"))
        self.assertFalse(self.deploy(raw))
        self.fake.fail.clear()
        self.fake.active.discard("app.service")
        self.fake.failed.add("app.service")
        self.fake.calls.clear()
        self.assertEqual(
            self.diff(raw), ["  ~ restart system/app.service (last deploy failed changed)"]
        )
        self.assertTrue(self.deploy(raw))
        self.assertEqual(self.fake.changing(), [["restart", "app.service"]])

    def test_install_section_change_reenables(self):
        raw = {"system": {"backup.timer": TIMER}}
        self.deploy(raw)
        self.fake.calls.clear()
        changed = {
            "unit": {
                "Timer": {"OnCalendar": "daily"},
                "Install": {"WantedBy": "multi-user.target"},
            },
            "enable": True,
        }
        self.assertTrue(self.deploy({"system": {"backup.timer": changed}}))
        self.assertEqual(
            self.fake.changing(),
            [["daemon-reload"], ["reenable", "backup.timer"], ["try-restart", "backup.timer"]],
        )

    def test_drop_in_install_change_reenables(self):
        def raw(target):
            entry = {**SERVICE, "dropIn": {"Install": {"WantedBy": target}}, "enable": True}
            return {"system": {"a.service": entry}}

        self.assertTrue(self.deploy(raw("multi-user.target")))
        self.fake.calls.clear()
        self.assertTrue(self.deploy(raw("default.target")))
        self.assertIn(["reenable", "a.service"], self.fake.changing())

    def test_template_install_change_reenables_instances(self):
        self.fake.vendor.add("t@one.service")

        def raw(target):
            unit = {**SERVICE["unit"], "Install": {"WantedBy": target}}
            return {"system": {"t@one.service": {"enable": True}, "t@.service": {"unit": unit}}}

        self.assertTrue(self.deploy(raw("multi-user.target")))
        self.fake.calls.clear()
        self.assertTrue(self.deploy(raw("default.target")))
        self.assertIn(["reenable", "t@one.service"], self.fake.changing())

    def test_dropped_template_override_restarts_instances(self):
        with open(os.path.join(self.vendordir, "t@.service"), "w") as f:
            f.write("[Service]\nExecStart=/usr/bin/true\n")
        self.fake.vendor.update(("t@.service", "t@one.service"))
        drop_in = {"dropIn": {"Service": {"Nice": 1}}}
        self.deploy({"system": {"t@one.service": {"enable": True}, "t@.service": drop_in}})
        self.assertIn("t@one.service", self.fake.active)
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {"t@one.service": {"enable": True}}}))
        self.assertEqual(
            self.fake.changing(), [["daemon-reload"], ["try-restart", "t@one.service"]]
        )
        self.assertNotIn("t@.service", self.state["systemd"]["units"])

    def test_dropped_template_without_fallback_stops_instances(self):
        self.fake.vendor.add("t@one.service")
        template = {**SERVICE, "dropIn": {"Service": {"Nice": 1}}}
        raw = {"system": {"t@one.service": {"enable": True}, "t@.service": template}}
        self.deploy(raw)
        self.assertIn("t@one.service", self.fake.active)
        self.state["systemd"]["units"]["t@one.service"]["reenable"] = True
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {"t@one.service": {"enable": True}}}))
        self.assertEqual(
            self.fake.changing(),
            [["stop", "t@one.service"], ["daemon-reload"], ["reset-failed", "t@one.service"]],
        )
        self.assertNotIn("t@one.service", self.fake.active)

    def test_instance_unit_dropped_falls_back_to_tools_template(self):
        for keep in (True, False):
            with self.subTest(keep=keep):
                self.state.clear()
                self.fake.active.add("t@one.service")
                own = {"system": {"t@.service": SERVICE, "t@one.service": SERVICE}}
                self.assertTrue(self.deploy(own))
                self.fake.calls.clear()
                left = {"t@one.service": {"enable": True}} if keep else {}
                self.fake.enabled.add("t@one.service")
                self.assertTrue(self.deploy({"system": {"t@.service": SERVICE, **left}}))
                changing = self.fake.changing()
                self.assertNotIn(["stop", "t@one.service"], changing)
                self.assertIn(["try-restart", "t@one.service"], changing)
                self.assertIn("t@one.service", self.fake.active)
                self.assertTrue(self.deploy({"system": {}}))

    def test_explicit_enable_false_disables(self):
        self.fake.vendor.add("v.service")
        self.assertTrue(self.deploy({"system": {"v.service": {"enable": True}}}))
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {"v.service": {"enable": False}}}))
        self.assertEqual(self.fake.changing(), [["disable", "--now", "v.service"]])

    def test_static_unit_gaining_install_by_drop_in_is_enabled(self):
        self.fake.vendor.add("v.service")
        self.fake.static.add("v.service")
        drop_in = {"Install": {"WantedBy": "multi-user.target"}}
        raw = {"system": {"v.service": {"dropIn": drop_in, "enable": True}}}
        self.assertTrue(self.deploy(raw))
        self.assertIn(["enable", "--now", "v.service"], self.fake.changing())

    def test_verify_falls_back_under_the_instance_name(self):
        vendor = "[Service]\nExecStart=/usr/bin/vendor %i\n"
        with open(os.path.join(self.vendordir, "t@.service"), "w") as f:
            f.write(vendor)
        self.fake.vendor.add("t@.service")
        drop_in = {"t@one.service": {"dropIn": {"Service": {"Nice": 1}}}}
        for template in ({}, {"t@.service": SERVICE}):
            with self.subTest(template=template):
                self.state.clear()
                self.assertTrue(self.deploy({"system": {**template, "t@one.service": SERVICE}}))
                self.fake.verified.clear()
                self.assertTrue(self.deploy({"system": {**template, **drop_in}}))
                files = self.fake.verified[-1][1]
                want = self.read("t@.service") if template else vendor
                self.assertEqual(files["t@one.service"], want)
                self.assertTrue(self.deploy({"system": {}}))

    def _drop_template_under_instance(self, after):
        self.fake.vendor.add("t@one.service")
        nice = {"dropIn": {"Service": {"Nice": 1}}}
        self.assertTrue(self.deploy({"system": {"t@.service": SERVICE, "t@one.service": nice}}))
        self.fake.active.add("t@one.service")
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": after}))
        self.assertNotIn("try-restart", [c[0] for c in self.fake.changing()])

    def test_kept_instance_of_dropped_template_is_not_restarted(self):
        self._drop_template_under_instance({"t@one.service": {"dropIn": {"Service": {"Nice": 2}}}})

    def test_dropped_instance_of_dropped_template_is_not_restarted(self):
        self._drop_template_under_instance({})

    def test_template_gaining_install_enables_static_instance(self):
        self.fake.static.add("t@one.service")
        raw = {"system": {"t@.service": SERVICE, "t@one.service": {"enable": True}}}
        self.assertTrue(self.deploy(raw))
        self.fake.calls.clear()
        unit = {"unit": {**SERVICE["unit"], "Install": {"WantedBy": "multi-user.target"}}}
        self.assertTrue(self.deploy({"system": {**raw["system"], "t@.service": unit}}))
        self.assertIn(["enable", "--now", "t@one.service"], self.fake.changing())

    def test_instance_of_dropped_template_is_stopped_with_it(self):
        nice = {"dropIn": {"Service": {"Nice": 1}}}
        self.assertTrue(self.deploy({"system": {"t@.service": SERVICE, "t@one.service": nice}}))
        self.fake.active.add("t@one.service")
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {}}))
        self.assertIn(["stop", "t@one.service"], self.fake.changing())
        self.assertNotIn("t@one.service", self.fake.active)

    def test_recreated_adopted_file_is_owned(self):
        os.makedirs(self.sysdir)
        raw = {"system": {"a.service": SERVICE}}
        with open(self.path("a.service"), "wb") as f:
            f.write(systemd.render(SERVICE["unit"], "x"))
        self.assertTrue(self.deploy(raw))
        self.assertEqual(self.state["systemd"]["units"]["a.service"]["adopted"], ["unit"])
        os.remove(self.path("a.service"))
        self.assertTrue(self.deploy(raw))
        self.assertNotIn("adopted", self.state["systemd"]["units"]["a.service"])
        self.assertTrue(self.deploy({"system": {}}))
        self.assertFalse(os.path.exists(self.path("a.service")))

    def test_failed_disable_keeps_restart_owed(self):
        self.fake.vendor.add("v.service")
        self.assertTrue(self.deploy({"system": {"v.service": {"enable": True}}}))
        self.fake.fail.add(("disable", "v.service"))
        done = set()
        owed = {"v.service": ["/etc/x"]}
        raw = {"system": {"v.service": {"enable": False}}}
        self.assertFalse(self.deploy(raw, owed=owed, done=done))
        self.assertNotIn("v.service", done)

    def test_verify_masks_a_drop_in_being_removed(self):
        raw = {"system": {"a.service": {**SERVICE, "dropIn": {"Service": {"Nice": 1}}}}}
        self.assertTrue(self.deploy(raw))
        self.fake.verified.clear()
        unit = {"unit": {"Service": {"Type": "oneshot", "ExecStart": "/usr/bin/false"}}}
        self.assertTrue(self.deploy({"system": {"a.service": unit}}))
        ((_args, files),) = self.fake.verified
        self.assertEqual(files["a.service.d/tools.conf"], "")
        self.assertFalse(os.path.exists(self.path("a.service.d", "tools.conf")))

    def test_verify_falls_back_to_vendor_unit(self):
        vendor = "[Service]\nExecStart=/usr/bin/vendor\n"
        with open(os.path.join(self.vendordir, "v.service"), "w") as f:
            f.write(vendor)
        self.fake.vendor.add("v.service")
        drop_in = {"system": {"v.service": {"dropIn": {"Service": {"Nice": 1}}}}}
        for before in (SERVICE, {"mask": True}):
            with self.subTest(before=before):
                self.state.clear()
                self.assertTrue(self.deploy({"system": {"v.service": before}}))
                self.fake.verified.clear()
                self.assertTrue(self.deploy(drop_in))
                ((args, files),) = self.fake.verified
                self.assertEqual(args, ["verify", "v.service"])
                self.assertEqual(files["v.service"], vendor)
                self.assertFalse(os.path.lexists(self.path("v.service")))
                self.assertTrue(self.deploy({"system": {}}))

    def test_symlinked_drop_in_dir_is_refused(self):
        other = os.path.join(self.tmp, "vendor.d")
        os.makedirs(other)
        os.makedirs(self.sysdir)
        os.symlink(other, self.path("v.service.d"))
        self.fake.vendor.add("v.service")
        raw = {"system": {"v.service": {"dropIn": {"Service": {"Nice": 1}}}}}
        self.assertIn("is a symlink", self.diff(raw)[0])
        self.deploy(raw)
        self.assertEqual(os.listdir(other), [])

    def test_verify_runs_on_the_new_files(self):
        self.fake.vendor.add("v.service")
        raw = {"system": {"a.service": SERVICE, "v.service": {"dropIn": {"Service": {"Nice": 1}}}}}
        self.assertTrue(self.deploy(raw))
        (a_args, a_files), (v_args, v_files) = self.fake.verified
        self.assertEqual(a_args[0], "verify")
        self.assertTrue(a_args[1].endswith("/a.service"))
        self.assertEqual(sorted(a_files), ["a.service", "v.service.d/tools.conf"])
        self.assertEqual(v_args, ["verify", "v.service"])
        self.assertEqual(v_files["v.service.d/tools.conf"], "[Service]\nNice=1\n")
        self.fake.verified.clear()
        self.deploy(raw)
        self.assertEqual(self.fake.verified, [])  # unchanged files are not verified again

    def test_failed_verify_holds_everything(self):
        self.deploy({"system": {"a.service": SERVICE, "old.service": SERVICE}})
        self.fake.calls.clear()
        raw = {"system": {"a.service": {"unit": {"Service": {"BROKEN": "x"}}}}}
        rows = self.diff(raw)
        self.assertTrue(rows[0].startswith("  ! systemd: a.service: not applied, verify failed"))
        self.assertEqual(len(rows), 1, rows)  # nothing else is applied either
        self.assertNotIn(self.tmp, rows[0].split("verify failed")[1])
        self.assertFalse(self.deploy(raw))
        self.assertEqual(self.fake.changing(), [])
        self.assertIn("ExecStart=/usr/bin/true", self.read("a.service"))
        self.assertTrue(os.path.exists(self.path("old.service")))

    def test_no_analyze_refuses_changes(self):
        env = self.env()
        env.analyze = None
        raw = {"system": {"a.service": SERVICE}}
        self.assertFalse(systemd.install_systemd(raw, self.state, env))
        self.assertFalse(os.path.exists(self.path("a.service")))

    def test_protected_units(self):
        errors = systemd.parse_systemd({"system": {"sshd.service": {"mask": True}}}, "/h")[1]
        self.assertIn("refusing to mask", errors[0])
        self.fake.vendor.add("sshd.service")
        self.deploy({"system": {"sshd.service": {"enable": True}}})
        self.assertTrue(self.state["systemd"]["units"]["sshd.service"]["enabled"])
        self.fake.calls.clear()
        drop_in = {"dropIn": {"Service": {"Nice": 1}}}
        self.assertTrue(self.deploy({"system": {"sshd.service": drop_in}}))
        self.assertNotIn(["disable", "--now", "sshd.service"], self.fake.changing())
        self.assertIn("sshd.service", self.fake.enabled)
        self.fake.vendor.add("getty@tty1.service")
        self.deploy({"system": {"getty@tty1.service": {"enable": True}}})
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {}}))
        verbs = [c[0] for c in self.fake.changing()]
        self.assertNotIn("disable", verbs)
        self.assertNotIn("stop", verbs)
        self.assertIn("getty@tty1.service", self.fake.enabled)
        self.assertIn("sshd.service", self.fake.enabled)

    def test_static_unit_gaining_install_is_enabled(self):
        self.deploy({"system": {"a.service": SERVICE}})
        self.fake.static.add("a.service")
        self.fake.calls.clear()
        unit = {"unit": {**SERVICE["unit"], "Install": {"WantedBy": "multi-user.target"}}}
        self.assertTrue(self.deploy({"system": {"a.service": {**unit, "enable": True}}}))
        self.assertIn(["enable", "--now", "a.service"], self.fake.changing())

    def test_static_unit_edit_is_not_enabled(self):
        self.deploy({"system": {"a.service": {**SERVICE, "enable": True}}})
        self.fake.static.add("a.service")
        self.fake.calls.clear()
        unit = {"unit": {"Service": {"Type": "oneshot", "ExecStart": "/usr/bin/false"}}}
        self.assertTrue(self.deploy({"system": {"a.service": {**unit, "enable": True}}}))
        self.assertNotIn("enable", [c[0] for c in self.fake.changing()])

    def test_failed_enable_of_foreign_unit_is_not_owned(self):
        self.fake.vendor.add("v.service")
        self.fake.fail.add(("enable", "v.service"))
        self.assertFalse(self.deploy({"system": {"v.service": {"enable": True}}}))
        self.assertNotIn("enabled", self.state["systemd"]["units"]["v.service"])

    def test_own_unit_file_dropped_for_mask_stops_first(self):
        self.deploy({"system": {"a.service": SERVICE}})
        self.fake.active.add("a.service")
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {"a.service": {"mask": True}}}))
        self.assertEqual(
            self.fake.changing(),
            [["stop", "a.service"], ["daemon-reload"], ["mask", "a.service"],
             ["reset-failed", "a.service"]],
        )  # fmt: skip

    def test_own_unit_file_dropped_for_vendor_unit_restarts_it(self):
        self.deploy({"system": {"v.service": {**SERVICE, "enable": True}}})
        with open(os.path.join(self.vendordir, "v.service"), "w") as f:
            f.write("[Service]\nExecStart=/bin/true\n")
        self.fake.vendor.add("v.service")
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {"v.service": {"enable": True}}}))
        self.assertEqual(self.fake.changing(), [["daemon-reload"], ["try-restart", "v.service"]])
        self.assertTrue(self.state["systemd"]["units"]["v.service"]["enabled"])

    def test_enabled_unit_with_no_file_left_is_stopped_not_enabled(self):
        self.deploy({"system": {"v.service": {**SERVICE, "enable": True}}})
        self.fake.vendor.add("v.service")
        self.fake.enabled.discard("v.service")
        self.fake.calls.clear()
        self.deploy({"system": {"v.service": {"enable": True}}})
        self.assertEqual(
            self.fake.changing(),
            [["stop", "v.service"], ["daemon-reload"], ["reset-failed", "v.service"]],
        )

    def test_templates(self):
        errors = systemd.parse_systemd(
            {"system": {"t@.service": {**SERVICE, "enable": True}}}, "/h"
        )[1]
        self.assertIn("template only takes", errors[0])
        self.assertTrue(self.deploy({"system": {"t@.service": SERVICE}}))
        self.assertEqual(self.fake.calls, [["daemon-reload"]])
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {}}))
        self.assertEqual(self.fake.calls, [["daemon-reload"]])
        self.assertNotIn("systemd", self.state)

    def test_blocked_tracked_unit_keeps_its_record(self):
        self.fake.vendor.add("v.service")
        conf = os.path.join(self.tmp, "c")
        open(conf, "w").close()
        raw = {"system": {"v.service": {"dropIn": {"Service": {"Nice": 1}}, "restartOn": [conf]}}}
        self.deploy(raw)
        before = dict(self.state["systemd"]["units"]["v.service"])
        os.unlink(self.path("v.service.d", "tools.conf"))
        os.mkdir(self.path("v.service.d", "tools.conf"))
        self.deploy(raw)
        self.assertEqual(self.state["systemd"]["units"]["v.service"], before)

    def vendor(self, name):
        self.fake.vendor.add(name)
        with open(os.path.join(self.vendordir, name), "w") as f:
            f.write("[Service]\nExecStart=/usr/bin/sshd -D\n")

    def test_override_of_vendor_unit_dropped_restarts_not_stops(self):
        self.vendor("sshd.service")
        self.fake.enabled.add("sshd.service")
        self.fake.active.add("sshd.service")
        own = {"unit": {"Service": {"ExecStart": "/usr/bin/sshd -D -e"}}}
        self.deploy({"system": {"sshd.service": own}})
        self.fake.calls.clear()
        drop_in = {"dropIn": {"Service": {"Nice": 1}}}
        self.assertTrue(self.deploy({"system": {"sshd.service": drop_in}}))
        verbs = [c[0] for c in self.fake.changing()]
        self.assertNotIn("stop", verbs)
        self.assertIn(["try-restart", "sshd.service"], self.fake.changing())
        self.deploy({"system": {"sshd.service": own}})
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {}}))
        self.assertEqual(self.fake.changing(), [["daemon-reload"], ["try-restart", "sshd.service"]])
        self.assertIn("sshd.service", self.fake.active)

    def test_protected_override_dropped_keeps_running(self):
        self.vendor("sshd.service")
        self.fake.active.add("sshd.service")
        own = {"unit": {"Service": {"ExecStart": "/usr/bin/sshd -D -e"}}, "enable": True}
        self.deploy({"system": {"sshd.service": own}})
        self.fake.calls.clear()
        self.assertTrue(
            self.deploy({"system": {"sshd.service": {"dropIn": {"Service": {"Nice": 1}}}}})
        )
        verbs = [c[0] for c in self.fake.changing()]
        self.assertNotIn("disable", verbs)
        self.assertNotIn("stop", verbs)
        self.assertIn("sshd.service", self.fake.active)

    def test_protected_own_unit_removed_is_not_stopped(self):
        self.fake.active.add("tailscaled.service")
        self.deploy({"system": {"tailscaled.service": SERVICE}})
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {}}))
        self.assertNotIn("stop", [c[0] for c in self.fake.changing()])
        self.assertIn("tailscaled.service", self.fake.active)

    def test_protected_own_unit_removed_is_not_restarted(self):
        self.fake.active.add("tailscaled.service")
        self.deploy(
            {"system": {"tailscaled.service": {**SERVICE, "dropIn": {"Service": {"Nice": 1}}}}}
        )
        self.fake.calls.clear()
        raw = {"system": {"tailscaled.service": {"dropIn": {"Service": {"Nice": 1}}}}}
        self.assertTrue(self.deploy(raw))
        self.assertEqual(self.fake.changing(), [["daemon-reload"]])
        self.assertNotIn("pending", self.state["systemd"]["units"]["tailscaled.service"])
        self.deploy({"system": {"tailscaled.service": {**SERVICE}}})
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {}}))
        self.assertEqual(self.fake.changing(), [["daemon-reload"]])
        self.assertNotIn("systemd", self.state)

    def test_protected_own_unit_removal_retried_after_failed_reload(self):
        self.fake.active.add("tailscaled.service")
        self.deploy({"system": {"tailscaled.service": SERVICE}})
        self.fake.fail.add(("daemon-reload", None))
        self.assertFalse(self.deploy({"system": {}}))
        self.fake.fail.clear()
        self.fake.need_reload.add("tailscaled.service")
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {}}))
        self.assertEqual(self.fake.changing(), [["daemon-reload"]])
        self.assertNotIn("systemd", self.state)

    def test_pending_stopped_oneshot_is_not_started_again(self):
        unit = {"unit": {**SERVICE["unit"], "Install": {"WantedBy": "multi-user.target"}}}
        self.deploy({"system": {"a.service": {**unit, "enable": True}}})
        self.fake.active.discard("a.service")
        self.state["systemd"]["units"]["a.service"]["pending"] = True
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {"a.service": {**unit, "enable": True}}}))
        self.assertEqual(self.fake.changing(), [])

    def test_enable_that_did_not_start_is_retried(self):
        unit = {"unit": {**SERVICE["unit"], "Install": {"WantedBy": "multi-user.target"}}}
        raw = {"system": {"a.service": {**unit, "enable": True}}}
        self.fake.no_start.add("a.service")
        self.assertFalse(self.deploy(raw))
        self.assertIn("a.service", self.fake.enabled)
        self.assertTrue(self.state["systemd"]["units"]["a.service"]["enabled"])
        self.fake.calls.clear()
        self.assertFalse(self.deploy(raw))
        self.assertEqual(self.fake.changing(), [["enable", "--now", "a.service"]])
        self.fake.no_start.clear()
        self.fake.calls.clear()
        self.assertTrue(self.deploy(raw))
        self.assertEqual(self.fake.changing(), [["enable", "--now", "a.service"]])
        self.assertIn("a.service", self.fake.active)
        self.assertNotIn("unstarted", self.state["systemd"]["units"]["a.service"])
        self.fake.calls.clear()
        self.assertTrue(self.deploy(raw))
        self.assertEqual(self.fake.changing(), [])

    def test_template_unit_change_skips_instance_with_own_unit_file(self):
        raw = {"system": {"t@one.service": SERVICE, "t@.service": SERVICE}}
        self.assertTrue(self.deploy(raw))
        self.fake.active.add("t@one.service")
        self.fake.calls.clear()
        unit = {"unit": {"Service": {"Type": "oneshot", "ExecStart": "/usr/bin/false"}}}
        self.assertTrue(self.deploy({"system": {**raw["system"], "t@.service": unit}}))
        self.assertEqual(self.fake.changing(), [["daemon-reload"]])
        self.fake.calls.clear()
        drop_in = {**unit, "dropIn": {"Service": {"Nice": 5}}}
        self.assertTrue(self.deploy({"system": {**raw["system"], "t@.service": drop_in}}))
        restart = [["daemon-reload"], ["try-restart", "t@one.service"]]
        self.assertEqual(self.fake.changing(), restart)

    def test_file_matching_next_version_stays_owned(self):
        self.assertTrue(self.deploy({"system": {"a.service": SERVICE}}))
        nxt = {"unit": {"Service": {"Type": "oneshot", "ExecStart": "/usr/bin/false"}}}
        with open(self.path("a.service"), "wb") as f:
            f.write(systemd.render(nxt["unit"], "w"))
        self.assertTrue(self.deploy({"system": {"a.service": nxt}}))
        self.assertNotIn("adopted", self.state["systemd"]["units"]["a.service"])
        self.assertTrue(self.deploy({"system": {}}))
        self.assertFalse(os.path.exists(self.path("a.service")))

    def test_pending_static_unit_is_not_enabled(self):
        self.deploy({"system": {"a.service": SERVICE}})
        self.fake.static.add("a.service")
        self.state["systemd"]["units"]["a.service"]["pending"] = True
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {"a.service": {**SERVICE, "enable": True}}}))
        self.assertEqual(self.fake.changing(), [])
        self.assertNotIn("enabled", self.state["systemd"]["units"]["a.service"])

    def test_template_change_restarts_its_instances(self):
        self.fake.vendor.add("t@one.service")
        raw = {"system": {"t@one.service": {"enable": True}, "t@.service": SERVICE}}
        self.deploy(raw)
        self.assertIn("t@one.service", self.fake.active)
        self.fake.calls.clear()
        unit = {"unit": {"Service": {"Type": "oneshot", "ExecStart": "/usr/bin/false"}}}
        self.assertTrue(self.deploy({"system": {**raw["system"], "t@.service": unit}}))
        self.assertEqual(
            self.fake.changing(), [["daemon-reload"], ["try-restart", "t@one.service"]]
        )

    def test_failed_instance_restart_after_template_change_is_retried(self):
        self.fake.vendor.add("t@one.service")
        raw = {"system": {"t@one.service": {"enable": True}, "t@.service": SERVICE}}
        self.deploy(raw)
        unit = {"unit": {"Service": {"Type": "oneshot", "ExecStart": "/usr/bin/false"}}}
        changed = {"system": {**raw["system"], "t@.service": unit}}
        self.fake.fail.add(("try-restart", "t@one.service"))
        self.assertFalse(self.deploy(changed))
        self.fake.fail.clear()
        self.fake.calls.clear()
        self.assertTrue(self.deploy(changed))
        self.assertEqual(self.fake.changing(), [["try-restart", "t@one.service"]])

    def test_socket_verified_with_its_service(self):
        raw = {
            "system": {
                "foo.socket": {"unit": {"Socket": {"ListenStream": "1234"}}},
                "foo.service": SERVICE,
            }
        }
        self.assertTrue(self.deploy(raw))
        (sock_args, sock_files), _service = self.fake.verified
        self.assertTrue(sock_args[1].endswith("/foo.socket"))
        self.assertEqual(sorted(sock_files), ["foo.service", "foo.socket"])

    def socket_pair(self, port="1234", exec_start="/usr/bin/true"):
        return {
            "system": {
                "foo.socket": {"unit": {"Socket": {"ListenStream": port}}},
                "foo.service": {"unit": {"Service": {"ExecStart": exec_start}}},
            }
        }

    def test_changed_socket_restarts_with_its_running_service(self):
        self.assertTrue(self.deploy(self.socket_pair()))
        self.fake.active |= {"foo.socket", "foo.service"}
        self.fake.calls.clear()
        raw = self.socket_pair(port="4321")
        self.assertEqual(
            self.diff(raw)[-2:],
            [
                f"  ~ restart system/foo.socket ({self.path('foo.socket')} changed)",
                f"  ~ restart system/foo.service ({self.path('foo.socket')} changed)",
            ],
        )
        self.assertTrue(self.deploy(raw))
        self.assertEqual(
            self.fake.changing(),
            [["daemon-reload"], ["stop", "foo.service"], ["restart", "foo.socket"],
             ["start", "foo.service"]],
        )  # fmt: skip
        self.assertIn("foo.service", self.fake.active)

    def test_changed_service_restarts_its_running_socket(self):
        self.assertTrue(self.deploy(self.socket_pair()))
        self.fake.active |= {"foo.socket", "foo.service"}
        self.fake.calls.clear()
        self.assertTrue(self.deploy(self.socket_pair(exec_start="/usr/bin/false")))
        self.assertEqual(
            self.fake.changing(),
            [["daemon-reload"], ["stop", "foo.service"], ["restart", "foo.socket"],
             ["start", "foo.service"]],
        )  # fmt: skip

    def test_changed_socket_with_idle_service_restarts_alone(self):
        self.assertTrue(self.deploy(self.socket_pair()))
        self.fake.active.add("foo.socket")
        self.fake.calls.clear()
        self.assertTrue(self.deploy(self.socket_pair(port="4321")))
        self.assertEqual(self.fake.changing(), [["daemon-reload"], ["try-restart", "foo.socket"]])

    def test_failed_service_stop_holds_socket_restart(self):
        self.assertTrue(self.deploy(self.socket_pair()))
        self.fake.active |= {"foo.socket", "foo.service"}
        self.fake.fail.add(("stop", "foo.service"))
        self.fake.calls.clear()
        self.assertFalse(self.deploy(self.socket_pair(port="4321")))
        self.assertEqual(self.fake.changing(), [["daemon-reload"], ["stop", "foo.service"]])
        units = self.state["systemd"]["units"]
        self.assertTrue(units["foo.socket"]["pending"])

    def test_sockets_sharing_a_service_restart_together(self):
        raw = self.socket_pair()
        raw["system"]["bar.socket"] = {
            "unit": {"Socket": {"ListenStream": "99", "Service": "foo.service"}}
        }
        self.assertTrue(self.deploy(raw))
        self.fake.active |= {"foo.socket", "bar.socket", "foo.service"}
        self.fake.calls.clear()
        raw["system"]["foo.socket"]["unit"]["Socket"]["ListenStream"] = "4321"
        raw["system"]["bar.socket"]["unit"]["Socket"]["ListenStream"] = "98"
        self.fake.socket_service = {"bar.socket": "foo.service"}
        self.assertTrue(self.deploy(raw))
        self.assertEqual(
            self.fake.changing(),
            [["daemon-reload"], ["stop", "foo.service"], ["restart", "foo.socket"],
             ["restart", "bar.socket"], ["start", "foo.service"]],
        )  # fmt: skip

    def test_drop_in_socket_resolves_service_from_vendor_unit(self):
        with open(os.path.join(self.vendordir, "v.socket"), "w") as f:
            f.write("[Socket]\nListenStream=1\nService=vd.service\n")
        self.fake.vendor |= {"v.socket", "vd.service"}
        raw = {"system": {"v.socket": {"dropIn": {"Socket": {"Backlog": 5}}}}}
        self.assertTrue(self.deploy(raw))
        self.fake.active |= {"v.socket", "vd.service"}
        self.fake.socket_service = {"v.socket": "vd.service"}
        self.fake.calls.clear()
        raw["system"]["v.socket"]["dropIn"]["Socket"]["Backlog"] = 6
        self.assertTrue(self.deploy(raw))
        self.assertEqual(
            self.fake.changing(),
            [["daemon-reload"], ["stop", "vd.service"], ["restart", "v.socket"],
             ["start", "vd.service"]],
        )  # fmt: skip

    def test_blocked_socket_is_not_restarted_with_its_service(self):
        self.assertTrue(self.deploy(self.socket_pair()))
        self.fake.active |= {"foo.socket", "foo.service"}
        other = os.path.join(self.tmp, "other.socket")
        with open(other, "w") as f:
            f.write("[Socket]\nListenStream=1\n")
        os.remove(self.path("foo.socket"))
        os.symlink(other, self.path("foo.socket"))
        self.fake.calls.clear()
        self.deploy(self.socket_pair(exec_start="/usr/bin/false"))
        self.assertEqual(self.fake.changing(), [["daemon-reload"], ["try-restart", "foo.service"]])

    def test_failed_socket_restart_keeps_group_pending(self):
        self.assertTrue(self.deploy(self.socket_pair()))
        self.fake.active |= {"foo.socket", "foo.service"}
        self.fake.fail.add(("restart", "foo.socket"))
        self.fake.calls.clear()
        self.assertFalse(self.deploy(self.socket_pair(port="4321"), owed={"foo.service": ["x"]}))
        self.assertIn(["start", "foo.service"], self.fake.changing())
        units = self.state["systemd"]["units"]
        self.assertTrue(units["foo.socket"]["pending"])
        self.assertTrue(units["foo.service"]["pending"])

    def test_failed_service_start_is_retried_through_its_socket(self):
        with open(os.path.join(self.vendordir, "v.service"), "w") as f:
            f.write("[Service]\nExecStart=/bin/true\n")
        self.fake.vendor.add("v.service")
        raw = {"system": {"v.socket": {"unit": {"Socket": {"ListenStream": "1"}}}}}
        self.assertTrue(self.deploy(raw))
        self.fake.active |= {"v.socket", "v.service"}
        self.fake.fail.add(("start", "v.service"))
        raw["system"]["v.socket"]["unit"]["Socket"]["ListenStream"] = "2"
        self.assertFalse(self.deploy(raw))
        self.assertNotIn("v.service", self.fake.active)
        self.assertTrue(self.state["systemd"]["units"]["v.socket"]["pending"])
        self.fake.fail.clear()
        self.fake.calls.clear()
        self.assertTrue(self.deploy(raw))
        self.assertEqual(
            self.fake.changing(),
            [["stop", "v.service"], ["restart", "v.socket"], ["start", "v.service"]],
        )
        self.assertIn("v.service", self.fake.active)
        self.assertEqual(self.state["systemd"]["units"]["v.socket"], {"unit": mock.ANY})
        self.fake.calls.clear()
        self.assertTrue(self.deploy(raw))
        self.assertEqual(self.fake.changing(), [])

    def test_removed_socket_drop_in_restarts_with_its_service(self):
        with open(os.path.join(self.vendordir, "v.socket"), "w") as f:
            f.write("[Socket]\nListenStream=1\n")
        self.fake.vendor |= {"v.socket", "v.service"}
        drop_in = {"dropIn": {"Socket": {"Backlog": 5}}}
        self.assertTrue(self.deploy({"system": {"v.socket": drop_in}}))
        self.fake.active |= {"v.socket", "v.service"}
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {}}))
        self.assertEqual(
            self.fake.changing(),
            [["daemon-reload"], ["stop", "v.service"], ["restart", "v.socket"],
             ["start", "v.service"]],
        )  # fmt: skip

    def test_socket_service_comes_from_systemd(self):
        os.makedirs(self.sysdir)
        with open(self.path("v.socket"), "w") as f:
            f.write("[Socket]\nListenStream=1\n")
        self.fake.vendor.add("custom.service")
        self.fake.socket_service = {"v.socket": "custom.service"}
        raw = {"system": {"v.socket": {"dropIn": {"Socket": {"Backlog": 5}}}}}
        self.assertTrue(self.deploy(raw))
        self.fake.active |= {"v.socket", "custom.service"}
        self.fake.calls.clear()
        raw["system"]["v.socket"]["dropIn"]["Socket"]["Backlog"] = 6
        self.assertTrue(self.deploy(raw))
        self.assertEqual(
            self.fake.changing(),
            [["daemon-reload"], ["stop", "custom.service"], ["restart", "v.socket"],
             ["start", "custom.service"]],
        )  # fmt: skip

    def test_enabled_socket_starts_before_its_service(self):
        raw = self.socket_pair()
        raw["system"] = {
            "foo.service": {**raw["system"]["foo.service"], "enable": True},
            "foo.socket": {**raw["system"]["foo.socket"], "enable": True},
        }
        for u in raw["system"].values():
            u["unit"]["Install"] = {"WantedBy": "multi-user.target"}
        self.assertTrue(self.deploy(raw))
        self.assertEqual(
            self.fake.changing(),
            [["daemon-reload"], ["enable", "--now", "foo.socket"],
             ["enable", "--now", "foo.service"]],
        )  # fmt: skip

    def test_running_disabled_service_is_enabled_and_restarted_with_its_socket(self):
        self.assertTrue(self.deploy(self.socket_pair()))
        self.fake.active |= {"foo.socket", "foo.service"}
        self.fake.calls.clear()
        raw = self.socket_pair(port="4321")
        raw["system"]["foo.service"]["enable"] = True
        self.assertTrue(self.deploy(raw))
        self.assertEqual(
            self.fake.changing(),
            [["daemon-reload"], ["enable", "--now", "foo.service"], ["stop", "foo.service"],
             ["restart", "foo.socket"], ["start", "foo.service"]],
        )  # fmt: skip

    def test_socket_restarts_before_its_enabled_service_starts(self):
        self.assertTrue(self.deploy(self.socket_pair()))
        self.fake.active.add("foo.socket")
        self.fake.calls.clear()
        raw = self.socket_pair(port="4321")
        raw["system"]["foo.service"]["enable"] = True
        self.assertTrue(self.deploy(raw))
        self.assertEqual(
            self.fake.changing(),
            [["daemon-reload"], ["try-restart", "foo.socket"], ["enable", "--now", "foo.service"]],
        )

    def test_enabled_socket_with_running_service_is_coordinated(self):
        raw = self.socket_pair()
        raw["system"]["foo.socket"]["unit"]["Install"] = {"WantedBy": "sockets.target"}
        self.assertTrue(self.deploy(raw))
        self.fake.active.add("foo.service")
        self.fake.calls.clear()
        raw["system"]["foo.socket"]["enable"] = True
        self.assertTrue(self.deploy(raw))
        self.assertEqual(
            self.fake.changing(),
            [["stop", "foo.service"], ["enable", "--now", "foo.socket"],
             ["start", "foo.service"]],
        )  # fmt: skip
        self.assertEqual(self.fake.active, {"foo.socket", "foo.service"})

    def test_failed_coordinated_socket_enable_is_retried(self):
        raw = self.socket_pair()
        raw["system"]["foo.socket"]["unit"]["Install"] = {"WantedBy": "sockets.target"}
        self.assertTrue(self.deploy(raw))
        self.fake.active.add("foo.service")
        self.fake.no_start.add("foo.socket")
        raw["system"]["foo.socket"]["enable"] = True
        self.assertFalse(self.deploy(raw))
        self.fake.no_start.clear()
        self.fake.calls.clear()
        self.assertTrue(self.deploy(raw))
        self.assertIn(["enable", "--now", "foo.socket"], self.fake.changing())
        self.assertIn("foo.socket", self.fake.active)

    def test_new_socket_with_running_service_is_coordinated(self):
        raw = self.socket_pair()
        sock = raw["system"].pop("foo.socket")
        self.assertTrue(self.deploy(raw))
        self.fake.active.add("foo.service")
        self.fake.calls.clear()
        sock["unit"]["Install"] = {"WantedBy": "sockets.target"}
        raw["system"]["foo.socket"] = {**sock, "enable": True}
        self.assertTrue(self.deploy(raw))
        self.assertEqual(
            self.fake.changing(),
            [["daemon-reload"], ["stop", "foo.service"], ["enable", "--now", "foo.socket"],
             ["start", "foo.service"]],
        )  # fmt: skip

    def test_socket_pairs_with_the_service_it_is_changed_to(self):
        raw = self.socket_pair()
        raw["system"]["foo.socket"]["unit"]["Socket"]["Service"] = "a.service"
        raw["system"]["a.service"] = SERVICE
        raw["system"]["b.service"] = SERVICE
        self.fake.socket_service = {"foo.socket": "a.service"}
        self.assertTrue(self.deploy(raw))
        self.fake.active |= {"foo.socket", "a.service", "b.service"}
        self.fake.calls.clear()
        raw["system"]["foo.socket"]["unit"]["Socket"]["Service"] = "b.service"
        self.fake.reload_socket_service = {"foo.socket": "b.service"}
        self.assertTrue(self.deploy(raw))
        self.assertEqual(
            self.fake.changing(),
            [["daemon-reload"], ["stop", "a.service"], ["stop", "b.service"],
             ["restart", "foo.socket"], ["start", "b.service"]],
        )  # fmt: skip

    def test_running_disabled_socket_enabled_and_changed_is_restarted(self):
        raw = self.socket_pair()
        raw["system"]["foo.socket"]["unit"]["Install"] = {"WantedBy": "sockets.target"}
        self.assertTrue(self.deploy(raw))
        self.fake.active |= {"foo.socket", "foo.service"}
        self.fake.calls.clear()
        raw["system"]["foo.socket"]["unit"]["Socket"]["ListenStream"] = "4321"
        raw["system"]["foo.socket"]["enable"] = True
        self.assertTrue(self.deploy(raw))
        self.assertEqual(
            self.fake.changing(),
            [["daemon-reload"], ["enable", "--now", "foo.socket"], ["stop", "foo.service"],
             ["restart", "foo.socket"], ["start", "foo.service"]],
        )  # fmt: skip

    def test_removed_drop_in_service_pairs_socket_with_what_is_left(self):
        with open(os.path.join(self.vendordir, "v.socket"), "w") as f:
            f.write("[Socket]\nListenStream=1\n")
        self.fake.vendor |= {"v.socket", "v.service", "alt.service"}
        raw = {"system": {"v.socket": {"dropIn": {"Socket": {"Service": "alt.service"}}}}}
        self.fake.socket_service = {"v.socket": "alt.service"}
        self.assertTrue(self.deploy(raw))
        self.fake.active |= {"v.socket", "v.service", "alt.service"}
        self.fake.reload_socket_service = {"v.socket": "v.service"}
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {}}))
        self.assertEqual(
            self.fake.changing(),
            [["daemon-reload"], ["stop", "alt.service"], ["stop", "v.service"],
             ["restart", "v.socket"], ["start", "v.service"]],
        )  # fmt: skip

    def failed_group(self):
        """v.socket and the vendor v.service, which tools stopped and could not start."""
        with open(os.path.join(self.vendordir, "v.service"), "w") as f:
            f.write("[Service]\nExecStart=/bin/true\n")
        self.fake.vendor.add("v.service")
        raw = {"system": {"v.socket": {"unit": {"Socket": {"ListenStream": "1"}}}}}
        self.assertTrue(self.deploy(raw))
        self.fake.active |= {"v.socket", "v.service"}
        self.fake.fail.add(("start", "v.service"))
        raw["system"]["v.socket"]["unit"]["Socket"]["ListenStream"] = "2"
        self.assertFalse(self.deploy(raw))
        self.assertEqual(
            self.state["systemd"]["units"]["v.socket"]["restartService"], ["v.service"]
        )
        self.fake.fail.clear()
        self.fake.calls.clear()
        return raw

    def test_marker_for_a_service_gone_is_dropped(self):
        raw = self.failed_group()
        self.fake.vendor.discard("v.service")
        os.remove(os.path.join(self.vendordir, "v.service"))
        self.assertTrue(self.deploy(raw))
        self.assertNotIn("restartService", self.state["systemd"]["units"]["v.socket"])
        self.assertNotIn(["stop", "v.service"], self.fake.changing())

    def test_marker_for_another_service_starts_it(self):
        raw = self.failed_group()
        self.fake.vendor.add("w.service")
        raw["system"]["v.socket"]["unit"]["Socket"]["Service"] = "w.service"
        self.fake.reload_socket_service = {"v.socket": "w.service"}
        self.assertTrue(self.deploy(raw))
        self.assertIn(["start", "v.service"], self.fake.changing())
        self.assertIn("v.service", self.fake.active)
        self.assertNotIn("restartService", self.state["systemd"]["units"]["v.socket"])
        self.fake.calls.clear()
        self.assertTrue(self.deploy(raw))
        self.assertEqual(self.fake.changing(), [])

    def test_marker_for_a_service_being_masked_is_dropped(self):
        raw = self.failed_group()
        raw["system"]["v.service"] = {"mask": True}
        self.assertTrue(self.deploy(raw))
        self.assertNotIn(["start", "v.service"], self.fake.changing())
        self.assertNotIn("restartService", self.state["systemd"]["units"]["v.socket"])

    def test_removed_socket_keeps_marker_until_its_service_starts(self):
        self.failed_group()
        self.fake.fail.add(("start", "v.service"))
        self.assertFalse(self.deploy({"system": {}}))
        self.assertEqual(
            self.state["systemd"]["units"]["v.socket"]["restartService"], ["v.service"]
        )
        self.fake.fail.clear()
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {}}))
        self.assertIn(["start", "v.service"], self.fake.changing())
        self.assertNotIn("systemd", self.state)

    def socket_change(self, raw, new, files=(), service="v.service", loaded="alt.service"):
        """Deploy `raw` while systemd pairs v.socket with `loaded`, then `new` once it pairs
        it with `service`."""
        for path, text in files:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(text)
        self.fake.vendor |= {"v.socket", "v.service", "alt.service", "adm.service"}
        self.fake.socket_service = {"v.socket": loaded}
        self.assertTrue(self.deploy(raw))
        self.fake.active |= {"v.socket", "v.service", "alt.service", "adm.service"}
        self.fake.reload_socket_service = {"v.socket": service}
        self.fake.calls.clear()
        self.assertTrue(self.deploy(new))
        old = [["stop", loaded]] if loaded != service else []  # it may hold the listener
        self.assertEqual(
            self.fake.changing(),
            [["daemon-reload"], *old, ["stop", service], ["restart", "v.socket"],
             ["start", service]],
        )  # fmt: skip

    def test_own_socket_unit_shadows_the_vendor_one(self):
        vendor = (os.path.join(self.vendordir, "v.socket"), "[Socket]\nService=adm.service\n")
        unit = {"Socket": {"ListenStream": "1", "Service": "alt.service"}}
        raw = {"system": {"v.socket": {"unit": unit}}}
        new = {"system": {"v.socket": {"unit": {"Socket": {"ListenStream": "2"}}}}}
        self.socket_change(raw, new, [vendor])

    def test_removed_drop_in_falls_back_to_unmanaged_local_unit(self):
        local = (self.path("v.socket"), "[Socket]\nListenStream=1\nService=adm.service\n")
        raw = {"system": {"v.socket": {"dropIn": {"Socket": {"Service": "alt.service"}}}}}
        self.socket_change(raw, {"system": {}}, [local], "adm.service")

    def test_later_drop_in_overrides_tools_service(self):
        files = [
            (os.path.join(self.vendordir, "v.socket"), "[Socket]\nListenStream=1\n"),
            (self.path("v.socket.d", "zz-admin.conf"), "[Socket]\nService=adm.service\n"),
        ]
        raw = {"system": {"v.socket": {"dropIn": {"Socket": {"Backlog": 5}}}}}
        new = {"system": {"v.socket": {"dropIn": {"Socket": {"Service": "alt.service"}}}}}
        self.socket_change(raw, new, files, "adm.service", loaded="adm.service")

    def test_own_socket_unit_over_vendor_service_pairs_with_the_default(self):
        vendor = (os.path.join(self.vendordir, "v.socket"), "[Socket]\nService=adm.service\n")
        new = {"system": {"v.socket": {"unit": {"Socket": {"ListenStream": "2"}}}}}
        self.socket_change({"system": {}}, new, [vendor], loaded="adm.service")

    def test_removed_own_socket_unit_falls_back_to_vendor_service(self):
        vendor = (os.path.join(self.vendordir, "v.socket"), "[Socket]\nService=adm.service\n")
        raw = {"system": {"v.socket": {"unit": {"Socket": {"ListenStream": "2"}}}}}
        self.socket_change(raw, {"system": {}}, [vendor], "adm.service", loaded="v.service")

    def test_foreign_tools_conf_keeps_its_service(self):
        files = [
            (os.path.join(self.vendordir, "v.socket"), "[Socket]\nListenStream=1\n"),
            (self.path("v.socket.d", "tools.conf"), "[Socket]\nService=adm.service\n"),
        ]
        raw = {"system": {"v.socket": {"unit": {"Socket": {"Service": "alt.service"}}}}}
        new = {"system": {"v.socket": {"unit": {"Socket": {"ListenStream": "2"}}}}}
        self.socket_change(raw, new, files, "adm.service", loaded="adm.service")

    def test_removed_drop_in_shows_lower_tools_conf(self):
        lower = os.path.join(self.vendordir, "v.socket.d", "tools.conf")
        files = [
            (os.path.join(self.vendordir, "v.socket"), "[Socket]\nListenStream=1\n"),
            (lower, "[Socket]\nService=adm.service\n"),
        ]
        raw = {"system": {"v.socket": {"dropIn": {"Socket": {"Service": "alt.service"}}}}}
        self.socket_change(raw, {"system": {}}, files, "adm.service")

    def test_template_service_change_pairs_instance_with_the_new_service(self):
        self.fake.vendor |= {"a.service", "b.service"}
        sock = {"unit": {"Socket": {"ListenStream": "1", "Service": "a.service"}}}
        instance = {"dropIn": {"Socket": {"Backlog": 5}}}
        raw = {"system": {"s@.socket": sock, "s@one.socket": instance}}
        self.fake.socket_service = {"s@one.socket": "a.service"}
        self.assertTrue(self.deploy(raw))
        self.fake.active |= {"s@one.socket", "a.service", "b.service"}
        self.fake.reload_socket_service = {"s@one.socket": "b.service"}
        self.fake.calls.clear()
        sock["unit"]["Socket"]["Service"] = "b.service"
        self.assertTrue(self.deploy(raw))
        self.assertEqual(
            self.fake.changing(),
            [["daemon-reload"], ["stop", "a.service"], ["stop", "b.service"],
             ["restart", "s@one.socket"], ["start", "b.service"]],
        )  # fmt: skip

    def protected_socket_change(self, socket, service):
        """A drop-in change on `socket`, whose running `service` tools never stops."""
        with open(os.path.join(self.vendordir, socket), "w") as f:
            f.write("[Socket]\nListenStream=1\n")
        self.fake.vendor |= {socket, service}
        self.fake.socket_service = {socket: service}
        raw = {"system": {socket: {"dropIn": {"Socket": {"Backlog": 5}}}}}
        self.assertTrue(self.deploy(raw))
        self.fake.active |= {socket, service}
        self.fake.calls.clear()
        raw["system"][socket]["dropIn"]["Socket"]["Backlog"] = 6
        self.assertIn(
            f"  ! system/{socket}: takes effect after reboot ({service} is never stopped)",
            self.diff(raw),
        )
        self.fake.calls.clear()
        self.assertTrue(self.deploy(raw))
        self.assertEqual(self.fake.changing(), [["daemon-reload"]])
        self.assertNotIn("pending", self.state["systemd"]["units"][socket])
        self.assertIn(service, self.fake.active)

    def test_owed_restart_of_protected_socket_is_settled(self):
        self.protected_socket_change("dbus.socket", "dbus.service")
        self.fake.calls.clear()
        done = set()
        raw = {"system": {"dbus.socket": {"dropIn": {"Socket": {"Backlog": 6}}}}}
        self.assertTrue(self.deploy(raw, owed={"dbus.socket": ["files/x"]}, done=done))
        self.assertEqual(done, {"dbus.socket"})
        self.assertEqual(self.fake.changing(), [])

    def test_protected_socket_enabled_while_its_service_runs_is_only_linked(self):
        self.fake.vendor |= {"sshd.socket", "sshd.service"}
        self.fake.active.add("sshd.service")
        raw = {"system": {"sshd.socket": {"enable": True}}}
        rows = self.diff(raw)
        self.assertIn("  ~ enable system/sshd.socket", rows)
        self.assertIn(
            "  ! system/sshd.socket: takes effect after reboot (sshd.service is never stopped)",
            rows,
        )
        self.fake.calls.clear()
        self.assertTrue(self.deploy(raw))
        self.assertEqual(self.fake.changing(), [["enable", "sshd.socket"]])
        self.fake.calls.clear()
        self.assertTrue(self.deploy(raw))
        self.assertEqual(self.fake.changing(), [])

    def test_accept_socket_ignores_per_connection_triggers(self):
        with open(os.path.join(self.vendordir, "v.socket"), "w") as f:
            f.write("[Socket]\nListenStream=1\nAccept=yes\n")
        self.fake.vendor |= {"v.socket", "v@.service"}
        self.fake.socket_service = {"v.socket": "v@1-2.service"}
        self.fake.accept.add("v.socket")
        raw = {"system": {"v.socket": {"dropIn": {"Socket": {"Backlog": 5}}}}}
        self.assertTrue(self.deploy(raw))
        self.fake.active |= {"v.socket", "v@1-2.service"}
        self.fake.calls.clear()
        raw["system"]["v.socket"]["dropIn"]["Socket"]["Backlog"] = 6
        self.assertTrue(self.deploy(raw))
        self.assertEqual(self.fake.changing(), [["daemon-reload"], ["try-restart", "v.socket"]])

    def test_service_specifiers_are_expanded(self):
        self.assertEqual(systemd._expand("w@%i.service", "s-x@one.socket"), "w@one.service")
        self.assertEqual(systemd._expand("%p-%j-%N.service", "s-x@a.socket"), "s-x-x-s-x@a.service")
        self.fake.vendor |= {"w@one.service", "x@one.service"}
        sock = {"unit": {"Socket": {"ListenStream": "1", "Service": "w@%i.service"}}}
        instance = {"dropIn": {"Socket": {"Backlog": 5}}}
        raw = {"system": {"s@.socket": sock, "s@one.socket": instance}}
        self.fake.socket_service = {"s@one.socket": "w@one.service"}
        self.assertTrue(self.deploy(raw))
        self.fake.active |= {"s@one.socket", "w@one.service", "x@one.service"}
        self.fake.reload_socket_service = {"s@one.socket": "x@one.service"}
        self.fake.calls.clear()
        sock["unit"]["Socket"]["Service"] = "x@%i.service"
        self.assertTrue(self.deploy(raw))
        self.assertEqual(
            self.fake.changing(),
            [["daemon-reload"], ["stop", "w@one.service"], ["stop", "x@one.service"],
             ["restart", "s@one.socket"], ["start", "x@one.service"]],
        )  # fmt: skip

    def test_old_service_is_stopped_when_the_new_one_is_idle(self):
        raw = self.socket_pair()
        raw["system"]["foo.socket"]["unit"]["Socket"]["Service"] = "a.service"
        raw["system"]["a.service"] = SERVICE
        raw["system"]["b.service"] = SERVICE
        self.fake.socket_service = {"foo.socket": "a.service"}
        self.assertTrue(self.deploy(raw))
        self.fake.active |= {"foo.socket", "a.service"}
        self.fake.reload_socket_service = {"foo.socket": "b.service"}
        self.fake.calls.clear()
        raw["system"]["foo.socket"]["unit"]["Socket"]["Service"] = "b.service"
        self.assertIn("  - stop system/a.service (foo.socket no longer starts it)", self.diff(raw))
        self.fake.calls.clear()
        self.assertTrue(self.deploy(raw))
        self.assertEqual(
            self.fake.changing(),
            [["daemon-reload"], ["stop", "a.service"], ["try-restart", "foo.socket"]],
        )

    def old_service_change(self, config_old=None, enabled=False):
        """foo.socket moves from a.service to b.service (idle) while a.service runs."""
        raw = self.socket_pair()
        raw["system"]["foo.socket"]["unit"]["Socket"]["Service"] = "a.service"
        raw["system"]["a.service"] = config_old or SERVICE
        raw["system"]["b.service"] = SERVICE
        self.fake.socket_service = {"foo.socket": "a.service"}
        self.assertTrue(self.deploy(raw))
        self.fake.active |= {"foo.socket", "a.service"}
        if enabled:
            self.fake.enabled.add("a.service")
        self.fake.reload_socket_service = {"foo.socket": "b.service"}
        self.fake.calls.clear()
        raw["system"]["foo.socket"]["unit"]["Socket"]["Service"] = "b.service"
        return raw

    def test_old_service_enabled_on_its_own_is_started_again(self):
        raw = self.old_service_change(enabled=True)
        self.assertIn(
            "  - stop system/a.service (foo.socket no longer starts it; started again,"
            " it is enabled)",
            self.diff(raw),
        )
        self.fake.calls.clear()
        self.assertTrue(self.deploy(raw))
        self.assertEqual(
            self.fake.changing(),
            [["daemon-reload"], ["stop", "a.service"], ["try-restart", "foo.socket"],
             ["start", "a.service"]],
        )  # fmt: skip
        self.assertIn("a.service", self.fake.active)
        self.fake.calls.clear()
        self.assertTrue(self.deploy(raw))
        self.assertEqual(self.fake.changing(), [])

    def test_old_service_enabled_on_its_own_is_retried_when_its_start_fails(self):
        raw = self.old_service_change(enabled=True)
        self.fake.fail.add(("start", "a.service"))
        self.assertFalse(self.deploy(raw))
        self.assertNotIn("a.service", self.fake.active)
        self.fake.fail.clear()
        self.fake.calls.clear()
        self.assertTrue(self.deploy(raw))
        self.assertEqual(self.fake.changing(), [["start", "a.service"]])
        self.assertIn("a.service", self.fake.active)
        self.fake.calls.clear()
        self.assertTrue(self.deploy(raw))
        self.assertEqual(self.fake.changing(), [])

    def test_old_and_new_service_are_both_retried_when_their_starts_fail(self):
        raw = self.old_service_change(enabled=True)
        self.fake.active.add("b.service")
        self.fake.fail |= {("start", "a.service"), ("start", "b.service")}
        self.assertFalse(self.deploy(raw))
        rec = self.state["systemd"]["units"]["foo.socket"]
        self.assertEqual((rec["restartService"], rec["restartOld"]), (["b.service"], ["a.service"]))
        self.fake.fail.clear()
        self.fake.calls.clear()
        self.assertTrue(self.deploy(raw))
        self.assertIn(["start", "a.service"], self.fake.changing())
        self.assertIn(["start", "b.service"], self.fake.changing())
        self.assertTrue({"a.service", "b.service", "foo.socket"} <= self.fake.active)
        rec = self.state["systemd"]["units"]["foo.socket"]
        self.assertFalse({"restartService", "restartOld"} & set(rec))
        self.fake.calls.clear()
        self.assertTrue(self.deploy(raw))
        self.assertEqual(self.fake.changing(), [])

    def test_old_service_disabled_before_the_retry_stays_stopped(self):
        raw = self.old_service_change(enabled=True)
        self.fake.fail.add(("start", "a.service"))
        self.assertFalse(self.deploy(raw))
        self.fake.fail.clear()
        self.fake.enabled.discard("a.service")
        self.fake.calls.clear()
        self.assertTrue(self.deploy(raw))
        self.assertEqual(self.fake.changing(), [])
        self.assertNotIn("a.service", self.fake.active)
        self.assertNotIn("restartOld", self.state["systemd"]["units"]["foo.socket"])

    def test_old_services_of_successive_switches_are_all_retried(self):
        raw = self.old_service_change(enabled=True)
        self.fake.fail |= {("start", "a.service"), ("start", "b.service")}
        self.assertFalse(self.deploy(raw))
        self.fake.vendor.add("c.service")
        self.fake.active.add("b.service")
        self.fake.enabled.add("b.service")
        self.fake.reload_socket_service = {"foo.socket": "c.service"}
        raw["system"]["foo.socket"]["unit"]["Socket"]["Service"] = "c.service"
        self.assertFalse(self.deploy(raw))
        rec = self.state["systemd"]["units"]["foo.socket"]
        self.assertEqual(rec["restartOld"], ["a.service", "b.service"])
        self.fake.fail.clear()
        self.fake.calls.clear()
        self.assertTrue(self.deploy(raw))
        self.assertIn(["start", "a.service"], self.fake.changing())
        self.assertIn(["start", "b.service"], self.fake.changing())
        self.assertTrue({"a.service", "b.service"} <= self.fake.active)
        self.assertNotIn("restartOld", self.state["systemd"]["units"]["foo.socket"])

    def test_marker_in_the_old_string_form_is_read(self):
        raw = self.old_service_change(enabled=True)
        self.fake.fail.add(("start", "a.service"))
        self.assertFalse(self.deploy(raw))
        self.state["systemd"]["units"]["foo.socket"]["restartOld"] = "a.service"
        self.fake.fail.clear()
        self.fake.calls.clear()
        self.assertTrue(self.deploy(raw))
        self.assertEqual(self.fake.changing(), [["start", "a.service"]])
        self.assertNotIn("restartOld", self.state["systemd"]["units"]["foo.socket"])

    def test_old_service_static_stays_stopped(self):
        raw = self.old_service_change()
        self.fake.static.add("a.service")
        self.assertTrue(self.deploy(raw))
        self.assertEqual(
            self.fake.changing(),
            [["daemon-reload"], ["stop", "a.service"], ["try-restart", "foo.socket"]],
        )
        self.assertNotIn("a.service", self.fake.active)

    def test_old_service_config_enables_is_started_again(self):
        unit = {"unit": {**SERVICE["unit"], "Install": {"WantedBy": "multi-user.target"}}}
        raw = self.old_service_change({**unit, "enable": True})
        self.assertTrue(self.deploy(raw))
        self.assertEqual(
            self.fake.changing(),
            [["daemon-reload"], ["stop", "a.service"], ["try-restart", "foo.socket"],
             ["start", "a.service"]],
        )  # fmt: skip
        self.assertIn("a.service", self.fake.active)

    def test_old_service_config_enables_is_started_even_when_the_socket_fails(self):
        unit = {"unit": {**SERVICE["unit"], "Install": {"WantedBy": "multi-user.target"}}}
        raw = self.old_service_change({**unit, "enable": True})
        self.fake.fail.add(("try-restart", "foo.socket"))
        self.assertFalse(self.deploy(raw))
        self.assertIn(["start", "a.service"], self.fake.changing())
        self.assertIn("a.service", self.fake.active)
        self.fake.fail.clear()
        self.fake.calls.clear()
        self.assertTrue(self.deploy(raw))
        self.assertIn("a.service", self.fake.active)
        self.assertNotIn(["stop", "a.service"], self.fake.changing())

    def test_old_service_is_stopped_before_enabling_its_stopped_socket(self):
        raw = self.old_service_change()
        self.fake.active.discard("foo.socket")
        sock = raw["system"]["foo.socket"]
        sock["unit"]["Install"] = {"WantedBy": "sockets.target"}
        sock["enable"] = True
        self.assertTrue(self.deploy(raw))
        self.assertEqual(
            self.fake.changing(),
            [["daemon-reload"], ["stop", "a.service"], ["enable", "--now", "foo.socket"]],
        )

    def test_old_service_is_stopped_when_the_new_one_is_protected(self):
        raw = self.old_service_change()
        self.fake.vendor.add("sshd.service")
        raw["system"]["foo.socket"]["unit"]["Socket"]["Service"] = "sshd.service"
        self.fake.reload_socket_service = {"foo.socket": "sshd.service"}
        self.assertTrue(self.deploy(raw))
        self.assertEqual(
            self.fake.changing(),
            [["daemon-reload"], ["stop", "a.service"], ["try-restart", "foo.socket"]],
        )

    def test_masked_drop_in_hides_lower_one_of_its_name(self):
        lower = os.path.join(self.vendordir, "v.socket.d")
        os.makedirs(lower)
        with open(os.path.join(lower, "x.conf"), "wb") as f:
            f.write(b"[Socket]\nService=lib.service\n")
        os.makedirs(self.path("v.socket.d"))
        os.symlink(os.devnull, self.path("v.socket.d", "x.conf"))
        keys = systemd._socket_keys(systemd._effective("v.socket", self.env(), {}))
        self.assertEqual(keys, (None, None))

    def test_dash_prefix_and_type_drop_ins_count(self):
        self.assertEqual(
            systemd._dropin_names("foo-bar@x.socket"),
            ["foo-bar@x.socket", "foo-bar@.socket", "foo-.socket", "foo-@x.socket",
             "foo-@.socket"],
        )  # fmt: skip
        self.assertEqual(
            systemd._dropin_names("foo-bar-.socket"), ["foo-bar-.socket", "foo-.socket"]
        )
        for d, text in (("socket.d", "Service=type.service"), ("foo-.socket.d", "Accept=yes")):
            os.makedirs(os.path.join(self.vendordir, d))
            with open(os.path.join(self.vendordir, d, d[:3] + ".conf"), "w") as f:
                f.write(f"[Socket]\n{text}\n")
        keys = systemd._socket_keys(systemd._effective("foo-bar.socket", self.env(), {}))
        self.assertEqual(keys, ("type.service", True))

    def test_drop_ins_go_by_search_path_before_name(self):
        env = self.env()
        os.makedirs(self.path("t@.socket.d"))
        with open(self.path("t@.socket.d", "x.conf"), "wb") as f:
            f.write(b"[Socket]\nService=etc.service\n")
        lower = os.path.join(self.vendordir, "t@one.socket.d")
        os.makedirs(lower)
        with open(os.path.join(lower, "x.conf"), "wb") as f:
            f.write(b"[Socket]\nService=lib.service\n")
        keys = systemd._socket_keys(systemd._effective("t@one.socket", env, {}))
        self.assertEqual(keys, ("etc.service", None))

    def test_protected_socket_change_waits_for_reboot(self):
        self.protected_socket_change("dbus.socket", "dbus.service")

    def test_socket_of_protected_service_change_waits_for_reboot(self):
        self.protected_socket_change("a.socket", "sshd.service")

    def test_verify_does_not_fall_back_to_a_template_being_removed(self):
        raw = {
            "system": {
                "t@one.service": {**SERVICE, "dropIn": {"Service": {"Nice": 1}}},
                "t@.service": SERVICE,
            }
        }
        self.assertTrue(self.deploy(raw))
        self.fake.verified.clear()
        self.deploy({"system": {"t@one.service": {"dropIn": {"Service": {"Nice": 2}}}}})
        ((_args, files),) = self.fake.verified
        self.assertNotIn("t@one.service", files)

    def test_changed_service_with_idle_socket_restarts_alone(self):
        self.assertTrue(self.deploy(self.socket_pair()))
        self.fake.active.add("foo.service")
        self.fake.calls.clear()
        self.assertTrue(self.deploy(self.socket_pair(exec_start="/usr/bin/false")))
        self.assertEqual(self.fake.changing(), [["daemon-reload"], ["try-restart", "foo.service"]])
        self.fake.fail.add(("try-restart", "foo.service"))
        self.assertFalse(self.deploy(self.socket_pair()))
        self.assertTrue(self.state["systemd"]["units"]["foo.service"]["pending"])

    def test_accept_socket_restarts_alone(self):
        raw = self.socket_pair()
        raw["system"]["foo.socket"]["unit"]["Socket"]["Accept"] = True
        self.assertTrue(self.deploy(raw))
        self.fake.active |= {"foo.socket", "foo.service"}
        self.fake.calls.clear()
        raw["system"]["foo.socket"]["unit"]["Socket"]["ListenStream"] = "4321"
        self.assertTrue(self.deploy(raw))
        self.assertEqual(self.fake.changing(), [["daemon-reload"], ["try-restart", "foo.socket"]])

    def test_skipped_file_removal_keeps_ownership(self):
        drop_in = {"dropIn": {"Service": {"Nice": 5}}}
        self.deploy({"system": {"x.service": {**SERVICE, **drop_in}}})
        self.fake.active.add("x.service")
        self.fake.fail.add(("stop", "x.service"))
        self.assertFalse(self.deploy({"system": {"x.service": drop_in}}))
        self.assertIn("unit", self.state["systemd"]["units"]["x.service"])
        self.fake.fail.clear()
        self.assertTrue(self.deploy({"system": {"x.service": drop_in}}))
        self.assertFalse(os.path.exists(self.path("x.service")))
        self.assertNotIn("x.service", self.fake.active)

    def test_failed_reenable_is_retried(self):
        self.deploy({"system": {"backup.timer": TIMER}})
        changed = {**TIMER, "unit": {**TIMER["unit"], "Install": {"WantedBy": "multi-user.target"}}}
        self.fake.fail.add(("reenable", "backup.timer"))
        self.assertFalse(self.deploy({"system": {"backup.timer": changed}}))
        self.fake.fail.clear()
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {"backup.timer": changed}}))
        self.assertIn(["reenable", "backup.timer"], self.fake.changing())
        self.assertNotIn("reenable", self.state["systemd"]["units"]["backup.timer"])
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {"backup.timer": changed}}))
        self.assertEqual(self.fake.changing(), [])

    def test_failed_reenable_is_retried_for_stopped_unit(self):
        self.deploy({"system": {"backup.timer": TIMER}})
        changed = {**TIMER, "unit": {**TIMER["unit"], "Install": {"WantedBy": "multi-user.target"}}}
        self.fake.fail.add(("reenable", "backup.timer"))
        self.assertFalse(self.deploy({"system": {"backup.timer": changed}}))
        self.fake.fail.clear()
        self.fake.active.discard("backup.timer")
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {"backup.timer": changed}}))
        self.assertIn(["reenable", "backup.timer"], self.fake.changing())

    def test_failed_daemon_reload_alone_fails_deploy(self):
        raw = {"system": {"a.service": SERVICE}}
        self.deploy(raw)
        self.fake.need_reload.add("a.service")
        self.fake.fail.add(("daemon-reload", None))
        self.assertFalse(self.deploy(raw))

    def test_failed_daemon_reload_leaves_untouched_units(self):
        self.deploy({"system": {"a.service": SERVICE}})
        self.fake.active.add("a.service")
        self.fake.fail.add(("daemon-reload", None))
        raw = {"system": {"a.service": SERVICE, "b.service": SERVICE}}
        self.assertFalse(self.deploy(raw))
        units = self.state["systemd"]["units"]
        self.assertNotIn("pending", units["a.service"])
        self.assertTrue(units["b.service"]["pending"])
        self.fake.fail.clear()
        self.fake.calls.clear()
        self.assertTrue(self.deploy(raw))
        self.assertNotIn("try-restart", [c[0] for c in self.fake.changing()])

    def test_template_reload_retried_after_failed_daemon_reload(self):
        self.fake.fail.add(("daemon-reload", None))
        self.assertFalse(self.deploy({"system": {"t@.service": SERVICE}}))
        self.fake.fail.clear()
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {"t@.service": SERVICE}}))
        self.assertEqual(self.fake.calls, [["daemon-reload"]])
        self.assertNotIn("pending", self.state["systemd"]["units"]["t@.service"])

    def test_failed_unit_after_drop_in_removal_is_restarted(self):
        self.vendor("v.service")
        self.fake.active.add("v.service")
        self.deploy({"system": {"v.service": {"dropIn": {"Service": {"Nice": 1}}}}})
        self.fake.fail.add(("try-restart", "v.service"))
        self.assertFalse(self.deploy({"system": {}}))
        self.fake.fail.clear()
        self.fake.active.discard("v.service")
        self.fake.failed.add("v.service")
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {}}))
        self.assertEqual(self.fake.changing(), [["restart", "v.service"]])
        self.assertNotIn("systemd", self.state)

    def test_adopted_file_is_left_on_removal(self):
        os.makedirs(self.sysdir)
        with open(self.path("a.service"), "wb") as f:
            f.write(systemd.render(SERVICE["unit"], "w"))
        self.fake.active.add("a.service")
        self.deploy({"system": {"a.service": SERVICE}})
        self.assertEqual(self.state["systemd"]["units"]["a.service"]["adopted"], ["unit"])
        self.deploy({"system": {"a.service": SERVICE}})
        self.assertEqual(self.state["systemd"]["units"]["a.service"]["adopted"], ["unit"])
        self.fake.calls.clear()
        self.assertTrue(self.deploy({"system": {}}))
        self.assertTrue(os.path.exists(self.path("a.service")))
        self.assertEqual(self.fake.changing(), [])
        self.assertNotIn("systemd", self.state)

    def test_search_path_follows_systemd(self):
        root = systemd.Env(euid=0, home="/h")
        self.assertEqual(root.upper_dirs[-1], "/run/systemd/generator.early")
        self.assertEqual(root.vendor_dirs[-1], "/run/systemd/generator.late")
        user = systemd.Env(euid=1000, uid=1000, home="/h", environ={"XDG_RUNTIME_DIR": "/r"})
        self.assertEqual(user.upper_dirs[-1], "/r/systemd/generator.early")
        self.assertEqual(user.vendor_dirs[-1], "/r/systemd/generator.late")
        self.assertEqual(root.vendor_dirs[:3], ("/etc/systemd/system.attached",
                         "/run/systemd/system", "/run/systemd/system.attached"))  # fmt: skip
        self.assertEqual(user.vendor_dirs[0], "/h/.config/systemd/user.attached")
        self.assertIn("/r/systemd/user.attached", user.vendor_dirs)
        dirs = list(user.vendor_dirs)
        self.assertLess(dirs.index("/r/systemd/user"), dirs.index("/r/systemd/user.attached"))
        self.assertLess(dirs.index("/r/systemd/user.attached"), dirs.index("/run/systemd/user"))
        self.assertNotIn("/h/.config/systemd/user", user.upper_dirs + user.vendor_dirs)

    def test_user_vendor_dirs_follow_xdg(self):
        env = systemd.Env(euid=1000, uid=1000, home="/h", environ={"XDG_DATA_DIRS": "/d1:/d2"})
        self.assertIn("/d2/systemd/user", env.vendor_dirs)
        self.assertIn("/etc/xdg/systemd/user", env.vendor_dirs)
        self.assertIn("/h/.local/share/systemd/user", env.vendor_dirs)
        self.assertIn("/run/user/1000/systemd/user", env.vendor_dirs)
        self.assertIn("/run/systemd/generator", systemd.Env(euid=0, home="/h").vendor_dirs)

    def test_failed_stop_keeps_record_and_file(self):
        self.deploy({"system": {"a.service": SERVICE}})
        self.fake.fail.add(("stop", "a.service"))
        self.assertFalse(self.deploy({"system": {}}))
        self.assertTrue(os.path.exists(self.path("a.service")))
        self.assertIn("a.service", self.state["systemd"]["units"])

    def test_config_error_holds_everything(self):
        self.deploy({"system": {"a.service": SERVICE}})
        self.fake.calls.clear()
        self.assertFalse(self.deploy({"system": {"bad": {}}}))
        self.assertTrue(os.path.exists(self.path("a.service")))
        self.assertEqual(self.fake.calls, [])

    def test_user_units_left_to_user(self):
        self.assertTrue(self.deploy({"user": {"a.service": SERVICE}}))
        self.assertEqual(self.fake.calls, [])
        self.assertNotIn("systemd", self.state)


class UserScopeTest(Base):
    def test_removed_unit_goes_to_the_trash(self):
        self.deploy({"user": {"a.service": SERVICE}}, root=False)
        trashed = []
        env = self.env(root=False, trash=lambda p: trashed.append(p) or fsutil.trash(p))
        path = os.path.join(env.user_dir, "a.service")
        self.assertTrue(systemd.install_systemd({"user": {}}, self.state, env))
        self.assertEqual(trashed, [path])
        self.assertFalse(os.path.exists(path))
        self.assertNotIn("systemd", self.state)

    def test_user_units(self):
        raw = {
            "user": {"sync.service": {**SERVICE, "enable": True}},
            "system": {"x.service": SERVICE},
        }
        self.fake.unit_dir = os.path.join(self.home, ".config", "systemd", "user")
        with mock.patch.object(systemd, "log") as log:
            self.assertTrue(self.deploy(raw, root=False))
        self.assertTrue(any("not managed as user" in c.args[0] for c in log.call_args_list))
        self.assertTrue(
            os.path.isfile(os.path.join(self.home, ".config/systemd/user/sync.service"))
        )
        self.assertEqual(self.fake.envs[-1]["XDG_RUNTIME_DIR"], os.path.join(self.runtime, "1000"))
        self.assertFalse(os.path.exists(self.sysdir))

    def test_held_user_restarts_shown_only_for_configured_units(self):
        held = {"a.service": ["files/a"], "gone.service": ["files/g"]}
        raw = {"user": {"a.service": SERVICE}}
        self.deploy(raw, root=False)
        rows = self.diff(raw, root=False, held_owed=held)
        self.assertIn("  ~ restart user/a.service (files/a changed; under sudo tools deploy)", rows)
        self.assertFalse(any("gone.service" in r for r in rows))
        env = self.env(root=False)
        env.is_linux = False
        self.assertEqual(systemd.diff_systemd(raw, self.state, env, held_owed=held), [])

    def test_xdg_config_home(self):
        env = systemd.Env(home="/h", environ={"XDG_CONFIG_HOME": "/cfg"}, euid=1000)
        self.assertEqual(env.user_dir, "/cfg/systemd/user")
        env = systemd.Env(home="/h", environ={"XDG_CONFIG_HOME": "rel"}, euid=1000)
        self.assertEqual(env.user_dir, "/h/.config/systemd/user")

    def test_records_bound_to_unit_dir(self):
        raw = {"user": {"a.service": SERVICE}}
        self.assertTrue(self.deploy(raw, root=False))
        first = self.fake.unit_dir
        self.assertEqual(self.state["systemd"]["dir"], first)
        other = os.path.join(self.tmp, "other-config", "systemd", "user")
        os.makedirs(other)
        with open(os.path.join(other, "a.service"), "w") as f:
            f.write("[Service]\nExecStart=/mine\n")
        env = self.env(root=False, user_dir=other)
        self.fake.calls.clear()
        self.assertFalse(systemd.install_systemd({"user": {}}, self.state, env))
        self.assertIn(f"tracks units in {first}", systemd.diff_systemd({}, self.state, env)[0])
        self.assertTrue(os.path.isfile(os.path.join(other, "a.service")))
        self.assertTrue(os.path.isfile(os.path.join(first, "a.service")))
        self.assertEqual(self.fake.calls, [])

    def test_records_without_dir_are_bound_on_save(self):
        raw = {"user": {"a.service": SERVICE}}
        self.assertTrue(self.deploy(raw, root=False))
        del self.state["systemd"]["dir"]
        self.assertTrue(self.deploy(raw, root=False))
        self.assertEqual(self.state["systemd"]["dir"], self.fake.unit_dir)

    def test_no_user_manager(self):
        shutil.rmtree(os.path.join(self.runtime, "1000"))
        raw = {"user": {"a.service": SERVICE}}
        self.assertFalse(self.deploy(raw, root=False))
        self.assertIn("no user manager", self.diff(raw, root=False)[0])
        self.assertEqual(self.fake.calls, [])

    def test_not_linux_skips(self):
        env = self.env(root=False)
        env.is_linux = False
        done = set()
        owed = {"a.service": ["templates/x"]}
        self.assertTrue(systemd.install_systemd({"user": {}}, self.state, env, owed, done))
        self.assertEqual(done, {"a.service"})
        self.assertEqual(systemd.diff_systemd({"user": {}}, self.state, env), [])
        self.assertEqual(self.fake.calls, [])


class RestartUnitsTest(Base):
    def test_owed_running_unit_restarts(self):
        raw = {"user": {"a.service": {**SERVICE, "enable": True}}}
        self.deploy(raw, root=False)
        self.fake.calls.clear()
        owed = {"a.service": ["templates/a"], "gone.service": ["sops/x"]}
        self.assertEqual(
            self.diff(raw, root=False, owed=owed),
            ["  ~ restart user/a.service (templates/a changed)"],
        )
        done = set()
        self.assertTrue(self.deploy(raw, root=False, owed=owed, done=done))
        self.assertEqual(self.fake.changing(), [["try-restart", "a.service"]])
        self.assertEqual(done, {"a.service", "gone.service"})

    def test_owed_inactive_unit_is_settled(self):
        raw = {"system": {"a.service": SERVICE}}
        self.deploy(raw)
        self.fake.calls.clear()
        done = set()
        self.deploy(raw, owed={"a.service": ["sops/x"]}, done=done)
        self.assertEqual(self.fake.changing(), [])
        self.assertEqual(done, {"a.service"})

    def test_failed_restart_stays_owed(self):
        raw = {"system": {"a.service": {**SERVICE, "enable": True}}}
        self.deploy(raw)
        self.fake.fail.add(("try-restart", "a.service"))
        done = set()
        self.assertFalse(self.deploy(raw, owed={"a.service": ["sops/x"]}, done=done))
        self.assertEqual(done, set())

    def restart_units(self, raw, *names):
        done = set()
        with mock.patch.object(systemd, "log"):
            ok = systemd.restart_units(
                raw, {n: ["sops/x"] for n in names}, self.state, self.env(), done
            )
        return ok, done

    def test_restart_units_restarts_running_owed_units_only(self):
        raw = {"system": {"a.service": {**SERVICE, "enable": True}, "b.service": SERVICE}}
        self.deploy(raw)
        self.fake.calls.clear()
        names = {"a.service", "b.service", "gone.service"}
        self.assertEqual(self.restart_units(raw, *names), (True, names))
        self.assertEqual(self.fake.changing(), [["try-restart", "a.service"]])

    def test_restart_units_brings_a_unit_back_after_a_failed_restart(self):
        raw = {"system": {"a.service": {**SERVICE, "enable": True}}}
        self.deploy(raw)
        self.fake.fail.add(("try-restart", "a.service"))
        self.assertEqual(self.restart_units(raw, "a.service"), (False, set()))
        self.fake.fail.clear()
        self.fake.active.discard("a.service")
        self.fake.failed.add("a.service")
        self.fake.calls.clear()
        self.assertEqual(self.restart_units(raw, "a.service"), (True, {"a.service"}))
        self.assertEqual(self.fake.changing(), [["restart", "a.service"]])
        self.assertNotIn("pending", self.state["systemd"]["units"]["a.service"])

    def test_restart_units_leaves_what_the_section_must_restart(self):
        raw = {"system": {"a.service": {**SERVICE, "enable": True}}}
        # A unit file tools did not write, for a running service.
        os.makedirs(self.sysdir)
        with open(self.path("a.service"), "w") as f:
            f.write("[Service]\nExecStart=/other\n")
        self.fake.active.add("a.service")
        self.assertEqual(self.restart_units(raw, "a.service"), (True, set()))
        self.state = {"systemd": {"dir": self.sysdir, "units": {"a.service": {}}}}
        self.assertEqual(self.restart_units(raw, "a.service"), (True, set()))
        os.unlink(self.path("a.service"))
        self.state = {}
        self.deploy(raw)
        self.fake.calls.clear()
        self.fake.need_reload.add("a.service")
        self.assertEqual(self.restart_units(raw, "a.service"), (True, set()))
        self.fake.need_reload.clear()
        socket = {"system": {"a.socket": {"enable": True}}}
        self.assertEqual(self.restart_units(socket, "a.socket"), (True, set()))
        self.assertEqual(self.fake.changing(), [])

    def test_pending_prefixes(self):
        state = {}
        secrets_flow.add_pending_restarts(
            state,
            [("systemd:a.service", "sops/x"), ("systemd-user:b.service", "templates/y"),
             ("launchd:c", "files/z"), ("other:d", "files/z")],
        )  # fmt: skip
        self.assertEqual(
            secrets_flow.pending_restarts(state, secrets_flow.SYSTEMD_UNIT),
            {"a.service": ["sops/x"]},
        )
        self.assertEqual(
            secrets_flow.pending_restarts(state, secrets_flow.SYSTEMD_USER_UNIT),
            {"b.service": ["templates/y"]},
        )
        self.assertEqual(secrets_flow.pending_restarts(state), {"c": ["files/z"]})
        secrets_flow.settle_restarts(state, {"b.service"}, secrets_flow.SYSTEMD_USER_UNIT)
        self.assertEqual(sorted(state["restartUnits"]), ["launchd:c", "systemd:a.service"])
        report = secrets_flow.RunReport()
        report.notify = [("systemd:a.service", "s"), ("other:d", "s")]
        self.assertEqual(
            secrets_flow.format_notify(report), ["notify other:d (changed: s); no handler yet"]
        )

    def test_system_units_wait_for_sudo_as_user(self):
        env = self.env(root=False)
        raw = {"system": {"a.service": SERVICE}}
        owed = {"a.service": ["sops/x"], "gone.service": ["sops/y"]}
        self.assertEqual(systemd.drop_stale_system_units(raw, owed, env), {"gone.service"})
        self.assertIn(
            "  ~ restart system/a.service (sops/x changed; under sudo tools deploy)",
            systemd.diff_systemd(raw, self.state, env, system_owed=owed),
        )
        env.is_linux = False
        self.assertEqual(systemd.drop_stale_system_units(raw, owed, env), set(owed))


class WiringTest(unittest.TestCase):
    def test_section_registered(self):
        self.assertIn("systemd", privilege.ROOT_SECTIONS)
        self.assertIn("systemd", cli.ALL_SECTIONS)

    def test_root_phase_restarts_owed_system_units(self):
        owed = {
            "restartUnits": {
                "systemd:a.service": {"sources": ["sops/x"], "seq": 1},
                "systemd-user:b.service": {"sources": ["sops/x"], "seq": 1},
            }
        }
        seen = {}

        def fake_install(raw, state, owed=None, done=None):
            seen["owed"] = owed
            done.add("a.service")
            return True

        config = {"systemd": {"system": {"a.service": SERVICE}}}
        with mock.patch.object(cli.systemd_section, "install_systemd", fake_install):
            ok = cli._run_root_sections(config, "/nonexistent", {}, {"systemd"}, owed=owed)
        self.assertTrue(ok)
        self.assertEqual(seen["owed"], {"a.service": ["sops/x"]})
        self.assertEqual(list(owed["restartUnits"]), ["systemd-user:b.service"])

    def test_root_phase_restarts_units_owed_by_system_files(self):
        root = {
            "restartUnits": {
                "systemd:a.service": {"sources": ["files/etc/a"], "seq": 1},
                "launchd:x.daemon": {"sources": ["files/etc/x"], "seq": 1},
            }
        }
        seen = {}

        def fake_systemd(raw, state, owed=None, done=None):
            seen["systemd"] = owed
            done.add("a.service")
            return True

        def fake_launchd(raw, state, units=None, done=None, **kw):
            seen["launchd"] = units
            done.add("x.daemon")
            return True

        config = {"systemd": {"system": {"a.service": SERVICE}}, "launchd": {}}
        with (
            mock.patch.object(cli.systemd_section, "install_systemd", fake_systemd),
            mock.patch.object(cli, "install_launchd", fake_launchd),
            mock.patch.object(cli, "launchd_has_work", lambda raw, state: True),
        ):
            ok = cli._run_root_sections(
                config, "/nonexistent", root, {"systemd", "launchd"}, owed={}
            )
        self.assertTrue(ok)
        self.assertEqual(seen["systemd"], {"a.service": ["files/etc/a"]})
        self.assertEqual(seen["launchd"], {"x.daemon": ["files/etc/x"]})
        self.assertNotIn("restartUnits", root)

    def test_user_unit_restarts_owed_by_system_files_go_to_the_user(self):
        root = {"restartUnits": {"systemd-user:b.service": {"sources": ["files/x"], "seq": 1}}}
        user = {}
        with mock.patch.object(cli.systemd_section, "install_systemd", lambda *a, **k: True):
            cli._run_root_sections({}, "/nonexistent", root, {"systemd"}, owed=user)
        self.assertNotIn("restartUnits", root)
        self.assertEqual(
            secrets_flow.pending_restarts(user, secrets_flow.SYSTEMD_USER_UNIT),
            {"b.service": ["files/x"]},
        )

    def test_root_diff_shows_restarts_owed_by_system_files(self):
        from tools import diff

        root = {
            "restartUnits": {
                "systemd:a.service": {"sources": ["files/a"], "seq": 1},
                "launchd:x.daemon": {"sources": ["files/x"], "seq": 1},
            }
        }
        seen = {}

        def fake_systemd(raw, state, owed=None, **kw):
            seen["systemd"] = owed
            return []

        def fake_launchd(raw, state, units=None, **kw):
            seen["launchd"] = units
            return []

        with (
            mock.patch.object(diff.systemd_section, "diff_systemd", fake_systemd),
            mock.patch.object(diff, "diff_launchd", fake_launchd),
            mock.patch.object(diff, "launchd_has_work", lambda raw, state: True),
        ):
            diff._root_sections({}, "/nonexistent", ("systemd", "launchd"), root)
        self.assertEqual(seen["systemd"], {"a.service": ["files/a"]})
        self.assertEqual(seen["launchd"], {"x.daemon": ["files/x"]})

    def test_user_diff_shows_user_unit_restarts_left_in_root_records(self):
        from tools import diff

        request = {"systemd-user:b.service": {"sources": ["files/b"], "seq": 1}}
        seen = {}

        def fake_systemd(raw, state, owed=None, system_owed=None, held_owed=None):
            seen["owed"], seen["held"] = owed, held_owed
            return []

        for sudo in (True, False):
            with (
                tempfile.TemporaryDirectory() as d,
                mock.patch.object(privilege, "UNDER_SUDO", sudo),
                mock.patch.object(diff.systemd_section, "diff_systemd", fake_systemd),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                save_json(f"{d}/s.json", {"system": {"restartUnits": request}})
                config = {"stateFile": f"{d}/s.json", "systemd": {"user": {}}}
                diff.show_diff(config, d, ("systemd",))
            if sudo:
                self.assertEqual((seen["owed"], seen["held"]), ({"b.service": ["files/b"]}, {}))
            else:
                # A plain deploy leaves them in root's records.
                self.assertEqual((seen["owed"], seen["held"]), ({}, {"b.service": ["files/b"]}))

    def test_sddm_is_protected(self):
        self.assertTrue(systemd.protected("sddm.service"))

    def test_binaries_come_from_system_paths(self):
        found = {"systemctl": "/x/systemctl", "systemd-analyze": "/x/systemd-analyze"}
        with mock.patch.object(systemd, "system_bin_optional", found.get):
            env = systemd.Env(home="/h", environ={})
        self.assertEqual((env.systemctl, env.analyze), ("/x/systemctl", "/x/systemd-analyze"))
        self.assertFalse(hasattr(systemd, "SYSTEMCTL_PATHS"))


if __name__ == "__main__":
    unittest.main()
