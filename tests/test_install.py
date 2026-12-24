"""Tests of the Makefile: building, installing and uninstalling.

Everything happens in a temporary copy of the sources, and is installed below a
temporary directory. The program built here is linked against the real libraries,
so it is only ever inspected, and never run.
"""
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True

from daemon_harness import TESTS  # noqa: E402

ROOT = os.path.dirname(TESTS)
SETTINGS = ("PREFIX", "DESTDIR", "CC", "CURVES", "UNITDIR", "SYSUSERSDIR", "FISHDIR",
            "MAKEFLAGS", "MFLAGS", "MAKELEVEL", "MAKEOVERRIDES")


def installed_below(directory):
    """Every file below a directory, as {path from there: permissions}."""
    files = {}
    for parent, _, names in os.walk(directory):
        for name in names:
            path = os.path.join(parent, name)
            files[os.path.relpath(path, directory)] = stat.S_IMODE(os.lstat(path).st_mode)
    return files


class InstallTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.mkdtemp(prefix="coreliquid-install-")
        cls.addClassCleanup(shutil.rmtree, cls.temp, ignore_errors=True)
        cls.built = os.path.join(cls.temp, "built")
        cls.copy_sources(cls.built)
        cls.make_in(cls.built)

    @staticmethod
    def copy_sources(target):
        os.mkdir(target)
        for name in ("Makefile", "coreliquidctl", "my_msi_driver.service.in", "coreliquid.sysusers"):
            shutil.copy2(os.path.join(ROOT, name), target)
        for name in ("src", "completions"):
            shutil.copytree(os.path.join(ROOT, name), os.path.join(target, name))

    @staticmethod
    def make_in(directory, *args, check=True, path=None):
        # The settings of a surrounding `make test` must not leak in here
        env = {name: value for name, value in os.environ.items() if name not in SETTINGS}
        env["LC_ALL"] = "C"
        if path:
            env["PATH"] = path + os.pathsep + env["PATH"]
        result = subprocess.run(["make", *args], cwd=directory, env=env,
                                capture_output=True, text=True)
        if check and result.returncode != 0:
            raise AssertionError(f"make {' '.join(args)} failed:\n{result.stdout}{result.stderr}")
        return result

    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=self.temp)
        self.dest = os.path.join(self.dir, "dest")

    def make(self, *args, **kwargs):
        return self.make_in(self.built, *args, **kwargs)

    def read(self, *path):
        with open(os.path.join(self.dest, *path)) as f:
            return f.read()

    def test_installs_to_usr_local_by_default(self):
        self.make("install", f"DESTDIR={self.dest}")
        self.assertEqual(installed_below(self.dest), {
            "usr/local/bin/coreliquid": 0o755,
            "usr/local/bin/coreliquidctl": 0o755,
            "usr/local/lib/systemd/system/my_msi_driver.service": 0o644,
            "usr/local/lib/sysusers.d/coreliquid.conf": 0o644,
            "usr/local/share/fish/vendor_completions.d/coreliquidctl.fish": 0o644,
        })

    def test_the_service_starts_the_installed_program(self):
        for prefix in ("/usr/local", "/usr", "/opt/a&b|c"):
            with self.subTest(prefix=prefix):
                self.make("install", f"DESTDIR={self.dest}", f"PREFIX={prefix}")
                unit = self.read(prefix[1:], "lib/systemd/system/my_msi_driver.service")
                self.assertEqual(re.findall("^ExecStart=(.*)$", unit, re.M),
                                 [f"{prefix}/bin/coreliquid -M 5 startd"])
                self.assertNotIn("@", unit)
                self.assertTrue(os.path.exists(self.dest + prefix + "/bin/coreliquid"))

    def test_the_group_is_declared(self):
        self.make("install", f"DESTDIR={self.dest}", "PREFIX=/usr")
        lines = self.read("usr/lib/sysusers.d/coreliquid.conf").splitlines()
        self.assertEqual([line.split() for line in lines if line and line[0] != "#"],
                         [["g", "coreliquid", "-"]])

    def test_uninstall_removes_only_what_was_installed(self):
        others = ("usr/bin/other", "usr/lib/systemd/system/other.service",
                  "var/lib/coreliquid/state")
        for name in others:
            path = os.path.join(self.dest, name)
            os.makedirs(os.path.dirname(path))
            open(path, "w").close()
        self.make("install", f"DESTDIR={self.dest}", "PREFIX=/usr")
        self.make("uninstall", f"DESTDIR={self.dest}", "PREFIX=/usr")
        self.assertEqual(sorted(installed_below(self.dest)), sorted(others))
        # Nothing left to remove is fine too
        self.make("uninstall", f"DESTDIR={self.dest}", "PREFIX=/usr")

    def fake_commands(self, uid, *commands):
        """Commands that only note that they were called, and an `id` with this user ID."""
        directory = os.path.join(self.dir, "bin")
        os.mkdir(directory)
        for name in ("systemd-sysusers", "groupadd"):
            with open(os.path.join(directory, name), "w") as f:
                f.write(f'#!/bin/sh\necho "{name} $*" >> "{self.dir}/calls"\n'
                        f"exit {0 if name in commands else 127}\n")
        with open(os.path.join(directory, "id"), "w") as f:
            f.write(f"#!/bin/sh\necho {uid}\n")
        for name in os.listdir(directory):
            os.chmod(os.path.join(directory, name), 0o755)
        return directory

    def calls(self):
        try:
            with open(os.path.join(self.dir, "calls")) as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def test_root_creates_the_group(self):
        path = self.fake_commands(0, "systemd-sysusers", "groupadd")
        self.make("install", f"PREFIX={self.dest}", path=path)
        self.assertEqual(self.calls(),
                         [f"systemd-sysusers {self.dest}/lib/sysusers.d/coreliquid.conf"])

    def test_root_creates_the_group_without_sysusers(self):
        path = self.fake_commands(0, "groupadd")
        self.make("install", f"PREFIX={self.dest}", path=path)
        self.assertEqual(self.calls()[-1], "groupadd -r -f coreliquid")

    def test_a_group_that_cannot_be_created_is_pointed_out(self):
        path = self.fake_commands(0)
        result = self.make("install", f"PREFIX={self.dest}", path=path)
        self.assertIn("could not be created", result.stderr)

    def test_no_group_is_created_for_a_package_or_by_a_user(self):
        path = self.fake_commands(0, "systemd-sysusers", "groupadd")
        self.make("install", f"DESTDIR={self.dest}", path=path)
        shutil.rmtree(path)
        path = self.fake_commands(1000, "systemd-sysusers", "groupadd")
        self.make("install", f"PREFIX={self.dest}", path=path)
        self.assertEqual(self.calls(), [])

    def test_installing_never_compiles(self):
        # `sudo make install` would otherwise build as root, and with other settings
        tree = os.path.join(self.dir, "tree")
        self.copy_sources(tree)
        result = self.make_in(tree, "install", f"DESTDIR={self.dest}", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("run 'make' first", result.stderr)
        self.assertEqual(installed_below(self.dest), {})

    def test_build_settings_are_honoured(self):
        tree = os.path.join(self.dir, "tree")
        self.copy_sources(tree)
        compiler = os.path.join(self.dir, "compiler")
        with open(compiler, "w") as f:
            f.write(f'#!/bin/sh\necho "$*" >> "{self.dir}/calls"\nexec cc "$@"\n')
        os.chmod(compiler, 0o755)

        self.make_in(tree, f"CC={compiler}", "CFLAGS=-O1 -DMINE", "LDFLAGS=-Wl,-O1")
        command = self.calls()[0].split()
        for flag in ("-O1", "-DMINE", "-Wl,-O1", "-Wall", "-Wextra"):
            self.assertIn(flag, command)
        self.assertNotIn("-DENABLE_CURVES", command)

        # Turning curves on has to rebuild, and a second time must not
        for _ in range(2):
            self.make_in(tree, f"CC={compiler}", "CURVES=1")
        self.assertEqual(len(self.calls()), 2)
        self.assertIn("-DENABLE_CURVES", self.calls()[1].split())


class PackageTest(unittest.TestCase):
    def test_the_package_has_the_version_of_the_driver(self):
        def find(pattern, *path):
            with open(os.path.join(ROOT, *path)) as f:
                return re.search(pattern, f.read(), re.M).group(1)

        self.assertEqual(find(r"^pkgver=(.*)$", "packaging", "arch", "PKGBUILD"),
                         find(r'^#define DRIVER_VERSION "(.*)"$', "src", "my_msi_driver.c"))


if __name__ == "__main__":
    unittest.main()
