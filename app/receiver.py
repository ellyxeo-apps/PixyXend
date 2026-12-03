"""Two-way file transfer with Pixybay (Envío) over the phone's Wi-Fi hotspot.

Zero configuration, same idea as PixyEraser's bridge:
- When this PC is connected to the phone's hotspot, the phone is the PC's default gateway.
- The PC connects OUT to <gateway>:47821, where Pixybay listens (its background service, or the
  Envío screen). Outgoing connections need no Windows firewall rule and no IP typed by the user.
- Retries every 2 s, so it reconnects by itself when the phone or the hotspot comes back.

Protocol v2 (TCP, both directions): frame = 4-byte big-endian header length, UTF-8 JSON header,
then exactly header["size"] payload bytes (0 if absent).
  PC -> phone  {"t":"hello","app":"PixyXend","v":2,"host":..,"dir":..}   (again when "dir" changes)
               {"t":"ping"} every 3 s
  either way   {"t":"file","id":n,"name":..,"dir":"a/b","mtime":ms,"i":k,"n":count,"total":bytes}
               {"t":"data","id":n,"size":s} + s bytes (<= 1 MB, so pings/answers interleave)
               {"t":"end","id":n}  |  {"t":"abort","id":n}
  answer       {"t":"saved","id":n,"path":..} | {"t":"error","id":n,"msg":..}
  either way   {"t":"clip","size":s} + s bytes of UTF-8 text: the sender's clipboard changed.
               hello carries "clip": true/false (PixyXend's "Sincronizar portapapeles").
Ids are per direction: an answer always refers to a file the reader of the answer sent.
"""
import collections
import json
import os
import queue
import re
import select
import socket
import struct
import subprocess
import threading
import time

PORT = 47821
MAX_HEADER = 64 * 1024
MAX_CHUNK = 4 << 20
MAX_CLIP = 1 << 20
CHUNK = 512 * 1024
ACK_TIMEOUT = 120
_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def default_gateways():
    """IPv4 default gateways (Windows `route print`). PIXY_PHONE_HOST overrides it for testing."""
    override = os.environ.get("PIXY_PHONE_HOST")
    if override:
        return [h.strip() for h in override.split(",") if h.strip()]
    try:
        out = subprocess.run(["route", "print", "-4", "0.0.0.0"], capture_output=True, text=True,
                             timeout=5, creationflags=0x08000000).stdout
    except Exception:
        return []
    gws = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0] == "0.0.0.0" and parts[1] == "0.0.0.0":
            gw = parts[2]
            if gw.count(".") == 3 and gw not in gws:
                gws.append(gw)
    return gws


def safe_part(name):
    """One path component that Windows accepts; never '.', '..' or a device name."""
    name = _BAD.sub("_", str(name)).strip().rstrip(". ")
    if not name or name in (".", ".."):
        return ""
    if name.split(".")[0].upper() in _RESERVED:
        name = "_" + name
    return name[:180]


def safe_subdir(rel):
    parts = [safe_part(p) for p in str(rel or "").replace("\\", "/").split("/")]
    return [p for p in parts if p]


def unique_path(folder, name):
    base, ext = os.path.splitext(name)
    path = os.path.join(folder, name)
    k = 1
    while os.path.exists(path):
        path = os.path.join(folder, f"{base} ({k}){ext}")
        k += 1
    return path


def expand_paths(paths):
    """Files and folders -> [(file, phone sub-folder)]; a folder keeps its structure under its name."""
    out = []
    for p in paths:
        p = os.path.abspath(p)
        if os.path.isfile(p):
            out.append((p, ""))
        elif os.path.isdir(p):
            parent = os.path.dirname(p.rstrip("\\/"))
            for root, dirs, files in os.walk(p):
                dirs.sort()
                rel = os.path.relpath(root, parent).replace("\\", "/")
                for f in sorted(files):
                    out.append((os.path.join(root, f), rel))
    return out


def _recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(min(1 << 20, n - len(buf)))
        if not chunk:
            raise ConnectionError("closed")
        buf += chunk
    return bytes(buf)


class Speed:
    def __init__(self):
        self.t, self.b, self.value = time.time(), 0, 0

    def update(self, got):
        now = time.time()
        if got < self.b:
            self.t, self.b = now, got
        elif now - self.t >= 0.5:
            self.value = int((got - self.b) / (now - self.t))
            self.t, self.b = now, got
        return self.value


class Link(threading.Thread):
    """Background link with the phone. The UI polls its attributes and `pop_events()`.

    Events: ("saved", path, size) received from the phone · ("error", name, msg)
            ("sent", path, size) delivered to the phone · ("send_error", name, msg)
            ("received_batch", count) · ("sent_batch", count) · ("clip", text) from the phone
    """

    def __init__(self, dest_dir, clipboard=True):
        super().__init__(daemon=True, name="PixyXendLink")
        self.dest_dir = dest_dir
        self.clipboard = clipboard
        self.connected_to = None
        self.current_in = None   # dict(name, i, n, got, size, speed) while receiving
        self.current_out = None  # same while sending
        self.files = 0
        self.bytes = 0
        self.sent_files = 0
        self.sent_bytes = 0
        self._events = []
        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._stop = threading.Event()
        self._dir_changed = threading.Event()
        self._gw_cache = (0.0, [])
        self._outbox = collections.deque()  # (path, subdir)
        self._outbox_cv = threading.Condition()
        self._cancel_out = threading.Event()
        self._sock = None
        self._acks = queue.Queue()
        self._next_id = 0
        self._batch_in = 0
        threading.Thread(target=self._sender, daemon=True, name="PixyXendSender").start()

    # ---- API for the UI
    def stop(self):
        self._stop.set()
        with self._outbox_cv:
            self._outbox_cv.notify_all()

    def set_dest(self, path):
        self.dest_dir = path
        self._dir_changed.set()

    def set_clipboard(self, on):
        self.clipboard = bool(on)
        self._dir_changed.set()  # re-announce in hello so the phone knows

    def send_clip(self, text):
        """Sends this PC's clipboard text to the phone (in the background; never blocks the UI)."""
        sock = self._sock
        data = text.encode("utf-8")
        if not self.clipboard or sock is None or not data or len(data) > MAX_CLIP:
            return False

        def go():
            try:
                self._send(sock, {"t": "clip"}, data)
            except OSError:
                pass
        threading.Thread(target=go, daemon=True).start()
        return True

    def pop_events(self):
        with self._lock:
            ev, self._events = self._events, []
        return ev

    def enqueue(self, paths):
        items = expand_paths(paths)
        with self._outbox_cv:
            self._outbox.extend(items)
            self._outbox_cv.notify_all()
        return len(items)

    def pending(self):
        return len(self._outbox)

    def cancel_sending(self):
        with self._outbox_cv:
            self._outbox.clear()
        self._cancel_out.set()

    # ---- internals
    def _event(self, *ev):
        with self._lock:
            self._events.append(ev)

    def _gateways(self):
        t, gws = self._gw_cache
        if time.time() - t > 5:
            gws = default_gateways()
            self._gw_cache = (time.time(), gws)
        return gws

    def run(self):
        while not self._stop.is_set():
            for host in self._gateways():
                try:
                    sock = socket.create_connection((host, PORT), timeout=1.5)
                except OSError:
                    continue
                try:
                    self._serve(sock, host)
                except Exception as ex:
                    print(f"[xend] {host}: {ex}", flush=True)
                finally:
                    self._sock = None
                    self._acks.put(None)  # wakes a sender waiting for an answer
                    try:
                        sock.close()
                    except OSError:
                        pass
                    self.connected_to = None
                    self.current_in = None
                break
            self._stop.wait(2.0)

    def _send(self, sock, header, payload=b""):
        header = dict(header, size=len(payload))
        hb = json.dumps(header).encode("utf-8")
        with self._send_lock:
            sock.sendall(struct.pack(">I", len(hb)) + hb)
            if payload:
                sock.sendall(payload)

    def _hello(self):
        return {"t": "hello", "app": "PixyXend", "v": 2, "host": socket.gethostname(), "dir": self.dest_dir,
                "clip": self.clipboard}

    def _pinger(self, sock, done):
        while not done.wait(3.0):
            try:
                if self._dir_changed.is_set():
                    self._dir_changed.clear()
                    self._send(sock, self._hello())
                else:
                    self._send(sock, {"t": "ping"})
            except OSError:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                return

    def _serve(self, sock, host):
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 << 20)
        sock.settimeout(30)
        self._dir_changed.clear()
        self._send(sock, self._hello())
        self.connected_to = host
        print(f"[xend] connected to phone {host}", flush=True)
        while not self._acks.empty():
            self._acks.get_nowait()
        self._sock = sock
        with self._outbox_cv:
            self._outbox_cv.notify_all()
        done = threading.Event()
        threading.Thread(target=self._pinger, args=(sock, done), daemon=True).start()
        incoming = {}
        try:
            while not self._stop.is_set():
                readable, _, _ = select.select([sock], [], [], 1.0)
                if not readable:
                    continue
                (n,) = struct.unpack(">I", _recv_exact(sock, 4))
                if not 0 < n <= MAX_HEADER:
                    raise ValueError("bad header")
                header = json.loads(_recv_exact(sock, n).decode("utf-8"))
                size = int(header.get("size", 0))
                if not 0 <= size <= MAX_CHUNK:
                    raise ValueError("bad size")
                payload = _recv_exact(sock, size) if size else b""
                t = header.get("t")
                if t in ("saved", "error"):
                    self._acks.put(header)
                elif t in ("file", "data", "end", "abort"):
                    self._incoming(sock, incoming, t, header, payload)
                elif t == "clip" and self.clipboard and payload:
                    self._event("clip", payload.decode("utf-8", "replace"))
        finally:
            done.set()
            for f in incoming.values():
                self._discard(f)
            self.current_in = None

    # ---- phone -> PC
    def _incoming(self, sock, files, t, h, payload):
        fid = h.get("id")
        if t == "file":
            name = safe_part(h.get("name")) or "archivo"
            folder = os.path.join(self.dest_dir, *safe_subdir(h.get("dir")))
            f = {"name": name, "folder": folder, "mtime": int(h.get("mtime", 0) or 0), "got": 0,
                 "i": int(h.get("i", 1)), "n": int(h.get("n", 1)), "size": int(h.get("total", -1)),
                 "part": None, "fh": None, "error": None, "speed": Speed()}
            try:
                os.makedirs(folder, exist_ok=True)
                f["part"] = unique_path(folder, name + ".pixyxend-part")
                f["fh"] = open(f["part"], "wb")
            except OSError as ex:
                f["error"] = str(ex)
            if f["i"] <= 1:
                self._batch_in = 0
            files[fid] = f
            self.current_in = {"name": name, "i": f["i"], "n": f["n"], "got": 0, "size": f["size"], "speed": 0}
        elif t == "data":
            f = files.get(fid)
            if f is None:
                return
            if f["fh"] is not None:
                try:
                    f["fh"].write(payload)
                except OSError as ex:  # disk full...: keep reading so the link stays in sync
                    f["error"] = str(ex)
                    f["fh"].close()
                    f["fh"] = None
            f["got"] += len(payload)
            cur = self.current_in
            if cur is not None:
                cur["got"] = f["got"]
                cur["speed"] = f["speed"].update(f["got"])
        elif t == "end":
            f = files.pop(fid, None)
            if f is None:
                return
            self._finish(sock, fid, f)
        elif t == "abort":
            f = files.pop(fid, None)
            if f is not None:
                self._discard(f)
                self.current_in = None

    @staticmethod
    def _discard(f):
        if f["fh"] is not None:
            f["fh"].close()
            f["fh"] = None
        if f["part"] and os.path.exists(f["part"]):
            try:
                os.remove(f["part"])
            except OSError:
                pass

    def _finish(self, sock, fid, f):
        error = f["error"]
        final = None
        if f["fh"] is not None:
            f["fh"].close()
            f["fh"] = None
        if error is None:
            try:
                final = unique_path(f["folder"], f["name"])
                os.replace(f["part"], final)
                if f["mtime"] > 0:
                    os.utime(final, (time.time(), f["mtime"] / 1000.0))
            except OSError as ex:
                error = str(ex)
        last = f["i"] >= f["n"]
        self.current_in = None
        if error is not None:
            self._discard(f)
            print(f"[xend] {f['name']}: {error}", flush=True)
            self._event("error", f["name"], error)
            self._send(sock, {"t": "error", "id": fid, "msg": error[:300]})
        else:
            self.files += 1
            self.bytes += f["got"]
            self._batch_in += 1
            self._event("saved", final, f["got"])
            self._send(sock, {"t": "saved", "id": fid, "path": final})
        if last and self._batch_in:
            self._event("received_batch", self._batch_in)
            self._batch_in = 0

    # ---- PC -> phone
    def _sender(self):
        while not self._stop.is_set():
            with self._outbox_cv:
                while not self._stop.is_set() and (not self._outbox or self._sock is None):
                    self._outbox_cv.wait(1.0)
                if self._stop.is_set():
                    return
                batch = list(self._outbox)
                self._outbox.clear()
                sock = self._sock
            self._cancel_out.clear()
            sent = 0
            for k, (path, sub) in enumerate(batch):
                if self._cancel_out.is_set():
                    break
                try:
                    ok = self._send_one(sock, path, sub, k + 1, len(batch))
                except (OSError, ConnectionError, TimeoutError) as ex:
                    # Link lost: put back what is left; it goes out again when the phone reconnects.
                    print(f"[xend] send interrupted: {ex}", flush=True)
                    with self._outbox_cv:
                        self._outbox.extendleft(reversed(batch[k:]))
                    break
                finally:
                    self.current_out = None
                if ok:
                    sent += 1
            if sent:
                self._event("sent_batch", sent)

    def _send_one(self, sock, path, sub, i, n):
        name = os.path.basename(path)
        try:
            fh = open(path, "rb")
            total = os.fstat(fh.fileno()).st_size
            mtime = int(os.path.getmtime(path) * 1000)
        except OSError as ex:
            self._event("send_error", name, str(ex))
            return False
        self._next_id += 1
        fid = self._next_id
        speed = Speed()
        self.current_out = cur = {"name": name, "i": i, "n": n, "got": 0, "size": total, "speed": 0}
        with fh:
            self._send(sock, {"t": "file", "id": fid, "name": name, "dir": sub, "mtime": mtime,
                              "i": i, "n": n, "total": total})
            got = 0
            while True:
                if self._cancel_out.is_set():
                    self._send(sock, {"t": "abort", "id": fid})
                    return False
                try:
                    chunk = fh.read(CHUNK)
                except OSError as ex:
                    self._send(sock, {"t": "abort", "id": fid})
                    self._event("send_error", name, str(ex))
                    return False
                if not chunk:
                    break
                self._send(sock, {"t": "data", "id": fid}, chunk)
                got += len(chunk)
                cur["got"] = got
                cur["speed"] = speed.update(got)
            self._send(sock, {"t": "end", "id": fid})
        deadline = time.time() + ACK_TIMEOUT
        while True:
            try:
                ack = self._acks.get(timeout=max(0.1, deadline - time.time()))
            except queue.Empty:
                raise TimeoutError("el teléfono no respondió")
            if ack is None:
                raise ConnectionError("closed")
            if ack.get("id") != fid:
                continue
            if ack.get("t") == "saved":
                self.sent_files += 1
                self.sent_bytes += got
                self._event("sent", path, got)
                return True
            self._event("send_error", name, ack.get("msg", "error"))
            return False
