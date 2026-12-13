#!/usr/bin/env python3
"""
Solstice — Warm Multi-Layered Thermal Drift for LIFX MultiZone Fixtures.

A 5-layer continuous optical compositor designed for stacked LIFX Neon /
LightLines tubes (24 zones each). Uses incommensurate irrational periods,
C2-smooth envelopes, blackbody-inspired saturation/kelvin coupling, and
overlapping hardware firmware cross-dissolves so motion stays liquid-smooth
and never repeats identically.

Layers:
  1. Thermal Bed       — Counter-flowing macro warm waves + slow room mood tide
  2. Convection Ribbons — Two opposite-drifting warm silk ribbons that bloom where they cross
  3. Ember Blooms      — Soft Gaussian thermal swells (sin^2.4 zero-slope envelopes)
  4. Vertical Buoyancy — Sympathetic Top/Bottom coupling (warmth rises bottom -> top with ~4.5s lag)
  5. Filament Shimmer  — Ultra-subtle continuous analog micro-drift + per-zone EMA smoothing

Transport:
  Zero-dependency native LIFX LAN UDP 56700 SetExtendedColorZones (pkt 510),
  auto-discovering live multizone fixtures across all active IPv4 interfaces
  with automatic reconnect on Wi-Fi/DHCP changes.

Usage:
    python3 effects/solstice.py [variant] [--brightness 1.0] [--speed 1.0] [--fps 20]

Variants:
    hearth        (default) glowing garnet ember -> terracotta -> copper -> honey -> candlelight
    golden_hour   sunlit burnt sienna -> apricot -> liquid honey -> warm linen ivory
    ember_lounge  deep late-night mahogany -> smoked ruby -> spiced amber -> muted gold
    desert_dusk   warm rose-terracotta -> coral clay -> burnt ochre -> desert amber
"""

import argparse
import math
import random
import signal
import socket
import struct
import subprocess
import sys
import time

SOURCE_ID = 0x534F4C53  # "SOLS"

# Canonical fixture roles (top catches rising warmth from bottom hearth floor)
FIXTURE_ROLES = {
    "d073d5780708": "top",     # LightLines #1 (T) / Neon Indoor2
    "d073d577e61e": "bottom",  # LightLines #2 (B)
}

# Fallback LAN hints if a fixture misses initial UDP broadcast discovery
FALLBACK_HINTS = [
    ("d073d5780708", "10.0.0.117", 24, "LightLines #1 (T)"),
    ("d073d577e61e", "10.0.0.179", 24, "LightLines #2 (B)"),
]

# Warm palettes: each stop is (hue_deg, sat_0_1, bri_0_1, kelvin).
# All hues stay strictly within the warm arc [340° -> 0° -> 48°] so shortest-arc
# interpolation NEVER crosses green or cool cyan.
PALETTES = {
    "hearth": {
        "description": "Glowing ember garnet -> terracotta -> molten copper -> honey amber -> candlelight",
        "bed": [
            (350.0, 0.92, 0.16, 1750),  # Deep Hearth Garnet
            (4.0,   0.90, 0.22, 1850),  # Smoldering Ember Red
            (15.0,  0.86, 0.29, 1950),  # Roasted Terracotta
            (25.0,  0.80, 0.36, 2100),  # Molten Copper
            (34.0,  0.72, 0.43, 2250),  # Rich Honey Amber
        ],
        "ribbon_a": [
            (12.0,  0.88, 0.30, 1900),  # Spiced Cinnabar
            (24.0,  0.82, 0.40, 2080),  # Burnished Copper
            (36.0,  0.66, 0.49, 2320),  # Liquid Honey
        ],
        "ribbon_b": [
            (354.0, 0.90, 0.24, 1800),  # Warm Rosewood Ember
            (18.0,  0.80, 0.36, 2050),  # Burnt Apricot
            (31.0,  0.68, 0.46, 2280),  # Soft Amber Silk
        ],
        "bloom": [
            (28.0,  0.64, 0.50, 2250),  # Glowing Amber Core
            (38.0,  0.48, 0.56, 2450),  # Warm Candlelight Incandescence
        ],
        "tempo": 1.0,
        "bri_floor": 0.12,
        "bri_ceil": 0.60,
    },
    "golden_hour": {
        "description": "Sunlit burnt sienna -> apricot peach -> liquid honey -> warm linen ivory",
        "bed": [
            (8.0,   0.86, 0.22, 1950),  # Warm Sienna Shadow
            (19.0,  0.82, 0.30, 2100),  # Sun-Baked Clay
            (29.0,  0.74, 0.39, 2280),  # Golden Apricot
            (38.0,  0.62, 0.48, 2480),  # Honey Sunlight
            (44.0,  0.46, 0.56, 2700),  # Warm Alabaster Gold
        ],
        "ribbon_a": [
            (22.0,  0.78, 0.36, 2150),  # Peach Terracotta
            (34.0,  0.64, 0.48, 2400),  # Liquid Gold
            (43.0,  0.44, 0.58, 2680),  # Sunlit Champagne
        ],
        "ribbon_b": [
            (14.0,  0.84, 0.32, 2050),  # Sunset Tangerine
            (28.0,  0.72, 0.44, 2300),  # Warm Marigold
            (40.0,  0.54, 0.54, 2550),  # Soft Linen Glow
        ],
        "bloom": [
            (36.0,  0.52, 0.58, 2550),  # Golden Sunbeam
            (44.0,  0.34, 0.64, 2800),  # Warm Ivory Flare
        ],
        "tempo": 0.92,
        "bri_floor": 0.18,
        "bri_ceil": 0.68,
    },
    "ember_lounge": {
        "description": "Deep late-night mahogany -> smoked ruby -> spiced amber -> muted candle gold",
        "bed": [
            (344.0, 0.94, 0.10, 1650),  # Deep Mahogany Coal
            (356.0, 0.92, 0.15, 1720),  # Smoked Ruby Ember
            (8.0,   0.88, 0.21, 1820),  # Roasted Vermilion
            (19.0,  0.84, 0.27, 1950),  # Spiced Amber
            (28.0,  0.76, 0.33, 2100),  # Muted Candle Gold
        ],
        "ribbon_a": [
            (352.0, 0.92, 0.18, 1700),  # Dark Cherry Ember
            (12.0,  0.86, 0.26, 1880),  # Warm Rust Glow
            (25.0,  0.74, 0.35, 2080),  # Aged Bourbon Amber
        ],
        "ribbon_b": [
            (348.0, 0.92, 0.16, 1680),  # Velvet Garnet
            (6.0,   0.88, 0.24, 1850),  # Hearth Flame
            (22.0,  0.78, 0.32, 2020),  # Smoked Copper
        ],
        "bloom": [
            (20.0,  0.72, 0.36, 2020),  # Deep Ember Core
            (30.0,  0.56, 0.42, 2220),  # Soft Taper Candle
        ],
        "tempo": 0.78,
        "bri_floor": 0.08,
        "bri_ceil": 0.45,
    },
    "desert_dusk": {
        "description": "Warm rose-terracotta -> coral clay -> burnt ochre -> desert amber",
        "bed": [
            (346.0, 0.88, 0.15, 1800),  # Canyon Dusk Rose
            (358.0, 0.84, 0.22, 1900),  # Warm Adobe Clay
            (11.0,  0.80, 0.30, 2020),  # Coral Sandstone
            (22.0,  0.74, 0.37, 2180),  # Burnt Ochre
            (33.0,  0.64, 0.45, 2350),  # Desert Amber
        ],
        "ribbon_a": [
            (4.0,   0.82, 0.28, 1950),  # Terracotta Silk
            (18.0,  0.74, 0.38, 2150),  # Warm Canyon Peach
            (31.0,  0.60, 0.48, 2380),  # Sunset Honey
        ],
        "ribbon_b": [
            (350.0, 0.86, 0.23, 1850),  # Dusty Rose Clay
            (14.0,  0.78, 0.35, 2100),  # Spiced Coral
            (27.0,  0.66, 0.45, 2300),  # Warm Dune Gold
        ],
        "bloom": [
            (24.0,  0.62, 0.49, 2280),  # Sun-Warmed Sandstone
            (35.0,  0.46, 0.55, 2480),  # Warm Twilight Gold
        ],
        "tempo": 0.95,
        "bri_floor": 0.12,
        "bri_ceil": 0.58,
    },
}


# ---------------------------------------------------------------------------
# Smooth Math & Color-Space Primitives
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
    """Smooth shortest-arc HSBK interpolation."""
    u = smootherstep(t) if ease else clamp(t)
    h0, s0, b0, k0 = c1
    h1, s1, b1, k1 = c2
    dh = shortest_hue_delta(h0, h1)
    hue = (h0 + dh * u) % 360.0
    sat = clamp(s0 + (s1 - s0) * u)
    bri = clamp(b0 + (b1 - b0) * u)
    kelvin = max(1500.0, min(9000.0, k0 + (k1 - k0) * u))
    return (hue, sat, bri, kelvin)


def sample_palette(stops, t: float):
    """Sample a multi-stop warm palette with C2-smooth interpolation between stops."""
    u = clamp(t)
    scaled = u * (len(stops) - 1)
    idx = int(math.floor(scaled))
    frac = scaled - idx
    c1 = stops[min(idx, len(stops) - 1)]
    c2 = stops[min(idx + 1, len(stops) - 1)]
    return interp_hsbk(c1, c2, frac, ease=True)


def to_lan_hsbk(hsbk) -> list:
    """Convert (hue_deg, sat_0_1, bri_0_1, kelvin) to LIFX LAN 16-bit HSBK ints."""
    h, s, b, k = hsbk
    return [
        max(0, min(65535, int(round(((h % 360.0) / 360.0) * 65535.0)))),
        max(0, min(65535, int(round(clamp(s) * 65535.0)))),
        max(0, min(65535, int(round(clamp(b) * 65535.0)))),
        max(1500, min(9000, int(round(k)))),
    ]


# ---------------------------------------------------------------------------
# 5-Layer Warm Optical Compositor
# ---------------------------------------------------------------------------


class SolsticeCompositor:
    """Stateful per-fixture multi-layer warm compositor with continuous smoothing."""

    def __init__(
        self,
        zone_count: int,
        palette: dict,
        role: str = "bottom",
        fixture_index: int = 0,
        brightness_scale: float = 1.0,
        speed_scale: float = 1.0,
    ):
        self.zone_count = max(1, zone_count)
        self.palette = palette
        self.role = role
        self.fixture_index = fixture_index
        self.brightness_scale = max(0.15, min(2.0, brightness_scale))
        self.speed_scale = max(0.2, min(3.0, speed_scale)) * palette["tempo"]

        # Sympathetic vertical buoyancy:
        # Bottom ("hearth floor") leads slightly with richer ember warmth.
        # Top ("loft") trails by ~4.6s (warm air rising) and leans subtly brighter/gold.
        if role == "top":
            self.thermal_lag = 4.6
            self.phase_offset = 0.381966  # golden-ratio conjugate
            self.hue_bias = 3.2           # subtly more golden-honey aloft
            self.bri_bias = 1.06
            self.sat_bias = 0.96
            self.salt = 211
        elif role == "bottom":
            self.thermal_lag = 0.0
            self.phase_offset = 0.0
            self.hue_bias = -2.5          # subtly deeper ember/terracotta floor
            self.bri_bias = 0.97
            self.sat_bias = 1.03
            self.salt = 107
        else:
            self.thermal_lag = 2.3 * fixture_index
            self.phase_offset = (fixture_index * 0.618034) % 1.0
            self.hue_bias = 0.0
            self.bri_bias = 1.0
            self.sat_bias = 1.0
            self.salt = 307 + fixture_index * 53

        # Layer 5: continuous Ornstein-Uhlenbeck micro-shimmer state per zone
        rng = random.Random(4242 + self.salt)
        self.shimmer_bri = [rng.uniform(-0.008, 0.008) for _ in range(self.zone_count)]
        self.shimmer_hue = [rng.uniform(-0.6, 0.6) for _ in range(self.zone_count)]
        self.rng = rng

        # Per-zone temporal EMA smoothing state (initialized on first frame)
        self.prev_zones = None

    def _bloom_contribution(self, t_local: float, slot_period: float, duty: float, salt_offset: int):
        """Compute one smooth Gaussian ember bloom (center, sigma, envelope, tone)."""
        coord = (t_local / slot_period) + self.phase_offset * (1.0 + 0.37 * salt_offset)
        slot = int(math.floor(coord))
        phase = coord - slot
        if phase >= duty:
            return None

        age = phase / duty
        # sin(pi*age)^2.4 gives silky zero-slope rise and melt-away
        env = math.pow(math.sin(math.pi * age), 2.4)
        if env < 0.003:
            return None

        start_u = 0.12 + 0.76 * det_hash(self.salt, slot, 31 + salt_offset)
        drift_dir = 1.0 if det_hash(self.salt + 7, slot, 59 + salt_offset) >= 0.5 else -1.0
        drift_span = 0.14 + 0.16 * det_hash(self.salt + 13, slot, 83 + salt_offset)
        center_u = clamp(start_u + drift_dir * (age - 0.5) * drift_span, 0.06, 0.94)
        center_z = center_u * float(self.zone_count - 1)

        # Bloom softly breathes wider as it warms
        sigma = 2.0 + 2.2 * math.sin(math.pi * age)
        tone = clamp(0.25 + 0.75 * math.sin(math.pi * age))
        return (center_z, sigma, env, tone)

    def render_frame(self, elapsed_seconds: float, dt: float = 0.05) -> list:
        """Synthesize one 24-zone frame as LIFX LAN 16-bit HSBK tuples."""
        p = self.palette
        t_shared = elapsed_seconds * self.speed_scale
        # Local thermal timeline lags slightly on Top strip so warmth feels like it rises
        t = max(0.0, t_shared - self.thermal_lag * self.speed_scale)

        # Room-wide macro breath: 3 incommensurate periods (never repeats identically)
        # Periods: 17.3s, 10.7s, 29.1s
        macro_breath = (
            0.50
            + 0.24 * math.sin(2.0 * math.pi * t / 17.3 + self.phase_offset * 6.283)
            + 0.15 * math.sin(2.0 * math.pi * t / 10.7 + 1.42)
            + 0.11 * math.sin(2.0 * math.pi * t_shared / 29.1)
        )
        breath_gain = 0.84 + 0.24 * smootherstep(clamp(macro_breath))

        # Room-wide thermal mood tide (~119s slow shift between deep ember & warm honey)
        mood_tide = 0.5 + 0.5 * math.sin(2.0 * math.pi * t_shared / 119.0 - 0.5)

        # Precompute Layer 3 Gaussian ember blooms (2 staggered irrational cadences)
        bloom_1 = self._bloom_contribution(t, slot_period=15.7, duty=0.72, salt_offset=1)
        bloom_2 = self._bloom_contribution(t + 6.9, slot_period=23.3, duty=0.66, salt_offset=2)
        active_blooms = [b for b in (bloom_1, bloom_2) if b is not None]

        # Update Layer 5 Ornstein-Uhlenbeck continuous shimmer (smooth analog micro-warmth)
        decay = math.exp(-dt / 3.8)
        noise_scale = math.sqrt(max(0.0, 1.0 - decay * decay))
        for i in range(self.zone_count):
            self.shimmer_bri[i] = clamp(
                self.shimmer_bri[i] * decay + self.rng.gauss(0.0, 0.012) * noise_scale,
                -0.022,
                0.022,
            )
            self.shimmer_hue[i] = clamp(
                self.shimmer_hue[i] * decay + self.rng.gauss(0.0, 0.85) * noise_scale,
                -1.6,
                1.6,
            )

        # Temporal smoothing coefficient for per-zone output damper (tau ~ 0.22s)
        ema_alpha = 1.0 - math.exp(-dt / 0.22)

        raw_zones = []
        n_minus_1 = float(max(1, self.zone_count - 1))

        for z in range(self.zone_count):
            u = float(z) / n_minus_1  # normalized position [0, 1]

            # ── Layer 1: Thermal Bed (counter-flowing macro warm waves) ──
            bed_fwd = 0.5 + 0.5 * math.cos(2.0 * math.pi * (u * 0.85 - t / 73.0 + self.phase_offset))
            bed_rev = 0.5 + 0.5 * math.sin(2.0 * math.pi * (u * 1.15 + t / 47.0 + self.phase_offset * 0.5))
            bed_t = clamp(0.14 + 0.44 * bed_fwd + 0.26 * bed_rev + 0.18 * mood_tide)
            color = sample_palette(p["bed"], bed_t)

            # ── Layer 2: Convection Ribbons (two counter-drifting warm silk veins) ──
            # Ribbon A glides forward (~29.3s); Ribbon B glides backward (~19.9s)
            rib_a_wave = 0.5 + 0.5 * math.cos(2.0 * math.pi * (u * 1.25 - t / 29.3 + self.phase_offset * 0.7))
            rib_b_wave = 0.5 + 0.5 * math.sin(2.0 * math.pi * (u * 1.45 + t / 19.9 + 0.31))

            rib_a_lobe = math.pow(rib_a_wave, 2.2)
            rib_b_lobe = math.pow(rib_b_wave, 2.4)

            rib_a_col = sample_palette(p["ribbon_a"], clamp(0.15 + 0.85 * rib_a_wave))
            rib_b_col = sample_palette(p["ribbon_b"], clamp(0.15 + 0.85 * rib_b_wave))

            # Blend Ribbon A into thermal bed
            color = interp_hsbk(color, rib_a_col, rib_a_lobe * 0.54, ease=True)
            # Blend Ribbon B across the result
            color = interp_hsbk(color, rib_b_col, rib_b_lobe * 0.46, ease=True)

            # Constructive interference crest: when both ribbons cross, add gentle honey warmth
            cross_crest = rib_a_lobe * rib_b_lobe
            if cross_crest > 0.02:
                crest_col = sample_palette(p["bloom"], 0.35 + 0.45 * cross_crest)
                color = interp_hsbk(color, crest_col, clamp(cross_crest * 0.55), ease=True)

            # ── Layer 3: Living Ember Blooms (soft Gaussian thermal swells) ──
            for center_z, sigma, env, tone in active_blooms:
                dist = abs(float(z) - center_z)
                if dist <= sigma * 3.0:
                    spatial = math.exp(-0.5 * (dist / max(0.5, sigma)) ** 2)
                    weight = clamp(env * spatial * 0.68)
                    if weight > 0.004:
                        bloom_col = sample_palette(p["bloom"], tone)
                        color = interp_hsbk(color, bloom_col, weight, ease=True)

            # ── Layer 4 + 5: Vertical Buoyancy, Macro Breath, Filament Shimmer ──
            h, s, b, k = color
            h = (h + self.hue_bias + self.shimmer_hue[z]) % 360.0
            b = b * breath_gain * self.bri_bias + self.shimmer_bri[z]
            b = clamp(b * self.brightness_scale, p["bri_floor"] * self.brightness_scale, p["bri_ceil"] * self.brightness_scale)
            b = clamp(b, 0.03, 0.92)

            # Blackbody-inspired incandescence coupling:
            # Slightly richer saturation in deep dim lows, slightly silkier warmth at bright crests
            incand = clamp((b - p["bri_floor"]) / max(0.05, p["bri_ceil"] - p["bri_floor"]))
            s = clamp(s * self.sat_bias - 0.05 * incand, 0.25, 0.96)
            k = clamp(k + 120.0 * incand, 1500.0, 3200.0)

            raw_zones.append((h, s, b, k))

        # Apply per-zone temporal EMA damper (guarantees C1-smooth transitions even across sudden changes)
        if self.prev_zones is None or len(self.prev_zones) != self.zone_count:
            smoothed = raw_zones
        else:
            smoothed = [
                interp_hsbk(self.prev_zones[i], raw_zones[i], ema_alpha, ease=False)
                for i in range(self.zone_count)
            ]
        self.prev_zones = smoothed

        return [to_lan_hsbk(c) for c in smoothed]


# ---------------------------------------------------------------------------
# Native Multi-Interface LIFX LAN UDP 56700 Transport (Zero External Deps)
# ---------------------------------------------------------------------------


def encode_lifx_header(
    size: int,
    target_hex: str,
    seq: int,
    pkt_type: int,
    tagged: bool = False,
    res_req: bool = False,
    ack_req: bool = False,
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
        SOURCE_ID,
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
    """SetMultiZoneEffect (508) with type=0 (OFF) so firmware MOVE never fights smooth streaming."""
    hdr = encode_lifx_header(95, serial, seq, 508)
    payload = struct.pack("<IBHIQII32s", 1, 0, 0, 0, 0, 0, 0, b"\x00" * 32)
    return hdr + payload


def encode_extended_color_zones_packets(
    serial: str,
    seq: int,
    colors: list,
    duration_ms: int = 320,
) -> list:
    """Encode 1..N SetExtendedColorZones (510) atomic 700-byte packets."""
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
            # Also unicast-probe known fallback IPs in case broadcast is filtered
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
    """Query GetExtendedColorZones (511) once after start to confirm hardware apply."""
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
# Main Runner & Dry-Run Diagnostics
# ---------------------------------------------------------------------------


def run_dry_preview(variant: str, brightness: float, speed: float, fps: float):
    palette = PALETTES[variant]
    dt = 1.0 / max(5.0, min(60.0, fps))
    bottom = SolsticeCompositor(24, palette, role="bottom", fixture_index=0, brightness_scale=brightness, speed_scale=speed)
    top = SolsticeCompositor(24, palette, role="top", fixture_index=1, brightness_scale=brightness, speed_scale=speed)

    print(f"[DRY-RUN] Solstice [{variant}] — {palette['description']}", flush=True)
    max_hue_jump = 0.0
    max_bri_jump = 0.0
    bad_hues = 0
    prev_b_frame = None

    total_steps = int(30.0 / dt)
    for step in range(total_steps):
        t = step * dt
        b_frame = bottom.render_frame(t, dt=dt)
        t_frame = top.render_frame(t, dt=dt)

        for frame in (b_frame, t_frame):
            for h_raw, s_raw, b_raw, _k in frame:
                h_deg = (h_raw / 65535.0) * 360.0
                # Ensure strictly warm arc: 335..360 or 0..55
                if 55.0 < h_deg < 335.0:
                    bad_hues += 1

        if prev_b_frame is not None:
            for z in range(24):
                dh = abs(shortest_hue_delta(prev_b_frame[z][0] / 65535.0 * 360.0, b_frame[z][0] / 65535.0 * 360.0))
                db = abs((b_frame[z][2] - prev_b_frame[z][2]) / 65535.0)
                if dh > max_hue_jump:
                    max_hue_jump = dh
                if db > max_bri_jump:
                    max_bri_jump = db
        prev_b_frame = b_frame

        if step in (0, int(6.0 / dt), int(15.0 / dt), int(24.0 / dt)):
            b_hues = [round(c[0] / 65535.0 * 360.0, 1) for c in b_frame]
            b_bris = [round(c[2] / 65535.0, 3) for c in b_frame]
            t_bris = [round(c[2] / 65535.0, 3) for c in t_frame]
            print(
                f"  t={t:4.1f}s | bottom hue=[{b_hues[0]}..{b_hues[11]}..{b_hues[23]}]° "
                f"bri=[{min(b_bris):.2f}..{max(b_bris):.2f}] | top bri=[{min(t_bris):.2f}..{max(t_bris):.2f}]",
                flush=True,
            )

    print(
        f"[CHECK] 30s @ {fps:.0f}Hz ({total_steps} frames): "
        f"non_warm_zones={bad_hues}, max_frame_hue_delta={max_hue_jump:.2f}°, max_frame_bri_delta={max_bri_jump:.4f}",
        flush=True,
    )
    if bad_hues > 0:
        sys.exit(1)


def run_live(variant: str, brightness: float, speed: float, fps: float, target: str):
    palette = PALETTES[variant]
    effective_fps = max(5.0, min(40.0, fps))
    frame_interval = 1.0 / effective_fps
    # Overlapping hardware fade (6.4x tick interval -> liquid-silk DAC cross-dissolve)
    steady_fade_ms = max(240, int(round(frame_interval * 6400.0)))

    stop_requested = False

    def _handle_signal(_signum, _frame):
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    while not stop_requested:
        fixtures = discover_multizone_fixtures(target_filter=target)
        if not fixtures:
            print("[WAIT] No LAN MultiZone LIFX fixtures reachable yet; retrying in 4s...", flush=True)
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

        # Clean handoff: ensure power on + stop any onboard firmware MOVE so our
        # multi-layered counter-flowing compositor has zero jitter or drift interference.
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

        compositors = {
            f["serial"]: SolsticeCompositor(
                zone_count=f["zones_count"],
                palette=palette,
                role=f["role"],
                fixture_index=idx,
                brightness_scale=brightness,
                speed_scale=speed,
            )
            for idx, f in enumerate(fixtures)
        }

        summary = ", ".join(
            f"{f['label']} ({f['role']}) [id:{f['serial']} @ {f['ip']} via {f['interface']}, {f['zones_count']}z]"
            for f in fixtures
        )
        print(
            f"[LIVE] Solstice [{variant}] @ {effective_fps:.0f}Hz (fade={steady_fade_ms}ms, bri={brightness:.2f}, speed={speed:.2f}) -> {summary}",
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

                # Gentle 2.4s entry cross-dissolve from whatever was on the fixtures before
                if elapsed < 2.4:
                    blend = smootherstep(elapsed / 2.4)
                    fade_ms = int(round(1400.0 * (1.0 - blend) + steady_fade_ms * blend))
                else:
                    fade_ms = steady_fade_ms

                for f in fixtures:
                    serial = f["serial"]
                    comp = compositors[serial]
                    colors = comp.render_frame(elapsed, dt=dt)
                    last_colors[serial] = colors
                    pkts = encode_extended_color_zones_packets(serial, seq, colors, duration_ms=fade_ms)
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
                    readback = verify_live_readback(tx_sock, fixtures)
                    for serial, ip, zc, z0 in readback:
                        print(
                            f"[VERIFIED] id:{serial} ({ip}) {zc}z active -> z0(h={z0[0]}°, s={z0[1]}, b={z0[2]}, {z0[3]}K)",
                            flush=True,
                        )

                if now - last_heartbeat >= 60.0:
                    refreshed = discover_multizone_fixtures(target_filter=target, timeout=1.2)
                    known = {f["serial"]: f for f in fixtures}
                    for rf in refreshed:
                        if rf["serial"] not in known:
                            compositors[rf["serial"]] = SolsticeCompositor(
                                zone_count=rf["zones_count"],
                                palette=palette,
                                role=rf["role"],
                                fixture_index=len(known),
                                brightness_scale=brightness,
                                speed_scale=speed,
                            )
                            print(f"[AUTO-JOIN] Added {rf['label']} [id:{rf['serial']} @ {rf['ip']}]", flush=True)
                        known[rf["serial"]] = rf
                    fixtures = sorted(known.values(), key=lambda x: (0 if x["role"] == "bottom" else 1, x["serial"]))
                    hz = packets_sent / max(0.001, (now - start_time) * max(1, len(fixtures)))
                    print(f"[HEARTBEAT] Solstice [{variant}]: {len(fixtures)} fixtures live ({packets_sent} pkts, ~{hz:.1f} Hz/fixture)", flush=True)
                    last_heartbeat = now

                sleep_for = frame_interval - (time.monotonic() - now)
                if sleep_for > 0:
                    time.sleep(sleep_for)
        finally:
            # Settle cleanly into the last smooth warm gradient rather than snapping off
            for f in fixtures:
                colors = last_colors.get(f["serial"])
                if colors:
                    try:
                        for pkt in encode_extended_color_zones_packets(f["serial"], seq, colors, duration_ms=1600):
                            tx_sock.sendto(pkt, (f["ip"], 56700))
                        seq = (seq + 1) & 0xFF
                    except Exception:
                        pass
            tx_sock.close()

    print(f"Solstice [{variant}] stopped cleanly (warm resting gradient held).", flush=True)


def main():
    parser = argparse.ArgumentParser(
        description="Solstice — Warm Multi-Layered Thermal Drift for live LIFX MultiZone fixtures"
    )
    parser.add_argument(
        "variant",
        nargs="?",
        default="hearth",
        choices=list(PALETTES.keys()),
        help="Warm palette variant (default: hearth)",
    )
    parser.add_argument("--brightness", type=float, default=1.0, help="Global brightness scale (0.15–2.0, default: 1.0)")
    parser.add_argument("--speed", type=float, default=1.0, help="Tempo scale (0.2–3.0, default: 1.0)")
    parser.add_argument("--fps", type=float, default=20.0, help="Streaming frame rate in Hz (default: 20)")
    parser.add_argument("--device", type=str, default="all", help="Target selector: 'all' or comma-separated serial/label/ip")
    parser.add_argument("--dry-run", action="store_true", help="Validate color math & smoothness over 30s without sending packets")
    args = parser.parse_args()

    if args.dry_run:
        run_dry_preview(args.variant, args.brightness, args.speed, args.fps)
    else:
        run_live(args.variant, args.brightness, args.speed, args.fps, args.device)


if __name__ == "__main__":
    main()
