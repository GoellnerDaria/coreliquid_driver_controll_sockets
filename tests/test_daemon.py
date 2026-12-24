"""Tests of the daemon over its control socket, see daemon_harness.py.

    python3 -m unittest discover -s tests

They need gcc and the hidapi and libsensors headers, but no cooler.
"""
import os
import re
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True

from daemon_harness import (ANY_REPORT, CPU_REPORT, CYCLE_MS, DUTY_REPORT,  # noqa: E402
                            RETRY_MS, SENSOR_RETRY_MS, SPEED_REPORT, TEMP_REPORT, WAKE_RETRY_MS,
                            Daemon, build, wait_until)

RADIATOR = "30:25,40:35,50:45,60:60,70:75,75:85,80:100"
WATERBLOCK = "31:30,41:40,51:50,61:60,71:75,76:85,81:100"
PUMP = "32:60,42:70,52:75,62:85,72:100,77:100,82:100"
UUID = "3f2b8c1e-9d4a-4f6b-8e7c-0123456789ab"
NIGHT = f"PROFILE {UUID} {RADIATOR} {WATERBLOCK} {PUMP}"
OTHER = f"PROFILE other {WATERBLOCK} {RADIATOR} {PUMP}"


def block(mode, *values):
    return bytes([mode, *values])


# The two reports of NIGHT: three radiator fans, waterblock fan, pump
NIGHT_DUTIES = (bytes([0xD0, 0x40]) + block(3, 25, 35, 45, 60, 75, 85, 100) * 3 +
                block(3, 30, 40, 50, 60, 75, 85, 100) +
                block(3, 60, 70, 75, 85, 100, 100, 100)).ljust(65, b"\0")
NIGHT_TEMPS = (bytes([0xD0, 0x41]) + block(3, 30, 40, 50, 60, 70, 75, 80) * 3 +
               block(3, 31, 41, 51, 61, 71, 76, 81) +
               block(3, 32, 42, 52, 62, 72, 77, 82)).ljust(65, b"\0")


def modes_sent(daemon):
    """The mode byte of every accepted mode or duty report."""
    return [report[2] for report in daemon.reports(DUTY_REPORT)]


def temperatures_sent(daemon):
    """Every CPU temperature the cooler was told."""
    return [report[4] | report[5] << 8 for report in daemon.reports(CPU_REPORT)]


def without_repeats(values):
    return [value for i, value in enumerate(values) if i == 0 or value != values[i - 1]]


class DaemonTest(unittest.TestCase):
    curves = True

    def daemon(self, *args, **kwargs):
        daemon = Daemon(self, curves=kwargs.pop("curves", self.curves))
        daemon.start(*(args or ("-M", "1")))
        return daemon

    def snapshot(self, daemon):
        """Everything a refused request must leave alone."""
        try:
            stat = os.stat(daemon.state_path)
            file = (stat.st_ino, stat.st_mtime_ns, daemon.saved_state())
        except FileNotFoundError:
            file = None
        status = re.sub(r" temp=\d+", "", daemon.ask("STATUS"))
        return status, daemon.ask("GETPROFILE"), file, daemon.attempts(DUTY_REPORT)


class HarnessTest(DaemonTest):
    def test_the_binary_is_not_linked_with_the_real_libraries(self):
        for curves in (False, True):
            libraries = subprocess.run(["ldd", build(curves)], capture_output=True, text=True,
                                       check=True).stdout
            self.assertNotIn("hidapi", libraries)
            self.assertNotIn("sensors", libraries)

    def test_temperature_and_speeds_follow_the_simulation(self):
        daemon = self.daemon()
        self.assertEqual(daemon.ask("STATUS"), "OK mode=1 temp=45 aio=1 sensor=1")
        daemon.set_temperature(61)
        daemon.set_speeds(1180, 0, 0, 589, 1694)
        daemon.wait_cycles()
        self.assertEqual(daemon.ask("STATUS"),
                         "OK mode=1 temp=61 aio=1 sensor=1 pump=1694 fan1=1180 fan2=0 fan3=0 "
                         "wbfan=589")
        self.assertEqual(daemon.reports(CPU_REPORT)[-1][4], 61)


class VersionTest(DaemonTest):
    def test_the_version_is_shown_without_touching_the_cooler(self):
        daemon = Daemon(self)
        self.assertEqual(daemon.spawn("--version", "startd").wait(5), 0)
        self.assertRegex(daemon.log(), r"^coreliquid \d+\.\d+\.\d+ \(protocol 4\)\n$")
        self.assertEqual(daemon.openings(), [])


class ProfileTest(DaemonTest):
    def test_applies_all_three_curves(self):
        daemon = self.daemon()
        self.assertEqual(daemon.ask(NIGHT), "OK")
        self.assertEqual(daemon.reports(DUTY_REPORT)[-1], NIGHT_DUTIES)
        self.assertEqual(daemon.reports(TEMP_REPORT)[-1], NIGHT_TEMPS)

    def test_the_cooler_gets_a_temperature_with_the_curves(self):
        daemon = self.daemon()
        daemon.ask(NIGHT)
        kinds = [report[1] for report in daemon.reports()]
        at = len(kinds) - 1 - kinds[::-1].index(TEMP_REPORT)
        self.assertEqual(kinds[at - 1:at + 2], [DUTY_REPORT, TEMP_REPORT, CPU_REPORT])

    def test_status_names_the_active_profile(self):
        daemon = self.daemon()
        daemon.ask(NIGHT)
        self.assertEqual(daemon.ask("STATUS"), f"OK mode=3 temp=45 aio=1 sensor=1 profile={UUID}")
        daemon.ask("MODE 2")
        self.assertEqual(daemon.ask("STATUS"), "OK mode=2 temp=45 aio=1 sensor=1")

    def test_getprofile_returns_what_was_sent(self):
        daemon = self.daemon()
        self.assertEqual(daemon.ask("GETPROFILE"), "ERR no profile configured")
        daemon.ask(NIGHT)
        expected = f"OK id={UUID} radiator={RADIATOR} waterblock={WATERBLOCK} pump={PUMP}"
        self.assertEqual(daemon.ask("GETPROFILE"), expected)
        daemon.ask("MODE 2")
        self.assertEqual(daemon.ask("GETPROFILE"), expected)

    def test_accepts_every_id_character_and_length(self):
        daemon = self.daemon()
        for profile_id in ("a", "AZaz09_-", "x" * 36):
            self.assertEqual(daemon.ask(f"PROFILE {profile_id} {RADIATOR} {RADIATOR} {PUMP}"), "OK")
            self.assertIn(f" profile={profile_id}", daemon.ask("STATUS"))

    def test_longest_request_and_answers_fit(self):
        daemon = self.daemon()
        longest = ",".join(f"{temp}:100" for temp in range(79, 86))
        request = f"PROFILE {'x' * 36} {longest} {longest} {longest}"
        self.assertEqual(daemon.ask(request), "OK")
        daemon.set_speeds(65535, 65535, 65535, 65535, 65535)
        daemon.set_temperature(100)
        daemon.wait_cycles()
        self.assertEqual(
            daemon.ask("GETPROFILE"),
            f"OK id={'x' * 36} radiator={longest} waterblock={longest} pump={longest}")
        self.assertEqual(daemon.ask("STATUS"),
                         f"OK mode=3 temp=100 aio=1 sensor=1 profile={'x' * 36} pump=65535 "
                         "fan1=65535 fan2=65535 fan3=65535 wbfan=65535")
        self.assertLess(len(daemon.ask("GETPROFILE")) + 1, 256)
        daemon.restart("-M", "1")
        self.assertIn("mode=3", daemon.ask("STATUS"))

    def test_an_invalid_part_changes_nothing(self):
        steep = "30:25,40:35,50:45,60:60,70:75,75:85"        # one point short
        bad_curves = {
            "too few points": steep,
            "too many points": RADIATOR + ",85:100",
            "trailing comma": RADIATOR + ",",
            "empty point": steep + ",",
            "junk after a point": steep + ",80:100x",
            "junk between": "30:25;40:35,50:45,60:60,70:75,75:85,80:100",
            "sign": "30:+25,40:35,50:45,60:60,70:75,75:85,80:100",
            "negative": "-5:25,40:35,50:45,60:60,70:75,75:85,80:100",
            "not ascending": "30:25,30:35,50:45,60:60,70:75,75:85,80:100",
            "too slow for a fan": "30:19,40:35,50:45,60:60,70:75,75:85,80:100",
            "above 100 percent": "30:25,40:101,50:45,60:60,70:75,75:85,80:100",
            "never at full speed": steep + ",80:99",
            "full speed too late": steep + ",86:100",
            # 2^32 + 25 would wrap around to a valid 25
            "duty overflow": "30:4294967321,40:35,50:45,60:60,70:75,75:85,80:100",
            "temperature overflow": "4294967326:25,40:35,50:45,60:60,70:75,75:85,80:100",
        }
        requests = {}
        for name, curve in bad_curves.items():
            requests[f"radiator {name}"] = f"PROFILE x {curve} {RADIATOR} {PUMP}"
            requests[f"waterblock {name}"] = f"PROFILE x {RADIATOR} {curve} {PUMP}"
            requests[f"pump {name}"] = f"PROFILE x {RADIATOR} {RADIATOR} {curve}"
        requests.update({
            "pump too slow": f"PROFILE x {RADIATOR} {RADIATOR} {PUMP.replace(':60', ':59')}",
            "no arguments": "PROFILE",
            "only an id": "PROFILE x",
            "missing curve": f"PROFILE x {RADIATOR} {PUMP}",
            "missing id": f"PROFILE {RADIATOR} {RADIATOR} {PUMP}",
            "extra curve": f"PROFILE x {RADIATOR} {RADIATOR} {PUMP} {PUMP}",
            "trailing space": f"PROFILE x {RADIATOR} {RADIATOR} {PUMP} ",
            "double space": f"PROFILE x  {RADIATOR} {RADIATOR} {PUMP}",
            "tab": f"PROFILE x\t{RADIATOR} {RADIATOR} {PUMP}",
            "id too long": f"PROFILE {'x' * 37} {RADIATOR} {RADIATOR} {PUMP}",
            "id with a slash": f"PROFILE a/b {RADIATOR} {RADIATOR} {PUMP}",
            "id with an equals sign": f"PROFILE a=b {RADIATOR} {RADIATOR} {PUMP}",
            "id outside ascii": f"PROFILE é {RADIATOR} {RADIATOR} {PUMP}",
        })
        for start in ([], [NIGHT]):
            daemon = self.daemon()
            for request in start:
                self.assertEqual(daemon.ask(request), "OK")
            before = self.snapshot(daemon)
            for name, request in requests.items():
                with self.subTest(name, start=len(start)):
                    self.assertRegex(daemon.ask(request), "^ERR bad ")
            self.assertEqual(self.snapshot(daemon), before)

    def test_the_refusal_names_the_curve_and_the_reason(self):
        daemon = self.daemon()
        slow = PUMP.replace(":60", ":59")
        self.assertEqual(daemon.ask(f"PROFILE x {RADIATOR} {RADIATOR} {slow}"),
                         "ERR bad pump curve duty below minimum")
        self.assertEqual(daemon.ask(f"PROFILE a.b {RADIATOR} {RADIATOR} {PUMP}"), "ERR bad id")


class RemovedCommandsTest(DaemonTest):
    def test_the_old_curve_commands_are_gone(self):
        daemon = self.daemon()
        daemon.ask(NIGHT)
        daemon.ask("MODE 1")
        before = self.snapshot(daemon)
        self.assertEqual(daemon.ask("CURVE 4 " + PUMP.replace(",", " ")), "ERR unknown command")
        self.assertEqual(daemon.ask("GETCURVE 4"), "ERR unknown command")
        self.assertEqual(daemon.ask("MODE 3"), "ERR unsupported mode 3")
        self.assertEqual(self.snapshot(daemon), before)

    def test_caps_reports_protocol_4(self):
        self.assertEqual(self.daemon().ask("CAPS"),
                         "OK version=4 modes=0,1,2,4,5 persist=1 curves=1 rpm=0")


class WithoutCurvesTest(DaemonTest):
    curves = False

    def test_profiles_are_unsupported(self):
        daemon = self.daemon()
        self.assertEqual(daemon.ask(NIGHT), "ERR curves unsupported")
        self.assertEqual(daemon.ask("PROFILE nonsense"), "ERR curves unsupported")
        self.assertEqual(daemon.ask("GETPROFILE"), "ERR curves unsupported")
        self.assertEqual(daemon.ask("MODE 3"), "ERR unsupported mode 3")
        self.assertEqual(daemon.ask("CAPS"),
                         "OK version=4 modes=0,1,2,4,5 persist=1 curves=0 rpm=0")

    def test_a_saved_profile_falls_back_to_the_last_built_in_mode(self):
        with_curves = self.daemon(curves=True)
        with_curves.ask("MODE 2")
        with_curves.ask(NIGHT)
        with_curves.stop()

        daemon = Daemon(self, curves=False)
        daemon.write_state(with_curves.saved_state())
        daemon.start("-M", "1")
        self.assertEqual(daemon.ask("STATUS"), "OK mode=2 temp=45 aio=1 sensor=1")
        self.assertNotIn(3, modes_sent(daemon))

        # The journal says why, once, and the profile is there for a build with curves
        self.assertEqual(daemon.saved_state(), with_curves.saved_state())
        daemon.reload()
        daemon.wait_cycles()
        lines = [line for line in daemon.log().splitlines() if "custom profile" in line]
        self.assertEqual(len(lines), 1, daemon.log())
        self.assertIn(UUID, lines[0])
        self.assertIn("built without custom curves", lines[0])
        self.assertIn("mode 2", lines[0])

    def test_nothing_is_said_about_a_profile_that_was_not_active(self):
        with_curves = self.daemon(curves=True)
        with_curves.ask(NIGHT)
        with_curves.ask("MODE 2")
        with_curves.stop()

        daemon = Daemon(self, curves=False)
        daemon.write_state(with_curves.saved_state())
        daemon.start("-M", "1")
        self.assertNotIn("custom profile", daemon.log())


class StableReasonTest(DaemonTest):
    """The reasons that clients may compare with, listed in the README and interface.md."""

    def test_cooler_not_connected(self):
        daemon = self.daemon()
        daemon.unplug()
        for request in (NIGHT, "MODE 2"):
            self.assertEqual(daemon.ask(request), "ERR cooler not connected")

    def test_curves_unsupported(self):
        daemon = self.daemon(curves=False)
        for request in (NIGHT, "GETPROFILE"):
            self.assertEqual(daemon.ask(request), "ERR curves unsupported")


class RequestTest(DaemonTest):
    def test_modes(self):
        daemon = self.daemon()
        for mode in (0, 1, 2, 4, 5):
            self.assertEqual(daemon.ask(f"MODE {mode}"), "OK")
            self.assertIn(f"mode={mode} ", daemon.ask("STATUS"))
            self.assertEqual(modes_sent(daemon)[-1], mode)

    def test_bad_modes_change_nothing(self):
        daemon = self.daemon()
        daemon.ask("MODE 2")
        before = self.snapshot(daemon)
        for request, answer in {
            "MODE 3": "ERR unsupported mode 3",
            "MODE 9": "ERR unsupported mode 9",
            "MODE 10": "ERR unsupported mode 10",
            "MODE 4294967296": "ERR bad mode",      # would wrap around to 0
            "MODE -1": "ERR bad mode",
            "MODE 1 please": "ERR bad mode",
            "MODE 1x": "ERR bad mode",
            "MODE 1 ": "ERR bad mode",
            "MODE  1": "ERR bad mode",
            "MODE ": "ERR bad mode",
            "MODE": "ERR unknown command",
            "MODE1": "ERR unknown command",
            "mode 1": "ERR unknown command",
            " MODE 1": "ERR unknown command",
            "STATUS now": "ERR unknown command",
            "GETPROFILE x": "ERR unknown command",
            "": "ERR unknown command",
        }.items():
            with self.subTest(request):
                self.assertEqual(daemon.ask(request), answer)
        self.assertEqual(self.snapshot(daemon), before)

    def test_a_request_may_arrive_in_pieces(self):
        daemon = self.daemon()
        self.assertEqual(daemon.ask_raw(b"PROF", NIGHT[4:100].encode(), NIGHT[100:].encode(),
                                        b"\n"), "OK")
        self.assertIn(f"profile={UUID}", daemon.ask("STATUS"))

    def test_carriage_return_and_later_lines_are_ignored(self):
        daemon = self.daemon()
        self.assertEqual(daemon.ask_raw(b"MODE 2\r\nMODE 0\n"), "OK")
        self.assertIn("mode=2 ", daemon.ask("STATUS"))

    def test_a_cut_off_request_is_not_executed(self):
        daemon = self.daemon()
        before = self.snapshot(daemon)
        for hang_up in (True, False):
            with self.subTest(hang_up=hang_up):
                self.assertEqual(daemon.ask_raw(b"MODE 2", hang_up=hang_up),
                                 "ERR incomplete request")
                self.assertEqual(daemon.ask_raw(NIGHT.encode(), hang_up=hang_up),
                                 "ERR incomplete request")
        self.assertEqual(self.snapshot(daemon), before)

    def test_an_overlong_request_is_not_executed(self):
        daemon = self.daemon()
        before = self.snapshot(daemon)
        for request in (b"MODE 2" + b" " * 300, b"MODE 2" + b"\0" * 300, b"x" * 100000,
                        b"x" * 255 + b"MODE 2"):
            self.assertEqual(daemon.ask_raw(request + b"\n"), "ERR request too long")
        self.assertEqual(daemon.ask_raw(b"x" * 254 + b"\n"), "ERR unknown command")
        self.assertEqual(daemon.ask_raw(b"x" * 255 + b"\n"), "ERR request too long")
        self.assertEqual(self.snapshot(daemon), before)

    def test_a_zero_byte_does_not_end_a_request(self):
        daemon = self.daemon()
        self.assertEqual(daemon.ask_raw(b"MODE 2\0junk\n"), "ERR unknown command")
        self.assertIn("mode=1 ", daemon.ask("STATUS"))

    def test_a_dripping_client_does_not_stall_the_daemon(self):
        daemon = self.daemon()
        with daemon.connect() as slow:
            started = time.monotonic()
            answer = None
            while answer is None and time.monotonic() - started < 3:
                try:
                    slow.sendall(b"x")
                except (BrokenPipeError, ConnectionResetError):
                    break
                time.sleep(0.05)
            self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(daemon.ask("PING"), "OK")


class SavedStateTest(DaemonTest):
    def test_a_profile_survives_a_restart(self):
        daemon = self.daemon()
        daemon.ask(NIGHT)
        profile = daemon.ask("GETPROFILE")
        daemon.restart("-M", "1")
        self.assertEqual(daemon.ask("STATUS"), f"OK mode=3 temp=45 aio=1 sensor=1 profile={UUID}")
        self.assertEqual(daemon.ask("GETPROFILE"), profile)
        self.assertEqual(daemon.reports(DUTY_REPORT)[-1], NIGHT_DUTIES)
        self.assertEqual(daemon.reports(TEMP_REPORT)[-1], NIGHT_TEMPS)

    def test_a_mode_survives_a_restart_and_keeps_the_profile(self):
        daemon = self.daemon()
        daemon.ask(NIGHT)
        profile = daemon.ask("GETPROFILE")
        daemon.ask("MODE 0")
        daemon.restart("-M", "1")
        self.assertIn("mode=0 ", daemon.ask("STATUS"))
        self.assertEqual(daemon.ask("GETPROFILE"), profile)

    def test_everything_is_in_one_file(self):
        daemon = self.daemon()
        daemon.ask("MODE 2")
        daemon.ask(NIGHT)
        self.assertEqual(os.listdir(os.path.dirname(daemon.state_path)), ["state"])
        self.assertEqual(daemon.saved_state(),
                         f"mode=3\nbuiltin=2\nprofile={UUID} {RADIATOR} {WATERBLOCK} {PUMP}\n")

    def test_the_last_built_in_mode_is_only_one_the_user_chose(self):
        daemon = self.daemon("-M", "1")
        daemon.ask(NIGHT)
        self.assertIn("\nbuiltin=-1\n", daemon.saved_state())

    def test_the_file_is_only_written_on_change(self):
        daemon = self.daemon()
        self.assertIsNone(daemon.saved_state())
        for request in ("MODE 2", NIGHT):
            self.assertEqual(daemon.ask(request), "OK")
            before = os.stat(daemon.state_path)
            self.assertEqual(daemon.ask(request), "OK")
            daemon.restart("-M", "1")
            self.assertEqual(daemon.ask(request), "OK")
            after = os.stat(daemon.state_path)
            self.assertEqual((after.st_ino, after.st_mtime_ns), (before.st_ino, before.st_mtime_ns))

    def test_a_damaged_file_falls_back_to_the_default(self):
        profile = f"profile={UUID} {RADIATOR} {WATERBLOCK} {PUMP}"
        good = f"mode=3\nbuiltin=2\n{profile}\n"
        damaged = {
            "empty": "",
            "binary": b"\xff\0\x01",
            "cut off in the profile": good[:-20],
            "cut off after the modes": "mode=2\nbuiltin=2\n",
            "missing newline": good[:-1],
            "trailing junk": good + "x",
            "trailing zero byte": good.encode() + b"\0",
            "bad mode": good.replace("mode=3", "mode=7"),
            "bad last mode": good.replace("builtin=2", "builtin=3"),
            "junk after the mode": good.replace("mode=3", "mode=3 "),
            "custom mode without a profile": "mode=3\nbuiltin=2\nprofile=\n",
            "slow pump": good.replace("32:60", "32:10"),
            "bad profile that isn't active": good.replace("mode=3", "mode=2")
                                                 .replace("32:60", "32:10"),
            "huge": good + "x" * 100000,
        }
        for name, content in damaged.items():
            with self.subTest(name):
                daemon = Daemon(self, curves=True)
                daemon.write_state(content)
                daemon.start("-M", "4")
                self.assertEqual(daemon.ask("STATUS"), "OK mode=4 temp=45 aio=1 sensor=1")
                self.assertEqual(daemon.ask("GETPROFILE"), "ERR no profile configured")
                self.assertIn("Ignoring damaged", daemon.log())
                self.assertEqual(daemon.ask("MODE 4"), "OK")
                self.assertEqual(daemon.saved_state(), "mode=4\nbuiltin=4\nprofile=\n")

    def test_the_old_files_are_ignored(self):
        daemon = Daemon(self, curves=True)
        os.mkdir(os.path.dirname(daemon.state_path))
        with open(os.path.join(os.path.dirname(daemon.state_path), "mode"), "w") as f:
            f.write("0\n")
        daemon.start("-M", "4")
        self.assertIn("mode=4 ", daemon.ask("STATUS"))

    def test_an_unsaved_change_is_active_and_says_so(self):
        daemon = self.daemon()
        daemon.ask("MODE 2")
        saved = daemon.saved_state()
        daemon.block_saving()
        self.assertEqual(daemon.ask("MODE 0"), "OK saved=0")
        self.assertIn("mode=0 ", daemon.ask("STATUS"))
        self.assertEqual(daemon.ask(NIGHT), "OK saved=0")
        self.assertIn(f"profile={UUID}", daemon.ask("STATUS"))
        self.assertEqual(daemon.reports(DUTY_REPORT)[-1], NIGHT_DUTIES)
        self.assertEqual(daemon.saved_state(), saved)

        # Asking again saves it, even though nothing changed since
        daemon.allow_saving()
        self.assertEqual(daemon.ask(NIGHT), "OK")
        self.assertIn(UUID, daemon.saved_state())


class ReloadTest(DaemonTest):
    def test_reload_applies_what_the_file_holds(self):
        daemon = self.daemon()
        daemon.ask(OTHER)
        daemon.write_state(f"mode=3\nbuiltin=2\nprofile={UUID} {RADIATOR} {WATERBLOCK} {PUMP}\n")
        daemon.reload()
        wait_until(lambda: f"profile={UUID}" in daemon.ask("STATUS"))
        self.assertEqual(daemon.reports(DUTY_REPORT)[-1], NIGHT_DUTIES)

        daemon.write_state("mode=0\nbuiltin=0\nprofile=\n")
        daemon.reload()
        wait_until(lambda: "mode=0 " in daemon.ask("STATUS"))
        self.assertEqual(modes_sent(daemon)[-1], 0)

    def test_reload_without_a_change_leaves_the_cooler_alone(self):
        daemon = self.daemon()
        daemon.ask(NIGHT)
        before = daemon.attempts(DUTY_REPORT)
        daemon.reload()
        daemon.wait_cycles()
        self.assertEqual(daemon.attempts(DUTY_REPORT), before)

    def test_reload_with_a_damaged_file_keeps_what_is_running(self):
        daemon = self.daemon()
        daemon.ask(NIGHT)
        daemon.write_state("mode=")
        daemon.reload()
        wait_until(lambda: "Ignoring damaged" in daemon.log())
        self.assertIn(f"profile={UUID}", daemon.ask("STATUS"))
        # The file no longer holds the choice, so making it again saves it
        self.assertEqual(daemon.ask(NIGHT), "OK")
        self.assertIn(UUID, daemon.saved_state())


class CoolerFailureTest(DaemonTest):
    def test_a_change_that_cannot_be_written_is_refused(self):
        for start in ("MODE 2", OTHER):
            daemon = self.daemon()
            daemon.ask(start)
            status, profile, file, _ = self.snapshot(daemon)
            daemon.fail_writes()
            for request in ("MODE 0", NIGHT):
                self.assertEqual(daemon.ask(request), "ERR cooler not connected")
            self.assertEqual(self.snapshot(daemon)[:3],
                             (status.replace("aio=1", "aio=0"), profile, file))

    def test_an_unplugged_cooler_refuses_changes(self):
        daemon = self.daemon()
        daemon.unplug()
        self.assertEqual(daemon.ask("MODE 2"), "ERR cooler not connected")
        self.assertIn("mode=1 ", daemon.ask("STATUS"))
        self.assertIsNone(daemon.saved_state())

    def test_a_half_written_change_is_undone(self):
        for report in (TEMP_REPORT, CPU_REPORT):
            with self.subTest(f"{report:x}"):
                daemon = self.daemon()
                daemon.ask(OTHER)
                duties = daemon.reports(DUTY_REPORT)[-1]
                temps = daemon.reports(TEMP_REPORT)[-1]
                # A periodic temperature may use up the failure first
                for _ in range(20):
                    daemon.fail_writes(report, count=1)
                    if daemon.ask(NIGHT) != "OK":
                        break
                    daemon.ask(OTHER)
                else:
                    self.fail("the write never failed")
                self.assertIn(NIGHT_DUTIES, daemon.reports(DUTY_REPORT))
                wait_until(lambda: "aio=1" in daemon.ask("STATUS"))
                self.assertEqual(daemon.reports(DUTY_REPORT)[-1], duties)
                self.assertEqual(daemon.reports(TEMP_REPORT)[-1], temps)
                self.assertIn("profile=other", daemon.ask("STATUS"))

    def test_undoing_does_not_wait_for_the_next_retry(self):
        daemon = self.daemon()
        daemon.ask(OTHER)
        duties = daemon.reports(DUTY_REPORT)[-1]
        time.sleep(RETRY_MS / 1000)     # long since the last attempt to open the cooler
        daemon.fail_writes(TEMP_REPORT, count=1)
        self.assertEqual(daemon.ask(NIGHT), "ERR cooler not connected")
        self.assertEqual(daemon.reports(DUTY_REPORT)[-1], duties)
        self.assertIn("aio=1 sensor=1 profile=other", daemon.ask("STATUS"))

    def test_setting_a_mode_once_reports_failure(self):
        daemon = Daemon(self)
        self.assertEqual(daemon.spawn("-M", "2").wait(5), 0)
        self.assertEqual(modes_sent(daemon), [2])
        daemon.fail_writes()
        self.assertEqual(daemon.spawn("-M", "2").wait(5), 1)
        daemon.accept_writes()
        daemon.unplug()
        self.assertEqual(daemon.spawn("-M", "2").wait(5), 1)
        self.assertIn("Is it plugged in", daemon.log())
        self.assertEqual(daemon.open_handles(), 0)


class ReconnectTest(DaemonTest):
    def wait_for_aio(self, daemon, value):
        return wait_until(lambda: f"aio={value}" in daemon.ask("STATUS") and daemon.ask("STATUS"),
                          f"aio never became {value}")

    def test_a_failed_write_of_any_kind_is_noticed(self):
        for report in (CPU_REPORT, SPEED_REPORT):
            with self.subTest(f"{report:x}"):
                daemon = self.daemon()
                daemon.fail_writes(report)
                self.wait_for_aio(daemon, 0)

    def test_replugging_restores_the_choice(self):
        for request, duties in ((NIGHT, NIGHT_DUTIES), ("MODE 2", None)):
            with self.subTest(request[:7]):
                daemon = self.daemon()
                daemon.ask(request)
                before = daemon.ask("STATUS")
                duties = duties or daemon.reports(DUTY_REPORT)[-1]
                daemon.unplug()
                self.assertEqual(self.wait_for_aio(daemon, 0), before.replace("aio=1", "aio=0"))
                sent = len(daemon.reports(DUTY_REPORT))
                daemon.plug_in()
                self.assertEqual(self.wait_for_aio(daemon, 1), before)
                self.assertEqual(daemon.reports(DUTY_REPORT)[sent:], [duties])

    def test_starts_without_a_cooler(self):
        daemon = Daemon(self, curves=True)
        daemon.unplug()
        daemon.write_state(f"mode=3\nbuiltin=2\nprofile={UUID} {RADIATOR} {WATERBLOCK} {PUMP}\n")
        daemon.start("-M", "1")
        self.assertIn("mode=3 ", self.wait_for_aio(daemon, 0))
        daemon.plug_in()
        self.wait_for_aio(daemon, 1)
        self.assertEqual(daemon.reports(DUTY_REPORT), [NIGHT_DUTIES])

    def test_changes_are_refused_and_forgotten_while_disconnected(self):
        daemon = self.daemon()
        daemon.ask("MODE 2")
        daemon.unplug()
        self.wait_for_aio(daemon, 0)
        before = self.snapshot(daemon)
        for request in ("MODE 0", NIGHT):
            self.assertEqual(daemon.ask(request), "ERR cooler not connected")
        self.assertEqual(self.snapshot(daemon), before)
        # An invalid request is still told what is wrong with it
        self.assertEqual(daemon.ask("MODE 3"), "ERR unsupported mode 3")
        daemon.plug_in()
        self.assertIn("mode=2 ", self.wait_for_aio(daemon, 1))
        self.assertEqual(modes_sent(daemon)[-1], 2)
        self.assertEqual(daemon.ask("MODE 0"), "OK")

    def test_the_temperature_is_still_read_but_no_speeds_are_reported(self):
        daemon = self.daemon()
        daemon.set_speeds(1180, 0, 0, 589, 1694)
        daemon.wait_cycles()
        self.assertIn("pump=1694", daemon.ask("STATUS"))
        daemon.unplug()
        self.wait_for_aio(daemon, 0)
        daemon.set_temperature(63)
        daemon.wait_cycles()
        self.assertEqual(daemon.ask("STATUS"), "OK mode=1 temp=63 aio=0 sensor=1")
        self.assertIn("rpm=0", daemon.ask("CAPS"))
        daemon.plug_in()
        self.assertIn("pump=1694", self.wait_for_aio(daemon, 1))

    def test_a_cooler_that_refuses_writes_is_never_called_connected(self):
        for report in (ANY_REPORT, DUTY_REPORT, TEMP_REPORT, CPU_REPORT, SPEED_REPORT):
            with self.subTest(f"{report:x}"):
                daemon = self.daemon()
                daemon.fail_writes(report)
                if report != SPEED_REPORT:      # which a change doesn't send
                    self.assertEqual(daemon.ask(NIGHT), "ERR cooler not connected")
                self.wait_for_aio(daemon, 0)
                tries = len(daemon.openings())
                while len(daemon.openings()) < tries + 3:
                    self.assertIn("aio=0", daemon.ask("STATUS"))
                self.assertLessEqual(daemon.open_handles(), 1)
                daemon.accept_writes()
                self.wait_for_aio(daemon, 1)

    def test_retries_keep_their_pace_and_stay_quiet(self):
        daemon = self.daemon()
        daemon.unplug()
        self.wait_for_aio(daemon, 0)
        wait_until(lambda: not daemon.openings()[-1][0])
        logged = daemon.log()
        start = len(daemon.openings())
        slowest = 0
        while len(daemon.openings()) < start + 4:       # clients never leave it alone
            asked = time.monotonic()
            daemon.ask("STATUS")
            daemon.ask("MODE 2")
            slowest = max(slowest, time.monotonic() - asked)
        times = [at for _, at in daemon.openings()[start - 1:]]
        for earlier, later in zip(times, times[1:]):
            self.assertGreaterEqual(later - earlier, RETRY_MS)
            self.assertLess(later - earlier, RETRY_MS * 2)
        self.assertLess(slowest, 0.5)
        self.assertEqual(daemon.log(), logged)
        self.assertEqual(logged.count("Lost the AIO"), 1)
        daemon.plug_in()
        self.wait_for_aio(daemon, 1)
        self.assertEqual(daemon.log().count("is back"), 1)

    def test_every_handle_is_closed_once(self):
        daemon = self.daemon()
        for _ in range(4):
            daemon.unplug()
            self.wait_for_aio(daemon, 0)
            daemon.plug_in()
            self.wait_for_aio(daemon, 1)
            self.assertEqual(daemon.open_handles(), 1)
        self.assertEqual(daemon.stop(), 0)
        self.assertEqual(daemon.open_handles(), 0)

    def test_stops_cleanly_without_a_cooler(self):
        daemon = self.daemon()
        daemon.ask(NIGHT)
        saved = daemon.saved_state()
        daemon.unplug()
        self.wait_for_aio(daemon, 0)
        self.assertEqual(daemon.stop(), 0)
        self.assertEqual(daemon.open_handles(), 0)
        self.assertEqual(daemon.saved_state(), saved)

        # Unplugged so late that only the last write can notice
        daemon.plug_in()
        daemon.start("-M", "1")
        daemon.fail_writes(DUTY_REPORT)
        self.assertEqual(daemon.stop(), 0)
        self.assertEqual(daemon.open_handles(), 0)


class SensorTest(DaemonTest):
    """What the cooler is sent, and what STATUS says, without a CPU temperature."""

    def wait_for_sensor(self, daemon, value):
        return wait_until(lambda: f"sensor={value}" in daemon.ask("STATUS") and
                          daemon.ask("STATUS"), f"sensor never became {value}")

    def test_three_failed_readings_in_a_row_mean_hot(self):
        # None is an error, the others are readings that can't be true
        for reading in (None, "nan", "inf", -20, 0, 200):
            with self.subTest(reading):
                daemon = self.daemon()
                daemon.set_temperature(reading)
                self.assertEqual(self.wait_for_sensor(daemon, 0), "OK mode=1 temp=0 aio=1 sensor=0")
                wait_until(lambda: temperatures_sent(daemon)[-2:] == [100, 100])
                # The last good value bridges the first two failures, nothing else is sent
                self.assertEqual(set(temperatures_sent(daemon)), {45, 100})

    def test_the_first_two_failures_keep_the_last_reading(self):
        daemon = self.daemon()
        readings = lambda: len(daemon._logged("readings"))      # noqa: E731
        statuses = {}
        daemon.set_temperature(None)
        start = readings()
        while (failed := readings() - start) <= 5:
            answer = daemon.ask("STATUS")
            if readings() - start == failed:
                statuses.setdefault(failed, answer)
        self.assertIn("temp=45 aio=1 sensor=1", statuses[1])
        self.assertIn("temp=0 aio=1 sensor=0", statuses[5])

    def test_single_failures_go_unnoticed(self):
        daemon = self.daemon()
        logged = daemon.log()
        for _ in range(4):
            daemon.set_temperature(None)
            daemon.wait_cycles(1)
            daemon.set_temperature(46)
            daemon.wait_cycles(2)
            self.assertIn("temp=46 aio=1 sensor=1", daemon.ask("STATUS"))
        self.assertNotIn(100, temperatures_sent(daemon))
        self.assertEqual(daemon.log(), logged)

    def test_normal_operation_returns_with_the_readings(self):
        daemon = self.daemon()
        for degrees in (52, 53):
            daemon.set_temperature(None)
            self.wait_for_sensor(daemon, 0)
            daemon.set_temperature(degrees)
            self.assertEqual(self.wait_for_sensor(daemon, 1),
                             f"OK mode=1 temp={degrees} aio=1 sensor=1")
            wait_until(lambda: temperatures_sent(daemon)[-1] == degrees)
        self.assertEqual(daemon.log().count("Cannot read the CPU temperature"), 2)
        self.assertEqual(daemon.log().count("is readable again"), 2)

    def test_a_chip_that_goes_away_and_comes_back_is_found_again(self):
        daemon = self.daemon()
        daemon.set_chips()
        self.wait_for_sensor(daemon, 0)
        daemon.set_chips("nvme", "coretemp")
        self.assertIn("temp=45 ", self.wait_for_sensor(daemon, 1))

    def test_starts_without_a_sensor(self):
        for chips in ([], ["nvme"]):
            with self.subTest(chips):
                daemon = Daemon(self, curves=True)
                daemon.set_chips(*chips)
                daemon.set_speeds(1180, 0, 0, 589, 1694)
                daemon.start("-M", "1")
                # The very first answer already tells
                self.assertEqual(daemon.ask("STATUS"), "OK mode=1 temp=0 aio=1 sensor=0 pump=1694 "
                                                       "fan1=1180 fan2=0 fan3=0 wbfan=589")
                self.assertEqual(daemon.ask("MODE 2"), "OK")
                self.assertEqual(daemon.ask(NIGHT), "OK")
                self.assertEqual(set(temperatures_sent(daemon)), {100})
                self.assertIn("No supported CPU temperature sensor", daemon.log())
                daemon.set_chips("nvme", "k10temp")
                self.assertIn("temp=45 aio=1 sensor=1", self.wait_for_sensor(daemon, 1))
                self.assertEqual(daemon.stop(), 0)

    def test_starts_with_a_sensor_that_cannot_be_read(self):
        daemon = Daemon(self, curves=True)
        daemon.set_temperature(None)
        daemon.start("-M", "1")
        self.assertEqual(daemon.ask("STATUS"), "OK mode=1 temp=0 aio=1 sensor=0")
        self.assertEqual(set(temperatures_sent(daemon)), {100})

    def test_a_normal_start_never_claims_to_be_hot(self):
        daemon = Daemon(self, curves=True)
        daemon.write_state(f"mode=3\nbuiltin=2\nprofile={UUID} {RADIATOR} {WATERBLOCK} {PUMP}\n")
        daemon.start("-M", "1")
        self.assertEqual(set(temperatures_sent(daemon)), {45})

    def test_searches_keep_their_pace_and_stay_quiet(self):
        for broken in (False, True):
            with self.subTest(broken=broken):
                daemon = Daemon(self, curves=True)
                daemon.set_chips()
                daemon.break_libsensors(broken)
                daemon.start("-M", "1")
                logged = daemon.log()
                self.assertEqual(logged.count("looking for"), 1)
                slowest = 0
                while len(daemon.searches()) < 5:
                    asked = time.monotonic()
                    self.assertIn("sensor=0", daemon.ask("STATUS"))
                    slowest = max(slowest, time.monotonic() - asked)
                times = daemon.searches()
                for earlier, later in zip(times, times[1:]):
                    self.assertGreaterEqual(later - earlier, SENSOR_RETRY_MS)
                    self.assertLess(later - earlier, SENSOR_RETRY_MS * 2)
                self.assertLess(slowest, 0.5)
                self.assertEqual(daemon.log(), logged)
                daemon.break_libsensors(False)
                daemon.set_chips("k10temp")
                self.wait_for_sensor(daemon, 1)
                self.assertEqual(daemon.log().count("is readable again"), 1)

    def test_a_working_sensor_is_not_searched_again(self):
        daemon = self.daemon()
        time.sleep(SENSOR_RETRY_MS * 1.5 / 1000)
        self.assertEqual(len(daemon.searches()), 1)

    def test_cooler_and_sensor_fail_and_return_independently(self):
        daemon = Daemon(self, curves=True)
        daemon.unplug()
        daemon.set_chips()
        daemon.start("-M", "1")
        self.assertEqual(daemon.ask("STATUS"), "OK mode=1 temp=0 aio=0 sensor=0")
        self.assertEqual(daemon.ask("MODE 2"), "ERR cooler not connected")

        daemon.plug_in()        # the cooler returns first, and is told it is hot
        wait_until(lambda: daemon.ask("STATUS") == "OK mode=1 temp=0 aio=1 sensor=0")
        self.assertEqual(set(temperatures_sent(daemon)), {100})

        daemon.unplug()         # the sensor returns first
        wait_until(lambda: "aio=0" in daemon.ask("STATUS"))
        daemon.set_chips("k10temp")
        wait_until(lambda: daemon.ask("STATUS") == "OK mode=1 temp=45 aio=0 sensor=1")
        sent = len(temperatures_sent(daemon))
        daemon.plug_in()
        wait_until(lambda: daemon.ask("STATUS") == "OK mode=1 temp=45 aio=1 sensor=1")
        self.assertEqual(set(temperatures_sent(daemon)[sent:]), {45})

    def test_a_profile_applied_without_a_sensor_runs_hot(self):
        daemon = self.daemon()
        daemon.set_temperature(None)
        self.wait_for_sensor(daemon, 0)
        sent = len(temperatures_sent(daemon))
        self.assertEqual(daemon.ask(NIGHT), "OK")
        self.assertEqual(set(temperatures_sent(daemon)[sent:]), {100})
        self.assertIn(f"temp=0 aio=1 sensor=0 profile={UUID}", daemon.ask("STATUS"))
        self.assertEqual(daemon.stop(), 0)
        self.assertEqual(modes_sent(daemon)[-1], 5)
        self.assertEqual(temperatures_sent(daemon)[-1], 100)


class SmoothingTest(DaemonTest):
    """A custom profile cools down slowly, built-in modes get the real temperature."""

    def wait_for_temperature(self, daemon, degrees):
        wait_until(lambda: temperatures_sent(daemon)[-1] == degrees,
                   f"the cooler was never told {degrees}")

    def heated(self, degrees, request=NIGHT):
        """A daemon that has told the cooler this temperature."""
        daemon = self.daemon()
        self.assertEqual(daemon.ask(request), "OK")
        daemon.set_temperature(degrees)
        self.wait_for_temperature(daemon, degrees)
        return daemon

    def test_a_profile_rises_at_once_and_falls_by_one_degree(self):
        daemon = self.heated(60)
        self.assertEqual(without_repeats(temperatures_sent(daemon)), [45, 60])
        daemon.set_temperature(55)
        self.wait_for_temperature(daemon, 55)
        daemon.set_temperature(70)
        self.wait_for_temperature(daemon, 70)
        self.assertEqual(without_repeats(temperatures_sent(daemon)),
                         [45, 60, 59, 58, 57, 56, 55, 70])

    def test_a_rise_during_the_fall_is_passed_on_at_once(self):
        daemon = self.heated(60)
        daemon.set_temperature(40)
        self.wait_for_temperature(daemon, 57)
        daemon.set_temperature(64)
        self.wait_for_temperature(daemon, 64)
        sent = without_repeats(temperatures_sent(daemon))
        self.assertGreaterEqual(sent[-2], 54)       # it never got near 40

    def test_built_in_modes_get_the_real_temperature(self):
        daemon = self.heated(70, "MODE 2")
        daemon.set_temperature(40)
        self.wait_for_temperature(daemon, 40)
        self.assertEqual(without_repeats(temperatures_sent(daemon)), [45, 70, 40])

    def test_status_reports_the_real_temperature(self):
        daemon = self.heated(70)
        daemon.set_temperature(40)
        self.wait_for_temperature(daemon, 68)
        self.assertIn("temp=40 aio=1 sensor=1", daemon.ask("STATUS"))
        self.assertGreater(temperatures_sent(daemon)[-1], 60)

    def test_nothing_but_time_speeds_up_the_fall(self):
        daemon = self.heated(70)
        daemon.set_temperature(40)
        self.wait_for_temperature(daemon, 69)
        while temperatures_sent(daemon)[-1] > 58:
            for request in (NIGHT, "STATUS", OTHER):
                self.assertTrue(daemon.ask(request).startswith("OK"))
            daemon.reload()
        sent = [(data[4], at) for _, data, at in daemon.attempts(CPU_REPORT)]
        values = without_repeats([value for value, _ in sent])
        self.assertEqual(values[:14], [45, *range(70, 57, -1)])
        started = next(at for value, at in sent if value == 69)
        ended = next(at for value, at in sent if value == 58)
        self.assertGreaterEqual(ended - started, 10 * CYCLE_MS)

    def test_a_reconnect_neither_restarts_nor_speeds_up_the_fall(self):
        daemon = self.heated(70)
        daemon.set_temperature(40)
        self.wait_for_temperature(daemon, 68)
        daemon.fail_writes(count=1)
        wait_until(lambda: len(daemon.openings()) == 2 and "aio=1" in daemon.ask("STATUS"))
        self.wait_for_temperature(daemon, 58)
        sent = without_repeats(temperatures_sent(daemon))
        self.assertLessEqual({earlier - later for earlier, later in zip(sent[1:], sent[2:])},
                             {1, 2})        # 2 where the refused one is missing
        self.assertEqual(sent[1], 70)

    def test_a_profile_starts_from_the_real_temperature(self):
        daemon = self.heated(70)
        daemon.set_temperature(40)
        self.wait_for_temperature(daemon, 68)
        daemon.ask("MODE 2")
        self.wait_for_temperature(daemon, 40)
        daemon.ask(NIGHT)
        daemon.wait_cycles()
        sent = without_repeats(temperatures_sent(daemon))
        self.assertEqual(sent[-1], 40)
        self.assertGreater(sent[-2], 60)

    def test_a_short_visit_to_a_built_in_mode_ends_the_fall(self):
        daemon = self.heated(70)
        daemon.set_temperature(40)
        self.wait_for_temperature(daemon, 68)
        # Both changes usually fit between two cycles
        daemon.ask("MODE 2")
        daemon.ask(NIGHT)
        self.assertEqual(temperatures_sent(daemon)[-1], 40)
        daemon.wait_cycles(3)
        sent = temperatures_sent(daemon)
        self.assertEqual(set(sent[sent.index(40):]), {40})

    def test_a_refused_built_in_mode_leaves_the_fall_alone(self):
        daemon = self.heated(70)
        daemon.set_temperature(40)
        self.wait_for_temperature(daemon, 68)
        daemon.fail_writes(DUTY_REPORT, count=1)
        self.assertEqual(daemon.ask("MODE 2"), "ERR cooler not connected")
        wait_until(lambda: "aio=1" in daemon.ask("STATUS"))
        self.assertGreater(temperatures_sent(daemon)[-1], 55)

    def test_a_lost_sensor_means_hot_at_once_and_cools_down_slowly(self):
        daemon = self.heated(50)
        daemon.set_temperature(None)
        self.wait_for_temperature(daemon, 100)
        daemon.set_temperature(50)
        self.wait_for_temperature(daemon, 95)
        self.assertEqual(without_repeats(temperatures_sent(daemon)),
                         [45, 50, 100, 99, 98, 97, 96, 95])
        self.assertIn("temp=50 aio=1 sensor=1", daemon.ask("STATUS"))


class SleepTest(DaemonTest):
    """The cooler may have lost its settings in sleep without any write failing."""

    def wait_for_duties(self, daemon, count):
        wait_until(lambda: len(daemon.reports(DUTY_REPORT)) >= count, "nothing was applied again")

    def test_the_choice_is_applied_again_after_every_sleep(self):
        for request in (NIGHT, "MODE 2"):
            with self.subTest(request[:7]):
                daemon = self.daemon()
                daemon.ask(request)
                status = daemon.ask("STATUS")
                duties = daemon.reports(DUTY_REPORT)[-1]
                temps = daemon.reports(TEMP_REPORT)[-1]
                for ms in (3600 * 1000, 1000):
                    sent = len(daemon.reports(DUTY_REPORT))
                    daemon.sleep(ms)
                    self.wait_for_duties(daemon, sent + 1)
                    daemon.wait_cycles(3)
                    self.assertEqual(daemon.reports(DUTY_REPORT)[sent:], [duties])
                    self.assertEqual(daemon.reports(TEMP_REPORT)[-1], temps)
                self.assertEqual(daemon.ask("STATUS"), status)
                self.assertEqual(len(daemon.openings()), 1)
                self.assertEqual(daemon.log().count("woke up"), 2)

    def test_awake_time_and_clock_jitter_are_not_sleep(self):
        daemon = self.daemon()
        daemon.ask(NIGHT)
        before = daemon.attempts(DUTY_REPORT)
        for ms in (50, -50, 100, -100):
            daemon.sleep(ms)
            daemon.wait_cycles(2)
        self.assertEqual(daemon.attempts(DUTY_REPORT), before)

    def test_the_cooldown_from_before_the_sleep_is_dropped(self):
        for degrees in (35, 80):
            with self.subTest(degrees):
                daemon = self.daemon()
                daemon.ask(NIGHT)
                daemon.set_temperature(70)
                wait_until(lambda: temperatures_sent(daemon)[-1] == 70)
                daemon.set_temperature(40)
                wait_until(lambda: temperatures_sent(daemon)[-1] == 68)
                daemon.set_temperature(degrees)
                daemon.sleep()
                wait_until(lambda: temperatures_sent(daemon)[-1] == degrees)
                sent = without_repeats(temperatures_sent(daemon))
                self.assertGreater(sent[-2], 60)
                # The curves come with the new temperature, not with the old one
                daemon.wait_cycles()
                reports = daemon.reports()
                last = max(i for i, data in enumerate(reports) if data[1] == TEMP_REPORT)
                self.assertEqual(reports[last + 1][4], degrees)

    def test_a_stale_handle_is_replaced_without_waiting(self):
        for request in (NIGHT, "MODE 2"):
            with self.subTest(request[:7]):
                daemon = self.daemon()
                daemon.ask(request)
                duties = daemon.reports(DUTY_REPORT)[-1]
                sent = len(daemon.reports(DUTY_REPORT))
                daemon.plug_in()        # another device now, as after a new enumeration
                daemon.sleep()
                # The first request already finds everything in place
                self.assertIn("aio=1", daemon.ask("STATUS"))
                self.assertEqual(daemon.reports(DUTY_REPORT)[sent:], [duties])
                self.assertEqual(daemon.open_handles(), 1)

    def test_an_apply_that_fails_after_waking_is_repeated(self):
        for report in (DUTY_REPORT, TEMP_REPORT, CPU_REPORT):
            for count in (1, 3):
                with self.subTest(f"{report:x}", count=count):
                    daemon = self.daemon()
                    daemon.ask(NIGHT)
                    daemon.fail_writes(report, count=count)
                    daemon.sleep()
                    wait_until(lambda: len([1 for ok, _, _ in daemon.attempts(report) if not ok])
                               == count)
                    wait_until(lambda: "aio=1" in daemon.ask("STATUS"))
                    self.assertEqual(daemon.reports(DUTY_REPORT)[-1], NIGHT_DUTIES)
                    self.assertEqual(daemon.reports(TEMP_REPORT)[-1], NIGHT_TEMPS)

    def test_a_cooler_that_is_back_later_is_found_quickly(self):
        daemon = self.daemon()
        daemon.ask(NIGHT)
        daemon.unplug()
        daemon.sleep()
        wait_until(lambda: len(daemon.openings()) >= 4)
        times = [at for _, at in daemon.openings()[1:]]
        for earlier, later in zip(times, times[1:]):
            self.assertGreaterEqual(later - earlier, CYCLE_MS / 2)
            self.assertLess(later - earlier, RETRY_MS)
        sent = len(daemon.reports(DUTY_REPORT))
        daemon.plug_in()
        wait_until(lambda: "aio=1" in daemon.ask("STATUS"))
        self.assertEqual(daemon.reports(DUTY_REPORT)[sent:], [NIGHT_DUTIES])
        self.assertEqual(daemon.log().count("Lost the AIO"), 1)

    def test_a_cooler_that_stays_away_is_tried_at_the_usual_pace_again(self):
        daemon = self.daemon()
        daemon.unplug()
        daemon.sleep()
        wait_until(lambda: len(daemon.openings()) >= 2)
        time.sleep((WAKE_RETRY_MS + RETRY_MS) / 1000)
        start = len(daemon.openings())
        wait_until(lambda: len(daemon.openings()) >= start + 2)
        times = [at for _, at in daemon.openings()[start - 1:]]
        for earlier, later in zip(times, times[1:]):
            self.assertGreaterEqual(later - earlier, RETRY_MS - CYCLE_MS / 2)

    def test_a_cooler_lost_before_the_sleep_is_tried_at_once(self):
        daemon = self.daemon()
        daemon.unplug()
        wait_until(lambda: "aio=0" in daemon.ask("STATUS") and not daemon.openings()[-1][0])
        daemon.plug_in()
        daemon.sleep()
        self.assertIn("aio=1", daemon.ask("STATUS"))

    def test_a_request_around_the_wake_is_never_overwritten(self):
        for stale in (False, True):
            for _ in range(5):
                with self.subTest(stale=stale):
                    daemon = self.daemon()
                    daemon.ask(NIGHT)
                    if stale:
                        daemon.plug_in()
                    daemon.sleep()
                    self.assertEqual(daemon.ask("MODE 2"), "OK")
                    daemon.wait_cycles(3)
                    self.assertEqual(modes_sent(daemon)[-1], 2)
                    self.assertIn("mode=2 ", daemon.ask("STATUS"))
                    sent = modes_sent(daemon)
                    self.assertNotIn(3, sent[sent.index(2):])

    def test_a_reload_around_the_wake_is_applied(self):
        daemon = self.daemon()
        daemon.ask(NIGHT)
        daemon.write_state("mode=0\nbuiltin=0\nprofile=\n")
        daemon.plug_in()
        daemon.sleep()
        daemon.reload()
        wait_until(lambda: "mode=0 " in daemon.ask("STATUS"))
        daemon.wait_cycles(3)
        self.assertEqual(modes_sent(daemon)[-1], 0)


if __name__ == "__main__":
    unittest.main()
