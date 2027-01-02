import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools.diff import (
    _diff_bun,
    _diff_cargo,
    _diff_go,
    _diff_npm,
    _diff_pi,
    _diff_uv,
    _print_sections,
    show_diff,
)
from tools.user import pins
from tools.util import pkg_state_entry

SHA = "0123456789abcdef0123456789abcdef01234567"
OTHER = "fedcba9876543210fedcba9876543210fedcba98"


class PinsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.paths = {
            "npmBin": f"{self.root}/npm/bin",
            "bunBin": f"{self.root}/bun/bin",
            "uvToolDir": f"{self.root}/uv",
            "goBin": f"{self.root}/go",
            "cargoRoot": f"{self.root}/cargo",
        }

    def write(self, path, data):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(data))

    def diff(self, section, info, pkg="x", update=False):
        packages, paths = {pkg: info}, self.paths
        tracked = {pkg: pkg_state_entry(info)}
        if section == "pi":
            return _diff_pi(packages, paths, {"pi": tracked})
        state = {section: {"packages": tracked}}
        if section == "uv":
            state["uv"]["context"] = f"|{paths['uvToolDir']}"
            return _diff_uv(packages, paths, state, update)
        if section == "go":
            state["go"]["context"] = f"{paths['goBin']}|"
            return _diff_go(packages, paths, state, update)
        if section == "cargo":
            state["cargo"]["context"] = f"{paths['cargoRoot']}|"
            return _diff_cargo(packages, paths, state, update)
        diff = {"npm": _diff_npm, "bun": _diff_bun}[section]
        return diff(packages, paths, state, {}, update)

    def install_uv(self, version, commit=None, url="https://h/o/r"):
        info = f"uv/x/lib/python3.13/site-packages/x-{version}.dist-info"
        self.write(f"{info}/METADATA", "")
        if commit:
            self.write(f"{info}/direct_url.json", {"url": url, "vcs_info": {"commit_id": commit}})

    def go_build(self, version):
        return mock.patch.multiple(
            pins,
            shutil=mock.Mock(which=lambda _: "/bin/go"),
            run_command=lambda _cmd: (
                0,
                f"/x: go1.27\n\tpath\th/x\n\tmod\th/x\t{version}\th1:a\n",
                "",
            ),
        )

    def cargo_record(self, *keys):
        self.write("cargo/.crates2.json", {"installs": {k: {} for k in keys}})

    def test_node_packages(self):
        self.write("npm/lib/node_modules/@s/x/package.json", {"version": "1.1.0"})
        self.write("bun/install/global/node_modules/@s/x/package.json", {"version": "1.1.0"})
        self.write("pi/npm/node_modules/@s/x/package.json", {"version": "1.1.0"})
        with mock.patch.dict("os.environ", {"PI_CODING_AGENT_DIR": f"{self.root}/pi"}):
            for section, pkg in (("npm", "@s/x"), ("bun", "@s/x"), ("pi", "npm:@s/x")):
                with self.subTest(section):
                    self.assertEqual(
                        self.diff(section, {"version": "1.0.0"}, pkg),
                        [f"  = pinned {pkg} (pin 1.0.0, installed 1.1.0)"],
                    )
                    for info in (
                        {"version": "1.1.0"},
                        {},
                        {"version": "latest"},
                        {"version": "^1.0.0"},
                        {"version": "1"},
                        {"version": "next"},
                    ):
                        self.assertEqual(self.diff(section, info, pkg), [], info)

    def test_uv_version(self):
        self.install_uv("2026.1.2")
        row = "  = pinned x (pin 2025.1, installed 2026.1.2)"
        self.assertEqual(self.diff("uv", {"version": "2025.1"}), [row])
        self.assertEqual(self.diff("uv", {"source": "x[default,a]==2025.1"}), [row])
        for info in (
            {"version": "2026.01.02"},
            {"source": "x[default]==2026.01.02"},
            {"source": "x==2025.*"},
            {"source": "x[default]"},
            {"source": "x", "version": "2025.1"},
            {},
        ):
            self.assertEqual(self.diff("uv", info), [], info)

    def test_uv_trailing_release_zeros(self):
        for pin, installed, same in (
            ("1.0", "1.0.0", True),
            ("0.0.0.2.0", "0.0.0.2", True),
            ("1", "1.0", True),
            ("1.0rc1", "1.0.0rc1", True),
            ("1.0.post1.dev2", "1.post1.dev2", True),
            ("1.0+a.0", "1.0.0+a.0", True),
            ("1.0", "1.0.1", False),
            ("1.1", "1.10", False),
            ("1", "10", False),
            ("1.0.2", "1.2", False),
            ("1.0", "1.0.0rc1", False),
            ("1.0rc1", "1.0rc10", False),
            ("1.0", "1.0.post0", False),
            ("1.0", "1.0.dev0", False),
            ("1.0+a", "1.0+a.0", False),
        ):
            with self.subTest(pin=pin, installed=installed), tempfile.TemporaryDirectory() as tmp:
                self.root = Path(tmp)
                self.paths["uvToolDir"] = f"{tmp}/uv"
                self.install_uv(installed)
                rows = [] if same else [f"  = pinned x (pin {pin}, installed {installed})"]
                self.assertEqual(self.diff("uv", {"version": pin}), rows)

    def test_distinct_versions_differ(self):
        for pin, installed in (
            ("1.0.0", "1.0.0-0"),
            ("1.0.0-rc", "1.0.0-rc.0"),
            ("1.0.0+a", "1.0.0+b"),
        ):
            self.write("npm/lib/node_modules/x/package.json", {"version": installed})
            self.assertEqual(
                self.diff("npm", {"version": pin}),
                [f"  = pinned x (pin {pin}, installed {installed})"],
            )

    def test_date_versions_are_not_commits(self):
        self.install_uv("20260102")
        for pin in ("20260101", "2026010"):
            self.assertEqual(
                self.diff("uv", {"version": pin}),
                [f"  = pinned x (pin {pin}, installed 20260102)"],
            )

    def test_uv_commit(self):
        self.install_uv("1.0", SHA)
        git = "git+https://h/o/r"
        row = "  = pinned x (pin fedcba9, installed 0123456)"
        self.assertEqual(self.diff("uv", {"source": git, "commit": OTHER}), [row])
        self.assertEqual(self.diff("uv", {"source": f"{git}@{OTHER}"}), [row])
        for info in (
            {"source": git, "commit": SHA},
            {"source": git, "commit": SHA[:7]},
            {"source": f"{git}@v1"},
            {"source": git},
        ):
            self.assertEqual(self.diff("uv", info), [], info)
        self.assertEqual(
            self.diff("uv", {"source": "git+https://h/o/moved", "commit": SHA}),
            ["  = pinned x (pin 0123456, installed 1.0)"],
        )

    def test_go(self):
        with self.go_build("v1.1.0"):
            self.assertEqual(
                self.diff("go", {"version": "v1.0.0"}),
                ["  = pinned x (pin v1.0.0, installed v1.1.0)"],
            )
            self.assertEqual(self.diff("go", {"version": "v1.1.0"}), [])
            self.assertEqual(self.diff("go", {}), [])
            self.assertEqual(
                self.diff("go", {"commit": SHA}),
                ["  = unknown x (pin 0123456, installed version not found)"],
            )
        for version in (
            f"v0.0.0-20260102030405-{SHA[:12]}",
            f"v1.0.1-0.20260102030405-{SHA[:12]}",
            f"v2.0.1-rc.1.0.20260102030405-{SHA[:12]}+incompatible",
        ):
            with self.go_build(version):
                self.assertEqual(self.diff("go", {"commit": SHA}), [])
                self.assertEqual(self.diff("go", {"commit": SHA[:7]}), [])
                self.assertEqual(
                    self.diff("go", {"commit": OTHER}),
                    ["  = pinned x (pin fedcba9, installed 0123456789ab)"],
                )

    def test_go_incompatible(self):
        with self.go_build("v2.0.0+incompatible"):
            for pin in ("v2.0.0", "v2.0.0+incompatible"):
                self.assertEqual(self.diff("go", {"version": pin}), [], pin)
            self.assertEqual(
                self.diff("go", {"version": "v2.0.1"}),
                ["  = pinned x (pin v2.0.1, installed v2.0.0+incompatible)"],
            )

    def test_cargo(self):
        registry = "(registry+https://example.invalid/index)"
        self.cargo_record(f"y 9.0.0 {registry}", f"x 1.1.0 {registry}")
        row = "  = pinned x (pin 1.0.0, installed 1.1.0)"
        self.assertEqual(self.diff("cargo", {"version": "1.0.0"}), [row])
        self.assertEqual(self.diff("cargo", {"version": "1.1.0"}), [])
        self.assertEqual(
            self.diff("cargo", {"source": "x", "version": "1.0.0"}, "key"),
            ["  = pinned key (pin 1.0.0, installed 1.1.0)"],
        )
        git = {"source": "https://h/o/r", "commit": OTHER}
        self.assertEqual(self.diff("cargo", git), ["  = pinned x (pin fedcba9, installed 1.1.0)"])
        self.cargo_record(f"x 1.1.0 (git+https://h/o/r?rev={SHA}#{SHA})")
        row = "pinned {} (pin fedcba9, installed 0123456)"
        self.assertEqual(self.diff("cargo", git), [f"  = {row.format('x')}"])
        self.assertEqual(self.diff("cargo", {**git, "commit": SHA}), [])
        url = "https://h/o/r"
        self.assertEqual(self.diff("cargo", {"commit": OTHER}, url), [f"  = {row.format(url)}"])
        self.assertEqual(self.diff("cargo", {"commit": SHA}, url), [])
        self.cargo_record(
            f"y 1.0.0 (git+{url}?rev={OTHER}#{OTHER})", f"x 1.1.0 (git+{url}?rev={SHA}#{SHA})"
        )
        self.assertEqual(
            self.diff("cargo", {"commit": SHA}, url),
            [f"  = unknown {url} (pin 0123456, installed version not found)"],
        )
        self.assertEqual(self.diff("cargo", {**git, "commit": SHA}), [])

    def test_unreadable_is_unknown(self):
        with mock.patch.dict("os.environ", {"PI_CODING_AGENT_DIR": f"{self.root}/pi"}):
            for section in ("npm", "bun", "pi", "uv", "go", "cargo"):
                pkg = "npm:x" if section == "pi" else "x"
                pin = "v1.0.0" if section == "go" else "1.0.0"
                with self.subTest(section):
                    self.assertEqual(
                        self.diff(section, {"version": pin}, pkg),
                        [f"  = unknown {pkg} (pin {pin}, installed version not found)"],
                    )

    def test_changed_pin_shows_only_the_update(self):
        self.write("npm/lib/node_modules/x/package.json", {"version": "1.0.0"})
        state = {"npm": {"packages": {"x": pkg_state_entry({"version": "1.0.0"})}}}
        self.assertEqual(
            _diff_npm({"x": {"version": "2.0.0"}}, self.paths, state, {}), ["  ~ update x"]
        )

    def test_shown_with_update_and_never_pending(self):
        self.write("npm/lib/node_modules/x/package.json", {"version": "1.1.0"})
        info = {"version": "1.0.0"}
        rows = self.diff("npm", info, update=True)
        self.assertEqual(rows, ["  = pinned x (pin 1.0.0, installed 1.1.0)"])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(_print_sections([("npm", rows)]))
        self.write("state.json", {"npm": {"packages": {"x": pkg_state_entry(info)}}})
        config = {
            "stateFile": f"{self.root}/state.json",
            "paths": self.paths,
            "npm": {"packages": {"x": info}},
        }
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertTrue(show_diff(config, str(self.root), ("npm",)))
        self.assertIn(rows[0], out.getvalue())


if __name__ == "__main__":
    unittest.main()
