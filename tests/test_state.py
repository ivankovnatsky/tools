import fcntl
import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from click.testing import CliRunner

from tools import cli, privilege
from tools import state as state_mod
from tools.state import (
    STATE_VERSION,
    StateFileError,
    load_json,
    lock_path,
    migrate_state_file,
    migrate_state_schema,
    reset_snapshots,
    save_json,
    save_state,
    snapshot_state,
    state_lock,
)


class StateSchemaTest(unittest.TestCase):
    def test_legacy_state_is_released_not_reinterpreted(self):
        # Pre-v2 sections recorded the desired config, not what we installed.
        # Treating them as ownership would uninstall hand-installed packages
        # on the first deploy after the upgrade.
        state = {
            "brew": {"brews": ["jq"], "casks": ["kitty"], "taps": ["a/b"], "masApps": {"X": 1}},
            "flatpak": {"packages": ["org.example.App"], "remotes": ["flathub"]},
            "ollamaModels": {"installed": ["llama3:latest"]},
        }

        migrate_state_schema(state)

        self.assertEqual(state["brew"]["brews"], [])
        self.assertEqual(state["brew"]["casks"], [])
        self.assertEqual(state["brew"]["taps"], [])
        self.assertEqual(state["brew"]["masApps"], {})
        self.assertEqual(state["flatpak"]["packages"], [])
        self.assertEqual(state["flatpak"]["remotes"], [])
        self.assertEqual(state["ollamaModels"]["installed"], [])
        self.assertEqual(state["version"], STATE_VERSION)

    def test_current_state_is_untouched(self):
        state = {"version": STATE_VERSION, "flatpak": {"packages": ["a"], "remotes": []}}

        migrate_state_schema(state)

        self.assertEqual(state["flatpak"]["packages"], ["a"])

    def test_newer_state_is_refused(self):
        # Downgrading silently would hand stale semantics deletion authority.
        with self.assertRaises(RuntimeError):
            migrate_state_schema({"version": STATE_VERSION + 1})

    def test_migration_is_idempotent(self):
        state = {"flatpak": {"packages": ["a"], "remotes": []}}
        migrate_state_schema(state)
        state["flatpak"]["packages"] = ["b"]

        migrate_state_schema(state)

        self.assertEqual(state["flatpak"]["packages"], ["b"])

    def test_unrelated_sections_survive_migration(self):
        state = {"npm": {"packages": {"x": {"installed": True}}}}

        migrate_state_schema(state)

        self.assertEqual(state["npm"]["packages"], {"x": {"installed": True}})

    def test_removed_dotfile_flags_are_forgotten(self):
        state = {
            "version": 2,
            "npm": {"npmrc_created": True, "packages": {"x": {}}},
            "bun": {"bunfig_created": True},
        }

        migrate_state_schema(state)

        self.assertEqual(state["npm"], {"packages": {"x": {}}})
        self.assertEqual(state["bun"], {})


V2_WRAPPED = {
    "version": 2,
    "links": {"installed": {"/h/.l": {"source": "/s"}}},
    "fetch": {"installed": {"/h/f": {"url": "u"}}},
    "gitRepos": {"installed": ["/h/repo"]},
    "launchd": {"services": {"org.x.a": {"domain": "user"}}},
    "pi": {"packages": {"p": {"version": "latest"}}},
    "plist": {"managed": {"/h/a.plist": {"k": {}}}},
    "ini": {"managed": {"/h/kwinrc": {"[G]": {"k": {}}}}},
    "templates": {"installed": {"/h/t": {}}, "awaitingRoot": ["t"]},
    "npm": {"packages": {"n": {}}, "prefix": "/p"},
    "root": {
        "launchd": {"services": {"org.x.d": {"domain": "system"}}},
        "templates": {"installed": {"/etc/t": {}}},
        "files": {"/etc/f": {}},
    },
}

V3_FLAT = {
    "version": STATE_VERSION,
    "links": {"/h/.l": {"source": "/s"}},
    "fetch": {"/h/f": {"url": "u"}},
    "gitRepos": ["/h/repo"],
    "launchd": {"org.x.a": {"domain": "user"}},
    "pi": {"p": {"version": "latest"}},
    "plist": {"/h/a.plist": {"k": {}}},
    "ini": {"/h/kwinrc": {"[G]": {"k": {}}}},
    "templates": {"installed": {"/h/t": {}}, "awaitingRoot": ["t"]},
    "npm": {"packages": {"n": {}}, "prefix": "/p"},
    "system": {
        "launchd": {"org.x.d": {"domain": "system"}},
        "templates": {"installed": {"/etc/t": {}}},
        "files": {"/etc/f": {}},
    },
}


class FlattenMigrationTest(unittest.TestCase):
    def test_wrapped_sections_are_flattened(self):
        state = json.loads(json.dumps(V2_WRAPPED))

        migrate_state_schema(state)

        self.assertEqual(state, V3_FLAT)

    def test_flattening_is_idempotent(self):
        state = migrate_state_schema(json.loads(json.dumps(V2_WRAPPED)))
        again = migrate_state_schema(json.loads(json.dumps(state)))
        # Even a flat state still labelled v2 is left as it is.
        relabelled = migrate_state_schema({**json.loads(json.dumps(state)), "version": 2})

        self.assertEqual(again, V3_FLAT)
        self.assertEqual(relabelled, V3_FLAT)

    def test_round_trip_through_the_state_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            save_json(path, V2_WRAPPED)
            state = migrate_state_schema(load_json(path))
            save_json(path, state)

            self.assertEqual(migrate_state_schema(load_json(path)), V3_FLAT)

    def test_empty_and_null_wrappers_become_empty_sections(self):
        state = {
            "version": 2,
            "links": {"installed": None},
            "gitRepos": {"installed": None},
            "launchd": {},
        }

        migrate_state_schema(state)

        self.assertEqual(state["links"], {})
        self.assertEqual(state["gitRepos"], [])
        self.assertEqual(state["launchd"], {})

    def test_v1_state_is_released_then_flattened(self):
        state = {"ollamaModels": {"installed": ["m"]}, "links": {"installed": {"/l": {}}}}

        migrate_state_schema(state)

        self.assertEqual(state["ollamaModels"]["installed"], [])
        self.assertEqual(state["links"], {"/l": {}})
        self.assertEqual(state["version"], STATE_VERSION)

    def test_root_section_is_renamed_to_system(self):
        state = {"version": 2, "root": {"files": {"/etc/f": {}}}}

        migrate_state_schema(state)

        self.assertNotIn("root", state)
        self.assertEqual(state["system"], {"files": {"/etc/f": {}}})

    def test_sections_inside_root_are_flattened_under_system(self):
        state = {"version": 2, "root": {"launchd": {"services": {"d": {}}}}}

        migrate_state_schema(state)

        self.assertEqual(state, {"version": STATE_VERSION, "system": {"launchd": {"d": {}}}})

    def test_system_section_from_v2_is_flattened(self):
        state = {"version": 2, "system": {"links": {"installed": {"/l": {}}}}}

        migrate_state_schema(state)

        self.assertEqual(state, {"version": STATE_VERSION, "system": {"links": {"/l": {}}}})

    def test_root_and_system_both_present_is_refused_unchanged(self):
        state = {
            "version": 2,
            "links": {"installed": {"/l": {}}},
            "root": {"files": {"/a": {}}},
            "system": {"files": {"/b": {}}},
        }
        before = json.loads(json.dumps(state))

        with self.assertRaises(StateFileError) as caught:
            migrate_state_schema(state)

        self.assertIn("'root'", str(caught.exception))
        self.assertIn("'system'", str(caught.exception))
        self.assertEqual(state, before)

    def test_root_key_in_v3_state_is_left_alone(self):
        state = {"version": STATE_VERSION, "system": {"files": {}}, "root": {"x": 1}}
        before = json.loads(json.dumps(state))

        self.assertEqual(migrate_state_schema(state), before)

    def test_unknown_key_beside_wrapper_is_refused_unchanged(self):
        state = {
            "version": 2,
            "links": {"installed": {"/l": {}}},
            "root": {"launchd": {"services": {}, "extra": 1}},
        }
        before = json.loads(json.dumps(state))

        with self.assertRaises(StateFileError) as caught:
            migrate_state_schema(state)

        self.assertIn("launchd", str(caught.exception))
        self.assertEqual(state, before)


class StateWriteTest(unittest.TestCase):
    def test_save_is_atomic_and_leaves_no_temp(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "sub", "state.json")

            save_json(path, {"version": STATE_VERSION, "flatpak": {"packages": ["a"]}})

            self.assertEqual(load_json(path)["flatpak"]["packages"], ["a"])
            self.assertEqual(os.listdir(os.path.dirname(path)), ["state.json"])

    def test_failed_write_leaves_previous_state_intact(self):
        # The state file is the only record of what we installed; a crash
        # mid-write must not truncate it.
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            save_json(path, {"version": STATE_VERSION, "flatpak": {"packages": ["a"]}})

            class Unserializable:
                pass

            with self.assertRaises(TypeError):
                save_json(path, {"bad": Unserializable()})

            with open(path) as f:
                self.assertEqual(json.load(f)["flatpak"]["packages"], ["a"])
            self.assertEqual(os.listdir(d), ["state.json"])

    def _assert_failed_save_keeps_old(self, exc, **patches):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            save_json(path, {"version": STATE_VERSION, "n": 1})
            with mock.patch.multiple(state_mod.os, **patches):
                with self.assertRaises(exc):
                    save_json(path, {"version": STATE_VERSION, "n": 2})
            self.assertEqual(load_json(path)["n"], 1)
            self.assertEqual(os.listdir(d), ["state.json"])

    def test_failed_payload_write_leaves_previous_state_intact(self):
        real_fdopen = os.fdopen

        class FullDisk:
            def __init__(self, f):
                self.f = f

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.f.close()

            def write(self, data):
                raise OSError(28, "No space left on device")

        self._assert_failed_save_keeps_old(
            OSError, fdopen=lambda fd, mode: FullDisk(real_fdopen(fd, mode))
        )

    def test_failed_fsync_leaves_previous_state_intact(self):
        self._assert_failed_save_keeps_old(OSError, fsync=mock.Mock(side_effect=OSError(5, "EIO")))

    def test_failed_replace_leaves_previous_state_intact(self):
        self._assert_failed_save_keeps_old(
            OSError, replace=mock.Mock(side_effect=OSError(13, "Permission denied"))
        )

    def test_save_json_accepts_bare_relative_path(self):
        # `stateFile: state.json` has an empty dirname; makedirs("") raised
        # FileNotFoundError.
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as d:
            os.chdir(d)
            try:
                save_json("state.json", {"version": STATE_VERSION})
                self.assertTrue(os.path.isfile("state.json"))
            finally:
                os.chdir(cwd)

    def test_load_json_is_read_only_for_dir_squatter(self):
        # diff reads state; it must not repair (rmdir) anything on disk.
        with tempfile.TemporaryDirectory() as d:
            squatter = os.path.join(d, "state.json")
            os.makedirs(squatter)

            self.assertEqual(load_json(squatter), {})
            self.assertTrue(os.path.isdir(squatter))

    def test_legacy_state_files_are_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            legacy = [
                os.path.join(d, "state", "manual-packages", "state.json"),
                os.path.join(d, ".config", "home-manager", "tools", "state.json"),
                os.path.join(d, ".config", "home-manager", "manual-packages", "state.json"),
            ]
            for path in legacy:
                os.makedirs(os.path.dirname(path))
                with open(path, "w") as f:
                    json.dump({"uv": {"packages": [path]}}, f)
            current = os.path.join(d, "state", "tools", "state.json")

            with mock.patch.dict(os.environ, {"HOME": d}):
                migrate_state_file(current)

            self.assertFalse(os.path.exists(current))
            for path in legacy:
                self.assertTrue(os.path.isfile(path), path)


class StateLockTest(unittest.TestCase):
    def test_concurrent_deploys_keep_each_others_records(self):
        with tempfile.TemporaryDirectory() as d:
            state_file = os.path.join(d, "state.json")
            save_json(state_file, {"version": STATE_VERSION})
            first_inside = threading.Event()

            def section(config, _dir, state, _paths, _active, persist, *_a, **_k):
                state.setdefault("records", []).append(config["name"])
                if config["name"] == "a":
                    first_inside.set()
                    # Without the lock, b reads the state now and drops "a".
                    time.sleep(0.3)
                persist()
                return True

            def run(name):
                cli._deploy({"stateFile": state_file, "name": name}, d)

            with (
                mock.patch.object(cli, "_run_sections", side_effect=section),
                mock.patch.object(cli, "migrate_state_file"),
                mock.patch.object(state_mod, "log"),
            ):
                a = threading.Thread(target=run, args=("a",))
                a.start()
                self.assertTrue(first_inside.wait(5))
                b = threading.Thread(target=run, args=("b",))
                b.start()
                a.join(5)
                b.join(5)

            self.assertEqual(sorted(load_json(state_file)["records"]), ["a", "b"])

    def test_waits_with_message_instead_of_failing(self):
        with tempfile.TemporaryDirectory() as d:
            state_file = os.path.join(d, "state.json")
            holder = os.open(lock_path(state_file), os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(holder, fcntl.LOCK_EX)
            with mock.patch.object(
                state_mod, "log", side_effect=lambda *_: os.close(holder)
            ) as log:
                with state_lock(state_file):
                    pass
            self.assertIn("Waiting for another tools run", log.call_args[0][0])

    def test_lock_file_is_private(self):
        with tempfile.TemporaryDirectory() as d:
            state_file = os.path.join(d, "sub", "state.json")
            with state_lock(state_file):
                pass
            self.assertEqual(os.stat(lock_path(state_file)).st_mode & 0o777, 0o600)

    def test_lock_released_on_exception(self):
        with tempfile.TemporaryDirectory() as d:
            state_file = os.path.join(d, "state.json")
            with self.assertRaises(RuntimeError):
                with state_lock(state_file):
                    raise RuntimeError("boom")
            fd = os.open(lock_path(state_file), os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd)

    def test_deploy_releases_lock_when_a_section_crashes(self):
        with tempfile.TemporaryDirectory() as d:
            state_file = os.path.join(d, "state.json")
            with (
                mock.patch.object(cli, "_run_sections", side_effect=RuntimeError("boom")),
                mock.patch.object(cli, "migrate_state_file"),
            ):
                with self.assertRaises(RuntimeError):
                    cli._deploy({"stateFile": state_file}, d)
            fd = os.open(lock_path(state_file), os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd)

    def test_save_json_temp_files_are_unique(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            seen = []
            real_replace = os.replace

            def replace(src, dst):
                seen.append(src)
                self.assertEqual(os.stat(src).st_mode & 0o777, 0o600)
                real_replace(src, dst)

            with mock.patch.object(state_mod.os, "replace", side_effect=replace):
                save_json(path, {"a": 1})
                save_json(path, {"a": 2})

            self.assertEqual(len(set(seen)), 2)
            for tmp in seen:
                self.assertEqual(os.path.dirname(tmp), d)
                self.assertTrue(os.path.basename(tmp).startswith("state.json."))
            self.assertEqual(os.listdir(d), ["state.json"])


class StateLoadErrorTest(unittest.TestCase):
    BAD = {
        "corrupt": b'{"version": 2, "brew"',
        "non-object": b"[1, 2]",
        "newer": json.dumps({"version": STATE_VERSION + 1}).encode(),
        "non-integer version": b'{"version": "2"}',
    }

    def setUp(self):
        reset_snapshots()
        self.addCleanup(reset_snapshots)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, "state.json")

    def _write(self, data):
        with open(self.path, "wb") as f:
            f.write(data)

    def test_unusable_state_names_the_file_and_its_backup(self):
        for case, data in self.BAD.items():
            with self.subTest(case):
                self._write(data)
                with self.assertRaises(StateFileError) as cm:
                    load_json(self.path)
                msg = str(cm.exception)
                self.assertIn(self.path, msg)
                self.assertIn(f"{self.path}.backup", msg)
                self.assertIn("Nothing was changed", msg)

    def test_newer_state_says_to_upgrade(self):
        self._write(self.BAD["newer"])
        with self.assertRaisesRegex(StateFileError, "Upgrade tools"):
            load_json(self.path)

    def test_existing_backup_is_offered_for_restore(self):
        self._write(self.BAD["corrupt"])
        save_json(f"{self.path}.backup", {"version": STATE_VERSION})
        with self.assertRaisesRegex(StateFileError, "restore .*state.json.backup"):
            load_json(self.path)

    def test_deploy_fails_cleanly_and_writes_nothing(self):
        for case, data in self.BAD.items():
            with self.subTest(case):
                self._write(data)
                with mock.patch.object(
                    cli, "_load_merged_config", return_value={"stateFile": self.path}
                ):
                    result = CliRunner().invoke(cli.main, ["deploy", "--approve"])
                self.assertEqual(result.exit_code, 1, result.output)
                self.assertIn(f"Cannot use state file {self.path}", result.output)
                self.assertNotIsInstance(result.exception, StateFileError)
                with open(self.path, "rb") as f:
                    self.assertEqual(f.read(), data)
                self.assertFalse(os.path.exists(f"{self.path}.backup"))

    def test_user_child_reports_it_without_a_traceback(self):
        self._write(self.BAD["corrupt"])
        with (
            mock.patch.object(privilege, "drop_privileges"),
            mock.patch.object(privilege, "user_environ"),
            mock.patch.object(privilege, "UNDER_SUDO", False),
            mock.patch.object(privilege.traceback, "print_exc") as tb,
            mock.patch.object(privilege, "log") as log,
        ):
            rc = privilege.as_user(mock.Mock(), lambda: load_json(self.path) and 0)
        self.assertEqual(rc, 1)
        tb.assert_not_called()
        self.assertIn(self.path, log.call_args.args[0])


class StateLockSymlinkTest(unittest.TestCase):
    def test_refuses_symlinked_lock_file(self):
        with tempfile.TemporaryDirectory() as d:
            state = os.path.join(d, "state.json")
            target = os.path.join(d, "elsewhere")
            os.symlink(target, lock_path(state))
            with self.assertRaises(OSError):
                with state_lock(state):
                    pass
            self.assertFalse(os.path.exists(target))


class StateBackupTest(unittest.TestCase):
    def setUp(self):
        reset_snapshots()
        self.addCleanup(reset_snapshots)

    def _read(self, path):
        with open(path) as f:
            return json.load(f)

    def test_backup_is_state_before_the_run(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            save_json(path, {"version": STATE_VERSION, "n": 0})
            snapshot_state(path)

            save_state(path, {"version": STATE_VERSION, "n": 1})
            snapshot_state(path)
            save_state(path, {"version": STATE_VERSION, "n": 2})

            self.assertEqual(self._read(path)["n"], 2)
            self.assertEqual(self._read(f"{path}.backup")["n"], 0)
            self.assertEqual(os.stat(f"{path}.backup").st_mode & 0o777, 0o600)
            self.assertEqual(sorted(os.listdir(d)), ["state.json", "state.json.backup"])

    def test_unchanged_state_keeps_previous_backup(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            save_json(path, {"version": STATE_VERSION, "n": 1})
            save_json(f"{path}.backup", {"version": STATE_VERSION, "n": 0})
            snapshot_state(path)

            save_state(path, {"version": STATE_VERSION, "n": 1})

            self.assertEqual(self._read(f"{path}.backup")["n"], 0)

    def test_first_state_has_no_backup(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            snapshot_state(path)

            save_state(path, {"version": STATE_VERSION})

            self.assertFalse(os.path.exists(f"{path}.backup"))

    def test_next_run_backs_up_previous_run(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            save_json(path, {"version": STATE_VERSION, "n": 0})
            snapshot_state(path)
            save_state(path, {"version": STATE_VERSION, "n": 1})

            reset_snapshots()
            snapshot_state(path)
            save_state(path, {"version": STATE_VERSION, "n": 2})

            self.assertEqual(self._read(f"{path}.backup")["n"], 1)

    def _assert_no_backup_from(self, d, path, **kwargs):
        snapshot_state(path, **kwargs)
        save_state(path, {"version": STATE_VERSION, "n": 1})
        self.assertFalse(os.path.exists(f"{path}.backup"))

    def test_symlinked_state_is_not_backed_up(self):
        with tempfile.TemporaryDirectory() as d:
            secret = os.path.join(d, "secret")
            with open(secret, "w") as f:
                f.write('{"secret": 1}')
            path = os.path.join(d, "state.json")
            os.symlink(secret, path)
            snapshot_state(path)
            os.unlink(path)
            save_state(path, {"version": STATE_VERSION, "n": 1})
            self.assertFalse(os.path.exists(f"{path}.backup"))

    def test_hardlinked_state_is_not_backed_up(self):
        with tempfile.TemporaryDirectory() as d:
            secret = os.path.join(d, "secret")
            with open(secret, "w") as f:
                f.write('{"secret": 1}')
            path = os.path.join(d, "state.json")
            os.link(secret, path)
            self._assert_no_backup_from(d, path)

    def test_state_owned_by_another_user_is_not_backed_up(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            save_json(path, {"version": STATE_VERSION, "n": 0})
            self._assert_no_backup_from(d, path, owner_uid=os.geteuid() + 1)

    def test_invalid_json_is_not_backed_up(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            with open(path, "w") as f:
                f.write("root:x:0:0")
            self._assert_no_backup_from(d, path)

    def _assert_state_saved_despite(self, make_backup_fail):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            save_json(path, {"version": STATE_VERSION, "n": 0})
            make_backup_fail(f"{path}.backup")
            snapshot_state(path)

            save_state(path, {"version": STATE_VERSION, "n": 1})
            save_state(path, {"version": STATE_VERSION, "n": 2})

            self.assertEqual(self._read(path)["n"], 2)
            if os.path.isfile(f"{path}.backup"):
                os.chmod(f"{path}.backup", 0o600)

    def test_unreadable_backup_does_not_block_state_save(self):
        def unreadable(backup):
            save_json(backup, {"version": STATE_VERSION, "n": -1})
            os.chmod(backup, 0)

        if os.geteuid() == 0:
            self.skipTest("root reads mode 000 files")
        self._assert_state_saved_despite(unreadable)

    def test_directory_at_backup_does_not_block_state_save(self):
        def directory(backup):
            os.makedirs(os.path.join(backup, "keep"))

        self._assert_state_saved_despite(directory)

    def test_failed_deploy_keeps_attempt_live_and_backs_up_previous(self):
        with tempfile.TemporaryDirectory() as d:
            state_file = os.path.join(d, "state.json")
            save_json(state_file, {"version": STATE_VERSION, "go": {"old": {}}})

            def partial(config, config_dir, state, paths, active, persist, *args, **kwargs):
                state["go"]["new"] = {}
                persist()
                state["go"]["newer"] = {}
                persist()
                return False

            with mock.patch.object(cli, "_run_sections", side_effect=partial):
                self.assertFalse(cli._deploy({"stateFile": state_file}, d))

            self.assertEqual(sorted(self._read(state_file)["go"]), ["new", "newer", "old"])
            self.assertEqual(self._read(f"{state_file}.backup")["go"], {"old": {}})


if __name__ == "__main__":
    unittest.main()
