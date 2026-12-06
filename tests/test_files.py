import contextlib
import hashlib
import io
import os
import tempfile
import unittest
from unittest import mock

import trash_fake

from tools.user import files

setUpModule = trash_fake.start
tearDownModule = trash_fake.stop


def _replace_row(path, reason):
    return f"  ~ replace {path} ({reason}; old file moved aside to {path}.tools; content not shown)"


def _overwrite_row(path, reason):
    return f"  ~ replace {path} ({reason}; overwritten; content not shown)"


def _assert_fifo_is_an_error(case, mode):
    import signal

    os.makedirs(os.path.dirname(case.target))
    os.mkfifo(case.target)

    def hung(*_):
        raise TimeoutError("blocked on the FIFO")

    old = signal.signal(signal.SIGALRM, hung)
    signal.alarm(5)
    try:
        case.assertIn("not a regular file", case.diff(case.entries(**mode))[0])
        case.assertFalse(case.deploy(case.entries(**mode))[0])
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)
    case.assertNotIn(case.target, case.state.get("files", {}))


def _backups(path):
    d, base = os.path.split(path)
    return sorted(os.path.join(d, n) for n in os.listdir(d) if n == base + ".tools")


def _read(path):
    with open(path) as f:
        return f.read()


def _write(path, content, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(content)
    os.chmod(path, mode)
    return hashlib.sha256(content.encode()).hexdigest()


class FilesCleanupTest(unittest.TestCase):
    def test_unmodified_managed_file_is_removed(self):
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "managed.conf")
            digest = _write(target, "ours\n")
            state = {"files": {target: {"hash": digest}}}

            files.install_files([], d, state)

            self.assertFalse(os.path.exists(target))
            self.assertNotIn(target, state["files"])
            # Deleted outright, not trashed: its content lives in config git.
            self.assertFalse(
                any(n.endswith("managed.conf") for n in os.listdir(trash_fake.trash_dir()))
            )

    def test_locally_modified_file_is_kept(self):
        # The stored hash is the only evidence of who last wrote the file;
        # a mismatch means it holds work this tool never authored.
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "managed.conf")
            digest = _write(target, "ours\n")
            _write(target, "hand edited\n")
            state = {"files": {target: {"hash": digest}}}

            files.install_files([], d, state)

            self.assertTrue(os.path.exists(target))
            with open(target) as f:
                self.assertEqual(f.read(), "hand edited\n")
            self.assertIn(target, state["files"])

    def test_failed_deletion_stays_tracked_for_retry(self):
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "managed.conf")
            digest = _write(target, "ours\n")
            state = {"files": {target: {"hash": digest}}}

            with mock.patch.object(files, "remove_managed", side_effect=OSError("denied")):
                files.install_files([], d, state)

            self.assertIn(target, state["files"])

    def test_managed_file_is_written_and_tracked(self):
        with tempfile.TemporaryDirectory() as d:
            source = os.path.join(d, "src", "app.conf")
            _write(source, "hello\n")
            target = os.path.join(d, "out", "app.conf")

            state = {}
            files.install_files([{"source": "src/app.conf", "target": target}], d, state)

            with open(target) as f:
                self.assertEqual(f.read(), "hello\n")
            self.assertIn(target, state["files"])

    def test_untracked_file_is_never_removed(self):
        with tempfile.TemporaryDirectory() as d:
            stray = os.path.join(d, "not-ours.conf")
            _write(stray, "someone else\n")

            files.install_files([], d, {"files": {}})

            self.assertTrue(os.path.exists(stray))


class FilesDiffRemovalHoldTest(unittest.TestCase):
    def test_malformed_entry_holds_removal_in_diff_like_deploy(self):
        from tools.diff import _diff_files

        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "out", "tracked")
            h = _write(target, "x")
            state = {"files": {target: {"hash": h}}}
            entries = ["not-a-mapping", {"source": "missing", "target": "/nowhere"}]
            rows = _diff_files(entries, d, state)
            self.assertFalse(any(r.startswith("  - remove") for r in rows), rows)
            self.assertTrue(any(r.startswith("  !") for r in rows), rows)
            with mock.patch("tools.user.files.log"):
                self.assertFalse(files.install_files(entries, d, state))
            self.assertTrue(os.path.exists(target))
            self.assertEqual(_diff_files([], d, state), [f"  - remove {target}"])


class FilesRefusalTest(unittest.TestCase):
    def test_refused_target_does_not_block_unrelated_removal(self):
        with tempfile.TemporaryDirectory() as d:
            _write(os.path.join(d, "src"), "new")
            refused = os.path.join(d, "out", "refused")
            h_refused = _write(refused, "mine")
            stale = os.path.join(d, "out", "stale")
            h_stale = _write(stale, "old")
            state = {"files": {refused: {"hash": h_refused}, stale: {"hash": h_stale}}}
            conflicts = {refused: "claimed by files and templates"}
            entries = [{"source": "src", "target": refused}]
            with mock.patch("tools.user.files.log"):
                self.assertFalse(files.install_files(entries, d, state, conflicts))
            self.assertFalse(os.path.exists(stale))
            self.assertNotIn(stale, state["files"])
            self.assertEqual(state["files"][refused], {"hash": h_refused})
            with open(refused) as f:
                self.assertEqual(f.read(), "mine")

            from tools.diff import _diff_files

            state["files"][stale] = {"hash": h_stale}
            _write(stale, "old")
            rows = _diff_files(entries, d, state, conflicts)
            self.assertIn(f"  - remove {stale}", rows)
            self.assertNotIn(f"  - remove {refused}", rows)

    def test_unreadable_source_keeps_tracked_target(self):
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "out", "t")
            h = _write(target, "ours")
            state = {"files": {target: {"hash": h}}}
            src = os.path.join(d, "src")
            _write(src, "x")
            entries = [{"source": "src", "target": target}]
            with (
                mock.patch("tools.user.files.log"),
                mock.patch("builtins.open", side_effect=OSError("boom")),
            ):
                self.assertFalse(files.install_files(entries, d, state))
            self.assertTrue(os.path.exists(target))
            self.assertEqual(state["files"][target], {"hash": h})


class FilesManagedLinkRemovalTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.d = os.path.realpath(self._tmp.name)
        self.repo = os.path.join(self.d, "repo")
        self.repo_file = os.path.join(self.repo, "init.lua")
        h = _write(self.repo_file, "x")
        self.link = os.path.join(self.d, "cfg")
        os.symlink(self.repo, self.link)
        self.tracked = os.path.join(self.link, "init.lua")
        self.state = {
            "files": {self.tracked: {"hash": h}},
            "links": {"installed": {self.link: {"source": self.repo}}},
        }

    def tearDown(self):
        self._tmp.cleanup()

    def test_stale_target_under_managed_link_not_deleted_through_it(self):
        from tools.diff import _diff_files
        from tools.user import secrets_flow

        c = secrets_flow.ownership_conflicts(
            files_entries=[], links_raw=[], state=self.state, config_dir=self.d
        )
        rows = _diff_files([], self.d, self.state, c)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0].startswith(f"  ~ keep {self.tracked} (is under"), rows)
        with mock.patch("tools.user.files.log"):
            self.assertTrue(files.install_files([], self.d, self.state, c))
        self.assertTrue(os.path.exists(self.repo_file))
        self.assertIn(self.tracked, self.state["files"])


class FilesUntrackedContentTest(unittest.TestCase):
    def test_untracked_existing_target_content_never_shown(self):
        from tools.diff import _diff_files

        with tempfile.TemporaryDirectory() as d:
            _write(os.path.join(d, "src"), "fresh = 1\n")
            target = os.path.join(d, "out", "app.ini")
            _write(target, "INTERNAL_TOKEN = handwrittenvalue\n")
            entries = [{"source": "src", "target": target}]
            rows = _diff_files(entries, d, {})
            self.assertEqual(rows, [_overwrite_row(target, "not tracked by tools")])
            out = io.StringIO()
            with contextlib.redirect_stdout(out), mock.patch("tools.user.files.log") as log:
                files.install_files(entries, d, {})
            self.assertNotIn("handwrittenvalue", out.getvalue() + repr(log.call_args_list))


class FilesFailedWriteTrackingTest(unittest.TestCase):
    def test_failed_write_does_not_track_untracked_target(self):
        with tempfile.TemporaryDirectory() as d:
            _write(os.path.join(d, "src"), "new")
            target = os.path.join(d, "out", "hand.conf")
            _write(target, "handwritten")
            state = {}
            entries = [{"source": "src", "target": target}]
            with (
                mock.patch("tools.user.files.log"),
                mock.patch.object(files, "_copy_file", return_value=(False, "h")),
            ):
                self.assertFalse(files.install_files(entries, d, state))
            self.assertNotIn(target, state.get("files", {}))


class FilesRespellTest(unittest.TestCase):
    def test_respelled_target_keeps_file_and_single_entry(self):
        from tools import fsutil
        from tools.diff import _diff_files

        with tempfile.TemporaryDirectory() as d:
            d = os.path.realpath(d)
            _write(os.path.join(d, "src"), "v")
            real = os.path.join(d, "Conf")
            os.makedirs(real)
            os.symlink(real, os.path.join(d, "alias"))
            pairs = [(os.path.join(real, "a"), os.path.join(d, "alias", "a"))]
            if fsutil._case_insensitive(real):
                pairs.append((os.path.join(real, "b"), os.path.join(d, "conf", "B")))
            for first, second in pairs:
                state = {}
                with mock.patch("tools.user.files.log"):
                    files.install_files([{"source": "src", "target": first}], d, state)
                    entries = [{"source": "src", "target": second}]
                    self.assertEqual(_diff_files(entries, d, state), [], (first, second))
                    self.assertTrue(files.install_files(entries, d, state))
                self.assertTrue(os.path.exists(first), (first, second))
                self.assertEqual(list(state["files"]), [second])


class FilesIdentityTest(unittest.TestCase):
    def test_repointed_parent_symlink_is_untracked(self):
        from tools.diff import _diff_files

        with tempfile.TemporaryDirectory() as d:
            d = os.path.realpath(d)
            _write(os.path.join(d, "src"), "fresh = 1\n")
            a, b = os.path.join(d, "a"), os.path.join(d, "b")
            os.makedirs(a)
            os.makedirs(b)
            link = os.path.join(d, "link")
            os.symlink(a, link)
            target = os.path.join(link, "app.ini")
            entries = [{"source": "src", "target": target, "backup": True}]
            state = {}
            with mock.patch("tools.user.files.log"):
                files.install_files(entries, d, state)
            self.assertEqual(state["files"][target]["ino"], os.lstat(target).st_ino)
            os.remove(link)
            os.symlink(b, link)
            _write(os.path.join(b, "app.ini"), "fresh = 1\nhandwrittenvalue = 2\n")
            rows = _diff_files(entries, d, state)
            self.assertEqual(rows, [_replace_row(target, "replaced since tools wrote it")])
            out = io.StringIO()
            with contextlib.redirect_stdout(out), mock.patch("tools.user.files.log") as log:
                files.install_files(entries, d, state)
            self.assertNotIn("handwrittenvalue", out.getvalue() + repr(log.call_args_list))

    def test_atomic_rename_is_replaced_not_untracked(self):
        from tools.diff import _diff_files

        with tempfile.TemporaryDirectory() as d:
            d = os.path.realpath(d)
            _write(os.path.join(d, "src"), "fresh = 1\n")
            target = os.path.join(d, "settings.toml")
            entries = [{"source": "src", "target": target, "backup": True}]
            state = {}
            with mock.patch("tools.user.files.log"):
                files.install_files(entries, d, state)
            # An app rewrites its settings by rename: new inode, same path.
            tmp = target + ".tmp"
            _write(tmp, "fresh = 1\napp = 2\n")
            os.replace(tmp, target)
            rows = _diff_files(entries, d, state)
            self.assertEqual(rows, [_replace_row(target, "replaced since tools wrote it")])

    def test_legacy_hash_record_edited_is_modified(self):
        from tools.diff import _diff_files

        with tempfile.TemporaryDirectory() as d:
            d = os.path.realpath(d)
            _write(os.path.join(d, "src"), "fresh = 1\n")
            target = os.path.join(d, "settings.toml")
            _write(target, "edited = 1\n")
            entries = [{"source": "src", "target": target, "backup": True}]
            # Written before inodes were tracked: only a hash, now stale.
            state = {"files": {target: {"hash": hashlib.sha256(b"old").hexdigest()}}}
            rows = _diff_files(entries, d, state)
            self.assertEqual(rows, [_replace_row(target, "modified since tools wrote it")])

    def test_identity_kept_for_unchanged_file(self):
        with tempfile.TemporaryDirectory() as d:
            _write(os.path.join(d, "src"), "v")
            target = os.path.join(d, "out")
            entries = [{"source": "src", "target": target}]
            state = {}
            with mock.patch("tools.user.files.log"):
                files.install_files(entries, d, state)
                files.install_files(entries, d, state)
            self.assertEqual(state["files"][target]["ino"], os.lstat(target).st_ino)

    def test_changed_device_number_keeps_tracking(self):
        from tools.diff import _diff_files

        with tempfile.TemporaryDirectory() as d:
            _write(os.path.join(d, "src"), "v = 1\n")
            target = os.path.join(d, "out")
            entries = [{"source": "src", "target": target}]
            state = {}
            with mock.patch("tools.user.files.log"):
                files.install_files(entries, d, state)
            dev = state["files"][target]["dev"]
            state["files"][target]["dev"] = dev + 1
            _write(os.path.join(d, "src"), "v = 2\n")
            rows = _diff_files(entries, d, state)
            self.assertEqual(rows[0], f"  ~ update {target}")
            with mock.patch("tools.user.files.log"):
                files.install_files(entries, d, state)
            self.assertEqual(state["files"][target]["dev"], dev)

    def test_modified_kept_file_is_shown_in_diff(self):
        from tools.diff import _diff_files

        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "managed.conf")
            digest = _write(target, "ours\n")
            _write(target, "hand edited\n")
            state = {"files": {target: {"hash": digest}}}
            rows = _diff_files([], d, state)
            self.assertEqual(
                rows, [f"  ~ keep {target} (modified since tools wrote it; not removed)"]
            )


if __name__ == "__main__":
    unittest.main()


def _quiet(fn, *args):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        return fn(*args), out.getvalue()


class OnChangeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.d = os.path.realpath(self._tmp.name)
        self.marker = os.path.join(self.d, "ran")
        self.hook = f"echo x >> {self.marker}"

    def tearDown(self):
        self._tmp.cleanup()

    def runs(self):
        if not os.path.exists(self.marker):
            return 0
        with open(self.marker) as f:
            return len(f.read().splitlines())

    def test_file_hook_runs_only_when_written(self):
        from tools.diff import _diff_files

        _write(os.path.join(self.d, "src", "a.conf"), "one\n")
        target = os.path.join(self.d, "out", "a.conf")
        entries = [{"source": "src/a.conf", "target": target, "onChange": self.hook}]
        state = {}
        self.assertIn(f"  ~ run onChange: {self.hook}", _diff_files(entries, self.d, state))
        self.assertEqual(self.runs(), 0)
        (ok, out) = _quiet(files.install_files, entries, self.d, state)
        self.assertTrue(ok)
        self.assertEqual(self.runs(), 1)
        self.assertIn("files: onChange (", out)
        _quiet(files.install_files, entries, self.d, state)
        self.assertEqual(self.runs(), 1)
        self.assertEqual(_diff_files(entries, self.d, state), [])
        _write(os.path.join(self.d, "src", "a.conf"), "two\n")
        _quiet(files.install_files, entries, self.d, state)
        self.assertEqual(self.runs(), 2)

    def test_failing_hook_fails_deploy_and_is_retried(self):
        from tools.diff import _diff_files

        _write(os.path.join(self.d, "src", "a.conf"), "one\n")
        target = os.path.join(self.d, "a.conf")
        flag = os.path.join(self.d, "flag")
        hook = f"if [ -e {flag} ]; then {self.hook}; else touch {flag}; exit 3; fi"
        entries = [{"source": "src/a.conf", "target": target, "onChange": hook}]
        state = {}
        (ok, out) = _quiet(files.install_files, entries, self.d, state)
        self.assertFalse(ok)
        self.assertIn("onChange failed (exit 3)", out)
        self.assertTrue(os.path.exists(target))
        self.assertIn(target, state["files"])
        self.assertEqual(_diff_files(entries, self.d, state), [f"  ~ run onChange: {hook}"])
        (ok, _out) = _quiet(files.install_files, entries, self.d, state)
        self.assertTrue(ok)
        self.assertEqual(self.runs(), 1)
        self.assertNotIn("onChange", state)
        self.assertEqual(_diff_files(entries, self.d, state), [])

    def test_restart_units_owed_after_write_and_successful_hook(self):
        _write(os.path.join(self.d, "src", "a.conf"), "one\n")
        target = os.path.join(self.d, "a.conf")
        flag = os.path.join(self.d, "flag")
        hook = f"if [ -e {flag} ]; then {self.hook}; else touch {flag}; exit 3; fi"
        unit = "launchd:org.example.caddy"
        entries = [
            {"source": "src/a.conf", "target": target, "onChange": hook, "restartUnits": [unit]}
        ]
        state = {}
        (ok, _out) = _quiet(files.install_files, entries, self.d, state)
        self.assertFalse(ok)
        self.assertNotIn("restartUnits", state)
        (ok, _out) = _quiet(files.install_files, entries, self.d, state)
        self.assertTrue(ok)
        self.assertEqual(state["restartUnits"][unit], {"sources": [f"files/{target}"], "seq": 1})
        (ok, _out) = _quiet(files.install_files, entries, self.d, state)
        self.assertEqual(state["restartUnits"][unit]["seq"], 1)
        _write(os.path.join(self.d, "src", "a.conf"), "two\n")
        _quiet(files.install_files, entries, self.d, state)
        self.assertEqual(state["restartUnits"][unit]["seq"], 2)

    def test_restart_units_owed_when_retried_hook_succeeds_for_unresolved_entry(self):
        _write(os.path.join(self.d, "src", "a.conf"), "one\n")
        target = os.path.join(self.d, "a.conf")
        flag = os.path.join(self.d, "flag")
        hook = f"if [ -e {flag} ]; then {self.hook}; else touch {flag}; exit 3; fi"
        unit = "launchd:org.example.caddy"
        entries = [
            {"source": "src/a.conf", "target": target, "onChange": hook, "restartUnits": [unit]}
        ]
        state = {}
        _quiet(files.install_files, entries, self.d, state)
        os.remove(os.path.join(self.d, "src", "a.conf"))
        _quiet(files.install_files, entries, self.d, state)
        self.assertEqual(self.runs(), 1)
        self.assertEqual(state["restartUnits"][unit]["sources"], [f"files/{target}"])

    def test_diff_lists_restart_units_under_changed_entry(self):
        from tools.diff import _diff_files

        _write(os.path.join(self.d, "src", "a.conf"), "one\n")
        target = os.path.join(self.d, "a.conf")
        unit = "launchd:org.example.caddy"
        entries = [{"source": "src/a.conf", "target": target, "restartUnits": [unit]}]
        state = {}
        self.assertEqual(
            _diff_files(entries, self.d, state), [f"  + create {target}", f"    notify: {unit}"]
        )
        _quiet(files.install_files, entries, self.d, state)
        self.assertEqual(_diff_files(entries, self.d, state), [])

    def test_diff_lists_restart_units_under_retried_hook(self):
        from tools.diff import _diff_files

        _write(os.path.join(self.d, "src", "a.conf"), "one\n")
        target = os.path.join(self.d, "a.conf")
        flag = os.path.join(self.d, "flag")
        hook = f"if [ -e {flag} ]; then {self.hook}; else touch {flag}; exit 3; fi"
        unit = "launchd:org.example.caddy"
        entries = [
            {"source": "src/a.conf", "target": target, "onChange": hook, "restartUnits": [unit]}
        ]
        state = {}
        _quiet(files.install_files, entries, self.d, state)
        self.assertEqual(
            _diff_files(entries, self.d, state),
            [f"  ~ run onChange: {hook}", f"    notify: {unit}"],
        )
        _quiet(files.install_files, entries, self.d, state)
        self.assertEqual(_diff_files(entries, self.d, state), [])

    def test_restart_units_without_hook_and_invalid_value(self):
        _write(os.path.join(self.d, "src", "a.conf"), "one\n")
        target = os.path.join(self.d, "a.conf")
        entries = [{"source": "src/a.conf", "target": target, "restartUnits": ["launchd:a.b"]}]
        state = {}
        (ok, _out) = _quiet(files.install_files, entries, self.d, state)
        self.assertTrue(ok)
        self.assertEqual(state["restartUnits"]["launchd:a.b"]["sources"], [f"files/{target}"])
        bad = [{"source": "src/a.conf", "target": target, "restartUnits": "launchd:a.b"}]
        _resolved, errors = files._resolve_entries(bad, self.d)
        self.assertIn("restartUnits must be a list of strings", errors[0])

    def test_pending_hook_kept_while_entry_fails_to_resolve(self):
        _write(os.path.join(self.d, "src", "a.conf"), "one\n")
        target = os.path.join(self.d, "a.conf")
        state = {}
        entries = [{"source": "src/a.conf", "target": target, "onChange": "exit 3"}]
        _quiet(files.install_files, entries, self.d, state)
        os.remove(os.path.join(self.d, "src", "a.conf"))
        (ok, _out) = _quiet(files.install_files, entries, self.d, state)
        self.assertFalse(ok)
        self.assertIn("exit 3", state["onChange"]["files"])

    def test_pending_hook_dropped_when_no_longer_declared(self):
        _write(os.path.join(self.d, "src", "a.conf"), "one\n")
        target = os.path.join(self.d, "a.conf")
        state = {}
        entries = [{"source": "src/a.conf", "target": target, "onChange": "exit 3"}]
        _quiet(files.install_files, entries, self.d, state)
        (ok, _out) = _quiet(
            files.install_files, [{"source": "src/a.conf", "target": target}], self.d, state
        )
        self.assertTrue(ok)
        self.assertNotIn("onChange", state)

    def test_invalid_on_change_is_config_error(self):
        _write(os.path.join(self.d, "src", "a.conf"), "one\n")
        for bad in ("", 3, ["x"]):
            entries = [{"source": "src/a.conf", "target": "~/x", "onChange": bad}]
            _resolved, errors = files._resolve_entries(entries, self.d)
            self.assertEqual(len(errors), 1, bad)
            self.assertIn("onChange", errors[0])


class OnUpdateTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.d = os.path.realpath(self._tmp.name)
        self.marker = os.path.join(self.d, "ran")
        self.hook = f"echo x >> {self.marker}"
        _write(os.path.join(self.d, "src", "a.conf"), "one\n")
        self.target = os.path.join(self.d, "out", "a.conf")

    def tearDown(self):
        self._tmp.cleanup()

    def runs(self):
        if not os.path.exists(self.marker):
            return 0
        with open(self.marker) as f:
            return len(f.read().splitlines())

    def install(self, entries, state, update):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ok = files.install_files(entries, self.d, state, None, None, update)
        return ok, out.getvalue()

    def test_runs_only_with_update_changed_or_not(self):
        from tools.diff import _diff_files

        entries = [{"source": "src/a.conf", "target": self.target, "onUpdate": self.hook}]
        state = {}
        self.assertEqual([r for r in _diff_files(entries, self.d, state) if "onUpdate" in r], [])
        (ok, _out) = self.install(entries, state, False)
        self.assertTrue(ok)
        self.assertEqual(self.runs(), 0)
        self.assertEqual(_diff_files(entries, self.d, state), [])
        (ok, out) = self.install(entries, state, True)
        self.assertTrue(ok)
        self.assertEqual(self.runs(), 1)
        self.assertIn("files: onUpdate (", out)
        self.install(entries, state, True)
        self.assertEqual(self.runs(), 2)
        self.install(entries, state, False)
        self.assertEqual(self.runs(), 2)

    def test_explicit_entry_overrides_dir_entry(self):
        _write(os.path.join(self.d, "tree", ".cfg", "a"), "a\n")
        home = os.path.join(self.d, "home")
        entries = [
            {"dir": "tree", "onUpdate": "exit 9"},
            {"source": "tree/.cfg/a", "target": "~/.cfg/a", "onUpdate": self.hook},
        ]
        with mock.patch.dict(os.environ, {"HOME": home}):
            (ok, _out) = self.install(entries, {}, True)
        self.assertTrue(ok)
        self.assertEqual(self.runs(), 1)

    def test_failure_fails_deploy_and_is_not_pending(self):
        from tools.diff import _diff_files

        entries = [{"source": "src/a.conf", "target": self.target, "onUpdate": "exit 3"}]
        state = {}
        (ok, out) = self.install(entries, state, True)
        self.assertFalse(ok)
        self.assertIn("onUpdate failed (exit 3)", out)
        self.assertTrue(os.path.exists(self.target))
        self.assertNotIn("onChange", state)
        self.assertEqual(_diff_files(entries, self.d, state), [])
        (ok, _out) = self.install(entries, state, False)
        self.assertTrue(ok)

    def install_with(self, entries, conflicts):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ok = files.install_files(entries, self.d, {}, conflicts, None, True)
        return ok, out.getvalue()

    def test_skipped_when_target_refused(self):
        entries = [{"source": "src/a.conf", "target": self.target, "onUpdate": self.hook}]
        (ok, out) = self.install_with(entries, {self.target: "owned by templates"})
        self.assertFalse(ok)
        self.assertEqual(self.runs(), 0)
        self.assertIn("onUpdate skipped", out)

    def test_skipped_when_any_entry_failed_to_write(self):
        os.makedirs(self.target)
        good = os.path.join(self.d, "out", "b.conf")
        entries = [
            {"source": "src/a.conf", "target": good, "onUpdate": self.hook},
            {"source": "src/a.conf", "target": self.target, "onUpdate": self.hook},
        ]
        (ok, out) = self.install(entries, {}, True)
        self.assertFalse(ok)
        self.assertTrue(os.path.exists(good))
        self.assertEqual(self.runs(), 0)
        self.assertIn("onUpdate skipped", out)

    def test_skipped_when_on_change_failed(self):
        entries = [
            {"source": "src/a.conf", "target": self.target, "onChange": "exit 3"},
            {
                "source": "src/a.conf",
                "target": os.path.join(self.d, "out", "b.conf"),
                "onUpdate": self.hook,
            },
        ]
        (ok, out) = self.install(entries, {}, True)
        self.assertFalse(ok)
        self.assertEqual(self.runs(), 0)
        self.assertIn("onUpdate skipped", out)

    def test_skipped_when_an_entry_fails_to_resolve(self):
        entries = [
            {"source": "src/missing", "target": self.target, "onUpdate": self.hook},
            {
                "source": "src/a.conf",
                "target": os.path.join(self.d, "out", "b.conf"),
                "onUpdate": self.hook,
            },
        ]
        (ok, out) = self.install(entries, {}, True)
        self.assertFalse(ok)
        self.assertEqual(self.runs(), 0)
        self.assertIn("onUpdate skipped", out)

    def test_unrelated_failure_does_not_skip(self):
        os.makedirs(self.target)
        entries = [
            {"source": "src/a.conf", "target": self.target},
            {
                "source": "src/a.conf",
                "target": os.path.join(self.d, "out", "b.conf"),
                "onUpdate": self.hook,
            },
        ]
        (ok, _out) = self.install(entries, {}, True)
        self.assertFalse(ok)
        self.assertEqual(self.runs(), 1)

    def test_invalid_on_update_is_config_error(self):
        for bad in ("", 3, ["x"]):
            entries = [{"source": "src/a.conf", "target": "~/x", "onUpdate": bad}]
            _resolved, errors = files._resolve_entries(entries, self.d)
            self.assertEqual(len(errors), 1, bad)
            self.assertIn("onUpdate", errors[0])


class DirectoryEntryTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.d = os.path.realpath(self._tmp.name)
        self.target = os.path.join(self.d, "a", "Screenshots")

    def tearDown(self):
        self._tmp.cleanup()

    def entries(self, **extra):
        return [{"target": self.target, "directory": True, **extra}]

    def test_create_track_chmod_and_remove_when_empty(self):
        from tools.diff import _diff_files

        state = {}
        entries = self.entries(mode="0700")
        self.assertEqual(
            _diff_files(entries, self.d, state), [f"  + create directory {self.target}"]
        )
        (ok, _out) = _quiet(files.install_files, entries, self.d, state)
        self.assertTrue(ok)
        self.assertTrue(os.path.isdir(self.target))
        self.assertEqual(os.stat(self.target).st_mode & 0o777, 0o700)
        self.assertTrue(state["files"][self.target]["dir"])
        self.assertEqual(_diff_files(entries, self.d, state), [])

        os.chmod(self.target, 0o755)
        self.assertEqual(_diff_files(entries, self.d, state), [f"  ~ chmod {self.target} -> 0o700"])
        _quiet(files.install_files, entries, self.d, state)
        self.assertEqual(os.stat(self.target).st_mode & 0o777, 0o700)

        self.assertEqual(_diff_files([], self.d, state), [f"  - remove {self.target}"])
        (ok, _out) = _quiet(files.install_files, [], self.d, state)
        self.assertTrue(ok)
        self.assertFalse(os.path.exists(self.target))
        self.assertEqual(state["files"], {})

    def test_non_empty_directory_is_kept(self):
        from tools.diff import _diff_files

        state = {}
        _quiet(files.install_files, self.entries(), self.d, state)
        _write(os.path.join(self.target, "shot.png"), "x")
        self.assertEqual(
            _diff_files([], self.d, state), [f"  ~ keep {self.target} (not empty; not removed)"]
        )
        (ok, _out) = _quiet(files.install_files, [], self.d, state)
        self.assertTrue(ok)
        self.assertTrue(os.path.exists(os.path.join(self.target, "shot.png")))
        self.assertIn(self.target, state["files"])

    def test_existing_directory_is_not_adopted(self):
        os.makedirs(self.target)
        state = {}
        (ok, _out) = _quiet(files.install_files, self.entries(mode="0700"), self.d, state)
        self.assertTrue(ok)
        self.assertEqual(os.stat(self.target).st_mode & 0o777, 0o700)
        self.assertEqual(state["files"], {})
        _quiet(files.install_files, [], self.d, state)
        self.assertTrue(os.path.isdir(self.target))

    def test_file_or_symlink_at_target_refused(self):
        from tools.diff import _diff_files

        os.makedirs(os.path.dirname(self.target))
        os.symlink(self.d, self.target)
        state = {}
        rows = _diff_files(self.entries(), self.d, state)
        self.assertEqual(rows, [f"  ! {self.target} exists and is not a directory"])
        (ok, _out) = _quiet(files.install_files, self.entries(), self.d, state)
        self.assertFalse(ok)
        self.assertTrue(os.path.islink(self.target))

    def test_hook_runs_on_create_only(self):
        marker = os.path.join(self.d, "ran")
        entries = self.entries(onChange=f"echo x >> {marker}")
        state = {}
        _quiet(files.install_files, entries, self.d, state)
        _quiet(files.install_files, entries, self.d, state)
        with open(marker) as f:
            self.assertEqual(f.read(), "x\n")

    def test_files_inside_a_directory_entry_are_not_conflicts(self):
        from tools.user import secrets_flow

        _write(os.path.join(self.d, "src", "k"), "k\n")
        entries = self.entries(mode="0700") + [
            {"source": "src/k", "target": os.path.join(self.target, "k")}
        ]
        conflicts = secrets_flow.ownership_conflicts(
            files_entries=entries, state={}, config_dir=self.d
        )
        (ok, _out) = _quiet(files.install_files, entries, self.d, {}, conflicts)
        self.assertTrue(ok)
        self.assertTrue(os.path.isfile(os.path.join(self.target, "k")))

    def test_directory_tracked_and_hooked_when_declared_after_its_files(self):
        from tools.diff import _diff_files

        _write(os.path.join(self.d, "src", "k"), "k\n")
        marker = os.path.join(self.d, "ran")
        entries = [{"source": "src/k", "target": os.path.join(self.target, "k")}] + self.entries(
            onChange=f"echo x >> {marker}"
        )
        state = {}
        rows = _diff_files(entries, self.d, state)
        self.assertEqual(rows[0], f"  + create directory {self.target}")
        (ok, _out) = _quiet(files.install_files, entries, self.d, state)
        self.assertTrue(ok)
        self.assertTrue(state["files"][self.target]["dir"])
        self.assertTrue(os.path.exists(marker))

    def test_directory_removed_with_its_files_in_one_deploy(self):
        from tools.diff import _diff_files

        _write(os.path.join(self.d, "src", "k"), "k\n")
        inner = os.path.join(self.target, "inner")
        entries = [
            {"source": "src/k", "target": os.path.join(inner, "k")},
            {"target": inner, "directory": True},
        ] + self.entries()
        state = {}
        _quiet(files.install_files, entries, self.d, state)
        self.assertEqual(len(state["files"]), 3)
        rows = _diff_files([], self.d, state)
        self.assertEqual(
            rows,
            [
                f"  - remove {os.path.join(inner, 'k')}",
                f"  - remove {inner}",
                f"  - remove {self.target}",
            ],
        )
        (ok, _out) = _quiet(files.install_files, [], self.d, state)
        self.assertTrue(ok)
        self.assertFalse(os.path.exists(self.target))
        self.assertEqual(state["files"], {})

    def test_record_survives_device_renumbering(self):
        state = {}
        _quiet(files.install_files, self.entries(), self.d, state)
        state["files"][self.target]["dev"] += 1
        (ok, _out) = _quiet(files.install_files, self.entries(), self.d, state)
        self.assertTrue(ok)
        self.assertIn(self.target, state["files"])
        state["files"][self.target]["dev"] += 1
        _quiet(files.install_files, [], self.d, state)
        self.assertFalse(os.path.exists(self.target))

    def test_mode_inside_secrets_dir_refused(self):
        from tools.fsutil import SECRETS_DIR_MODE
        from tools.user import secrets_flow

        secrets_dir = os.path.join(self.d, "secrets")
        sops_raw = {"secretsDir": secrets_dir}
        target = os.path.join(secrets_dir, "sub")
        for mode, refused in (("0700", True), (oct(SECRETS_DIR_MODE)[2:], False), (None, False)):
            entry = {"target": target, "directory": True}
            if mode:
                entry["mode"] = mode
            conflicts = secrets_flow.ownership_conflicts(
                files_entries=[entry], sops_raw=sops_raw, state={}, config_dir=self.d
            )
            self.assertEqual(files._conflict(target, conflicts) is not None, refused, mode)

    def test_state_only_directory_never_blocks_other_sections(self):
        from tools.diff import _diff_files
        from tools.user import secrets_flow

        _write(os.path.join(self.d, "src", "k"), "k\n")
        state = {}
        _quiet(files.install_files, self.entries(), self.d, state)
        inner = os.path.join(self.target, "k")
        files_only = secrets_flow.ownership_conflicts(
            files_entries=[{"source": "src/k", "target": inner}], state=state, config_dir=self.d
        )
        self.assertIsNone(files._conflict(inner, files_only))

        tmpl = {"t": {"path": inner, "content": "x"}}
        sops_file = os.path.join(self.d, "secrets.yaml")
        _write(sops_file, "ENC")
        sops_raw = {
            "binary": "/fake/sops",
            "secretsDir": os.path.join(self.d, "secrets"),
            "defaultSopsFile": sops_file,
            "secrets": {"s": {"path": inner + "2", "key": "s"}},
        }
        self.assertEqual(
            [x.path for x in secrets_flow.sops.parse_sops(sops_raw).secrets], [inner + "2"]
        )
        for others in ({"templates_raw": tmpl}, {"sops_raw": sops_raw}):
            st = {"files": dict(state["files"])}
            for _deploy in range(2):
                c = secrets_flow.ownership_conflicts(state=st, config_dir=self.d, **others)
                self.assertIsNone(files._conflict(inner, c), others)
                self.assertIsNone(files._conflict(inner + "2", c), others)
                self.assertIsNone(files._conflict(self.target, c), others)
                if _deploy == 0:
                    self.assertEqual(
                        _diff_files([], self.d, st, c),
                        [f"  ~ release {self.target} (another section manages a path inside)"],
                    )
                    _write(inner, "x")
                (ok, _out) = _quiet(files.install_files, [], self.d, st, c)
                self.assertTrue(ok)
                self.assertNotIn(self.target, st["files"])
            self.assertTrue(os.path.isdir(self.target))
            os.remove(inner)

    def test_trailing_slash_symlink_never_followed(self):
        from tools.diff import _diff_files

        real = os.path.join(self.d, "real")
        os.makedirs(real)
        os.chmod(real, 0o755)
        link = os.path.join(self.d, "link")
        os.symlink(real, link)
        entries = [{"target": link + "/", "directory": True, "mode": "0700"}]
        state = {}
        self.assertEqual(
            _diff_files(entries, self.d, state), [f"  ! {link} exists and is not a directory"]
        )
        (ok, _out) = _quiet(files.install_files, entries, self.d, state)
        self.assertFalse(ok)
        self.assertEqual(os.stat(real).st_mode & 0o777, 0o755)

        state = {"files": {link + "/": {"dir": True, "ino": os.stat(real).st_ino}}}
        (ok, _out) = _quiet(files.install_files, [], self.d, state)
        self.assertTrue(os.path.isdir(real))
        self.assertTrue(os.path.islink(link))

    def test_directory_inside_secrets_dir_is_private(self):
        from tools.fsutil import SECRETS_DIR_MODE

        secrets_dir = os.path.join(self.d, "secrets")
        target = os.path.join(secrets_dir, "sub")
        state = {}
        (ok, _out) = _quiet(
            files.install_files,
            [{"target": target, "directory": True}],
            self.d,
            state,
            None,
            secrets_dir,
        )
        self.assertTrue(ok)
        for d in (secrets_dir, target):
            self.assertEqual(os.stat(d).st_mode & 0o777, SECRETS_DIR_MODE)
        self.assertEqual(state["sops"]["createdDirs"], [secrets_dir, target])
        self.assertTrue(state["files"][target]["dir"])

    def test_malformed_directory_entries(self):
        for entry in (
            {"directory": True},
            {"directory": True, "target": "~/x", "source": "y"},
            {"directory": "yes", "target": "~/x"},
        ):
            _resolved, errors = files._resolve_entries([entry], self.d)
            self.assertEqual(len(errors), 1, entry)


class _FileModeCase(unittest.TestCase):
    MODE: dict = {}

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.d = os.path.realpath(self._tmp.name)
        _write(os.path.join(self.d, "src"), "fresh = 1\n")
        self.target = os.path.join(self.d, "out", "app.ini")
        self.state = {}

    def tearDown(self):
        self._tmp.cleanup()

    def entries(self, **extra):
        return [{"source": "src", "target": self.target, **{**self.MODE, **extra}}]

    def deploy(self, entries):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch("tools.user.files.log") as log:
            ok = files.install_files(entries, self.d, self.state)
        self.printed = out.getvalue()
        return ok, repr(log.call_args_list)

    def diff(self, entries):
        from tools.diff import _diff_files

        return _diff_files(entries, self.d, self.state)


class MoveAsideTest(_FileModeCase):
    MODE = {"backup": True}

    def test_untracked_differing_target_moved_aside(self):
        _write(self.target, "mine\n", 0o600)
        self.assertEqual(
            self.diff(self.entries()), [_replace_row(self.target, "not tracked by tools")]
        )
        ok, log = self.deploy(self.entries())
        self.assertTrue(ok)
        [backup] = _backups(self.target)
        self.assertEqual(backup, self.target + ".tools")
        self.assertIn(backup, log)
        self.assertEqual(_read(backup), "mine\n")
        self.assertEqual(os.stat(backup).st_mode & 0o777, 0o600)
        self.assertEqual(_read(self.target), "fresh = 1\n")
        self.assertEqual(self.diff(self.entries()), [])

    def test_untracked_identical_target_adopted_without_backup(self):
        _write(self.target, "fresh = 1\n")
        self.assertTrue(self.deploy(self.entries())[0])
        self.assertEqual(_backups(self.target), [])
        self.assertIn(self.target, self.state["files"])

    def test_tracked_unchanged_target_replaced_without_backup(self):
        self.assertTrue(self.deploy(self.entries())[0])
        _write(os.path.join(self.d, "src"), "fresh = 2\n")
        self.assertEqual(self.diff(self.entries())[0], f"  ~ update {self.target}")
        self.assertTrue(self.deploy(self.entries())[0])
        self.assertEqual(_read(self.target), "fresh = 2\n")
        self.assertEqual(_backups(self.target), [])

    def test_tracked_hand_edited_target_moved_aside(self):
        self.assertTrue(self.deploy(self.entries())[0])
        with open(self.target, "w") as f:
            f.write("edited\n")
        self.assertEqual(
            self.diff(self.entries()),
            [_replace_row(self.target, "modified since tools wrote it")],
        )
        self.assertTrue(self.deploy(self.entries())[0])
        [backup] = _backups(self.target)
        self.assertEqual(_read(backup), "edited\n")
        self.assertEqual(_read(self.target), "fresh = 1\n")

    def test_symlink_target_renamed_not_followed(self):
        pointee = os.path.join(self.d, "pointee")
        _write(pointee, "theirs\n")
        os.makedirs(os.path.dirname(self.target))
        os.symlink(pointee, self.target)
        self.assertEqual(self.diff(self.entries()), [_replace_row(self.target, "a symlink")])
        self.assertTrue(self.deploy(self.entries())[0])
        self.assertFalse(os.path.islink(self.target))
        [backup] = _backups(self.target)
        self.assertEqual(os.readlink(backup), pointee)
        self.assertEqual(_read(pointee), "theirs\n")

    def test_second_drift_refused_until_backup_removed(self):
        _write(self.target, "one\n")
        self.assertTrue(self.deploy(self.entries())[0])
        [backup] = _backups(self.target)
        _write(self.target, "two\n")
        _write(os.path.join(self.d, "other-src"), "x\n")
        other = os.path.join(self.d, "out", "other.ini")
        entries = self.entries() + [{"source": "other-src", "target": other}]
        rows = self.diff(entries)
        self.assertEqual(rows[0][:4], "  ! ")
        self.assertIn(f"changed again; an earlier backup {backup} exists", rows[0])
        ok, log = self.deploy(entries)
        self.assertFalse(ok)
        self.assertIn("changed again", log)
        self.assertEqual(_read(self.target), "two\n")
        self.assertEqual(_backups(self.target), [backup])
        self.assertEqual(_read(other), "x\n")
        os.remove(backup)
        self.assertTrue(self.deploy(entries)[0])
        [again] = _backups(self.target)
        self.assertEqual(_read(again), "two\n")
        self.assertEqual(_read(self.target), "fresh = 1\n")

    def test_removed_entry_restores_backup(self):
        _write(self.target, "mine\n", 0o600)
        self.assertTrue(self.deploy(self.entries())[0])
        [backup] = _backups(self.target)
        self.assertEqual(
            self.diff([]),
            [f"  - remove {self.target}", f"  ~ restore {backup} -> {self.target}"],
        )
        ok, log = self.deploy([])
        self.assertTrue(ok)
        self.assertIn("Restored", log)
        self.assertEqual(_read(self.target), "mine\n")
        self.assertEqual(os.stat(self.target).st_mode & 0o777, 0o600)
        self.assertEqual(_backups(self.target), [])
        self.assertNotIn(self.target, self.state["files"])

    def test_removed_entry_restores_symlink_backup(self):
        pointee = os.path.join(self.d, "pointee")
        _write(pointee, "theirs\n")
        os.makedirs(os.path.dirname(self.target))
        os.symlink(pointee, self.target)
        self.assertTrue(self.deploy(self.entries())[0])
        self.assertTrue(self.deploy([])[0])
        self.assertEqual(os.readlink(self.target), pointee)
        self.assertEqual(_backups(self.target), [])

    def test_kept_modified_target_keeps_backup(self):
        _write(self.target, "mine\n")
        self.assertTrue(self.deploy(self.entries())[0])
        [backup] = _backups(self.target)
        _write(self.target, "edited\n")
        self.assertTrue(self.deploy([])[0])
        self.assertEqual(_read(self.target), "edited\n")
        self.assertEqual(_read(backup), "mine\n")

    def test_restore_failure_is_reported(self):
        _write(self.target, "mine\n")
        self.assertTrue(self.deploy(self.entries())[0])
        with mock.patch.object(files, "restore_aside", side_effect=OSError("denied")):
            ok, log = self.deploy([])
        self.assertFalse(ok)
        self.assertIn("failed to restore", log)
        self.assertIn(self.target, self.state["files"])
        backup = self.target + ".tools"
        self.assertEqual(self.diff([]), [f"  ~ restore {backup} -> {self.target}"])
        self.assertTrue(self.deploy([])[0])
        self.assertEqual(_read(self.target), "mine\n")
        self.assertNotIn(self.target, self.state["files"])
        self.assertEqual(self.diff([]), [])

    def test_declared_backup_path_is_not_restored(self):
        _write(os.path.join(self.d, "src2"), "second\n")
        both = self.entries() + [
            {"source": "src2", "target": self.target + ".tools", "backup": True}
        ]
        self.assertTrue(self.deploy(both)[0])
        rest = both[1:]
        self.assertEqual(self.diff(rest), [f"  - remove {self.target}"])
        self.assertTrue(self.deploy(rest)[0])
        self.assertFalse(os.path.lexists(self.target))
        self.assertEqual(_read(self.target + ".tools"), "second\n")
        self.assertNotIn(self.target, self.state["files"])

    def test_restore_skipped_without_hard_links(self):
        import errno

        _write(self.target, "mine\n")
        self.assertTrue(self.deploy(self.entries())[0])
        with mock.patch("tools.fsutil.os.link", side_effect=OSError(errno.EXDEV, "cross")):
            ok, log = self.deploy([])
        self.assertTrue(ok)
        self.assertIn("not restoring", log)
        self.assertFalse(os.path.lexists(self.target))
        self.assertEqual(_read(self.target + ".tools"), "mine\n")
        self.assertTrue(self.state["files"][self.target]["restore"])

    def test_backup_claimed_by_another_section_is_not_restored(self):
        from tools.user import secrets_flow

        _write(self.target, "mine\n")
        self.assertTrue(self.deploy(self.entries())[0])
        backup = self.target + ".tools"
        self.state["templates"] = {"installed": {backup: {"name": "t"}}}
        conflicts = secrets_flow.ownership_conflicts(state=self.state, config_dir=self.d)
        from tools.diff import _diff_files

        self.assertEqual(
            _diff_files([], self.d, self.state, conflicts), [f"  - remove {self.target}"]
        )
        with mock.patch("tools.user.files.log"):
            self.assertTrue(files.install_files([], self.d, self.state, conflicts))
        self.assertFalse(os.path.lexists(self.target))
        self.assertEqual(_read(backup), "mine\n")

    def test_root_retry_checks_target_before_restoring(self):
        _write(self.target + ".tools", "planted\n")
        self.state = {"files": {self.target: {"hash": "x", "restore": True}}}
        unsafe = "a directory the user can change"
        with mock.patch("tools.user.files.root_target_error", return_value=unsafe):
            with mock.patch("tools.user.files.log"):
                ok = files.install_files([], self.d, self.state, system=True)
            from tools.diff import _diff_files

            with mock.patch("tools.user.files.note_system"):
                rows = _diff_files([], self.d, self.state, system=True)
        self.assertFalse(ok)
        self.assertFalse(os.path.lexists(self.target))
        self.assertIn(self.target, self.state["files"])
        self.assertEqual(rows, [f"  ! not restoring {self.target}: {unsafe}"])

    def test_unrelated_backup_names_ignored(self):
        _write(self.target + ".tools-20260101-000000", "x\n")
        _write(self.target + "x.tools", "x\n")
        _write(self.target, "mine\n")
        self.assertTrue(self.deploy(self.entries())[0])
        self.assertEqual(_read(self.target), "fresh = 1\n")

    def test_force_key_is_an_error(self):
        ok, log = self.deploy(self.entries(force=True))
        self.assertFalse(ok)
        self.assertIn("tools now always moves the old file aside", log)
        self.assertFalse(os.path.exists(self.target))

    def test_unknown_key_is_an_error(self):
        ok, log = self.deploy(self.entries(skp=True))
        self.assertFalse(ok)
        self.assertIn("unknown keys ['skp']", log)
        self.assertFalse(os.path.exists(self.target))

    def _appearing(self, content):
        real = files.atomic_write

        def write(path, *args, **kwargs):
            if kwargs.get("exclusive") and not os.path.lexists(path):
                _write(path, content)
            return real(path, *args, **kwargs)

        return mock.patch.object(files, "atomic_write", side_effect=write)

    def test_target_appearing_after_plan_is_moved_aside(self):
        with self._appearing("raced\n"):
            self.assertTrue(self.deploy(self.entries())[0])
        self.assertEqual(_read(self.target), "fresh = 1\n")
        [backup] = _backups(self.target)
        self.assertEqual(_read(backup), "raced\n")


class SkipTest(MoveAsideTest):
    def test_skipped_entry_is_not_written_and_keeps_its_record(self):
        self.assertTrue(self.deploy(self.entries())[0])
        record = dict(self.state["files"][self.target])
        _write(self.target, "app rewrote this\n")
        _write(os.path.join(self.d, "src"), "fresh = 2\n")
        skipped = self.entries(skip=True, onChange="false", onUpdate="false")

        self.assertEqual(self.diff(skipped), [f"  = skip {self.target} (skip: true; not written)"])
        with mock.patch("tools.user.files.log") as log:
            ok = files.install_files(skipped, self.d, self.state, update=True)
        self.assertTrue(ok)
        self.assertIn("skipped", repr(log.call_args_list))
        self.assertEqual(_read(self.target), "app rewrote this\n")
        self.assertEqual(_backups(self.target), [])
        self.assertEqual(self.state["files"][self.target], record)

        # Flipped off: the edited target is moved aside once, as before.
        self.assertEqual(
            self.diff(self.entries()), [_replace_row(self.target, "modified since tools wrote it")]
        )

    def test_skipped_untracked_target_is_not_tracked(self):
        _write(self.target, "mine\n")
        self.assertTrue(self.deploy(self.entries(skip=True))[0])
        self.assertEqual(_read(self.target), "mine\n")
        self.assertNotIn(self.target, self.state.get("files", {}))

    def test_skip_on_dir_entry_is_a_config_error(self):
        _write(os.path.join(self.d, "tree", "a.conf"), "a\n")
        entries = [{"dir": "tree", "skip": True}]
        ok, _ = self.deploy(entries)
        self.assertFalse(ok)
        self.assertIn("not dir: trees", self.diff(entries)[0])

    def test_non_bool_skip_is_a_config_error(self):
        ok, _ = self.deploy(self.entries(skip="yes"))
        self.assertFalse(ok)
        self.assertFalse(os.path.exists(self.target))
        self.assertIn("`skip` must be a bool", self.diff(self.entries(skip="yes"))[0])

    def test_pending_hook_of_skipped_entry_neither_runs_nor_is_dropped(self):
        marker = os.path.join(self.d, "ran")
        hook = f"touch {marker}"
        self.state = {"onChange": {"files": {hook: [self.target]}}}
        skipped = self.entries(skip=True, onChange=hook)
        self.assertEqual(self.diff(skipped), [f"  = skip {self.target} (skip: true; not written)"])
        self.assertTrue(self.deploy(skipped)[0])
        self.assertFalse(os.path.exists(marker))
        self.assertEqual(self.state["onChange"], {"files": {hook: [self.target]}})

        self.assertTrue(self.deploy(self.entries(onChange=hook))[0])
        self.assertTrue(os.path.exists(marker))
        self.assertNotIn("onChange", self.state)

    def test_only_skipped_rows_do_not_count_as_changes(self):
        from tools.diff import _print_sections

        with mock.patch("tools.diff.log"):
            self.assertTrue(_print_sections([("files", ["  = skip /x (skip: true; not written)"])]))
            self.assertFalse(
                _print_sections([("files", ["  = skip /x (skip: true)", "  + create /y"])])
            )


class OverwriteTest(_FileModeCase):
    """The default mode: overwrite on every deploy, never move aside."""

    def test_modified_target_overwritten_with_diff(self):
        self.assertTrue(self.deploy(self.entries())[0])
        _write(self.target, "apprewrote = 1\n")
        rows = self.diff(self.entries())
        self.assertEqual(
            rows[0], f"  ~ replace {self.target} (modified since tools wrote it; overwritten)"
        )
        self.assertIn("apprewrote", "".join(rows[1:]))
        ok, log = self.deploy(self.entries())
        self.assertTrue(ok)
        self.assertIn("Overwritten (modified since tools wrote it)", log)
        self.assertIn("apprewrote", self.printed)
        self.assertEqual(_read(self.target), "fresh = 1\n")
        self.assertEqual(_backups(self.target), [])
        self.assertEqual(self.diff(self.entries()), [])

    def test_other_file_at_target_overwritten_content_not_shown(self):
        self.assertTrue(self.deploy(self.entries())[0])
        tmp = self.target + ".tmp"
        _write(tmp, "apprenamed = 1\n")
        os.replace(tmp, self.target)
        self.assertEqual(
            self.diff(self.entries()),
            [_overwrite_row(self.target, "replaced since tools wrote it")],
        )
        ok, log = self.deploy(self.entries())
        self.assertTrue(ok)
        self.assertNotIn("apprenamed", self.printed + log)
        self.assertEqual(_read(self.target), "fresh = 1\n")

    def test_directory_record_never_shows_content(self):
        _write(self.target, "handwritten = 1\n")
        fp = files.plan_file(self.target, b"fresh = 1\n", 0o644, {"hash": "x"})
        self.assertTrue(files._shows_diff(fp, {"hash": "x"}, False, self.target))
        dir_record = {"dir": True, "ino": os.lstat(self.target).st_ino}
        self.assertFalse(files._shows_diff(fp, dir_record, False, self.target))

    def test_fifo_at_target_is_an_error_without_blocking(self):
        _assert_fifo_is_an_error(self, {})

    def test_fifo_at_removed_legacy_target_kept_without_blocking(self):
        import signal

        os.makedirs(os.path.dirname(self.target))
        os.mkfifo(self.target)
        self.state = {"files": {self.target: {"hash": "x"}}}

        def hung(*_):
            raise TimeoutError("blocked on the FIFO")

        old = signal.signal(signal.SIGALRM, hung)
        signal.alarm(5)
        try:
            self.assertIn("keep", self.diff([])[0])
            ok, log = self.deploy([])
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old)
        self.assertTrue(ok)
        self.assertIn("Keeping", log)
        self.assertTrue(os.path.exists(self.target))
        self.assertIn(self.target, self.state["files"])

    def test_untracked_target_overwritten_content_not_shown(self):
        _write(self.target, "handwritten = 1\n")
        self.assertEqual(
            self.diff(self.entries()), [_overwrite_row(self.target, "not tracked by tools")]
        )
        ok, log = self.deploy(self.entries())
        self.assertTrue(ok)
        self.assertNotIn("handwritten", self.printed + log)
        self.assertEqual(_read(self.target), "fresh = 1\n")
        self.assertEqual(_backups(self.target), [])
        self.assertIn(self.target, self.state["files"])

    def test_secrets_entry_hides_overwritten_content(self):
        self.assertTrue(self.deploy(self.entries(secrets=True))[0])
        _write(self.target, "apprewrote = 1\n")
        self.assertEqual(
            self.diff(self.entries(secrets=True)),
            [
                f"  ~ replace {self.target} (modified since tools wrote it; overwritten) "
                "(secret, diff suppressed)"
            ],
        )
        self.assertTrue(self.deploy(self.entries(secrets=True))[0])
        self.assertNotIn("apprewrote", self.printed)

    def test_secret_record_hides_overwritten_content(self):
        self.assertTrue(self.deploy(self.entries())[0])
        _write(self.target, "apprewrote = 1\n")
        self.state["files"][self.target] = files.record_for(self.target, "x", secret=True)
        rows = self.diff(self.entries())
        self.assertIn("(secret, diff suppressed)", rows[0])
        self.assertTrue(self.deploy(self.entries())[0])
        self.assertNotIn("apprewrote", self.printed)

    def test_symlink_replaced_not_followed(self):
        pointee = os.path.join(self.d, "pointee")
        _write(pointee, "theirs\n")
        os.makedirs(os.path.dirname(self.target))
        os.symlink(pointee, self.target)
        self.assertEqual(self.diff(self.entries()), [_overwrite_row(self.target, "a symlink")])
        self.assertTrue(self.deploy(self.entries())[0])
        self.assertFalse(os.path.islink(self.target))
        self.assertEqual(_read(pointee), "theirs\n")
        self.assertEqual(_backups(self.target), [])

    def test_earlier_backup_does_not_block(self):
        _write(self.target + ".tools", "old backup\n")
        _write(self.target, "mine\n")
        self.assertEqual(self.diff(self.entries())[0][:4], "  ~ ")
        self.assertTrue(self.deploy(self.entries())[0])
        self.assertEqual(_read(self.target), "fresh = 1\n")
        self.assertEqual(_read(self.target + ".tools"), "old backup\n")

    def test_backup_false_is_the_default(self):
        _write(self.target, "mine\n")
        self.assertEqual(self.diff(self.entries(backup=False)), self.diff(self.entries()))
        self.assertTrue(self.deploy(self.entries(backup=False))[0])
        self.assertEqual(_backups(self.target), [])

    def test_removed_entry_deleted(self):
        self.assertTrue(self.deploy(self.entries())[0])
        self.assertEqual(self.diff([]), [f"  - remove {self.target}"])
        self.assertTrue(self.deploy([])[0])
        self.assertFalse(os.path.lexists(self.target))
        self.assertNotIn(self.target, self.state["files"])

    def test_dir_tree_defaults_to_overwrite(self):
        _write(os.path.join(self.d, "tree", "a.conf"), "a\n")
        with mock.patch.dict(os.environ, {"HOME": os.path.join(self.d, "home")}):
            target = os.path.join(self.d, "home", "a.conf")
            _write(target, "mine\n")
            self.assertTrue(self.deploy([{"dir": "tree"}])[0])
            self.assertEqual(_read(target), "a\n")
            self.assertEqual(_backups(target), [])

    def test_dir_tree_propagates_backup_and_once(self):
        _write(os.path.join(self.d, "tree", "a.conf"), "a\n")
        with mock.patch.dict(os.environ, {"HOME": os.path.join(self.d, "home")}):
            target = os.path.join(self.d, "home", "a.conf")
            _write(target, "mine\n")
            self.assertTrue(self.deploy([{"dir": "tree", "once": True}])[0])
            self.assertEqual(_read(target), "mine\n")
            self.assertTrue(self.deploy([{"dir": "tree", "backup": True}])[0])
            self.assertEqual(_read(target), "a\n")
            self.assertEqual(_read(target + ".tools"), "mine\n")

    def test_target_appearing_after_plan_is_overwritten(self):
        real = files.atomic_write

        def write(path, *args, **kwargs):
            if kwargs.get("exclusive") and not os.path.lexists(path):
                _write(path, "raced\n")
            return real(path, *args, **kwargs)

        with mock.patch.object(files, "atomic_write", side_effect=write):
            self.assertTrue(self.deploy(self.entries())[0])
        self.assertEqual(_read(self.target), "fresh = 1\n")
        self.assertEqual(_backups(self.target), [])


class ModeKeysTest(_FileModeCase):
    def test_non_bool_backup_is_a_config_error(self):
        ok, _ = self.deploy(self.entries(backup="no"))
        self.assertFalse(ok)
        self.assertIn("`backup` must be a bool", self.diff(self.entries(backup="no"))[0])

    def test_non_bool_once_is_a_config_error(self):
        ok, _ = self.deploy(self.entries(once="yes"))
        self.assertFalse(ok)
        self.assertFalse(os.path.exists(self.target))
        self.assertIn("`once` must be a bool", self.diff(self.entries(once="yes"))[0])

    def test_backup_and_once_exclude_each_other(self):
        ok, _ = self.deploy(self.entries(backup=True, once=True))
        self.assertFalse(ok)
        self.assertFalse(os.path.exists(self.target))
        self.assertIn("exclude each other", self.diff(self.entries(backup=True, once=True))[0])

    def test_backup_or_once_on_directory_entry_is_a_config_error(self):
        for key in ("backup", "once"):
            entries = [{"target": os.path.join(self.d, "made"), "directory": True, key: False}]
            ok, _ = self.deploy(entries)
            self.assertFalse(ok, key)
            self.assertFalse(os.path.exists(os.path.join(self.d, "made")))


class OnceTest(_FileModeCase):
    MODE = {"once": True}

    def test_missing_target_created_and_tracked(self):
        self.assertEqual(self.diff(self.entries()), [f"  + create {self.target}"])
        self.assertTrue(self.deploy(self.entries())[0])
        self.assertEqual(_read(self.target), "fresh = 1\n")
        self.assertIn(self.target, self.state["files"])

    def test_app_changes_left_alone_and_record_kept(self):
        self.assertTrue(self.deploy(self.entries())[0])
        record = dict(self.state["files"][self.target])
        _write(self.target, "app state\n", 0o600)
        _write(os.path.join(self.d, "src"), "fresh = 2\n")
        self.assertEqual(self.diff(self.entries()), [])
        self.assertTrue(self.deploy(self.entries(mode="0644"))[0])
        self.assertEqual(_read(self.target), "app state\n")
        self.assertEqual(os.stat(self.target).st_mode & 0o777, 0o600)
        self.assertEqual(self.state["files"][self.target], record)

    def test_untracked_target_left_alone_and_not_tracked(self):
        _write(self.target, "mine\n")
        self.assertEqual(self.diff(self.entries()), [])
        self.assertTrue(self.deploy(self.entries())[0])
        self.assertEqual(_read(self.target), "mine\n")
        self.assertNotIn(self.target, self.state.get("files", {}))
        self.assertTrue(self.deploy([])[0])
        self.assertEqual(_read(self.target), "mine\n")

    def test_untracked_identical_target_adopted(self):
        _write(self.target, "fresh = 1\n")
        self.assertTrue(self.deploy(self.entries())[0])
        self.assertIn(self.target, self.state["files"])

    def test_untracked_symlink_left_alone_and_not_tracked(self):
        pointee = os.path.join(self.d, "pointee")
        _write(pointee, "fresh = 1\n")
        os.makedirs(os.path.dirname(self.target))
        os.symlink(pointee, self.target)
        self.assertTrue(self.deploy(self.entries())[0])
        self.assertTrue(os.path.islink(self.target))
        self.assertNotIn(self.target, self.state.get("files", {}))

    def test_deleted_target_written_again(self):
        self.assertTrue(self.deploy(self.entries())[0])
        os.remove(self.target)
        self.assertEqual(self.diff(self.entries()), [f"  + create {self.target}"])
        self.assertTrue(self.deploy(self.entries())[0])
        self.assertEqual(_read(self.target), "fresh = 1\n")

    def test_fifo_at_target_is_an_error_without_blocking(self):
        _assert_fifo_is_an_error(self, {"once": True})

    def test_directory_at_target_is_an_error(self):
        os.makedirs(self.target)
        self.assertEqual(self.diff(self.entries())[0][:4], "  ! ")
        self.assertFalse(self.deploy(self.entries())[0])

    def test_removed_unchanged_target_deleted(self):
        self.assertTrue(self.deploy(self.entries())[0])
        self.assertEqual(self.diff([]), [f"  - remove {self.target}"])
        self.assertTrue(self.deploy([])[0])
        self.assertFalse(os.path.lexists(self.target))
        self.assertNotIn(self.target, self.state["files"])

    def test_removed_target_the_app_changed_kept(self):
        self.assertTrue(self.deploy(self.entries())[0])
        _write(self.target, "app state\n")
        self.assertTrue(self.deploy([])[0])
        self.assertEqual(_read(self.target), "app state\n")

    def test_check_runs_only_on_create(self):
        marker = os.path.join(self.d, "checked")
        entries = self.entries(check=f"touch {marker} && test -f %s")
        self.assertTrue(self.deploy(entries)[0])
        self.assertTrue(os.path.exists(marker))
        os.remove(marker)
        _write(self.target, "app state\n")
        self.assertTrue(self.deploy(entries)[0])
        self.assertFalse(os.path.exists(marker))

    def test_on_change_runs_only_on_create(self):
        marker = os.path.join(self.d, "changed")
        entries = self.entries(onChange=f"touch {marker}")
        self.assertTrue(self.deploy(entries)[0])
        self.assertTrue(os.path.exists(marker))
        os.remove(marker)
        _write(os.path.join(self.d, "src"), "fresh = 2\n")
        self.assertTrue(self.deploy(entries)[0])
        self.assertFalse(os.path.exists(marker))


class ModeTransitionTest(_FileModeCase):
    """Switching an entry's mode reuses its state record as is: records carry no mode."""

    def test_overwrite_to_once_keeps_app_changes_and_record(self):
        self.assertTrue(self.deploy(self.entries())[0])
        record = dict(self.state["files"][self.target])
        _write(self.target, "app state\n")
        self.assertTrue(self.deploy(self.entries(once=True))[0])
        self.assertEqual(_read(self.target), "app state\n")
        self.assertEqual(self.state["files"][self.target], record)

    def test_once_to_overwrite_overwrites_app_changes_with_diff(self):
        self.assertTrue(self.deploy(self.entries(once=True))[0])
        _write(self.target, "appstate = 1\n")
        self.assertEqual(
            self.diff(self.entries())[0],
            f"  ~ replace {self.target} (modified since tools wrote it; overwritten)",
        )
        self.assertTrue(self.deploy(self.entries())[0])
        self.assertIn("appstate", self.printed)
        self.assertEqual(_read(self.target), "fresh = 1\n")
        self.assertEqual(_backups(self.target), [])

    def test_once_untracked_to_overwrite_hides_content(self):
        _write(self.target, "handwritten = 1\n")
        self.assertTrue(self.deploy(self.entries(once=True))[0])
        self.assertEqual(
            self.diff(self.entries()), [_overwrite_row(self.target, "not tracked by tools")]
        )

    def test_overwrite_to_backup_moves_changes_aside(self):
        self.assertTrue(self.deploy(self.entries())[0])
        _write(self.target, "app state\n")
        self.assertEqual(
            self.diff(self.entries(backup=True)),
            [_replace_row(self.target, "modified since tools wrote it")],
        )
        self.assertTrue(self.deploy(self.entries(backup=True))[0])
        self.assertEqual(_read(self.target + ".tools"), "app state\n")
        self.assertEqual(_read(self.target), "fresh = 1\n")

    def test_backup_to_overwrite_keeps_backup_and_restores_it_on_removal(self):
        # Records and `.tools` files from the old move-aside default.
        _write(self.target, "original\n", 0o600)
        self.assertTrue(self.deploy(self.entries(backup=True))[0])
        _write(self.target, "app state\n")
        self.assertTrue(self.deploy(self.entries())[0])
        self.assertEqual(_read(self.target), "fresh = 1\n")
        self.assertEqual(_read(self.target + ".tools"), "original\n")
        self.assertEqual(
            self.diff([]),
            [f"  - remove {self.target}", f"  ~ restore {self.target}.tools -> {self.target}"],
        )
        self.assertTrue(self.deploy([])[0])
        self.assertEqual(_read(self.target), "original\n")
        self.assertEqual(_backups(self.target), [])

    def test_backup_to_once_keeps_backup_until_removal(self):
        _write(self.target, "original\n")
        self.assertTrue(self.deploy(self.entries(backup=True))[0])
        self.assertTrue(self.deploy(self.entries(once=True))[0])
        self.assertEqual(_read(self.target), "fresh = 1\n")
        self.assertTrue(self.deploy([])[0])
        self.assertEqual(_read(self.target), "original\n")

    def test_legacy_hash_only_record_in_each_mode(self):
        for mode in ({}, {"once": True}, {"backup": True}):
            with self.subTest(mode=mode):
                self.state = {"files": {self.target: {"hash": _write(self.target, "fresh = 1\n")}}}
                self.assertTrue(self.deploy(self.entries(**mode))[0])
                self.assertIn("ino", self.state["files"][self.target])
                _write(self.target, "edited\n")
                self.state["files"][self.target] = {"hash": "stale"}
                self.assertTrue(self.deploy(self.entries(**mode))[0])
                expected = "edited\n" if mode.get("once") else "fresh = 1\n"
                self.assertEqual(_read(self.target), expected)
                for leftover in _backups(self.target):
                    os.remove(leftover)

    def test_pending_restore_record_still_restored(self):
        _write(self.target + ".tools", "original\n")
        self.state = {"files": {self.target: {"hash": "x", "restore": True}}}
        self.assertEqual(self.diff([]), [f"  ~ restore {self.target}.tools -> {self.target}"])
        self.assertTrue(self.deploy([])[0])
        self.assertEqual(_read(self.target), "original\n")
        self.assertNotIn(self.target, self.state["files"])


class DirTargetTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name
        self.home = os.path.join(self.d, "home")
        os.makedirs(self.home)
        _write(os.path.join(self.d, "tree", "fish", "config.fish"), "f\n")
        _write(os.path.join(self.d, "tree", "git", "config"), "g\n")

    def tearDown(self):
        self.tmp.cleanup()

    def resolve(self, entries):
        with mock.patch.dict(os.environ, {"HOME": self.home}):
            return files._resolve_entries(entries, self.d)

    def test_tree_lands_under_target(self):
        resolved, errors = self.resolve([{"dir": "tree", "target": "~/.config"}])
        self.assertEqual(errors, [])
        self.assertEqual(
            sorted(e.target for e in resolved),
            [
                os.path.join(self.home, ".config", "fish", "config.fish"),
                os.path.join(self.home, ".config", "git", "config"),
            ],
        )

    def test_default_target_is_home(self):
        resolved, errors = self.resolve([{"dir": "tree"}])
        self.assertEqual(errors, [])
        self.assertIn(os.path.join(self.home, "fish", "config.fish"), [e.target for e in resolved])

    def test_relative_target_refused(self):
        resolved, errors = self.resolve([{"dir": "tree", "target": "config"}])
        self.assertEqual(resolved, [])
        self.assertIn("must be absolute", errors[0])

    def test_system_target_refused(self):
        with mock.patch.object(files, "is_system_entry", side_effect=lambda e: "dir" not in e):
            resolved, errors = self.resolve([{"dir": "tree", "target": "/etc/x"}])
        self.assertEqual(resolved, [])
        self.assertIn("system path", errors[0])

    def test_installs_under_target(self):
        with mock.patch.dict(os.environ, {"HOME": self.home}):
            with contextlib.redirect_stdout(io.StringIO()):
                ok = files.install_files(
                    [{"dir": "tree", "target": "~/.config"}], self.d, {}, None, None
                )
        self.assertTrue(ok)
        self.assertEqual(_read(os.path.join(self.home, ".config", "git", "config")), "g\n")

    def test_tree_on_unmounted_volume_is_skipped(self):
        from tools import fsutil

        volumes = os.path.join(self.d, "Volumes")
        os.makedirs(volumes)
        target = os.path.join(volumes, "Storage", "cfg")
        with mock.patch.object(fsutil, "VOLUMES_ROOT", volumes):
            resolved, errors = self.resolve([{"dir": "tree", "target": target}])
            self.assertEqual(errors, [])
            self.assertTrue(resolved and all(e.skip and e.unmounted for e in resolved))
            with mock.patch.dict(os.environ, {"HOME": self.home}):
                with contextlib.redirect_stdout(io.StringIO()):
                    ok = files.install_files(
                        [{"dir": "tree", "target": target}], self.d, {}, None, None
                    )
        self.assertTrue(ok)
        self.assertFalse(os.path.exists(os.path.join(volumes, "Storage")))

    def test_root_owned_user_writable_target_matches_file_entries(self):
        shared = os.path.realpath(tempfile.gettempdir())
        if os.stat(shared).st_uid == os.getuid() or not os.access(shared, os.W_OK):
            shared = os.path.realpath("/tmp")
        if os.stat(shared).st_uid == os.getuid() or not os.access(shared, os.W_OK):
            self.skipTest("no root-owned user-writable directory")
        self.assertFalse(
            files.is_system_entry({"target": os.path.join(shared, "x"), "source": "s"})
        )
        resolved, errors = self.resolve([{"dir": "tree", "target": shared}])
        self.assertEqual(errors, [])
        self.assertEqual(len(resolved), 2)

    def test_pending_hook_of_tree_on_unmounted_volume_is_held(self):
        from tools import fsutil

        volumes = os.path.join(self.d, "Volumes")
        os.makedirs(volumes)
        target = os.path.join(volumes, "Storage", "cfg")
        ran = os.path.join(self.d, "ran")
        cmd = f"touch {ran}"
        pending = [os.path.join(target, "git", "config")]
        state = {"onChange": {"files": {cmd: pending}}}
        entries = [{"dir": "tree", "target": target, "onChange": cmd}]
        with mock.patch.object(fsutil, "VOLUMES_ROOT", volumes):
            with mock.patch.dict(os.environ, {"HOME": self.home}):
                with contextlib.redirect_stdout(io.StringIO()):
                    ok = files.install_files(entries, self.d, state, None, None)
        self.assertTrue(ok)
        self.assertFalse(os.path.exists(ran))
        self.assertEqual(state["onChange"], {"files": {cmd: pending}})


class SourcePathTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name
        self.cfg = os.path.join(self.d, "cfg")
        self.home = os.path.join(self.d, "home")
        os.makedirs(self.cfg)
        _write(os.path.join(self.home, "src", "a.conf"), "a\n")
        _write(os.path.join(self.home, "tree", "b.conf"), "b\n")

    def tearDown(self):
        self.tmp.cleanup()

    def resolve(self, entries):
        with mock.patch.dict(os.environ, {"HOME": self.home}):
            return files._resolve_entries(entries, self.cfg)

    def sources(self, entries):
        resolved, errors = self.resolve(entries)
        self.assertEqual(errors, [])
        return sorted((e.source, e.target) for e in resolved)

    def test_relative_source_is_under_config_dir(self):
        _write(os.path.join(self.cfg, "src", "a.conf"), "a\n")
        self.assertEqual(
            self.sources([{"source": "src/a.conf", "target": "~/out/a"}]),
            [(os.path.join(self.cfg, "src", "a.conf"), os.path.join(self.home, "out", "a"))],
        )

    def test_absolute_and_home_source(self):
        src = os.path.join(self.home, "src", "a.conf")
        for value in (src, "~/src/a.conf"):
            with self.subTest(value=value):
                self.assertEqual(
                    self.sources([{"source": value, "target": "~/out/a"}]),
                    [(src, os.path.join(self.home, "out", "a"))],
                )

    def test_absolute_and_home_dir(self):
        src = os.path.join(self.home, "tree", "b.conf")
        for value in (os.path.join(self.home, "tree"), "~/tree"):
            with self.subTest(value=value):
                self.assertEqual(
                    self.sources([{"dir": value, "target": "~/out"}]),
                    [(src, os.path.join(self.home, "out", "b.conf"))],
                )

    def test_dotdot_after_symlinked_dir_follows_the_link(self):
        real = os.path.join(self.d, "real")
        _write(os.path.join(real, "a.conf"), "real\n")
        os.makedirs(os.path.join(real, "sub"))
        os.symlink(os.path.join(real, "sub"), os.path.join(self.cfg, "link"))
        resolved, errors = self.resolve([{"source": "link/../a.conf", "target": "~/out/a"}])
        self.assertEqual(errors, [])
        self.assertEqual(_read(resolved[0].source), "real\n")

    def test_source_paths_expand_home(self):
        with mock.patch.dict(os.environ, {"HOME": self.home}):
            paths = files.source_paths([{"dir": "~/tree"}, {"source": "/abs/a"}], self.cfg)
        self.assertEqual(paths, [os.path.join(self.home, "tree"), "/abs/a"])
