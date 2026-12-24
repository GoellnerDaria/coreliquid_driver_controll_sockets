"""Runs the real daemon source against a simulated cooler and CPU sensor.

The daemon is compiled with tests/stub_devices.c in place of hidapi and
libsensors, so it cannot reach a real device. Its directories are relative, so
every daemon lives in the temporary directory it is started in, and can neither
reach the installed daemon's socket nor its saved state.

    daemon = Daemon(self, curves=True)
    daemon.start("-M", "1")
    daemon.ask("STATUS")            -> "OK mode=1 temp=45 aio=1 sensor=1"
    daemon.reports(MODE_REPORT)     -> what the cooler was sent
"""
import atexit
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import time

TESTS = os.path.dirname(os.path.abspath(__file__))
SOURCE = os.path.join(TESTS, "..", "src", "my_msi_driver.c")
STUBS = os.path.join(TESTS, "stub_devices.c")

# Report types, the second byte of every report
SPEED_REPORT = 0x31
DUTY_REPORT = 0x40      # also carries the mode
TEMP_REPORT = 0x41      # the temperatures of a curve
CPU_REPORT = 0x85       # the CPU temperature
ANY_REPORT = 0

CYCLE_MS = 100          # instead of 2 s between two sensor readings
RETRY_MS = 500          # instead of 10 s between two attempts to open the cooler
WAKE_RETRY_MS = 1500    # instead of 30 s of quicker attempts after sleep
SENSOR_RETRY_MS = 600   # instead of 30 s between two searches for a sensor
PATIENCE = 5.0

_build_dir = None
_builds = {}


def build(curves=False):
    """Compile the daemon once per variant and return the path of the binary."""
    global _build_dir
    if curves not in _builds:
        if _build_dir is None:
            _build_dir = tempfile.mkdtemp(prefix="coreliquid-build-")
            atexit.register(shutil.rmtree, _build_dir, ignore_errors=True)
        binary = os.path.join(_build_dir, "daemon-curves" if curves else "daemon")
        command = [os.environ.get("CC", "gcc"), "-Wall", "-Wextra", "-Werror", "-g",
                   '-DCONTROL_DIR="run"', '-DSTATE_DIR="state"', f"-DCYCLE_MS={CYCLE_MS}",
                   f"-DAIO_RETRY_MS={RETRY_MS}", f"-DSENSOR_RETRY_MS={SENSOR_RETRY_MS}",
                   f"-DWAKE_RETRY_MS={WAKE_RETRY_MS}",
                   *(["-DENABLE_CURVES"] if curves else []),
                   *os.environ.get("CFLAGS", "").split(),
                   SOURCE, STUBS, "-o", binary]
        result = subprocess.run(command, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(f"the daemon doesn't compile:\n{result.stderr}")
        _builds[curves] = binary
    return _builds[curves]


def wait_until(condition, message="condition not met in time"):
    """Poll until `condition()` is true, and return its value."""
    deadline = time.monotonic() + PATIENCE
    while True:
        value = condition()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError(message)
        time.sleep(0.01)


class Daemon:
    """A daemon with its own cooler, sensor, socket and saved state.

    It can be stopped and started again, which keeps the saved state.
    """

    def __init__(self, test, curves=False):
        self.binary = build(curves)
        self.dir = tempfile.mkdtemp(prefix="coreliquid-")
        self.socket_path = os.path.join(self.dir, "run", "control.sock")
        self.state_path = os.path.join(self.dir, "state", "state")
        self.log_path = os.path.join(self.dir, "log")
        self.process = None
        self._plug_count = 0
        self._fail_order = 0
        self._chips_order = 0
        self._slept = 0
        os.mkdir(os.path.join(self.dir, "stub"))
        test.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        test.addCleanup(self.kill)
        self.plug_in()
        self.set_chips("k10temp")
        self.set_temperature(45)

    # --- The simulated hardware ---

    def _stub(self, name, content):
        path = os.path.join(self.dir, "stub", name)
        if content is None:
            if os.path.exists(path):
                os.unlink(path)
            return
        with open(path + ".new", "w") as f:
            f.write(f"{content}\n")
        os.replace(path + ".new", path)     # never seen half written

    def unplug(self):
        """The cooler disappears: open handles stop working for good."""
        self._stub("plugged", 0)

    def plug_in(self):
        """The cooler appears, and has to be opened again."""
        self._plug_count += 1
        self._stub("plugged", self._plug_count)

    def fail_writes(self, report=ANY_REPORT, skip=0, count=-1):
        """Make writes of a report type fail, after `skip` good ones. -1 is forever."""
        self._fail_order += 1
        self._stub("fail", f"{self._fail_order} {report:x} {skip} {count}")

    def accept_writes(self):
        self._stub("fail", None)

    def set_temperature(self, degrees):
        """The CPU temperature, or None to make readings fail."""
        self._stub("temperature", degrees)

    def set_chips(self, *prefixes):
        """The sensor chips that exist now, up to 4. Those found earlier stop working."""
        self._chips_order += 1
        self._stub("chips", " ".join([str(self._chips_order), *prefixes]))

    def break_libsensors(self, broken=True):
        """Make initialising libsensors fail, as with a faulty configuration file."""
        self._stub("libsensors", int(broken))

    def sleep(self, ms=3600 * 1000):
        """The computer has slept and is awake again. The daemon only sees the clocks."""
        self._slept += ms
        self._stub("slept", self._slept)

    def searches(self):
        """The time in ms of every search for a sensor."""
        return [int(at) for at, _ in self._logged("searches")]

    def set_speeds(self, fan1, fan2, fan3, waterblock, pump):
        self._stub("speeds", f"{fan1} {fan2} {fan3} {waterblock} {pump}")

    def attempts(self, report=ANY_REPORT):
        """Every write tried so far, as (accepted, bytes, time in ms)."""
        tried = [(result == "ok", bytes.fromhex(data), int(at))
                 for at, result, data in self._logged("reports")]
        return [entry for entry in tried if report in (ANY_REPORT, entry[1][1])]

    def reports(self, report=ANY_REPORT):
        """The reports the cooler has taken, oldest first."""
        return [data for accepted, data, _ in self.attempts(report) if accepted]

    def openings(self):
        """Every attempt to open the cooler so far, as (found, time in ms)."""
        return [(event == "open", int(at)) for at, event in self._logged("handles")
                if event != "close"]

    def open_handles(self):
        events = [event for _, event in self._logged("handles")]
        return events.count("open") - events.count("close")

    def _logged(self, name):
        try:
            with open(os.path.join(self.dir, "stub", name)) as f:
                return [line.split() for line in f if line.endswith("\n")]
        except FileNotFoundError:
            return []

    # --- The process ---

    def spawn(self, *args):
        with open(self.log_path, "a") as log:
            self.process = subprocess.Popen([self.binary, *args], cwd=self.dir,
                                            stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        return self.process

    def start(self, *args):
        """Start the daemon and wait until it answers."""
        self.spawn(*args, "startd")
        wait_until(self._answers, "the daemon doesn't answer")

    def _answers(self):
        if self.process.poll() is not None:
            raise AssertionError(f"the daemon exited:\n{self.log()}")
        try:
            return self.ask("PING") == "OK"
        except OSError:
            return False

    def stop(self):
        """Stop it like systemd does, and return the exit status."""
        self.process.send_signal(signal.SIGTERM)
        return self.process.wait(PATIENCE)

    def restart(self, *args):
        self.stop()
        self.start(*args)

    def reload(self):
        self.process.send_signal(signal.SIGHUP)

    def kill(self):
        if self.process is not None and self.process.poll() is None:
            self.process.kill()
            self.process.wait()

    def log(self):
        with open(self.log_path) as f:
            return f.read()

    def wait_cycles(self, count=2):
        """Wait until the daemon has been round its temperature loop."""
        start = len(self._logged("readings"))
        wait_until(lambda: len(self._logged("readings")) >= start + count,
                   "the temperature loop has stopped")

    # --- The socket ---

    def connect(self):
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(PATIENCE)
        try:
            client.connect(self.socket_path)
        except OSError:
            client.close()
            raise
        return client

    def ask(self, line):
        """Send one request line and return the answer without its newline."""
        return self.ask_raw(line.encode() + b"\n")

    def ask_raw(self, *pieces, pause=0.02, hang_up=False):
        """Send bytes in as many writes as given, and return the answer."""
        with self.connect() as client:
            for index, piece in enumerate(pieces):
                if index:
                    time.sleep(pause)
                client.sendall(piece)
            if hang_up:
                client.shutdown(socket.SHUT_WR)
            answer = b""
            while not answer.endswith(b"\n"):
                chunk = client.recv(4096)
                if not chunk:
                    break
                answer += chunk
        return answer.decode().rstrip("\n")

    # --- The saved state ---

    def saved_state(self):
        try:
            with open(self.state_path) as f:
                return f.read()
        except FileNotFoundError:
            return None

    def write_state(self, content):
        os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
        with open(self.state_path, "wb") as f:
            f.write(content if isinstance(content, bytes) else content.encode())

    def block_saving(self):
        """Make saving fail, for root too, and leave the saved state alone."""
        os.makedirs(self.state_path + ".tmp")

    def allow_saving(self):
        os.rmdir(self.state_path + ".tmp")
