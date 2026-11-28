import grp
import os
import pwd
import tempfile
import unittest
from unittest import mock

import trash_fake

from tools import privilege
from tools.user import users, users_linux

setUpModule = trash_fake.start
tearDownModule = trash_fake.stop

FISH = "/usr/bin/fish"
BASH = "/bin/bash"
INVOKER = privilege.Invoker(True, 1000, "/home/jane", "jane")


def account(name="jane", uid=1000, shell=BASH, gid=None):
    gid = uid if gid is None else gid
    return pwd.struct_passwd((name, "x", uid, gid, "", f"/home/{name}", shell))


def group(name, gid, *members):
    return grp.struct_group((name, "x", gid, list(members)))


class Fake:
    """In-memory passwd, group and linger dir behind a users_linux.System."""

    def __init__(
        self, accounts=(), groups=(), linger=(), homes=None, sessions=(), shell_error=None
    ):
        self.shell_error = shell_error or (lambda _path, _pw: None)
        self.accounts = {a.pw_name: a for a in accounts}
        self.groups = {g.gr_name: g for g in groups}
        self.linger = set(linger)
        self.homes = {"/": (0o40755, 0), "/home": (0o40755, 0), **(homes or {})}
        self.sessions = sessions

    def system(self):
        def getpwnam(name):
            return self.accounts[name]

        def getpwuid(uid):
            for a in self.accounts.values():
                if a.pw_uid == uid:
                    return a
            raise KeyError(uid)

        def lstat(path):
            if path not in self.homes:
                raise FileNotFoundError(path)
            mode, uid = self.homes[path]
            return os.stat_result((mode, 0, 0, 0, uid, uid, 0, 0, 0, 0))

        return users_linux.System(
            getpwnam=getpwnam,
            getpwuid=getpwuid,
            getgrnam=lambda name: self.groups[name],
            getpwall=lambda: list(self.accounts.values()),
            local_uid=lambda name: self.accounts[name].pw_uid if name in self.accounts else None,
            lingering=lambda name: name in self.linger,
            lstat=lstat,
            shells=lambda: [BASH, FISH],
            shell_error=self.shell_error,
            protected=lambda n, u: users._protected(n, u, users_linux.MIN_UID),
            sessions=self._sessions,
        )

    def _sessions(self):
        if isinstance(self.sessions, Exception):
            raise self.sessions
        return list(self.sessions)


class LinuxCase(unittest.TestCase):
    def setUp(self):
        for patch in (
            mock.patch.object(users_linux, "is_nixos", return_value=False),
            mock.patch.object(users.os, "getuid", return_value=0),
            mock.patch.object(users.privilege, "invoker", return_value=INVOKER),
            mock.patch.object(users_linux.privilege, "invoker", return_value=INVOKER),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def install(self, raw, state, fake, fail=()):
        commands = []

        def run(cmd, env=None, cwd=None):
            commands.append(cmd)
            return (1, "", "boom") if cmd in fail else (0, "", "")

        with mock.patch.object(users_linux, "log"):
            ok = users_linux.install_users(raw, state, root=True, sys_=fake.system(), run=run)
        return ok, commands

    def diff(self, raw, state, fake):
        return users_linux.diff_users(raw, state, root=True, sys_=fake.system())


class ParseTest(unittest.TestCase):
    def test_linux_keys(self):
        raw = {
            "jane": {"uid": 1000, "shell": FISH, "groups": ["wheel"], "linger": True},
            "guest": {"uid": 1001, "shell": BASH, "create": True, "home": "/srv/guest"},
        }
        self.assertEqual(users.parse(raw, linux=True), (raw, []))

    def test_linux_errors(self):
        for raw in (
            {"g": {"uid": 1001, "shell": BASH, "create": True, "trashHome": True}},
            {"g": {"uid": 999, "shell": BASH, "create": True}},
            {"g": {"uid": 1001, "home": "/x"}},
            {"g": {"uid": 1001, "shell": BASH, "create": True, "home": "rel"}},
            {"g": {"uid": 1001, "shell": BASH, "create": True, "home": "/"}},
            {"g": {"uid": 1001, "shell": BASH, "create": True, "home": "/a/../b"}},
            {"g": {"shell": BASH, "groups": "wheel"}},
            {"g": {"shell": BASH, "groups": ["wheel", "wheel"]}},
            {"g": {"shell": BASH, "groups": ["-x"]}},
            {"g": {"shell": BASH, "groups": ["a,b"]}},
            {"g": {"shell": BASH, "linger": "yes"}},
        ):
            spec, errors = users.parse(raw, linux=True)
            self.assertEqual(spec, {}, raw)
            self.assertTrue(errors, raw)

    def test_linux_keys_rejected_on_macos(self):
        for raw in (
            {"g": {"shell": BASH, "groups": ["staff"]}},
            {"g": {"shell": BASH, "linger": True}},
        ):
            self.assertTrue(users.parse(raw)[1], raw)

    def test_local_uid_reads_passwd_file(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write("root:x:0:0::/root:/bin/bash\njane:x:1000:1000::/home/jane:/bin/bash\n")
        self.addCleanup(os.unlink, f.name)
        self.assertEqual(users_linux.local_uid("jane", f.name), 1000)
        self.assertIsNone(users_linux.local_uid("bob", f.name))


class ShellGroupsLingerTest(LinuxCase):
    def test_shell_groups_linger(self):
        fake = Fake([account()], [group("wheel", 998), group("video", 985, "jane")])
        raw = {"jane": {"shell": FISH, "groups": ["wheel", "video"], "linger": True}}
        state = {}
        ok, commands = self.install(raw, state, fake)
        self.assertTrue(ok)
        self.assertEqual(
            commands,
            [
                ["/usr/sbin/usermod", "-s", FISH, "jane"],
                ["/usr/bin/gpasswd", "-a", "jane", "wheel"],
                ["/usr/bin/loginctl", "enable-linger", "jane"],
            ],
        )
        self.assertEqual(state["users"]["groups"], {"jane": ["wheel"]})
        self.assertEqual(state["users"]["linger"], ["jane"])

    def test_in_sync_runs_nothing(self):
        fake = Fake([account(shell=FISH)], [group("wheel", 998, "jane")], linger=["jane"])
        raw = {"jane": {"shell": FISH, "groups": ["wheel"], "linger": True}}
        self.assertEqual(self.install(raw, {}, fake), (True, []))

    def test_removes_only_groups_tools_added(self):
        fake = Fake(
            [account("bob", 1001)], [group("video", 985, "bob"), group("audio", 986, "bob")]
        )
        state = {"users": {"shell": BASH, "groups": {"bob": ["video"]}}}
        ok, commands = self.install({"bob": {"shell": BASH, "groups": []}}, state, fake)
        self.assertTrue(ok)
        self.assertEqual(commands, [["/usr/bin/gpasswd", "-d", "bob", "video"]])
        self.assertEqual(state["users"]["groups"], {})

    def test_user_leaving_config_drops_tools_groups_and_linger(self):
        fake = Fake([account("bob", 1001)], [group("video", 985, "bob")], linger=["bob"])
        state = {"users": {"shell": BASH, "groups": {"bob": ["video"]}, "linger": ["bob"]}}
        ok, commands = self.install({}, state, fake)
        self.assertTrue(ok)
        self.assertEqual(
            commands,
            [
                ["/usr/bin/gpasswd", "-d", "bob", "video"],
                ["/usr/bin/loginctl", "disable-linger", "bob"],
            ],
        )
        self.assertFalse(users.has_work(None, state))

    def test_hand_set_linger_kept_unless_false(self):
        fake = Fake([account()], linger=["jane"])
        self.assertEqual(self.install({"jane": {"uid": 1000, "shell": BASH}}, {}, fake), (True, []))
        ok, commands = self.install({"jane": {"shell": BASH, "linger": False}}, {}, fake)
        self.assertEqual(commands, [["/usr/bin/loginctl", "disable-linger", "jane"]])

    def test_never_removes_invoker_from_wheel(self):
        fake = Fake([account()], [group("wheel", 998, "jane")])
        state = {"users": {"shell": BASH, "groups": {"jane": ["wheel"]}}}
        ok, commands = self.install({"jane": {"shell": BASH, "groups": []}}, state, fake)
        self.assertEqual((ok, commands), (False, []))
        self.assertEqual(state["users"]["groups"], {"jane": ["wheel"]})

    def test_never_removes_last_wheel_member(self):
        fake = Fake([account("bob", 1001)], [group("wheel", 998, "bob")])
        state = {"users": {"shell": BASH, "groups": {"bob": ["wheel"]}}}
        self.assertEqual(
            self.install({"bob": {"shell": BASH, "groups": []}}, state, fake), (False, [])
        )

    def test_never_deletes_last_wheel_member(self):
        fake = Fake([account(), account("guest", 1001)], [group("wheel", 998, "guest")])
        state = {"users": {"created": {"guest": {"uid": 1001, "home": "/home/guest"}}}}
        self.assertEqual(self.install({}, state, fake), (False, []))
        self.assertIn("guest", state["users"]["created"])

    def test_primary_gid_counts_as_wheel_member(self):
        made = {"guest": {"uid": 1001, "home": "/home/guest"}}
        fake = Fake([account(), account("guest", 1001, gid=998)], [group("wheel", 998)])
        state = {"users": {"created": dict(made)}}
        self.assertEqual(self.install({}, state, fake), (False, []))
        self.assertIn("guest", state["users"]["created"])
        fake = Fake(
            [account(), account("guest", 1001), account("bob", 1002, gid=998)],
            [group("wheel", 998, "guest")],
        )
        state = {"users": {"created": dict(made)}}
        self.assertEqual(self.install({}, state, fake), (True, [["/usr/sbin/userdel", "guest"]]))

    def test_stale_wheel_name_is_not_a_member(self):
        fake = Fake([account(), account("guest", 1001)], [group("wheel", 998, "guest", "ghost")])
        state = {"users": {"created": {"guest": {"uid": 1001, "home": "/home/guest"}}}}
        self.assertEqual(self.install({}, state, fake), (False, []))
        self.assertIn("guest", state["users"]["created"])

    def test_root_is_not_a_remaining_wheel_member(self):
        fake = Fake(
            [account("root", 0), account("bob", 1001)], [group("wheel", 998, "root", "bob")]
        )
        state = {"users": {"shell": BASH, "groups": {"bob": ["wheel"]}}}
        self.assertEqual(
            self.install({"bob": {"shell": BASH, "groups": []}}, state, fake), (False, [])
        )

    def test_never_removes_every_wheel_member_at_once(self):
        fake = Fake(
            [account("bob", 1001), account("carol", 1002)], [group("wheel", 998, "bob", "carol")]
        )
        state = {"users": {"shell": BASH, "groups": {"bob": ["wheel"], "carol": ["wheel"]}}}
        ok, commands = self.install(
            {"bob": {"shell": BASH, "groups": []}, "carol": {"shell": BASH, "groups": []}},
            state,
            fake,
        )
        self.assertFalse(ok)
        self.assertEqual(commands, [["/usr/bin/gpasswd", "-d", "bob", "wheel"]])

    def test_never_deletes_every_wheel_member_at_once(self):
        fake = Fake(
            [account(), account("bob", 1001), account("carol", 1002)],
            [group("wheel", 998, "bob", "carol")],
        )
        made = {
            "bob": {"uid": 1001, "home": "/home/bob"},
            "carol": {"uid": 1002, "home": "/home/carol"},
        }
        state = {"users": {"created": made}}
        ok, commands = self.install({}, state, fake)
        self.assertFalse(ok)
        self.assertEqual(commands, [["/usr/sbin/userdel", "bob"]])

    def test_deletion_counts_against_wheel_removal(self):
        fake = Fake(
            [account(), account("bob", 1001), account("carol", 1002)],
            [group("wheel", 998, "bob", "carol")],
        )
        state = {
            "users": {
                "created": {"bob": {"uid": 1001, "home": "/home/bob"}},
                "groups": {"carol": ["wheel"]},
            }
        }
        ok, commands = self.install({"carol": {"shell": BASH, "groups": []}}, state, fake)
        self.assertFalse(ok)
        self.assertEqual(commands, [["/usr/sbin/userdel", "bob"]])

    def test_sudo_group_is_not_admin(self):
        fake = Fake(
            [account(), account("bob", 1001)],
            [group("wheel", 998, "bob"), group("sudo", 27, "bob")],
        )
        state = {"users": {"shell": BASH, "groups": {"bob": ["sudo"]}}}
        ok, commands = self.install({"bob": {"shell": BASH, "groups": []}}, state, fake)
        self.assertEqual((ok, commands), (True, [["/usr/bin/gpasswd", "-d", "bob", "sudo"]]))

    def test_missing_group_fails_deploy_warns_diff(self):
        fake = Fake([account()])
        raw = {"jane": {"shell": BASH, "groups": ["media"]}}
        self.assertEqual(self.install(raw, {}, fake), (False, []))
        self.assertEqual(self.diff(raw, {}, fake), ["  ? jane: no such group media"])

    def test_failed_step_keeps_record(self):
        fake = Fake([account("bob", 1001)], [group("video", 985, "bob")])
        state = {"users": {"shell": BASH, "groups": {"bob": ["video"]}}}
        ok, _ = self.install({}, state, fake, fail=[["/usr/bin/gpasswd", "-d", "bob", "video"]])
        self.assertFalse(ok)
        self.assertEqual(state["users"]["groups"], {"bob": ["video"]})


GUEST = {"guest": {"uid": 1001, "shell": BASH, "create": True, "groups": ["video"], "linger": True}}


class CreateDeleteTest(LinuxCase):
    def test_create_with_useradd(self):
        fake = Fake([account()], [group("video", 985)])
        state = {}
        ok, commands = self.install(GUEST, state, fake)
        self.assertTrue(ok)
        self.assertEqual(
            commands,
            [
                ["/usr/sbin/useradd", "-u", "1001", "-U", "-s", BASH, "-d", "/home/guest",
                 "-m", "-G", "video", "guest"],
                ["/usr/bin/loginctl", "enable-linger", "guest"],
            ],
        )  # fmt: skip
        recs = state["users"]
        self.assertEqual(recs["created"], {"guest": {"uid": 1001, "home": "/home/guest"}})
        self.assertEqual(recs["groups"], {"guest": ["video"]})
        self.assertEqual(recs["linger"], ["guest"])

    def test_create_refusals(self):
        cases = (
            Fake([account(), account("x", 1001)], [group("video", 985)]),
            Fake([account()], [group("video", 985), group("guest", 1001)]),
            Fake([account()], [group("video", 985)], homes={"/home/guest": (0o40755, 1001)}),
            Fake([account()]),
        )
        for fake in cases:
            state = {}
            self.assertEqual(self.install(GUEST, state, fake), (False, []))
            self.assertEqual(state["users"].get("created", {}), {})

    def test_create_refuses_unusable_shell(self):
        for why, warned in (("missing", True), ("is not executable by guest (/opt)", False)):
            seen = []

            def shell_error(path, pw, why=why):
                seen.append((path, pw.pw_name, pw.pw_uid, pw.pw_dir))
                return why

            fake = Fake([account()], [group("video", 985)], shell_error=shell_error)
            state = {}
            ok, commands = self.install(GUEST, state, fake)
            self.assertEqual((ok, commands), (warned, []))
            self.assertEqual(seen, [(BASH, "guest", 1001, "/home/guest")])
            self.assertEqual(state["users"].get("created", {}), {})

    def test_delete_keeps_home_and_retires_uid(self):
        fake = Fake([account(), account("guest", 1001)], linger=["guest"])
        state = {
            "users": {
                "created": {"guest": {"uid": 1001, "home": "/home/guest"}},
                "groups": {"guest": ["video"]},
                "linger": ["guest"],
            }
        }
        off = ["/usr/bin/loginctl", "disable-linger", "guest"]
        self.assertEqual(
            self.diff({}, state, fake),
            ["  - disable linger for guest (account deleted on a later deploy)"],
        )
        self.assertEqual(self.install({}, state, fake), (True, [off]))
        self.assertIn("guest", state["users"]["created"])
        fake.linger.clear()
        self.assertEqual(
            self.diff({}, state, fake),
            ["  - delete account guest (uid 1001), keep home /home/guest"],
        )
        self.assertEqual(self.install({}, state, fake), (True, [["/usr/sbin/userdel", "guest"]]))
        self.assertEqual(state["users"]["retired"], {"1001": "guest"})
        self.assertEqual(state["users"]["created"], {})
        self.assertEqual(state["users"]["groups"], {})
        self.assertEqual(state["users"]["linger"], [])

    def test_replaced_account_groups_and_linger_untouched(self):
        fake = Fake(
            [account(), account("guest", 1005)], [group("video", 985, "guest")], linger=["guest"]
        )
        state = {
            "users": {
                "created": {"guest": {"uid": 1001, "home": "/home/guest"}},
                "groups": {"guest": ["video"]},
                "linger": ["guest"],
            }
        }
        ok, commands = self.install({}, state, fake)
        self.assertEqual((ok, commands), (True, []))

    def test_vanished_account_uid_reserved_and_home_reused(self):
        fake = Fake([account()], homes={"/home/guest": (0o40700, 1001)})
        state = {"users": {"created": {"guest": {"uid": 1001, "home": "/home/guest"}}}}
        ok, commands = self.install(
            {"other": {"uid": 1001, "shell": BASH, "create": True}}, state, fake
        )
        self.assertEqual((ok, commands), (False, []))
        state = {"users": {"created": {"guest": {"uid": 1001, "home": "/home/guest"}}}}
        ok, commands = self.install(
            {"guest": {"uid": 1001, "shell": BASH, "create": True}}, state, fake
        )
        self.assertTrue(ok)
        self.assertEqual(commands[0][-2:], ["-M", "guest"])

    def test_non_local_groups_never_removed(self):
        fake = Fake([account("bob", 1001)], [group("video", 985, "bob")])
        system = fake.system()
        system.local_uid = lambda _name: None
        state = {"users": {"shell": BASH, "groups": {"bob": ["video"]}}}
        with mock.patch.object(users_linux, "log"):
            ok = users_linux.install_users(
                {"bob": {"shell": BASH, "groups": []}},
                state,
                root=True,
                sys_=system,
                run=lambda c: (0, "", ""),
            )
        self.assertFalse(ok)
        self.assertEqual(state["users"]["groups"], {"bob": ["video"]})

    def test_gone_account_forgets_all_records(self):
        fake = Fake([account()])
        state = {
            "users": {
                "created": {"guest": {"uid": 1001, "home": "/home/guest"}},
                "groups": {"guest": ["video"]},
                "linger": ["guest"],
            }
        }
        self.assertEqual(self.install({}, state, fake), (True, []))
        self.assertFalse(users.has_work(None, state))
        self.assertEqual(state["users"]["retired"], {"1001": "guest"})

    def test_replacement_back_in_config_keeps_hand_groups(self):
        fake = Fake([account("guest", 1005)], [group("video", 985, "guest")], linger=["guest"])
        state = {
            "users": {
                "created": {"guest": {"uid": 1001, "home": "/home/guest"}},
                "groups": {"guest": ["video"]},
                "linger": ["guest"],
            }
        }
        ok, commands = self.install({"guest": {"shell": BASH}}, state, fake)
        self.assertEqual((ok, commands), (True, []))

    def test_linger_failure_keeps_account(self):
        fake = Fake([account(), account("guest", 1001)], linger=["guest"])
        state = {
            "users": {
                "created": {"guest": {"uid": 1001, "home": "/home/guest"}},
                "linger": ["guest"],
            }
        }
        off = ["/usr/bin/loginctl", "disable-linger", "guest"]
        ok, commands = self.install({}, state, fake, fail=[off])
        self.assertEqual((ok, commands), (False, [off]))
        self.assertIn("guest", state["users"]["created"])

    def test_partial_useradd_is_recorded(self):
        fake = Fake([account()])
        state = {}
        raw = {"guest": {"uid": 1001, "shell": BASH, "create": True}}

        def run(cmd, env=None, cwd=None):
            fake.accounts["guest"] = account("guest", 1001)
            return 12, "", "cannot create home"

        with mock.patch.object(users_linux, "log"):
            ok = users_linux.install_users(raw, state, root=True, sys_=fake.system(), run=run)
        self.assertFalse(ok)
        self.assertEqual(state["users"]["created"], {"guest": {"uid": 1001, "home": "/home/guest"}})
        ok, commands = self.install(raw, state, fake)
        self.assertEqual((ok, commands), (False, []))
        fake.homes["/home/guest"] = (0o40700, 1001)
        self.assertEqual(self.install(raw, state, fake), (True, []))

    def test_vanished_account_recreated_with_new_uid_retires_old(self):
        fake = Fake([account()])
        state = {"users": {"created": {"guest": {"uid": 1001, "home": "/home/guest"}}}}
        raw = {"guest": {"uid": 1005, "shell": BASH, "create": True, "home": "/home/guest2"}}
        ok, _ = self.install(raw, state, fake)
        self.assertTrue(ok)
        self.assertEqual(state["users"]["retired"], {"1001": "guest"})

    def test_logged_in_or_unknown_sessions_never_deleted(self):
        for sessions in ([("1001", "guest")], OSError("no logind")):
            fake = Fake([account(), account("guest", 1001)], sessions=sessions)
            state = {"users": {"created": {"guest": {"uid": 1001, "home": "/home/guest"}}}}
            self.assertEqual(self.install({}, state, fake), (False, []), sessions)
            self.assertIn("guest", state["users"]["created"])

    def test_sessions_parses_loginctl(self):
        out = "  3 1000 jane seat0 tty2 active no -\nc1 1001 guest - pts/0\n"
        self.assertEqual(
            users_linux.sessions(lambda cmd: (0, out, "")), [("1000", "jane"), ("1001", "guest")]
        )
        with self.assertRaises(OSError):
            users_linux.sessions(lambda cmd: (1, "", "Failed to connect to bus"))

    def test_userdel_failure_keeps_record(self):
        fake = Fake([account(), account("guest", 1001)])
        state = {"users": {"created": {"guest": {"uid": 1001, "home": "/home/guest"}}}}
        ok, _ = self.install({}, state, fake, fail=[["/usr/sbin/userdel", "guest"]])
        self.assertFalse(ok)
        self.assertIn("guest", state["users"]["created"])

    def test_never_deletes_protected_or_unrecorded(self):
        fake = Fake([account(), account("svc", 990), account("bob", 1002)])
        state = {
            "users": {
                "created": {
                    "jane": {"uid": 1000, "home": "/home/jane"},
                    "svc": {"uid": 990, "home": "/var/lib/svc"},
                }
            }
        }
        ok, commands = self.install({}, state, fake)
        self.assertEqual((ok, commands), (False, []))
        self.assertEqual(set(state["users"]["created"]), {"jane", "svc"})

    def test_retired_uid_not_reused_by_other_name(self):
        fake = Fake([account()], [group("video", 985)])
        state = {"users": {"retired": {"1001": "old"}}}
        self.assertEqual(self.install(GUEST, state, fake), (False, []))

    def test_same_name_back_reuses_kept_home(self):
        fake = Fake([account()], homes={"/home/guest": (0o40700, 1001)})
        state = {"users": {"retired": {"1001": "guest", "1005": "guest"}}}
        ok, commands = self.install(
            {"guest": {"uid": 1001, "shell": BASH, "create": True}}, state, fake
        )
        self.assertTrue(ok)
        self.assertEqual(
            commands[0],
            ["/usr/sbin/useradd", "-u", "1001", "-U", "-s", BASH, "-d", "/home/guest",
             "-M", "guest"],
        )  # fmt: skip
        self.assertEqual(state["users"]["retired"], {"1005": "guest"})

    def test_failed_create_skips_its_linger_only(self):
        fake = Fake([account("bob", 1002)], [group("video", 985)])
        raw = {**GUEST, "bob": {"shell": FISH}}
        useradd = ["/usr/sbin/useradd", "-u", "1001", "-U", "-s", BASH, "-d", "/home/guest",
                   "-m", "-G", "video", "guest"]  # fmt: skip
        state = {}
        ok, commands = self.install(raw, state, fake, fail=[useradd])
        self.assertFalse(ok)
        self.assertEqual(commands, [useradd, ["/usr/sbin/usermod", "-s", FISH, "bob"]])
        self.assertEqual(state["users"].get("created", {}), {})

    def test_same_name_new_uid_keeps_old_uid_retired(self):
        fake = Fake([account()])
        state = {"users": {"retired": {"1001": "guest"}}}
        ok, _ = self.install({"guest": {"uid": 1005, "shell": BASH, "create": True}}, state, fake)
        self.assertTrue(ok)
        self.assertEqual(state["users"]["retired"], {"1001": "guest"})

    def test_shared_home_refused(self):
        fake = Fake([account()])
        raw = {
            "a": {"uid": 1001, "shell": BASH, "create": True},
            "b": {"uid": 1002, "shell": BASH, "create": True, "home": "/home/a"},
        }
        self.assertEqual(self.install(raw, {}, fake), (False, []))

    def test_wheel_kept_when_invoker_unknown(self):
        fake = Fake([account("bob", 1001)], [group("wheel", 998, "bob")])
        state = {"users": {"shell": BASH, "groups": {"bob": ["wheel"]}}}
        with mock.patch.object(
            users_linux.privilege, "invoker", side_effect=privilege.SudoUserError("x")
        ):
            self.assertEqual(
                self.install({"bob": {"shell": BASH, "groups": []}}, state, fake), (False, [])
            )

    def test_home_inside_user_home_refused(self):
        fake = Fake([account()], homes={"/home/jane": (0o40700, 1000)})
        raw = {"guest": {"uid": 1001, "shell": BASH, "create": True, "home": "/home/jane/guest"}}
        self.assertEqual(self.install(raw, {}, fake), (False, []))

    def test_home_below_root_owned_dir_in_user_home_refused(self):
        homes = {"/home/jane": (0o40700, 1000), "/home/jane/x": (0o40755, 0)}
        fake = Fake([account()], homes=homes)
        raw = {"guest": {"uid": 1001, "shell": BASH, "create": True, "home": "/home/jane/x/guest"}}
        self.assertEqual(self.install(raw, {}, fake), (False, []))

    def test_home_below_writable_root_dir_refused(self):
        for mode in (0o41777, 0o40777, 0o40775):
            fake = Fake([account()], homes={"/srv": (0o40755, 0), "/srv/accounts": (mode, 0)})
            raw = {
                "guest": {"uid": 1001, "shell": BASH, "create": True, "home": "/srv/accounts/guest"}
            }
            self.assertEqual(self.install(raw, {}, fake), (False, []), oct(mode))

    def test_create_needs_state(self):
        fake = Fake([account()], [group("video", 985)])
        self.assertEqual(self.install(GUEST, None, fake), (False, []))


NOLOGIN = "/usr/bin/nologin"
IMMICH = {
    "immich": {
        "uid": 950, "shell": NOLOGIN, "create": True, "system": True, "home": "/var/lib/immich"
    }
}  # fmt: skip
USERADD_IMMICH = [
    "/usr/sbin/useradd", "--system", "-u", "950", "-U", "-s", NOLOGIN, "-d", "/var/lib/immich"
]  # fmt: skip


class SystemUserTest(LinuxCase):
    def test_parse(self):
        self.assertEqual(users.parse(IMMICH, linux=True), (IMMICH, []))
        for entry in (
            {"system": True, "create": True},
            {"uid": 950, "system": True},
            {"system": True},
            {"uid": 0, "system": True, "create": True},
            {"uid": 1000, "system": True, "create": True},
            {"uid": 950, "system": True, "create": True, "groups": ["wheel"]},
            {"uid": 950, "system": "yes", "create": True},
            {"uid": 950, "create": True, "createHome": True},
            {"uid": 950, "system": True, "createHome": True},
            {"uid": 1001, "create": True, "createHome": True},
        ):
            raw = {"svc": {"shell": NOLOGIN, **entry}}
            self.assertTrue(users.parse(raw, linux=True)[1], entry)

    def test_rejected_on_macos(self):
        self.assertTrue(users.parse(IMMICH)[1])

    def test_create_with_useradd_system_keeps_home_alone(self):
        # /var/lib/immich exists (owned by someone else) and nologin is not in /etc/shells.
        fake = Fake([account()], homes={"/var/lib/immich": (0o40755, 0)})
        state = {}
        self.assertEqual(
            self.diff(IMMICH, state, fake),
            [
                "  + create system account immich (uid 950, shell /usr/bin/nologin,"
                " home (not made) /var/lib/immich, no password)"
            ],
        )
        ok, commands = self.install(IMMICH, state, fake)
        self.assertEqual((ok, commands), (True, [USERADD_IMMICH + ["-M", "immich"]]))
        self.assertEqual(
            state["users"]["created"],
            {"immich": {"uid": 950, "home": "/var/lib/immich", "system": True}},
        )

    def test_create_home_when_asked(self):
        raw = {"immich": {**IMMICH["immich"], "createHome": True}}
        homes = {"/var": (0o40755, 0), "/var/lib": (0o40755, 0)}
        ok, commands = self.install(raw, {}, Fake([account()], homes=homes))
        self.assertEqual((ok, commands), (True, [USERADD_IMMICH + ["-m", "immich"]]))
        homes["/var/lib/immich"] = (0o40755, 0)
        self.assertEqual(self.install(raw, {}, Fake([account()], homes=homes)), (False, []))

    def test_system_without_create_is_config_error(self):
        fake = Fake([account("root", 0), account()])
        for name in ("root", "jane"):
            raw = {name: {"shell": NOLOGIN, "system": True}}
            self.assertEqual(self.install(raw, {}, fake), (False, []), name)

    def test_only_created_system_users_skip_etc_shells(self):
        fake = Fake([account(), account("immich", 950, shell=BASH)])
        made = {"immich": {"uid": 950, "home": "/var/lib/immich", "system": True}}
        ok, commands = self.install(IMMICH, {"users": {"created": dict(made)}}, fake)
        self.assertEqual((ok, commands), (True, [["/usr/sbin/usermod", "-s", NOLOGIN, "immich"]]))
        self.assertEqual(self.install(IMMICH, {}, fake), (False, []))

    def test_create_home_turned_on_later(self):
        raw = {"immich": {**IMMICH["immich"], "createHome": True}}
        made = {"immich": {"uid": 950, "home": "/var/lib/immich", "system": True}}
        homes = {"/var": (0o40755, 0), "/var/lib": (0o40755, 0)}
        fake = Fake([account(), account("immich", 950, shell=NOLOGIN, gid=960)], homes=homes)
        ok, commands = self.install(raw, {"users": {"created": dict(made)}}, fake)
        mkdir = ["/usr/bin/install", "-d", "-m", "0700", "-o", "950", "-g", "960"]
        self.assertEqual((ok, commands), (True, [mkdir + ["/var/lib/immich"]]))
        fake.homes["/var/lib/immich"] = (0o40700, 950)
        self.assertEqual(self.install(raw, {"users": {"created": dict(made)}}, fake), (True, []))

    def test_delete_like_other_users(self):
        fake = Fake([account(), account("immich", 950, shell=NOLOGIN)])
        made = {"immich": {"uid": 950, "home": "/var/lib/immich", "system": True}}
        state = {"users": {"created": dict(made)}}
        self.assertEqual(self.install({}, state, fake), (True, [["/usr/sbin/userdel", "immich"]]))
        self.assertEqual(state["users"]["retired"], {"950": "immich"})
        state = {"users": {"created": {"immich": {"uid": 950, "home": "/var/lib/immich"}}}}
        self.assertEqual(self.install({}, state, fake), (False, []))

    def test_ex_system_user_in_wheel_keeps_guards(self):
        made = {"svc": {"uid": 950, "home": "/x", "system": True}}
        svc = {"uid": 950, "shell": NOLOGIN, "create": True, "system": True, "home": "/x"}
        fake = Fake([account(), account("svc", 950, shell=NOLOGIN)], [group("wheel", 998, "svc")])
        state = {"users": {"created": dict(made), "groups": {"svc": ["wheel"]}}}
        self.assertEqual(self.install({"svc": svc}, state, fake), (False, []))
        state = {"users": {"created": dict(made)}}
        self.assertEqual(self.install({}, state, fake), (False, []))
        self.assertIn("svc", state["users"]["created"])

    def test_stale_system_record_not_trusted(self):
        fake = Fake(
            [account("bob", 1001), account("svc", 1002)], [group("wheel", 998, "bob", "svc")]
        )
        made = {"svc": {"uid": 1002, "home": "/x", "system": True}}
        state = {"users": {"created": made, "groups": {"bob": ["wheel"]}}}
        raw = {"bob": {"shell": BASH, "groups": []}, "svc": {"shell": BASH}}
        self.assertEqual(
            self.install(raw, state, fake), (True, [["/usr/bin/gpasswd", "-d", "bob", "wheel"]])
        )
        fake = Fake([account("bob", 1001), account("svc", 1002)], [group("wheel", 998, "svc")])
        state = {"users": {"created": dict(made), "groups": {"svc": ["wheel"]}}}
        self.assertEqual(
            self.install({"svc": {"shell": BASH, "groups": []}}, state, fake), (False, [])
        )

    def test_delete_counts_system_record_in_wheel(self):
        fake = Fake(
            [account(), account("bob", 1001), account("svc", 950)],
            [group("wheel", 998, "bob", "svc")],
        )
        made = {
            "bob": {"uid": 1001, "home": "/home/bob"},
            "svc": {"uid": 950, "home": "/x", "system": True},
        }
        svc = {"uid": 950, "shell": BASH, "create": True, "system": True, "home": "/x"}
        state = {"users": {"created": made}}
        ok, commands = self.install({"svc": svc}, state, fake)
        self.assertEqual(commands, [["/usr/sbin/userdel", "bob"]])

    def test_low_uid_admin_still_counts(self):
        fake = Fake(
            [account("bob", 1001), account("admin", 999)], [group("wheel", 998, "bob", "admin")]
        )
        state = {"users": {"groups": {"admin": ["wheel"]}}}
        ok, commands = self.install({"admin": {"shell": BASH, "groups": []}}, state, fake)
        self.assertEqual((ok, commands), (True, [["/usr/bin/gpasswd", "-d", "admin", "wheel"]]))
        fake = Fake([account("admin", 999), account("bob", 1001)], [group("wheel", 998, "admin")])
        state = {"users": {"groups": {"admin": ["wheel"]}}}
        self.assertEqual(
            self.install({"admin": {"shell": BASH, "groups": []}}, state, fake), (False, [])
        )
        fake = Fake([account("admin", 999), account("bob", 1001)], [group("wheel", 998, "admin")])
        state = {"users": {"groups": {"bob": ["wheel"]}}}
        fake.groups["wheel"] = group("wheel", 998, "admin", "bob")
        self.assertEqual(
            self.install({"bob": {"shell": BASH, "groups": []}}, state, fake),
            (True, [["/usr/bin/gpasswd", "-d", "bob", "wheel"]]),
        )

    def test_delete_system_user(self):
        fake = Fake([account(), account("svc", 950)], [group("wheel", 998)])
        state = {"users": {"created": {"svc": {"uid": 950, "home": "/x", "system": True}}}}
        self.assertEqual(self.install({}, state, fake), (True, [["/usr/sbin/userdel", "svc"]]))


class PlatformTest(LinuxCase):
    def test_nixos_skips(self):
        with mock.patch.object(users_linux, "is_nixos", return_value=True):
            ok, commands = self.install({"jane": {"shell": FISH}}, {}, Fake([account()]))
            self.assertEqual((ok, commands), (True, []))
            self.assertEqual(users_linux.diff_users({"jane": {"shell": FISH}}), [])

    def test_user_mode_notes_only(self):
        fake = Fake([account()])
        with mock.patch.object(users_linux, "log") as log:
            ok = users_linux.install_users(
                {"jane": {"shell": FISH}}, None, root=False, sys_=fake.system(), run=None
            )
        self.assertTrue(ok)
        self.assertIn("sudo tools deploy --scope users", log.call_args_list[0].args[0])


if __name__ == "__main__":
    unittest.main()
