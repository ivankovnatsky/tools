"""Root's run of system sops secrets and templates (`sudo tools deploy`)."""

import contextlib
import dataclasses
import grp
import io
import os
import pwd
import stat
import tempfile
import unittest
from unittest import mock

import trash_fake

from tools import cli, diff, fsutil, privilege
from tools.user import secrets_flow, sops

setUpModule = trash_fake.start
tearDownModule = trash_fake.stop

_Decryptor = sops.Decryptor


class RootSecretsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tools-root-secrets-")
        self.sys = os.path.join(self.tmp, "etc")
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.sys)
        os.makedirs(self.home)
        self.sops_file = os.path.join(self.tmp, "secrets.yaml")
        with open(self.sops_file, "w") as f:
            f.write("encrypted\n")
        self.user = pwd.getpwuid(os.getuid()).pw_name
        self.group = grp.getgrgid(os.getgid()).gr_name
        self.calls = []

        def runner(cmd, env):
            self.calls.append(cmd)
            return 0, b'{"token": "s3cret", "user": "u"}', ""

        patches = [
            mock.patch.object(
                secrets_flow, "is_system_path", lambda p: p.startswith(self.sys + os.sep)
            ),
            mock.patch("tools.user.files.root_target_error", lambda p: None),
            mock.patch.object(
                sops,
                "Decryptor",
                lambda settings, **kw: _Decryptor(
                    settings,
                    runner=runner,
                    which=lambda _: "/bin/sops",
                    env={},
                    refused=kw.get("refused"),
                ),
            ),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def config(self, **extra):
        secrets = {
            "token": {
                "path": os.path.join(self.sys, "credstore", "token"),
                "owner": self.user,
                "group": self.group,
                "mode": "0440",
                "restartUnits": ["launchd:caddy", "systemd:caddy.service"],
            },
            "user": {"path": os.path.join(self.home, "user-secret")},
        }
        config = {
            "sops": {"defaultSopsFile": self.sops_file, "secrets": secrets},
            "templates": {
                "caddy": {
                    "path": os.path.join(self.sys, "caddy", "Caddyfile"),
                    "content": "token ${sops:token}\n",
                    "mode": "0640",
                    "owner": self.user,
                    "group": self.group,
                },
            },
        }
        config.update(extra)
        return config

    def deploy_root(self, config, state, owed=None, active=("sops", "templates")):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ok = secrets_flow.deploy_system(config, self.tmp, state, set(active), owed)
        return ok, out.getvalue()

    def test_root_writes_only_system_paths_with_owner_group_mode(self):
        state, owed = {}, {}
        ok, _ = self.deploy_root(self.config(), state, owed)
        self.assertTrue(ok)
        token = os.path.join(self.sys, "credstore", "token")
        caddy = os.path.join(self.sys, "caddy", "Caddyfile")
        st = os.stat(token)
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o440)
        self.assertEqual((st.st_uid, st.st_gid), (os.getuid(), os.getgid()))
        with open(caddy) as f:
            self.assertEqual(f.read(), "token s3cret\n")
        self.assertEqual(stat.S_IMODE(os.stat(caddy).st_mode), 0o640)
        self.assertFalse(os.path.exists(os.path.join(self.home, "user-secret")))
        self.assertEqual(set(state["sops"]["installed"]), {token})
        self.assertEqual(set(state["templates"]["installed"]), {caddy})
        # Owed restarts go to the state the restart sections read, not root's records.
        self.assertIn("launchd:caddy", owed["restartUnits"])
        self.assertNotIn("restartUnits", state)

    def test_user_run_skips_system_paths(self):
        config = self.config()
        state = {}
        report = secrets_flow.RunReport()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(secrets_flow.deploy_sops(config["sops"], state, report))
            self.assertTrue(
                secrets_flow.deploy_templates(config["templates"], config["sops"], state, report)
            )
        self.assertTrue(os.path.exists(os.path.join(self.home, "user-secret")))
        self.assertFalse(os.path.exists(os.path.join(self.sys, "credstore")))
        self.assertEqual(set(state["sops"]["installed"]), {os.path.join(self.home, "user-secret")})
        self.assertEqual(state["templates"]["installed"], {})

    def test_user_run_does_not_note_skipped_system_templates(self):
        config = self.config()
        config["templates"]["caddy"]["skip"] = True
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(privilege, "UNDER_SUDO", False):
            secrets_flow.deploy_templates(
                config["templates"], config["sops"], {}, secrets_flow.RunReport()
            )
        self.assertNotIn("system path", out.getvalue())

    def test_user_run_notes_missing_system_paths_without_sudo(self):
        config = self.config()
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(privilege, "UNDER_SUDO", False):
            secrets_flow.deploy_sops(config["sops"], {}, secrets_flow.RunReport())
        self.assertIn("1 system path(s) missing", out.getvalue())
        self.assertIn("sudo tools deploy", out.getvalue())
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(privilege, "UNDER_SUDO", True):
            secrets_flow.deploy_sops(config["sops"], {}, secrets_flow.RunReport())
        self.assertNotIn("system path", out.getvalue())

    def test_dropped_system_secret_is_removed_by_root_only(self):
        config = self.config()
        state = {}
        self.deploy_root(config, state, {})
        token = os.path.join(self.sys, "credstore", "token")
        user_state = {"sops": {"installed": {}}}
        # The user run never removes a path root deploys.
        with contextlib.redirect_stdout(io.StringIO()):
            secrets_flow.deploy_sops(config["sops"], user_state, secrets_flow.RunReport())
        self.assertTrue(os.path.exists(token))
        del config["sops"]["secrets"]["token"]
        config["templates"] = {}
        ok, out = self.deploy_root(config, state, {})
        self.assertTrue(ok, out)
        self.assertFalse(os.path.exists(token))
        self.assertEqual(state["sops"]["installed"], {})
        self.assertEqual(state["templates"]["installed"], {})
        self.assertFalse(secrets_flow.has_system_work(config["sops"], {}, state))

    def test_user_secrets_untouched_by_root_removal(self):
        config = self.config()
        user_state = {}
        with contextlib.redirect_stdout(io.StringIO()):
            secrets_flow.deploy_sops(config["sops"], user_state, secrets_flow.RunReport())
        root_state = {}
        self.deploy_root(config, root_state, {})
        self.assertTrue(os.path.exists(os.path.join(self.home, "user-secret")))

    def hook_config(self, command=None):
        self.ran = os.path.join(self.tmp, "ran")
        config = self.config()
        config["templates"]["caddy"]["onChange"] = command or f"echo x >> {self.ran}"
        return config

    def runs(self):
        if not os.path.exists(self.ran):
            return 0
        with open(self.ran) as f:
            return len(f.read().splitlines())

    def test_system_template_on_change_runs_after_a_write(self):
        config = self.hook_config()
        state = {}
        ok, out = self.deploy_root(config, state, {})
        self.assertTrue(ok, out)
        self.assertTrue(os.path.exists(os.path.join(self.sys, "caddy", "Caddyfile")))
        self.assertEqual(self.runs(), 1)
        self.assertNotIn("onChange", state)
        ok, _ = self.deploy_root(config, state, {})
        self.assertTrue(ok)
        self.assertEqual(self.runs(), 1)

    def test_failed_system_template_hook_is_retried_by_root_only(self):
        config = self.hook_config(f"echo x >> {os.path.join(self.tmp, 'ran')}; exit 4")
        state = {}
        ok, _ = self.deploy_root(config, state, {})
        self.assertFalse(ok)
        command = config["templates"]["caddy"]["onChange"]
        self.assertIn(command, state["onChange"]["templates"])
        ok, _ = self.deploy_root(config, state, {})
        self.assertFalse(ok)
        self.assertEqual(self.runs(), 2)
        # The user run never retries root's command, even when its state names it.
        user_state = {"onChange": {"templates": {command: ["x"]}}}
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(secrets_flow.run_template_hooks(config["templates"], user_state))
        self.assertEqual(self.runs(), 2)
        self.assertNotIn("onChange", user_state)
        rows = secrets_flow.diff_system(config, self.tmp, state, {"templates"})
        self.assertIn(f"  ~ run onChange: {command} (failed last deploy)", rows[0][1])

    def test_root_never_runs_a_user_template_hook(self):
        config = self.hook_config()
        config["templates"]["mine"] = {
            "path": os.path.join(self.home, "mine"),
            "content": "x\n",
            "onChange": "exit 9",
        }
        state = {"onChange": {"templates": {"exit 9": ["x"]}}}
        ok, out = self.deploy_root(config, state, {})
        self.assertTrue(ok, out)
        self.assertNotIn("exit 9", out)

    def test_default_path_in_a_system_secrets_dir_is_roots_hook(self):
        config = self.hook_config()
        config["sops"]["secretsDir"] = os.path.join(self.sys, "secrets")
        del config["templates"]["caddy"]["path"]
        command = config["templates"]["caddy"]["onChange"]
        raw, sops_raw = config["templates"], config["sops"]
        self.assertEqual(
            secrets_flow.template_hooks(raw, system=True, sops_raw=sops_raw), {command}
        )
        self.assertEqual(secrets_flow.template_hooks(raw, system=False, sops_raw=sops_raw), set())
        ok, out = self.deploy_root(config, {}, {})
        self.assertTrue(ok, out)
        self.assertEqual(self.runs(), 1)

    def test_pending_hook_of_an_unclassifiable_template_is_held(self):
        ran = os.path.join(self.tmp, "ran")
        command = f"echo x >> {ran}"
        raw = {"pathless": {"content": "x\n", "onChange": command}}
        bad_sops = {"secretsDir": "relative"}
        for system in (True, False):
            with self.subTest(system=system):
                state = {"onChange": {"templates": {command: ["x"]}}}
                with contextlib.redirect_stdout(io.StringIO()):
                    secrets_flow.run_template_hooks(raw, state, system=system, sops_raw=bad_sops)
                # Neither run can tell whose it is: kept for a valid config, not run.
                self.assertEqual(state["onChange"]["templates"], {command: ["x"]})
                self.assertFalse(os.path.exists(ran))

    def test_deferred_system_template_hook_waits_for_the_caller(self):
        config = self.hook_config()
        state, hooks = {}, []
        with contextlib.redirect_stdout(io.StringIO()):
            ok = secrets_flow.deploy_system(
                config, self.tmp, state, {"sops", "templates"}, {}, defer=hooks
            )
            self.assertTrue(ok)
            self.assertEqual(self.runs(), 0)
            # Owed in state before it runs, so an interrupt still retries it.
            self.assertIn(config["templates"]["caddy"]["onChange"], state["onChange"]["templates"])
            self.assertEqual(len(hooks), 1)
            self.assertTrue(hooks[0]())
        self.assertEqual(self.runs(), 1)
        self.assertNotIn("onChange", state)

    def test_failed_check_runs_no_hook(self):
        config = self.hook_config()
        config["templates"]["caddy"]["check"] = "exit 3 # %s"
        ok, _ = self.deploy_root(config, {}, {})
        self.assertFalse(ok)
        self.assertEqual(self.runs(), 0)

    def test_diff_lists_system_template_hook(self):
        config = self.hook_config()
        rows = dict(secrets_flow.diff_system(config, self.tmp, {}, {"templates"}))
        self.assertIn(
            f"    run onChange: {config['templates']['caddy']['onChange']}", rows["templates"]
        )

    def test_unknown_owner_is_a_per_secret_error(self):
        config = self.config()
        config["sops"]["secrets"]["token"]["owner"] = "no-such-user-tools-test"
        state = {}
        ok, out = self.deploy_root(config, state, {})
        self.assertFalse(ok)
        self.assertIn("unknown owner/group", out)
        # A failed secret blocks the templates that use it.
        self.assertFalse(os.path.exists(os.path.join(self.sys, "caddy", "Caddyfile")))

    def test_root_refuses_unsafe_targets(self):
        # The temp dir is user-owned, so the real check refuses it for root.
        with mock.patch(
            "tools.user.files.root_target_error",
            side_effect=lambda p: "not root-only",
        ):
            state = {}
            ok, out = self.deploy_root(self.config(), state, {})
        self.assertFalse(ok)
        self.assertIn("unsafe for root", out)
        self.assertFalse(os.path.exists(os.path.join(self.sys, "credstore")))

    def test_system_file_on_a_secret_path_is_refused(self):
        token = os.path.join(self.sys, "credstore", "token")
        src = os.path.join(self.tmp, "token.src")
        with open(src, "w") as f:
            f.write("x\n")
        config = self.config(files=[{"source": src, "target": token}])
        with mock.patch(
            "tools.user.files.is_system_entry",
            lambda e: str(e.get("target", "")).startswith(self.sys + os.sep),
        ):
            state = {}
            ok, out = self.deploy_root(config, state, {})
        self.assertFalse(ok)
        self.assertIn("claimed by files and sops", out)
        self.assertFalse(os.path.exists(token))

    def test_check_passes_before_replace(self):
        config = self.config()
        config["templates"]["caddy"]["check"] = "grep -q '^token ' %s"
        ok, out = self.deploy_root(config, {}, {})
        self.assertTrue(ok, out)
        self.assertTrue(os.path.exists(os.path.join(self.sys, "caddy", "Caddyfile")))

    def test_failed_check_keeps_the_old_file(self):
        caddy = os.path.join(self.sys, "caddy", "Caddyfile")
        state = {}
        self.deploy_root(self.config(), state, {})
        config = self.config()
        config["templates"]["caddy"]["content"] = "broken ${sops:token}\n"
        config["templates"]["caddy"]["check"] = "echo bad line %s >&2; exit 3"
        ok, out = self.deploy_root(config, state, {})
        self.assertFalse(ok)
        self.assertIn("check failed (exit 3): output hidden: secret content; old file kept", out)
        self.assertNotIn("s3cret", out)
        with open(caddy) as f:
            self.assertEqual(f.read(), "token s3cret\n")
        self.assertEqual(
            [n for n in os.listdir(os.path.dirname(caddy)) if n.startswith(".tools-")], []
        )
        rows = secrets_flow.diff_system(config, self.tmp, state, {"templates"})
        self.assertIn("    check: echo bad line %s >&2; exit 3", rows[0][1])

    def test_failed_check_hides_output_of_key_looking_content(self):
        config = self.config()
        config["templates"]["caddy"]["content"] = "-----BEGIN PRIVATE KEY-----\nkeybody\n"
        config["templates"]["caddy"]["check"] = "cat %s >&2; exit 3"
        ok, out = self.deploy_root(config, {}, {})
        self.assertFalse(ok)
        self.assertIn("check failed (exit 3): output hidden: secret content", out)
        self.assertNotIn("keybody", out)

    def test_failed_check_hides_output_of_content_once_secret(self):
        config = self.config()
        config["templates"]["caddy"].update(content="pass hunter2\n", secrets=True)
        state = {}
        ok, out = self.deploy_root(config, state, {})
        self.assertTrue(ok, out)
        config["templates"]["caddy"].update(content="pass hunter3\n", check="cat %s >&2; exit 3")
        del config["templates"]["caddy"]["secrets"]
        ok, out = self.deploy_root(config, state, {})
        self.assertFalse(ok)
        self.assertIn("output hidden: secret content", out)
        self.assertNotIn("hunter3", out)

    def test_failed_check_hides_output_of_content_once_secret_on_replace_and_create(self):
        caddy = os.path.join(self.sys, "caddy", "Caddyfile")
        for edit in ("replace", "create"):
            with self.subTest(edit=edit):
                config = self.config()
                config["templates"]["caddy"].update(content="pass hunter2\n", secrets=True)
                state = {}
                ok, out = self.deploy_root(config, state, {})
                self.assertTrue(ok, out)
                if edit == "replace":
                    with open(caddy, "w") as f:
                        f.write("hand edit\n")
                else:
                    os.remove(caddy)
                config["templates"]["caddy"].update(
                    content="pass hunter3\n", check="cat %s >&2; exit 3"
                )
                del config["templates"]["caddy"]["secrets"]
                ok, out = self.deploy_root(config, state, {})
                self.assertFalse(ok)
                self.assertIn("output hidden: secret content", out)
                self.assertNotIn("hunter3", out)
                if os.path.exists(caddy):
                    os.remove(caddy)

    def test_allow_user_owned_binary_still_refuses_unsafe_binaries(self):
        config = self.config()
        config["sops"]["allowUserOwnedBinary"] = True
        config["sops"]["binary"] = "sops"
        ok, out = self.deploy_root(config, {}, {})
        self.assertFalse(ok)
        self.assertIn("sops.binary sops is not an absolute path; root will not run it", out)
        self.assertEqual(self.calls, [])

    def test_check_as_root_runs_with_roots_home(self):
        from tools.user import templates

        root = pwd.getpwuid(0)
        t = templates.Template(
            name="t",
            target=os.path.join(self.sys, "t"),
            format="text",
            content="",
            check=f'test "$HOME" = {root.pw_dir} -a "$USER" = {root.pw_name} || exit 3; : %s',
        )
        with (
            mock.patch.dict(os.environ, {"HOME": self.home, "USER": "someone"}),
            mock.patch("os.geteuid", return_value=0),
        ):
            templates._checker(t, False)(os.path.join(self.sys, "t"))

    def test_check_needs_the_path_placeholder(self):
        from tools.user import templates

        _, errors = templates.parse_templates({"t": {"path": "/x", "content": "", "check": "true"}})
        self.assertIn("check must contain %s", errors[0])

    def test_root_moves_a_record_from_files_to_sops(self):
        from tools import fsutil

        token = os.path.join(self.sys, "credstore", "token")
        os.makedirs(os.path.dirname(token))
        with open(token, "w") as f:
            f.write("old")
        record = {"hash": fsutil._content_hash(token), "mode": 0o440}
        state = {"files": {token: record}}
        order = []
        with (
            mock.patch.object(cli, "files_has_system_work", return_value=False),
            mock.patch.object(
                secrets_flow,
                "deploy_system",
                side_effect=lambda c, d, s, *a, **k: order.append(dict(s)) or True,
            ),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            cli._run_root_sections(self.config(), self.tmp, state, {"files", "sops"}, owed={})
        self.assertIn(f"Moved: {token} (files -> sops)", out.getvalue())
        self.assertNotIn(token, state["files"])
        self.assertIn(token, state["sops"]["installed"])

    def test_root_files_refusing_an_unsafe_removal_fail(self):
        from tools import fsutil

        target = os.path.join(self.sys, "dropped")
        with open(target, "w") as f:
            f.write("old")
        state = {"files": {target: {"hash": fsutil._content_hash(target), "mode": 0o644}}}
        with (
            mock.patch("tools.user.files.root_target_error", lambda p: "not root-only"),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            ok = cli._run_root_sections({"files": []}, self.tmp, state, {"files"}, owed={})
        self.assertFalse(ok)
        self.assertIn(f"files: not removing {target}: not root-only; still tracked", out.getvalue())
        self.assertTrue(os.path.exists(target))
        self.assertIn(target, state["files"])

    def test_narrowed_run_never_marks(self):
        config = self.config()
        config["sops"]["secretsDir"] = os.path.join(self.sys, "secrets")
        config["sops"]["secrets"]["token"].pop("path")
        config["templates"] = {}
        marker = os.path.join(self.sys, "secrets", sops.RENDERED_MARKER)
        del config["sops"]["secrets"]["user"]
        root = {}
        user_state = {"system": root}
        with contextlib.redirect_stdout(io.StringIO()):
            secrets_flow.deploy_system(
                config, self.tmp, root, {"sops", "templates"}, user_state, mark=False
            )
        self.assertFalse(os.path.exists(marker))
        with contextlib.redirect_stdout(io.StringIO()):
            secrets_flow.deploy_system(config, self.tmp, root, {"sops"}, user_state)
        self.assertTrue(os.path.exists(marker))

    def foreign(self, *paths):
        """read_current reports ``paths`` as owned by another uid."""
        real = fsutil.read_current

        def read(path):
            current = real(path)
            if path in paths and current.exists:
                return dataclasses.replace(current, uid=os.getuid() + 4242)
            return current

        return mock.patch.object(fsutil, "read_current", side_effect=read)

    def test_root_replaces_a_foreign_owned_system_secret_and_template(self):
        token = os.path.join(self.sys, "credstore", "token")
        caddy = os.path.join(self.sys, "caddy", "Caddyfile")
        state = {}
        self.deploy_root(self.config(), state, {})
        before = {p: os.stat(p).st_ino for p in (token, caddy)}
        for p in (token, caddy):
            os.chmod(p, 0o600)
        with self.foreign(token, caddy):
            ok, out = self.deploy_root(self.config(), state, {})
        self.assertTrue(ok, out)
        # A new inode: an fd the old owner kept open sees nothing root writes.
        for p in (token, caddy):
            self.assertNotEqual(os.stat(p).st_ino, before[p], p)
        self.assertNotIn("Chmod", out)

    def test_root_replaces_a_foreign_owned_generated_secret_keeping_its_value(self):
        gen = os.path.join(self.sys, "gen")
        config = self.config()
        config["sops"]["secrets"]["gen"] = {
            "path": gen,
            "owner": self.user,
            "group": self.group,
            "generate": {"length": 16},
        }
        state = {}
        self.deploy_root(config, state, {})
        with open(gen) as f:
            value = f.read()
        ino = os.stat(gen).st_ino
        with self.foreign(gen):
            ok, out = self.deploy_root(config, state, {})
        self.assertTrue(ok, out)
        self.assertNotEqual(os.stat(gen).st_ino, ino)
        with open(gen) as f:
            self.assertEqual(f.read(), value)
        self.assertTrue(state["sops"]["installed"][gen]["generated"])

    def test_user_run_keeps_chmod_in_place(self):
        path = os.path.join(self.home, "user-secret")
        config = self.config()
        state = {}
        with contextlib.redirect_stdout(io.StringIO()):
            secrets_flow.deploy_sops(config["sops"], state, secrets_flow.RunReport())
        os.chmod(path, 0o644)
        ino = os.stat(path).st_ino
        with contextlib.redirect_stdout(io.StringIO()):
            secrets_flow.deploy_sops(config["sops"], state, secrets_flow.RunReport())
        self.assertEqual(os.stat(path).st_ino, ino)

    def test_root_replaces_a_system_secret_others_can_write(self):
        token = os.path.join(self.sys, "credstore", "token")
        state = {}
        self.deploy_root(self.config(), state, {})
        ino = os.stat(token).st_ino
        os.chmod(token, 0o442)
        ok, out = self.deploy_root(self.config(), state, {})
        self.assertTrue(ok, out)
        self.assertNotEqual(os.stat(token).st_ino, ino)
        self.assertEqual(stat.S_IMODE(os.stat(token).st_mode), 0o440)

    def test_root_replaces_a_system_template_another_group_can_write(self):
        caddy = os.path.join(self.sys, "caddy", "Caddyfile")
        state = {}
        self.deploy_root(self.config(), state, {})
        ino = os.stat(caddy).st_ino
        os.chmod(caddy, 0o660)
        real = fsutil.read_current

        def read(path):
            current = real(path)
            if path == caddy and current.exists:
                return dataclasses.replace(current, gid=os.getgid() + 4242)
            return current

        with mock.patch.object(fsutil, "read_current", side_effect=read):
            ok, out = self.deploy_root(self.config(), state, {})
        self.assertTrue(ok, out)
        self.assertNotEqual(os.stat(caddy).st_ino, ino)

    def test_runs_ignore_the_other_runs_templates(self):
        other = os.path.join(self.tmp, "other.yaml")
        with open(other, "w") as f:
            f.write("encrypted\n")
        config = self.config()
        config["sops"]["secrets"]["user"]["sopsFile"] = other
        config["templates"]["mine"] = {
            "path": os.path.join(self.home, "mine"),
            "content": "u ${sops:user}\n",
        }
        # Root never decrypts for a user template.
        self.deploy_root(config, {}, {})
        self.assertFalse([c for c in self.calls if other in c])
        # A system template the user run can't render (owner made later by root's
        # users) does not hold the user's removals.
        user_state = {}
        with contextlib.redirect_stdout(io.StringIO()):
            secrets_flow.deploy_templates(
                config["templates"], config["sops"], user_state, secrets_flow.RunReport()
            )
        self.assertTrue(os.path.exists(os.path.join(self.home, "mine")))
        del config["templates"]["mine"]
        config["templates"]["caddy"]["owner"] = "tools-no-such-user"
        with contextlib.redirect_stdout(io.StringIO()):
            ok = secrets_flow.deploy_templates(
                config["templates"], config["sops"], user_state, secrets_flow.RunReport()
            )
        self.assertTrue(ok)
        self.assertFalse(os.path.exists(os.path.join(self.home, "mine")))

    def test_root_never_chmods_recorded_dirs(self):
        private = os.path.join(self.tmp, "private")
        os.mkdir(private, 0o700)
        state = {"sops": {"createdDirs": [private]}}
        self.deploy_root(self.config(), state, {})
        self.assertEqual(stat.S_IMODE(os.stat(private).st_mode), 0o700)

    def test_omitted_owner_and_group_default_to_root(self):
        token = os.path.join(self.sys, "credstore", "token")
        os.makedirs(os.path.dirname(token))
        with open(token, "w") as f:
            f.write("s3cret")
        os.chmod(token, 0o440)
        config = self.config()
        del config["sops"]["secrets"]["token"]["owner"]
        config["sops"]["secrets"]["token"]["group"] = None
        rows = secrets_flow.diff_system(config, self.tmp, {}, {"sops"})
        # The file is the test user's, not root's: replaced, never chowned in place.
        self.assertTrue(
            rows[0][1][0].startswith(f"  ~ replace {token} (secret; not owned by uid 0")
        )

    def test_root_refuses_a_user_writable_sops_binary(self):
        binary = os.path.join(self.tmp, "sops")
        with open(binary, "w") as f:
            f.write("#!/bin/sh\n")
        config = self.config()
        config["sops"]["binary"] = binary
        state = {}
        ok, out = self.deploy_root(config, state, {})
        self.assertFalse(ok)
        self.assertIn("not root-only", out)
        self.assertFalse(os.path.exists(os.path.join(self.sys, "credstore", "token")))
        self.assertFalse(os.path.exists(os.path.join(self.sys, "caddy", "Caddyfile")))
        self.assertEqual(self.calls, [])
        rows = secrets_flow.diff_system(config, self.tmp, {}, {"sops"})
        self.assertIn("not root-only", "\n".join(rows[0][1]))

    def test_allow_user_owned_binary_lets_root_run_it_with_a_warning(self):
        binary = os.path.join(self.tmp, "sops")
        with open(binary, "w") as f:
            f.write("#!/bin/sh\n")
        config = self.config()
        config["sops"]["binary"] = binary
        config["sops"]["allowUserOwnedBinary"] = True
        with mock.patch.object(secrets_flow, "_unsafe_binary", return_value=(None, binary)):
            ok, out = self.deploy_root(config, {}, {})
        self.assertTrue(ok, out)
        self.assertIn(f"sops: root runs {binary}, which is not root-only", out)
        self.assertNotIn("root will not run it", out)
        self.assertTrue(os.path.exists(os.path.join(self.sys, "credstore", "token")))

    def test_user_writable_sops_binary_leaves_secret_free_system_work_alone(self):
        binary = os.path.join(self.tmp, "sops")
        with open(binary, "w") as f:
            f.write("#!/bin/sh\n")
        config = self.config()
        config["sops"]["binary"] = binary
        del config["sops"]["secrets"]["token"]
        config["templates"]["caddy"]["content"] = "static\n"
        ok, out = self.deploy_root(config, {}, {})
        self.assertTrue(ok, out)
        with open(os.path.join(self.sys, "caddy", "Caddyfile")) as f:
            self.assertEqual(f.read(), "static\n")

    def test_marker_in_a_system_secrets_dir_is_roots(self):
        config = self.config()
        config["sops"]["secretsDir"] = os.path.join(self.sys, "secrets")
        config["sops"]["secrets"]["token"].pop("path")
        marker = os.path.join(self.sys, "secrets", sops.RENDERED_MARKER)
        # The user run leaves it to root and does not fail.
        self.assertTrue(secrets_flow.mark_rendered(config["sops"]))
        self.assertFalse(os.path.exists(marker))
        config["templates"] = {}
        root = {}
        # Not while a user secret is still missing.
        ok, out = self.deploy_root(config, root, {"system": root})
        self.assertTrue(ok, out)
        self.assertFalse(os.path.exists(marker))
        user_state = {"system": root}
        with contextlib.redirect_stdout(io.StringIO()):
            secrets_flow.deploy_sops(config["sops"], user_state, secrets_flow.RunReport())
        ok, out = self.deploy_root(config, root, user_state)
        self.assertTrue(ok, out)
        self.assertTrue(os.path.exists(marker))

    def test_user_marker_waits_for_system_secrets(self):
        config = self.config()
        config["templates"] = {}
        state = {}
        with contextlib.redirect_stdout(io.StringIO()):
            secrets_flow.deploy_sops(config["sops"], state, secrets_flow.RunReport())
        self.assertFalse(secrets_flow.system_rendered(config["sops"], {}, state))
        self.assertFalse(secrets_flow.rendered_in_state(config["sops"], {}, state))
        state["system"] = {}
        self.deploy_root(config, state["system"], state)
        self.assertTrue(secrets_flow.system_rendered(config["sops"], {}, state))
        self.assertTrue(secrets_flow.rendered_in_state(config["sops"], {}, state))

    def test_system_template_reads_a_generated_user_secret(self):
        config = self.config()
        config["sops"]["secrets"]["gen"] = {
            "path": os.path.join(self.home, "gen"),
            "generate": {"length": 16},
        }
        config["templates"]["caddy"]["content"] = "gen ${sops:gen}\n"
        user_state = {}
        with contextlib.redirect_stdout(io.StringIO()):
            secrets_flow.deploy_sops(config["sops"], user_state, secrets_flow.RunReport())
        ok, out = self.deploy_root(config, {}, user_state)
        self.assertTrue(ok, out)
        with open(os.path.join(self.home, "gen")) as f:
            value = f.read()
        with open(os.path.join(self.sys, "caddy", "Caddyfile")) as f:
            self.assertEqual(f.read(), f"gen {value}\n")

    def user_template_on_system_secret(self):
        config = self.config()
        config["sops"]["secrets"]["gen"] = {
            "path": os.path.join(self.sys, "gen"),
            "owner": self.user,
            "group": self.group,
            "generate": {"length": 16},
        }
        config["templates"]["mine"] = {
            "path": os.path.join(self.home, "mine"),
            "content": "gen ${sops:gen}\n",
        }
        return config

    def test_user_template_waiting_on_a_system_secret_does_not_fail_the_user_run(self):
        config = self.user_template_on_system_secret()
        user_state, report = {}, secrets_flow.RunReport()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ok = secrets_flow.deploy_templates(
                config["templates"], config["sops"], user_state, report
            )
        self.assertTrue(ok, out.getvalue())
        self.assertFalse(os.path.exists(os.path.join(self.home, "mine")))
        self.assertEqual(report.awaiting_root, ["mine"])
        self.assertIn("sudo tools deploy", out.getvalue())
        # Root's phase writes the secret; the user's pass after it renders the template.
        self.assertEqual(secrets_flow.late_user_pass(config, user_state), ("sops", "templates"))
        root = {}
        user_state["system"] = root
        self.assertTrue(self.deploy_root(config, root, user_state)[0])
        with contextlib.redirect_stdout(io.StringIO()):
            ok = secrets_flow.deploy_templates(
                config["templates"], config["sops"], user_state, secrets_flow.RunReport()
            )
        self.assertTrue(ok)
        with open(os.path.join(self.sys, "gen")) as f:
            value = f.read()
        with open(os.path.join(self.home, "mine")) as f:
            self.assertEqual(f.read(), f"gen {value}\n")
        self.assertEqual(secrets_flow.late_user_pass(config, user_state), ())

    def test_recorded_user_template_newly_reading_a_system_secret_runs_again(self):
        config = self.user_template_on_system_secret()
        plain = self.user_template_on_system_secret()
        plain["templates"]["mine"]["content"] = "plain\n"
        user_state = {}
        with contextlib.redirect_stdout(io.StringIO()):
            secrets_flow.deploy_templates(
                plain["templates"], plain["sops"], user_state, secrets_flow.RunReport()
            )
            secrets_flow.deploy_templates(
                config["templates"], config["sops"], user_state, secrets_flow.RunReport()
            )
        self.assertEqual(secrets_flow.late_user_pass(config, user_state), ("sops", "templates"))

    def test_root_marks_a_system_secrets_dir_after_the_late_user_pass(self):
        config = self.user_template_on_system_secret()
        config["sops"]["secretsDir"] = os.path.join(self.sys, "secrets")
        config["sops"]["secrets"]["token"].pop("path")
        marker = os.path.join(self.sys, "secrets", sops.RENDERED_MARKER)
        root, report = {}, secrets_flow.RunReport()
        user_state = {"system": root}
        with contextlib.redirect_stdout(io.StringIO()):
            secrets_flow.deploy_sops(config["sops"], user_state, report)
            secrets_flow.deploy_templates(config["templates"], config["sops"], user_state, report)
        self.assertTrue(self.deploy_root(config, root, user_state)[0])
        self.assertFalse(os.path.exists(marker))
        with contextlib.redirect_stdout(io.StringIO()):
            secrets_flow.deploy_templates(
                config["templates"], config["sops"], user_state, secrets_flow.RunReport()
            )
        self.assertTrue(os.path.exists(os.path.join(self.home, "mine")))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(secrets_flow.mark_after_late_pass(config, user_state))
        self.assertTrue(os.path.exists(marker))

    def test_user_template_on_a_recorded_unreadable_system_secret_fails(self):
        config = self.user_template_on_system_secret()
        config["sops"]["secrets"]["gen"]["path"] = os.path.join(self.sys, "credstore", "gen")
        root = {}
        user_state = {"system": root}
        self.assertTrue(self.deploy_root(config, root, user_state)[0])
        credstore = os.path.join(self.sys, "credstore")
        os.chmod(credstore, 0)
        self.addCleanup(os.chmod, credstore, 0o700)
        report = secrets_flow.RunReport()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ok = secrets_flow.deploy_templates(
                config["templates"], config["sops"], user_state, report
            )
        # Root wrote it: the user just can't read it. A real failure, not a wait.
        self.assertFalse(ok, out.getvalue())
        self.assertEqual(report.awaiting_root, [])

    def test_user_template_on_a_recorded_system_secret_gone_missing_awaits_root(self):
        config = self.user_template_on_system_secret()
        root = {}
        user_state = {"system": root}
        self.assertTrue(self.deploy_root(config, root, user_state)[0])
        os.remove(os.path.join(self.sys, "gen"))
        report = secrets_flow.RunReport()
        with contextlib.redirect_stdout(io.StringIO()):
            ok = secrets_flow.deploy_templates(
                config["templates"], config["sops"], user_state, report
            )
        # Root's phase regenerates it, so the user run must not block that phase.
        self.assertTrue(ok)
        self.assertEqual(report.awaiting_root, ["mine"])

    def test_user_template_on_a_missing_user_secret_still_fails(self):
        config = self.user_template_on_system_secret()
        config["sops"]["secrets"]["gen"]["path"] = os.path.join(self.home, "gen")
        with contextlib.redirect_stdout(io.StringIO()):
            ok = secrets_flow.deploy_templates(
                config["templates"], config["sops"], {}, secrets_flow.RunReport()
            )
        self.assertFalse(ok)

    def test_late_user_pass_marks_a_user_secrets_dir_after_system_secrets(self):
        config = self.config()
        config["sops"]["secretsDir"] = os.path.join(self.home, "secrets")
        # A user secret in secretsDir: its marker gates the user's agents.
        del config["sops"]["secrets"]["user"]["path"]
        os.makedirs(config["sops"]["secretsDir"])
        self.assertEqual(secrets_flow.late_user_pass(config, {}), ("sops", "templates"))
        with open(os.path.join(self.home, "secrets", sops.RENDERED_MARKER), "w"):
            pass
        self.assertEqual(secrets_flow.late_user_pass(config, {}), ())

    def test_diff_lists_paths_never_values(self):
        rows = secrets_flow.diff_system(self.config(), self.tmp, {}, {"sops", "templates"})
        text = "\n".join(r for _, section in rows for r in section)
        self.assertEqual([name for name, _ in rows], ["sops", "templates"])
        self.assertIn(os.path.join(self.sys, "credstore", "token"), text)
        self.assertIn("notify: systemd:caddy.service", text)
        self.assertNotIn("s3cret", text)
        self.assertNotIn("user-secret", text)

    def test_scope_limits_sections(self):
        state = {}
        self.deploy_root(self.config(), state, {}, active=("sops",))
        self.assertIn("sops", state)
        self.assertNotIn("templates", state)

    def test_sections_are_root_capable(self):
        self.assertIn("sops", privilege.ROOT_SECTIONS)
        self.assertIn("templates", privilege.ROOT_SECTIONS)

    def test_root_phase_runs_after_users_with_owed_state(self):
        order = []
        owed = {}
        config = self.config(users={"x": {}})
        with (
            mock.patch.object(cli, "users_has_work", return_value=True),
            mock.patch.object(
                cli, "install_users", side_effect=lambda *a: order.append("users") or True
            ),
            mock.patch.object(
                secrets_flow,
                "deploy_system",
                side_effect=lambda c, d, s, a, o, own, **k: (
                    order.append(("secrets", o is owed)) or True
                ),
            ),
        ):
            cli._run_root_sections(config, self.tmp, {}, {"users", "sops"}, owed=owed)
        self.assertEqual(order, ["users", ("secrets", True)])

    def test_root_template_hooks_run_with_file_hooks_before_services(self):
        seen = []

        def files_run(*a, defer=None, **k):
            seen.append("files")
            defer.append(lambda: seen.append("file hooks") or True)
            return True

        def secrets_run(*a, defer=None, **k):
            seen.append("secrets")
            defer.append(lambda: seen.append("template hooks") or True)
            return True

        with (
            mock.patch.object(cli, "files_has_system_work", return_value=True),
            mock.patch.object(cli, "install_files", side_effect=files_run),
            mock.patch.object(secrets_flow, "deploy_system", side_effect=secrets_run),
            mock.patch.object(cli, "launchd_has_work", return_value=True),
            mock.patch.object(
                cli, "install_launchd", side_effect=lambda *a, **k: seen.append("launchd") or True
            ),
        ):
            ok = cli._run_root_sections(
                self.config(), self.tmp, {}, {"files", "sops", "templates", "launchd"}
            )
        self.assertTrue(ok)
        self.assertEqual(seen, ["files", "secrets", "file hooks", "template hooks", "launchd"])

    def test_root_diff_includes_system_secrets(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rows = diff._root_sections(self.config(), self.tmp, ("sops", "templates"), {})
        self.assertEqual([name for name, _ in rows], ["sops", "templates"])


class UnsafeBinaryTest(unittest.TestCase):
    """allowUserOwnedBinary's checks on a fake tree; uid 501 is the invoking user."""

    D, F, L = stat.S_IFDIR, stat.S_IFREG, stat.S_IFLNK

    def check(self, path, tree):
        def lstat(p):
            if p not in tree:
                raise FileNotFoundError(p)
            kind, mode, uid, *rest = tree[p]
            gid = rest[0] if rest else 0
            return os.stat_result((kind | mode, 0, 0, 1, uid, gid, 0, 0, 0, 0))

        def readlink(p):
            return tree[p][3]

        error, resolved = secrets_flow._unsafe_binary(
            path, lstat, readlink, uid=501, acl=lambda checked: self.acl(checked)
        )
        if error is None:
            self.resolved = resolved
        return error

    def acl(self, checked):
        self.checked = checked
        return None

    def base(self, **extra):
        tree = {
            "/": (self.D, 0o755, 0),
            "/trusted": (self.D, 0o755, 501),
            "/trusted/real": (self.F, 0o555, 501),
            "/shared": (self.D, 0o777, 501),
            "/tmp": (self.D, 0o1777, 0),
            "/tmp/mine": (self.D, 0o755, 501),
            "/tmp/mine/sops": (self.F, 0o755, 501),
        }
        tree.update(extra)
        return tree

    def test_owned_by_user_or_root_passes(self):
        self.assertIsNone(self.check("/trusted/real", self.base()))
        self.assertIsNone(self.check("/tmp/mine/sops", self.base()))

    def test_symlink_hop_through_a_world_writable_dir_is_refused(self):
        tree = self.base(
            **{
                "/trusted/sops": (self.L, 0o777, 501, "/shared/hop"),
                "/shared/hop": (self.L, 0o777, 501, "/trusted/real"),
            }
        )
        self.assertIn("/shared, which others can write", self.check("/trusted/sops", tree))
        tree["/shared"] = (self.D, 0o755, 501)
        self.assertIsNone(self.check("/trusted/sops", tree))

    def test_relative_symlink_resolves_against_its_dir(self):
        tree = self.base(**{"/trusted/sops": (self.L, 0o777, 501, "../trusted/real")})
        self.assertIsNone(self.check("/trusted/sops", tree))

    def test_other_owner_anywhere_is_refused(self):
        tree = self.base(**{"/trusted/real": (self.F, 0o555, 777)})
        self.assertIn("owned by uid 777", self.check("/trusted/real", tree))
        tree = self.base(**{"/trusted": (self.D, 0o755, 777)})
        self.assertIn("owned by uid 777", self.check("/trusted/real", tree))
        tree = self.base(
            **{"/tmp/other": (self.D, 0o755, 777), "/tmp/other/sops": (self.F, 0o755, 501)}
        )
        self.assertIn("owned by uid 777", self.check("/tmp/other/sops", tree))

    def test_writable_file_dirs_and_non_files_are_refused(self):
        tree = self.base(**{"/trusted/real": (self.F, 0o575, 501)})
        self.assertIn("group/world-writable", self.check("/trusted/real", tree))
        tree = self.base(**{"/trusted": (self.D, 0o775, 501, 20)})
        self.assertIn("which others can write", self.check("/trusted/real", tree))
        tree = self.base(**{"/trusted": (self.D, 0o775, 501, 0)})
        self.assertIsNone(self.check("/trusted/real", tree))
        self.assertEqual(self.check("/trusted", self.base()), "is not a regular file")
        self.assertIn("cannot be checked", self.check("/trusted/missing", self.base()))
        self.assertEqual(self.check("sops", self.base()), "is not an absolute path")

    def test_resolved_file_and_checked_paths(self):
        tree = self.base(**{"/trusted/sops": (self.L, 0o777, 501, "../trusted/real")})
        self.assertIsNone(self.check("/trusted/sops", tree))
        self.assertEqual(self.resolved, "/trusted/real")
        self.assertEqual(self.checked, ["/", "/trusted", "/trusted/real"])

    def test_acl_refusal_refuses(self):
        self.acl = lambda checked: "/trusted has an ACL allowing write"
        self.assertEqual(
            self.check("/trusted/real", self.base()), "/trusted has an ACL allowing write"
        )

    def test_root_runs_the_file_it_checked(self):
        raw = {"binary": "/link/sops", "allowUserOwnedBinary": True, "secretsDir": "/s"}
        with (
            mock.patch("tools.privilege.root_only", return_value=False),
            mock.patch.object(secrets_flow, "_unsafe_binary", return_value=(None, "/real/sops")),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            decryptor = secrets_flow._root_decryptor(raw)
        self.assertEqual(decryptor._binary(), "/real/sops")


class AclTest(unittest.TestCase):
    def acl(self, platform, rc, out, getfacl="/usr/bin/getfacl"):
        from tools import privilege

        calls = []

        def runner(argv):
            calls.append(argv)
            return rc, out

        with (
            mock.patch.object(privilege.sys, "platform", platform),
            mock.patch("shutil.which", return_value=getfacl),
        ):
            return privilege.acl_error(["/a", "/a/b"], runner), calls

    def test_macos_allow_entries_refuse_deny_entries_do_not(self):
        listing = (
            "drwxr-xr-x  3 root  wheel  96 Dec  6 10:00 /a\n"
            " 0: group:everyone deny delete\n"
            "-rwxr-xr-x  1 root  wheel  10 Dec  6 10:00 /a/b\n"
        )
        self.assertEqual(self.acl("darwin", 0, listing)[0], None)
        error, calls = self.acl("darwin", 0, listing + " 0: user:bob allow write,append\n")
        self.assertEqual(error, "/a/b has an ACL entry user:bob allow write,append")
        self.assertEqual(calls, [["/bin/ls", "-lde", "--", "/a", "/a/b"]])

    def test_macos_fails_closed_when_ls_fails(self):
        self.assertIn("cannot read ACLs", self.acl("darwin", 1, "")[0])

    def test_linux_named_write_entries_refuse(self):
        out = (
            "# file: /a\nuser::rwx\ngroup::r-x\nother::r-x\n\n"
            "# file: /a/b\nuser::rwx\ngroup:wheel:rw-\n"
        )
        self.assertEqual(self.acl("linux", 0, out)[0], "/a/b has an ACL entry group:wheel:rw-")
        out = "# file: /a\nuser::rwx\nuser:bob:r-x\nmask::r-x\n"
        self.assertIsNone(self.acl("linux", 0, out)[0])

    def test_linux_without_getfacl_or_on_error_skips(self):
        error, calls = self.acl("linux", 0, "", getfacl=None)
        self.assertIsNone(error)
        self.assertEqual(calls, [])
        self.assertIsNone(self.acl("linux", 1, "garbage")[0])

    def test_root_only_refuses_on_an_acl(self):
        from tools import privilege

        def st(path):
            return os.stat_result((stat.S_IFDIR | 0o755, 0, 0, 1, 0, 0, 0, 0, 0, 0))

        with mock.patch.object(privilege.os.path, "realpath", side_effect=lambda p: p):
            self.assertTrue(privilege.root_only("/x/y", st, st, acl_fn=lambda c: None))
            self.assertFalse(privilege.root_only("/x/y", st, st, acl_fn=lambda c: "acl"))


if __name__ == "__main__":
    unittest.main()
