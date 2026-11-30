import glob
import json
import os
import re
import select
import subprocess
import sys
import time

DURATION = int(sys.argv[1]) if len(sys.argv) > 1 else 60
OUT = os.path.expanduser("~/airpods-usb-report.txt")

STEPS = [
    "turn the Digital Crown up, then down",
    "press the Crown once, twice, then three times",
    "press the listening mode button a few times (ANC / Transparency / Adaptive)",
    "press and hold the listening mode button",
    "lift one ear cup off, then put it back",
    "take them off completely, wait 5 seconds, put them back on",
]

LOG_KEYS = ["airpods", "05ac", "1117", "usb-audio", "snd-usb", "snd_usb", "clock source", "sample rate"]


def sh(*cmd):
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        return (res.stdout + res.stderr).strip() or "(no output)"
    except FileNotFoundError:
        return f"({cmd[0]} not installed)"
    except subprocess.TimeoutExpired:
        return "(timed out)"


def read(path, binary=False):
    try:
        with open(path, "rb" if binary else "r") as f:
            return f.read()
    except OSError as err:
        return None if binary else f"(unreadable: {err})"


def usb_names():
    """Kernel names (like 9-6) of plugged-in AirPods."""
    return [
        os.path.basename(dev)
        for dev in sorted(glob.glob("/sys/bus/usb/devices/*"))
        if read(dev + "/idVendor").strip() == "05ac" and "AirPods" in read(dev + "/product")
    ]


def matching_lines(text, keys, limit=150):
    lines = [line for line in text.splitlines() if any(k in line.lower() for k in keys)]
    return "\n".join(lines[-limit:])


def kernel_log(names):
    keys = LOG_KEYS + [f"{n}:".lower() for n in names]
    found = matching_lines(sh("journalctl", "-k", "-b", "--no-pager", "-o", "short-monotonic"), keys)
    return found or matching_lines(sh("dmesg"), keys) or "(no matching kernel messages, or no permission to read them)"


def airpods_cards():
    return re.findall(r"^\s*(\d+) \[[^\]]*\]: .*AirPods", read("/proc/asound/cards"), re.M)


def card_report(num):
    card = f"/proc/asound/card{num}"
    entries = sorted(os.listdir(card)) if os.path.isdir(card) else []
    stream = read(card + "/stream0") if "stream0" in entries else (
        "(missing: the kernel set up no playback stream for this card)")
    access = []
    for node in [f"/dev/snd/controlC{num}"] + sorted(glob.glob(f"/dev/snd/pcmC{num}D*")):
        ok = os.access(node, os.R_OK | os.W_OK)
        access.append(f"{node}: {'read/write ok' if ok else 'NO ACCESS for you'}")
    return (f"entries: {' '.join(entries)}\n\nstream0:\n{stream}\n\n"
            + ("\n".join(access) or "(no /dev/snd nodes for this card)"))


def pipewire_objects():
    raw = sh("pw-dump")
    try:
        objects = json.loads(raw)
    except ValueError:
        return raw[:2000]
    keep = []
    for obj in objects:
        props = (obj.get("info") or {}).get("props") or {}
        if any("AirPods" in str(v) for v in props.values()):
            keep.append({"id": obj.get("id"), "type": obj.get("type"), "props": props})
    return json.dumps(keep, indent=1) if keep else "(PipeWire has no AirPods objects)"


def airpods_hidraws():
    """(device path, sysfs dir, uevent text) for every AirPods hidraw node."""
    for node in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        uevent = read(node + "/device/uevent")
        if "AirPods" in uevent:
            yield "/dev/" + os.path.basename(node), node, uevent


def input_device_blocks():
    return [b for b in read("/proc/bus/input/devices").split("\n\n") if "AirPods" in b]


def hexdump(data):
    return "\n".join(
        f"  {i:04x}: " + " ".join(f"{b:02x}" for b in data[i:i + 16])
        for i in range(0, len(data), 16)
    )


def record(hidraws, out):
    fds = {}
    for dev, _, _ in hidraws:
        try:
            fds[os.open(dev, os.O_RDONLY | os.O_NONBLOCK)] = dev
        except OSError as err:
            out.write(f"could not open {dev}: {err}\n")
    if not fds:
        out.write("(nothing to record)\n")
        return 0
    print(f"\nRecording for {DURATION} seconds. While it runs:")
    for i, step in enumerate(STEPS, 1):
        print(f"  {i}. {step}")
    start = time.monotonic()
    count = 0
    while (left := DURATION - (time.monotonic() - start)) > 0:
        ready, _, _ = select.select(list(fds), [], [], min(left, 1.0))
        for fd in ready:
            try:
                data = os.read(fd, 4096)
            except BlockingIOError:
                continue
            except OSError as err:
                data, why = b"", str(err)
            else:
                why = "no more data"
            if not data:
                out.write(f"{fds[fd]} stopped: {why}\n")
                os.close(fd)
                del fds[fd]
                continue
            count += 1
            line = f"{time.monotonic() - start:8.3f}s {fds[fd]} [{len(data)}] {data.hex(' ')}"
            out.write(line + "\n")
            print(line)
        if not fds:
            break
    for fd in fds:
        os.close(fd)
    return count


def main():
    names = usb_names()
    cards = airpods_cards()
    hidraws = list(airpods_hidraws())
    readable = [dev for dev, _, _ in hidraws if os.access(dev, os.R_OK)]
    pipewire = pipewire_objects()
    bluetooth = sh("bluetoothctl", "devices", "Connected")

    summary = [
        f"plugged in (USB): {'yes, ' + ', '.join(names) if names else 'NO'}",
        f"sound card: {', '.join('card ' + c for c in cards) or 'NO'}",
        "kernel playback stream: " + (
            "yes" if any(os.path.exists(f"/proc/asound/card{c}/stream0") for c in cards) else "NO"),
        "in PipeWire: " + ("yes" if "alsa_output" in pipewire else "NO"),
        "data channel readable: " + ("yes" if readable else "NO"
                                     + (" (unplug and replug the cable so the udev rule applies)"
                                        if hidraws else "")),
        "Bluetooth connected: " + ("yes" if "AirPods" in bluetooth else "NO"),
    ]
    print("\n".join(summary))

    with open(OUT, "w") as out:
        def section(title, body):
            out.write(f"\n===== {title}\n{body}\n")

        section("Summary", "\n".join(summary))
        section("USB devices", sh("lsusb"))
        section("Apple USB descriptors (lsusb -v -d 05ac:)", sh("lsusb", "-v", "-d", "05ac:"))
        section("Kernel log (AirPods / USB audio)", kernel_log(names))
        section("Input devices", "\n\n".join(input_device_blocks()) or "(no AirPods input devices)")

        for dev, node, uevent in hidraws:
            desc = read(node + "/device/report_descriptor", binary=True)
            st = os.stat(dev)
            section(f"{dev} uevent (mode {oct(st.st_mode & 0o777)}, gid {st.st_gid})", uevent.strip())
            section(f"{dev} report descriptor ({len(desc or b'')} bytes)",
                    hexdump(desc) if desc else "(unreadable)")
        if not hidraws:
            section("HID", "(no AirPods hidraw devices; are they plugged in?)")

        section("Sound cards", read("/proc/asound/cards"))
        for num in cards:
            section(f"card {num}", card_report(num))
        section("PipeWire AirPods objects", pipewire)
        section("PipeWire", sh("wpctl", "status"))
        section("WirePlumber warnings", sh("journalctl", "--user", "-b", "-u", "wireplumber",
                                           "-p", "warning", "--no-pager", "-n", "80"))
        section("PipeWire warnings", sh("journalctl", "--user", "-b", "-u", "pipewire",
                                        "-p", "warning", "--no-pager", "-n", "80"))
        section("Bluetooth (connected)", bluetooth)

        section("Live HID reports", "")
        count = record(hidraws, out)
        out.write(f"\n({count} reports)\n")

    print(f"\nSaved {OUT}")


if __name__ == "__main__":
    main()
