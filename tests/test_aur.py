import os
import shutil
import tempfile
import unittest
from unittest import mock

from test_pacman import FakePacman

from tools import privilege
from tools.user import aur, pacman


class FakeAurPacman(FakePacman):
    """FakePacman plus versions (-Q), deptest (-T), local installs (-U) and -S --asdeps."""

    def run(self, cmd, env=None, cwd=None):
        args = cmd[3:]
        if cmd[:1] == [pacman.PACMAN] and args[:1] in (["-Q"], ["-T"], ["-U"], ["-S"], ["-Rn"]):
            self.commands.append(args)
            op = args[0]
            if op in self.fail:
                return 1, "", f"error: {op} failed"
            if op == "-Q":
                lines = [f"{n} {p.get('version', '1-1')}" for n, p in sorted(self.local.items())]
                return self._out(lines)
            if op == "-T":
                missing = [d for d in args[1:] if d.split(">")[0].split("=")[0] not in self.local]
                return (127 if missing else 0), "".join(f"{d}\n" for d in missing), ""
            if op == "-Rn":
                for n in args[2:]:
                    assert not (self.required_by(n) - set(args[2:])), n
                for n in args[2:]:
                    del self.local[n]
                return 0, "", ""
            if op == "-S":
                assert args[1:4] == ["--needed", "--asdeps", "--noconfirm"], args
                for n in args[4:]:
                    if n not in self.sync:
                        return 1, "", f"error: target not found: {n}"
                    self._install(n, "dep")
                return 0, "", ""
            assert args[1:3] == ["--needed", "--noconfirm"], args
            for path in args[3:]:
                name, ver, rel, _ = os.path.basename(path).rsplit("-", 3)
                self.local[name] = {
                    "reason": "explicit",
                    "depends": set(self.built_depends.get(name, ())),
                    "optional": set(),
                    "version": f"{ver}-{rel}",
                }
            return 0, "", ""
        return super().run(cmd, env, cwd)

    built_depends: dict = {}

    def ops(self):
        reads = ("-Q", "-T")
        return [c for c in super().ops() if c[0] not in reads]


class FakeBuilds:
    """The user side: git and makepkg, keyed by the work dir's name. Builds {dir: (version,
    names, deps)}; records every command."""

    def __init__(self, builds):
        self.builds = builds
        self.cmds = []
        self.cwds = []
        self.fail = set()
        self.during_make = lambda: None

    def stream(self, cmd, cwd=None, env=None, stdout=None):
        self.cmds.append(cmd)
        self.cwds.append(cwd)
        if cmd[0] == aur.GIT:
            if "git" in self.fail:
                return 1
            if cmd[1] == "clone":
                os.makedirs(os.path.join(cmd[-1], ".git"))
            return 0
        base = os.path.basename(cwd)
        version, names, deps = self.builds[base[4:] if base.startswith("aur-") else "local"]
        if "--printsrcinfo" in cmd:
            ver, rel = version.rsplit("-", 1)
            stdout.write(f"pkgbase = {base}\n\tpkgver = {ver}\n\tpkgrel = {rel}\n")
            stdout.write("".join(f"\tdepends = {d}\n" for d in deps))
            stdout.write("".join(f"\npkgname = {n}\n\tdepends = runtime-only\n" for n in names))
            return 0
        if "makepkg" in self.fail:
            return 1
        open(os.path.join(cwd, "written-by-makepkg"), "w").close()
        self.during_make()
        for n in names:
            open(os.path.join(env["PKGDEST"], f"{n}-{version}-x86_64.pkg.tar.zst"), "w").close()
        return 0

    def makes(self):
        return sum(1 for c in self.cmds if c[0] == aur.MAKEPKG and "--printsrcinfo" not in c)


class AurTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="aur-home-")
        self.config = tempfile.mkdtemp(prefix="aur-config-")
        self.addCleanup(shutil.rmtree, self.home)
        self.addCleanup(shutil.rmtree, self.config)

    def user(self, builds):
        return aur.User(lambda fn: fn(), self.home, builds.stream)

    def deploy(self, raw, state, fake, builds, update=False, root=True, guard=()):
        with mock.patch.object(pacman, "_host", return_value="arch"):
            return aur.install_aur(
                raw,
                state,
                update,
                root=root,
                run=fake.run,
                config_dir=self.config,
                user=self.user(builds),
                guard=guard,
            )

    def diff(self, raw, state, fake, update=False, lookup=None, root=True):
        with mock.patch.object(pacman, "_host", return_value="arch"):
            return aur.diff_aur(
                raw,
                state,
                update,
                root=root,
                run=fake.run,
                config_dir=self.config,
                lookup=lookup or (lambda names: {}),
            )

    def local_pkgbuild(self, rel, text="pkgver=16.15\npkgrel=1\n"):
        os.makedirs(os.path.join(self.config, rel))
        with open(os.path.join(self.config, rel, "PKGBUILD"), "w") as f:
            f.write(text)

    def test_parse(self):
        self.local_pkgbuild("pkgs/pg")
        raw = {
            "packages": [
                "zsa-zapp",
                {"name": "immich-server", "pkgbase": "immich"},
                {"name": "immich-cli", "pkgbase": "immich"},
                {"name": "pg-libs", "path": "pkgs/pg"},
                {"name": "pg", "path": "pkgs/pg/"},
                {"name": "foo", "pin": "4b667f1"},
            ]
        }
        sources, errors = aur.parse(raw, self.config)
        self.assertEqual(errors, [])
        self.assertEqual(
            [(s.key, s.names, s.pkgbase, s.pin) for s in sources],
            [
                ("aur-zsa-zapp", ["zsa-zapp"], "zsa-zapp", None),
                ("aur-immich", ["immich-server", "immich-cli"], "immich", None),
                (sources[2].key, ["pg-libs", "pg"], None, None),
                ("aur-foo", ["foo"], "foo", "4b667f1"),
            ],
        )
        self.assertTrue(sources[2].key.startswith("path-"))
        self.assertEqual(sources[2].path, os.path.join(self.config, "pkgs/pg"))

    def test_parse_rejects_bad_config(self):
        for raw in (
            [],
            {"packages": "x"},
            {"pkgs": []},
            {"packages": [1]},
            {"packages": ["-x"]},
            {"packages": ["a", "a"]},
            {"packages": [{"name": "a", "url": "x"}]},
            {"packages": [{"name": "a", "pin": "main"}]},
            {"packages": [{"name": "a", "path": "pkgs/pg", "pin": "abcdef1"}]},
            {"packages": [{"name": "a", "path": ""}]},
            {"packages": [{"name": "a", "pkgbase": None}]},
            {"packages": [{"name": "a", "path": None}]},
            {"packages": [{"name": "a", "pin": None}]},
            {"packages": [{"name": "a", "path": "missing"}]},
            {
                "packages": [
                    {"name": "a", "pkgbase": "b"},
                    {"name": "c", "pkgbase": "b", "pin": "abcdef1"},
                ]
            },
        ):
            with self.subTest(raw=raw):
                sources, errors = aur.parse(raw, self.config)
                self.assertTrue(errors)
                self.assertEqual(sources, [])

    def test_srcinfo_reads_the_pkgbase_block(self):
        text = (
            "pkgbase = z\n\tpkgver = 0.5\n\tpkgrel = 2\n\tepoch = 5\n\tmakedepends = git\n"
            f"\tdepends_{os.uname().machine} = dkms\n\tdepends_other = no\n"
            "\npkgname = z\n\tdepends = later\n"
        )
        self.assertEqual(aur.srcinfo(text), ("5:0.5-2", ["git", "dkms"]))
        with self.assertRaises(RuntimeError):
            aur.srcinfo("pkgbase = z\n")

    def test_builds_missing_in_order_and_installs_as_root(self):
        fake = FakeAurPacman(sync={"git": set()})
        builds = FakeBuilds(
            {"pg": ("16.15-1", ["pg"], []), "vec": ("1.1-1", ["vec"], ["pg", "git"])}
        )
        state = {}
        raw = {"packages": ["pg", "vec"]}
        self.assertTrue(self.deploy(raw, state, fake, builds))
        pkg = os.path.join(self.home, ".cache", "tools", "aur", "pkg")
        self.assertEqual(
            fake.ops(),
            [
                ["-U", "--needed", "--noconfirm", f"{pkg}/aur-pg/pg-16.15-1-x86_64.pkg.tar.zst"],
                ["-S", "--needed", "--asdeps", "--noconfirm", "git"],
                ["-U", "--needed", "--noconfirm", f"{pkg}/aur-vec/vec-1.1-1-x86_64.pkg.tar.zst"],
                ["-Rn", "--noconfirm", "git"],
            ],
        )
        self.assertEqual(state, {"pacman": {"installed": ["pg", "vec"], "marked": []}})
        clone = [c for c in builds.cmds if c[1] == "clone"][0]
        self.assertEqual(clone[3], "https://aur.archlinux.org/pg.git")
        make = [c for c in builds.cmds if c[0] == aur.MAKEPKG and "--printsrcinfo" not in c][0]
        self.assertEqual(make[1:], ["--cleanbuild", "--clean", "--nocheck", "--noconfirm"])
        self.assertEqual(self.diff(raw, state, fake), [])
        builds.cmds.clear()
        fake.commands.clear()
        self.assertTrue(self.deploy(raw, state, fake, builds))
        self.assertEqual((builds.cmds, fake.ops()), ([], []))

    def test_split_pkgbase_builds_once(self):
        fake = FakeAurPacman()
        builds = FakeBuilds({"immich": ("4.0-1", ["immich-server", "immich-cli"], [])})
        raw = {"packages": [{"name": "immich-server", "pkgbase": "immich"}]}
        self.assertEqual(
            self.diff(raw, {}, fake), ["  + build and install immich-server (AUR immich)"]
        )
        state = {}
        self.assertTrue(self.deploy(raw, state, fake, builds))
        self.assertEqual(builds.makes(), 1)
        self.assertEqual(len(fake.ops()), 1)
        self.assertEqual(
            fake.ops()[0][-1].rsplit("/", 1)[1], "immich-server-4.0-1-x86_64.pkg.tar.zst"
        )
        self.assertEqual(state, {"pacman": {"installed": ["immich-server"], "marked": []}})

    def test_update_rebuilds_only_what_changed_and_git_always(self):
        fake = FakeAurPacman(
            local={
                "same": {"reason": "explicit", "version": "1-1"},
                "old": {"reason": "explicit", "version": "1-1"},
                "x-git": {"reason": "explicit", "version": "r1-1"},
            }
        )
        builds = FakeBuilds(
            {
                "same": ("1-1", ["same"], []),
                "old": ("2-1", ["old"], []),
                "x-git": ("r1-1", ["x-git"], []),
            }
        )
        raw = {"packages": ["same", "old", "x-git"]}
        self.assertTrue(self.deploy(raw, {}, fake, builds))
        self.assertEqual(builds.cmds, [])
        rows = self.diff(
            raw, {}, fake, update=True, lookup=lambda names: {"same": "1-1", "old": "2-1"}
        )
        self.assertEqual(
            rows, ["  ~ rebuild old 1-1 -> 2-1", "  ~ rebuild x-git (-git: every --update)"]
        )
        state = {}
        self.assertTrue(self.deploy(raw, state, fake, builds, update=True))
        self.assertEqual(builds.makes(), 2)
        self.assertEqual([os.path.basename(c[-1]).split("-")[0] for c in fake.ops()], ["old", "x"])
        self.assertEqual(fake.local["old"]["version"], "2-1")
        self.assertEqual(state, {}, "already installed before tools: never recorded")
        builds.cmds.clear()
        self.assertTrue(self.deploy(raw, state, fake, builds, update=True))
        self.assertEqual([c[3] for c in builds.cmds if c[0] == aur.GIT][:2], ["fetch", "checkout"])
        self.assertEqual(builds.makes(), 1, "only -git once versions match")

    def test_pin_checks_out_the_commit(self):
        fake = FakeAurPacman()
        builds = FakeBuilds({"foo": ("1-1", ["foo"], [])})
        self.assertTrue(
            self.deploy({"packages": [{"name": "foo", "pin": "abcdef1"}]}, {}, fake, builds)
        )
        checkout = [c for c in builds.cmds if "checkout" in c][0]
        self.assertEqual(checkout[-1], "abcdef1")

    def test_local_folder_builds_there_without_git(self):
        self.local_pkgbuild("pkgs/pg", "pkgver=16.15\npkgrel='2'\n")
        fake = FakeAurPacman(local={"pg": {"reason": "explicit", "version": "16.15-1"}})
        builds = FakeBuilds({"local": ("16.15-2", ["pg-libs", "pg"], [])})
        raw = {
            "packages": [{"name": "pg-libs", "path": "pkgs/pg"}, {"name": "pg", "path": "pkgs/pg"}]
        }
        self.assertEqual(
            self.diff(raw, {}, fake, update=True),
            ["  + build and install pg-libs (pkgs/pg)", "  ~ rebuild pg 16.15-1 -> 16.15-2"],
        )
        state = {}
        self.assertTrue(self.deploy(raw, state, fake, builds))
        self.assertFalse([c for c in builds.cmds if c[0] == aur.GIT])
        self.assertEqual(len(fake.ops()[0]), 5)
        self.assertEqual(state, {"pacman": {"installed": ["pg-libs"], "marked": []}})
        self.assertEqual(os.listdir(os.path.join(self.config, "pkgs/pg")), ["PKGBUILD"])
        self.assertTrue(builds.cwds[-1].startswith(os.path.join(self.home, ".cache")))

    def test_pending_upgrades_block_builds(self):
        fake = FakeAurPacman(upgrades=["glibc 1 -> 2"])
        builds = FakeBuilds({"a": ("1-1", ["a"], [])})
        self.assertFalse(self.deploy({"packages": ["a"]}, {}, fake, builds))
        self.assertEqual((builds.cmds, fake.ops()), ([], []))

    def test_failure_stops_later_entries_and_records_nothing(self):
        for fail in ("git", "makepkg"):
            with self.subTest(fail=fail):
                fake = FakeAurPacman()
                builds = FakeBuilds({"a": ("1-1", ["a"], []), "b": ("1-1", ["b"], [])})
                builds.fail.add(fail)
                state = {}
                self.assertFalse(self.deploy({"packages": ["a", "b"]}, state, fake, builds))
                self.assertEqual((fake.ops(), state), ([], {}))
                shutil.rmtree(os.path.join(self.home, ".cache"))

    def test_aur_only_dependency_fails_with_a_hint(self):
        fake = FakeAurPacman()
        builds = FakeBuilds({"a": ("1-1", ["a"], ["aur-only"])})
        with mock.patch.object(aur, "log") as log:
            self.assertFalse(self.deploy({"packages": ["a"]}, {}, fake, builds))
        self.assertIn("listed in aur before a", log.call_args.args[0])
        self.assertEqual(builds.makes(), 0)

    def test_missing_package_file_fails(self):
        fake = FakeAurPacman()
        builds = FakeBuilds({"immich": ("1-1", ["immich-server"], [])})
        raw = {"packages": [{"name": "immich-ml", "pkgbase": "immich"}]}
        self.assertFalse(self.deploy(raw, {}, fake, builds))
        self.assertEqual(fake.ops(), [])

    def test_build_dependencies_nothing_needs_are_removed_after_the_build(self):
        fake = FakeAurPacman(sync={"git": set(), "rt": set()})
        fake.built_depends = {"a": {"rt"}}
        builds = FakeBuilds({"a": ("1-1", ["a"], ["git", "rt"])})
        self.assertTrue(self.deploy({"packages": ["a"]}, {}, fake, builds))
        self.assertEqual(fake.ops()[-1], ["-Rn", "--noconfirm", "git"])
        self.assertEqual(sorted(fake.local), ["a", "rt"])

    def test_build_dependency_cleanup_touches_only_this_runs_unprotected_packages(self):
        fake = FakeAurPacman(
            local={"orphan": {"reason": "dep"}},
            sync={"nodejs": set(), "pnpm": {"nodejs"}, "keep": set()},
        )
        builds = FakeBuilds({"a": ("1-1", ["a"], ["pnpm", "keep"])})
        self.assertTrue(self.deploy({"packages": ["a"]}, {}, fake, builds, guard=("keep",)))
        self.assertEqual(fake.ops()[-1], ["-Rn", "--noconfirm", "nodejs", "pnpm"])
        self.assertEqual(sorted(fake.local), ["a", "keep", "orphan"])
        fake = FakeAurPacman(sync={"git": set()})
        builds = FakeBuilds({"a": ("1-1", ["a"], ["git"])})
        self.assertTrue(self.deploy({"packages": ["a"]}, {}, fake, builds, guard=None))
        self.assertIn("git", fake.local)

    def test_listed_dependency_is_marked_explicit_without_a_pacman_section(self):
        fake = FakeAurPacman(local={"a": {"reason": "dep"}})
        state = {}
        self.assertTrue(self.deploy({"packages": ["a"]}, state, fake, FakeBuilds({})))
        self.assertEqual(fake.ops(), [["-D", "--asexplicit", "a"]])
        self.assertEqual(state, {"pacman": {"installed": [], "marked": ["a"]}})

    def test_build_dependency_cleanup_spares_what_changed_during_the_build(self):
        fake = FakeAurPacman(sync={"git": set(), "make": set()})
        builds = FakeBuilds({"a": ("1-1", ["a"], ["git", "make"])})

        def user_acts():
            fake.local["mine"] = {"reason": "dep", "depends": set(), "optional": set()}
            fake.local["make"]["reason"] = "explicit"

        builds.during_make = user_acts
        self.assertTrue(self.deploy({"packages": ["a"]}, {}, fake, builds))
        self.assertEqual(fake.ops()[-1], ["-Rn", "--noconfirm", "git"])
        self.assertEqual(sorted(fake.local), ["a", "make", "mine"])

    def test_diff_shows_the_mark_unless_pacman_does(self):
        fake = FakeAurPacman(local={"a": {"reason": "dep"}})
        self.assertEqual(
            self.diff({"packages": ["a"]}, {}, fake), ["  ~ mark a as explicitly installed"]
        )
        with mock.patch.object(pacman, "_host", return_value="arch"):
            rows = aur.diff_aur({"packages": ["a"]}, {}, root=True, run=fake.run, marks=False)
        self.assertEqual(rows, [])

    def test_failed_build_dependency_removal_only_warns(self):
        fake = FakeAurPacman(sync={"git": set()}, fail={"-Rn"})
        builds = FakeBuilds({"a": ("1-1", ["a"], ["git"])})
        self.assertTrue(self.deploy({"packages": ["a"]}, {}, fake, builds))
        self.assertIn("git", fake.local)

    def test_build_dependencies_are_removed_after_a_failed_build(self):
        fake = FakeAurPacman(sync={"git": set()})
        builds = FakeBuilds({"a": ("1-1", ["a"], ["git"])})
        builds.fail.add("makepkg")
        self.assertFalse(self.deploy({"packages": ["a"]}, {}, fake, builds))
        self.assertEqual(fake.local, {})

    def test_aur_builds_are_skipped_after_pacman_fails(self):
        from tools import cli

        with (
            mock.patch.object(cli, "pacman_has_work", return_value=True),
            mock.patch.object(cli, "install_pacman", return_value=False),
            mock.patch.object(cli.aur_section, "install_aur") as install_aur,
        ):
            ok = cli._run_root_sections({"aur": {"packages": ["a"]}}, "/tmp", {}, {"pacman", "aur"})
        self.assertFalse(ok)
        install_aur.assert_not_called()

    def test_aur_builds_are_skipped_while_pacman_is_held(self):
        from tools import cli

        with mock.patch.object(cli.aur_section, "install_aur") as install_aur:
            ok = cli._run_root_sections(
                {"pacman": None, "aur": {"packages": ["a"]}}, "/tmp", {}, {"pacman", "aur"}
            )
        self.assertFalse(ok)
        install_aur.assert_not_called()

    def test_no_aur_note_when_aur_is_out_of_scope(self):
        from tools import cli

        with (
            mock.patch.object(cli, "pacman_has_work", return_value=True),
            mock.patch.object(cli, "install_pacman", return_value=False),
            mock.patch.object(cli, "log") as log,
        ):
            cli._run_root_sections({"aur": {"packages": ["a"]}}, "/tmp", {}, {"pacman"})
        self.assertFalse([c for c in log.call_args_list if "aur" in str(c)])

    def test_paths_that_flatten_alike_stay_apart(self):
        self.local_pkgbuild("pkgs/foo-bar")
        self.local_pkgbuild("pkgs/foo/bar")
        raw = {
            "packages": [
                {"name": "a", "path": "pkgs/foo-bar"},
                {"name": "b", "path": "pkgs/foo/bar"},
            ]
        }
        sources, errors = aur.parse(raw, self.config)
        self.assertEqual(errors, [])
        self.assertEqual([s.names for s in sources], [["a"], ["b"]])

    def test_update_diff_reports_a_failed_lookup(self):
        fake = FakeAurPacman(local={"a": {"reason": "explicit"}})

        def lookup(names):
            raise OSError("offline")

        self.assertEqual(
            self.diff({"packages": ["a"]}, {}, fake, update=True, lookup=lookup),
            [
                "  ? AUR lookup failed: offline",
                "  ~ a: rebuild if its version is not 1-1 (version unknown)",
            ],
        )

    def test_as_user_only_notes(self):
        fake = FakeAurPacman()
        builds = FakeBuilds({"a": ("1-1", ["a"], [])})
        with mock.patch.object(aur, "log") as log:
            self.assertEqual(self.diff({"packages": ["a"]}, None, fake, root=False), [])
            self.assertTrue(self.deploy({"packages": ["a"]}, None, fake, builds, root=False))
        self.assertIn(aur.ROOT_HINT, log.call_args.args[0])
        self.assertEqual((builds.cmds, fake.ops()), ([], []))
        with mock.patch.object(privilege, "UNDER_SUDO", True):
            fake.commands.clear()
            self.assertTrue(self.deploy({"packages": ["a"]}, None, fake, builds, root=False))
            self.assertEqual(fake.commands, [])

    def test_ignored_on_macos(self):
        fake = FakeAurPacman()
        with mock.patch.object(pacman, "_host", return_value="darwin"):
            self.assertEqual(aur.diff_aur({"packages": ["a"]}, {}, run=fake.run), [])
            self.assertTrue(aur.install_aur({"packages": ["a"]}, {}, run=fake.run))
        self.assertEqual(fake.commands, [])

    def test_is_a_root_section_after_pacman(self):
        sections = privilege.ROOT_SECTIONS
        self.assertEqual(sections.index("aur"), sections.index("pacman") + 1)


class SharedCleanupTest(unittest.TestCase):
    """pacman's removal step is the only one: aur's names count as wanted there."""

    def run_pacman(self, raw, state, fake, aur_names):
        with mock.patch.object(pacman, "_host", return_value="arch"):
            return pacman.install_pacman(raw, state, run=fake.run, root=True, aur=aur_names)

    def diff_pacman(self, raw, state, fake, aur_names):
        with mock.patch.object(pacman, "_host", return_value="arch"):
            return pacman.diff_pacman(raw, state, run=fake.run, root=True, aur=aur_names)

    def test_names_listed_in_either_section_stay(self):
        for raw, aur_names in ((None, ["a"]), ({"packages": ["a"]}, [])):
            with self.subTest(raw=raw, aur_names=aur_names):
                fake = FakeAurPacman(local={"a": {"reason": "explicit"}}, sync={"a": set()})
                state = {"pacman": {"installed": ["a"], "marked": []}}
                self.assertEqual(self.diff_pacman(raw, state, fake, aur_names), [])
                self.assertTrue(self.run_pacman(raw, state, fake, aur_names))
                self.assertIn("a", fake.local)

    def test_name_in_neither_list_is_removed_unless_protected(self):
        fake = FakeAurPacman(local={"a": {"reason": "explicit"}})
        state = {"pacman": {"installed": ["a"], "marked": []}}
        self.assertFalse(self.run_pacman({"protected": ["a"]}, state, fake, []))
        self.assertIn("a", fake.local)
        self.assertTrue(self.run_pacman({"packages": []}, state, fake, []))
        self.assertNotIn("a", fake.local)
        self.assertEqual(state, {})

    def test_aur_config_errors_hold_removals(self):
        fake = FakeAurPacman(local={"a": {"reason": "explicit"}})
        state = {"pacman": {"installed": ["a"], "marked": []}}
        self.assertIn(
            "  ! aur config has errors; not removing anything",
            self.diff_pacman({"packages": []}, state, fake, None),
        )
        self.assertFalse(self.run_pacman({"packages": []}, state, fake, None))
        self.assertIn("a", fake.local)
        self.assertEqual(aur.names({"aur": {"packages": "x"}}), None)
        self.assertEqual(aur.names({"aur": None}), None)
        self.assertEqual(aur.names({}), [])
        self.assertEqual(aur.names({"aur": {"packages": ["a"]}}), ["a"])

    def test_listed_aur_dependency_is_marked_then_restored(self):
        fake = FakeAurPacman(local={"a": {"reason": "dep"}})
        state = {}
        self.assertTrue(self.run_pacman({"packages": []}, state, fake, ["a"]))
        self.assertEqual(fake.local["a"]["reason"], "explicit")
        self.assertEqual(state, {"pacman": {"installed": [], "marked": ["a"]}})
        self.assertTrue(self.run_pacman({"packages": []}, state, fake, []))
        self.assertEqual(fake.local["a"]["reason"], "dep")

    def test_aur_records_its_builds_for_pacman_to_remove(self):
        state = {"pacman": {"installed": ["x"], "marked": ["a"]}}
        aur._record(state, {"a", "b"})
        self.assertEqual(state, {"pacman": {"installed": ["a", "b", "x"], "marked": []}})


if __name__ == "__main__":
    unittest.main()
