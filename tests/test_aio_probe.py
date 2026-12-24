"""Tests of the guided hardware test, against a simulated cooler.

    python3 -m unittest discover -s tests

No test opens a device: the simulated cooler records every report it is given,
and time is virtual unless a test says otherwise.
"""
import contextlib
import io
import os
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from unittest import mock

TOOLS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools")
sys.path.insert(0, TOOLS)
sys.dont_write_bytecode = True

import aio_probe as probe  # noqa: E402

CUSTOM, SMART = 3, 5
PUMP = 4


class FakeAio(probe.SimulatedAio):
    """Records reports, and calls on_write(index, report) before taking each."""

    def __init__(self, on_write=None):
        super().__init__()
        self.reports = []
        self.attempts = 0
        self.on_write = on_write or (lambda index, report: None)

    def write(self, report):
        index = self.attempts
        self.attempts += 1
        self.on_write(index, report)
        self.reports.append(report)
        super().write(report)


class FakeTerminal(probe.ScriptedTerminal):
    """Answers like a user would; `answer(question)` overrides the default.

    An answer of EOFError closes the input, None never answers.
    """

    def __init__(self, answer=None, on_time=None):
        super().__init__(out=io.StringIO())
        self.override = answer or (lambda question: probe.expected_answer(question))
        self.on_time = on_time or (lambda now: None)
        self.questions = []

    def prompt(self, question):
        self.questions.append(question)
        self.say(question)
        self.question = question

    def sleep(self, seconds):
        super().sleep(seconds)
        self.on_time(self.now())

    def poll_line(self, timeout):
        self.sleep(timeout)
        answer = self.override(self.question)
        if answer is EOFError:
            raise EOFError
        return answer

    @property
    def text(self):
        return self.out.getvalue()


def run(aio=None, temp=lambda: 40.0, term=None, stop=None, rivals=lambda: []):
    aio = aio or FakeAio()
    term = term or FakeTerminal()
    test = probe.GuidedTest(aio, temp, term, stop or probe.Stop(), rivals)
    test.run()
    return test, aio, term


def modes_sent(reports):
    """The mode of every report that sets one, checked to be the same in all zones
    for the built-in ones."""
    sent = []
    for r in reports:
        if r[1] in (0x40, 0x41):
            zones = {r[2 + 8 * z] for z in range(5)}
            assert len(zones) == 1, r.hex()
            sent.append((r[1], zones.pop()))
    return sent


def duty_at(temps, duties, temp):
    if temp <= temps[0]:
        return duties[0]
    for i in range(1, 7):
        if temp <= temps[i]:
            span = (temp - temps[i - 1]) / (temps[i] - temps[i - 1])
            return duties[i - 1] + span * (duties[i] - duties[i - 1])
    return duties[-1]


class Reports(unittest.TestCase):
    # Literals recorded from src/my_msi_driver.c built against a stubbed hidapi
    def test_temperature(self):
        self.assertEqual(probe.temperature_report(47), bytes.fromhex("d085b80b2f00").ljust(65, b"\0"))

    def test_builtin_mode(self):
        zones = bytes.fromhex("0500000000000000" * 5)
        self.assertEqual(
            probe.mode_reports(5),
            [(b"\xd0\x40" + zones).ljust(65, b"\0"), (b"\xd0\x41" + zones).ljust(65, b"\0")],
        )

    def test_curves(self):
        temps = (20, 30, 40, 50, 60, 70, 80)
        curves = [[70 + z] * 6 + [100] for z in range(5)]
        duties, points = probe.curve_reports(curves, temps)
        self.assertEqual(
            duties.hex(),
            "d040" "0346464646464664" "0347474747474764" "0348484848484864"
            "0349494949494964" "034a4a4a4a4a4a64" + "00" * 23,
        )
        self.assertEqual(points.hex(), "d041" + "03141e28323c4650" * 5 + "00" * 23)


class HidDevice(unittest.TestCase):
    """HidAio on a socket pair, which keeps reports apart like hidraw does."""

    def setUp(self):
        self.cooler, ours = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with mock.patch.object(os, "open", lambda path, flags: ours.detach()):
            self.aio = probe.HidAio("unused")
        self.addCleanup(self.cooler.close)
        self.addCleanup(os.close, self.aio.fd)

    def test_stale_answer_is_not_used(self):
        self.cooler.send(b"\xd0\x31".ljust(65, b"\1"))
        self.assertIsNone(self.aio.request(0x31))
        self.assertEqual(self.cooler.recv(99), b"\xd0\x31".ljust(65, b"\0"))

    def test_answer_after_other_reports(self):
        fresh = b"\xd0\x31".ljust(65, b"\2")

        def answer():
            self.cooler.recv(99)
            self.cooler.send(b"\xd0\x99".ljust(65, b"\0"))
            self.cooler.send(fresh)

        thread = threading.Thread(target=answer)
        thread.start()
        self.assertEqual(self.aio.request(0x31), fresh)
        thread.join()

    def test_partial_write_is_an_error(self):
        with mock.patch.object(os, "write", lambda fd, data: 10), self.assertRaises(OSError):
            self.aio.write(bytes(65))


class SafetyMixin:
    def assertLeftSafe(self, aio):
        """Smart in both halves is the last mode, then a hot temperature."""
        self.assertEqual(modes_sent(aio.reports)[-2:], [(0x40, SMART), (0x41, SMART)])
        last_mode = max(i for i, r in enumerate(aio.reports) if r[1] in (0x40, 0x41))
        pushed = [r[4] for r in aio.reports[last_mode:] if r[1] == 0x85]
        self.assertTrue(pushed)
        self.assertEqual(pushed[-1], 100)

    def assertOnlyRaised(self, reports):
        """Between a baseline and the next built-in mode no zone is ever lowered,
        one zone changes at a time, and the pump goes last."""
        segments = 0
        previous = points = None
        temp = None
        raised = []
        effective = None
        for r in reports:
            zones = [list(r[3 + 8 * z : 10 + 8 * z]) for z in range(5)]
            if r[1] == 0x85:
                temp = r[4]
            elif r[1] == 0x40 and r[2] != CUSTOM:
                previous = points = effective = None
                raised = []
                continue
            elif r[1] == 0x40:
                if previous is None:
                    segments += 1
                    self.assertEqual(zones, [[70] * 6 + [100]] * 5)
                else:
                    changed = [z for z in range(5) if zones[z] != previous[z]]
                    self.assertEqual(len(changed), 1)
                    self.assertNotIn(PUMP, raised, "a zone was raised after the pump")
                    raised += changed
                    for old, new in zip(previous, zones):
                        self.assertTrue(all(n >= o for o, n in zip(old, new)))
                previous = zones
            elif r[1] == 0x41 and r[2] == CUSTOM:
                for z in zones:
                    self.assertEqual(z, sorted(set(z)))
                    self.assertLessEqual(z[-1], 85)
                points = zones
            if previous and points and temp is not None:
                now = [duty_at(points[z], previous[z], temp) for z in range(5)]
                self.assertGreaterEqual(min(now), 70)
                if effective:
                    moved = [z for z in range(5) if now[z] != effective[z]]
                    self.assertLessEqual(len(moved), 1)
                    self.assertTrue(all(n >= o for o, n in zip(effective, now)))
                effective = now
        return segments


class HappyPath(SafetyMixin, unittest.TestCase):
    def test_all_tests_pass_and_smart_is_left(self):
        test, aio, term = run()
        self.assertEqual(
            {k: r.verdict for k, r in test.results.items()},
            {"T1": "PASS", "T2": "PASS", "T3": "PASS", "T4": "RECORDED"},
            term.text,
        )
        self.assertTrue(test.restored)
        self.assertEqual(test.exit_code, 0)
        self.assertLeftSafe(aio)

    def test_only_raised_from_the_baseline(self):
        # A restless CPU must not make a difference
        temps = iter(range(10**6))
        _, aio, _ = run(temp=lambda: 40.0 + next(temps) % 30)
        self.assertEqual(self.assertOnlyRaised(aio.reports), 2)

    def test_smart_is_confirmed_before_anything_else(self):
        _, aio, _ = run()
        self.assertEqual(modes_sent(aio.reports)[:2], [(0x40, SMART), (0x41, SMART)])

    def test_never_told_less_than_the_real_temperature(self):
        _, aio, _ = run(temp=lambda: 57.9)
        self.assertGreaterEqual(min(r[4] for r in aio.reports if r[1] == 0x85), 57)

    def test_temperature_is_fed_all_the_time_but_in_the_hold_of_t4(self):
        pushes = []
        term = FakeTerminal()
        aio = FakeAio(lambda i, r: pushes.append(term.now()) if r[1] == 0x85 else None)
        run(aio, term=term)
        gaps = [round(b - a) for a, b in zip(pushes, pushes[1:])]
        self.assertEqual(len([g for g in gaps if g > 3]), 2)  # one per mode tried

    def test_temperature_is_shown_while_waiting(self):
        shown = []
        term = FakeTerminal()
        term.live = lambda text: shown.append((term.now(), text))
        run(term=term)
        self.assertTrue(all("CPU 40 °C" in text for _, text in shown))
        self.assertLessEqual(max(b[0] - a[0] for a, b in zip(shown, shown[1:])), 2.5)

    def test_summary(self):
        test, _, _ = run()
        text = test.summary()
        for part in ("T1", "T2", "T3", "T4", "together", "100 °C", "Smart", "T5"):
            self.assertIn(part, text)


class Failures(SafetyMixin, unittest.TestCase):
    def check_stopped(self, test, aio, verdicts=None):
        self.assertLeftSafe(aio)
        self.assertOnlyRaised(aio.reports)
        self.assertTrue(test.restored)
        self.assertNotEqual(test.exit_code, 0)
        if verdicts:
            self.assertEqual([r.verdict for r in test.results.values()], verdicts)

    def test_no_speeds(self):
        aio = FakeAio()
        aio.request = lambda opcode: None
        test, _, _ = run(aio)
        self.check_stopped(test, aio, ["FAIL", "NOT RUN", "NOT RUN", "NOT RUN"])
        self.assertNotIn((0x40, CUSTOM), modes_sent(aio.reports))

    def test_fans_not_spinning(self):
        test, aio, _ = run(term=FakeTerminal(lambda q: "n" if "all three radiator fans and" in q else probe.expected_answer(q)))
        self.check_stopped(test, aio, ["FAIL", "NOT RUN", "NOT RUN", "NOT RUN"])

    def test_curves_ignored(self):
        aio = FakeAio()
        aio.zone_duty = lambda zone: 50
        test, _, _ = run(aio)
        self.check_stopped(test, aio, ["PASS", "FAIL", "NOT RUN", "NOT RUN"])

    def test_another_group_reacts(self):
        aio = FakeAio()
        real = aio.zone_duty
        aio.zone_duty = lambda zone: max(real(0), real(3)) if zone in (0, 3) else real(zone)
        test, _, _ = run(aio)
        self.check_stopped(test, aio, ["PASS", "FAIL", "NOT RUN", "NOT RUN"])

    def test_temperature_ignored(self):
        aio = FakeAio()
        real = aio.zone_duty

        def duty(zone):
            aio.temp, kept = min(aio.temp, 70), aio.temp
            try:
                return real(zone)
            finally:
                aio.temp = kept

        aio.zone_duty = duty
        test, _, _ = run(aio)
        self.check_stopped(test, aio, ["PASS", "PASS", "FAIL", "NOT RUN"])

    def test_radiator_zones_separate(self):
        test, _, _ = run(term=FakeTerminal(lambda q: "1" if "How many" in q else "y"))
        self.assertEqual(test.results["T2"].verdict, "PASS")
        self.assertIn("separately", test.summary())

    def test_radiator_fans_missing(self):
        test, aio, _ = run(term=FakeTerminal(lambda q: "0" if "How many" in q else "y"))
        self.check_stopped(test, aio, ["PASS", "FAIL", "NOT RUN", "NOT RUN"])

    def test_no_or_quit_or_eof_at_every_question(self):
        questions = run()[2].questions
        self.assertGreater(len(questions), 10)
        for reply in ("n", "q", EOFError):
            for at in range(len(questions)):
                if reply == "n" and "How many" in questions[at]:
                    continue
                with self.subTest(reply=reply, question=questions[at]):
                    term = FakeTerminal()
                    term.override = lambda q: reply if len(term.questions) == at + 1 else probe.expected_answer(q)
                    test, aio, _ = run(term=term)
                    self.check_stopped(test, aio)

    def test_nonsense_is_asked_again(self):
        answers = iter(["", "maybe"])
        term = FakeTerminal(lambda q: next(answers, None) or probe.expected_answer(q))
        self.assertEqual(run(term=term)[0].exit_code, 0)

    def test_hot_or_unreadable_at_any_moment(self):
        end = run()[2].now()
        for bad in (70.5, 95.0, None):
            for at in range(0, int(end), 3):
                with self.subTest(bad=bad, at=at):
                    term = FakeTerminal()
                    late = []
                    aio = FakeAio()

                    def temp():
                        if term.now() < at:
                            return 40.0
                        late.append(term.now())
                        return bad

                    test, _, _ = run(aio, temp=temp, term=term)
                    self.check_stopped(test, aio)
                    self.assertIn("°C" if bad else "temperature", test.stopped_because)
                    self.assertLess(term.now() - at, 3)

    def test_70_degrees_is_still_allowed(self):
        term = FakeTerminal()
        self.assertEqual(run(temp=lambda: 40.0 if term.now() < 5 else 70.0, term=term)[0].exit_code, 0)

    def test_hot_while_a_question_is_never_answered(self):
        term = FakeTerminal(lambda q: None if "How many" in q else "y")
        test, aio, _ = run(temp=lambda: 40.0 if term.now() < 300 else 71.0, term=term)
        self.check_stopped(test, aio, ["PASS", "ABORTED", "NOT RUN", "NOT RUN"])

    def test_busy_cpu_does_not_start(self):
        test, aio, _ = run(temp=lambda: 65.0)
        self.check_stopped(test, aio, ["NOT RUN"] * 4)

    def test_pump_stops(self):
        term = FakeTerminal()
        aio = FakeAio()
        real = aio.zone_duty
        aio.zone_duty = lambda zone: 0 if zone == PUMP and term.now() > 60 else real(zone)
        test, _, _ = run(aio, term=term)
        self.check_stopped(test, aio)
        self.assertIn("pump", test.stopped_because)

    def test_daemon_comes_back(self):
        term = FakeTerminal()
        test, aio, _ = run(term=term, rivals=lambda: ["my_msi_driver (pid 1)"] if term.now() > 60 else [])
        self.check_stopped(test, aio)
        self.assertIn("my_msi_driver", test.stopped_because)

    def test_write_error_at_every_report(self):
        total = run()[1].attempts
        for at in range(total):
            with self.subTest(at=at):
                def fail(index, report):
                    if index == at:
                        raise OSError(5, "Input/output error")

                aio = FakeAio(fail)
                test, _, _ = run(aio)
                self.assertLeftSafe(aio)
                self.assertOnlyRaised(aio.reports)
                self.assertTrue(test.restored)

    def test_signal_at_every_report_restore_included(self):
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            stop = probe.Stop()
            with stop.installed():
                total = run()[1].attempts
                for at in range(total):
                    stop.reason = None

                    def interrupt(index, report):
                        # And again on everything that follows: an impatient user
                        if index >= at:
                            os.kill(os.getpid(), sig)

                    aio = FakeAio(interrupt)
                    test, _, _ = run(aio, stop=stop)
                    with self.subTest(sig=sig, at=at):
                        self.assertLeftSafe(aio)
                        self.assertOnlyRaised(aio.reports)
                        self.assertTrue(test.restored)
                        self.assertLessEqual(len(aio.reports) - at, 10)

    def test_output_goes_away(self):
        term = FakeTerminal()
        real = term.say

        def say(text=""):
            if term.now() > 60:
                raise BrokenPipeError
            real(text)

        term.say = say
        with contextlib.redirect_stderr(io.StringIO()):
            test, aio, _ = run(term=term)
        self.assertLeftSafe(aio)
        self.assertTrue(test.restored)

    def test_failed_restore_is_shouted(self):
        def fail(index, report):
            if term.now() > 60:
                raise OSError(19, "No such device")

        term = FakeTerminal()
        test, _, _ = run(FakeAio(fail), term=term)
        self.assertFalse(test.restored)
        self.assertEqual(test.exit_code, 3)
        for text in (term.text, test.summary()):
            self.assertIn("COULD NOT BE SET BACK TO SMART", text)
            self.assertIn("systemctl start my_msi_driver", text)
            self.assertIn("coreliquidctl smart", text)
            self.assertIn("shut", text.lower())

    def test_restore_retries_and_reopens(self):
        lost = [True]

        def fail(index, report):
            if term.now() > 60 and lost[0]:
                raise OSError(19, "No such device")

        term = FakeTerminal()
        aio = FakeAio(fail)
        aio.reopen = lambda: lost.__setitem__(0, False)
        test, _, _ = run(aio, term=term)
        self.assertTrue(test.restored)
        self.assertLeftSafe(aio)

    def test_restore_not_taken_by_the_cooler(self):
        aio = FakeAio()
        real = aio.request

        def request(opcode):
            reply = real(opcode)
            if opcode == 0x32 and term.now() > 60:
                return bytes([0xD0, 0x32]) + bytes([3] + [70] * 7) * 5 + bytes(23)
            return reply

        aio.request = request
        term = FakeTerminal()
        test, _, _ = run(aio, term=term)
        self.assertFalse(test.restored)


class CommandLine(unittest.TestCase):
    def call(self, *args, **patches):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.ExitStack() as stack:
            for name, value in patches.items():
                stack.enter_context(mock.patch.object(probe, name, value))
            try:
                code = probe.main(list(args))
            except SystemExit as e:
                code = e.code
        return code, out.getvalue()

    def forbidden(self, *args):
        raise AssertionError("the device must not be touched")

    def test_dry_run_needs_no_device(self):
        code, out = self.call("--dry-run", find_device=self.forbidden, HidAio=self.forbidden)
        self.assertEqual(code, 0)
        # What the flow really sends, less the repeats
        sent = {r.rstrip(b"\0").hex(" ") for r in run()[1].reports}
        for report in sent:
            self.assertIn(report, out)
        for meaning in ("Smart", "Balance", "pump 100 %", "CPU temperature 83 °C", "read only"):
            self.assertIn(meaning, out)

    def test_refuses_while_the_daemon_runs(self):
        code, _ = self.call(
            "--guided",
            find_device=lambda: "/dev/null",
            is_root=lambda: True,
            daemon_active=lambda: True,
            device_users=lambda path: [],
            HidAio=self.forbidden,
        )
        self.assertIn("systemctl stop my_msi_driver", code)
        self.assertIn("systemctl start my_msi_driver", code)

    def test_refuses_while_something_else_has_the_device(self):
        code, _ = self.call(
            "--guided",
            find_device=lambda: "/dev/null",
            is_root=lambda: True,
            daemon_active=lambda: False,
            device_users=lambda path: ["thing (pid 12)"],
            HidAio=self.forbidden,
        )
        self.assertIn("thing (pid 12)", code)

    def test_guided_needs_root(self):
        code, _ = self.call("--guided", is_root=lambda: False, find_device=self.forbidden)
        self.assertIn("sudo", code)

    def test_device_users_finds_other_processes(self):
        with tempfile.NamedTemporaryFile() as f:
            self.assertEqual(probe.device_users(f.name), [])
            child = subprocess.Popen(["sleep", "30"], stdin=f)
            try:
                self.assertEqual(probe.device_users(f.name), [f"sleep (pid {child.pid})"])
            finally:
                child.kill()
                child.wait()

    def test_default_only_reads(self):
        aio = FakeAio()
        code, out = self.call(find_device=lambda: "/dev/null", HidAio=lambda path: aio)
        self.assertFalse(code)
        self.assertIn("raw 0x31", out)
        self.assertLessEqual({r[1] for r in aio.reports}, {0x31, 0x32, 0x33})

    def test_guided_writes_a_summary(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "result.md")
            term = FakeTerminal()
            code, _ = self.call(
                "--guided", "--summary", path,
                find_device=lambda: "/dev/null", is_root=lambda: True,
                daemon_active=lambda: False, device_users=lambda p: [],
                HidAio=lambda p: FakeAio(), Terminal=lambda: term, cpu_temperature=lambda: 40.0,
            )
            self.assertEqual(code, 0)
            with open(path) as f:
                self.assertIn("| T1", f.read())
            self.assertIn("| T1", term.text)

    def test_cpu_temperature(self):
        with tempfile.TemporaryDirectory() as d:
            for name, chip, value in (("hwmon0", "nvme", "90000"), ("hwmon1", "k10temp", "45125")):
                os.mkdir(os.path.join(d, name))
                for file, text in (("name", chip), ("temp1_input", value)):
                    with open(os.path.join(d, name, file), "w") as f:
                        f.write(text + "\n")
            self.assertEqual(probe.cpu_temperature(d), 45.125)
            for bad in ("", "x", "0", "-128000", "200000"):
                with open(os.path.join(d, "hwmon1", "temp1_input"), "w") as f:
                    f.write(bad)
                self.assertIsNone(probe.cpu_temperature(d), bad)
            os.unlink(os.path.join(d, "hwmon1", "temp1_input"))
            self.assertIsNone(probe.cpu_temperature(d))


class RealTerminal(SafetyMixin, unittest.TestCase):
    """A separate process with the real terminal, clock and signal handlers."""

    SCRIPT = textwrap.dedent("""
        import sys
        sys.dont_write_bytecode = True
        sys.path.insert(0, sys.argv[1])
        import aio_probe as probe
        class Aio(probe.SimulatedAio):
            def write(self, report):
                with open(sys.argv[2], "a") as f:
                    f.write(report.hex() + "\\n")
                super().write(report)
        stop = probe.Stop()
        with stop.installed():
            test = probe.GuidedTest(Aio(), lambda: 40.0, probe.Terminal(), stop, lambda: [])
            test.run()
        sys.exit(test.exit_code)
    """)

    def end_with(self, action):
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "log")
            child = subprocess.Popen([sys.executable, "-c", self.SCRIPT, TOOLS, log],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            try:
                # The first question, with the user yet to answer
                while b"[y/n]" not in child.stdout.readline():
                    pass
                action(child)
                child.stdout.read()
                self.assertEqual(child.wait(10), 1)
            finally:
                child.kill()
                child.wait()
                child.stdout.close()
                child.stdin.close()
            with open(log) as f:
                aio = mock.Mock(reports=[bytes.fromhex(line) for line in f])
            self.assertLeftSafe(aio)

    def test_ctrl_c(self):
        self.end_with(lambda child: child.send_signal(signal.SIGINT))

    def test_sigterm(self):
        self.end_with(lambda child: child.send_signal(signal.SIGTERM))

    def test_eof(self):
        self.end_with(lambda child: child.stdin.close())

    def test_answer_no(self):
        def no(child):
            child.stdin.write(b"n\n")
            child.stdin.flush()

        self.end_with(no)


if __name__ == "__main__":
    unittest.main()
