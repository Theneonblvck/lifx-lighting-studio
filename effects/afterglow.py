#!/usr/bin/env python3
"""
Afterglow — Late-Night Sensual Ambience for LIFX MultiZone Fixtures.

Zero-dependency port onto the native LIFX LAN UDP 56700 engine (`lib/lan_engine.py`).
Deep, low-brightness color that breathes on layered incommensurate sine periods
(never repeating identically), a slow hue wave traveling along the strip,
per-zone bounded shimmer, and occasional soft swells rolling outward from a
random origin.

The Top and Bottom strips run independent unsynced timelines (distinct phase
offsets and independent swell/shimmer RNGs), so they breathe out of sync like
two lights in the same room.

Usage:
    python3 effects/afterglow.py [variant] [--brightness 1.0] [--speed 1.0] [--fps 20] [--dry-run]

Variants:
    afterglow    (default) rose-crimson melting into warm amber embers
    velvet       wine, magenta, violet — sultry and heavier
    candlelight  warm low-sat flame drift, subtle flicker
    noir         deep blue-violet with rose undertones — cool and smoky
    lowtide      overnight smoky teal -> indigo -> violet 5h sink (dims, slows, deepens)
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
    LiveOwnershipError,
    UdpMutexLock,
    ZoneDamper,
    clamp,
    run_dry_check,
    run_live_effect,
    shortest_hue_delta,
)

DESCRIPTION = "Late-night low-luminance breathing ambience with unsynced strips, hue-span drift, swells & lowtide overnight arc"

_RAW_TO_DEG = 360.0 / 65535.0
_RAW_TO_UNIT = 1.0 / 65535.0

PALETTES = {
    "afterglow": {
        "description": "Rose-crimson melting into warm amber embers",
        "hue_a": 62200 * _RAW_TO_DEG,
        "hue_b": 6200 * _RAW_TO_DEG,
        "sat_lo": 46000 * _RAW_TO_UNIT,
        "sat_hi": 55000 * _RAW_TO_UNIT,
        "bri_lo": 2800 * _RAW_TO_UNIT,
        "bri_hi": 8500 * _RAW_TO_UNIT,
        "kelvin": 2200.0,
        "breath": (14.0, 8.7),
        "wave_period": 52.0,
        "swell_gain": 0.35,
        "hue_span": 0.22,
        "desat": 0.35,
    },
    "velvet": {
        "description": "Wine, magenta, and violet — sultry and deeply saturated",
        "hue_a": 61500 * _RAW_TO_DEG,
        "hue_b": 49000 * _RAW_TO_DEG,
        "sat_lo": 59000 * _RAW_TO_UNIT,
        "sat_hi": 64500 * _RAW_TO_UNIT,
        "bri_lo": 1600 * _RAW_TO_UNIT,
        "bri_hi": 5200 * _RAW_TO_UNIT,
        "kelvin": 2500.0,
        "breath": (16.0, 9.4),
        "wave_period": 75.0,
        "swell_gain": 0.20,
        "hue_span": 0.10,
        "desat": 0.05,
    },
    "candlelight": {
        "description": "Warm low-saturation amber flame drift with gentle flicker",
        "hue_a": 5800 * _RAW_TO_DEG,
        "hue_b": 4200 * _RAW_TO_DEG,
        "sat_lo": 32000 * _RAW_TO_UNIT,
        "sat_hi": 41000 * _RAW_TO_UNIT,
        "bri_lo": 3200 * _RAW_TO_UNIT,
        "bri_hi": 8000 * _RAW_TO_UNIT,
        "kelvin": 1900.0,
        "breath": (9.5, 5.9),
        "wave_period": 34.0,
        "swell_gain": 0.25,
        "hue_span": 0.30,
        "desat": 0.45,
    },
    "noir": {
        "description": "Deep blue-violet with smoky rose undertones",
        "hue_a": 49500 * _RAW_TO_DEG,
        "hue_b": 61500 * _RAW_TO_DEG,
        "sat_lo": 52000 * _RAW_TO_UNIT,
        "sat_hi": 60000 * _RAW_TO_UNIT,
        "bri_lo": 2000 * _RAW_TO_UNIT,
        "bri_hi": 6500 * _RAW_TO_UNIT,
        "kelvin": 2700.0,
        "breath": (18.0, 11.3),
        "wave_period": 80.0,
        "swell_gain": 0.28,
        "hue_span": 0.15,
        "desat": 0.15,
    },
    "lowtide": {
        "description": "Overnight smoky teal -> indigo -> deep violet 5h dimming & slowing arc",
        "hue_a": 31500 * _RAW_TO_DEG,
        "hue_b": 50500 * _RAW_TO_DEG,
        "sat_lo": 52000 * _RAW_TO_UNIT,
        "sat_hi": 60000 * _RAW_TO_UNIT,
        "bri_lo": 2400 * _RAW_TO_UNIT,
        "bri_hi": 7500 * _RAW_TO_UNIT,
        "kelvin": 2700.0,
        "breath": (17.0, 10.7),
        "wave_period": 90.0,
        "swell_gain": 0.25,
        "hue_span": 0.14,
        "desat": 0.15,
        "arc_hours": 5.0,
    },
}


class Swell:
    """A soft brightness surge rolling outward from a random origin along the strip."""

    def __init__(self, zone_count: int, gain: float, rng: random.Random):
        self.zone_count = max(1, int(zone_count))
        self.origin = rng.uniform(0.0, float(max(0, self.zone_count - 1)))
        self.duration = rng.uniform(5.0, 9.0)
        self.elapsed = 0.0
        self.gain = gain * rng.uniform(0.6, 1.0)
        self.width = rng.uniform(4.0, 8.0)
        direction = 1.0 if rng.random() >= 0.5 else -1.0
        self.speed = (float(self.zone_count) / self.duration) * direction * rng.uniform(0.4, 0.8)

    def advance(self, dt: float):
        if dt > 0.0:
            self.elapsed += dt

    def done(self) -> bool:
        return self.elapsed >= self.duration

    def boost(self, zone_index: int) -> float:
        u = clamp(self.elapsed / self.duration, 0.0, 1.0)
        envelope = math.sin(math.pi * u) ** 2.0
        center = self.origin + self.speed * self.elapsed
        spatial = math.exp(-((float(zone_index) - center) / self.width) ** 2)
        return self.gain * envelope * spatial


class AfterglowRenderer:
    """Zero-dependency per-fixture Afterglow renderer preserving all 5 variants."""

    def __init__(
        self,
        zone_count: int,
        role: str = "bottom",
        fixture_index: int = 0,
        brightness: float = 1.0,
        speed: float = 1.0,
        variant: str = "afterglow",
        seed: Optional[int] = None,
    ):
        if variant not in PALETTES:
            raise ValueError(f"Unknown afterglow variant '{variant}'. Choose from: {', '.join(PALETTES)}")
        self.zone_count = max(1, int(zone_count))
        self.role = role
        self.fixture_index = int(fixture_index)
        self.brightness = clamp(brightness, 0.15, 2.0)
        self.speed = clamp(speed, 0.2, 3.0)
        self.variant = variant
        self.palette = PALETTES[variant]

        if seed is None:
            role_salt = 1009 if role == "bottom" else (2017 if role == "top" else 3037 + self.fixture_index * 131)
            var_salt = sum((i + 1) * ord(ch) for i, ch in enumerate(variant))
            seed = role_salt + var_salt * 17 + self.fixture_index * 53
        self.rng = random.Random(seed)

        # Distinct unsynced per-strip timelines (guaranteed separation between Top and Bottom)
        base_phase = 0.0 if role == "bottom" else (27.3 if role == "top" else (self.fixture_index * 19.7) % 60.0)
        self.phase = (base_phase + self.rng.uniform(3.0, 18.0)) % 60.0

        self.shimmer = [0.0] * self.zone_count
        self.swell: Optional[Swell] = None
        self.damper = ZoneDamper(self.zone_count, tau=0.20)

    def arc_progress(self, elapsed: float) -> float:
        """Return overnight arc progress in [0.0, 1.0] (always 0.0 for non-arc variants)."""
        arc_hours = self.palette.get("arc_hours")
        if not arc_hours:
            return 0.0
        t_sim = elapsed * self.speed
        return clamp(t_sim / (float(arc_hours) * 3600.0), 0.0, 1.0)

    def breath_time(self, t_sim: float) -> float:
        """Analytical C1-continuous integral of 1 / slow(u) for exact 1.0 -> 1.5x cadence slowdown."""
        arc_hours = self.palette.get("arc_hours")
        if not arc_hours or t_sim <= 0.0:
            return t_sim
        t_arc = float(arc_hours) * 3600.0
        if t_sim <= t_arc:
            return 2.0 * t_arc * math.log(1.0 + 0.5 * (t_sim / t_arc))
        return 2.0 * t_arc * math.log(1.5) + (t_sim - t_arc) / 1.5

    def render_hsbk(self, elapsed: float, dt: float = 0.05, sim_dt: Optional[float] = None) -> list:
        """Synthesize one zone frame as float (hue_deg, sat_0_1, bri_0_1, kelvin) tuples."""
        if dt <= 0.0 and self.damper.prev is not None:
            return self.damper.smooth(self.damper.prev, dt)
        p = self.palette
        t_sim = elapsed * self.speed
        dt_eff = (dt * self.speed) if sim_dt is None else sim_dt

        arc = self.arc_progress(elapsed)
        t_breath = self.breath_time(t_sim) + self.phase
        t_wave = t_sim + self.phase
        t1, t2 = p["breath"]
        two_pi = 2.0 * math.pi

        # Layered breath on two incommensurate periods (slows 1.0 -> 1.5x over arc_hours)
        breath = clamp(
            0.5
            + 0.30 * math.sin(two_pi * t_breath / t1)
            + 0.18 * math.sin(two_pi * t_breath / t2 + 1.7)
        )

        # Stateful swell + per-zone OU shimmer (strictly frozen when dt <= 0 or sim_dt <= 0)
        if dt > 0.0 and dt_eff > 0.0:
            if self.swell is not None:
                self.swell.advance(dt_eff)
                if self.swell.done():
                    self.swell = None
            else:
                spawn_p = 1.0 - math.exp(-dt_eff / 28.0)
                if self.rng.random() < spawn_p:
                    self.swell = Swell(self.zone_count, p["swell_gain"], self.rng)

            decay = math.exp(-dt_eff / 9.0)
            noise_amp = 0.002 * math.sqrt(dt_eff / 0.09)
            rng_uniform = self.rng.uniform
            shimmer = self.shimmer
            for i in range(self.zone_count):
                nxt = shimmer[i] * decay + rng_uniform(-1.0, 1.0) * noise_amp
                shimmer[i] = -0.02 if nxt < -0.02 else (0.02 if nxt > 0.02 else nxt)

        # Whole-strip hue drift + spatial span window (arc pulls toward deep hue_b end)
        wave_period = p["wave_period"]
        drift = 0.5 + 0.5 * math.sin(two_pi * t_wave / wave_period)
        hue_a = p["hue_a"]
        dh_span = shortest_hue_delta(hue_a, p["hue_b"])
        hue_span = p["hue_span"]
        sat_lo = p["sat_lo"]
        sat_hi = p["sat_hi"]
        sat_delta = (sat_hi - sat_lo) * p["desat"]
        bri_lo = p["bri_lo"]
        bri_span = p["bri_hi"] - bri_lo
        kelvin = p["kelvin"]
        dim = 1.0 - 0.55 * arc
        bri_scale = dim * self.brightness
        swell = self.swell
        swell_gain_env = 0.0
        swell_center = 0.0
        swell_inv_w2 = 0.0
        if swell is not None:
            u_sw = swell.elapsed / swell.duration
            u_sw = 0.0 if u_sw < 0.0 else (1.0 if u_sw > 1.0 else u_sw)
            swell_gain_env = swell.gain * (math.sin(math.pi * u_sw) ** 2.0)
            swell_center = swell.origin + swell.speed * swell.elapsed
            swell_inv_w2 = -1.0 / (swell.width * swell.width)
        wave_spatial_phase = two_pi * t_wave / (wave_period * 0.6)

        raw = []
        raw_append = raw.append
        sin = math.sin
        exp = math.exp
        shimmer = self.shimmer
        zc = self.zone_count
        inv_denom = (1.0 / float(zc - 1)) if zc > 1 else 0.0
        arc_bias = 0.35 * arc
        base_hue_t = drift + arc_bias
        for i in range(zc):
            u = i * inv_denom
            hue_t = base_hue_t + hue_span * sin(two_pi * u - wave_spatial_phase)
            hue_t = 0.0 if hue_t < 0.0 else (1.0 if hue_t > 1.0 else hue_t)
            hue = (hue_a + dh_span * hue_t) % 360.0

            if swell_gain_env > 0.0:
                dz = i - swell_center
                boost = swell_gain_env * exp(dz * dz * swell_inv_w2)
            else:
                boost = 0.0
            level = breath + shimmer[i] + boost
            level = 0.0 if level < 0.0 else (1.0 if level > 1.0 else level)
            bri = (bri_lo + bri_span * (level ** 1.4)) * bri_scale
            bri = 0.008 if bri < 0.008 else (0.92 if bri > 0.92 else bri)
            sat = sat_hi - sat_delta * level
            sat = 0.0 if sat < 0.0 else (1.0 if sat > 1.0 else sat)
            raw_append((hue, sat, bri, kelvin))

        return self.damper.smooth(raw, dt)


def run_dry_preview(variant: str = "afterglow", brightness: float = 1.0, speed: float = 1.0, fps: float = 20.0):
    if variant not in PALETTES:
        sys.exit(f"Unknown variant '{variant}'. Choose from: {', '.join(PALETTES)}")
    desc = PALETTES[variant]["description"]

    def _factory(zone_count: int, role: str, fixture_index: int, brightness: float, speed: float):
        return AfterglowRenderer(
            zone_count=zone_count,
            role=role,
            fixture_index=fixture_index,
            brightness=brightness,
            speed=speed,
            variant=variant,
        )

    run_dry_check(f"Afterglow [{variant}]", desc, _factory, brightness=brightness, speed=speed, fps=fps)


def run_live(
    variant: str = "afterglow",
    brightness: float = 1.0,
    speed: float = 1.0,
    fps: float = 20.0,
    target: str = "all",
    transport=None,
    stop_event=None,
):
    if variant not in PALETTES:
        raise ValueError(f"Unknown afterglow variant '{variant}'. Choose from: {', '.join(PALETTES)}")

    def _factory(zone_count: int, role: str, fixture_index: int, brightness: float, speed: float):
        return AfterglowRenderer(
            zone_count=zone_count,
            role=role,
            fixture_index=fixture_index,
            brightness=brightness,
            speed=speed,
            variant=variant,
        )

    run_live_effect(
        f"Afterglow [{variant}]",
        _factory,
        brightness=brightness,
        speed=speed,
        fps=fps,
        fade_factor=5.6,
        target=target,
        transport=transport,
        entry_fade_sec=2.2,
        settle_ms=1500,
        stop_event=stop_event,
    )


def main():
    parser = argparse.ArgumentParser(description=f"Afterglow — {DESCRIPTION}")
    parser.add_argument(
        "variant",
        nargs="?",
        default="afterglow",
        choices=list(PALETTES.keys()),
        help="Afterglow palette variant (default: afterglow)",
    )
    parser.add_argument("--brightness", type=float, default=1.0, help="Global brightness scale (0.15–2.0)")
    parser.add_argument("--speed", type=float, default=1.0, help="Tempo scale (0.2–3.0)")
    parser.add_argument("--fps", type=float, default=20.0, help="Frame rate in Hz (default: 20)")
    parser.add_argument("--device", type=str, default="all", help="Target selector: 'all' or comma-separated serial/label/ip")
    parser.add_argument("--dry-run", action="store_true", help="Simulate 30s locally without sending UDP packets")
    args = parser.parse_args()

    if args.dry_run:
        run_dry_preview(args.variant, args.brightness, args.speed, args.fps)
    else:
        mutex = UdpMutexLock(kind="fx-script")
        try:
            mutex.acquire()
        except LiveOwnershipError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(1)
        try:
            run_live(args.variant, args.brightness, args.speed, args.fps, args.device)
        finally:
            mutex.release()


if __name__ == "__main__":
    main()
