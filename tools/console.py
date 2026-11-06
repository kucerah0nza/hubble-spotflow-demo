#!/usr/bin/env python3
# Copyright (c) 2026 Spotflow s.r.o.
# SPDX-License-Identifier: Apache-2.0
"""
Read the device console and print it with host timestamps, optionally teeing to a file.

    tools/console.py                          # auto-detect the XDS110 application UART
    tools/console.py /dev/cu.usbmodemXXXX1 --log logs/console.log

The XDS110 enumerates two ports; the application UART is the one whose name sorts first.
Host timestamps matter here: they are what a packet's cloud arrival time is compared
against when measuring delivery delay.
"""

import argparse
import datetime
import pathlib
import sys
import time

import serial
import serial.tools.list_ports


def find_port():
    ports = sorted(p.device for p in serial.tools.list_ports.comports()
                   if "XDS110" in (p.description or ""))
    if not ports:
        raise serial.SerialException("no XDS110 attached")
    return ports[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("port", nargs="?", help="serial port (default: auto-detect)")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--log", help="also append lines to this file")
    args = parser.parse_args()

    if args.log:
        pathlib.Path(args.log).parent.mkdir(parents=True, exist_ok=True)
    log = open(args.log, "a", buffering=1) if args.log else None

    def emit(text):
        stamp = datetime.datetime.now().astimezone().isoformat(timespec="milliseconds")
        print(f"{stamp} {text}", flush=True)
        if log:
            log.write(f"{stamp} {text}\n")

    # The board gets unplugged and moved during a measurement; keep reopening rather than
    # ending a multi-hour log. Only the transitions are logged, so gaps in the console are
    # explained without a line every retry.
    connected = None
    while True:
        try:
            port = args.port or find_port()
            with serial.Serial(port, args.baud, timeout=1) as ser:
                emit(f"# console connected on {port}")
                connected = True
                while True:
                    line = ser.readline()
                    if line:
                        emit(line.decode(errors="replace").rstrip())
        except (serial.SerialException, OSError) as e:
            if connected is not False:
                emit(f"# console lost: {e}")
                connected = False
            time.sleep(5)


if __name__ == "__main__":
    main()
