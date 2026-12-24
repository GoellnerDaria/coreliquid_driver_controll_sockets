# coreliquid_driver


A simple linux driver for MSI MEG Coreliquid S360 AIO watercooling

## About this fork
This is a fork of [sarzeaud/coreliquid_driver](https://github.com/sarzeaud/coreliquid_driver).

Upstream, the cooling mode is fixed when the program starts: changing it means
restarting the daemon. This fork adds a **control socket**, a Unix socket the
running daemon listens on, so that other programs can interface with it — read
the current mode and CPU temperature, or switch the cooling mode on the fly,
without a restart. See [Control socket](#control-socket) below for the protocol.

Everything else behaves as upstream; the rest of this README describes the
driver as a whole.

## Why
Having unsuccessfully tried to use liquidctl (https://github.com/liquidctl/liquidctl) 
to drive my MSI MEG coreliquid AIO watercooling under linux (specifically Debian 12), 
I decided to build mine. I don't care about the display on this AIO, I just want it 
to react to CPU temperature. I only allow 5 predefined modes to make the link between 
temperature and fan and pump speed:
    SILENT = 0,
    BALANCE = 1,
    GAME = 2,
    DEFAULT = 4,
    SMART = 5.
In this first version, the CUSTOMIZE = 3 mode is not allowed, as the 5 others
should do the job. Here are pictures from the MSI soft for Windows, showing the link
between temperature and fan speeds for three modes.

![SILENT mode](pictures/silent.png)

![BALANCE mode](pictures/balance.png)

![GAME mode](pictures/game.png)

## Compilation
You need to install libsensors-dev and libhidapi-dev to compile. Then, it is as simple as:

```bash
gcc my_msi_driver.c -lhidapi-hidraw -lsensors -o /where/you/want/my_msi_driver
```

Here, I use libhidapi-hidraw, but I guess it would work as well with libhidapi-libusb0.
I choose the primer because it seems to be the recommanded one these days.

## Usage
my_msi_driver **-M** *mode* [ **startd** ]

**-M** sets the cooling mode to *mode*. For the daemon this is only the default,
used until a mode or custom profile has been chosen over the control socket: from
then on the choice is kept in `/var/lib/coreliquid/state` and wins over **-M**,
across restarts and reboots. To go back to **-M**, delete that file and restart
the daemon. A damaged file is ignored, and **-M** applies. Without **startd**,
**-M** always applies.

Earlier versions kept the mode in `/var/lib/coreliquid/mode` and curves in
`/var/lib/coreliquid/curves`. Both are ignored now, so after an upgrade the daemon
starts with **-M** until you choose a mode again. You can delete them.

**startd** starts the driver daemon. This should rather be done through systemctl (see below).

Without **startd**, the program fails with exit code 1 when there is no cooler. The
daemon starts anyway and keeps looking for it, see
[When the cooler is disconnected](#when-the-cooler-is-disconnected). Nor does it exit
for lack of a CPU temperature sensor, see
[When the CPU temperature can't be read](#when-the-cpu-temperature-cant-be-read). It
runs until it is stopped, and then exits with code 0.

## Daemon
If you want this program to run as a daemon on your system, just:

```bash
sudo cp my_msi_driver.service /etc/systemd/system/
```

In this file, you **must** replace the ExecStart path with where you put the
executable before the first start, and choose your default cooling mode. Then run:

```bash
sudo systemctl daemon-reload
sudo systemctl enable my_msi_driver.service
```

The driver will start as a daemon on next boot. If you want it to run at once:

```bash
sudo systemctl start my_msi_driver
```

## Control socket
While running as a daemon, the driver listens on a Unix socket at
`/run/coreliquid/control.sock`, so that the cooling mode can be changed without
restarting it. The socket belongs to the `coreliquid` group and is only readable
by root if that group doesn't exist, so create it and add yourself to it:

```bash
sudo groupadd -f coreliquid
sudo usermod -aG coreliquid $USER
```

You need to log out and back in for the new group to apply.

The protocol is one line of text per connection, ending with a newline and at most
255 bytes long. The daemon answers with a single line starting with either `OK` or
`ERR`:

| Command | Answer | Effect |
| --- | --- | --- |
| `MODE `*n* | `OK` | Sets the cooling mode, same values as **-M**, and keeps it across restarts. `OK saved=0` if it is active but couldn't be saved. |
| `STATUS` | `OK mode=5 temp=42 aio=1 sensor=1` | Current mode and last CPU temperature read, `aio=0` while the cooler is disconnected, `sensor=0` and `temp=0` while the CPU temperature can't be read, `profile=`*id* in mode 3, plus fan and pump speeds once the AIO has reported them |
| `PING` | `OK` | Checks that the daemon is alive |
| `CAPS` | `OK version=4 modes=0,1,2,4,5 persist=1 curves=0 rpm=1` | What this daemon supports |
| `PROFILE `*id radiator waterblock pump* | `OK` | Applies a custom profile and keeps it like a mode, with `-DENABLE_CURVES` only |
| `GETPROFILE` | `OK id=... radiator=... waterblock=... pump=...` | Reads back the last custom profile, with `-DENABLE_CURVES` only |

A mode or profile that the cooler doesn't take is answered with
`ERR cooler not connected`, and the previous one stays active and saved.

`systemctl reload` re-reads the saved state without restarting the daemon, and
applies it if it differs from what is running. If the
`coreliquid` group is created after the daemon started, the socket picks it up
within 30 seconds.

### When the cooler is disconnected

As soon as the cooler doesn't take a report, `STATUS` answers `aio=0` and leaves the
speeds out. The daemon keeps reading the temperature and answering clients, and tries
to open the cooler again: within one cycle at first, then every 10 seconds. Once the
cooler has taken the active mode or profile again, `STATUS` answers `aio=1`. A cooler
that is found but refuses reports stays at `aio=0`.

Meanwhile `MODE` and `PROFILE` are refused with `ERR cooler not connected` and nothing
is saved, so what was active before is what comes back. The journal gets one line when
the cooler is lost and one when it is back, not one per attempt.

### When the CPU temperature can't be read

The temperature comes from `temp1` of a `coretemp` or `k10temp` chip. After three failed
readings in a row, about 6 seconds, the daemon tells the cooler 100 °C, so that it cools
as if the CPU were hot, and `STATUS` answers `temp=0 sensor=0`. The first two failures
are bridged with the last good reading. A reading below 1 °C or above 150 °C can't be
true and counts as failed.

The same happens at once if there is no usable reading when the daemon starts. Until a
reading succeeds, the daemon tries the sensor it knows every 2 seconds and searches for
one every 30 seconds, so a kernel module that is loaded later is found. Everything else
keeps working, and normal operation returns by itself. The journal gets one line when
the readings are lost and one when they are back.

### After sleep

When the computer wakes up, the daemon applies the active mode or profile again within
2 seconds, because the cooler may have lost it. If the cooler isn't back yet, the daemon
tries again every 2 seconds for the first 30 seconds, then every 10 seconds as usual. The
journal gets one line per wake-up.

### Custom profiles (experimental)

Custom profiles are refused unless the daemon is built with `-DENABLE_CURVES`. The
report format comes from liquidctl's driver for the MPG K360, and has not been
confirmed on the S360.

A profile is an ID and three curves: radiator fans, waterblock fan and pump. The ID
is 1 to 36 letters, digits, `_` or `-`, and is only stored and reported. A curve is
seven *temperature*:*duty* points joined by commas. Every curve needs ascending
temperatures, 100 % at 85 °C or below, and at least 60 % for the pump or 20 % for
the fans. If any part is invalid, nothing changes.

```bash
coreliquidctl raw PROFILE quiet \
    30:25,40:35,50:45,60:60,70:75,75:85,80:100 \
    30:30,40:40,50:50,60:60,70:75,75:85,80:100 \
    30:60,40:70,50:75,60:85,70:100,75:100,80:100
```

So that the fans don't surge with every short temperature spike, a profile passes a rise
on at once but cools down by at most 1 °C every 2 seconds. This also applies when a lost
CPU sensor is back: coming down from the assumed 100 °C can take around two minutes.
`STATUS` always shows the real temperature, and built-in modes always get it. The
cooldown starts over from the real temperature after sleep, and when you switch to a
profile from a built-in mode.

`STATUS` reports mode 3 while a profile is active. `MODE 3` itself is refused: a
profile is only entered with `PROFILE`.

Before enabling it, run the guided hardware test. It needs an idle CPU, about ten
minutes, and somebody who can see and hear the fans:

```bash
python3 tools/aio_probe.py --dry-run          # what it would send, no device needed
sudo systemctl stop my_msi_driver             # the daemon would interfere
sudo python3 tools/aio_probe.py --guided
sudo systemctl start my_msi_driver
```

| Test | What it does |
| --- | --- |
| T1 Readings | Checks that the pump and fans report plausible speeds |
| T2 Zones | Raises one zone at a time and checks that only its group speeds up |
| T3 Temperatures | Simulates a hotter CPU and checks that the waterblock fan follows its curve |
| T4 Mode after stop | Records whether Smart and Balance react to a simulated hot CPU, and hold that speed once updates stop |

It first makes sure that Smart can be restored. For T2 and T3 every zone then
starts at 70 % and is only ever raised, the pump last. The CPU temperature is
shown throughout, and the test stops above 70 °C, when the temperature can't be
read, when a test fails, on `q` and on Ctrl-C. However it ends, it goes back to
Smart and tells the cooler 100 °C, so it may be loud until the daemon runs again.
Only killing the script with `kill -9` prevents that. If so, start the daemon and
run `coreliquidctl smart`.

The results are printed and saved to `s360-test-<date>.md` in the current
directory, or to the file given with `--summary`. Leave curves disabled unless T1,
T2 and T3 passed.

Without options, `sudo python3 tools/aio_probe.py` only reads the speeds and the
configured curves. That is safe while the daemon is running.

If the daemon is killed or crashes in mode 3, the duties hold at the last
temperature it sent until something restarts it. A normal stop returns to Smart.

For instance:

```bash
echo MODE 0 | nc -U /run/coreliquid/control.sock
```

The daemon serves control clients between two temperature readings, so a command
can take up to 2s to be answered.

You rarely need to speak the protocol by hand, though: see
[Command line client](#command-line-client) below.

## Command line client

Talking to the socket by hand gets old quickly, so `coreliquidctl` wraps it in a
plain command. It is a POSIX shell script with no dependency beyond one of
`socat`, `nc` or `python3`, whichever your system already has.

### Install

```bash
sudo install -m 755 coreliquidctl /usr/local/bin/
```

The name is deliberately not `coreliquid`: that is the daemon binary, and the
two live side by side in `/usr/local/bin`.

Fish users can also install the completions, which offer the mode names, the
mode numbers after `mode`, and the protocol lines after `raw`:

```bash
install -m 644 completions/coreliquidctl.fish ~/.config/fish/completions/
# or, system wide:
sudo install -m 644 completions/coreliquidctl.fish /usr/share/fish/vendor_completions.d/
```

### Use

```bash
coreliquidctl            # status, the default with no argument
mode: game (2)
temp: 41 C

coreliquidctl game       # switch cooling mode
coreliquidctl silent
coreliquidctl ping
daemon alive
```

While a custom profile is active, the status also has a line with its ID. While the
cooler is disconnected or the CPU temperature can't be read, it ends with a line saying so:

```bash
coreliquidctl
mode: game (2)
temp: 41 C
cooler: not connected, check its USB cable (the daemon keeps retrying)
```

Without a CPU temperature, it reads `temp: unknown`.

Every mode has a one-letter alias, taken from the first letter of its name:

| Command | Alias | Mode |
| --- | --- | --- |
| `status` | `st` | — |
| `silent` | `s` | 0 |
| `balance` | `b` | 1 |
| `game` | `g` | 2 |
| `default` | `d` | 4 |
| `smart` | `m`, `sm` | 5 |
| `ping` | `p` | — |

Note that `s` is **silent**, not smart and not status. Smart is `m`, and status
is `st` or simply no argument at all.

Two commands take an argument: `coreliquidctl mode `*n* sets a mode by number,
for the same values as **-M**, and `coreliquidctl raw `*line* sends one protocol
line unchanged, which is how you reach anything this script does not know about
yet.

The client exits non-zero when the daemon answers `ERR`, or when it cannot be
reached at all, so it composes in scripts:

```bash
coreliquidctl game || echo "the AIO did not take it" >&2
```

`CORELIQUID_SOCK` overrides the socket path, which is useful against a stub
daemon when you develop without the hardware.

### When it cannot connect

The socket is `root:coreliquid` mode 0660, so the two failures you will actually
meet are a stopped daemon and a missing group. `coreliquidctl` tells them apart
and says what to do, including the case that catches everyone once: you have
been added to the `coreliquid` group, but your session started before that, and
a running process never picks up groups granted after it started. Re-running
`usermod` does nothing there. Either start a subshell that has the group, with
`newgrp coreliquid`, or use `sudo`. Logging out and back in fixes it for good.

## Tests

```bash
python3 -m unittest discover -s tests
```

They need no cooler, and are safe to run next to an installed daemon. The daemon's
tests compile the real source against a simulated cooler and CPU sensor
(`tests/stub_devices.c`) instead of hidapi and libsensors, with simulated sleep, so they do need gcc and
the headers of both libraries.
