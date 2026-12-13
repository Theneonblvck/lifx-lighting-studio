"""
Zero-dependency native LIFX LAN UDP 56700 MultiZone streaming engine.

Shared runtime for generative multi-layered effects on LIFX Neon / LightLines
fixtures. Discovers live multizone fixtures across all active IPv4 interfaces,
clears conflicting firmware MOVE effects, streams atomic SetExtendedColorZones
(pkt 510) frames with overlapping hardware cross-dissolves, verifies hardware
state via GetExtendedColorZones (511/512), and settles smoothly on shutdown.
"""

import argparse
import colorsys
import math
import signal
import socket
import struct
import subprocess
import sys
import time

DEFAULT_SOURCE_ID = 0x4C465853  # "LFXS"

FIXTURE_ROLES = {
    "d073d5780708": "top",     # Neon Indoor2 / LightLines #1 (T)
    "d073d577e61e": "bottom",  # LightLines #2 (B)
}

FALLBACK_HINTS = [
    ("d073d5780708", "10.0.0.117", 24, "Neon Indoor2"),
    ("d073d577e61e", "10.0.0.179", 24, "LightLines #2 (B)"),
]


# ---------------------------------------------------------------------------
# Color & Smooth Math Primitives
# ---------------------------------------------------------------------------


def clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if v < lo else (hi if v > hi else v)


def smootherstep(t: float) -> float:
    """C2-continuous quintic easing: zero 1st and 2nd derivative at endpoints."""
    u = clamp(t)
    return u * u * u * (u * (u * 6.0 - 15.0) + 10.0)


def det_hash(a: int, b: int, salt: int) -> float:
    """Deterministic pseudo-random float in [0, 1)."""
    raw = math.sin(float(a * 1277 + b * 3571 + salt * 613 + 17)) * 43758.5453123
    return raw - math.floor(raw)


def shortest_hue_delta(h0: float, h1: float) -> float:
    """Signed shortest angular delta in degrees (-180, 180]."""
    d = (h1 - h0) % 360.0
    if d > 180.0:
        d -= 360.0
    return d


def interp_hsbk(c1, c2, t: float, ease: bool = True):
    """Smooth shortest-arc HSBK interpolation (hue_deg, sat_0_1, bri_0_1, kelvin)."""
    u = smootherstep(t) if ease else clamp(t)
    h0, s0, b0, k0 = c1
    h1, s1, b1, k1 = c2
    dh = shortest_hue_delta(h0, h1)
    hue = (h0 + dh * u) % 360.0
    sat = clamp(s0 + (s1 - s0) * u)
    bri = clamp(b0 + (b1 - b0) * u)
    kelvin = clamp(k0 + (k1 - k0) * u, 1500.0, 9000.0)
    return (hue, sat, bri, kelvin)


def sample_palette(stops, t: float):
    """Sample a multi-stop HSBK palette with C2-smooth interpolation."""
    u = clamp(t)
    scaled = u * (len(stops) - 1)
    idx = int(math.floor(scaled))
    frac = scaled - idx
    c1 = stops[min(idx, len(stops) - 1)]
    c2 = stops[min(idx + 1, len(stops) - 1)]
    return interp_hsbk(c1, c2, frac, ease=True)


def hsb_to_rgb(h_deg: float, s: float, b: float):
    """Convert HSB (hue 0..360, s 0..1, b 0..1) to linear-ish RGB tuple in [0, 1]."""
    return colorsys.hsv_to_rgb((h_deg % 360.0) / 360.0, clamp(s), clamp(b))


def rgb_to_hsbk(r: float, g: float, b: float, kelvin: float = 3500.0):
    """Convert RGB in [0, 1] to (hue_deg, sat_0_1, bri_0_1, kelvin)."""
    h, s, v = colorsys.rgb_to_hsv(clamp(r), clamp(g), clamp(b))
    return (h * 360.0, clamp(s), clamp(v), clamp(kelvin, 1500.0, 9000.0))


def screen_blend_hsbk(base, layer, weight: float):
    """Optical screen-like additive blend in RGB space, preserving vividness on crossings."""
    w = clamp(weight)
    if w <= 1e-4:
        return base
    r0, g0, b0 = hsb_to_rgb(base[0], base[1], base[2])
    r1, g1, b1 = hsb_to_rgb(layer[0], layer[1], layer[2])
    # Soft optical screen: 1 - (1 - a) * (1 - w * b)
    r = 1.0 - (1.0 - r0) * (1.0 - w * r1)
    g = 1.0 - (1.0 - g0) * (1.0 - w * g1)
    b = 1.0 - (1.0 - b0) * (1.0 - w * b1)
    k = base[3] + (layer[3] - base[3]) * w
    return rgb_to_hsbk(r, g, b, k)


def to_lan_hsbk(hsbk) -> list:
    """Convert (hue_deg, sat_0_1, bri_0_1, kelvin) to LIFX LAN 16-bit HSBK ints."""
    h, s, b, k = hsbk
    return [
        max(0, min(65535, int(round(((h % 360.0) / 360.0) * 65535.0)))),
        max(0, min(65535, int(round(clamp(s) * 65535.0)))),
        max(0, min(65535, int(round(clamp(b) * 65535.0)))),
        max(1500, min(9000, int(round(k)))),
    ]


class ZoneDamper:
    """Per-zone temporal exponential smoother in HSBK space."""

    def __init__(self, zone_count: int, tau: float = 0.18):
        self.zone_count = zone_count
        self.tau = max(0.02, tau)
        self.prev = None

    def smooth(self, raw_zones: list, dt: float) -> list:
        if self.prev is None or len(self.prev) != len(raw_zones):
            self.prev = list(raw_zones)
            return list(raw_zones)
        alpha = 1.0 - math.exp(-max(0.001, dt) / self.tau)
        out = [interp_hsbk(self.prev[i], raw_zones[i], alpha, ease=False) for i in range(len(raw_zones))]
        self.prev = out
        return out


class RGBZoneDamper:
    """Per-zone temporal exponential smoother in linear RGB + Kelvin space.

    Ideal for optically blended presets (pendulums, prisms, refractions) where
    colors pass smoothly through pale white without polar hue-angle whipping.
    """

    def __init__(self, zone_count: int, tau: float = 0.18):
        self.zone_count = zone_count
        self.tau = max(0.02, tau)
        self.prev_rgbk = None

    def smooth(self, raw_zones: list, dt: float) -> list:
        cur = [(*hsb_to_rgb(h, s, b), k) for (h, s, b, k) in raw_zones]
        if self.prev_rgbk is None or len(self.prev_rgbk) != len(cur):
            self.prev_rgbk = cur
            return list(raw_zones)
        alpha = 1.0 - math.exp(-max(0.001, dt) / self.tau)
        nxt = []
        out = []
        for (r0, g0, b0, k0), (r1, g1, b1, k1) in zip(self.prev_rgbk, cur):
            r = r0 + (r1 - r0) * alpha
            g = g0 + (g1 - g0) * alpha
            b = b0 + (b1 - b0) * alpha
            k = k0 + (k1 - k0) * alpha
            nxt.append((r, g, b, k))
            out.append(rgb_to_hsbk(r, g, b, k))
        self.prev_rgbk = nxt
        return out


# ---------------------------------------------------------------------------
# LIFX LAN UDP 56700 Binary Protocol Encoding & Discovery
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


def active_ipv4_interfaces() -> list:
    ifaces = []
    try:
        out = subprocess.check_output(["/sbin/ifconfig"], text=True, stderr=subprocess.DEVNULL)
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


def discover_multizone_fixtures(target_filter: str = "all", timeout: float = 2.4) -> list:
    ifaces = active_ipv4_interfaces()
    socks = []
    for name, ip, bcast in ifaces:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.setblocking(False)
            s.bind((ip, 0))
            socks.append((name, ip, bcast, s))
        except Exception:
            pass

    probe = encode_lifx_header(36, "000000000000", 1, 2, tagged=True, res_req=True)
    for _ in range(3):
        for _, _, bcast, s in socks:
            try:
                s.sendto(probe, (bcast, 56700))
                s.sendto(probe, ("255.255.255.255", 56700))
            except Exception:
                pass
            for serial, hint_ip, _, _ in FALLBACK_HINTS:
                try:
                    s.sendto(encode_lifx_header(36, serial, 10, 511, res_req=True), (hint_ip, 56700))
                    s.sendto(encode_lifx_header(36, serial, 11, 23, res_req=True), (hint_ip, 56700))
                except Exception:
                    pass
        time.sleep(0.06)

    found = {}
    queried = set()
    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:
        for name, local_ip, _, s in socks:
            while True:
                try:
                    data, (sender_ip, _) = s.recvfrom(2048)
                except Exception:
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
                        "local_ip": local_ip,
                        "interface": name,
                        "label": serial,
                        "power": "on",
                        "zones_count": 0,
                        "extended_multizone": False,
                        "role": FIXTURE_ROLES.get(serial, "peer"),
                    },
                )
                dev["ip"] = sender_ip
                payload = data[36:]
                if pkt_type == 25 and len(payload) >= 32:
                    dev["label"] = payload[:32].split(b"\x00", 1)[0].decode("utf-8", errors="replace")
                elif pkt_type in (22, 118) and len(payload) >= 2:
                    dev["power"] = "on" if struct.unpack("<H", payload[:2])[0] > 0 else "off"
                elif pkt_type in (503, 506) and len(payload) >= 2:
                    dev["zones_count"] = max(dev["zones_count"], payload[0])
                elif pkt_type == 512 and len(payload) >= 5:
                    dev["zones_count"] = struct.unpack("<H", payload[:2])[0]
                    dev["extended_multizone"] = True

                if serial not in queried or (dev["zones_count"] <= 1 and pkt_type == 3):
                    queried.add(serial)
                    try:
                        s.sendto(encode_lifx_header(36, serial, 2, 23, res_req=True), (sender_ip, 56700))
                        s.sendto(encode_lifx_header(36, serial, 3, 116, res_req=True), (sender_ip, 56700))
                        s.sendto(encode_lifx_header(36, serial, 4, 511, res_req=True), (sender_ip, 56700))
                        s.sendto(encode_lifx_header(38, serial, 5, 502, res_req=True) + struct.pack("<BB", 0, 255), (sender_ip, 56700))
                    except Exception:
                        pass
        time.sleep(0.025)

    for _, _, _, s in socks:
        s.close()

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
        ],
        key=lambda x: (0 if x["role"] == "bottom" else 1, x["serial"]),
    )


def verify_live_readback(sock: socket.socket, fixtures: list) -> list:
    for idx, f in enumerate(fixtures):
        try:
            sock.sendto(encode_lifx_header(36, f["serial"], 200 + idx, 511, res_req=True), (f["ip"], 56700))
        except Exception:
            pass
    verified = []
    deadline = time.monotonic() + 0.5
    seen = set()
    while time.monotonic() < deadline and len(seen) < len(fixtures):
        try:
            data, (sender_ip, _) = sock.recvfrom(2048)
        except Exception:
            time.sleep(0.015)
            continue
        if len(data) >= 49:
            _, _, _, target_bytes, _, _, _, _, pkt_type, _ = struct.unpack("<HHI8s6sBBQHH", data[:36])
            serial = target_bytes[:6].hex()
            if pkt_type == 512 and serial not in seen:
                seen.add(serial)
                z_count = struct.unpack("<H", data[36:38])[0]
                h0, s0, b0, k0 = struct.unpack("<HHHH", data[41:49])
                h_deg = round((h0 / 65535.0) * 360.0, 1)
                verified.append((serial, sender_ip, z_count, (h_deg, round(s0 / 65535.0, 3), round(b0 / 65535.0, 3), k0)))
    return verified


# ---------------------------------------------------------------------------
# Generic Effect Harness (Dry-Run + Live Streaming)
# ---------------------------------------------------------------------------


def run_dry_check(name: str, description: str, renderer_factory, brightness: float = 1.0, speed: float = 1.0, fps: float = 20.0, duration_s: float = 30.0):
    """Simulate 30s on virtual Bottom + Top 24-zone strips and report continuity metrics."""
    dt = 1.0 / max(5.0, min(60.0, fps))
    bottom = renderer_factory(zone_count=24, role="bottom", fixture_index=0, brightness=brightness, speed=speed)
    top = renderer_factory(zone_count=24, role="top", fixture_index=1, brightness=brightness, speed=speed)

    print(f"[DRY-RUN] {name} — {description}", flush=True)
    max_bri_jump = 0.0
    max_rgb_jump = 0.0
    min_bri, max_bri = 1.0, 0.0
    min_k, max_k = 9000, 1500
    prev_frames = {"bottom": None, "top": None}

    steps = int(duration_s / dt)
    for step in range(steps):
        t = step * dt
        b_hsbk = bottom.render_hsbk(t, dt)
        t_hsbk = top.render_hsbk(t, dt)

        for role, frame in (("bottom", b_hsbk), ("top", t_hsbk)):
            if len(frame) != 24:
                sys.exit(f"[FAIL] {name} ({role}) returned {len(frame)} zones instead of 24")
            for h, s, b, k in frame:
                if not (0.0 <= s <= 1.0 and 0.0 <= b <= 1.0 and 1500 <= k <= 9000):
                    sys.exit(f"[FAIL] {name} ({role}) out-of-range HSBK: {(h, s, b, k)}")
                if b < min_bri:
                    min_bri = b
                if b > max_bri:
                    max_bri = b
                if k < min_k:
                    min_k = k
                if k > max_k:
                    max_k = k
            prev = prev_frames[role]
            if prev is not None:
                for z in range(24):
                    db = abs(frame[z][2] - prev[z][2])
                    if db > max_bri_jump:
                        max_bri_jump = db
                    r0, g0, b0 = hsb_to_rgb(prev[z][0], prev[z][1], prev[z][2])
                    r1, g1, b1 = hsb_to_rgb(frame[z][0], frame[z][1], frame[z][2])
                    drgb = math.sqrt((r1 - r0) ** 2 + (g1 - g0) ** 2 + (b1 - b0) ** 2)
                    if drgb > max_rgb_jump:
                        max_rgb_jump = drgb
            prev_frames[role] = frame

        if step in (0, int(10.0 / dt), int(22.0 / dt)):
            b_h = [round(c[0], 0) for c in b_hsbk]
            t_h = [round(c[0], 0) for c in t_hsbk]
            b_b = [c[2] for c in b_hsbk]
            t_b = [c[2] for c in t_hsbk]
            print(
                f"  t={t:4.1f}s | bot h=[{b_h[0]:.0f},{b_h[12]:.0f},{b_h[23]:.0f}]° bri=[{min(b_b):.2f}..{max(b_b):.2f}] "
                f"| top h=[{t_h[0]:.0f},{t_h[12]:.0f},{t_h[23]:.0f}]° bri=[{min(t_b):.2f}..{max(t_b):.2f}]",
                flush=True,
            )

    print(
        f"[OK] {name}: {steps} frames @ {fps:.0f}Hz | bri=[{min_bri:.2f}..{max_bri:.2f}] K=[{int(min_k)}..{int(max_k)}] "
        f"| max_dBri={max_bri_jump:.4f}/frame max_dRGB={max_rgb_jump:.4f}/frame",
        flush=True,
    )


def run_live_effect(
    name: str,
    renderer_factory,
    brightness: float = 1.0,
    speed: float = 1.0,
    fps: float = 20.0,
    fade_factor: float = 5.8,
    target: str = "all",
):
    effective_fps = max(5.0, min(40.0, fps))
    frame_interval = 1.0 / effective_fps
    steady_fade_ms = max(180, int(round(frame_interval * 1000.0 * fade_factor)))

    stop_requested = False

    def _handle_signal(_signum, _frame):
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    while not stop_requested:
        fixtures = discover_multizone_fixtures(target_filter=target)
        if not fixtures:
            print(f"[WAIT] {name}: no LAN MultiZone fixtures reachable yet; retrying in 4s...", flush=True)
            time.sleep(4.0)
            continue

        tx_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        tx_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        tx_sock.setblocking(False)
        local_ips = {f["local_ip"] for f in fixtures if f.get("local_ip")}
        if len(local_ips) == 1:
            try:
                tx_sock.bind((next(iter(local_ips)), 0))
            except OSError:
                pass

        seq = 10
        for _ in range(2):
            for f in fixtures:
                try:
                    tx_sock.sendto(encode_set_light_power(f["serial"], seq, on=True, duration_ms=500), (f["ip"], 56700))
                    seq = (seq + 1) & 0xFF
                    tx_sock.sendto(encode_clear_multizone_effect(f["serial"], seq), (f["ip"], 56700))
                    seq = (seq + 1) & 0xFF
                except OSError:
                    pass
            time.sleep(0.03)

        renderers = {
            f["serial"]: renderer_factory(
                zone_count=f["zones_count"],
                role=f["role"],
                fixture_index=idx,
                brightness=brightness,
                speed=speed,
            )
            for idx, f in enumerate(fixtures)
        }

        summary = ", ".join(
            f"{f['label']} ({f['role']}) [id:{f['serial']} @ {f['ip']} via {f['interface']}, {f['zones_count']}z]"
            for f in fixtures
        )
        print(
            f"[LIVE] {name} @ {effective_fps:.0f}Hz (fade={steady_fade_ms}ms, bri={brightness:.2f}, speed={speed:.2f}) -> {summary}",
            flush=True,
        )

        start_time = time.monotonic()
        last_tick = start_time
        packets_sent = 0
        consecutive_errors = 0
        did_readback = False
        last_heartbeat = start_time
        last_colors = {}

        try:
            while not stop_requested:
                now = time.monotonic()
                dt = clamp(now - last_tick, 0.005, 0.25)
                last_tick = now
                elapsed = now - start_time

                if elapsed < 2.2:
                    blend = smootherstep(elapsed / 2.2)
                    fade_ms = int(round(1350.0 * (1.0 - blend) + steady_fade_ms * blend))
                else:
                    fade_ms = steady_fade_ms

                for f in fixtures:
                    serial = f["serial"]
                    hsbk_zones = renderers[serial].render_hsbk(elapsed, dt)
                    lan_colors = [to_lan_hsbk(c) for c in hsbk_zones]
                    last_colors[serial] = lan_colors
                    pkts = encode_extended_color_zones_packets(serial, seq, lan_colors, duration_ms=fade_ms)
                    seq = (seq + len(pkts)) & 0xFF
                    for pkt in pkts:
                        try:
                            tx_sock.sendto(pkt, (f["ip"], 56700))
                            packets_sent += 1
                            consecutive_errors = 0
                        except OSError:
                            consecutive_errors += 1

                if consecutive_errors >= 40:
                    print("[RECONNECT] Network route interrupted; re-discovering LAN fixtures...", flush=True)
                    break

                if not did_readback and elapsed >= 1.2:
                    did_readback = True
                    for serial, ip, zc, z0 in verify_live_readback(tx_sock, fixtures):
                        print(
                            f"[VERIFIED] id:{serial} ({ip}) {zc}z active -> z0(h={z0[0]}°, s={z0[1]}, b={z0[2]}, {z0[3]}K)",
                            flush=True,
                        )

                if now - last_heartbeat >= 60.0:
                    refreshed = discover_multizone_fixtures(target_filter=target, timeout=1.2)
                    known = {f["serial"]: f for f in fixtures}
                    for rf in refreshed:
                        if rf["serial"] not in known:
                            renderers[rf["serial"]] = renderer_factory(
                                zone_count=rf["zones_count"],
                                role=rf["role"],
                                fixture_index=len(known),
                                brightness=brightness,
                                speed=speed,
                            )
                            print(f"[AUTO-JOIN] Added {rf['label']} [id:{rf['serial']} @ {rf['ip']}]", flush=True)
                        known[rf["serial"]] = rf
                    fixtures = sorted(known.values(), key=lambda x: (0 if x["role"] == "bottom" else 1, x["serial"]))
                    hz = packets_sent / max(0.001, (now - start_time) * max(1, len(fixtures)))
                    print(f"[HEARTBEAT] {name}: {len(fixtures)} fixtures live ({packets_sent} pkts, ~{hz:.1f} Hz/fixture)", flush=True)
                    last_heartbeat = now

                sleep_for = frame_interval - (time.monotonic() - now)
                if sleep_for > 0:
                    time.sleep(sleep_for)
        finally:
            for f in fixtures:
                colors = last_colors.get(f["serial"])
                if colors:
                    try:
                        for pkt in encode_extended_color_zones_packets(f["serial"], seq, colors, duration_ms=1500):
                            tx_sock.sendto(pkt, (f["ip"], 56700))
                        seq = (seq + 1) & 0xFF
                    except Exception:
                        pass
            tx_sock.close()

    print(f"{name} stopped cleanly.", flush=True)


def standard_cli(name: str, description: str, renderer_factory, default_fps: float = 20.0, fade_factor: float = 5.8):
    parser = argparse.ArgumentParser(description=f"{name} — {description}")
    parser.add_argument("--brightness", type=float, default=1.0, help="Global brightness scale (0.15–2.0)")
    parser.add_argument("--speed", type=float, default=1.0, help="Tempo scale (0.2–3.0)")
    parser.add_argument("--fps", type=float, default=default_fps, help=f"Frame rate in Hz (default: {default_fps:.0f})")
    parser.add_argument("--device", type=str, default="all", help="Target selector: 'all' or comma-separated serial/label/ip")
    parser.add_argument("--dry-run", action="store_true", help="Simulate 30s locally and verify smoothness without network egress")
    args = parser.parse_args()

    if args.dry_run:
        run_dry_check(name, description, renderer_factory, brightness=args.brightness, speed=args.speed, fps=args.fps)
    else:
        run_live_effect(name, renderer_factory, brightness=args.brightness, speed=args.speed, fps=args.fps, fade_factor=fade_factor, target=args.device)
