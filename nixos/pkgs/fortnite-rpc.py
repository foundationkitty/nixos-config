import json
import os
import select
import signal
import socket
import struct
import sys
import time
import urllib.request
import uuid

HANDSHAKE, FRAME, CLOSE, PING, PONG = 0, 1, 2, 3, 4
PROCESS = b"fortniteclient-win64-shipping"
GAME = os.environ.get("FORTNITE_RPC_GAME", "Fortnite")
LIST_URL = "https://discord.com/api/v9/applications/detectable"
CACHE = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"),
                     "fortnite-rpc", "detectable.json")
RUN = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")

def log(*args):
    print("fortnite-rpc:", *args, file=sys.stderr, flush=True)

def boot_time():
    with open("/proc/stat") as f:
        for line in f:
            if line.startswith("btime "):
                return int(line.split()[1])
    return 0

def game_start():
    starts = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                if PROCESS not in f.read().split(b"\0", 1)[0].lower():
                    continue
            with open(f"/proc/{pid}/stat") as f:
                ticks = int(f.read().rsplit(")", 1)[1].split()[19])
            starts.append(boot_time() + ticks // os.sysconf("SC_CLK_TCK"))
        except (OSError, ValueError, IndexError):
            continue
    return min(starts) if starts else None

def client_id():
    if os.environ.get("FORTNITE_RPC_ID"):
        return os.environ["FORTNITE_RPC_ID"]
    try:
        fresh = time.time() - os.path.getmtime(CACHE) < 7 * 86400
    except OSError:
        fresh = False
    if not fresh:
        try:
            req = urllib.request.Request(LIST_URL, headers={"User-Agent": "fortnite-rpc"})
            data = urllib.request.urlopen(req, timeout=15).read()
            json.loads(data)
            os.makedirs(os.path.dirname(CACHE), exist_ok=True)
            with open(CACHE + ".tmp", "wb") as f:
                f.write(data)
            os.replace(CACHE + ".tmp", CACHE)
        except (OSError, ValueError) as e:
            log("couldn't download Discord's game list:", e)
    try:
        with open(CACHE) as f:
            games = json.load(f)
    except (OSError, ValueError):
        return None
    want = GAME.lower()
    for g in games:
        if (g.get("name") or "").lower() == want:
            return g["id"]
    log(f"no game named {GAME!r} in Discord's list")
    return None

def sockets():
    for d in (RUN, f"{RUN}/app/com.discordapp.Discord", f"{RUN}/.flatpak/dev.vencord.Vesktop/xdg-run",
              f"{RUN}/snap.discord", "/tmp"):
        for i in range(10):
            yield f"{d}/discord-ipc-{i}"

def send(s, op, data):
    body = json.dumps(data).encode()
    s.sendall(struct.pack("<II", op, len(body)) + body)

def recv_exact(s, n):
    buf = b""
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("Discord closed the socket")
        buf += chunk
    return buf

def recv(s):
    op, n = struct.unpack("<II", recv_exact(s, 8))
    return op, json.loads(recv_exact(s, n))

def connect(cid):
    for path in sockets():
        if not os.path.exists(path):
            continue
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(10)
        try:
            s.connect(path)
            send(s, HANDSHAKE, {"v": 1, "client_id": cid})
            op, data = recv(s)
            if op == FRAME and data.get("evt") == "READY":
                return s
        except (OSError, ConnectionError, ValueError, struct.error):
            pass
        s.close()
    return None

def set_activity(s, activity):
    send(s, FRAME, {"cmd": "SET_ACTIVITY", "args": {"pid": os.getpid(), "activity": activity},
                    "nonce": str(uuid.uuid4())})

def close(s):
    try:
        set_activity(s, None)
        send(s, CLOSE, {})
    except OSError:
        pass
    s.close()

def main():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    signal.signal(signal.SIGINT, lambda *_: sys.exit(0))

    while True:
        start = game_start()
        if start is None:
            time.sleep(5)
            continue
        cid = client_id()
        if not cid:
            time.sleep(300)
            continue
        s = connect(cid)
        if not s:
            log("Discord isn't running (no IPC socket answered)")
            time.sleep(15)
            continue
        try:
            set_activity(s, {"type": 0, "timestamps": {"start": start}})
            log(f"showing {GAME}")
            while game_start() is not None:
                ready, _, _ = select.select([s], [], [], 5)
                if not ready:
                    continue
                op, data = recv(s)
                if op == PING:
                    send(s, PONG, data)
                elif op == CLOSE:
                    raise ConnectionError("Discord closed the connection")
                elif data.get("evt") == "ERROR":
                    log(data.get("data", {}).get("message"))
            log(f"{GAME} closed")
        except (OSError, ConnectionError, ValueError, struct.error) as e:
            log(e)
            time.sleep(5)
        finally:
            close(s)

if __name__ == "__main__":
    main()
