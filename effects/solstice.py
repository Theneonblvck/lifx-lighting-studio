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
  4. Vertical Buoyancy — Sympathetic Top/Bottom coupling (warmth rises bottom -> top with ~4.6s lag)
  5. Filament Shimmer  — Ultra-subtle continuous analog micro-drift + per-zone EMA smoothing

Transport:
  Delegates all LIFX LAN UDP 56700 protocol encoding, device config loading,
  discovery, and non-blocking live streaming to lib/lan_engine.py.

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
import os
import random
import sys
from typing import Optional

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from lib.lan_engine import (
    ZoneDamper,
    clamp,
    det_hash,
    interp_hsbk,
    run_live_effect,
    sample_palette,
    shortest_hue_delta,
    smootherstep,
    to_lan_hsbk,
)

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

        # Per-zone temporal EMA smoothing damper (wall-time decoupled from speed)
        # Precompute stop-segment deltas for fast zero-overhead C2 palette sampling
        def _prep_segs(stops):
            segs = []
            for idx in range(len(stops) - 1):
                h0, s0, b0, k0 = stops[idx]
                h1, s1, b1, k1 = stops[idx + 1]
                dh = (h1 - h0) % 360.0
                if dh > 180.0:
                    dh -= 360.0
                segs.append((h0, dh, s0, s1 - s0, b0, b1 - b0, k0, k1 - k0))
            return (segs, len(segs), stops[-1])

        self._bed_prep = _prep_segs(palette["bed"])
        self._ra_prep = _prep_segs(palette["ribbon_a"])
        self._rb_prep = _prep_segs(palette["ribbon_b"])
        self._bloom_prep = _prep_segs(palette["bloom"])
        self.damper = ZoneDamper(self.zone_count, tau=0.22)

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

    def render_hsbk(self, elapsed_seconds: float, dt: float = 0.05, sim_dt: Optional[float] = None) -> list:
        """Synthesize one zone frame as float (hue_deg, sat_0_1, bri_0_1, kelvin) tuples."""
        if dt <= 0.0 and self.damper.prev is not None:
            return self.damper.smooth(self.damper.prev, dt)
        p = self.palette
        t_shared = elapsed_seconds * self.speed_scale
        # Phase-continuous thermal lag from t = 0.0 (no zero-clamp freeze on Top strip)
        t = t_shared - self.thermal_lag * self.speed_scale

        # Room-wide macro breath: 3 incommensurate periods (never repeats identically)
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

        # Update Layer 5 Ornstein-Uhlenbeck continuous shimmer (frozen when paused/zero dt)
        dt_eff = (dt * self.speed_scale) if sim_dt is None else (sim_dt * p["tempo"])
        if dt > 0.0 and dt_eff > 0.0:
            decay = math.exp(-dt_eff / 3.8)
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

        raw_zones = []
        raw_append = raw_zones.append
        n_minus_1 = float(max(1, self.zone_count - 1))
        inv_n1 = 1.0 / n_minus_1
        two_pi = 2.0 * math.pi
        cos_fn = math.cos
        sin_fn = math.sin
        exp_fn = math.exp
        bed_segs, bed_n, bed_last = self._bed_prep
        ra_segs, ra_n, ra_last = self._ra_prep
        rb_segs, rb_n, rb_last = self._rb_prep
        bl_segs, bl_n, bl_last = self._bloom_prep
        bloom_stops = p["bloom"]
        bri_floor = p["bri_floor"]
        bri_ceil = p["bri_ceil"]
        bri_scale = self.brightness_scale
        bri_lo = bri_floor * bri_scale
        if bri_lo < 0.03:
            bri_lo = 0.03
        bri_hi = bri_ceil * bri_scale
        if bri_hi > 0.92:
            bri_hi = 0.92
        incand_span = max(0.05, bri_ceil - bri_floor)
        inv_incand_span = 1.0 / incand_span
        phase_off = self.phase_offset
        hue_bias = self.hue_bias
        bri_bias = self.bri_bias
        sat_bias = self.sat_bias
        shim_h = self.shimmer_hue
        shim_b = self.shimmer_bri
        bloom_cols = [
            (cz, sig * 3.0, -0.5 / ((0.5 if sig < 0.5 else sig) ** 2), env * 0.68, sample_palette(bloom_stops, tone))
            for (cz, sig, env, tone) in active_blooms
        ]
        t_73 = -t / 73.0 + phase_off
        t_47 = t / 47.0 + phase_off * 0.5
        t_293 = -t / 29.3 + phase_off * 0.7
        t_199 = t / 19.9 + 0.31
        bed_base = 0.14 + 0.18 * mood_tide
        bg_bb = breath_gain * bri_bias

        for z in range(self.zone_count):
            u = z * inv_n1  # normalized position [0, 1]

            # ── Layer 1: Thermal Bed (counter-flowing macro warm waves) ──
            bed_fwd = 0.5 + 0.5 * cos_fn(two_pi * (u * 0.85 + t_73))
            bed_rev = 0.5 + 0.5 * sin_fn(two_pi * (u * 1.15 + t_47))
            bt = bed_base + 0.44 * bed_fwd + 0.26 * bed_rev
            if bt <= 0.0:
                h, s, b, k = bed_segs[0][0], bed_segs[0][2], bed_segs[0][4], bed_segs[0][6]
            elif bt >= 1.0:
                h, s, b, k = bed_last
            else:
                sc = bt * bed_n
                ix = int(sc)
                fr = sc - ix
                u2 = fr * fr * fr * (fr * (fr * 6.0 - 15.0) + 10.0)
                h0, dh, s0, ds, b0, db, k0, dk = bed_segs[ix]
                h = (h0 + dh * u2) % 360.0
                s = s0 + ds * u2
                b = b0 + db * u2
                k = k0 + dk * u2

            # ── Layer 2: Convection Ribbons (two counter-drifting warm silk veins) ──
            rib_a_wave = 0.5 + 0.5 * cos_fn(two_pi * (u * 1.25 + t_293))
            rib_b_wave = 0.5 + 0.5 * sin_fn(two_pi * (u * 1.45 + t_199))

            rib_a_lobe = rib_a_wave ** 2.2
            rib_b_lobe = rib_b_wave ** 2.4

            # Ribbon A sample + C2 ease blend
            rt = 0.15 + 0.85 * rib_a_wave
            if rt >= 1.0:
                h1, s1, b1, k1 = ra_last
            else:
                sc = rt * ra_n
                ix = int(sc)
                fr = sc - ix
                u2 = fr * fr * fr * (fr * (fr * 6.0 - 15.0) + 10.0)
                h0, dh, s0, ds, b0, db, k0, dk = ra_segs[ix]
                h1, s1, b1, k1 = (h0 + dh * u2) % 360.0, s0 + ds * u2, b0 + db * u2, k0 + dk * u2
            w = rib_a_lobe * 0.54
            if w > 0.0:
                if w > 1.0:
                    w = 1.0
                uw = w * w * w * (w * (w * 6.0 - 15.0) + 10.0)
                dh = (h1 - h) % 360.0
                if dh > 180.0:
                    dh -= 360.0
                h = (h + dh * uw) % 360.0
                s = s + (s1 - s) * uw
                b = b + (b1 - b) * uw
                k = k + (k1 - k) * uw

            # Ribbon B sample + C2 ease blend
            rt = 0.15 + 0.85 * rib_b_wave
            if rt >= 1.0:
                h1, s1, b1, k1 = rb_last
            else:
                sc = rt * rb_n
                ix = int(sc)
                fr = sc - ix
                u2 = fr * fr * fr * (fr * (fr * 6.0 - 15.0) + 10.0)
                h0, dh, s0, ds, b0, db, k0, dk = rb_segs[ix]
                h1, s1, b1, k1 = (h0 + dh * u2) % 360.0, s0 + ds * u2, b0 + db * u2, k0 + dk * u2
            w = rib_b_lobe * 0.46
            if w > 0.0:
                if w > 1.0:
                    w = 1.0
                uw = w * w * w * (w * (w * 6.0 - 15.0) + 10.0)
                dh = (h1 - h) % 360.0
                if dh > 180.0:
                    dh -= 360.0
                h = (h + dh * uw) % 360.0
                s = s + (s1 - s) * uw
                b = b + (b1 - b) * uw
                k = k + (k1 - k) * uw

            cross_crest = rib_a_lobe * rib_b_lobe
            if cross_crest > 0.02:
                rt = 0.35 + 0.45 * cross_crest
                if rt >= 1.0:
                    h1, s1, b1, k1 = bl_last
                else:
                    sc = rt * bl_n
                    ix = int(sc)
                    fr = sc - ix
                    u2 = fr * fr * fr * (fr * (fr * 6.0 - 15.0) + 10.0)
                    h0, dh, s0, ds, b0, db, k0, dk = bl_segs[ix]
                    h1, s1, b1, k1 = (h0 + dh * u2) % 360.0, s0 + ds * u2, b0 + db * u2, k0 + dk * u2
                w = cross_crest * 0.55
                if w > 1.0:
                    w = 1.0
                uw = w * w * w * (w * (w * 6.0 - 15.0) + 10.0)
                dh = (h1 - h) % 360.0
                if dh > 180.0:
                    dh -= 360.0
                h = (h + dh * uw) % 360.0
                s = s + (s1 - s) * uw
                b = b + (b1 - b) * uw
                k = k + (k1 - k) * uw

            # ── Layer 3: Living Ember Blooms (soft Gaussian thermal swells) ──
            if bloom_cols:
                for center_z, max_d, inv_sig_sq, env_scale, (bh1, bs1, bb1, bk1) in bloom_cols:
                    dist = z - center_z
                    if dist < 0.0:
                        dist = -dist
                    if dist <= max_d:
                        w = env_scale * exp_fn(dist * dist * inv_sig_sq)
                        if w > 0.004:
                            if w > 1.0:
                                w = 1.0
                            uw = w * w * w * (w * (w * 6.0 - 15.0) + 10.0)
                            dh = (bh1 - h) % 360.0
                            if dh > 180.0:
                                dh -= 360.0
                            h = (h + dh * uw) % 360.0
                            s = s + (bs1 - s) * uw
                            b = b + (bb1 - b) * uw
                            k = k + (bk1 - k) * uw

            # ── Layer 4 + 5: Vertical Buoyancy, Macro Breath, Filament Shimmer ──
            h = (h + hue_bias + shim_h[z]) % 360.0
            b = (b * bg_bb + shim_b[z]) * bri_scale
            if b < bri_lo:
                b = bri_lo
            elif b > bri_hi:
                b = bri_hi

            incand = (b - bri_floor) * inv_incand_span
            incand = 0.0 if incand < 0.0 else (1.0 if incand > 1.0 else incand)
            s = s * sat_bias - 0.05 * incand
            s = 0.25 if s < 0.25 else (0.96 if s > 0.96 else s)
            k = k + 120.0 * incand
            k = 1500.0 if k < 1500.0 else (3200.0 if k > 3200.0 else k)

            raw_append((h, s, b, k))

        return self.damper.smooth(raw_zones, dt)

    def render_frame(self, elapsed_seconds: float, dt: float = 0.05, sim_dt: Optional[float] = None) -> list:
        """Synthesize one 24-zone frame as LIFX LAN 16-bit HSBK lists."""
        return [to_lan_hsbk(c) for c in self.render_hsbk(elapsed_seconds, dt=dt, sim_dt=sim_dt)]


# ---------------------------------------------------------------------------
# Main Runner & Dry-Run Diagnostics (Delegates Live Transport to lan_engine)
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


def run_live(
    variant: str,
    brightness: float,
    speed: float,
    fps: float,
    target: str,
    transport=None,
    stop_event=None,
):
    palette = PALETTES[variant]

    def _factory(zone_count: int, role: str, fixture_index: int, brightness: float, speed: float):
        return SolsticeCompositor(
            zone_count=zone_count,
            palette=palette,
            role=role,
            fixture_index=fixture_index,
            brightness_scale=brightness,
            speed_scale=speed,
        )

    run_live_effect(
        f"Solstice [{variant}]",
        _factory,
        brightness=brightness,
        speed=speed,
        fps=fps,
        fade_factor=6.4,
        target=target,
        transport=transport,
        entry_fade_sec=2.4,
        settle_ms=1600,
        stop_event=stop_event,
    )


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
