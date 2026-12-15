#!/usr/bin/env python3
"""
Night Sky — Deep Twilight Purple with Smooth Independent Starlight Twinkles.

Zero-dependency port onto the native LIFX LAN UDP 56700 engine (`lib/lan_engine.py`).
Renders a deep blue-violet twilight canopy punctuated by localized, independent
per-zone star twinkles that bloom smoothly along a zero-slope bell curve toward
cool blue-white starlight (6800 K) and melt back into twilight without step pops
or muddy-green hue crossings.

Top and Bottom tubes use independent starfield RNG seeds so constellations
twinkle organically without lockstep mirroring.

Usage:
    python3 effects/night_sky.py [--brightness 1.0] [--speed 1.0] [--fps 20] [--dry-run]
"""

import argparse
import math
import os
import random
import sys
from typing import List, Optional

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from lib.lan_engine import (
    LiveOwnershipError,
    RGBZoneDamper,
    UdpMutexLock,
    clamp,
    interp_hsbk,
    run_dry_check,
    run_live_effect,
)

DESCRIPTION = "Deep twilight blue-violet sky with localized smooth twinkling starlight"

_RAW_TO_DEG = 360.0 / 65535.0
_RAW_TO_UNIT = 1.0 / 65535.0

# Deep dark blue-violet twilight base (hue ~277.4 deg)
PURPLE_BASE_HSBK = (
    50500 * _RAW_TO_DEG,
    58000 * _RAW_TO_UNIT,
    2200 * _RAW_TO_UNIT,
    2500.0,
)

# Cool starlight twinkle peak (hue ~236.2 deg, near-white 6800K)
STAR_PEAK_HSBK = (
    43000 * _RAW_TO_DEG,
    9000 * _RAW_TO_UNIT,
    38000 * _RAW_TO_UNIT,
    6800.0,
)


class Twinkle:
    """A single localized starlight twinkle with C1 zero-slope bell-curve envelope."""

    def __init__(
        self,
        rng: random.Random,
        duration: Optional[float] = None,
        peak: Optional[float] = None,
        initial_elapsed: float = 0.0,
    ):
        self.duration = max(0.05, float(duration)) if duration is not None else rng.uniform(1.80, 2.60)
        self.peak = clamp(float(peak) if peak is not None else rng.uniform(0.65, 1.0), 0.1, 1.0)
        self.elapsed = clamp(float(initial_elapsed), 0.0, self.duration)

    def advance(self, dt: float):
        if dt > 0.0:
            self.elapsed += dt

    def done(self) -> bool:
        return self.elapsed >= self.duration

    def intensity(self) -> float:
        u = clamp(self.elapsed / self.duration, 0.0, 1.0)
        return (math.sin(math.pi * u) ** 2.0) * self.peak

    def blend_with_base(self, base_hsbk):
        inten = self.intensity()
        if inten <= 1e-5:
            return base_hsbk
        # Shortest hue arc 277.4° -> 236.2° (-41.2°): stays strictly violet -> indigo -> starlight blue-white
        return interp_hsbk(base_hsbk, STAR_PEAK_HSBK, inten, ease=False)


class NightSkyRenderer:
    """Zero-dependency per-fixture Night Sky renderer with independent starfield twinkles."""

    def __init__(
        self,
        zone_count: int,
        role: str = "bottom",
        fixture_index: int = 0,
        brightness: float = 1.0,
        speed: float = 1.0,
        seed: Optional[int] = None,
    ):
        self.zone_count = max(1, int(zone_count))
        self.role = role
        self.fixture_index = int(fixture_index)
        self.brightness = clamp(brightness, 0.15, 2.0)
        self.speed = clamp(speed, 0.2, 3.0)

        if seed is None:
            role_salt = 4111 if role == "bottom" else (7919 if role == "top" else 5381 + self.fixture_index * 193)
            seed = role_salt + self.fixture_index * 71
        self.rng = random.Random(seed)
        self.sky_phase = 0.0 if role == "bottom" else (2.17 if role == "top" else self.fixture_index * 1.43)

        self.twinkles: List[Optional[Twinkle]] = [None] * self.zone_count
        # Stagger startup twinkles (~28% active) so the sky is immediately alive at t = 0.0s
        active_count = 0
        for i in range(self.zone_count):
            if self.rng.random() < 0.28:
                tw = Twinkle(self.rng)
                tw.elapsed = self.rng.uniform(0.18 * tw.duration, 0.82 * tw.duration)
                self.twinkles[i] = tw
                active_count += 1
        if self.zone_count >= 4 and active_count == 0:
            idx = self.rng.randrange(self.zone_count)
            tw = Twinkle(self.rng)
            tw.elapsed = 0.35 * tw.duration
            self.twinkles[idx] = tw

        self.damper = RGBZoneDamper(self.zone_count, tau=0.14)

    def render_hsbk(self, elapsed: float, dt: float = 0.05, sim_dt: Optional[float] = None) -> list:
        """Synthesize one zone frame as float (hue_deg, sat_0_1, bri_0_1, kelvin) tuples."""
        if dt <= 0.0 and self.damper.prev_hsbk is not None:
            return self.damper.smooth(self.damper.prev_hsbk, dt)
        t_sim = elapsed * self.speed
        dt_eff = (dt * self.speed) if sim_dt is None else sim_dt

        # Advance active twinkles and spawn new ones (frame-rate independent; frozen on zero dt/sim_dt)
        if dt > 0.0 and dt_eff > 0.0:
            spawn_p = 1.0 - math.exp(-0.30 * dt_eff)
            for i in range(self.zone_count):
                tw = self.twinkles[i]
                if tw is not None:
                    tw.advance(dt_eff)
                    if tw.done():
                        self.twinkles[i] = None
                elif self.rng.random() < spawn_p:
                    self.twinkles[i] = Twinkle(self.rng)

        bh0, bs0, bb0, bk0 = PURPLE_BASE_HSBK
        two_pi = 2.0 * math.pi
        sky_breath = 0.5 + 0.5 * math.sin(two_pi * t_sim / 31.0 + self.sky_phase)

        raw = []
        sin = math.sin
        zc = self.zone_count
        inv_denom = (1.0 / float(zc - 1)) if zc > 1 else 0.0
        sky_phase = self.sky_phase
        twinkles = self.twinkles
        bri_scale = self.brightness
        base_s = bs0 - 0.015 * sky_breath
        base_s = 0.78 if base_s < 0.78 else (0.94 if base_s > 0.94 else base_s)
        base_k = bk0 + 40.0 * sky_breath
        breath_factor = 0.0035 * (0.6 + 0.4 * sky_breath)
        t_phase = t_sim / 47.0
        for i in range(zc):
            u = i * inv_denom
            wave = sin(two_pi * (u * 0.75 - t_phase) + sky_phase)
            base_h = (bh0 + 1.8 * wave) % 360.0
            base_b = bb0 + breath_factor * (0.5 + 0.5 * wave)
            base_b = 0.022 if base_b < 0.022 else (0.050 if base_b > 0.050 else base_b)

            tw = twinkles[i]
            if tw is not None:
                h, s, b, k = tw.blend_with_base((base_h, base_s, base_b, base_k))
            else:
                h, s, b, k = base_h, base_s, base_b, base_k
            b_scaled = b * bri_scale
            b_scaled = 0.008 if b_scaled < 0.008 else (0.92 if b_scaled > 0.92 else b_scaled)
            sc = 0.0 if s < 0.0 else (1.0 if s > 1.0 else s)
            kc = 1500.0 if k < 1500.0 else (9000.0 if k > 9000.0 else k)
            raw.append((h, sc, b_scaled, kc))

        return self.damper.smooth(raw, dt)


def run_live(
    brightness: float = 1.0,
    speed: float = 1.0,
    fps: float = 20.0,
    target: str = "all",
    transport=None,
    stop_event=None,
):
    run_live_effect(
        "Night Sky",
        NightSkyRenderer,
        brightness=brightness,
        speed=speed,
        fps=fps,
        fade_factor=4.6,
        target=target,
        transport=transport,
        entry_fade_sec=2.0,
        settle_ms=1500,
        stop_event=stop_event,
    )


def main():
    parser = argparse.ArgumentParser(description=f"Night Sky — {DESCRIPTION}")
    parser.add_argument("--brightness", type=float, default=1.0, help="Global brightness scale (0.15–2.0)")
    parser.add_argument("--speed", type=float, default=1.0, help="Tempo scale (0.2–3.0)")
    parser.add_argument("--fps", type=float, default=20.0, help="Frame rate in Hz (default: 20)")
    parser.add_argument("--device", type=str, default="all", help="Target selector: 'all' or comma-separated serial/label/ip")
    parser.add_argument("--dry-run", action="store_true", help="Simulate 30s locally without sending UDP packets")
    args = parser.parse_args()

    if args.dry_run:
        run_dry_check("Night Sky", DESCRIPTION, NightSkyRenderer, brightness=args.brightness, speed=args.speed, fps=args.fps)
    else:
        mutex = UdpMutexLock(kind="fx-script")
        try:
            mutex.acquire()
        except LiveOwnershipError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(1)
        try:
            run_live(brightness=args.brightness, speed=args.speed, fps=args.fps, target=args.device)
        finally:
            mutex.release()


if __name__ == "__main__":
    main()
