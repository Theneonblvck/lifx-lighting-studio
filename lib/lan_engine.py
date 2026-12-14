"""
Zero-dependency native LIFX LAN UDP 56700 MultiZone streaming engine.

Shared runtime for generative multi-layered effects on LIFX Neon / LightLines
fixtures. Parses config/devices.yaml via Python stdlib as the single source of
truth for fixture labels, roles, zone counts, and fallback IPs; discovers live
multizone fixtures across active IPv4 interfaces or explicit loopback test
targets; clears conflicting firmware MOVE effects; streams atomic
SetExtendedColorZones (pkt 510) frames with overlapping hardware cross-dissolves;
verifies hardware state asynchronously via GetExtendedColorZones (511/512);
and settles smoothly on shutdown.
"""

import argparse
import colorsys
from dataclasses import dataclass
import ipaddress
import math
import os
import select
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from typing import Dict, List, Optional, Tuple

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DEVICES_CONFIG_PATH = os.path.join(ROOT_DIR, "config", "devices.yaml")

DEFAULT_SOURCE_ID = 0x4C465853  # "LFXS"
DEFAULT_LIFX_PORT = 56700

DEFAULT_DEVICES: List[dict] = [
    {
        "label": "LightLines #1 (T)",
        "mac": "d0:73:d5:78:07:08",
        "serial": "d073d5780708",
        "ip": "10.0.0.117",
        "zones_count": 24,
        "role": "top",
    },
    {
        "label": "LightLines #2 (B)",
        "mac": "d0:73:d5:77:e6:1e",
        "serial": "d073d577e61e",
        "ip": "10.0.0.179",
        "zones_count": 24,
        "role": "bottom",
    },
]


# ---------------------------------------------------------------------------
# Single-Source-of-Truth Device Config Loader (Stdlib YAML Subset)
# ---------------------------------------------------------------------------


def _parse_yaml_scalar(raw: str) -> str:
    """Parse a YAML scalar preserving '#' inside quotes and stripping trailing comments."""
    s = raw.strip()
    if not s:
        return ""
    quote = s[0]
    if quote in ('"', "'"):
        out = []
        i = 1
        n = len(s)
        while i < n:
            ch = s[i]
            if quote == '"' and ch == "\\" and i + 1 < n:
                nxt = s[i + 1]
                escapes = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\"}
                out.append(escapes.get(nxt, nxt))
                i += 2
                continue
            if quote == "'" and ch == "'" and i + 1 < n and s[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            if ch == quote:
                return "".join(out)
            out.append(ch)
            i += 1
        return "".join(out)

    # Unquoted scalar: '#' starts an inline comment when at start or preceded by whitespace
    for idx, ch in enumerate(s):
        if ch == "#" and (idx == 0 or s[idx - 1].isspace()):
            return s[:idx].strip()
    return s.strip()


def _normalize_serial(raw_mac: str) -> Optional[str]:
    """Normalize MAC/serial (':', '-', uppercase, bare 12-hex) into 12 lowercase hex chars."""
    if not raw_mac:
        return None
    cleaned = raw_mac.strip().lower().replace(":", "").replace("-", "").replace(" ", "")
    if len(cleaned) != 12:
        return None
    if not all(c in "0123456789abcdef" for c in cleaned):
        return None
    return cleaned


def _format_mac(serial: str) -> str:
    return ":".join(serial[i : i + 2] for i in range(0, 12, 2))


def _validate_device_entry(item: dict) -> Optional[dict]:
    """Validate and normalize a single parsed light entry from devices.yaml."""
    raw_mac = item.get("mac") or item.get("serial") or ""
    serial = _normalize_serial(str(raw_mac))
    if serial is None:
        return None

    raw_ip = str(item.get("ip", "")).strip()
    if not raw_ip:
        return None
    try:
        ipaddress.ip_address(raw_ip)
    except ValueError:
        return None

    if "zones" in item or "zones_count" in item:
        raw_zones = str(item.get("zones") if "zones" in item else item.get("zones_count")).strip()
        if not raw_zones:
            return None
        try:
            zones = int(raw_zones)
        except ValueError:
            return None
        if zones <= 0:
            return None
    else:
        zones = 24

    raw_role = str(item.get("position") or item.get("role") or "peer").strip().lower()
    role = raw_role if raw_role else "peer"

    raw_label = str(item.get("label") or "").strip()
    label = raw_label if raw_label else serial

    return {
        "label": label,
        "mac": _format_mac(serial),
        "serial": serial,
        "ip": raw_ip,
        "zones_count": zones,
        "role": role,
    }


def load_device_config(config_path: Optional[str] = None) -> List[dict]:
    """Parse config/devices.yaml via Python stdlib with safe fallback defaults.

    Resolution order for config_path:
      1. Explicit `config_path` argument
      2. `LIFX_DEVICES_CONFIG` environment variable (if non-empty)
      3. `DEFAULT_DEVICES_CONFIG_PATH` (`config/devices.yaml`)

    Valid entries in a partially malformed file are preserved; falls back to
    `DEFAULT_DEVICES` only if the file is missing/unreadable or has zero valid lights.
    """
    path = config_path if config_path is not None else (os.environ.get("LIFX_DEVICES_CONFIG") or DEFAULT_DEVICES_CONFIG_PATH)
    if not path or not os.path.isfile(path):
        return [dict(d) for d in DEFAULT_DEVICES]

    try:
        with open(path, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return [dict(d) for d in DEFAULT_DEVICES]

    raw_items: List[dict] = []
    cur_item: Optional[dict] = None
    in_lights = False

    for raw_line in lines:
        line = raw_line.rstrip("\r\n")
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        indent = len(line) - len(line.lstrip(" \t"))
        if indent == 0:
            if cur_item is not None:
                raw_items.append(cur_item)
                cur_item = None
            if ":" in stripped:
                top_key = stripped.split(":", 1)[0].strip().lower()
                in_lights = top_key == "lights"
            else:
                in_lights = False
            continue

        if not in_lights:
            continue

        if stripped.startswith("- ") or stripped == "-":
            if cur_item is not None:
                raw_items.append(cur_item)
            cur_item = {}
            rest = stripped[1:].strip()
            if rest and not rest.startswith("#") and ":" in rest:
                k, v = rest.split(":", 1)
                cur_item[k.strip().lower()] = _parse_yaml_scalar(v)
        elif cur_item is not None and ":" in stripped:
            k, v = stripped.split(":", 1)
            cur_item[k.strip().lower()] = _parse_yaml_scalar(v)

    if cur_item is not None:
        raw_items.append(cur_item)

    valid_by_serial: Dict[str, dict] = {}
    order: List[str] = []
    for item in raw_items:
        validated = _validate_device_entry(item)
        if validated is not None:
            ser = validated["serial"]
            if ser not in valid_by_serial:
                order.append(ser)
            valid_by_serial[ser] = validated

    if not order:
        return [dict(d) for d in DEFAULT_DEVICES]
    return [valid_by_serial[ser] for ser in order]


def build_fixture_roles(devices: List[dict]) -> Dict[str, str]:
    return {d["serial"]: d["role"] for d in devices}


def build_fallback_hints(devices: List[dict]) -> List[Tuple[str, str, int, str]]:
    return [(d["serial"], d["ip"], d["zones_count"], d["label"]) for d in devices]


def get_virtual_fixtures(
    devices: Optional[List[dict]] = None,
    config_path: Optional[str] = None,
) -> List[dict]:
    """Build canonical virtual fixture descriptors from device config (bottom-first)."""
    devs = devices if devices is not None else load_device_config(config_path=config_path)
    out = [
        {
            "serial": d["serial"],
            "ip": d["ip"],
            "port": DEFAULT_LIFX_PORT,
            "local_ip": "127.0.0.1",
            "interface": "virtual",
            "label": d["label"],
            "zones_count": d["zones_count"],
            "role": d["role"],
        }
        for d in devs
    ]
    return sorted(out, key=lambda x: (0 if x["role"] == "bottom" else 1, x["serial"]))


DEVICE_CONFIG: List[dict] = []
FIXTURE_ROLES: Dict[str, str] = {}
FALLBACK_HINTS: List[Tuple[str, str, int, str]] = []


def reload_device_config(config_path: Optional[str] = None) -> List[dict]:
    """Reload module-level DEVICE_CONFIG, FIXTURE_ROLES, and FALLBACK_HINTS."""
    global DEVICE_CONFIG, FIXTURE_ROLES, FALLBACK_HINTS
    devices = load_device_config(config_path=config_path)
    DEVICE_CONFIG = devices
    FIXTURE_ROLES = build_fixture_roles(devices)
    FALLBACK_HINTS = build_fallback_hints(devices)
    return [dict(d) for d in devices]


reload_device_config()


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
    u = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
    if ease:
        u = u * u * u * (u * (u * 6.0 - 15.0) + 10.0)
    h0, s0, b0, k0 = c1
    h1, s1, b1, k1 = c2
    dh = (h1 - h0) % 360.0
    if dh > 180.0:
        dh -= 360.0
    hue = (h0 + dh * u) % 360.0
    sat = s0 + (s1 - s0) * u
    sat = 0.0 if sat < 0.0 else (1.0 if sat > 1.0 else sat)
    bri = b0 + (b1 - b0) * u
    bri = 0.0 if bri < 0.0 else (1.0 if bri > 1.0 else bri)
    kelvin = k0 + (k1 - k0) * u
    kelvin = 1500.0 if kelvin < 1500.0 else (9000.0 if kelvin > 9000.0 else kelvin)
    return (hue, sat, bri, kelvin)


def sample_palette(stops, t: float):
    """Sample a multi-stop HSBK palette with C2-smooth interpolation."""
    u = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
    n_last = len(stops) - 1
    scaled = u * n_last
    idx = int(scaled)
    if idx >= n_last:
        return stops[n_last]
    frac = scaled - idx
    u2 = frac * frac * frac * (frac * (frac * 6.0 - 15.0) + 10.0)
    h0, s0, b0, k0 = stops[idx]
    h1, s1, b1, k1 = stops[idx + 1]
    dh = (h1 - h0) % 360.0
    if dh > 180.0:
        dh -= 360.0
    hue = (h0 + dh * u2) % 360.0
    sat = s0 + (s1 - s0) * u2
    sat = 0.0 if sat < 0.0 else (1.0 if sat > 1.0 else sat)
    bri = b0 + (b1 - b0) * u2
    bri = 0.0 if bri < 0.0 else (1.0 if bri > 1.0 else bri)
    kelvin = k0 + (k1 - k0) * u2
    kelvin = 1500.0 if kelvin < 1500.0 else (9000.0 if kelvin > 9000.0 else kelvin)
    return (hue, sat, bri, kelvin)


_hsv_to_rgb = colorsys.hsv_to_rgb
_rgb_to_hsv = colorsys.rgb_to_hsv


def hsb_to_rgb(h_deg: float, s: float, b: float):
    """Convert HSB (hue 0..360, s 0..1, b 0..1) to linear-ish RGB tuple in [0, 1]."""
    sc = 0.0 if s < 0.0 else (1.0 if s > 1.0 else s)
    bc = 0.0 if b < 0.0 else (1.0 if b > 1.0 else b)
    if sc == 0.0:
        return (bc, bc, bc)
    hf = (h_deg % 360.0) / 60.0
    i = int(hf)
    f = hf - i
    p = bc * (1.0 - sc)
    q = bc * (1.0 - sc * f)
    t = bc * (1.0 - sc * (1.0 - f))
    i %= 6
    if i == 0:
        return (bc, t, p)
    if i == 1:
        return (q, bc, p)
    if i == 2:
        return (p, bc, t)
    if i == 3:
        return (p, q, bc)
    if i == 4:
        return (t, p, bc)
    return (bc, p, q)


def rgb_to_hsbk(r: float, g: float, b: float, kelvin: float = 3500.0):
    """Convert RGB in [0, 1] to (hue_deg, sat_0_1, bri_0_1, kelvin)."""
    rc = 0.0 if r < 0.0 else (1.0 if r > 1.0 else r)
    gc = 0.0 if g < 0.0 else (1.0 if g > 1.0 else g)
    bc = 0.0 if b < 0.0 else (1.0 if b > 1.0 else b)
    h, s, v = _rgb_to_hsv(rc, gc, bc)
    sc = 0.0 if s < 0.0 else (1.0 if s > 1.0 else s)
    vc = 0.0 if v < 0.0 else (1.0 if v > 1.0 else v)
    kc = 1500.0 if kelvin < 1500.0 else (9000.0 if kelvin > 9000.0 else kelvin)
    return (h * 360.0, sc, vc, kc)


def screen_blend_hsbk(base, layer, weight: float):
    """Optical screen-like additive blend in RGB space, preserving vividness on crossings."""
    w = 0.0 if weight < 0.0 else (1.0 if weight > 1.0 else weight)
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
    hi = int(((h % 360.0) * (65535.0 / 360.0)) + 0.5)
    if hi < 0:
        hi = 0
    elif hi > 65535:
        hi = 65535
    sc = 0.0 if s < 0.0 else (1.0 if s > 1.0 else s)
    si = int(sc * 65535.0 + 0.5)
    bc = 0.0 if b < 0.0 else (1.0 if b > 1.0 else b)
    bi = int(bc * 65535.0 + 0.5)
    ki = int(round(k))
    if ki < 1500:
        ki = 1500
    elif ki > 9000:
        ki = 9000
    return [hi, si, bi, ki]


class ZoneDamper:
    """Per-zone temporal exponential smoother in HSBK space."""

    def __init__(self, zone_count: int, tau: float = 0.18):
        self.zone_count = zone_count
        self.tau = max(0.02, tau)
        self.prev = None

    def smooth(self, raw_zones: list, dt: float) -> list:
        prev = self.prev
        if prev is None or len(prev) != len(raw_zones):
            self.prev = list(raw_zones)
            return list(raw_zones)
        if dt <= 0.0:
            return list(prev)
        alpha = 1.0 - math.exp(-(0.001 if dt < 0.001 else dt) / self.tau)
        out = []
        for (h0, s0, b0, k0), (h1, s1, b1, k1) in zip(prev, raw_zones):
            dh = (h1 - h0) % 360.0
            if dh > 180.0:
                dh -= 360.0
            h = (h0 + dh * alpha) % 360.0
            s = s0 + (s1 - s0) * alpha
            s = 0.0 if s < 0.0 else (1.0 if s > 1.0 else s)
            b = b0 + (b1 - b0) * alpha
            b = 0.0 if b < 0.0 else (1.0 if b > 1.0 else b)
            k = k0 + (k1 - k0) * alpha
            k = 1500.0 if k < 1500.0 else (9000.0 if k > 9000.0 else k)
            out.append((h, s, b, k))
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
        self.prev_hsbk = None

    def smooth(self, raw_zones: list, dt: float) -> list:
        prev_rgbk = self.prev_rgbk
        prev_hsbk = self.prev_hsbk
        hsv_to_rgb = _hsv_to_rgb
        rgb_to_hsv = _rgb_to_hsv
        if prev_rgbk is None or prev_hsbk is None or len(prev_rgbk) != len(raw_zones):
            init_rgbk = []
            for h, s, b, k in raw_zones:
                sc = 0.0 if s < 0.0 else (1.0 if s > 1.0 else s)
                bc = 0.0 if b < 0.0 else (1.0 if b > 1.0 else b)
                r, g, bl = hsv_to_rgb((h % 360.0) / 360.0, sc, bc)
                init_rgbk.append((r, g, bl, k))
            self.prev_rgbk = init_rgbk
            self.prev_hsbk = list(raw_zones)
            return list(raw_zones)
        if dt <= 0.0:
            return list(prev_hsbk)
        alpha = 1.0 - math.exp(-(0.001 if dt < 0.001 else dt) / self.tau)
        nxt = []
        out = []
        nxt_append = nxt.append
        out_append = out.append
        for (r0, g0, b0, k0), (h1, s1, b1, k1) in zip(prev_rgbk, raw_zones):
            sc1 = 0.0 if s1 < 0.0 else (1.0 if s1 > 1.0 else s1)
            bc1 = 0.0 if b1 < 0.0 else (1.0 if b1 > 1.0 else b1)
            if sc1 == 0.0:
                r1 = g1 = bl1 = bc1
            else:
                hf = ((h1 % 360.0) / 60.0)
                ii = int(hf)
                ff = hf - ii
                pp = bc1 * (1.0 - sc1)
                qq = bc1 * (1.0 - sc1 * ff)
                tt = bc1 * (1.0 - sc1 * (1.0 - ff))
                ii %= 6
                if ii == 0:
                    r1, g1, bl1 = bc1, tt, pp
                elif ii == 1:
                    r1, g1, bl1 = qq, bc1, pp
                elif ii == 2:
                    r1, g1, bl1 = pp, bc1, tt
                elif ii == 3:
                    r1, g1, bl1 = pp, qq, bc1
                elif ii == 4:
                    r1, g1, bl1 = tt, pp, bc1
                else:
                    r1, g1, bl1 = bc1, pp, qq
            r = r0 + (r1 - r0) * alpha
            g = g0 + (g1 - g0) * alpha
            b = b0 + (bl1 - b0) * alpha
            k = k0 + (k1 - k0) * alpha
            nxt_append((r, g, b, k))
            rc = 0.0 if r < 0.0 else (1.0 if r > 1.0 else r)
            gc = 0.0 if g < 0.0 else (1.0 if g > 1.0 else g)
            bc = 0.0 if b < 0.0 else (1.0 if b > 1.0 else b)
            mx = rc if rc >= gc else gc
            if bc > mx:
                mx = bc
            mn = rc if rc <= gc else gc
            if bc < mn:
                mn = bc
            if mn == mx:
                hh = 0.0
                ss = 0.0
            else:
                df = mx - mn
                ss = df / mx
                if rc == mx:
                    hh = (gc - bc) / df
                elif gc == mx:
                    hh = 2.0 + (bc - rc) / df
                else:
                    hh = 4.0 + (rc - gc) / df
                hh = (hh * 60.0) % 360.0
            kc = 1500.0 if k < 1500.0 else (9000.0 if k > 9000.0 else k)
            out_append((hh, ss, mx, kc))
        self.prev_rgbk = nxt
        self.prev_hsbk = out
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


def send_fixture_prep_packets(
    sock: socket.socket,
    fixtures: list,
    seq: int = 10,
    transport: Optional[TransportConfig] = None,
    duration_ms: int = 450,
    rounds: int = 2,
    cancel_event: Optional[threading.Event] = None,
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
                safe_sendto(sock, encode_set_light_power(f["serial"], seq, on=True, duration_ms=duration_ms), addr, cfg)
                seq = (seq + 1) & 0xFF
                safe_sendto(sock, encode_clear_multizone_effect(f["serial"], seq), addr, cfg)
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
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.setblocking(False)
                bind_host = "127.0.0.1" if cfg.loopback_only else "0.0.0.0"
                s.bind((bind_host, 0))
                socks.append(("lo0" if cfg.loopback_only else "unicast", bind_host, None, s))
            except OSError:
                pass
        else:
            for name, ip, bcast in active_ipv4_interfaces():
                try:
                    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    s.setblocking(False)
                    s.bind((ip, 0))
                    socks.append((name, ip, bcast, s))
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
                            safe_sendto(s, probe, dest, cfg)
                        except LoopbackPolicyError:
                            raise
                        except OSError:
                            pass
                if cfg.use_fallback_hints:
                    for serial, hint_ip, _, _ in fallback_hints:
                        if cfg.loopback_only and not is_loopback_host(hint_ip):
                            continue
                        try:
                            safe_sendto(s, encode_lifx_header(36, serial, 10, 511, res_req=True), (hint_ip, cfg.port), cfg)
                            safe_sendto(s, encode_lifx_header(36, serial, 11, 23, res_req=True), (hint_ip, cfg.port), cfg)
                        except LoopbackPolicyError:
                            raise
                        except OSError:
                            pass
                if cfg.unicast_targets:
                    for thost, tport in cfg.unicast_targets:
                        try:
                            safe_sendto(s, probe, (thost, tport), cfg)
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
        queried = set()
        # Ensure the receive loop always gets a real listen window even under heavy CPU scheduling jitter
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

                    if serial not in queried or (dev["zones_count"] <= 1 and pkt_type == 3):
                        queried.add(serial)
                        dest = (sender_ip, sender_port)
                        try:
                            safe_sendto(s, encode_lifx_header(36, serial, 2, 23, res_req=True), dest, cfg)
                            safe_sendto(s, encode_lifx_header(36, serial, 3, 116, res_req=True), dest, cfg)
                            safe_sendto(s, encode_lifx_header(36, serial, 4, 511, res_req=True), dest, cfg)
                            safe_sendto(
                                s,
                                encode_lifx_header(38, serial, 5, 502, res_req=True) + struct.pack("<BB", 0, 255),
                                dest,
                                cfg,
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


def verify_live_readback(
    sock: Optional[socket.socket],
    fixtures: list,
    transport: Optional[TransportConfig] = None,
    timeout: float = 0.5,
    stop_event: Optional[threading.Event] = None,
) -> list:
    """Query GetExtendedColorZones (511) and parse StateExtendedColorZones (512).

    When `sock` is None, creates and closes a dedicated UDP socket so readback
    never contends with a live streaming transmit socket.
    """
    if not fixtures:
        return []
    cfg = resolve_transport(transport)
    owns_sock = sock is None
    if owns_sock:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.setblocking(False)
        if cfg.loopback_only:
            s.bind(("127.0.0.1", 0))
    else:
        s = sock

    verified = []
    try:
        for idx, f in enumerate(fixtures):
            addr = (f["ip"], int(f.get("port", cfg.port)))
            try:
                safe_sendto(s, encode_lifx_header(36, f["serial"], 200 + idx, 511, res_req=True), addr, cfg)
            except LoopbackPolicyError:
                raise
            except OSError:
                pass

        deadline = time.monotonic() + max(0.05, float(timeout))
        seen = set()
        while time.monotonic() < deadline and len(seen) < len(fixtures):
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
                    data, (sender_ip, _) = s.recvfrom(2048)
                except OSError:
                    break
                if len(data) >= 49:
                    _, _, _, target_bytes, _, _, _, _, pkt_type, _ = struct.unpack("<HHI8s6sBBQHH", data[:36])
                    serial = target_bytes[:6].hex()
                    if pkt_type == 512 and serial not in seen:
                        seen.add(serial)
                        z_count = struct.unpack("<H", data[36:38])[0]
                        h0, s0, b0, k0 = struct.unpack("<HHHH", data[41:49])
                        h_deg = round((h0 / 65535.0) * 360.0, 1)
                        verified.append((serial, sender_ip, z_count, (h_deg, round(s0 / 65535.0, 3), round(b0 / 65535.0, 3), k0)))
    finally:
        if owns_sock:
            try:
                s.close()
            except OSError:
                pass
    return verified


# ---------------------------------------------------------------------------
# Generic Effect Harness (Dry-Run + Non-Blocking Live Streaming)
# ---------------------------------------------------------------------------


def run_dry_check(name: str, description: str, renderer_factory, brightness: float = 1.0, speed: float = 1.0, fps: float = 20.0, duration_s: float = 30.0):
    """Simulate 30s on virtual Bottom + Top 24-zone strips and report continuity metrics."""
    dt = 1.0 / max(5.0, min(60.0, fps))
    bottom = renderer_factory(zone_count=24, role="bottom", fixture_index=0, brightness=brightness, speed=speed)
    top = renderer_factory(zone_count=24, role="top", fixture_index=1, brightness=brightness, speed=speed)

    print(f"[DRY-RUN] {name} — {description}", flush=True)
    max_bri_jump = 0.0
    max_rgb_sq = 0.0
    min_bri, max_bri = 1.0, 0.0
    min_k, max_k = 9000, 1500
    prev_frames = {"bottom": None, "top": None}
    prev_rgbs = {"bottom": None, "top": None}

    steps = int(duration_s / dt)
    for step in range(steps):
        t = step * dt
        b_hsbk = bottom.render_hsbk(t, dt)
        t_hsbk = top.render_hsbk(t, dt)

        for role, frame in (("bottom", b_hsbk), ("top", t_hsbk)):
            if len(frame) != 24:
                sys.exit(f"[FAIL] {name} ({role}) returned {len(frame)} zones instead of 24")
            cur_rgb = []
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
                cur_rgb.append(hsb_to_rgb(h, s, b))
            prev = prev_frames[role]
            prev_rgb = prev_rgbs[role]
            if prev is not None and prev_rgb is not None:
                for z in range(24):
                    db = abs(frame[z][2] - prev[z][2])
                    if db > max_bri_jump:
                        max_bri_jump = db
                    r0, g0, b0 = prev_rgb[z]
                    r1, g1, b1 = cur_rgb[z]
                    dr_sq = (r1 - r0) ** 2 + (g1 - g0) ** 2 + (b1 - b0) ** 2
                    if dr_sq > max_rgb_sq:
                        max_rgb_sq = dr_sq
            prev_frames[role] = frame
            prev_rgbs[role] = cur_rgb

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

    max_rgb_jump = math.sqrt(max_rgb_sq)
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
    transport: Optional[TransportConfig] = None,
    entry_fade_sec: float = 2.2,
    settle_ms: int = 1500,
    stop_event: Optional[threading.Event] = None,
):
    cfg = resolve_transport(transport)
    effective_fps = max(5.0, min(40.0, fps))
    frame_interval = 1.0 / effective_fps
    steady_fade_ms = max(180, int(round(frame_interval * 1000.0 * fade_factor)))

    local_stop = stop_event if stop_event is not None else threading.Event()
    prev_sigterm = None
    prev_sigint = None
    installed_signals = False
    if threading.current_thread() is threading.main_thread() and stop_event is None:
        def _handle_signal(_signum, _frame):
            local_stop.set()

        prev_sigterm = signal.signal(signal.SIGTERM, _handle_signal)
        prev_sigint = signal.signal(signal.SIGINT, _handle_signal)
        installed_signals = True

    try:
        while not local_stop.is_set():
            try:
                fixtures = discover_multizone_fixtures(target_filter=target, transport=cfg, stop_event=local_stop)
            except LoopbackPolicyError:
                raise
            except OSError:
                fixtures = []
            if local_stop.is_set():
                break
            if not fixtures:
                print(
                    f"[WAIT] {name}: no LAN MultiZone fixtures reachable yet; retrying in {cfg.retry_interval:g}s...",
                    flush=True,
                )
                local_stop.wait(cfg.retry_interval)
                continue

            tx_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            tx_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            tx_sock.setblocking(False)
            local_ips = {f["local_ip"] for f in fixtures if f.get("local_ip") and f.get("interface") != "virtual"}
            if cfg.loopback_only:
                try:
                    tx_sock.bind(("127.0.0.1", 0))
                except OSError:
                    pass
            elif len(local_ips) == 1:
                try:
                    tx_sock.bind((next(iter(local_ips)), 0))
                except OSError:
                    pass

            try:
                seq = send_fixture_prep_packets(
                    tx_sock, fixtures, seq=10, transport=cfg, duration_ms=500, rounds=2, cancel_event=local_stop
                )
            except Exception:
                try:
                    tx_sock.close()
                except OSError:
                    pass
                raise

            state_lock = threading.RLock()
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
            live_fixtures = list(fixtures)
            packets_sent_ref = [0]

            summary = ", ".join(
                f"{f['label']} ({f['role']}) [id:{f['serial']} @ {f['ip']}:{f.get('port', cfg.port)} via {f['interface']}, {f['zones_count']}z]"
                for f in live_fixtures
            )
            print(
                f"[LIVE] {name} @ {effective_fps:.0f}Hz (fade={steady_fade_ms}ms, bri={brightness:.2f}, speed={speed:.2f}) -> {summary}",
                flush=True,
            )

            start_time = time.monotonic()
            last_tick = start_time
            consecutive_errors = 0
            last_colors: Dict[str, list] = {}
            session_stop = threading.Event()

            def _maintenance_worker():
                readback_delay = min(1.1, max(0.25, cfg.refresh_interval * 0.75))
                did_readback = False
                next_refresh = time.monotonic() + cfg.refresh_interval
                readback_at = time.monotonic() + readback_delay

                while not session_stop.is_set() and not local_stop.is_set():
                    now_m = time.monotonic()
                    if not did_readback and now_m >= readback_at:
                        did_readback = True
                        with state_lock:
                            fx_copy = [dict(f) for f in live_fixtures]
                        try:
                            for serial, ip, zc, z0 in verify_live_readback(
                                None, fx_copy, transport=cfg, timeout=0.5, stop_event=session_stop
                            ):
                                print(
                                    f"[VERIFIED] id:{serial} ({ip}) {zc}z active -> z0(h={z0[0]}°, s={z0[1]}, b={z0[2]}, {z0[3]}K)",
                                    flush=True,
                                )
                        except LoopbackPolicyError:
                            raise
                        except OSError:
                            pass

                    now_m = time.monotonic()
                    if now_m >= next_refresh:
                        try:
                            refreshed = discover_multizone_fixtures(
                                target_filter=target,
                                transport=cfg,
                                stop_event=session_stop,
                            )
                        except LoopbackPolicyError:
                            raise
                        except OSError:
                            refreshed = []
                        if session_stop.is_set() or local_stop.is_set():
                            break
                        if refreshed:
                            prep_needed = []
                            with state_lock:
                                known = {f["serial"]: f for f in live_fixtures}
                                for rf in refreshed:
                                    ser = rf["serial"]
                                    prev = known.get(ser)
                                    if prev is None:
                                        renderers[ser] = renderer_factory(
                                            zone_count=rf["zones_count"],
                                            role=rf["role"],
                                            fixture_index=len(known),
                                            brightness=brightness,
                                            speed=speed,
                                        )
                                        prep_needed.append(rf)
                                        print(
                                            f"[AUTO-JOIN] Added {rf['label']} [id:{ser} @ {rf['ip']}:{rf.get('port', cfg.port)}]",
                                            flush=True,
                                        )
                                    else:
                                        if prev["ip"] != rf["ip"] or prev.get("port", cfg.port) != rf.get("port", cfg.port):
                                            prep_needed.append(rf)
                                        if prev["zones_count"] != rf["zones_count"] or prev["role"] != rf["role"]:
                                            renderers[ser] = renderer_factory(
                                                zone_count=rf["zones_count"],
                                                role=rf["role"],
                                                fixture_index=len(known),
                                                brightness=brightness,
                                                speed=speed,
                                            )
                                    known[ser] = rf
                                live_fixtures[:] = sorted(
                                    known.values(), key=lambda x: (0 if x["role"] == "bottom" else 1, x["serial"])
                                )
                                fx_count = len(live_fixtures)
                                pkts_count = packets_sent_ref[0]

                            if prep_needed:
                                prep_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                                try:
                                    prep_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                                    if cfg.loopback_only:
                                        prep_sock.bind(("127.0.0.1", 0))
                                    send_fixture_prep_packets(
                                        prep_sock,
                                        prep_needed,
                                        seq=30,
                                        transport=cfg,
                                        duration_ms=450,
                                        rounds=2,
                                        cancel_event=session_stop,
                                    )
                                except LoopbackPolicyError:
                                    raise
                                except OSError:
                                    pass
                                finally:
                                    try:
                                        prep_sock.close()
                                    except OSError:
                                        pass

                            hz = pkts_count / max(0.001, (time.monotonic() - start_time) * max(1, fx_count))
                            print(
                                f"[HEARTBEAT] {name}: {fx_count} fixtures live ({pkts_count} pkts, ~{hz:.1f} Hz/fixture)",
                                flush=True,
                            )
                        next_refresh = time.monotonic() + cfg.refresh_interval

                    next_due = next_refresh if did_readback else min(next_refresh, readback_at)
                    wait_s = max(0.02, min(0.15, next_due - time.monotonic()))
                    session_stop.wait(wait_s)

            maint_thread = threading.Thread(target=_maintenance_worker, name=f"lifx-maint-{name}", daemon=True)
            maint_thread.start()

            try:
                while not local_stop.is_set():
                    now = time.monotonic()
                    dt = clamp(now - last_tick, 0.005, 0.25)
                    last_tick = now
                    elapsed = now - start_time

                    if elapsed < entry_fade_sec:
                        blend = smootherstep(elapsed / max(0.05, entry_fade_sec))
                        fade_ms = int(round(1350.0 * (1.0 - blend) + steady_fade_ms * blend))
                    else:
                        fade_ms = steady_fade_ms

                    with state_lock:
                        fx_iter = list(live_fixtures)
                        for f in fx_iter:
                            serial = f["serial"]
                            rend = renderers.get(serial)
                            if rend is None:
                                continue
                            hsbk_zones = rend.render_hsbk(elapsed, dt)
                            lan_colors = [to_lan_hsbk(c) for c in hsbk_zones]
                            last_colors[serial] = lan_colors
                            pkts = encode_extended_color_zones_packets(serial, seq, lan_colors, duration_ms=fade_ms)
                            seq = (seq + len(pkts)) & 0xFF
                            addr = (f["ip"], int(f.get("port", cfg.port)))
                            for pkt in pkts:
                                try:
                                    safe_sendto(tx_sock, pkt, addr, cfg)
                                    packets_sent_ref[0] += 1
                                    consecutive_errors = 0
                                except LoopbackPolicyError:
                                    raise
                                except OSError:
                                    consecutive_errors += 1

                    if consecutive_errors >= cfg.reconnect_error_threshold:
                        print("[RECONNECT] Network route interrupted; re-discovering LAN fixtures...", flush=True)
                        break

                    sleep_for = frame_interval - (time.monotonic() - now)
                    if sleep_for > 0:
                        local_stop.wait(sleep_for)
            finally:
                session_stop.set()
                maint_thread.join(timeout=2.0)
                try:
                    with state_lock:
                        fx_final = list(live_fixtures)
                    for f in fx_final:
                        colors = last_colors.get(f["serial"])
                        if colors:
                            addr = (f["ip"], int(f.get("port", cfg.port)))
                            try:
                                for pkt in encode_extended_color_zones_packets(f["serial"], seq, colors, duration_ms=settle_ms):
                                    safe_sendto(tx_sock, pkt, addr, cfg)
                                seq = (seq + 1) & 0xFF
                            except LoopbackPolicyError:
                                raise
                            except OSError:
                                pass
                finally:
                    try:
                        tx_sock.close()
                    except OSError:
                        pass
    finally:
        if installed_signals:
            signal.signal(signal.SIGTERM, prev_sigterm)
            signal.signal(signal.SIGINT, prev_sigint)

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
