import contextlib
import io
import os
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

import trash_fake

from tools import diff as diff_mod
from tools.state import StateFileError
from tools.user import git_repos, secrets_flow

setUpModule = trash_fake.start
tearDownModule = trash_fake.stop


class FakeGit:
    """Stand-in for git, with per-repo dirty/unpushed state."""

    def __init__(
        self, dirty=(), unpushed=(), failing_status=(), stashed=(), origins=None, failing=()
    ):
        # origins: {path: [origin URLs]}; unlisted paths have no origin
        self.origins = dict(origins or {})
        # verbs whose command fails, e.g. "remote"
        self.failing = set(failing)
        self.dirty = set(dirty)
        self.unpushed = set(unpushed)
        self.failing_status = set(failing_status)
        self.stashed = set(stashed)
        self.commands = []

    def run(self, cmd, env=None, cwd=None):
        self.commands.append(cmd)
        # ["git", "-C", <path>, <verb>, ...]
        path = cmd[2] if len(cmd) > 2 and cmd[1] == "-C" else ""
        verb = cmd[3] if len(cmd) > 3 and cmd[1] == "-C" else cmd[1]
        if verb in self.failing:
            return 1, "", f"{verb} failed"
        if verb == "config" and "--get-all" in cmd:
            # an entry is a URL in .git/config itself, or a (where, URL) pair
            # for one from elsewhere (global config, an included file)
            urls = [u if isinstance(u, tuple) else ("own", u) for u in self.origins.get(path, [])]
            if "--no-includes" in cmd:
                urls = [p for p in urls if p[0] == "own"]
            out = "".join(f"{u}\n" for _, u in urls)
            return (0, out, "") if urls else (1, "", "")
        if verb == "status":
            if path in self.failing_status:
                return 1, "", "not a repo"
            return 0, (" M file.txt" if path in self.dirty else ""), ""
        if verb == "stash":
            return 0, ("stash@{0}: WIP" if path in self.stashed else ""), ""
        if verb == "log":
            return 0, ("abc1234 local commit" if path in self.unpushed else ""), ""
        return 0, "", ""


class PlanStateTest(unittest.TestCase):
    def test_non_list_state_is_an_error_not_removals(self):
        state = {"gitRepos": {"~/Sources/a": "x"}}
        with self.assertRaises(StateFileError):
            git_repos.plan({}, state)


class CheckoutTest(unittest.TestCase):
    def test_git_file_counts_as_checkout(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(git_repos.is_checkout(d))
            with open(os.path.join(d, ".git"), "w") as f:
                f.write("gitdir: /elsewhere/.git/worktrees/x\n")
            self.assertTrue(git_repos.is_checkout(d))
            with open(os.path.join(d, ".git"), "w") as f:
                f.write("not a pointer\n")
            self.assertFalse(git_repos.is_checkout(d))

    def test_writes_under_worktree_checkout_allowed(self):
        from tools.user import secrets_flow

        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, ".git"), "w") as f:
                f.write("gitdir: /elsewhere\n")
            c = secrets_flow.ownership_conflicts(git_repos_raw={d: "u"})
            self.assertIsNone(c.get(os.path.join(d, "x")))


class GitReposRemovalTest(unittest.TestCase):
    def _reconcile(self, repos, state, fake, removed):
        with (
            mock.patch.object(git_repos, "system_bin", return_value="git"),
            mock.patch.object(git_repos, "system_dir", return_value="/usr/bin"),
            mock.patch.object(git_repos, "run_command", fake.run),
            mock.patch.object(git_repos.fsutil, "trash", side_effect=removed.append),
        ):
            return git_repos.install_git_repos(repos, state)

    def test_clean_repo_dropped_from_config_is_removed(self):
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(os.path.join(d, ".git"))
            state = {"gitRepos": [d]}
            removed = []

            self._reconcile({}, state, FakeGit(), removed)

            self.assertEqual(removed, [d])
            self.assertEqual(state["gitRepos"], [])

    def test_repo_with_uncommitted_work_is_kept(self):
        # Uncommitted work must not be removed, even to the Trash.
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(os.path.join(d, ".git"))
            state = {"gitRepos": [d]}
            removed = []

            self._reconcile({}, state, FakeGit(dirty=[d]), removed)

            self.assertEqual(removed, [])

    def test_repo_with_unpushed_commits_is_kept(self):
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(os.path.join(d, ".git"))
            state = {"gitRepos": [d]}
            removed = []

            self._reconcile({}, state, FakeGit(unpushed=[d]), removed)

            self.assertEqual(removed, [])

    def test_repo_with_stashed_work_is_kept(self):
        # Stash entries are neither status output nor branch commits; removal
        # would take them silently.
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(os.path.join(d, ".git"))
            state = {"gitRepos": [d]}
            removed = []

            self._reconcile({}, state, FakeGit(stashed=[d]), removed)

            self.assertEqual(removed, [])

    def test_local_work_check_covers_all_refs(self):
        # --all (all local refs plus HEAD), not --branches: a detached-HEAD
        # or local-tag-only commit is local work too.
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(os.path.join(d, ".git"))
            state = {"gitRepos": [d]}
            fake = FakeGit()

            self._reconcile({}, state, fake, [])

            log_cmds = [c for c in fake.commands if len(c) > 3 and c[3] == "log"]
            self.assertTrue(log_cmds)
            self.assertIn("--all", log_cmds[0])
            self.assertNotIn("--branches", log_cmds[0])

    def test_failed_trash_keeps_repo_tracked(self):
        # A stubborn checkout must not abort the deploy, and must stay in
        # state so the next run retries.
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(os.path.join(d, ".git"))
            state = {"gitRepos": [d]}

            def boom(path):
                raise OSError("permission denied")

            with (
                mock.patch.object(git_repos, "system_bin", return_value="git"),
                mock.patch.object(git_repos, "system_dir", return_value="/usr/bin"),
                mock.patch.object(git_repos, "run_command", FakeGit().run),
                mock.patch.object(git_repos.fsutil, "trash", side_effect=boom),
            ):
                result = git_repos.install_git_repos({}, state)

            self.assertFalse(result)
            self.assertIn(d, state["gitRepos"])

    def test_unreadable_repo_is_kept(self):
        # A path git cannot interrogate counts as having work: refusing to
        # delete costs a stale directory, deleting costs the work.
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(os.path.join(d, ".git"))
            state = {"gitRepos": [d]}
            removed = []

            self._reconcile({}, state, FakeGit(failing_status=[d]), removed)

            self.assertEqual(removed, [])

    def test_tracked_non_checkout_is_released_not_removed(self):
        # git -C on a dir without .git interrogates the enclosing repo, which
        # reads clean when its .gitignore is `**`.
        with tempfile.TemporaryDirectory() as d:
            state = {"gitRepos": [d]}
            removed = []

            self.assertTrue(self._reconcile({}, state, FakeGit(), removed))

            self.assertEqual(removed, [])
            self.assertTrue(os.path.isdir(d))
            self.assertEqual(state["gitRepos"], [])

    def test_untracked_directory_is_never_removed(self):
        with tempfile.TemporaryDirectory() as d:
            # Present on disk, absent from state: not ours.
            state = {"gitRepos": []}
            removed = []

            self._reconcile({}, state, FakeGit(), removed)

            self.assertEqual(removed, [])
            self.assertTrue(os.path.isdir(d))

    def test_dropping_last_repo_still_reconciles(self):
        # cli gates on config-or-state; the reconciler must not early-return
        # on an empty config while state still tracks something.
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(os.path.join(d, ".git"))
            state = {"gitRepos": [d]}
            removed = []

            self._reconcile({}, state, FakeGit(), removed)

            self.assertEqual(removed, [d])


class GitReposUpdateTest(unittest.TestCase):
    def _reconcile(self, repos, state, fake, update=False):
        with (
            mock.patch.object(git_repos, "system_bin", return_value="git"),
            mock.patch.object(git_repos, "system_dir", return_value="/usr/bin"),
            mock.patch.object(git_repos, "run_command", fake.run),
        ):
            return git_repos.install_git_repos(repos, state, update)

    def _pulls(self, fake):
        return [c for c in fake.commands if c[3:4] == ["pull"]]

    def test_existing_checkouts_are_pulled_only_with_update(self):
        with tempfile.TemporaryDirectory() as tracked, tempfile.TemporaryDirectory() as found:
            for d in (tracked, found):
                os.mkdir(os.path.join(d, ".git"))
            repos = {tracked: "u", found: "u"}
            state = {"gitRepos": [tracked]}

            fake = FakeGit()
            self.assertTrue(self._reconcile(repos, state, fake))
            self.assertEqual(self._pulls(fake), [])
            self.assertEqual(state["gitRepos"], sorted([tracked, found]))

            fake = FakeGit()
            self.assertTrue(self._reconcile(repos, state, fake, update=True))
            self.assertEqual(
                sorted(self._pulls(fake)),
                sorted(["git", "-C", d, "pull", "--ff-only"] for d in (tracked, found)),
            )

    def test_non_repo_directory_is_not_marked_installed(self):
        # Marking it installed would make it a removal candidate later.
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "keep"), "w").close()
            state = {}
            fake = FakeGit()

            self.assertFalse(self._reconcile({d: "https://example/r.git"}, state, fake))

            self.assertNotIn(d, state.get("gitRepos", []))

    def test_empty_directory_is_cloned_into(self):
        with tempfile.TemporaryDirectory() as d:
            state = {}
            fake = FakeGit()

            self.assertTrue(self._reconcile({d: "https://example/r.git"}, state, fake))

            self.assertIn(["git", "clone", "https://example/r.git", d], fake.commands)
            self.assertEqual(state["gitRepos"], [d])

    def test_tracked_emptied_directory_is_cloned_again(self):
        with tempfile.TemporaryDirectory() as d:
            state = {"gitRepos": [d]}
            fake = FakeGit()

            self.assertTrue(self._reconcile({d: "u"}, state, fake))

            self.assertIn(["git", "clone", "u", d], fake.commands)

    def test_concurrent_clones_keep_order_and_survive_a_failure(self):
        with tempfile.TemporaryDirectory() as root:
            dests = [os.path.join(root, n) for n in ("a", "b", "c")]
            fake = FakeGit()

            def run(cmd, env=None, cwd=None):
                if cmd[1] == "clone" and cmd[-1] == dests[0]:
                    threading.Event().wait(0.1)
                if cmd[1] == "clone" and cmd[-1] == dests[1]:
                    return 128, "", "boom"
                return fake.run(cmd, env, cwd)

            fake_run = mock.Mock(side_effect=run)
            out = io.StringIO()
            state = {}
            with (
                mock.patch.dict(os.environ, {"TOOLS_JOBS": "3"}),
                mock.patch.object(git_repos, "system_bin", return_value="git"),
                mock.patch.object(git_repos, "system_dir", return_value="/usr/bin"),
                mock.patch.object(git_repos, "run_command", fake_run),
                contextlib.redirect_stdout(out),
            ):
                ok = git_repos.install_git_repos({d: f"u{d}" for d in dests}, state)

            self.assertFalse(ok)
            self.assertEqual(state["gitRepos"], [dests[0], dests[2]])
            lines = [line.replace("\033[0m", "")[5:] for line in out.getvalue().splitlines()]
            self.assertEqual(
                lines,
                [
                    f"Cloning git repo: u{dests[0]} -> {dests[0]}",
                    f"Cloning git repo: u{dests[1]} -> {dests[1]}",
                    f"Failed to clone u{dests[1]}: boom",
                    f"Cloning git repo: u{dests[2]} -> {dests[2]}",
                ],
            )

    def test_concurrent_runs_never_prompt(self):
        with tempfile.TemporaryDirectory() as root:
            calls = {}

            def fake_run(cmd, **kwargs):
                calls[cmd[-1]] = kwargs
                return subprocess.CompletedProcess(cmd, 0, "", "")

            dests = [os.path.join(root, n) for n in ("a", "b")]
            single = os.path.join(root, "single")
            env = {"TOOLS_JOBS": "2", "GIT_SSH_COMMAND": "my-ssh"}
            with (
                mock.patch.dict(os.environ, env),
                mock.patch.object(git_repos, "system_bin", return_value="git"),
                mock.patch.object(git_repos, "system_dir", return_value="/usr/bin"),
                mock.patch("tools.util.subprocess.run", fake_run),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                git_repos.install_git_repos({d: "u" for d in dests}, {})
                git_repos.install_git_repos({single: "u"}, {})
            for d in dests:
                self.assertIs(calls[d]["stdin"], subprocess.DEVNULL)
                self.assertEqual(calls[d]["env"]["GIT_TERMINAL_PROMPT"], "0")
                self.assertEqual(calls[d]["env"]["GIT_ASKPASS"], "")
                self.assertEqual(calls[d]["env"]["GIT_SSH_COMMAND"], "my-ssh")
            self.assertIsNone(calls[single]["stdin"])
            self.assertNotIn("GIT_TERMINAL_PROMPT", calls[single]["env"])

    def test_nested_checkouts_run_one_at_a_time(self):
        with tempfile.TemporaryDirectory() as root:
            outer, inner = root + "/o", root + "/o/i"
            jobs = []
            real = git_repos.for_each_ordered

            def spy(fn, items, n, on_result, **kwargs):
                jobs.append(n)
                return real(fn, items, n, on_result, **kwargs)

            with mock.patch.object(git_repos, "for_each_ordered", spy):
                self._reconcile({outer: "u", inner: "v"}, {}, FakeGit())
            self.assertEqual(jobs, [1])

    def test_worktrees_of_one_repo_pull_one_at_a_time(self):
        with tempfile.TemporaryDirectory() as root:
            main, linked, other = (os.path.join(root, n) for n in ("main", "linked", "other"))
            for d in (main, linked, other):
                os.makedirs(os.path.join(d, ".git"))
            fake = FakeGit()
            common = {main: f"{main}/.git", linked: f"{main}/.git", other: f"{other}/.git"}

            def run(cmd, env=None, cwd=None):
                if cmd[3:5] == ["rev-parse", "--path-format=absolute"]:
                    return 0, common[cmd[2]] + "\n", ""
                return fake.run(cmd, env, cwd)

            jobs = []
            real = git_repos.for_each_ordered

            def spy(fn, items, n, on_result, **kwargs):
                jobs.append(n)
                return real(fn, items, n, on_result, **kwargs)

            repos = {d: "u" for d in (main, linked, other)}
            state = {"gitRepos": sorted(repos)}
            with (
                mock.patch.dict(os.environ, {"TOOLS_JOBS": "3"}),
                mock.patch.object(git_repos, "for_each_ordered", spy),
            ):
                self.assertTrue(self._reconcile(repos, state, mock.Mock(run=run), update=True))
                del common[linked]
                self.assertTrue(
                    self._reconcile({main: "u", other: "u"}, state, mock.Mock(run=run), update=True)
                )
            self.assertEqual(jobs, [1, 3])

    def test_interrupt_keeps_finished_clones(self):
        with tempfile.TemporaryDirectory() as root:
            first, second = os.path.join(root, "a"), os.path.join(root, "b")
            fake = FakeGit()

            def run(cmd, env=None, cwd=None):
                if cmd[1] == "clone" and cmd[-1] == second:
                    raise KeyboardInterrupt
                return fake.run(cmd, env, cwd)

            state = {}
            with (
                mock.patch.dict(os.environ, {"TOOLS_JOBS": "1"}),
                contextlib.redirect_stdout(io.StringIO()),
                self.assertRaises(KeyboardInterrupt),
            ):
                self._reconcile({first: "u", second: "v"}, state, mock.Mock(run=run))
            self.assertEqual(state["gitRepos"], [first])


class GitReposSpellingTest(unittest.TestCase):
    def test_other_spelling_of_a_declared_repo_is_not_removed(self):
        with tempfile.TemporaryDirectory() as home:
            home = os.path.realpath(home)
            repo = os.path.join(home, "r")
            os.makedirs(os.path.join(repo, ".git"))
            state = {"gitRepos": [repo]}
            fake, removed = FakeGit(), []
            with (
                mock.patch.dict(os.environ, {"HOME": home}),
                mock.patch.object(git_repos, "system_bin", return_value="git"),
                mock.patch.object(git_repos, "system_dir", return_value="/usr/bin"),
                mock.patch.object(git_repos, "run_command", fake.run),
                mock.patch.object(git_repos.fsutil, "trash", side_effect=removed.append),
            ):
                self.assertTrue(git_repos.install_git_repos({"~/r": "u"}, state))

            self.assertEqual(removed, [])
            self.assertNotIn(["git", "clone", "u", repo], fake.commands)
            self.assertEqual(state["gitRepos"], ["~/r"])


class LocalWorkTest(unittest.TestCase):
    def test_ignored_files_count_as_local_work(self):
        calls = []

        def run(cmd, env=None, cwd=None):
            calls.append(cmd)
            return 0, ("!! .env" if "--ignored" in cmd else ""), ""

        with mock.patch.object(git_repos, "run_command", run):
            self.assertTrue(git_repos._has_local_work("git", "/r", {}))
        self.assertEqual(calls[0], ["git", "-C", "/r", "status", "--porcelain", "--ignored"])


class GitReposOriginTest(unittest.TestCase):
    OLD = "https://example/old.git"
    NEW = "https://example/new.git"

    def _reconcile(self, fake, update=False):
        with (
            mock.patch.object(git_repos, "system_bin", return_value="git"),
            mock.patch.object(git_repos, "system_dir", return_value="/usr/bin"),
            mock.patch.object(git_repos, "run_command", fake.run),
        ):
            return git_repos.install_git_repos(
                {self.repo: self.NEW}, {"gitRepos": [self.repo]}, update
            )

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = tmp.name
        os.mkdir(os.path.join(self.repo, ".git"))

    def _writes(self, fake):
        return [c[3:] for c in fake.commands if c[3:4] in (["remote"], ["pull"])]

    def test_changed_url_sets_origin(self):
        fake = FakeGit(origins={self.repo: [self.OLD]})

        self.assertTrue(self._reconcile(fake))

        self.assertEqual(self._writes(fake), [["remote", "set-url", "origin", self.NEW]])

    def test_changed_url_sets_origin_before_the_pull(self):
        fake = FakeGit(origins={self.repo: [self.OLD]})

        self.assertTrue(self._reconcile(fake, update=True))

        self.assertEqual(
            self._writes(fake),
            [["remote", "set-url", "origin", self.NEW], ["pull", "--ff-only"]],
        )

    def test_failed_set_url_skips_the_pull(self):
        fake = FakeGit(origins={self.repo: [self.OLD]}, failing={"remote"})

        self.assertFalse(self._reconcile(fake, update=True))

        self.assertEqual(self._writes(fake), [["remote", "set-url", "origin", self.NEW]])

    def test_matching_origin_is_left_alone(self):
        fake = FakeGit(origins={self.repo: [self.NEW]})

        self.assertTrue(self._reconcile(fake))

        self.assertEqual(self._writes(fake), [])

    def test_other_origins_are_left_alone(self):
        # No origin, several URLs, a URL from global config or an included
        # file (set-url would add a second one), or git failing (e.g. the macOS stub without the
        # Command Line Tools).
        for fake in (
            FakeGit(),
            FakeGit(origins={self.repo: [self.OLD, self.NEW]}),
            FakeGit(origins={self.repo: [("global", self.OLD)]}),
            FakeGit(origins={self.repo: [("include", self.OLD)]}),
            FakeGit(origins={self.repo: [self.OLD]}, failing={"config"}),
        ):
            with self.subTest(fake=fake.origins):
                self.assertTrue(self._reconcile(fake))
                self.assertEqual(self._writes(fake), [])

    def test_adopted_checkout_keeps_its_origin(self):
        fake = FakeGit(origins={self.repo: [self.OLD]})
        with (
            mock.patch.object(git_repos, "system_bin", return_value="git"),
            mock.patch.object(git_repos, "system_dir", return_value="/usr/bin"),
            mock.patch.object(git_repos, "run_command", fake.run),
        ):
            state = {}
            self.assertTrue(git_repos.install_git_repos({self.repo: self.NEW}, state))
            changes = diff_mod._diff_git_repos({self.repo: self.NEW}, {})

        self.assertEqual(self._writes(fake), [])
        self.assertEqual(state["gitRepos"], [self.repo])
        self.assertEqual(changes, [f"  + track {self.repo}"])

    def test_changed_url_is_previewed(self):
        fake = FakeGit(origins={self.repo: [self.OLD]})
        with (
            mock.patch.object(git_repos, "system_bin", return_value="git"),
            mock.patch.object(git_repos, "system_dir", return_value="/usr/bin"),
            mock.patch.object(git_repos, "run_command", fake.run),
        ):
            changes = diff_mod._diff_git_repos({self.repo: self.NEW}, {"gitRepos": [self.repo]})

        self.assertEqual(changes, [f"  ~ set origin {self.repo} -> {self.NEW}"])


class GitReposDiffTest(unittest.TestCase):
    def test_dropped_section_is_previewed_at_top_level(self):
        # show_diff must gate gitRepos on config OR state, exactly like
        # _deploy: deleting the whole gitRepos block previously previewed
        # "clean" while deploy --approve trashed every tracked checkout.
        import json

        with tempfile.TemporaryDirectory() as d:
            state_file = os.path.join(d, "state.json")
            repo = os.path.join(d, "repo")
            os.makedirs(repo)
            with open(state_file, "w") as f:
                json.dump({"version": 2, "gitRepos": [repo]}, f)

            clean = diff_mod.show_diff({"stateFile": state_file}, d)

        self.assertFalse(clean)

    def test_removal_is_previewed(self):
        # A removal with no preview line is the one missing diff entry that
        # costs data rather than clarity.
        state = {"gitRepos": ["~/repo"]}

        changes = diff_mod._diff_git_repos({}, state)

        self.assertTrue(any(c.startswith("  - remove ~/repo") for c in changes), changes)

    def test_untracked_repo_is_not_previewed_for_removal(self):
        changes = diff_mod._diff_git_repos({}, {"gitRepos": []})

        self.assertEqual(changes, [])

    def test_configured_repo_is_not_previewed_for_removal(self):
        with tempfile.TemporaryDirectory() as d:
            state = {"gitRepos": [d]}

            changes = diff_mod._diff_git_repos({d: "https://example/r.git"}, state)

            self.assertFalse(any("remove" in c for c in changes), changes)

    def test_empty_directory_is_previewed_as_clone(self):
        with tempfile.TemporaryDirectory() as d:
            changes = diff_mod._diff_git_repos({d: "u"}, {"gitRepos": [d]})

        self.assertEqual(changes, [f"  + clone {d}"])

    def test_other_spelling_is_not_previewed_as_track_and_remove(self):
        with tempfile.TemporaryDirectory() as home:
            home = os.path.realpath(home)
            repo = os.path.join(home, "r")
            os.makedirs(os.path.join(repo, ".git"))
            with (
                mock.patch.dict(os.environ, {"HOME": home}),
                mock.patch.object(git_repos, "origin_url", return_value=None),
            ):
                changes = diff_mod._diff_git_repos({"~/r": "u"}, {"gitRepos": [repo]})

        self.assertEqual(changes, [])

    def test_empty_destination_awaits_the_clone(self):
        with tempfile.TemporaryDirectory() as d:
            inside = os.path.join(d, "secrets.yaml")
            own = secrets_flow.ownership_conflicts(git_repos_raw={d: "u"}, clone_pending=True)

            self.assertIsNone(own.repo_reason(inside))
            self.assertIsNotNone(own.awaiting_clone(inside))

    def test_missing_checkout_is_previewed_as_clone(self):
        changes = diff_mod._diff_git_repos(
            {os.path.join(tempfile.gettempdir(), "no-such-repo"): "https://example/r.git"}, {}
        )

        self.assertTrue(any(c.startswith("  + clone") for c in changes), changes)


if __name__ == "__main__":
    unittest.main()
