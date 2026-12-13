"""The `sudo tools deploy` fork boundary: root work runs, and state writes that fail in the
dropped child (or a fork the root parent cannot make) end the run non-zero without
corrupting the user's state.json."""

import contextlib
import errno
import json
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

import test_cli_gating as gating

from tools import cli, privilege
from tools import state as state_mod
from tools.state import STATE_VERSION, StateFileError, reset_snapshots, save_json


class _Exited(BaseException):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _exit(code):
    raise _Exited(code)


REAL_FSYNC = os.fsync


def _failing_fsync(_fd):
    raise OSError(errno.EIO, "Input/output error")


class _FullDisk:
    def __init__(self, f):
        self.f = f

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.f.close()

    def write(self, _data):
        raise OSError(errno.ENOSPC, "No space left on device")


def _full_disk_fdopen():
    real = os.fdopen
    return lambda fd, mode: _FullDisk(real(fd, mode)) if "w" in mode else real(fd, mode)


def _no_drop():
    """Patches for a child that 'drops' without changing ids (tests are not root)."""
    return (
        mock.patch.object(privilege, "drop_privileges"),
        mock.patch.object(privilege, "user_environ"),
        mock.patch.object(privilege, "UNDER_SUDO", False),
    )


class ChildSideTest(unittest.TestCase):
    """run_as_user's child branch (fork returns 0), without forking."""

    def _child(self, fn):
        with contextlib.ExitStack() as stack:
            for p in _no_drop():
                stack.enter_context(p)
            stack.enter_context(mock.patch.object(privilege.os, "fork", return_value=0))
            stack.enter_context(mock.patch.object(privilege.os, "_exit", side_effect=_exit))
            stack.enter_context(
                mock.patch.object(privilege.os, "waitpid")
            ).side_effect = AssertionError("the child must not wait")
            self.tb = stack.enter_context(mock.patch.object(privilege.traceback, "print_exc"))
            self.log = stack.enter_context(mock.patch.object(privilege, "log"))
            with self.assertRaises(_Exited) as cm:
                privilege.run_as_user(gating.ME, fn)
        return cm.exception.code

    def test_child_exits_with_fn_result(self):
        self.assertEqual(self._child(lambda: 0), 0)
        self.assertEqual(self._child(lambda: 3), 3)

    def test_failed_state_write_in_child_exits_non_zero(self):
        def save():
            with mock.patch.object(state_mod.os, "fsync", side_effect=_failing_fsync):
                state_mod.save_json(os.path.join(self.tmp, "state.json"), {"n": 2})
            return 0

        with tempfile.TemporaryDirectory() as self.tmp:
            self.assertEqual(self._child(save), 1)
            self.tb.assert_called_once()
            self.assertEqual(os.listdir(self.tmp), [])

    def test_system_exit_code_passes_through(self):
        def fn():
            raise SystemExit(4)

        self.assertEqual(self._child(fn), 4)

    def test_state_file_error_is_logged_not_traced(self):
        def fn():
            raise StateFileError("Cannot use state file x")

        self.assertEqual(self._child(fn), 1)
        self.tb.assert_not_called()
        self.log.assert_called_once()

    def test_failed_drop_never_runs_fn(self):
        ran = []
        with (
            mock.patch.object(privilege.os, "fork", return_value=0),
            mock.patch.object(privilege.os, "_exit", side_effect=_exit),
            mock.patch.object(
                privilege, "drop_privileges", side_effect=privilege.PrivilegeError("no")
            ),
        ):
            with self.assertRaises(_Exited) as cm:
                privilege.run_as_user(gating.ME, lambda: ran.append(1) or 0)
        self.assertEqual((cm.exception.code, ran), (1, []))


class ParentSideTest(unittest.TestCase):
    def _parent(self, status):
        with (
            mock.patch.object(privilege.os, "fork", return_value=4242),
            mock.patch.object(privilege.os, "waitpid", return_value=(4242, status)) as wait,
        ):
            rc = privilege.run_as_user(gating.ME, lambda: self.fail("fn ran in the parent"))
        wait.assert_called_once_with(4242, 0)
        return rc

    def test_child_exit_code_is_returned(self):
        self.assertEqual(self._parent(0), 0)
        self.assertEqual(self._parent(7 << 8), 7)

    def test_child_killed_by_signal_is_non_zero(self):
        self.assertEqual(self._parent(signal.SIGKILL), -signal.SIGKILL)

    def test_failed_fork_raises_and_fn_never_runs(self):
        with mock.patch.object(privilege.os, "fork", side_effect=OSError(errno.EAGAIN, "busy")):
            with self.assertRaises(OSError):
                privilege.run_as_user(gating.ME, lambda: self.fail("fn ran"))


class RealForkSaveTest(unittest.TestCase):
    """_save_as_user through a real fork; patches made here are inherited by the child."""

    def setUp(self):
        reset_snapshots()
        self.addCleanup(reset_snapshots)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, "state.json")
        save_json(self.path, {"version": STATE_VERSION, "n": 1})
        with open(self.path, "rb") as f:
            self.before = f.read()
        self.inv = privilege.Invoker(True, os.getuid(), self._tmp.name, "me", os.getgid())
        for p in (*_no_drop(), mock.patch.object(privilege.traceback, "print_exc")):
            p.start()
            self.addCleanup(p.stop)

    def _assert_untouched(self):
        with open(self.path, "rb") as f:
            self.assertEqual(f.read(), self.before)
        self.assertEqual(os.listdir(self._tmp.name), ["state.json"])

    def test_child_writes_the_state(self):
        cli._save_as_user(self.inv, self.path, {"version": STATE_VERSION, "n": 2})
        with open(self.path) as f:
            self.assertEqual(json.load(f)["n"], 2)

    def test_child_write_failures_raise_in_the_parent(self):
        for name, patch in (
            ("fsync", mock.patch.object(state_mod.os, "fsync", side_effect=_failing_fsync)),
            ("write", mock.patch.object(state_mod.os, "fdopen", _full_disk_fdopen())),
            (
                "replace",
                mock.patch.object(state_mod.os, "replace", side_effect=OSError(errno.EACCES, "x")),
            ),
        ):
            with self.subTest(name), patch:
                with self.assertRaisesRegex(cli.UserStateError, "Could not save"):
                    cli._save_as_user(self.inv, self.path, {"version": STATE_VERSION, "n": 2})
            self._assert_untouched()

    def test_user_phases_fork_with_no_threads_ever_started(self):
        """Once root has started any thread, macOS fork children abort on their first
        class +initialize, which urllib's proxy lookup triggers. Runs in a fresh
        interpreter: Core Foundation use elsewhere in the suite leaves OS threads in
        this one."""
        script = textwrap.dedent(
            """
            import json, os, sys, urllib.request
            from unittest import mock
            from tools import cli, privilege, util

            def deploy(_paths, _scope, _update, fd, _only):
                urllib.request.getproxies()
                os.write(fd, json.dumps({"processes": ["Dock"]}).encode())
                return 0

            inv = privilege.Invoker(True, os.getuid(), sys.argv[1], "me", os.getgid())
            restarts, rcs = [], []
            with (
                mock.patch.object(privilege, "drop_privileges"),
                mock.patch.object(privilege, "user_environ"),
                mock.patch.object(cli, "_user_deploy", side_effect=deploy),
            ):
                rcs.append(cli._user_phase(inv, ["."], (), False, None, restarts, []))
                rcs.append(cli._user_phase(inv, ["."], (), False, None, restarts, []))
                with mock.patch.object(util.os, "geteuid", return_value=0):
                    squares = list(util.map_ordered(lambda n: n * n, [1, 2, 3], 4))
                rcs.append(cli._user_phase(inv, ["."], (), False, None, restarts, []))
            print(json.dumps([rcs, restarts, squares]))
            """
        )
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        # Proxy variables would skip the system lookup under test; the objc variable
        # would turn off the very check this test relies on.
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.lower().endswith("_proxy") and k != "OBJC_DISABLE_INITIALIZE_FORK_SAFETY"
        }
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [root, env.get("PYTHONPATH")]))
        out = subprocess.run(
            [sys.executable, "-c", script, self._tmp.name],
            capture_output=True,
            text=True,
            env=env,
            cwd=root,
            check=False,
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout), [[0, 0, 0], ["Dock"] * 3, [1, 4, 9]], out.stderr)

    def test_ctrl_c_in_parent_waits_for_the_child(self):
        marker = self._tmp.name + ".done"

        def child():
            os.kill(os.getppid(), signal.SIGINT)
            time.sleep(0.3)
            with open(marker, "w"):
                pass
            return 0

        with (
            mock.patch.object(privilege, "drop_privileges"),
            mock.patch.object(privilege, "user_environ"),
        ):
            with self.assertRaises(KeyboardInterrupt):
                privilege.run_as_user(self.inv, child)
        self.assertTrue(os.path.exists(marker))
        os.unlink(marker)

    def test_child_killed_mid_save_raises_in_the_parent(self):
        def die(_fd):
            os.kill(os.getpid(), signal.SIGKILL)

        with mock.patch.object(state_mod.os, "fsync", side_effect=die):
            with self.assertRaisesRegex(cli.UserStateError, "Could not save"):
                cli._save_as_user(self.inv, self.path, {"version": STATE_VERSION, "n": 2})
        with open(self.path, "rb") as f:
            self.assertEqual(f.read(), self.before)

    def test_failed_fork_leaves_state_untouched(self):
        with mock.patch.object(privilege.os, "fork", side_effect=OSError(errno.EAGAIN, "busy")):
            with self.assertRaises(OSError):
                cli._save_as_user(self.inv, self.path, {"version": STATE_VERSION, "n": 2})
        self._assert_untouched()


class RootPhaseWriteTest(unittest.TestCase):
    """The root phase of a real `_deploy(root=True)`: its section runs as root and its
    records are written by a forked child."""

    def setUp(self):
        reset_snapshots()
        self.addCleanup(reset_snapshots)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = self._tmp.name
        self.path = os.path.join(self.dir, "state.json")
        save_json(self.path, {"version": STATE_VERSION, "brew": {"brews": ["a"]}})
        with open(self.path, "rb") as f:
            self.before = f.read()
        self.inv = privilege.Invoker(True, os.getuid(), self.dir, "me", os.getgid())
        self.config = {"stateFile": self.path, "defaults": {"system": {"/x": {"k": 1}}}}
        for p in (*_no_drop(), mock.patch.object(privilege.traceback, "print_exc")):
            p.start()
            self.addCleanup(p.stop)

    def _deploy(self, *patches):
        def install(_raw, state, **_kw):
            state.setdefault("defaults", {})["managed"] = {"system": {"/x": {"k": {}}}}
            return True

        with contextlib.ExitStack() as stack:
            inst = stack.enter_context(
                mock.patch.object(cli, "install_defaults", side_effect=install)
            )
            for p in patches:
                stack.enter_context(p)
            try:
                return cli._deploy(
                    self.config, self.dir, ("defaults",), root=True, inv=self.inv
                ), inst
            except Exception as exc:  # noqa: BLE001
                return exc, inst

    def _leftovers(self):
        return sorted(n for n in os.listdir(self.dir) if n not in ("state.json", "state.json.lock"))

    def test_root_section_runs_and_child_records_it(self):
        ok, inst = self._deploy()
        self.assertIs(ok, True)
        inst.assert_called_once()
        with open(self.path) as f:
            saved = json.load(f)
        self.assertEqual(saved["system"]["defaults"]["managed"], {"system": {"/x": {"k": {}}}})
        self.assertEqual(saved["brew"], {"brews": ["a"]})

    def test_child_write_failures_fail_the_run_and_keep_state(self):
        for name, patch in (
            ("fsync", mock.patch.object(state_mod.os, "fsync", side_effect=_failing_fsync)),
            ("write", mock.patch.object(state_mod.os, "fdopen", _full_disk_fdopen())),
        ):
            with self.subTest(name):
                reset_snapshots()
                result, inst = self._deploy(patch)
                inst.assert_called_once()
                self.assertIsInstance(result, RuntimeError)
                with open(self.path, "rb") as f:
                    self.assertEqual(f.read(), self.before)
                # The backup holds the run's starting state, never a torn write.
                for leftover in self._leftovers():
                    self.assertEqual(leftover, "state.json.backup")
                    with open(os.path.join(self.dir, leftover), "rb") as f:
                        self.assertEqual(f.read(), self.before)

    def test_failed_fork_in_the_parent_fails_the_run_and_keeps_state(self):
        real_fork = os.fork
        forks = []

        def fork():
            # The lock file already exists, so the first fork is the state save.
            forks.append(1)
            raise OSError(errno.EAGAIN, "Resource temporarily unavailable")

        open(os.path.join(self.dir, "state.json.lock"), "w").close()
        result, inst = self._deploy(mock.patch.object(privilege.os, "fork", side_effect=fork))
        self.assertIs(os.fork, real_fork)
        self.assertEqual(forks, [1])
        inst.assert_called_once()
        self.assertIsInstance(result, OSError)
        with open(self.path, "rb") as f:
            self.assertEqual(f.read(), self.before)


class SudoDeployStateWriteTest(gating.RootInvocation, unittest.TestCase):
    """`sudo tools deploy` end to end, with run_as_user's drop done in-process (as
    test_cli_gating's SudoDeployTest) and real state writes."""

    SUDO = {"SUDO_USER": "me", "SUDO_UID": "501"}

    def setUp(self):
        reset_snapshots()
        self.addCleanup(reset_snapshots)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = os.path.join(self._tmp.name, "user")
        os.makedirs(self.dir)
        self.path = os.path.join(self.dir, "state.json")
        self.config = {
            "stateFile": self.path,
            "defaults": {"system": {"/x": {"k": 1}}, "user": {"y": {"k": 1}}},
        }
        self.ran = []
        self.failing = None
        self.fork_error = None

    def fake_run_as_user(self, inv, fn):
        if self.fork_error and self.fork_error():
            raise OSError(errno.EAGAIN, "Resource temporarily unavailable")
        ops = gating.FakeOps()
        with (
            mock.patch("os.geteuid", side_effect=ops.geteuid),
            mock.patch("os.getuid", side_effect=ops.getuid),
            mock.patch.object(privilege, "UNDER_SUDO", False),
            mock.patch.object(privilege.traceback, "print_exc"),
        ):
            return privilege.as_user(inv, fn, ops)

    def install_defaults(self, _raw, state, **_kw):
        euid = os.geteuid()
        self.ran.append(euid)
        state.setdefault("defaults", {})["managed"] = {"x": euid}
        return True

    def fsync(self, fd):
        if self.failing and self.failing():
            raise OSError(errno.EIO, "Input/output error")
        return REAL_FSYNC(fd)

    def run_cli(self):
        with (
            mock.patch.object(privilege, "run_as_user", side_effect=self.fake_run_as_user),
            mock.patch.object(cli, "_load_merged_config", return_value=self.config),
            mock.patch.object(cli, "install_defaults", side_effect=self.install_defaults),
            mock.patch.object(cli, "run_restarts"),
            mock.patch.object(cli, "_ensure_user_owned"),
            mock.patch.object(state_mod.os, "fsync", side_effect=self.fsync),
        ):
            return self.invoke(["deploy", "--approve", "--scope", "defaults"], self.SUDO)

    def read(self):
        with open(self.path) as f:
            return json.load(f)

    def test_both_phases_record_their_work(self):
        result = self.run_cli()
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(self.ran, [501, 0])
        state = self.read()
        self.assertEqual(state["defaults"]["managed"], {"x": 501})
        self.assertEqual(state["system"]["defaults"]["managed"], {"x": 0})

    def test_root_state_write_failure_is_non_zero_and_keeps_user_records(self):
        # Fail every write once root's section has run: only root's save is left.
        self.failing = lambda: 0 in self.ran
        result = self.run_cli()
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIsInstance(result.exception, SystemExit)
        self.assertRegex(result.output, "Could not save .*state.json as me")
        self.assertNotIn("Traceback", result.output)
        self.assertEqual(self.ran, [501, 0])
        state = self.read()
        self.assertEqual(state["defaults"]["managed"], {"x": 501})
        self.assertNotIn("system", state)
        self.assertEqual([n for n in os.listdir(self.dir) if n.endswith(".tmp")], [])

    def test_user_state_write_failure_skips_root_and_keeps_state(self):
        save_json(self.path, {"version": STATE_VERSION, "brew": {"brews": ["a"]}})
        with open(self.path, "rb") as f:
            before = f.read()
        self.failing = lambda: self.ran == [501]
        result = self.run_cli()
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertEqual(self.ran, [501])
        with open(self.path, "rb") as f:
            self.assertEqual(f.read(), before)

    def test_failed_fork_for_root_save_is_non_zero_and_keeps_user_records(self):
        self.fork_error = lambda: 0 in self.ran
        result = self.run_cli()
        self.assertNotEqual(result.exit_code, 0, result.output)
        self.assertIsInstance(result.exception, OSError)
        self.assertEqual(self.ran, [501, 0])
        state = self.read()
        self.assertEqual(state["defaults"]["managed"], {"x": 501})
        self.assertNotIn("system", state)


class UserModeTest(unittest.TestCase):
    INV = privilege.Invoker(True, 502, "/Users/u", "u", 20)

    def st(self, uid, mode=0o700, gid=99):
        return os.stat_result((0o040000 | mode, 0, 0, 0, uid, gid, 0, 0, 0, 0))

    def test_owner_bits_for_the_invoker(self):
        self.assertEqual(privilege.user_mode(self.st(502), self.INV, "darwin"), 7)

    def test_ignore_ownership_volume_is_the_invokers_on_darwin(self):
        # Root sees _unknown (99) as owner there; the user sees themselves.
        self.assertEqual(privilege.user_mode(self.st(99), self.INV, "darwin"), 7)

    def test_uid_99_is_not_special_off_darwin(self):
        with mock.patch.object(privilege.os, "getgrouplist", return_value=[20]):
            self.assertEqual(privilege.user_mode(self.st(99), self.INV, "linux"), 0)

    def test_owned_by_invoker(self):
        self.assertTrue(privilege.owned_by_invoker(self.st(99), self.INV, "darwin"))
        self.assertFalse(privilege.owned_by_invoker(self.st(99), self.INV, "linux"))
        self.assertFalse(privilege.owned_by_invoker(self.st(0), self.INV, "darwin"))


if __name__ == "__main__":
    unittest.main()
