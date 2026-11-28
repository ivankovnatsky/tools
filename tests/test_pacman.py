import json
import os
import tempfile
import unittest
from unittest import mock

from tools import privilege
from tools.user import pacman


class FakePacman:
    """Stand-in for the pacman CLI: a local db {name: {reason, depends, optional}} and
    sync db {name: depends}. Records every command."""

    def __init__(
        self, local=None, sync=None, upgrades=(), fail=(), repos=(), dbpath=None, usage=None
    ):
        self.local = {
            n: {"depends": set(), "optional": set(), **v} for n, v in (local or {}).items()
        }
        self.sync = {n: set(d) for n, d in (sync or {}).items()}
        self.upgrades = list(upgrades)
        self.fail = set(fail)
        self.repos = list(repos)
        self.dbpath = dbpath
        self.usage = dict(usage or {})
        self.syu_out = ""
        self.rs_out = ""
        self.commands = []

    def db(self, repo):
        return os.path.join(self.dbpath, "sync", f"{repo}.db")

    def missing_dbs(self):
        """Syncing repositories without a database, as libalpm sees them."""
        if self.dbpath is None:
            return []
        return [
            r
            for r in self.repos
            if not os.path.isfile(self.db(r)) and {"All", "Sync"} & set(self.usage.get(r, ["All"]))
        ]

    def required_by(self, name):
        return {n for n, p in self.local.items() if name in p["depends"]}

    def optional_for(self, name):
        return {n for n, p in self.local.items() if name in p["optional"]}

    def _install(self, name, reason):
        if name in self.local:
            return
        self.local[name] = {"reason": reason, "depends": set(self.sync[name]), "optional": set()}
        for dep in self.sync[name]:
            self._install(dep, "dep")

    def run(self, cmd, env=None, cwd=None):
        if cmd[0] == pacman.PACMAN_CONF:
            assert env and env.get("LC_ALL") == "C"
            self.commands.append(cmd)
            if "pacman-conf" in self.fail:
                return 1, "", "error: config file /etc/pacman.conf could not be read"
            if cmd[1:] == ["--repo-list"]:
                return 0, "".join(f"{r}\n" for r in self.repos), ""
            if cmd[1:] == ["DBPath"]:
                return 0, f"{self.dbpath}\n", ""
            if cmd[1] == "--repo" and cmd[3:] == ["Usage"]:
                return 0, "".join(f"{u}\n" for u in self.usage.get(cmd[2], ["All"])), ""
            raise AssertionError(f"unexpected pacman-conf command: {cmd}")
        assert cmd[:3] == [pacman.PACMAN, "--color", "never"], cmd
        assert env and env.get("LC_ALL") == "C"
        args = cmd[3:]
        self.commands.append(args)
        op = args[0]
        if op in self.fail:
            return 1, "", f"error: {op} failed"
        names = [a for a in args[1:] if not a.startswith("-") and a != "%n"]
        if op == "-Qq":
            return self._out(sorted(self.local))
        if op == "-Qqe":
            return self._out(sorted(n for n, p in self.local.items() if p["reason"] == "explicit"))
        missing = self.missing_dbs()
        if missing and op == "-Qu":
            name = missing[0]
            return 1, "", f"warning: database file for '{name}' does not exist (use '-Sy')\n"
        if missing and op == "-S":
            return 1, "", f"error: could not find database {missing[0]}"
        if op == "-Slq":
            return self._out(sorted(self.sync))
        if op == "-Qu":
            return self._out(self.upgrades)
        if op == "-Qi":
            return 0, "\n".join(self._info(n) for n in names), ""
        if op == "-D":
            reason = "explicit" if "--asexplicit" in args else "dep"
            for n in names:
                self.local[n]["reason"] = reason
            return 0, "", ""
        if op == "-S":
            assert args[1:3] == ["--needed", "--noconfirm"], args
            for n in names:
                self._install(n, "explicit")
            for n in names:  # targets are explicit even when another target pulls them in
                self.local[n]["reason"] = "explicit"
            return 0, "", ""
        if op == "-Syu":
            for repo in missing:
                open(self.db(repo), "w").close()
            return 0, self.syu_out, ""
        if op == "-Rsp":
            return 0, "\n".join(sorted(self._cascade(names))) + "\n", ""
        if op == "-Rs":
            for n in self._cascade(names):
                del self.local[n]
            return 0, self.rs_out, ""
        raise AssertionError(f"unexpected pacman command: {args}")

    def _cascade(self, names):
        """What -Rs names removes: the targets plus deps nothing left requires."""
        for n in names:
            assert not (self.required_by(n) - set(names)), n
        gone = set(names)
        changed = True
        while changed:
            changed = False
            for n, p in self.local.items():
                if n in gone or p["reason"] != "dep":
                    continue
                left = {r for r in self.required_by(n) if r not in gone}
                if not left and any(n in self.local[g]["depends"] for g in gone):
                    gone.add(n)
                    changed = True
        return gone

    @staticmethod
    def _out(lines):
        return (0, "\n".join(lines) + "\n", "") if lines else (1, "", "")

    def _info(self, name):
        req = sorted(self.required_by(name)) or ["None"]
        opt = sorted(self.optional_for(name)) or ["None"]
        # Wrapped like a narrow tty, plus an Optional Deps value holding colons.
        req_text = req[0] + "".join(f"\n                  {r}" for r in req[1:])
        return (
            f"Name            : {name}\n"
            "Version         : 1-1\n"
            "Optional Deps   : foo: for bar [installed]\n"
            "                  baz: for qux\n"
            f"Required By     : {req_text}\n"
            f"Optional For    : {'  '.join(opt)}\n"
            "Install Reason  : Explicitly installed\n"
        )

    def ops(self):
        reads = ("-Qq", "-Qqe", "-Slq", "-Qu", "-Qi", "-Rsp")
        return [c for c in self.commands if c[0] not in reads and c[0] != pacman.PACMAN_CONF]


class PacmanTest(unittest.TestCase):
    def run_section(self, raw, state, fake, update=False, root=True):
        with mock.patch.object(pacman, "_host", return_value="arch"):
            return pacman.install_pacman(raw, state, update, root=root, run=fake.run)

    def diff(self, raw, state, fake, update=False, root=True):
        with mock.patch.object(pacman, "_host", return_value="arch"):
            return pacman.diff_pacman(raw, state, update, root=root, run=fake.run)

    def test_parse_rejects_bad_config(self):
        for raw in (
            [],
            {"packages": "vim"},
            {"packages": ["-x"]},
            {"aur": []},
            {"packages": [1]},
            {"protected": "nvidia"},
            {"protected": ["Nvidia"]},
            {"protected": ["*"]},
            {"protected": ["**"]},
            {"protected": [None]},
            {"packages": ["vim"], "protected": ["a b"]},
        ):
            with self.subTest(raw=raw):
                packages, guard, errors = pacman.parse(raw)
                self.assertTrue(errors)
                self.assertEqual((packages, guard), ([], ()))
        self.assertEqual(pacman.parse({"packages": ["a", "a", "b++"]}), (["a", "b++"], (), []))
        self.assertEqual(
            pacman.parse({"protected": ["nvidia-open", "nvidia-*", "nvidia-open"]}),
            ([], ("nvidia-open", "nvidia-*"), []),
        )

    def test_installs_missing_from_the_sync_db_without_refresh(self):
        fake = FakePacman(sync={"vim": {"gpm"}, "gpm": set()})
        state = {}
        self.assertTrue(self.run_section({"packages": ["vim"]}, state, fake))
        self.assertEqual(fake.ops(), [["-S", "--needed", "--noconfirm", "vim"]])
        self.assertEqual(state, {"pacman": {"installed": ["vim"], "marked": []}})
        self.assertEqual(fake.local["gpm"]["reason"], "dep")
        self.assertEqual(self.diff({"packages": ["vim"]}, state, fake), [])

    def test_pending_upgrades_block_installs(self):
        fake = FakePacman(sync={"vim": set()}, upgrades=["glibc 2.41-1 -> 2.42-1"])
        state = {}
        rows = self.diff({"packages": ["vim"]}, state, fake)
        self.assertEqual(len(rows), 1)
        self.assertIn("partial upgrade", rows[0])
        self.assertFalse(self.run_section({"packages": ["vim"]}, state, fake))
        self.assertEqual(fake.ops(), [])
        self.assertEqual(state, {})

    def test_ignored_upgrades_do_not_block(self):
        fake = FakePacman(sync={"vim": set()}, upgrades=["linux 7.3-1 -> 7.4-1 [ignored]"])
        self.assertTrue(self.run_section({"packages": ["vim"]}, {}, fake))
        self.assertIn("vim", fake.local)

    def test_update_upgrades_first_then_installs(self):
        fake = FakePacman(sync={"vim": set()}, upgrades=["glibc 2.41-1 -> 2.42-1"])
        self.assertEqual(
            self.diff({"packages": ["vim"]}, {}, fake, update=True),
            ["  ~ upgrade every package (pacman -Syu)", "  + install vim"],
        )
        fake.upgrades = []  # what -Syu leaves behind
        self.assertTrue(self.run_section({"packages": ["vim"]}, {}, fake, update=True))
        self.assertEqual(fake.ops()[0], ["-Syu", "--noconfirm"])
        self.assertEqual(fake.ops()[1], ["-S", "--needed", "--noconfirm", "vim"])

    def test_failed_upgrade_stops_the_section(self):
        fake = FakePacman(sync={"vim": set()}, fail={"-Syu"})
        self.assertFalse(self.run_section({"packages": ["vim"]}, {}, fake, update=True))
        self.assertEqual(fake.ops(), [["-Syu", "--noconfirm"]])

    def test_hook_error_with_exit_zero_fails_and_is_shown(self):
        fake = FakePacman(sync={"vim": set()})
        fake.syu_out = (
            "warning: /etc/x installed as /etc/x.pacnew\n"
            "error: command failed to execute correctly\n"
        )
        with mock.patch.object(pacman, "log") as log:
            self.assertFalse(self.run_section({"packages": ["vim"]}, {}, fake, update=True))
        shown = [c.args[0] for c in log.call_args_list]
        self.assertIn("pacman: error: command failed to execute correctly", shown)
        self.assertIn("pacman: warning: /etc/x installed as /etc/x.pacnew", shown)
        self.assertEqual(fake.ops(), [["-Syu", "--noconfirm"]])

    def test_never_refreshes_without_upgrading(self):
        fake = FakePacman(sync={"vim": set()})
        self.run_section({"packages": ["vim"]}, {}, fake)
        self.run_section({"packages": []}, {}, fake, update=True)
        for cmd in fake.commands:
            self.assertFalse(cmd[0].startswith("-Sy") and cmd[0] != "-Syu", cmd)

    def new_repo_fake(self, **kwargs):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        os.makedirs(os.path.join(tmp.name, "sync"))
        for repo in ("core", "extra"):
            open(os.path.join(tmp.name, "sync", f"{repo}.db"), "w").close()
        return FakePacman(repos=["core", "extra", "multilib"], dbpath=tmp.name + "/", **kwargs)

    def tty(self, answer=None):
        tty = answer is not None
        stdin = mock.patch.object(pacman.sys, "stdin", **{"isatty.return_value": tty})
        prompt = mock.patch.object(pacman.click, "prompt", return_value=answer)
        return stdin, prompt

    def test_new_repository_diff_shows_the_full_upgrade(self):
        fake = self.new_repo_fake(sync={"steam": set()}, upgrades=["glibc 2.41-1 -> 2.42-1"])
        rows = self.diff({"packages": ["steam"]}, {}, fake)
        self.assertEqual(len(rows), 2)
        self.assertIn("pacman -Syu", rows[0])
        self.assertIn("new repository multilib", rows[0])
        self.assertIn("--update", rows[0])
        self.assertEqual(rows[1], "  + install steam")

    def test_new_repository_upgrades_once_confirmed(self):
        fake = self.new_repo_fake(sync={"steam": set()})
        stdin, prompt = self.tty("yes")
        with stdin, prompt as asked, mock.patch.object(pacman, "log") as log:
            self.assertTrue(self.run_section({"packages": ["steam"]}, {}, fake))
        asked.assert_called_once()
        warning = log.call_args_list[0].args[0]
        self.assertIn("multilib", warning)
        self.assertIn("full system upgrade (pacman -Syu)", warning)
        self.assertIn("anything but 'yes'", warning)
        self.assertEqual(fake.ops()[0], ["-Syu", "--noconfirm"])
        self.assertEqual(fake.ops()[1], ["-S", "--needed", "--noconfirm", "steam"])

    def test_new_repository_declined_installs_nothing_and_fails(self):
        fake = self.new_repo_fake(sync={"vim": set()})
        stdin, prompt = self.tty("no")
        with stdin, prompt, mock.patch.object(pacman, "log") as log:
            self.assertFalse(self.run_section({"packages": ["vim"]}, {}, fake))
        self.assertEqual(fake.ops(), [])
        self.assertNotIn(["-Qu"], fake.commands)
        message = log.call_args.args[0]
        self.assertIn("multilib needs a full upgrade first", message)
        self.assertIn("answer yes", message)
        self.assertIn(pacman.UPDATE_HINT, message)

    def test_repository_that_does_not_sync_never_asks(self):
        fake = self.new_repo_fake(sync={"vim": set()}, usage={"multilib": ["Search", "Install"]})
        self.assertEqual(self.diff({"packages": ["vim"]}, {}, fake), ["  + install vim"])
        stdin, prompt = self.tty()
        with stdin, prompt as asked:
            self.assertTrue(self.run_section({"packages": ["vim"]}, {}, fake))
        asked.assert_not_called()
        self.assertEqual(fake.ops(), [["-S", "--needed", "--noconfirm", "vim"]])

    def test_repository_with_sync_usage_asks(self):
        fake = self.new_repo_fake(sync={"vim": set()}, usage={"multilib": ["Sync", "Search"]})
        self.assertIn("new repository multilib", self.diff({"packages": ["vim"]}, {}, fake)[0])

    def test_new_repository_without_a_terminal_fails_without_upgrading(self):
        fake = self.new_repo_fake(sync={"vim": set()})
        stdin, prompt = self.tty()
        with stdin, prompt as asked, mock.patch.object(pacman, "log") as log:
            self.assertFalse(self.run_section({"packages": ["vim"]}, {}, fake))
        asked.assert_not_called()
        self.assertEqual(fake.ops(), [])
        message = log.call_args.args[0]
        self.assertIn("multilib", message)
        self.assertIn("in a terminal", message)
        self.assertIn(pacman.UPDATE_HINT, message)

    def test_new_repository_with_update_does_not_ask(self):
        fake = self.new_repo_fake(sync={"vim": set()})
        self.assertEqual(
            self.diff({"packages": ["vim"]}, {}, fake, update=True),
            ["  ~ upgrade every package (pacman -Syu)", "  + install vim"],
        )
        stdin, prompt = self.tty()
        with stdin, prompt as asked:
            self.assertTrue(self.run_section({"packages": ["vim"]}, {}, fake, update=True))
        asked.assert_not_called()
        self.assertEqual(fake.ops()[0], ["-Syu", "--noconfirm"])

    def test_new_repository_never_upgrades_a_dropped_section_or_removal_phase(self):
        fake = self.new_repo_fake(sync={"vim": set()})
        state = {"pacman": {"installed": ["vim"], "marked": []}}
        fake.local["vim"] = {"reason": "explicit", "depends": set(), "optional": set()}
        stdin, prompt = self.tty()
        self.assertEqual(
            self.diff(None, state, fake),
            ["  - remove vim (and dependencies nothing else requires)"],
        )
        with stdin, prompt as asked:
            self.assertTrue(self.run_section(None, state, fake))
            with mock.patch.object(pacman, "_host", return_value="arch"):
                self.assertTrue(
                    pacman.install_pacman(
                        {"packages": []}, {}, run=fake.run, root=True, phase=pacman.REMOVE
                    )
                )
        asked.assert_not_called()
        self.assertNotIn(["-Syu", "--noconfirm"], fake.commands)

    def test_unreadable_pacman_conf_fails_the_section(self):
        fake = FakePacman(sync={"vim": set()}, fail={"pacman-conf"})
        rows = self.diff({"packages": ["vim"]}, {}, fake)
        self.assertIn("pacman-conf --repo-list failed", rows[0])
        self.assertFalse(self.run_section({"packages": ["vim"]}, {}, fake))
        self.assertEqual(fake.ops(), [])

    def test_unknown_name_is_an_error_and_installs_nothing_else(self):
        fake = FakePacman(sync={"vim": set()})
        state = {}
        rows = self.diff({"packages": ["paru", "vim"]}, state, fake)
        self.assertIn("not in the sync databases", rows[0])
        self.assertFalse(self.run_section({"packages": ["paru", "vim"]}, state, fake))
        self.assertEqual(fake.ops(), [["-S", "--needed", "--noconfirm", "vim"]])

    def test_installed_foreign_package_counts_as_present(self):
        fake = FakePacman(local={"paru": {"reason": "explicit"}})
        self.assertTrue(self.run_section({"packages": ["paru"]}, {}, fake))
        self.assertEqual(fake.ops(), [])

    def test_explicit_package_is_never_recorded_or_removed(self):
        fake = FakePacman(local={"git": {"reason": "explicit"}})
        state = {}
        self.assertTrue(self.run_section({"packages": ["git"]}, state, fake))
        self.assertEqual(state, {})
        self.assertTrue(self.run_section({"packages": []}, state, fake))
        self.assertIn("git", fake.local)
        self.assertEqual(fake.ops(), [])

    def test_dependency_is_marked_and_restored(self):
        fake = FakePacman(
            local={"gpm": {"reason": "dep"}, "vim": {"reason": "explicit", "depends": {"gpm"}}}
        )
        state = {}
        self.assertEqual(
            self.diff({"packages": ["gpm"]}, state, fake), ["  ~ mark gpm as explicitly installed"]
        )
        self.assertTrue(self.run_section({"packages": ["gpm"]}, state, fake))
        self.assertEqual(fake.local["gpm"]["reason"], "explicit")
        self.assertEqual(state, {"pacman": {"installed": [], "marked": ["gpm"]}})
        self.assertEqual(
            self.diff({"packages": []}, state, fake), ["  ~ mark gpm as a dependency again"]
        )
        self.assertTrue(self.run_section({"packages": []}, state, fake))
        self.assertEqual(fake.local["gpm"]["reason"], "dep")
        self.assertEqual(state, {})
        self.assertNotIn(["-Rs", "--noconfirm", "gpm"], fake.commands)

    def test_dropped_package_is_removed_with_its_unneeded_deps(self):
        fake = FakePacman(sync={"vim": {"gpm"}, "gpm": set()})
        state = {}
        self.run_section({"packages": ["vim"]}, state, fake)
        fake.commands.clear()
        self.assertEqual(
            self.diff({"packages": []}, state, fake),
            ["  - remove vim (and dependencies nothing else requires)"],
        )
        self.assertTrue(self.run_section({"packages": []}, state, fake))
        self.assertEqual(fake.ops(), [["-Rs", "--noconfirm", "vim"]])
        self.assertEqual(fake.local, {})
        self.assertEqual(state, {})

    def test_dropped_package_needed_by_another_stays_as_a_dependency(self):
        for key in ("depends", "optional"):
            with self.subTest(key=key):
                fake = FakePacman(sync={"gpm": set()})
                state = {}
                self.run_section({"packages": ["gpm"]}, state, fake)
                fake.local["vim"] = {"reason": "explicit", "depends": set(), "optional": set()}
                fake.local["vim"][key].add("gpm")
                fake.commands.clear()
                self.assertEqual(
                    self.diff({"packages": []}, state, fake),
                    ["  ~ keep gpm as a dependency (needed by vim)"],
                )
                self.assertTrue(self.run_section({"packages": []}, state, fake))
                self.assertEqual(fake.ops(), [["-D", "--asdeps", "gpm"]])
                self.assertEqual(fake.local["gpm"]["reason"], "dep")
                self.assertEqual(state, {})

    def test_dropped_chain_is_removed_together(self):
        fake = FakePacman(sync={"a": set(), "b": {"a"}})
        state = {}
        self.run_section({"packages": ["a", "b"]}, state, fake)
        fake.commands.clear()
        self.assertTrue(self.run_section({"packages": []}, state, fake))
        self.assertIn(["-Rs", "--noconfirm", "a", "b"], fake.commands)
        self.assertEqual(fake.local, {})

    def test_kept_optional_dependency_survives_the_recursive_removal(self):
        fake = FakePacman(sync={"app": {"lib"}, "lib": set()})
        state = {}
        self.run_section({"packages": ["app", "lib"]}, state, fake)
        fake.local["other"] = {"reason": "explicit", "depends": set(), "optional": {"lib"}}
        fake.commands.clear()
        self.assertTrue(self.run_section({"packages": []}, state, fake))
        self.assertIn("lib", fake.local)
        self.assertEqual(fake.local["lib"]["reason"], "dep")
        self.assertNotIn("app", fake.local)
        self.assertEqual(state, {})

    def test_failed_removal_keeps_kept_packages_explicit_and_tracked(self):
        fake = FakePacman(sync={"app": {"lib"}, "lib": set()})
        state = {}
        self.run_section({"packages": ["app", "lib"]}, state, fake)
        fake.local["other"] = {"reason": "explicit", "depends": set(), "optional": {"lib"}}
        fake.fail = {"-Rs"}
        self.assertFalse(self.run_section({"packages": []}, state, fake))
        self.assertEqual(fake.local["lib"]["reason"], "explicit")
        self.assertEqual(state, {"pacman": {"installed": ["app", "lib"], "marked": []}})

    def test_package_freed_by_a_removal_is_removed_in_the_same_run(self):
        fake = FakePacman(sync={"a": set(), "mid": {"a"}, "b": {"mid"}})
        state = {}
        self.run_section({"packages": ["a", "b"]}, state, fake)
        self.assertEqual(fake.local["mid"]["reason"], "dep")
        self.assertTrue(self.run_section({"packages": []}, state, fake))
        self.assertEqual(fake.local, {})
        self.assertEqual(state, {})

    def test_failed_removal_leaves_its_targets_explicit_and_tracked(self):
        fake = FakePacman(sync={"vim": set()})
        state = {}
        self.run_section({"packages": ["vim"]}, state, fake)
        fake.fail = {"-Rs"}
        self.assertFalse(self.run_section({"packages": []}, state, fake))
        self.assertEqual(fake.local["vim"]["reason"], "explicit")
        self.assertEqual(state, {"pacman": {"installed": ["vim"], "marked": []}})

    def test_preview_shows_a_package_the_next_removal_round_frees(self):
        fake = FakePacman(sync={"a": set(), "mid": {"a"}, "b": {"mid"}})
        state = {}
        self.run_section({"packages": ["a", "b"]}, state, fake)
        self.assertEqual(
            self.diff({"packages": []}, state, fake),
            [
                "  - remove b (and dependencies nothing else requires)",
                "  - remove a once the removal above takes along what needs it",
            ],
        )

    def test_failed_removal_preview_still_shows_installs(self):
        fake = FakePacman(sync={"vim": set(), "nano": set()})
        state = {}
        self.run_section({"packages": ["nano"]}, state, fake)
        fake.fail = {"-Rsp"}
        rows = self.diff({"packages": ["vim"]}, state, fake)
        self.assertIn("  + install vim", rows)
        self.assertTrue(any(r.startswith("  ! pacman -Rsp") for r in rows), rows)

    def test_failed_removal_preview_does_not_block_installs(self):
        fake = FakePacman(sync={"vim": set(), "nano": set()})
        state = {}
        self.run_section({"packages": ["nano"]}, state, fake)
        fake.fail = {"-Rsp"}
        self.assertFalse(self.run_section({"packages": ["vim"]}, state, fake))
        self.assertIn("vim", fake.local)
        self.assertIn("nano", fake.local)
        self.assertEqual(state, {"pacman": {"installed": ["nano", "vim"], "marked": []}})

    def test_removal_is_planned_after_installs(self):
        fake = FakePacman(sync={"app": {"lib"}, "lib": set()})
        state = {}
        self.run_section({"packages": ["lib"]}, state, fake)
        self.assertTrue(self.run_section({"packages": ["app"]}, state, fake))
        self.assertIn("lib", fake.local)
        self.assertNotIn(["-Rs", "--noconfirm", "lib"], fake.commands)
        self.assertEqual(state, {"pacman": {"installed": ["app"], "marked": []}})

    def test_partly_failed_mark_records_what_pacman_marked(self):
        fake = FakePacman(local={"gpm": {"reason": "dep"}, "lib": {"reason": "dep"}})
        run = fake.run

        def partial(cmd, env=None, cwd=None):
            if cmd[3:5] == ["-D", "--asexplicit"]:
                fake.commands.append(cmd[3:])
                fake.local["gpm"]["reason"] = "explicit"
                return 1, "", "error: could not set install reason for package lib"
            return run(cmd, env=env, cwd=cwd)

        fake.run = partial
        state = {}
        self.assertFalse(self.run_section({"packages": ["gpm", "lib"]}, state, fake))
        self.assertEqual(state, {"pacman": {"installed": [], "marked": ["gpm"]}})

    def test_failed_mark_holds_removals(self):
        fake = FakePacman(sync={"vim": set()}, local={"gpm": {"reason": "dep"}})
        state = {}
        self.run_section({"packages": ["vim"]}, state, fake)
        fake.fail = {"-D"}
        fake.commands.clear()
        self.assertFalse(self.run_section({"packages": ["gpm"]}, state, fake))
        self.assertIn("vim", fake.local)
        self.assertEqual([c[0] for c in fake.ops()], ["-D"])

    def test_phases_split_installs_and_removals(self):
        fake = FakePacman(sync={"vim": set(), "nano": set()})
        state = {}
        self.run_section({"packages": ["nano"]}, state, fake)
        fake.commands.clear()
        with mock.patch.object(pacman, "_host", return_value="arch"):
            run = fake.run
            self.assertTrue(
                pacman.install_pacman(
                    {"packages": ["vim"]}, state, root=True, run=run, phase=pacman.INSTALL
                )
            )
            self.assertEqual(fake.ops(), [["-S", "--needed", "--noconfirm", "vim"]])
            self.assertIn("nano", fake.local)
            fake.commands.clear()
            self.assertTrue(
                pacman.install_pacman(
                    {"packages": ["vim"]}, state, root=True, run=run, phase=pacman.REMOVE
                )
            )
        self.assertEqual(fake.ops(), [["-Rs", "--noconfirm", "nano"]])
        self.assertEqual(state, {"pacman": {"installed": ["vim"], "marked": []}})

    def test_reinstalled_marked_package_is_only_installed(self):
        fake = FakePacman(sync={"gpm": set()})
        state = {"pacman": {"installed": [], "marked": ["gpm"]}}
        self.assertTrue(self.run_section({"packages": ["gpm"]}, state, fake))
        self.assertEqual(state, {"pacman": {"installed": ["gpm"], "marked": []}})

    def test_protected_package_is_never_removed_or_demoted(self):
        raw = {"packages": [], "protected": ["linux", "openssh"]}
        for name, records in (("linux", "installed"), ("openssh", "marked")):
            with self.subTest(name=name):
                fake = FakePacman(local={name: {"reason": "explicit"}})
                state = {"pacman": {"installed": [], "marked": [], records: [name]}}
                before = json.loads(json.dumps(state))
                rows = self.diff(raw, state, fake)
                self.assertEqual(len(rows), 1)
                self.assertIn(f"! {name} left config but is protected", rows[0])
                self.assertFalse(self.run_section(raw, state, fake))
                self.assertEqual(fake.ops(), [])
                self.assertEqual(fake.local[name]["reason"], "explicit")
                self.assertEqual(state, before)

    def test_nothing_is_protected_without_config(self):
        for name in ("base", "linux", "systemd", "pacman", "openssh", "vim"):
            self.assertFalse(pacman.protected(name), name)

    def test_config_protected_matches_names_and_globs_only(self):
        guard = ("nvidia-open", "zfs-*")
        for name in ("nvidia-open", "zfs-utils"):
            self.assertTrue(pacman.protected(name, guard), name)
        for name in ("nvidia-utils", "linux", "openssh"):
            self.assertFalse(pacman.protected(name, guard), name)

    def test_config_protected_package_is_never_removed_or_demoted(self):
        for records in ("installed", "marked"):
            with self.subTest(records=records):
                fake = FakePacman(local={"nvidia-open": {"reason": "explicit"}})
                state = {"pacman": {"installed": [], "marked": [], records: ["nvidia-open"]}}
                raw = {"packages": [], "protected": ["nvidia-*"]}
                before = json.loads(json.dumps(state))
                rows = self.diff(raw, state, fake)
                self.assertEqual(len(rows), 1)
                self.assertIn("! nvidia-open left config but is protected", rows[0])
                self.assertFalse(self.run_section(raw, state, fake))
                self.assertEqual(fake.ops(), [])
                self.assertEqual(fake.local["nvidia-open"]["reason"], "explicit")
                self.assertEqual(state, before)
        fake = FakePacman(local={"nvidia-open": {"reason": "explicit"}})
        state = {"pacman": {"installed": ["nvidia-open"], "marked": []}}
        self.assertTrue(self.run_section({"packages": []}, state, fake))
        self.assertNotIn("nvidia-open", fake.local)

    def test_removal_that_would_cascade_into_a_config_protected_package_stops(self):
        fake = FakePacman(sync={"cuda-tool": {"nvidia-utils"}, "nvidia-utils": set()})
        state = {}
        self.run_section({"packages": ["cuda-tool"]}, state, fake)
        fake.commands.clear()
        raw = {"packages": [], "protected": ["nvidia-utils"]}
        rows = self.diff(raw, state, fake)
        self.assertIn("would also remove protected nvidia-utils", rows[0])
        self.assertFalse(self.run_section(raw, state, fake))
        self.assertEqual(fake.ops(), [])
        self.assertIn("nvidia-utils", fake.local)
        self.assertEqual(state, {"pacman": {"installed": ["cuda-tool"], "marked": []}})

    def test_invalid_protected_holds_the_section(self):
        fake = FakePacman(local={"vim": {"reason": "explicit"}})
        state = {"pacman": {"installed": ["vim"], "marked": []}}
        raw = {"packages": [], "protected": ["*"]}
        self.assertEqual(
            self.diff(raw, state, fake),
            ["  ! pacman.protected: '*' is not a package name or glob"],
        )
        with mock.patch.object(pacman, "log"):
            self.assertFalse(self.run_section(raw, state, fake))
        self.assertEqual(fake.ops(), [])
        self.assertIn("vim", fake.local)

    def test_remove_phase_refuses_while_a_listed_package_is_missing(self):
        fake = FakePacman(sync={"old": set(), "new": set()})
        state = {}
        self.assertTrue(self.run_section({"packages": ["old"]}, state, fake))
        fake.commands.clear()
        with (
            mock.patch.object(pacman, "_host", return_value="arch"),
            mock.patch.object(pacman, "log"),
        ):
            ok = pacman.install_pacman(
                {"packages": ["new"]}, state, root=True, run=fake.run, phase=pacman.REMOVE
            )
        self.assertFalse(ok)
        self.assertEqual(fake.ops(), [])
        self.assertIn("old", fake.local)
        self.assertEqual(state, {"pacman": {"installed": ["old"], "marked": []}})

    def test_keyring_failure_is_reported_never_forced(self):
        fake = FakePacman(sync={"vim": set()})

        def run(cmd, env=None, cwd=None):
            if cmd[3:4] == ["-S"]:
                fake.commands.append(cmd[3:])
                return 1, "", "error: vim: signature from X is invalid"
            return fake.run(cmd, env, cwd)

        with (
            mock.patch.object(pacman, "_host", return_value="arch"),
            mock.patch.object(pacman, "log") as log,
        ):
            self.assertFalse(pacman.install_pacman({"packages": ["vim"]}, {}, root=True, run=run))
        self.assertIn("keyring or mirror problem", " ".join(c.args[0] for c in log.call_args_list))
        for cmd in fake.commands:
            self.assertFalse({"--overwrite", "-dd", "-Sdd", "-Rdd"} & set(cmd), cmd)

    def test_vanished_package_is_forgotten(self):
        fake = FakePacman()
        state = {"pacman": {"installed": ["vim"], "marked": ["gpm"]}}
        self.assertEqual(
            self.diff({"packages": []}, state, fake),
            ["  ~ forget gpm (no longer installed)", "  ~ forget vim (no longer installed)"],
        )
        self.assertTrue(self.run_section({"packages": []}, state, fake))
        self.assertEqual(state, {})
        self.assertEqual(fake.ops(), [])

    def test_failed_install_records_nothing(self):
        fake = FakePacman(sync={"vim": set()}, fail={"-S"})
        state = {}
        self.assertFalse(self.run_section({"packages": ["vim"]}, state, fake))
        self.assertEqual(state, {})

    def test_failed_removal_keeps_the_record(self):
        fake = FakePacman(sync={"vim": set()})
        state = {}
        self.run_section({"packages": ["vim"]}, state, fake)
        fake.fail = {"-Rs"}
        self.assertFalse(self.run_section({"packages": []}, state, fake))
        self.assertEqual(state, {"pacman": {"installed": ["vim"], "marked": []}})

    def test_removal_with_a_hook_error_forgets_what_it_removed(self):
        fake = FakePacman(sync={"vim": set(), "git": set()})
        state = {}
        self.run_section({"packages": ["vim", "git"]}, state, fake)
        fake.rs_out = "error: command failed to execute correctly\n"
        self.assertFalse(self.run_section({"packages": ["git"]}, state, fake))
        self.assertNotIn("vim", fake.local)
        self.assertEqual(state, {"pacman": {"installed": ["git"], "marked": []}})

    def test_runs_pacman_with_roots_home_not_the_users(self):
        fake = FakePacman(sync={"vim": set()})
        envs = []
        run = fake.run
        fake.run = lambda cmd, env=None, cwd=None: envs.append(env) or run(cmd, env, cwd)
        root = mock.Mock(pw_dir="/root", pw_name="root")
        user = {"HOME": "/home/u", "USER": "u", "LOGNAME": "u"}
        with (
            mock.patch.dict(pacman.os.environ, user),
            mock.patch.object(pacman.pwd, "getpwuid", return_value=root),
        ):
            self.assertTrue(self.run_section({"packages": ["vim"]}, {}, fake))
        self.assertTrue(envs)
        for env in envs:
            self.assertEqual((env["HOME"], env["USER"], env["LOGNAME"]), ("/root", "root", "root"))

    def test_failed_query_holds_the_section(self):
        fake = FakePacman(sync={"vim": set()}, fail={"-Qq"})
        self.assertFalse(self.run_section({"packages": ["vim"]}, {}, fake))
        self.assertEqual(fake.ops(), [])
        self.assertIn("failed", self.diff({"packages": ["vim"]}, {}, fake)[0])

    def test_as_user_only_notes(self):
        fake = FakePacman(sync={"vim": set()})
        with mock.patch.object(pacman, "log") as log:
            self.assertEqual(self.diff({"packages": ["vim"]}, None, fake, root=False), [])
            self.assertTrue(self.run_section({"packages": ["vim"]}, None, fake, root=False))
        self.assertEqual(fake.ops(), [])
        self.assertIn("sudo tools deploy", log.call_args.args[0])
        fake.commands.clear()
        with mock.patch.object(privilege, "UNDER_SUDO", True):
            self.assertTrue(self.run_section({"packages": ["vim"]}, None, fake, root=False))
        self.assertEqual(fake.commands, [])

    def test_as_user_update_notes_the_upgrade(self):
        fake = FakePacman(local={"vim": {"reason": "explicit"}}, sync={"vim": set()})
        with mock.patch.object(pacman, "log") as log:
            self.assertTrue(self.run_section({"packages": ["vim"]}, None, fake, root=False))
            log.assert_not_called()
            self.assertTrue(
                self.run_section({"packages": ["vim"]}, None, fake, update=True, root=False)
            )
        self.assertEqual(fake.ops(), [])
        self.assertIn(pacman.UPDATE_HINT, log.call_args.args[0])

    def test_dropped_section_never_upgrades(self):
        fake = FakePacman(sync={"vim": set()})
        state = {}
        self.run_section({"packages": ["vim"]}, state, fake)
        fake.commands.clear()
        self.assertEqual(
            self.diff(None, state, fake, update=True),
            ["  - remove vim (and dependencies nothing else requires)"],
        )
        self.assertTrue(self.run_section(None, state, fake, update=True))
        self.assertNotIn(["-Syu", "--noconfirm"], fake.commands)
        self.assertEqual(state, {})

    def test_user_child_under_sudo_stays_silent_even_on_config_errors(self):
        fake = FakePacman()
        with mock.patch.object(privilege, "UNDER_SUDO", True):
            self.assertTrue(self.run_section({"packages": "vim"}, None, fake, root=False))
            self.assertEqual(self.diff({"packages": "vim"}, None, fake, root=False), [])
        self.assertEqual(fake.commands, [])

    def test_ignored_on_macos_and_noted_without_pacman(self):
        fake = FakePacman()
        with mock.patch.object(pacman, "_host", return_value="darwin"):
            self.assertEqual(pacman.diff_pacman({"packages": ["vim"]}, {}, run=fake.run), [])
            self.assertTrue(pacman.install_pacman({"packages": ["vim"]}, {}, run=fake.run))
        with mock.patch.object(pacman, "_host", return_value="missing"):
            rows = pacman.diff_pacman({"packages": ["vim"]}, {}, run=fake.run)
        self.assertEqual(rows, [f"  ? pacman not found at {pacman.PACMAN}"])
        self.assertEqual(fake.commands, [])

    def test_is_a_root_section(self):
        self.assertIn("pacman", privilege.ROOT_SECTIONS)


if __name__ == "__main__":
    unittest.main()
