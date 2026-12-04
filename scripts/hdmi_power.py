#!/usr/bin/env python3
"""HDMI output power for the cover display: hdmi_power.py on|off|query.

Works with either display stack:
- vc4 KMS (dtoverlay=vc4-kms-v3d): blanks the fbdev console framebuffer with
  FBIOBLANK (POWERDOWN), which the DRM fbdev emulation turns into DPMS off:
  the HDMI signal stops, so the converter goes to power saving. Needs only
  access to /dev/fb0 (group video). Query reads the connector's dpms state.
- legacy firmware framebuffer: vcgencmd display_power, as before.

`query` prints "hdmi_power=1" or "hdmi_power=0" (HdmiPower reads the last
character). Exit status 0 on success.
"""
import fcntl
import glob
import os
import subprocess
import sys

FBIOBLANK = 0x4611
FB_BLANK_UNBLANK = 0
FB_BLANK_POWERDOWN = 4


def kms_connector():
    paths = sorted(glob.glob("/sys/class/drm/card*-HDMI-A-1"))
    return paths[0] if paths else None


def main(argv):
    if len(argv) != 2 or argv[1] not in ("on", "off", "query"):
        print("usage: hdmi_power.py on|off|query", file=sys.stderr)
        return 2
    cmd = argv[1]
    conn = kms_connector()
    if conn is None:                                  # legacy firmware stack
        if cmd == "query":
            out = subprocess.run(["vcgencmd", "display_power"], capture_output=True,
                                 text=True).stdout.strip()
            print("hdmi_power=" + (out[-1:] if out[-1:] in ("0", "1") else "1"))
            return 0
        return subprocess.run(["vcgencmd", "display_power",
                               "1" if cmd == "on" else "0"],
                              stdout=subprocess.DEVNULL).returncode
    if cmd == "query":
        with open(os.path.join(conn, "dpms")) as fh:
            print("hdmi_power=" + ("1" if fh.read().strip() == "On" else "0"))
        return 0
    fd = os.open("/dev/fb0", os.O_RDWR)
    try:
        fcntl.ioctl(fd, FBIOBLANK, FB_BLANK_UNBLANK if cmd == "on" else FB_BLANK_POWERDOWN)
    finally:
        os.close(fd)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
