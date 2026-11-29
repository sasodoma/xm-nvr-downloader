#!/usr/bin/env python3
"""
Minimal fake Xiongmai NVR for testing xmdl (or a GUI built on it) without the real device.

    python mock_nvr.py SAMPLE.h264 [--port 34999] [--max-conn 10]
    python xmdl.py --host 127.0.0.1 --port 34999 --password x list --from 2026-11-28 --to 2026-11-28

Implements: login (1000), keepalive (1006), SystemInfo (1020), config get/set (1042/1040),
time query/set (1452/1450), OPFileQuery (1440), OPPlayBack Claim (1424) and
DownloadStart/DownloadStop (1420). Downloads stream SAMPLE.h264 in 32 KB chunks every 20 ms,
like the real NVR's throttle, and end with a zero-length chunk.
Any password is accepted. Files: 4 channels x 15-minute files on 2026-11-28 12:00-14:00.
SAMPLE.h264 must be in the NVR's frame format (a raw download from the real NVR, kept with
`xmdl.py download --raw-only`, works).
"""
import argparse
import datetime as dt
import json
import socket
import struct
import threading
import time

H = struct.Struct("<BB2xIIBBHI")


def make_files(sample_len):
    files = []
    start = dt.datetime(2026, 11, 28, 12, 0, 0)
    for ch in range(4):
        for k in range(8):
            b = start + dt.timedelta(minutes=15 * k)
            e = b + dt.timedelta(minutes=15)
            files.append({
                "_ch": ch,
                "BeginTime": b.strftime("%Y-%m-%d %H:%M:%S"),
                "EndTime": e.strftime("%Y-%m-%d %H:%M:%S"),
                "DiskNo": 0, "SerialNo": 0,
                "FileLength": f"0x{max(sample_len // 1024, 1):08X}",
                "FileName": f"/idea0/{b:%Y-%m-%d}/{ch + 1:03d}/{b:%H.%M.%S}-{e:%H.%M.%S}[R][@{k:x}][0].h264",
            })
    return files


class Mock:
    def __init__(self, sample, max_conn):
        self.data = open(sample, "rb").read()
        self.files = make_files(len(self.data))
        self.max_conn = max_conn
        self.live = 0
        self.lock = threading.Lock()
        self.cfg = {"NetWork.NetCommon": {"UseHSDownLoad": False, "TCPMaxConn": max_conn, "TCPPort": 34567},
                    "NetWork.Nat": {"NatEnable": True, "Addr": "secu100.net"}}
        self.clock_offset = dt.timedelta(seconds=-7)

    def handle(self, c):
        sess = 0x1234
        counted = False
        claimed = None

        def send(mid, obj):
            b = (json.dumps(obj).encode() + b"\n\x00") if isinstance(obj, dict) else obj
            c.sendall(H.pack(0xFF, 0, sess, 0, 0, 0, mid, len(b)) + b)

        def rx(n):
            buf = b""
            while len(buf) < n:
                r = c.recv(n - len(buf))
                if not r:
                    raise EOFError
                buf += r
            return buf

        try:
            while True:
                *_, mid, ln = H.unpack(rx(20))
                j = json.loads(rx(ln).rstrip(b"\x00").rstrip(b"\n") or b"{}")
                if mid == 1000:
                    with self.lock:
                        if self.live >= self.max_conn:
                            send(1001, {"Ret": 101})
                            return
                        self.live += 1
                        counted = True
                    send(1001, {"Ret": 100, "SessionID": f"0x{sess:08X}", "AliveInterval": 20})
                elif mid == 1006:
                    send(1007, {"Ret": 100})
                elif mid == 1020:
                    send(1021, {"Ret": 100, "SystemInfo": {"HardWare": "MOCK", "SoftWareVersion": "mock",
                                                          "DigChannel": 4, "VideoInChannel": 0}})
                elif mid == 1042:
                    send(1043, {"Ret": 100, "Name": j["Name"], j["Name"]: self.cfg.get(j["Name"], {})})
                elif mid == 1040:
                    self.cfg[j["Name"]] = j[j["Name"]]
                    send(1041, {"Ret": 100})
                elif mid == 1452:
                    now = dt.datetime.now() + self.clock_offset
                    send(1453, {"Ret": 100, "OPTimeQuery": now.strftime("%Y-%m-%d %H:%M:%S")})
                elif mid == 1450:
                    self.clock_offset = dt.timedelta(0)
                    send(1451, {"Ret": 100})
                elif mid == 1440:
                    q = j["OPFileQuery"]
                    hits = [{k: v for k, v in f.items() if k != "_ch"} for f in self.files
                            if f["_ch"] == q["Channel"] and f["EndTime"] > q["BeginTime"] and f["BeginTime"] < q["EndTime"]]
                    send(1441, {"Ret": 100 if hits else 119, "OPFileQuery": hits[:64]})
                elif mid == 1424:
                    claimed = j["OPPlayBack"]["Parameter"]["FileName"]
                    send(1425, {"Ret": 100})
                elif mid == 1420 and j["OPPlayBack"]["Action"] == "DownloadStart":
                    if not claimed:
                        send(1421, {"Ret": 103})
                        continue
                    send(1421, {"Ret": 100})
                    for o in range(0, len(self.data), 32768):
                        send(1426, self.data[o:o + 32768])
                        time.sleep(0.02)
                    send(1426, b"")
                elif mid == 1420:
                    claimed = None
                    send(1421, {"Ret": 100})
                else:
                    send(mid + 1, {"Ret": 102})
        except (EOFError, OSError, ValueError):
            pass
        finally:
            if counted:
                with self.lock:
                    self.live -= 1
            c.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("sample")
    ap.add_argument("--port", type=int, default=34999)
    ap.add_argument("--max-conn", type=int, default=10)
    a = ap.parse_args()
    m = Mock(a.sample, a.max_conn)
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", a.port))
    s.listen(32)
    print(f"mock NVR on 127.0.0.1:{a.port}, {len(m.files)} files, max {a.max_conn} connections")
    while True:
        c, _ = s.accept()
        threading.Thread(target=m.handle, args=(c,), daemon=True).start()


if __name__ == "__main__":
    main()
