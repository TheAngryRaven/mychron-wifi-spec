#!/usr/bin/env python3
#
# Copyright (C) 2026 TheAngryRaven
# SPDX-License-Identifier: GPL-3.0-or-later
#
# This program is free software: you can redistribute it and/or modify it under
# the terms of the GNU General Public License as published by the Free Software
# Foundation, either version 3 of the License, or (at your option) any later
# version. This program is distributed WITHOUT ANY WARRANTY; see the GNU General
# Public License (the LICENSE file) for more details.
#
"""
mychron_wifi.py - AiM MyChron (ESP32 / 2T) Wi-Fi client.  v3

Reverse-engineered from Race Studio 3 captures against real MyChron 5S 2T
hardware. Pure stdlib, no dependencies.

v3 - the download fix:
  Every data-returning operation (READ, LIST, device-info) uses ONE verified
  transfer mechanism, confirmed byte-for-byte against capture:

      command (STNC)
        -> device sends header frame #1   (64 B, echoes the command/arg)
        -> [device-info only: PC sends clock frame, device sends 4-byte ack]
        -> device sends header frame #2   (64 B; total payload size at [16:20])
        -> loop until 'total' bytes received:
              PC sends 4-byte ACK = running data-byte offset (first = 0)
              device sends chunk  = [4-byte offset prefix][<=65472 data bytes]

  v2 sent a single ACK and read a single chunk, so any file larger than one
  chunk (65472 B) came back truncated -> zlib "incomplete or truncated stream".
  v3 runs the full ACK/chunk loop and strips the per-chunk offset prefix.

Carried over from v2:
  * Programmatic command builder (build_stnc), validated vs RS3.
  * Full wakeup: HELLO handshake + device_info() bundle parser.
  * UDP :36002 keepalive thread (~1/s) + silent-hang watchdog.
  * Universal read_file(path); fetch_session() = read_file + zlib inflate.

PROTOCOL (full notes in mychron_full_api_guide.md). Envelope on TCP :2000:
    <h TAG(4) LEN(u32 LE) FLAG(u8) >  PAYLOAD[LEN]  < TAG(4) CKSUM(u16 LE) >
    CKSUM = sum(payload) & 0xFFFF.   TAG: STNC (commands) / STCP (control+data).

Usage:
    python mychron_wifi.py info
    python mychron_wifi.py list
    python mychron_wifi.py get a_0217.xrz -o session.xrk
    python mychron_wifi.py read 0:/chgrps.jsn -o channels.json
"""
import argparse
import csv
import datetime
import io
import re
import socket
import struct
import sys
import threading
import zlib

HOST_DEFAULT = "10.0.0.1"
TCP_PORT     = 2000
UDP_PORT     = 36002
KEEPALIVE    = b"aim-ka"
KA_INTERVAL  = 1.0       # RS3 sends ~every 1.13 s
KA_MAX_MISS  = 3         # consecutive missed keepalives -> declare hang
READ_TIMEOUT = 10.0      # per-recv ceiling on the TCP channel
CHUNK_DATA   = 65472     # device's max data bytes per chunk (informational)

# STNC opcodes (opcode, sub-code) - validated against capture
OP_DEVINFO = (0x0010, 0x0001)
OP_LIST    = (0x0024, 0x0002)
OP_READ    = (0x0002, 0x0004)


class MyChronError(Exception): pass
class MyChronHang(MyChronError): pass         # device went silent / zombie socket
class MyChronUnreachable(MyChronError): pass  # not on the device's Wi-Fi
class ProtocolError(MyChronError): pass


# ------------------------------------------------------------- frame codec
def checksum(payload: bytes) -> int:
    return sum(payload) & 0xFFFF


def build_frame(tag: bytes, payload: bytes, flag: int = 0) -> bytes:
    return (b"<h" + tag + struct.pack("<I", len(payload)) + bytes([flag]) + b">"
            + payload + b"<" + tag + struct.pack("<H", checksum(payload)) + b">")


def build_stnc(opcode: int, subcode: int, path: str = None, arg16: int = 0) -> bytes:
    """Build a 64-byte STNC command. Layout validated against RS3 frames."""
    body = bytearray(64)
    struct.pack_into("<H", body, 8, opcode)
    struct.pack_into("<H", body, 10, subcode)
    struct.pack_into("<I", body, 16, arg16)      # 0x40 for device-info, else 0
    body[24] = 1                                  # count/flag, always 1 observed
    if path:
        pb = path.encode()
        if 32 + len(pb) > 64:
            raise ValueError("path too long for 64-byte command")
        body[32:32 + len(pb)] = pb
    return build_frame(b"STNC", bytes(body))


def build_ack(offset: int) -> bytes:
    """4-byte data-offset ACK that drives the chunk loop."""
    return build_frame(b"STCP", struct.pack("<I", offset))


HELLO = build_frame(b"STCP", bytes([0, 0, 0, 0, 0x06, 0x08, 0, 0]))


def build_clock(now: datetime.datetime = None) -> bytes:
    """RS3 sends this during the device-info wakeup (sets the device clock).
    Date fields are confirmed; trailing fields (offset 48+) aren't decoded yet."""
    now = now or datetime.datetime.now()
    b = bytearray(68)
    for off, val in ((12, now.year), (16, now.month), (20, now.day),
                     (24, now.hour), (28, now.minute), (44, now.year)):
        struct.pack_into("<I", b, off, val)
    return build_frame(b"STCP", bytes(b))


# --------------------------------------------------------- response decoders
def parse_bundle(body: bytes) -> dict:
    """Parse the <hiM...> device-info bundle into hardware/paths/user dicts."""
    inner = body[4:] if body[:4] == b"\x00\x00\x00\x00" else body  # tolerate prefix
    subs, i = {}, 0
    while i + 12 < len(inner):
        if inner[i:i + 2] != b"<h":
            i += 1
            continue
        tag = bytes(inner[i + 2:i + 6]).decode("latin1").rstrip()
        ln = struct.unpack("<I", inner[i + 6:i + 10])[0]
        subs[tag] = inner[i + 12:i + 12 + ln]
        i += 12 + ln + 8

    def kv(b):
        s = b.decode("latin1", "replace")
        return {m.group(1): m.group(2)
                for m in re.finditer(r'([A-Za-z_]\w*)=([^|\r\n]*)', s)}

    info = {"subframes": list(subs)}
    if "iHW" in subs:  info["hardware"] = kv(subs["iHW"])
    if "iPTH" in subs: info["paths"]    = kv(subs["iPTH"])
    if "iUSR" in subs: info["user"]     = kv(subs["iUSR"])
    return info


def parse_session_csv(body: bytes) -> list:
    text = body.decode("latin1", "replace")
    idx = text.find("name,size,")
    if idx < 0:
        raise ProtocolError("session-list header not found")
    return list(csv.DictReader(io.StringIO(text[idx:])))


def inflate_xrk(body: bytes) -> bytes:
    z = body.find(b"\x78\x01")
    if z < 0:
        z = body.find(b"\x78\x9c")
    if z < 0:
        raise ProtocolError("no zlib stream in file payload")
    return zlib.decompress(body[z:])


# ---------------------------------------------------------------- the client
class MyChron:
    def __init__(self, host=HOST_DEFAULT, tcp_port=TCP_PORT, udp_port=UDP_PORT,
                 connect_timeout=5.0, read_timeout=READ_TIMEOUT, keepalive=True):
        self.host, self.tcp_port, self.udp_port = host, tcp_port, udp_port
        self.connect_timeout, self.read_timeout = connect_timeout, read_timeout
        self.keepalive = keepalive
        self.tcp = self.udp = None
        self._rx = bytearray()
        self._ka_thread = None
        self._ka_stop = threading.Event()
        self._hung = False
        self.last_status = None            # last 236-byte UDP status blob

    def __enter__(self):
        return self.connect()

    def __exit__(self, *exc):
        self.close()

    # ---- lifecycle ----
    def connect(self):
        try:
            self.tcp = socket.create_connection((self.host, self.tcp_port),
                                                self.connect_timeout)
        except OSError as e:
            net = self.host.rsplit(".", 1)[0]
            raise MyChronUnreachable(
                f"can't reach {self.host}:{self.tcp_port} - are you joined to the "
                f"MyChron's Wi-Fi AP? (you need a {net}.x address; close Race Studio "
                f"first, it holds the connection)") from e
        self.tcp.settimeout(self.read_timeout)
        self._rx = bytearray()
        self._hung = False
        self.tcp.sendall(HELLO)
        self._next_frame()                 # HELLO reply (single 8-byte frame)
        if self.keepalive:
            self._start_keepalive()
        return self

    def close(self):
        self._ka_stop.set()
        if self._ka_thread:
            self._ka_thread.join(timeout=2.0)
        for s in (self.tcp, self.udp):
            try:
                if s:
                    s.close()
            except OSError:
                pass
        self.tcp = self.udp = None

    def reconnect(self):
        self.close()
        self._ka_stop = threading.Event()
        return self.connect()

    @property
    def hung(self):
        return self._hung

    # ---- keepalive / watchdog (UDP :36002) ----
    def _start_keepalive(self):
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp.settimeout(0.8)
        self._ka_thread = threading.Thread(target=self._ka_loop, daemon=True)
        self._ka_thread.start()

    def _ka_loop(self):
        misses = 0
        while not self._ka_stop.is_set():
            try:
                self.udp.sendto(KEEPALIVE, (self.host, self.udp_port))
                data, _ = self.udp.recvfrom(2048)
                self.last_status = data
                misses = 0
            except socket.timeout:
                misses += 1
                if misses >= KA_MAX_MISS:
                    self._hung = True          # device stopped answering -> hung
            except OSError:
                break
            self._ka_stop.wait(KA_INTERVAL)

    def _check_alive(self):
        if self._hung:
            raise MyChronHang("device stopped answering keepalives (hung)")

    # ---- buffered frame reader (shared across all operations) ----
    def _fill(self):
        try:
            c = self.tcp.recv(65536)
        except socket.timeout:
            raise MyChronHang("read timeout - device went silent")
        if not c:
            raise MyChronHang("connection closed by device")
        self._rx.extend(c)

    def _next_frame(self):
        """Read exactly one wire frame, returning (tag, body). Consumes the
        optional trailer; resyncs on stray bytes."""
        self._check_alive()
        while True:
            while len(self._rx) < 12:
                self._fill()
            if self._rx[:2] != b"<h":
                j = self._rx.find(b"<h")
                if j < 0:
                    self._rx.clear(); self._fill(); continue
                del self._rx[:j]; continue
            tag = bytes(self._rx[2:6])
            ln = struct.unpack("<I", self._rx[6:10])[0]
            while len(self._rx) < 12 + ln:
                self._fill()
            body = bytes(self._rx[12:12 + ln])
            del self._rx[:12 + ln]
            if len(self._rx) >= 8 and self._rx[:1] == b"<" and self._rx[1:5] == tag:
                del self._rx[:8]           # trailer <TAG cksum>
            return tag, body

    # ---- the universal transfer (READ / LIST / device-info) ----
    def _transfer(self, stnc, mid_hook=None):
        """command -> 2 headers -> ACK/chunk loop -> reassembled file bytes
        (per-chunk 4-byte offset prefixes stripped)."""
        self._check_alive()
        self.tcp.sendall(stnc)
        self._next_frame()                       # header #1 (echoes command/arg)
        if mid_hook:
            mid_hook()                           # device-info: clock + its 4-byte ack
        _, h2 = self._next_frame()               # header #2: total size at [16:20]
        if len(h2) < 20:
            raise ProtocolError("short transfer header")
        total = struct.unpack("<I", h2[16:20])[0]
        data = bytearray()
        while len(data) < total:
            self.tcp.sendall(build_ack(len(data)))   # ACK = running data offset
            _, chunk = self._next_frame()
            if len(chunk) < 4:
                raise ProtocolError(f"short chunk ({len(chunk)} bytes)")
            data += chunk[4:]                    # strip 4-byte offset prefix
        return bytes(data)

    # ---- operations ----
    def device_info(self, sync_clock=True):
        """Wakeup info bundle: hardware, filesystem map, session fields.
        If this hangs on real hardware, retry with sync_clock=False."""
        def hook():
            if sync_clock:
                self.tcp.sendall(build_clock())
                self._next_frame()               # device's 4-byte ack after clock
        return parse_bundle(self._transfer(build_stnc(*OP_DEVINFO, arg16=0x40), hook))

    def list_sessions(self):
        return parse_session_csv(self._transfer(build_stnc(*OP_LIST)))

    def read_file(self, path):
        """Universal file read by 'volume:/path'. Returns raw bytes (not inflated)."""
        return self._transfer(build_stnc(*OP_READ, path=path))

    def fetch_session(self, name):
        """Download a session ('a_NNNN.xrz') and inflate -> raw XRK bytes."""
        return inflate_xrk(self.read_file(f"1:/mem/{name}"))


# --------------------------------------------------------------------- CLI
def main(argv=None):
    ap = argparse.ArgumentParser(description="AiM MyChron Wi-Fi client (RE'd from RS3).")
    ap.add_argument("--host", default=HOST_DEFAULT)
    ap.add_argument("--no-keepalive", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("info", help="device info bundle (hardware, filesystem map)")
    sub.add_parser("list", help="list recorded sessions")
    g = sub.add_parser("get", help="download + inflate one session")
    g.add_argument("name")
    g.add_argument("-o", "--out")
    r = sub.add_parser("read", help="download any file by volume:/path (raw bytes)")
    r.add_argument("path")
    r.add_argument("-o", "--out")
    args = ap.parse_args(argv)

    try:
        with MyChron(args.host, keepalive=not args.no_keepalive) as mc:
            if args.cmd == "info":
                info = mc.device_info()
                hw = info.get("hardware", {})
                print("Hardware:", ", ".join(f"{k}={v}" for k, v in hw.items()) or "(none)")
                print("Sub-frames:", ", ".join(info.get("subframes", [])))
                paths = info.get("paths", {})
                if paths:
                    print("Filesystem map:")
                    for k, v in paths.items():
                        print(f"   {k:16} {v}")
            elif args.cmd == "list":
                rows = mc.list_sessions()
                print(f"{len(rows)} sessions")
                for r_ in rows:
                    print(f"  {r_.get('name',''):16} {r_.get('size',''):>9}  "
                          f"{r_.get('date','')} {r_.get('hour','')}  "
                          f"laps={r_.get('nlap','')}  {r_.get('track_name','')}")
            elif args.cmd == "get":
                xrk = mc.fetch_session(args.name)
                out = args.out or (args.name.rsplit(".", 1)[0] + ".xrk")
                with open(out, "wb") as f:
                    f.write(xrk)
                print(f"wrote {len(xrk)} bytes -> {out}")
            elif args.cmd == "read":
                raw = mc.read_file(args.path)
                out = args.out or args.path.rsplit("/", 1)[-1]
                with open(out, "wb") as f:
                    f.write(raw)
                print(f"wrote {len(raw)} bytes -> {out}")
    except MyChronUnreachable as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(2)
    except MyChronHang as e:
        print(f"DEVICE HANG: {e}\n(AiM does this - power-cycle the unit and retry.)",
              file=sys.stderr)
        sys.exit(3)


if __name__ == "__main__":
    main()