#!/usr/bin/env python3
"""Show what the AIO reports, or guide through the hardware test of the S360.

    sudo python3 tools/aio_probe.py             # only reads, changes nothing
    python3 tools/aio_probe.py --dry-run        # what the test would send, no device
    sudo python3 tools/aio_probe.py --guided    # the test, with the daemon stopped

Without options it only sends read requests, and is safe to run while the
daemon is up. The guided test decides whether custom curves may be enabled. It
sets speeds, but never below 70 %, and always goes back to Smart.
"""
import argparse
import contextlib
import datetime
import glob
import os
import select
import signal
import struct
import subprocess
import sys
import time

HID_ID = "00000DB0:00006A05"
REPORT = 65
ZONES = ("fan1", "fan2", "fan3", "waterblock", "pump")
WATERBLOCK, PUMP = 3, 4
GROUPS = {"radiator": (0, 1, 2), "waterblock": (WATERBLOCK,), "pump": (PUMP,)}

MODES = {0: "Silent", 1: "Balance", 2: "Game", 3: "custom", 4: "Default", 5: "Smart"}
BALANCE, CUSTOM, SMART = 1, 3, 5

ABORT_ABOVE = 70  # the real CPU temperature, in degrees
IDLE_BELOW = 60  # no point in starting any closer to the limit
# The last thing the cooler is told. Nobody feeds it once the script is gone, so
# it must not be left believing in an idle CPU.
LAST_TEMPERATURE = 100

# All curves share these points, so that changing a curve takes one report and
# the cooler never combines new duties with old temperatures. The real
# temperature stays below 70 and the simulated ones fall in the middle of a flat
# part, so neither jitter nor the way the cooler interpolates matters.
POINTS = (20, 70, 74, 80, 82, 84, 85)
BASELINE = (70, 70, 70, 70, 70, 70, 100)
FULL = (100,) * 7
STEPPED = (70, 70, 85, 85, 100, 100, 100)
SIMULATED_WARM, SIMULATED_HOT = 77, 83  # 85 % and 100 % on STEPPED
SIMULATED_T4 = 90

TICK = 0.25
FEED_EVERY = 2
SETTLE = 12  # seconds until the speeds have followed a new duty
SETTLE_BUILTIN = 20  # built-in modes may ramp more slowly
HOLD = 30
CHANGE = 0.10  # a smaller relative difference in speed doesn't count


# --- Reports, as in src/my_msi_driver.c ---


def temperature_report(temp):
    # 3000 is a dummy CPU frequency, the cooler doesn't care
    return struct.pack("<BBHH", 0xD0, 0x85, 3000, int(temp)).ljust(REPORT, b"\0")


def mode_reports(mode):
    zones = bytes([mode]).ljust(8, b"\0") * len(ZONES)
    return [(bytes([0xD0, op]) + zones).ljust(REPORT, b"\0") for op in (0x40, 0x41)]


def curve_reports(curves, points=POINTS):
    duties = b"".join(bytes([CUSTOM, *curve]) for curve in curves)
    temps = bytes([CUSTOM, *points]) * len(ZONES)
    return [
        (bytes([0xD0, op]) + body).ljust(REPORT, b"\0")
        for op, body in ((0x40, duties), (0x41, temps))
    ]


def describe(report):
    opcode = report[1]
    if opcode == 0x85:
        return f"CPU temperature {report[4] | report[5] << 8} °C"
    if opcode not in (0x40, 0x41):
        what = {0x31: "speeds", 0x32: "configured duties", 0x33: "configured temperatures"}
        return f"ask for the {what[opcode]} (read only)"
    title = "duties" if opcode == 0x40 else "temperatures"
    if report[2] != CUSTOM:
        return f"{title}: all zones to the built-in mode {MODES[report[2]]}"
    blocks = [report[3 + 8 * i : 10 + 8 * i] for i in range(len(ZONES))]
    if opcode == 0x41:
        return f"{title}: all curves have their points at {'/'.join(map(str, blocks[0]))} °C"
    texts = []
    for zone, duties in zip(ZONES, blocks):
        flat = len(set(duties[:6])) == 1
        texts.append(f"{zone} {duties[0] if flat else '/'.join(map(str, duties))} %")
    return f"{title}: {', '.join(texts)} (always 100 % at the last point)"


# --- The cooler ---


def find_device():
    for uevent in glob.glob("/sys/class/hidraw/hidraw*/device/uevent"):
        with open(uevent) as f:
            if HID_ID in f.read():
                return "/dev/" + uevent.split("/")[4]
    sys.exit("The MSI MEG CoreLiquid S360 was not found")


class HidAio:
    """The real cooler. Everything that reaches it goes through write()."""

    def __init__(self, path):
        self.fd = os.open(path, os.O_RDWR | os.O_CLOEXEC)

    def write(self, report):
        if os.write(self.fd, report) != len(report):
            raise OSError("the cooler took only part of a report")

    def request(self, opcode):
        """The answer to a read request, or None if there is none."""
        # An answer that came too late must not be mistaken for this one
        for _ in range(32):
            if not select.select([self.fd], [], [], 0)[0]:
                break
            os.read(self.fd, REPORT)
        self.write(bytes([0xD0, opcode]).ljust(REPORT, b"\0"))
        for _ in range(8):
            if not select.select([self.fd], [], [], 0.3)[0]:
                return None
            reply = os.read(self.fd, REPORT)
            # 0x33 is answered with 0x32 on the K360
            if len(reply) >= 42 and reply[1] in (opcode, 0x32 if opcode == 0x33 else opcode):
                return reply
        return None

    def reopen(self):
        """Find the cooler again. It gets a new device when it was reconnected."""
        with contextlib.suppress(OSError):
            os.close(self.fd)
        self.fd = -1
        try:
            path = find_device()
        except SystemExit as e:
            raise OSError(str(e)) from None
        self.fd = os.open(path, os.O_RDWR | os.O_CLOEXEC)


class SimulatedAio:
    """A cooler that behaves as expected, for the dry run and the tests."""

    FULL_SPEED = (1800, 0, 0, 2800, 3200)  # fan2 and fan3 read 0 on the S360

    def __init__(self):
        self.duties, self.points = mode_reports(SMART)
        self.temp = 40

    def write(self, report):
        if report[1] == 0x40:
            self.duties = report
        elif report[1] == 0x41:
            self.points = report
        elif report[1] == 0x85:
            self.temp = report[4]

    def zone_duty(self, zone):
        start = 2 + 8 * zone
        if self.duties[start] != CUSTOM:
            return min(100, max(40, self.temp))
        duties = self.duties[start + 1 : start + 8]
        points = self.points[start + 1 : start + 8]
        for i, point in enumerate(points):
            if self.temp <= point:
                if i == 0:
                    return duties[0]
                part = (self.temp - points[i - 1]) / (point - points[i - 1])
                return round(duties[i - 1] + part * (duties[i] - duties[i - 1]))
        return duties[-1]

    def request(self, opcode):
        self.write(bytes([0xD0, opcode]).ljust(REPORT, b"\0"))
        if opcode != 0x31:
            return bytes([0xD0, 0x32]) + (self.duties if opcode == 0x32 else self.points)[2:]
        duties = [self.zone_duty(zone) for zone in range(len(ZONES))]
        speeds = [full * duty // 100 for full, duty in zip(self.FULL_SPEED, duties)]
        reply = bytearray(REPORT)
        reply[:2] = 0xD0, 0x31
        struct.pack_into("<5H", reply, 2, *speeds)
        struct.pack_into("<5H", reply, 0x16, *duties)
        return bytes(reply)

    def reopen(self):
        pass


class DryRunAio(SimulatedAio):
    """Prints what it is sent. A temperature or request that only repeats the
    previous one is printed once."""

    def __init__(self):
        super().__init__()
        self.printed = {}

    def write(self, report):
        opcode = report[1]
        if opcode in (0x40, 0x41):
            self.printed.pop(0x85, None)
        if opcode in (0x40, 0x41) or self.printed.get(opcode) != report:
            print(f"  SEND {describe(report)}\n       {report.rstrip(bytes(1)).hex(' ')}")
        self.printed[opcode] = report
        super().write(report)


# --- The computer ---


def cpu_temperature(root="/sys/class/hwmon"):
    """The CPU temperature the daemon uses as well, or None if it can't be read."""
    temps = []
    for chip in glob.glob(os.path.join(root, "hwmon*")):
        try:
            with open(os.path.join(chip, "name")) as f:
                if f.read().strip() not in ("coretemp", "k10temp"):
                    continue
            with open(os.path.join(chip, "temp1_input")) as f:
                temp = int(f.read()) / 1000
        except (OSError, ValueError):
            return None
        if not 0 < temp < 150:
            return None
        temps.append(temp)
    return max(temps, default=None)


def device_users(path):
    """Other processes that have the device open. Needs root to see them all."""
    path = os.path.realpath(path)
    users = []
    for pid in filter(str.isdigit, os.listdir("/proc")):
        if int(pid) == os.getpid():
            continue
        with contextlib.suppress(OSError):  # it may be gone by now
            fds = f"/proc/{pid}/fd"
            if any(os.readlink(f"{fds}/{fd}") == path for fd in os.listdir(fds)):
                with open(f"/proc/{pid}/comm") as f:
                    users.append(f"{f.read().strip()} (pid {pid})")
    return users


def daemon_active():
    """Whether systemd runs the daemon, or is about to start it again."""
    try:
        state = subprocess.run(
            ["systemctl", "is-active", "my_msi_driver"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return False
    return state not in ("inactive", "failed", "unknown", "")


def is_root():
    return os.geteuid() == 0


class Stop:
    """Remembers that a signal asked to stop.

    The handler does nothing else: an exception could strike anywhere, even in
    the middle of the restore.
    """

    def __init__(self):
        self.reason = None

    def _handle(self, number, frame):
        self.reason = f"interrupted by {signal.Signals(number).name}"

    @contextlib.contextmanager
    def installed(self):
        handlers = {
            s: self._handle
            for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)
        }
        # Suspended with Ctrl-Z, nobody would watch the temperature
        handlers[signal.SIGTSTP] = signal.SIG_IGN
        previous = {s: signal.signal(s, handler) for s, handler in handlers.items()}
        try:
            yield self
        finally:
            for s, handler in previous.items():
                signal.signal(s, handler)


class Terminal:
    """The person at the keyboard, and the clock."""

    now = staticmethod(time.monotonic)
    sleep = staticmethod(time.sleep)

    def __init__(self):
        self.tty = sys.stdout.isatty()
        self.typed = b""
        self.asking = ""
        self.last_live = None

    def say(self, text=""):
        if self.tty:
            text = "\r\x1b[K" + text
        print(text, flush=True)

    def live(self, text):
        if self.tty:
            print(f"\r\x1b[K  {text}{self.asking}", end="", flush=True)
        elif self.last_live is None or self.now() - self.last_live >= 10:
            self.last_live = self.now()
            print(f"  {text}", flush=True)

    def prompt(self, question):
        if sys.stdin.isatty():
            # What was typed before the question can't be its answer
            import termios

            termios.tcflush(sys.stdin, termios.TCIFLUSH)
            self.typed = b""
        self.say(question)
        self.asking = "  > "

    def poll_line(self, timeout):
        """The next line typed, or None if there is none within the timeout."""
        if b"\n" not in self.typed:
            if not select.select([0], [], [], timeout)[0]:
                return None
            data = os.read(0, 1024)
            if not data:
                raise EOFError
            self.typed += data
        if b"\n" not in self.typed:
            return None
        line, self.typed = self.typed.split(b"\n", 1)
        self.asking = ""
        return line.decode(errors="replace")


def expected_answer(question):
    """What the owner of a healthy S360 would answer."""
    if "How many" in question:
        return "3" if "zone 1" in question else "0"
    return "y"


class ScriptedTerminal:
    """Answers by itself, in no time."""

    def __init__(self, out=None):
        self.out = out
        self.time = 0.0
        self.question = ""

    def now(self):
        return self.time

    def sleep(self, seconds):
        self.time += seconds

    def say(self, text=""):
        print(text, file=self.out or sys.stdout)

    def live(self, text):
        pass

    def prompt(self, question):
        self.question = question
        self.say(f"{question} {expected_answer(question)}")

    def poll_line(self, timeout):
        self.sleep(timeout)
        return expected_answer(self.question)


# --- The guided test ---


class Abort(Exception):
    """The test can't go on."""


class TestFailed(Exception):
    """A test showed that the cooler doesn't do what curves need."""


class Result:
    def __init__(self, title):
        self.title = title
        self.verdict = "NOT RUN"
        self.notes = []


class Speeds:
    """One answer to the speed request."""

    def __init__(self, reply):
        self.raw = reply
        self.rpm = struct.unpack_from("<5H", reply, 2)
        self.duty = struct.unpack_from("<5H", reply, 0x16)

    def __str__(self):
        return ", ".join(f"{zone} {rpm}" for zone, rpm in zip(ZONES, self.rpm)) + " rpm"


def changed(before, after):
    """-1, 0 or 1 for slower, about the same, or faster."""
    if after > before * (1 + CHANGE):
        return 1
    return -1 if after < before * (1 - CHANGE) else 0


RESTORE_FAILED = """
!!! THE COOLER COULD NOT BE SET BACK TO SMART !!!
It may be stuck at a fixed speed. Don't put any load on the computer. Now:
  1. Check the cooler's USB connection, then run
         sudo systemctl start my_msi_driver
         coreliquidctl smart
     and check with 'coreliquidctl status' that the pump is running.
  2. If that doesn't work, shut the computer down, switch the power supply off
     for ten seconds, and start again.
  3. If the pump stands still or the CPU gets hot, shut down at once."""


class GuidedTest:
    """Runs T1 to T4 on `aio`, and leaves it in Smart whatever happens.

    cpu_temp() gives the real temperature or None, and rivals() lists other
    programs that use the cooler.
    """

    def __init__(self, aio, cpu_temp, term, stop, rivals):
        self.aio = aio
        self.cpu_temp = cpu_temp
        self.term = term
        self.stop = stop
        self.rivals = rivals
        self.results = {
            "T1": Result("Readings"),
            "T2": Result("Zones"),
            "T3": Result("Temperatures"),
            "T4": Result("Mode after stop"),
        }
        self.readings = []
        self.stopped_because = None
        self.restored = False
        self.decision = "T4 did not finish, so what the daemon does when it stops is undecided."
        self.temp = None
        self.simulated = 0
        self.feeding = True
        self.told = None
        self.speeds = None
        self.need_speeds = False
        self.bad_readings = 0
        self.readback_works = False
        self.next_feed = self.next_live = 0

    def run(self):
        current = None
        try:
            self._prepare()
            for name, test in (
                ("T1", self._readings),
                ("T2", self._zones),
                ("T3", self._temperatures),
                ("T4", self._after_stop),
            ):
                current = self.results[name]
                rivals = self.rivals()
                if rivals:
                    raise Abort(
                        f"{', '.join(rivals)} started using the cooler. If it is the daemon,"
                        " use 'systemctl restart' afterwards so that its mode applies again"
                    )
                self.term.say(f"\n=== {name} {current.title} ===")
                test(current)
                if current.verdict == "NOT RUN":
                    current.verdict = "PASS"
                self.term.say(f"{name}: {current.verdict}")
                current = None
        except TestFailed as e:
            current.verdict = "FAIL"
            current.notes.append(str(e))
            self.stopped_because = f"a test failed: {e}"
        except Exception as e:
            self.stopped_because = str(e) if isinstance(e, Abort) else f"unexpected error: {e!r}"
            if isinstance(e, OSError):
                self.stopped_because = f"lost the cooler or the terminal: {e}"
            if current:
                current.verdict = "ABORTED"
        finally:
            self.restored = self._restore()
        if self.stopped_because:
            self._tell(f"\nSTOPPED: {self.stopped_because}")
        if self.restored:
            self._tell(f"\nThe cooler is back in Smart, and was told {LAST_TEMPERATURE} °C to stay on"
                       " the safe side.\nIt may be loud until you start the daemon again.")
        else:
            self._tell(RESTORE_FAILED)

    @property
    def exit_code(self):
        if not self.restored:
            return 3
        return 1 if self.stopped_because else 0

    # Restoring

    def _restore(self):
        """Nothing in here may give up early: not a signal, not a failed write."""
        for attempt in range(5):
            if attempt:
                self.term.sleep(0.5)
                with contextlib.suppress(Exception):
                    self.aio.reopen()
            if self._restore_once():
                return True
        return False

    def _restore_once(self):
        done = True
        # The temperature goes out even if the mode doesn't: with curves still
        # active it means full speed
        for report in (*mode_reports(SMART), temperature_report(LAST_TEMPERATURE)):
            try:
                self.aio.write(report)
            except Exception:
                done = False
        if done and self.readback_works:
            try:
                done = self._reads_smart() is not False
            except Exception:
                done = False
        return done

    def _reads_smart(self):
        """Whether the cooler says it is in Smart, or None if it doesn't say."""
        reply = self.aio.request(0x32)
        if reply is None:
            return None
        return all(reply[2 + 8 * i] == SMART for i in range(len(ZONES)))

    def _tell(self, text):
        """say(), for when the terminal may be gone."""
        try:
            self.term.say(text)
        except Exception:
            with contextlib.suppress(Exception):
                print(text, file=sys.stderr, flush=True)

    # Sending, waiting and asking. All of them watch the temperature.

    def _check(self):
        if self.stop.reason:
            raise Abort(self.stop.reason)
        self.temp = self.cpu_temp()
        if self.temp is None:
            raise Abort("the CPU temperature can't be read")
        if self.temp > ABORT_ABOVE:
            raise Abort(f"the CPU is at {self.temp:.1f} °C, above the limit of {ABORT_ABOVE} °C")

    def _send(self, reports):
        for report in reports:
            self._check()
            self.aio.write(report)

    def _feed(self):
        # Never less than the truth
        self.told = max(int(self.temp), self.simulated)
        self._send([temperature_report(self.told)])
        self.next_feed = self.term.now() + FEED_EVERY

    def _set(self, reports):
        """Set a mode or curves. They only take effect with a temperature."""
        self._send(reports)
        self._feed()

    def _simulate(self, temp):
        self.simulated = temp
        self._feed()

    def _read_speeds(self):
        reply = self.aio.request(0x31)
        self.speeds = Speeds(reply) if reply else None
        if self.speeds and self.speeds.rpm[PUMP]:
            self.bad_readings = 0
        elif self.need_speeds:
            self.bad_readings += 1
            if self.bad_readings >= 3:
                raise Abort("the pump reads 0 rpm" if self.speeds else "the cooler stopped answering")

    def _tick(self):
        self._check()
        now = self.term.now()
        if now >= self.next_feed:
            if self.feeding:
                self._feed()
            self.next_feed = now + FEED_EVERY
            self._read_speeds()
        if now >= self.next_live:
            self.next_live = now + 1
            text = f"CPU {self.temp:.0f} °C"
            if not self.feeding:
                text += " (cooler told nothing)"
            elif self.simulated:
                text += f" (cooler told {self.told} °C)"
            if self.speeds:
                rpm = self.speeds.rpm
                text += f" | pump {rpm[PUMP]}, fan1 {rpm[0]}, waterblock {rpm[WATERBLOCK]} rpm"
            self.term.live(text)

    def _wait(self, seconds):
        end = self.term.now() + seconds
        while self.term.now() < end:
            self._tick()
            self.term.sleep(TICK)

    def _ask(self, question, answers):
        self.term.prompt(f"{question} [{'/'.join(answers)}]")
        while True:
            self._tick()
            try:
                line = self.term.poll_line(TICK)
            except EOFError:
                raise Abort("the input was closed") from None
            if line is None:
                continue
            line = line.strip().lower()
            line = {"yes": "y", "no": "n", "quit": "q"}.get(line, line)
            if line == "q":
                raise Abort("you stopped the test")
            if line in answers:
                return line
            self.term.prompt(f"Please answer {' or '.join(answers)}, or q to stop. {question}"
                             f" [{'/'.join(answers)}]")

    def _yes(self, question):
        return self._ask(question, ("y", "n")) == "y"

    def _go(self, what):
        if not self._yes(f"Next: {what} Continue?"):
            raise Abort("you stopped the test")

    def _sample(self, label):
        """Speeds as of now, noted for the summary."""
        for _ in range(3):
            self._check()
            self._read_speeds()
            if self.speeds:
                self.readings.append((label, self.temp, self.told, self.speeds))
                self.term.say(f"{label}: {self.speeds}")
                return self.speeds
        return None

    def _measure(self, label, seconds=SETTLE):
        self._wait(seconds)
        speeds = self._sample(label)
        if speeds is None:
            raise Abort("the cooler stopped answering")
        return speeds

    # The tests

    def _prepare(self):
        self._check()
        self.term.say(f"CPU {self.temp:.0f} °C. The test stops above {ABORT_ABOVE} °C, on Ctrl-C and"
                      " when you answer q.\nIt always ends in Smart.")
        if self.temp > IDLE_BELOW:
            raise Abort(f"the CPU is at {self.temp:.0f} °C, which isn't idle. Close programs and try again")
        self._go("Smart, to make sure the way back works before anything else is changed.")
        self._set(mode_reports(SMART))
        self._wait(SETTLE)
        self.readback_works = self._reads_smart() is True
        self.term.say("The cooler confirms that it is in Smart." if self.readback_works else
                      "The cooler doesn't confirm the mode by itself, so your own check counts.")
        if not self._yes("Is the cooler running normally in Smart, with the fans spinning and no odd noise?"):
            raise Abort("Smart was not confirmed")

    def _readings(self, result):
        speeds = self._sample("Smart")
        if speeds is None:
            raise TestFailed("the cooler doesn't answer the speed request")
        result.notes.append(f"raw 0x31: {speeds.raw.hex()}")
        for zone in (PUMP, 0, WATERBLOCK):
            if not 100 <= speeds.rpm[zone] <= 7000:
                raise TestFailed(f"{ZONES[zone]} reports an implausible {speeds.rpm[zone]} rpm")
        self.need_speeds = True
        if not self._yes("Are all three radiator fans and the waterblock fan spinning?"):
            raise TestFailed("not all fans are spinning")
        if not (speeds.rpm[1] and speeds.rpm[2]):
            result.notes.append("fan2 or fan3 read 0, but all radiator fans were seen spinning")

    def _baseline(self):
        self.curves = [BASELINE] * len(ZONES)
        self._set(curve_reports(self.curves))

    def _raise(self, zone, curve):
        self.curves[zone] = curve
        self._set(curve_reports(self.curves))

    def _judge(self, group, before, after):
        """Fail unless this group got faster, and only this group."""
        for name, zones in GROUPS.items():
            for zone in zones:
                a, b = before.rpm[zone], after.rpm[zone]
                # fan2 and fan3 may not be reported
                if zone in (1, 2) and not (a or b):
                    continue
                if name == group and changed(a, b) != 1:
                    raise TestFailed(f"{ZONES[zone]} did not speed up: {a} to {b} rpm")
                if name != group and changed(a, b) != 0:
                    raise TestFailed(f"{ZONES[zone]} changed along with the {group}: {a} to {b} rpm")

    def _zones(self, result):
        self._go("all zones to 70 %.")
        self._baseline()
        base = self._measure("All zones at 70 %")
        for opcode in (0x32, 0x33):
            reply = self.aio.request(opcode)
            result.notes.append(f"raw {opcode:#x} at 70 %: {reply.hex() if reply else 'no answer'}")

        faster = []
        for zone in GROUPS["radiator"]:
            self._go(f"radiator zone {zone + 1} to 100 %. Watch and listen to the three radiator fans.")
            self._raise(zone, FULL)
            radiator = self._measure(f"Radiator zone {zone + 1} raised to 100 %")
            faster.append(int(self._ask(
                f"Radiator zone {zone + 1} was raised. How many of the three radiator fans got faster"
                " in this step?", ("0", "1", "2", "3"))))
        if faster == [1, 1, 1]:
            how = "separately"
        elif 3 in faster:
            how = "together"
        else:
            how = "in an unclear way"
        result.notes.append(f"the radiator zones act {how}: raising zones 1, 2 and 3 in turn sped up"
                            f" {faster[0]}, {faster[1]} and {faster[2]} fans")
        if sum(faster) < 3:
            raise TestFailed("not all radiator fans got faster")
        self._judge("radiator", base, radiator)

        before = radiator
        for zone, name, others in ((WATERBLOCK, "waterblock fan", "radiator fans and the pump"),
                                   (PUMP, "pump", "radiator fans and the waterblock fan")):
            self._go(f"the {name} to 100 %.")
            self._raise(zone, FULL)
            after = self._measure(f"{name.capitalize()} raised to 100 %")
            self._judge(ZONES[zone], before, after)
            if not self._yes(f"Did only the {name} get faster, while the {others} stayed as they were?"):
                raise TestFailed(f"raising the {name} was seen or heard to change something else")
            before = after
        self.waterblock_speeds = base.rpm[WATERBLOCK], after.rpm[WATERBLOCK]

    def _temperatures(self, result):
        self._go("Smart, then 70 % again, with a curve for the waterblock fan.")
        self._set(mode_reports(SMART))
        self._baseline()
        self._raise(WATERBLOCK, STEPPED)
        base = self._measure("Real temperature, waterblock curve gives 70 %")
        self._go(f"tell the cooler {SIMULATED_WARM} °C, then {SIMULATED_HOT} °C. Only the waterblock"
                 " fan should get faster, in two steps.")
        self._simulate(SIMULATED_WARM)
        warm = self._measure(f"Simulated {SIMULATED_WARM} °C, waterblock curve gives 85 %")
        self._simulate(SIMULATED_HOT)
        hot = self._measure(f"Simulated {SIMULATED_HOT} °C, waterblock curve gives 100 %")

        self._judge("waterblock", base, hot)
        speeds = [s.rpm[WATERBLOCK] for s in (base, warm, hot)]
        low, high = self.waterblock_speeds
        if changed(low, speeds[0]) or changed(high, speeds[2]):
            raise TestFailed(f"the waterblock fan ran at {speeds[0]} and {speeds[2]} rpm, but T2 measured"
                             f" {low} rpm at 70 % and {high} rpm at 100 %")
        # Half way, give or take: 85 % must be told apart from both ends
        part = (speeds[1] - speeds[0]) / (speeds[2] - speeds[0])
        if not 0.2 <= part <= 0.8:
            raise TestFailed(f"85 % was not between 70 % and 100 %: {speeds[0]}, {speeds[1]}, {speeds[2]} rpm")
        result.notes.append("the cooler reports waterblock duties of "
                            + ", ".join(f"{s.duty[WATERBLOCK]} %" for s in (base, warm, hot))
                            + " where the curve gives 70 %, 85 %, 100 %")
        if not self._yes("Did only the waterblock fan get faster?"):
            raise TestFailed("something else was seen or heard to change with the temperature")

    def _after_stop(self, result):
        reacting = []
        for mode in (SMART, BALANCE):
            name = MODES[mode]
            self._go(f"{name}, then tell the cooler {SIMULATED_T4} °C, then nothing for {HOLD} seconds.")
            self.simulated = 0
            self._set(mode_reports(mode))
            idle = self._measure(f"{name}, real temperature", SETTLE_BUILTIN)
            self._simulate(SIMULATED_T4)
            hot = self._measure(f"{name}, simulated {SIMULATED_T4} °C", SETTLE_BUILTIN)
            self.feeding = False
            self.term.say("No more updates to the cooler now. Your CPU is still being watched.")
            held = self._measure(f"{name}, {HOLD} s after the last update", HOLD)
            self.feeding = True
            faster = [z for z in range(len(ZONES)) if changed(idle.rpm[z], hot.rpm[z]) == 1]
            if not faster:
                result.notes.append(f"{name} did not speed up at a simulated {SIMULATED_T4} °C")
                continue
            reacting.append(name)
            holds = all(changed(hot.rpm[z], held.rpm[z]) >= 0 for z in faster)
            result.notes.append(
                f"{name} sped up at a simulated {SIMULATED_T4} °C ({', '.join(ZONES[z] for z in faster)}) and"
                f" {'held that speed' if holds else 'did NOT hold that speed'} once updates stopped")
        if reacting:
            self.decision = (f"{' and '.join(reacting)} depend on the temperature they are sent, so the"
                             " daemon should send 100 °C as its last action (spec 3.8).")
        else:
            self.decision = ("The built-in modes tried don't depend on the temperature they are sent, so the"
                             " daemon needs no last 100 °C (spec 3.8).")
        result.verdict = "RECORDED"

    def summary(self):
        lines = [
            "## S360 hardware test",
            "",
            f"Run on {datetime.datetime.now():%Y-%m-%d %H:%M} with `tools/aio_probe.py --guided`.",
            "",
            "| Test | Result |",
            "| --- | --- |",
        ]
        lines += [f"| {name} {r.title} | {r.verdict} |" for name, r in self.results.items()]
        lines.append("")
        if self.stopped_because:
            lines += [f"**Stopped early:** {self.stopped_because}", ""]
        verdicts = [self.results[name].verdict for name in ("T1", "T2", "T3")]
        if verdicts == ["PASS"] * 3:
            lines.append("- T1 to T3 passed: custom curves can be enabled.")
        elif "FAIL" in verdicts:
            lines.append("- A test failed: custom curves stay disabled.")
        else:
            lines.append("- T1 to T3 did not finish: custom curves stay disabled until they have passed.")
        lines.append(f"- {self.decision}")
        lines.append("- T5 (sleep and reconnect) is not part of this script.")
        if self.restored:
            lines.append(f"- Smart was restored at the end, with {LAST_TEMPERATURE} °C as the last temperature.")
        else:
            lines += ["", "```", RESTORE_FAILED.strip(), "```"]
        for name, r in self.results.items():
            if r.notes:
                lines += ["", f"### {name} {r.title}", ""] + [f"- {note}" for note in r.notes]
        if self.readings:
            lines += ["", "### Speeds in rpm", "",
                      f"| Step | CPU °C | Told °C | {' | '.join(ZONES)} |",
                      "| --- |" + " ---: |" * (2 + len(ZONES))]
            lines += [f"| {label} | {temp:.0f} | {told} | {' | '.join(map(str, s.rpm))} |"
                      for label, temp, told, s in self.readings]
        return "\n".join(lines) + "\n"


# --- Command line ---


def probe():
    aio = HidAio(find_device())
    reply = aio.request(0x31)
    if reply is None:
        sys.exit("No answer to the status request (0x31): do not enable curves")
    print("raw 0x31:", reply.hex())
    speeds = Speeds(reply)
    for zone, speed, duty in zip(ZONES, speeds.rpm, speeds.duty):
        print(f"{zone:11s} {speed:5d} rpm  {duty:3d} %")

    configured = [("duties (0x32)", 0x32), ("temperatures (0x33)", 0x33)]
    for title, opcode in configured:
        reply = aio.request(opcode)
        print(title, "- no answer" if reply is None else "")
        if reply is not None:
            for i, zone in enumerate(ZONES):
                block = reply[2 + i * 8 : 10 + i * 8]
                print(f"  {zone:11s} mode={block[0]} values={list(block[1:])}")


def dry_run():
    print("Dry run: a simulated cooler, nothing is sent. Every report is shown in hex, followed by"
          f"\nzeros up to {REPORT} bytes. The temperature and the speed request repeat every"
          f" {FEED_EVERY} seconds\nand are shown when they change. The example CPU stays at 40 °C.\n")
    test = GuidedTest(DryRunAio(), lambda: 40.0, ScriptedTerminal(), Stop(), lambda: [])
    test.run()
    print("\nDry run finished. Nothing was sent, so there are no results to keep.")
    return test.exit_code


def save_summary(path, text):
    # "x" neither overwrites an earlier result nor follows a link, as root
    with open(path, "x", encoding="utf-8") as f:
        f.write(text)
        if "SUDO_UID" in os.environ:
            os.fchown(f.fileno(), int(os.environ["SUDO_UID"]), int(os.environ["SUDO_GID"]))


def guided(summary_path):
    if not is_root():
        sys.exit("The guided test needs root: sudo python3 tools/aio_probe.py --guided")
    path = find_device()
    if daemon_active():
        sys.exit("The daemon is running and would interfere with the test. Stop it first:\n"
                 "    sudo systemctl stop my_msi_driver\n"
                 "Run the test, and start the daemon again when it is done:\n"
                 "    sudo systemctl start my_msi_driver")
    users = device_users(path)
    if users:
        sys.exit(f"The cooler is in use by {', '.join(users)}. Stop that first, and start it again"
                 " after the test.")
    with Stop().installed() as stop:
        try:
            aio = HidAio(path)
        except OSError as e:
            sys.exit(f"Cannot open the cooler: {e}")
        test = GuidedTest(aio, cpu_temperature, Terminal(), stop, lambda: device_users(path))
        test.run()
        text = test.summary()
        test._tell("\n" + text)
        try:
            save_summary(summary_path, text)
            test._tell(f"Saved to {os.path.abspath(summary_path)}. Paste it into the ticket.")
        except (OSError, ValueError) as e:
            test._tell(f"Could not save the summary ({e}). Copy it from above.")
        if test.restored:
            test._tell("\nNow start the daemon again:\n    sudo systemctl start my_msi_driver")
        else:
            # Once more, as the last thing on the screen
            test._tell(RESTORE_FAILED)
    return test.exit_code


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Show what the AIO reports. Without options it only reads and changes nothing.")
    what = parser.add_mutually_exclusive_group()
    what.add_argument("--guided", action="store_true", help="run the guided hardware test T1 to T4")
    what.add_argument("--dry-run", action="store_true",
                      help="print every report the guided test would send, without a device or root")
    parser.add_argument("--summary", metavar="FILE",
                        default=f"s360-test-{datetime.datetime.now():%Y%m%d-%H%M%S}.md",
                        help="where the guided test saves its results (default: %(default)s)")
    args = parser.parse_args(argv)
    if args.dry_run:
        return dry_run()
    if args.guided:
        return guided(args.summary)
    return probe()


if __name__ == "__main__":
    sys.exit(main())
