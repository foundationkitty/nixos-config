import asyncio
import hashlib
import logging
import os
import re
import time

from dbus_fast import BusType, NameFlag, PropertyAccess, RequestNameReply, Variant
from dbus_fast.aio import MessageBus
from dbus_fast.service import ServiceInterface, dbus_property, method

ADB_ADDRESS = os.environ.get("WAYDROID_ADB_ADDRESS", "192.168.240.112:5555")
PREFERRED_PACKAGE = os.environ.get("WAYDROID_MEDIA_PACKAGE", "com.apple.android.music")
POLL_SECONDS = float(os.environ.get("WAYDROID_MPRIS_POLL", "2"))
RECONNECT_SECONDS = 10.0

BUS_NAME = "org.mpris.MediaPlayer2.waydroid"
OBJECT_PATH = "/org/mpris/MediaPlayer2"
NO_TRACK = "/org/mpris/MediaPlayer2/TrackList/NoTrack"

KEYCODES = {
    "PlayPause": 85,
    "Stop": 86,
    "Next": 87,
    "Previous": 88,
    "Play": 126,
    "Pause": 127,
}

PLAYING_STATES = {3, 4, 5, 6, 8, 9, 10, 11}
PAUSED_STATES = {2}

APP_NAMES = {"com.apple.android.music": "Apple Music"}

log = logging.getLogger("waydroid-mpris")


async def run(*args, timeout=6.0):
    """Run a command and return its output, or None if it failed or hung."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    except FileNotFoundError:
        log.error("%s is not on PATH", args[0])
        return None
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        log.debug("timed out: %s", " ".join(args))
        return None
    text = out.decode(errors="replace")
    if proc.returncode != 0:
        log.debug("%s exited %s: %s", " ".join(args), proc.returncode, text.strip())
        return None
    return text


def adb(*args, timeout=6.0):
    return run("adb", "-s", ADB_ADDRESS, *args, timeout=timeout)


def parse_sessions(text):
    """Collect package, playback state, metadata and activity per session."""
    sessions = []
    current = None
    for raw in text.splitlines():
        line = raw.strip()
        match = re.match(r"package=(\S+)$", line)
        if match:
            current = {"package": match.group(1), "state": None, "description": "", "active": False}
            sessions.append(current)
            continue
        if current is None:
            continue
        if line.startswith("active="):
            current["active"] = line == "active=true"
            continue
        match = re.match(r"state=PlaybackState \{state=(-?\d+)", line)
        if match:
            current["state"] = int(match.group(1))
            continue
        match = re.match(r"metadata:\s*size=\d+,\s*description=(.*)$", line)
        if match:
            current["description"] = match.group(1).strip()
    return sessions


def pick_session(sessions):
    """Prefer whatever is playing, then paused, then the preferred app."""
    candidates = [
        s for s in sessions
        if s["state"] is not None
        and (s["state"] in PLAYING_STATES or s["state"] in PAUSED_STATES
             or s["package"] == PREFERRED_PACKAGE)
    ]
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda s: (
            s["state"] in PLAYING_STATES,
            s["state"] in PAUSED_STATES,
            s["package"] == PREFERRED_PACKAGE,
            s["active"],
        ),
    )


def playback_status(state):
    if state in PLAYING_STATES:
        return "Playing"
    if state in PAUSED_STATES:
        return "Paused"
    return "Stopped"


def track_info(description):
    """Android prints MediaDescription as 'title, subtitle, description'."""
    if not description or description == "null":
        return ("", "", "")
    parts = [("" if p == "null" else p) for p in description.rsplit(", ", 2)]
    parts += [""] * (3 - len(parts))
    return tuple(parts)


def metadata_for(info):
    title, artist, album = info
    if title or artist or album:
        digest = hashlib.sha1("\0".join(info).encode()).hexdigest()[:16]
        track_id = f"/org/mpris/MediaPlayer2/waydroid/track/t{digest}"
    else:
        track_id = NO_TRACK
    metadata = {"mpris:trackid": Variant("o", track_id)}
    if title:
        metadata["xesam:title"] = Variant("s", title)
    if artist:
        metadata["xesam:artist"] = Variant("as", [artist])
    if album:
        metadata["xesam:album"] = Variant("s", album)
    return metadata


class Root(ServiceInterface):
    def __init__(self, bridge):
        super().__init__("org.mpris.MediaPlayer2")
        self.bridge = bridge

    @method()
    def Raise(self):
        pass

    @method()
    def Quit(self):
        pass

    @dbus_property(access=PropertyAccess.READ)
    def CanQuit(self) -> "b":
        return False

    @dbus_property(access=PropertyAccess.READ)
    def CanRaise(self) -> "b":
        return False

    @dbus_property(access=PropertyAccess.READ)
    def HasTrackList(self) -> "b":
        return False

    @dbus_property(access=PropertyAccess.READ)
    def Identity(self) -> "s":
        return self.bridge.identity

    @dbus_property(access=PropertyAccess.READ)
    def SupportedUriSchemes(self) -> "as":
        return []

    @dbus_property(access=PropertyAccess.READ)
    def SupportedMimeTypes(self) -> "as":
        return []


class Player(ServiceInterface):
    def __init__(self, bridge):
        super().__init__("org.mpris.MediaPlayer2.Player")
        self.bridge = bridge

    @method()
    async def Next(self):
        await self.bridge.send_key("Next")

    @method()
    async def Previous(self):
        await self.bridge.send_key("Previous")

    @method()
    async def Pause(self):
        await self.bridge.send_key("Pause")

    @method()
    async def PlayPause(self):
        await self.bridge.send_key("PlayPause")

    @method()
    async def Stop(self):
        await self.bridge.send_key("Stop")

    @method()
    async def Play(self):
        await self.bridge.send_key("Play")

    @method()
    def Seek(self, offset: "x"):
        pass

    @method()
    def SetPosition(self, track_id: "o", position: "x"):
        pass

    @method()
    def OpenUri(self, uri: "s"):
        pass

    @dbus_property(access=PropertyAccess.READ)
    def PlaybackStatus(self) -> "s":
        return self.bridge.status

    @dbus_property()
    def Rate(self) -> "d":
        return 1.0

    @Rate.setter
    def Rate(self, value: "d"):
        pass

    @dbus_property(access=PropertyAccess.READ)
    def Metadata(self) -> "a{sv}":
        return metadata_for(self.bridge.track)

    @dbus_property()
    def Volume(self) -> "d":
        return 1.0

    @Volume.setter
    def Volume(self, value: "d"):
        pass

    @dbus_property(access=PropertyAccess.READ)
    def Position(self) -> "x":
        return 0

    @dbus_property(access=PropertyAccess.READ)
    def MinimumRate(self) -> "d":
        return 1.0

    @dbus_property(access=PropertyAccess.READ)
    def MaximumRate(self) -> "d":
        return 1.0

    @dbus_property(access=PropertyAccess.READ)
    def CanGoNext(self) -> "b":
        return True

    @dbus_property(access=PropertyAccess.READ)
    def CanGoPrevious(self) -> "b":
        return True

    @dbus_property(access=PropertyAccess.READ)
    def CanPlay(self) -> "b":
        return True

    @dbus_property(access=PropertyAccess.READ)
    def CanPause(self) -> "b":
        return True

    @dbus_property(access=PropertyAccess.READ)
    def CanSeek(self) -> "b":
        return False

    @dbus_property(access=PropertyAccess.READ)
    def CanControl(self) -> "b":
        return True


class Bridge:
    def __init__(self, bus):
        self.bus = bus
        self.root = Root(self)
        self.player = Player(self)
        self.owned = False
        self.status = "Stopped"
        self.track = ("", "", "")
        self.identity = "Waydroid"
        self.wake = asyncio.Event()
        self.last_connect = -RECONNECT_SECONDS
        self.warned_unauthorized = False
        self.warned_taken = False

    async def send_key(self, action):
        if await adb("shell", "input", "keyevent", str(KEYCODES[action])) is None:
            log.warning("could not send %s to Waydroid", action)
        self.wake.set()

    async def poll_forever(self):
        while True:
            await self.poll_once()
            try:
                await asyncio.wait_for(self.wake.wait(), POLL_SECONDS)
                await asyncio.sleep(0.3)
            except asyncio.TimeoutError:
                pass
            self.wake.clear()

    async def poll_once(self):
        text = await adb("shell", "dumpsys", "media_session")
        if text is None:
            await self.publish(None)
            await self.maybe_connect()
            return
        await self.publish(pick_session(parse_sessions(text)))

    async def maybe_connect(self):
        now = time.monotonic()
        if now - self.last_connect < RECONNECT_SECONDS:
            return
        self.last_connect = now
        out = await run("adb", "connect", ADB_ADDRESS, timeout=8.0)
        state = await adb("get-state", timeout=4.0)
        if state is None and out and "connected" in out and not self.warned_unauthorized:
            self.warned_unauthorized = True
            log.warning("adb reached Waydroid but isn't allowed in yet; "
                        "accept the debugging prompt inside Waydroid")

    async def publish(self, session):
        if session is None:
            if self.owned:
                await self.bus.release_name(BUS_NAME)
                self.owned = False
                log.info("Waydroid media session gone")
            return

        status = playback_status(session["state"])
        track = track_info(session["description"])
        identity = APP_NAMES.get(session["package"], session["package"]) + " (Waydroid)"

        player_changes = {}
        if status != self.status:
            player_changes["PlaybackStatus"] = status
        if track != self.track:
            player_changes["Metadata"] = metadata_for(track)
        root_changes = {"Identity": identity} if identity != self.identity else {}
        self.status, self.track, self.identity = status, track, identity

        if not self.owned:
            reply = await self.bus.request_name(BUS_NAME, NameFlag.DO_NOT_QUEUE)
            if reply not in (RequestNameReply.PRIMARY_OWNER, RequestNameReply.ALREADY_OWNER):
                if not self.warned_taken:
                    self.warned_taken = True
                    log.error("%s is already taken by another program", BUS_NAME)
                return
            self.owned = True
            log.info("bridging %s (%s)", identity, status)
            return

        if player_changes:
            self.player.emit_properties_changed(player_changes)
        if root_changes:
            self.root.emit_properties_changed(root_changes)


async def main():
    logging.basicConfig(
        level=os.environ.get("WAYDROID_MPRIS_LOG", "INFO").upper(),
        format="%(levelname)s %(message)s",
    )
    bus = await MessageBus(bus_type=BusType.SESSION).connect()
    bridge = Bridge(bus)
    bus.export(OBJECT_PATH, bridge.root)
    bus.export(OBJECT_PATH, bridge.player)
    log.info("watching Waydroid at %s", ADB_ADDRESS)
    poller = asyncio.create_task(bridge.poll_forever())
    await bus.wait_for_disconnect()
    poller.cancel()
    raise SystemExit("lost the session bus")


if __name__ == "__main__":
    asyncio.run(main())
