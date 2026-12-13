"""
Reusable loopback UDP mock LIFX MultiZone fixture server for zero-dep testing.

Binds strictly to 127.0.0.1:<ephemeral_port>, implements LIFX LAN binary
protocol packets (2/3, 23/25, 116/117/118, 502/506, 508, 510, 511/512), and
records all received packets with monotonic timestamps and sender addresses for
protocol and optical continuity verification.
"""

import select
import socket
import struct
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple


def parse_lifx_header(data: bytes) -> dict:
    if len(data) < 36:
        raise ValueError(f"LIFX packet shorter than 36 bytes: {len(data)}")
    size, proto_flags, source_id, target_bytes, _res, addr_flags, seq, _res2, pkt_type, _res3 = struct.unpack(
        "<HHI8s6sBBQHH", data[:36]
    )
    return {
        "size": size,
        "proto_flags": proto_flags,
        "protocol": proto_flags & 0x0FFF,
        "addressable": bool(proto_flags & 0x1000),
        "tagged": bool(proto_flags & 0x2000),
        "source_id": source_id,
        "serial": target_bytes[:6].hex(),
        "res_req": bool(addr_flags & 0x01),
        "ack_req": bool(addr_flags & 0x02),
        "seq": seq,
        "pkt_type": pkt_type,
    }


def encode_mock_header(size: int, serial: str, seq: int, pkt_type: int, source_id: int = 0) -> bytes:
    proto_flags = 1024 | 0x1000
    target_bytes = bytes.fromhex(serial[:12]) + b"\x00\x00"
    return struct.pack(
        "<HHI8s6sBBQHH",
        size,
        proto_flags,
        source_id,
        target_bytes,
        b"\x00" * 6,
        0,
        seq & 0xFF,
        0,
        pkt_type,
        0,
    )


def assert_valid_lifx_header(data: bytes, expected_type: Optional[int] = None, expected_serial: Optional[str] = None) -> dict:
    hdr = parse_lifx_header(data)
    if hdr["size"] != len(data):
        raise AssertionError(f"Header size {hdr['size']} != actual packet length {len(data)}")
    if hdr["protocol"] != 1024:
        raise AssertionError(f"Header protocol {hdr['protocol']} != 1024")
    if not hdr["addressable"]:
        raise AssertionError("Header addressable bit (0x1000) not set")
    if expected_type is not None and hdr["pkt_type"] != expected_type:
        raise AssertionError(f"Header pkt_type {hdr['pkt_type']} != expected {expected_type}")
    if expected_serial is not None and hdr["serial"] != expected_serial:
        raise AssertionError(f"Header serial {hdr['serial']} != expected {expected_serial}")
    return hdr


class MockLifxFixture:
    """In-process loopback UDP LIFX MultiZone fixture server."""

    def __init__(
        self,
        serial: str,
        label: str = "Mock LightLines",
        zones_count: int = 24,
        port: int = 0,
        omit_label: bool = False,
        power: int = 65535,
    ):
        self.serial = serial.lower().replace(":", "").replace("-", "")
        self.label = label
        self.zones_count = int(zones_count)
        self.omit_label = omit_label
        self.power = int(power)
        self.effect_type = 0
        self.zones: List[Tuple[int, int, int, int]] = [(0, 0, 32768, 3500)] * self.zones_count

        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", int(port)))
        self._sock.setblocking(False)
        self.ip, self.port = self._sock.getsockname()

        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._packets: List[dict] = []
        self._thread: Optional[threading.Thread] = None

    def start(self) -> "MockLifxFixture":
        if self._thread and self._thread.is_alive():
            return self
        self._stop.clear()
        self._thread = threading.Thread(target=self._serve, name=f"mock-lifx-{self.serial[:6]}", daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        try:
            self._sock.close()
        except OSError:
            pass

    def __enter__(self) -> "MockLifxFixture":
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        self.stop()

    def _serve(self):
        while not self._stop.is_set():
            try:
                readable, _, _ = select.select([self._sock], [], [], 0.02)
            except (OSError, ValueError):
                break
            if not readable:
                continue
            while not self._stop.is_set():
                try:
                    data, addr = self._sock.recvfrom(4096)
                except OSError:
                    break
                if len(data) < 36:
                    continue
                self._handle_packet(data, addr)

    def _handle_packet(self, data: bytes, addr: Tuple[str, int]):
        ts = time.monotonic()
        hdr = parse_lifx_header(data)
        pkt_type = hdr["pkt_type"]
        seq = hdr["seq"]
        source_id = hdr["source_id"]
        payload = data[36:]
        parsed: Dict[str, object] = {}

        if pkt_type == 2:  # GetService -> StateService (3)
            reply = encode_mock_header(41, self.serial, seq, 3, source_id) + struct.pack("<BI", 1, self.port)
            self._safe_reply(reply, addr)
        elif pkt_type == 23:  # GetLabel -> StateLabel (25)
            if not self.omit_label:
                raw_lbl = self.label.encode("utf-8")[:32].ljust(32, b"\x00")
                reply = encode_mock_header(68, self.serial, seq, 25, source_id) + raw_lbl
                self._safe_reply(reply, addr)
        elif pkt_type == 116:  # GetPower -> StateLightPower (118)
            reply = encode_mock_header(38, self.serial, seq, 118, source_id) + struct.pack("<H", self.power)
            self._safe_reply(reply, addr)
        elif pkt_type == 117 and len(payload) >= 6:  # SetLightPower
            level, dur_ms = struct.unpack("<HI", payload[:6])
            parsed = {"level": level, "duration_ms": dur_ms}
            with self._lock:
                self.power = level
        elif pkt_type == 508 and len(payload) >= 59:  # SetMultiZoneEffect
            inst_id, eff_type = struct.unpack("<IB", payload[:5])
            parsed = {"instanceid": inst_id, "effect_type": eff_type}
            with self._lock:
                self.effect_type = eff_type
        elif pkt_type == 502:  # GetColorZones -> StateMultiZone (506)
            with self._lock:
                zc = self.zones_count
                chunk = self.zones[:8]
            body = bytearray(struct.pack("<BB", zc, 0))
            for h, s, b, k in chunk:
                body.extend(struct.pack("<HHHH", h, s, b, k))
            while len(body) < 2 + 8 * 8:
                body.extend(b"\x00" * 8)
            reply = encode_mock_header(36 + len(body), self.serial, seq, 506, source_id) + bytes(body)
            self._safe_reply(reply, addr)
        elif pkt_type == 510 and len(payload) >= 8:  # SetExtendedColorZones
            dur_ms, apply_flag, index, count = struct.unpack("<IBHB", payload[:8])
            colors = []
            for i in range(count):
                off = 8 + i * 8
                if off + 8 <= len(payload):
                    colors.append(struct.unpack("<HHHH", payload[off : off + 8]))
            parsed = {
                "duration_ms": dur_ms,
                "apply": apply_flag,
                "index": index,
                "count": count,
                "colors": colors,
            }
            with self._lock:
                for i, col in enumerate(colors):
                    zi = index + i
                    if 0 <= zi < self.zones_count:
                        self.zones[zi] = col
        elif pkt_type == 511:  # GetExtendedColorZones -> StateExtendedColorZones (512)
            with self._lock:
                zc = self.zones_count
                zs = list(self.zones[:82])
            body = bytearray(struct.pack("<HHB", zc, 0, len(zs)))
            for h, s, b, k in zs:
                body.extend(struct.pack("<HHHH", h, s, b, k))
            if len(zs) < 82:
                body.extend(b"\x00" * ((82 - len(zs)) * 8))
            reply = encode_mock_header(36 + len(body), self.serial, seq, 512, source_id) + bytes(body)
            self._safe_reply(reply, addr)

        with self._lock:
            self._packets.append(
                {
                    "ts": ts,
                    "addr": addr,
                    "raw": data,
                    "header": hdr,
                    "parsed": parsed,
                }
            )

    def _safe_reply(self, data: bytes, addr: Tuple[str, int]):
        try:
            self._sock.sendto(data, addr)
        except OSError:
            pass

    def packets(self, pkt_type: Optional[int] = None, since_ts: float = 0.0) -> List[dict]:
        with self._lock:
            return [
                p
                for p in self._packets
                if p["ts"] >= since_ts and (pkt_type is None or p["header"]["pkt_type"] == pkt_type)
            ]

    def frames_510(self, since_ts: float = 0.0) -> List[dict]:
        return self.packets(pkt_type=510, since_ts=since_ts)

    def probe_waves(self, since_ts: float = 0.0, gap_sec: float = 0.18) -> List[float]:
        """Group GetService (2) arrivals into distinct discovery probe waves."""
        probes = self.packets(pkt_type=2, since_ts=since_ts)
        waves: List[float] = []
        for p in probes:
            if not waves or (p["ts"] - waves[-1]) >= gap_sec:
                waves.append(p["ts"])
        return waves

    def wait_for(self, predicate: Callable[["MockLifxFixture"], bool], timeout: float = 3.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate(self):
                return True
            time.sleep(0.015)
        return predicate(self)
