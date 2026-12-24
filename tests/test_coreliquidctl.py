"""Tests of coreliquidctl against the real daemon, see daemon_harness.py."""
import os
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True

from daemon_harness import TESTS, Daemon, wait_until  # noqa: E402

PROFILE = "PROFILE night {0} {0} {0}".format("30:60,40:70,50:75,60:85,70:100,75:100,80:100")


class CoreliquidctlTest(unittest.TestCase):
    def setUp(self):
        self.daemon = Daemon(self, curves=True)
        self.daemon.start("-M", "1")

    def run_ctl(self, *args):
        return subprocess.run([os.path.join(TESTS, "..", "coreliquidctl"), *args],
                              env={**os.environ, "CORELIQUID_SOCK": self.daemon.socket_path},
                              capture_output=True, text=True)

    def test_status_of_a_built_in_mode(self):
        self.assertEqual(self.run_ctl().stdout, "mode: balance (1)\ntemp: 45 C\n")

    def test_status_shows_the_custom_profile(self):
        self.assertEqual(self.run_ctl("raw", PROFILE).stdout, "OK\n")
        self.assertEqual(self.run_ctl("status").stdout,
                         "mode: customize (3)\nprofile: night\ntemp: 45 C\n")

    def test_switching_shows_the_new_mode(self):
        result = self.run_ctl("game")
        self.assertEqual(result.stdout, "mode: game (2)\ntemp: 45 C\n")
        self.assertEqual((result.returncode, result.stderr), (0, ""))

    def test_an_unsaved_change_is_pointed_out(self):
        self.daemon.block_saving()
        result = self.run_ctl("game")
        self.assertEqual(result.returncode, 0)
        self.assertIn("mode: game (2)", result.stdout)
        self.assertIn("could not be saved", result.stderr)

    def test_a_disconnected_cooler_is_pointed_out(self):
        self.daemon.unplug()
        wait_until(lambda: "aio=0" in self.daemon.ask("STATUS"))
        result = self.run_ctl("status")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout,
                         "mode: balance (1)\ntemp: 45 C\n"
                         "cooler: not connected, check its USB cable (the daemon keeps retrying)\n")

    def test_a_failed_sensor_is_pointed_out(self):
        self.daemon.set_temperature(None)
        wait_until(lambda: "sensor=0" in self.daemon.ask("STATUS"))
        result = self.run_ctl("status")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout,
                         "mode: balance (1)\ntemp: unknown\n"
                         "sensor: cannot read the CPU temperature, so the cooler is run as if the "
                         "CPU were hot (the daemon keeps retrying)\n")

    def test_a_refusal_is_an_error(self):
        self.daemon.fail_writes()
        result = self.run_ctl("game")
        self.assertEqual(result.returncode, 1)
        self.assertEqual((result.stdout, result.stderr),
                         ("", "coreliquidctl: cooler not connected\n"))


if __name__ == "__main__":
    unittest.main()
