#!/usr/bin/env python3
"""Show what the AIO reports. Only sends read requests, so it changes nothing.

    sudo python3 tools/aio_probe.py

Safe to run while the daemon is up. Use it to confirm the speed and curve
layouts on the S360 before building the daemon with -DENABLE_CURVES.
"""
import glob
import os
import select
import struct
import sys

HID_ID = "00000DB0:00006A05"
REPORT = 65
ZONES = ("fan1", "fan2", "fan3", "waterblock", "pump")


def find_device():
    for uevent in glob.glob("/sys/class/hidraw/hidraw*/device/uevent"):
        with open(uevent) as f:
            if HID_ID in f.read():
                return "/dev/" + uevent.split("/")[4]
    sys.exit("The MSI MEG CoreLiquid S360 was not found")


def request(fd, opcode):
    os.write(fd, bytes([0xD0, opcode]).ljust(REPORT, b"\0"))
    for _ in range(8):
        if not select.select([fd], [], [], 0.3)[0]:
            return None
        reply = os.read(fd, REPORT)
        # 0x33 is answered with 0x32 on the K360
        if len(reply) >= 42 and reply[1] in (opcode, 0x32 if opcode == 0x33 else opcode):
            return reply
    return None


def main():
    fd = os.open(find_device(), os.O_RDWR)
    reply = request(fd, 0x31)
    if reply is None:
        sys.exit("No answer to the status request (0x31): do not enable curves")
    print("raw 0x31:", reply.hex())
    speeds = struct.unpack_from("<5H", reply, 2)
    duties = struct.unpack_from("<5H", reply, 0x16)
    for zone, speed, duty in zip(ZONES, speeds, duties):
        print(f"{zone:11s} {speed:5d} rpm  {duty:3d} %")

    configured = [("duties (0x32)", 0x32), ("temperatures (0x33)", 0x33)]
    for title, opcode in configured:
        reply = request(fd, opcode)
        print(title, "- no answer" if reply is None else "")
        if reply is not None:
            for i, zone in enumerate(ZONES):
                block = reply[2 + i * 8 : 10 + i * 8]
                print(f"  {zone:11s} mode={block[0]} values={list(block[1:])}")


if __name__ == "__main__":
    main()
