"""
LIFX LAN UDP 56700 binary protocol codecs, transport config, discovery, and readback (L1).

Provides loopback-guarded UDP transport (LoopbackPolicyError + TransportConfig),
binary header/power/effect/extended-color-zones encoders, multi-interface discovery
with per-serial query cooldown, bounds-checked serial-filtered 511/512 readback,
and unicast 511+116 liveness probing.
"""

from dataclasses import dataclass
import ipaddress
import os
import select
import socket
import struct
import subprocess
import sys
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

from lib.device_config import (
    DEFAULT_LIFX_PORT,
    build_fallback_hints,
    build_fixture_roles,
    load_device_config,
)

DEFAULT_SOURCE_ID = 0x4C465853  # "LFXS"


# ---------------------------------------------------------------------------
# Transport Configuration & Loopback Safety Guard
# ---------------------------------------------------------------------------


class LoopbackPolicyError(PermissionError):
    """Raised when loopback_only=True blocks a non-loopback UDP destination."""


def is_loopback_host(host: str) -> bool:
    """Strictly validate whether `host` is a loopback IP address via stdlib ipaddress."""
    try:
        return ipaddress.ip_address(str(host).strip()).is_loopback
    except ValueError:
        return False


def _parse_targets_env(raw: str, default_port: int) -> List[Tuple[str, int]]:
    targets: List[Tuple[str, int]] = []
    for token in raw.split(","):
        tok = token.strip()
        if not tok:
            continue
        if tok.startswith("[") and "]:" in tok:
            host_part, port_part = tok[1:].rsplit("]:", 1)
            targets.append((host_part.strip(), int(port_part.strip())))
        elif tok.count(":") == 1:
            host_part, port_part = tok.rsplit(":", 1)
            targets.append((host_part.strip(), int(port_part.strip())))
        else:
            targets.append((tok, default_port))
    return targets


@dataclass
class TransportConfig:
    port: int = DEFAULT_LIFX_PORT
    unicast_targets: Optional[List[Tuple[str, int]]] = None
    allow_broadcast: bool = True
    use_fallback_hints: bool = True
    loopback_only: bool = False
    devices_config_path: Optional[str] = None
    discovery_timeout: float = 2.4
    retry_interval: float = 4.0
    refresh_interval: float = 60.0
    reconnect_error_threshold: int = 40

    def __post_init__(self):
        self.port = int(self.port)
        self.discovery_timeout = max(0.05, float(self.discovery_timeout))
        self.retry_interval = max(0.05, float(self.retry_interval))
        self.refresh_interval = max(0.1, float(self.refresh_interval))
        self.reconnect_error_threshold = max(1, int(self.reconnect_error_threshold))
        if self.unicast_targets is not None:
            self.unicast_targets = [(str(h).strip(), int(p)) for (h, p) in self.unicast_targets]
        if self.loopback_only:
            self.allow_broadcast = False
            self.use_fallback_hints = False
            if self.unicast_targets:
                for thost, tport in self.unicast_targets:
                    if not is_loopback_host(thost):
                        raise LoopbackPolicyError(
                            f"Blocked non-loopback discovery target {(thost, tport)} while loopback_only=True"
                        )

    @classmethod
    def from_env(cls) -> "TransportConfig":
        def _env_float(key: str, default: float) -> float:
            raw = os.environ.get(key, "").strip()
            if not raw:
                return default
            try:
                return float(raw)
            except ValueError:
                return default

        def _env_int(key: str, default: int) -> int:
            raw = os.environ.get(key, "").strip()
            if not raw:
                return default
            try:
                return int(raw)
            except ValueError:
                return default

        port = _env_int("LIFX_LAN_PORT", DEFAULT_LIFX_PORT)
        loopback_only = os.environ.get("LIFX_LOOPBACK_ONLY", "").strip().lower() in ("1", "true", "yes", "on")
        raw_targets = os.environ.get("LIFX_DISCOVERY_TARGETS", "").strip()
        unicast_targets: Optional[List[Tuple[str, int]]] = None
        allow_broadcast = not loopback_only
        use_fallback_hints = not loopback_only
        if raw_targets:
            unicast_targets = _parse_targets_env(raw_targets, port)
            allow_broadcast = False
            use_fallback_hints = False

        devices_cfg = os.environ.get("LIFX_DEVICES_CONFIG", "").strip() or None
        return cls(
            port=port,
            unicast_targets=unicast_targets,
            allow_broadcast=allow_broadcast,
            use_fallback_hints=use_fallback_hints,
            loopback_only=loopback_only,
            devices_config_path=devices_cfg,
            discovery_timeout=_env_float("LIFX_DISCOVERY_TIMEOUT", 2.4),
            retry_interval=_env_float("LIFX_RETRY_INTERVAL", 4.0),
            refresh_interval=_env_float("LIFX_REFRESH_INTERVAL", 60.0),
            reconnect_error_threshold=_env_int("LIFX_RECONNECT_ERRORS", 40),
        )


def resolve_transport(transport: Optional[TransportConfig] = None) -> TransportConfig:
    """Return explicit TransportConfig or construct one from environment variables."""
    return transport if transport is not None else TransportConfig.from_env()


def safe_sendto(
    sock: socket.socket,
    data: bytes,
    addr: Tuple[str, int],
    transport: Optional[TransportConfig] = None,
) -> int:
    """Checked UDP sendto enforcing loopback_only safety before touching the socket."""
    cfg = resolve_transport(transport)
    if cfg.loopback_only and not is_loopback_host(addr[0]):
        raise LoopbackPolicyError(f"Blocked non-loopback UDP send to {addr} while loopback_only=True")
    return sock.sendto(data, addr)


def _dispatch_sendto(
    sock: socket.socket,
    data: bytes,
    addr: Tuple[str, int],
    transport: Optional[TransportConfig] = None,
    sendto_fn: Optional[Callable] = None,
) -> int:
    """Route UDP sends through optional hook or patched facade safe_sendto (e.g., tests)."""
    if sendto_fn is not None:
        return sendto_fn(sock, data, addr, transport)
    lan_mod = sys.modules.get("lib.lan_engine")
    if lan_mod is not None:
        facade_fn = getattr(lan_mod, "safe_sendto", None)
        if facade_fn is not None and facade_fn is not safe_sendto:
            return facade_fn(sock, data, addr, transport)
    return safe_sendto(sock, data, addr, transport)


# ---------------------------------------------------------------------------
# LIFX LAN Binary Packet Encoders
# ---------------------------------------------------------------------------


def encode_lifx_header(
    size: int,
    target_hex: str,
    seq: int,
    pkt_type: int,
    tagged: bool = False,
    res_req: bool = False,
    ack_req: bool = False,
    source_id: int = DEFAULT_SOURCE_ID,
) -> bytes:
    proto_flags = 1024 | 0x1000
    if tagged:
        proto_flags |= 0x2000
    if tagged or not target_hex or target_hex == "000000000000":
        target_bytes = b"\x00" * 8
    else:
        target_bytes = bytes.fromhex(target_hex[:12]) + b"\x00\x00"
    addr_flags = (0x01 if res_req else 0x00) | (0x02 if ack_req else 0x00)
    return struct.pack(
        "<HHI8s6sBBQHH",
        size,
        proto_flags,
        source_id,
        target_bytes,
        b"\x00" * 6,
        addr_flags,
        seq & 0xFF,
        0,
        pkt_type,
        0,
    )


def encode_set_light_power(serial: str, seq: int, on: bool = True, duration_ms: int = 400) -> bytes:
    hdr = encode_lifx_header(42, serial, seq, 117)
    return hdr + struct.pack("<HI", 65535 if on else 0, max(0, int(duration_ms)))


def encode_clear_multizone_effect(serial: str, seq: int) -> bytes:
    hdr = encode_lifx_header(95, serial, seq, 508)
    payload = struct.pack("<IBHIQII32s", 1, 0, 0, 0, 0, 0, 0, b"\x00" * 32)
    return hdr + payload


def encode_extended_color_zones_packets(
    serial: str,
    seq: int,
    colors: list,
    duration_ms: int = 280,
) -> list:
    total = len(colors)
    if total == 0:
        return []
    packets = []
    for start_idx in range(0, total, 82):
        chunk = colors[start_idx : start_idx + 82]
        is_last = (start_idx + 82) >= total
        apply_flag = 1 if is_last else 0
        hdr = encode_lifx_header(700, serial, (seq + len(packets)) & 0xFF, 510)
        body = bytearray(struct.pack("<IBHB", max(0, int(duration_ms)), apply_flag, start_idx, len(chunk)))
        for h, s, b, k in chunk:
            body.extend(struct.pack("<HHHH", h, s, b, k))
        if len(chunk) < 82:
            body.extend(b"\x00" * ((82 - len(chunk)) * 8))
        packets.append(hdr + bytes(body))
    return packets


# ---------------------------------------------------------------------------
# Interface Enumeration, Hardware Prep, Discovery & Readback
# ---------------------------------------------------------------------------


def active_ipv4_interfaces() -> list:
    ifaces = []
    try:
        out = subprocess.check_output(
            ["/sbin/ifconfig"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=3.0,
        )
        curr_name = None
        curr_up = False
        for line in out.splitlines():
            if line and not line[0].isspace() and ":" in line:
                curr_name = line.split(":", 1)[0]
                curr_up = "UP" in line and "RUNNING" in line and "LOOPBACK" not in line
            elif curr_up and "inet " in line:
                parts = line.strip().split()
                ip = parts[1]
                bcast = parts[parts.index("broadcast") + 1] if "broadcast" in parts else None
                if not ip.startswith("127.") and not ip.startswith("169.254.") and bcast:
                    ifaces.append((curr_name, ip, bcast))
    except Exception:
        pass
    if not ifaces:
        ifaces.append(("default", "0.0.0.0", "255.255.255.255"))
    return ifaces


def send_fixture_prep_packets(
    sock: socket.socket,
    fixtures: list,
    seq: int = 10,
    transport: Optional[TransportConfig] = None,
    duration_ms: int = 450,
    rounds: int = 2,
    cancel_event: Optional[threading.Event] = None,
    sendto_fn: Optional[Callable] = None,
) -> int:
    """Send SetLightPower(117) ON + SetMultiZoneEffect(508) OFF to given fixtures."""
    cfg = resolve_transport(transport)
    for r_idx in range(max(1, rounds)):
        if cancel_event is not None and cancel_event.is_set():
            break
        for f in fixtures:
            if cancel_event is not None and cancel_event.is_set():
                break
            addr = (f["ip"], int(f.get("port", cfg.port)))
            try:
                _dispatch_sendto(
                    sock,
                    encode_set_light_power(f["serial"], seq, on=True, duration_ms=duration_ms),
                    addr,
                    cfg,
                    sendto_fn=sendto_fn,
                )
                seq = (seq + 1) & 0xFF
                _dispatch_sendto(
                    sock,
                    encode_clear_multizone_effect(f["serial"], seq),
                    addr,
                    cfg,
                    sendto_fn=sendto_fn,
                )
                seq = (seq + 1) & 0xFF
            except LoopbackPolicyError:
                raise
            except OSError:
                pass
        if r_idx + 1 < rounds:
            if cancel_event is not None:
                if cancel_event.wait(0.025):
                    break
            else:
                time.sleep(0.025)
    return seq


def discover_multizone_fixtures(
    target_filter: str = "all",
    timeout: Optional[float] = None,
    transport: Optional[TransportConfig] = None,
    stop_event: Optional[threading.Event] = None,
    sendto_fn: Optional[Callable] = None,
) -> list:
    cfg = resolve_transport(transport)
    eff_timeout = cfg.discovery_timeout if timeout is None else max(0.05, float(timeout))

    if cfg.loopback_only and cfg.unicast_targets:
        for thost, tport in cfg.unicast_targets:
            if not is_loopback_host(thost):
                raise LoopbackPolicyError(
                    f"Blocked non-loopback discovery target {(thost, tport)} while loopback_only=True"
                )

    devices = load_device_config(config_path=cfg.devices_config_path)
    roles_by_serial = build_fixture_roles(devices)
    labels_by_serial = {d["serial"]: d["label"] for d in devices}
    fallback_hints = build_fallback_hints(devices)

    socks: List[Tuple[str, str, Optional[str], socket.socket]] = []
    try:
        if cfg.loopback_only or not cfg.allow_broadcast:
            s = None
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.setblocking(False)
                bind_host = "127.0.0.1" if cfg.loopback_only else "0.0.0.0"
                s.bind((bind_host, 0))
                socks.append(("lo0" if cfg.loopback_only else "unicast", bind_host, None, s))
            except OSError:
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass
        else:
            for name, ip, bcast in active_ipv4_interfaces():
                s = None
                try:
                    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    s.setblocking(False)
                    s.bind((ip, 0))
                    socks.append((name, ip, bcast, s))
                except OSError:
                    if s is not None:
                        try:
                            s.close()
                        except OSError:
                            pass

        if not socks:
            return []

        deadline = time.monotonic() + eff_timeout
        wave_gap = min(0.04, eff_timeout / 6.0)
        probe = encode_lifx_header(36, "000000000000", 1, 2, tagged=True, res_req=True)
        for wave in range(3):
            if stop_event is not None and stop_event.is_set():
                return []
            for _, _, bcast, s in socks:
                if cfg.allow_broadcast and bcast:
                    for dest in ((bcast, cfg.port), ("255.255.255.255", cfg.port)):
                        try:
                            _dispatch_sendto(s, probe, dest, cfg, sendto_fn=sendto_fn)
                        except LoopbackPolicyError:
                            raise
                        except OSError:
                            pass
                if cfg.use_fallback_hints:
                    for serial, hint_ip, _, _ in fallback_hints:
                        if cfg.loopback_only and not is_loopback_host(hint_ip):
                            continue
                        try:
                            _dispatch_sendto(s, encode_lifx_header(36, serial, 10, 511, res_req=True), (hint_ip, cfg.port), cfg, sendto_fn=sendto_fn)
                            _dispatch_sendto(s, encode_lifx_header(36, serial, 11, 23, res_req=True), (hint_ip, cfg.port), cfg, sendto_fn=sendto_fn)
                        except LoopbackPolicyError:
                            raise
                        except OSError:
                            pass
                if cfg.unicast_targets:
                    for thost, tport in cfg.unicast_targets:
                        try:
                            _dispatch_sendto(s, probe, (thost, tport), cfg, sendto_fn=sendto_fn)
                        except LoopbackPolicyError:
                            raise
                        except OSError:
                            pass
            if wave < 2:
                if stop_event is not None:
                    if stop_event.wait(wave_gap):
                        return []
                else:
                    time.sleep(wave_gap)

        sock_meta = {s: (name, local_ip) for name, local_ip, _, s in socks}
        sock_list = [s for _, _, _, s in socks]
        found: Dict[str, dict] = {}
        last_queried: Dict[str, float] = {}
        deadline = max(deadline, time.monotonic() + min(eff_timeout, 0.12))

        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                break
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            try:
                readable, _, _ = select.select(sock_list, [], [], min(0.025, rem))
            except (OSError, ValueError):
                break
            for s in readable:
                name, local_ip = sock_meta[s]
                while True:
                    try:
                        data, (sender_ip, sender_port) = s.recvfrom(2048)
                    except OSError:
                        break
                    if len(data) < 36:
                        continue
                    _, _, _, target_bytes, _, _, _, _, pkt_type, _ = struct.unpack("<HHI8s6sBBQHH", data[:36])
                    serial = target_bytes[:6].hex()
                    if serial == "000000000000":
                        continue
                    dev = found.setdefault(
                        serial,
                        {
                            "serial": serial,
                            "ip": sender_ip,
                            "port": sender_port,
                            "local_ip": local_ip,
                            "interface": name,
                            "label": labels_by_serial.get(serial, serial),
                            "power": "on",
                            "zones_count": 0,
                            "extended_multizone": False,
                            "role": roles_by_serial.get(serial, "peer"),
                        },
                    )
                    dev["ip"] = sender_ip
                    dev["port"] = sender_port
                    payload = data[36:]
                    if pkt_type == 25 and len(payload) >= 32:
                        lbl = payload[:32].split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
                        if lbl:
                            dev["label"] = lbl
                    elif pkt_type in (22, 118) and len(payload) >= 2:
                        dev["power"] = "on" if struct.unpack("<H", payload[:2])[0] > 0 else "off"
                    elif pkt_type in (503, 506) and len(payload) >= 2:
                        dev["zones_count"] = max(dev["zones_count"], payload[0])
                    elif pkt_type == 512 and len(payload) >= 5:
                        dev["zones_count"] = struct.unpack("<H", payload[:2])[0]
                        dev["extended_multizone"] = True

                    now_q = time.monotonic()
                    prev_q = last_queried.get(serial)
                    need_query = prev_q is None or (
                        dev["zones_count"] <= 1 and pkt_type == 3 and (now_q - prev_q) >= 0.15
                    )
                    if need_query:
                        last_queried[serial] = now_q
                        dest = (sender_ip, sender_port)
                        try:
                            _dispatch_sendto(s, encode_lifx_header(36, serial, 2, 23, res_req=True), dest, cfg, sendto_fn=sendto_fn)
                            _dispatch_sendto(s, encode_lifx_header(36, serial, 3, 116, res_req=True), dest, cfg, sendto_fn=sendto_fn)
                            _dispatch_sendto(s, encode_lifx_header(36, serial, 4, 511, res_req=True), dest, cfg, sendto_fn=sendto_fn)
                            _dispatch_sendto(
                                s,
                                encode_lifx_header(38, serial, 5, 502, res_req=True) + struct.pack("<BB", 0, 255),
                                dest,
                                cfg,
                                sendto_fn=sendto_fn,
                            )
                        except LoopbackPolicyError:
                            raise
                        except OSError:
                            pass
    finally:
        for _, _, _, s in socks:
            try:
                s.close()
            except OSError:
                pass

    multizone = [d for d in found.values() if d["zones_count"] > 1]
    if not target_filter or target_filter.strip().lower() == "all":
        return sorted(multizone, key=lambda x: (0 if x["role"] == "bottom" else 1, x["serial"]))

    tokens = {t.strip().lower().removeprefix("id:") for t in target_filter.split(",") if t.strip()}
    return sorted(
        [
            d
            for d in multizone
            if d["serial"].lower() in tokens
            or d["label"].lower() in tokens
            or d["ip"].lower() in tokens
            or f"{d['ip']}:{d.get('port', cfg.port)}".lower() in tokens
            or d["role"].lower() in tokens
        ],
        key=lambda x: (0 if x["role"] == "bottom" else 1, x["serial"]),
    )


def _open_dedicated_udp_socket(cfg: TransportConfig) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setblocking(False)
        if cfg.loopback_only:
            sock.bind(("127.0.0.1", 0))
    except BaseException:
        try:
            sock.close()
        except OSError:
            pass
        raise
    return sock


def readback_fixture_zones(
    sock: Optional[socket.socket],
    fixtures: list,
    transport: Optional[TransportConfig] = None,
    timeout: float = 0.5,
    stop_event: Optional[threading.Event] = None,
    sendto_fn: Optional[Callable] = None,
) -> Dict[str, dict]:
    """Bounds-checked, serial-filtered GetExtendedColorZones (511/512) zone readback.

    Supports arbitrary zone counts (including >24 and multi-packet >82 responses)
    and rejects truncated or foreign-serial packets without raising struct.error.
    """
    if not fixtures:
        return {}
    cfg = resolve_transport(transport)
    expected_serials = {f["serial"] for f in fixtures}
    owns_sock = sock is None
    if owns_sock:
        try:
            s = _open_dedicated_udp_socket(cfg)
        except OSError:
            return {}
    else:
        s = sock

    collected: Dict[str, dict] = {}
    complete: set = set()
    try:
        for idx, f in enumerate(fixtures):
            addr = (f["ip"], int(f.get("port", cfg.port)))
            try:
                _dispatch_sendto(
                    s,
                    encode_lifx_header(36, f["serial"], 200 + idx, 511, res_req=True),
                    addr,
                    cfg,
                    sendto_fn=sendto_fn,
                )
            except LoopbackPolicyError:
                raise
            except OSError:
                pass

        deadline = time.monotonic() + max(0.05, float(timeout))
        while time.monotonic() < deadline and len(complete) < len(expected_serials):
            if stop_event is not None and stop_event.is_set():
                break
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            try:
                readable, _, _ = select.select([s], [], [], min(0.025, rem))
            except (OSError, ValueError):
                break
            if not readable:
                continue
            while True:
                try:
                    data, (sender_ip, sender_port) = s.recvfrom(2048)
                except OSError:
                    break
                if len(data) < 41:
                    continue
                _, _, _, target_bytes, _, _, _, _, pkt_type, _ = struct.unpack("<HHI8s6sBBQHH", data[:36])
                if pkt_type != 512:
                    continue
                serial = target_bytes[:6].hex()
                if serial not in expected_serials:
                    continue
                z_count, zone_index, raw_count = struct.unpack("<HHB", data[36:41])
                avail_colors = (len(data) - 41) // 8
                colors_count = min(raw_count, avail_colors)
                if z_count <= 0 or colors_count <= 0:
                    continue

                rec = collected.setdefault(
                    serial,
                    {
                        "serial": serial,
                        "ip": sender_ip,
                        "port": sender_port,
                        "zones_count": z_count,
                        "_zone_map": {},
                    },
                )
                rec["ip"] = sender_ip
                rec["port"] = sender_port
                rec["zones_count"] = z_count
                zmap = rec["_zone_map"]
                for i in range(colors_count):
                    zi = zone_index + i
                    if zi >= z_count:
                        break
                    off = 41 + i * 8
                    h_r, s_r, b_r, k_r = struct.unpack("<HHHH", data[off : off + 8])
                    zmap[zi] = ((h_r / 65535.0) * 360.0, s_r / 65535.0, b_r / 65535.0, float(k_r))
                if len(zmap) >= z_count or (zone_index + colors_count) >= z_count:
                    complete.add(serial)
    finally:
        if owns_sock:
            try:
                s.close()
            except OSError:
                pass

    results: Dict[str, dict] = {}
    for serial, rec in collected.items():
        zmap = rec.pop("_zone_map")
        ordered = [zmap[i] for i in sorted(zmap.keys())]
        if ordered:
            rec["zones"] = ordered
            results[serial] = rec
    return results


def verify_live_readback(
    sock: Optional[socket.socket],
    fixtures: list,
    transport: Optional[TransportConfig] = None,
    timeout: float = 0.5,
    stop_event: Optional[threading.Event] = None,
    sendto_fn: Optional[Callable] = None,
) -> list:
    """Query GetExtendedColorZones (511) and return verified (serial, ip, zones_count, z0) tuples."""
    by_serial = readback_fixture_zones(
        sock,
        fixtures,
        transport=transport,
        timeout=timeout,
        stop_event=stop_event,
        sendto_fn=sendto_fn,
    )
    verified = []
    for f in fixtures:
        info = by_serial.get(f["serial"])
        if not info or not info.get("zones"):
            continue
        h0, s0, b0, k0 = info["zones"][0]
        verified.append(
            (
                info["serial"],
                info["ip"],
                info["zones_count"],
                (round(h0, 1), round(s0, 3), round(b0, 3), int(round(k0))),
            )
        )
    return verified


def probe_fixture_liveness(
    fixtures: list,
    transport: Optional[TransportConfig] = None,
    timeout: float = 0.45,
    stop_event: Optional[threading.Event] = None,
    sendto_fn: Optional[Callable] = None,
) -> Dict[str, dict]:
    """Direct unicast 511 + 116 liveness probe for fixtures missed by periodic broadcast refresh."""
    if not fixtures:
        return {}
    cfg = resolve_transport(transport)
    expected_serials = {f["serial"] for f in fixtures}
    try:
        s = _open_dedicated_udp_socket(cfg)
    except OSError:
        return {}

    alive: Dict[str, dict] = {}
    try:
        for idx, f in enumerate(fixtures):
            addr = (f["ip"], int(f.get("port", cfg.port)))
            try:
                _dispatch_sendto(
                    s,
                    encode_lifx_header(36, f["serial"], 150 + idx * 2, 511, res_req=True),
                    addr,
                    cfg,
                    sendto_fn=sendto_fn,
                )
                _dispatch_sendto(
                    s,
                    encode_lifx_header(36, f["serial"], 151 + idx * 2, 116, res_req=True),
                    addr,
                    cfg,
                    sendto_fn=sendto_fn,
                )
            except LoopbackPolicyError:
                raise
            except OSError:
                pass

        deadline = time.monotonic() + max(0.05, float(timeout))
        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                break
            if len(alive) == len(expected_serials) and all(
                v.get("got_zones") and v.get("got_power") for v in alive.values()
            ):
                break
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            try:
                readable, _, _ = select.select([s], [], [], min(0.025, rem))
            except (OSError, ValueError):
                break
            if not readable:
                continue
            while True:
                try:
                    data, (sender_ip, sender_port) = s.recvfrom(2048)
                except OSError:
                    break
                if len(data) < 36:
                    continue
                _, _, _, target_bytes, _, _, _, _, pkt_type, _ = struct.unpack("<HHI8s6sBBQHH", data[:36])
                serial = target_bytes[:6].hex()
                if serial not in expected_serials:
                    continue
                payload = data[36:]
                if pkt_type == 512 and len(payload) >= 5:
                    rec = alive.setdefault(
                        serial,
                        {
                            "serial": serial,
                            "ip": sender_ip,
                            "port": sender_port,
                            "power": None,
                            "zones_count": 0,
                            "got_zones": False,
                            "got_power": False,
                        },
                    )
                    rec["ip"] = sender_ip
                    rec["port"] = sender_port
                    rec["zones_count"] = struct.unpack("<H", payload[:2])[0]
                    rec["got_zones"] = True
                elif pkt_type in (22, 118) and len(payload) >= 2:
                    rec = alive.setdefault(
                        serial,
                        {
                            "serial": serial,
                            "ip": sender_ip,
                            "port": sender_port,
                            "power": None,
                            "zones_count": 0,
                            "got_zones": False,
                            "got_power": False,
                        },
                    )
                    rec["ip"] = sender_ip
                    rec["port"] = sender_port
                    rec["power"] = "on" if struct.unpack("<H", payload[:2])[0] > 0 else "off"
                    rec["got_power"] = True
    finally:
        try:
            s.close()
        except OSError:
            pass

    return alive
