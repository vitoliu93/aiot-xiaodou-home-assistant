"""Manage the device's saved Wi-Fi networks over USB, without rebuilding the firmware.

  uv run --with pyserial firmware/tools/wifi.py add "<ssid>" "<password>"
  uv run --with pyserial firmware/tools/wifi.py del "<ssid>"
  uv run --with pyserial firmware/tools/wifi.py list

The device keeps up to 8 added networks in NVS, besides the ones in sdkconfig,
and joins the known network with the strongest signal. --port picks the serial
port; the default is the first /dev/cu.usbmodem*.
"""

import argparse
import glob
import sys
import time

import serial


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port")
    ap.add_argument("command", choices=["add", "del", "list"])
    ap.add_argument("args", nargs="*")
    a = ap.parse_args()
    port = a.port or next(iter(sorted(glob.glob("/dev/cu.usbmodem*"))), None)
    if not port:
        print("no device on USB", file=sys.stderr)
        return 1
    quoted = ['"' + x.replace("\\", "\\\\").replace('"', '\\"') + '"' for x in a.args]
    line = " ".join(["wifi", a.command, *quoted])
    with serial.Serial(port, 115200, timeout=0.2) as s:
        s.write((line + "\n").encode())
        end, ok = time.time() + 3, False
        while time.time() < end:
            out = s.readline().decode(errors="replace").rstrip()
            if out.startswith("wifi:"):
                print(out[5:].strip())
                ok = True
                if a.command != "list" or "connected" in out:
                    break
    if not ok:
        print("no answer from the device (another program may hold the serial port)", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
