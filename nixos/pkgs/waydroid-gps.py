import json
import logging
import os
import select
import signal
import socket
import subprocess
import sys
import time

GPSD_HOST = os.environ.get("GPSD_HOST", "127.0.0.1")
GPSD_PORT = int(os.environ.get("GPSD_PORT", "2947"))
LXC_PATH = os.environ.get("WAYDROID_LXC_PATH", "/var/lib/waydroid/lxc")
PROVIDER = os.environ.get("WAYDROID_GPS_PROVIDER", "gps")
MIN_INTERVAL = float(os.environ.get("WAYDROID_GPS_INTERVAL", "0.5"))
RETRY_SECONDS = 5.0
SHELL_UID = "2000"

ANDROID_ENV = {
    "PATH": "/product/bin:/apex/com.android.runtime/bin:/apex/com.android.art/bin:"
            "/system_ext/bin:/system/bin:/system/xbin:/odm/bin:/vendor/bin:/vendor/xbin",
    "ANDROID_ROOT": "/system",
    "ANDROID_DATA": "/data",
    "ANDROID_STORAGE": "/storage",
    "ANDROID_ART_ROOT": "/apex/com.android.art",
    "ANDROID_I18N_ROOT": "/apex/com.android.i18n",
    "ANDROID_TZDATA_ROOT": "/apex/com.android.tzdata",
    "ANDROID_RUNTIME_ROOT": "/apex/com.android.runtime",
}

MARK = b"__waydroid_gps_done__"

log = logging.getLogger("waydroid-gps")


class ShellError(Exception):
    pass


def container_state():
    """RUNNING, FROZEN, STOPPED, ... as lxc-info reports it."""
    try:
        out = subprocess.run(
            ["lxc-info", "-P", LXC_PATH, "-n", "waydroid", "-sH"],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "STOPPED"
    return out.stdout.strip() or "STOPPED"


class AndroidShell:
    """A /system/bin/sh inside the container that we feed commands to."""

    def __init__(self):
        self.proc = None
        self.buf = b""

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def start(self):
        self.stop()
        cmd = [
            "lxc-attach", "-P", LXC_PATH, "-n", "waydroid", "--clear-env",
            "--uid=" + SHELL_UID, "--gid=" + SHELL_UID,
        ]
        for key, value in ANDROID_ENV.items():
            cmd += ["--set-var", f"{key}={value}"]
        cmd += ["--", "/system/bin/sh"]
        self.proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        self.buf = b""

    def stop(self):
        if self.proc is None:
            return
        if self.proc.poll() is None:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.proc = None
        self.buf = b""

    def run(self, line, timeout=10.0):
        """Run one command line; return (exit status, output)."""
        if not self.alive():
            raise ShellError("shell is not running")
        script = f"{line}; s=$?; echo; echo {MARK.decode()} $s\n".encode()
        try:
            self.proc.stdin.write(script)
            self.proc.stdin.flush()
        except OSError as e:
            self.stop()
            raise ShellError(f"could not write to shell: {e}")

        fd = self.proc.stdout.fileno()
        deadline = time.monotonic() + timeout
        while True:
            at = self.buf.find(b"\n" + MARK + b" ")
            if at != -1:
                end = self.buf.find(b"\n", at + 1)
                if end != -1:
                    output = self.buf[:at].decode(errors="replace").strip()
                    status = int(self.buf[at + 1 + len(MARK):end].strip() or b"1")
                    self.buf = self.buf[end + 1:]
                    return status, output
            left = deadline - time.monotonic()
            if left <= 0:
                self.stop()
                raise ShellError(f"timed out: {line}")
            ready, _, _ = select.select([fd], [], [], left)
            if not ready:
                continue
            chunk = os.read(fd, 4096)
            if not chunk:
                self.stop()
                raise ShellError("shell exited")
            self.buf += chunk


class Bridge:
    def __init__(self):
        self.shell = AndroidShell()
        self.ready = False
        self.next_try = 0.0
        self.last_push = 0.0

    def _setup(self):
        status, out = self.shell.run("getprop sys.boot_completed")
        if out.strip() != "1":
            log.debug("Android has not finished booting")
            return False

        status, out = self.shell.run("cmd appops set com.android.shell android:mock_location allow")
        if status != 0:
            log.warning("could not allow mock locations: %s", out)
            return False

        self.shell.run(f"cmd location providers remove-test-provider {PROVIDER} >/dev/null 2>&1")
        status, out = self.shell.run(
            f"cmd location providers add-test-provider {PROVIDER}"
            " --requiresSatellite --supportsAltitude --supportsSpeed --supportsBearing"
        )
        if status != 0:
            log.warning("could not add the %s test provider: %s", PROVIDER, out)
            return False

        status, out = self.shell.run(f"cmd location providers set-test-provider-enabled {PROVIDER} true")
        if status != 0:
            log.warning("could not enable the %s test provider: %s", PROVIDER, out)
            return False

        log.info("Android is taking locations from gpsd through the %s provider", PROVIDER)
        return True

    def _ensure_ready(self):
        if self.ready and self.shell.alive():
            return True
        self.ready = False
        now = time.monotonic()
        if now < self.next_try:
            return False
        self.next_try = now + RETRY_SECONDS
        try:
            if not self.shell.alive():
                self.shell.start()
            self.ready = self._setup()
        except (OSError, ShellError) as e:
            log.debug("container not reachable yet: %s", e)
            self.shell.stop()
            self.ready = False
        return self.ready

    def push(self, lat, lon, accuracy):
        now = time.monotonic()
        if now - self.last_push < MIN_INTERVAL:
            return

        state = container_state()
        if state != "RUNNING":
            if state != "FROZEN":
                self.shell.stop()
                self.ready = False
            return

        if not self._ensure_ready():
            return

        try:
            status, out = self.shell.run(
                f"cmd location providers set-test-provider-location {PROVIDER}"
                f" --location {lat:.7f},{lon:.7f} --accuracy {accuracy:.1f}"
            )
        except ShellError as e:
            log.info("lost the container shell: %s", e)
            self.ready = False
            return
        if status != 0:
            log.info("pushing a location failed, setting up again: %s", out)
            self.ready = False
            self.next_try = 0.0
            return
        self.last_push = now

    def close(self):
        if self.ready and self.shell.alive() and container_state() == "RUNNING":
            try:
                self.shell.run(f"cmd location providers remove-test-provider {PROVIDER}", timeout=3)
            except ShellError:
                pass
        self.shell.stop()


def accuracy_of(tpv):
    """Horizontal error in metres, as Android wants it for accuracy."""
    if isinstance(tpv.get("eph"), (int, float)):
        return max(1.0, float(tpv["eph"]))
    errors = [tpv[k] for k in ("epx", "epy") if isinstance(tpv.get(k), (int, float))]
    if errors:
        return max(1.0, float(max(errors)))
    return 10.0


def follow_gpsd(bridge):
    with socket.create_connection((GPSD_HOST, GPSD_PORT), timeout=10) as sock:
        sock.settimeout(None)
        sock.sendall(b'?WATCH={"enable":true,"json":true}\n')
        log.info("connected to gpsd at %s:%d", GPSD_HOST, GPSD_PORT)
        for raw in sock.makefile("rb"):
            try:
                report = json.loads(raw)
            except ValueError:
                continue
            if report.get("class") != "TPV" or report.get("mode", 0) < 2:
                continue
            lat, lon = report.get("lat"), report.get("lon")
            if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
                continue
            bridge.push(lat, lon, accuracy_of(report))
    raise ConnectionError("gpsd closed the connection")


def main():
    logging.basicConfig(
        level=logging.DEBUG if os.environ.get("WAYDROID_GPS_DEBUG") else logging.INFO,
        format="%(levelname)s %(message)s",
    )

    def stop(signum, frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    bridge = Bridge()
    try:
        while True:
            try:
                follow_gpsd(bridge)
            except OSError as e:
                log.warning("gpsd: %s; retrying in %.0fs", e, RETRY_SECONDS)
                time.sleep(RETRY_SECONDS)
    finally:
        bridge.close()


if __name__ == "__main__":
    sys.exit(main())
