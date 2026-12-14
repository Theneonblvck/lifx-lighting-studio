#!/usr/bin/env python3
"""
Karesansui Tidal Sand — Minimalist Architectural Kelvin & Luminance Sculpture.

Inspired by James Turrell's Skyspaces and Japanese raked dry gardens. Rejects
heavy neon saturation in favor of sculptural white-point transitions (1750K
warm beeswax <-> 5800K misty skylight) and slowly morphing standing-wave
luminance ribs that comb gently across the 24 zones.

Vertical choreography:
  Bottom anchors the room in warm architectural stone & beeswax (1800K-3200K).
  Top opens into airy gallery skylight & pale limestone (3000K-5800K).
  Both strips share a 96-second horizontal thermal seesaw so warmth and coolness
  gently trade sides across the space.

Usage:
    python3 effects/zen_tide.py [--brightness 1.0] [--speed 1.0] [--dry-run]
"""

import math
import os
import sys
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib.lan_engine import (
    ZoneDamper,
    clamp,
    smootherstep,
    standard_cli,
)

DESCRIPTION = "Minimalist architectural Kelvin sculpture (1750K-5800K) with morphing raked-sand luminance ribs"


class ZenTideRenderer:
    def __init__(self, zone_count: int, role: str, fixture_index: int, brightness: float, speed: float):
        self.zone_count = max(1, zone_count)
        self.role = role
        self.is_top = role == "top"
        self.brightness = clamp(brightness, 0.15, 2.0)
        self.speed = clamp(speed, 0.2, 3.0)
        self.damper = ZoneDamper(self.zone_count, tau=0.26)

    def render_hsbk(self, elapsed: float, dt: float, sim_dt: Optional[float] = None) -> list:
        if dt <= 0.0 and self.damper.prev is not None:
            return self.damper.smooth(self.damper.prev, dt)
        t = elapsed * self.speed

        # Glacial 96-second horizontal color-temperature seesaw (-1 .. +1)
        seesaw = math.sin(2.0 * math.pi * t / 96.0)

        # Smoothly morph standing-wave harmonic count between 1.5, 2.5, and 3.5 sand ribs
        morph_phase = 0.5 + 0.5 * math.sin(2.0 * math.pi * t / 74.0)
        w_low = smootherstep(clamp(1.0 - morph_phase * 1.5))
        w_high = smootherstep(clamp((morph_phase - 0.35) * 1.54))
        w_mid = clamp(1.0 - w_low - w_high, 0.0, 1.0)

        # Slow standing-wave phase drift so raked ridges gently breathe without chasing
        drift = t / 41.0 + (0.28 if self.is_top else 0.0)

        # Deep, calm architectural breath (incommensurate 24s & 15.3s)
        breath = (
            0.50
            + 0.30 * math.sin(2.0 * math.pi * t / 24.0 + (0.9 if self.is_top else 0.0))
            + 0.20 * math.sin(2.0 * math.pi * t / 15.3)
        )
        breath_gain = 0.82 + 0.28 * smootherstep(clamp(breath))

        raw = []
        n_minus_1 = float(max(1, self.zone_count - 1))
        for z in range(self.zone_count):
            u = z / n_minus_1
            centered = (u - 0.5) * 2.0  # [-1, +1]

            # Raked-sand luminance ribs: morphing mixture of 3 clean spatial harmonics
            rib_1 = 0.5 + 0.5 * math.cos(2.0 * math.pi * (u * 1.5 - drift * 0.45))
            rib_2 = 0.5 + 0.5 * math.cos(2.0 * math.pi * (u * 2.5 + drift * 0.35))
            rib_3 = 0.5 + 0.5 * math.cos(2.0 * math.pi * (u * 3.5 - drift * 0.25))
            sand_rib = w_low * rib_1 + w_mid * rib_2 + w_high * rib_3

            # Sculpted brightness with smooth gamma curve
            bri_base = 0.16 + 0.34 * (smootherstep(sand_rib) ** 1.15)
            bri = clamp(bri_base * breath_gain * self.brightness, 0.08, 0.80)

            # Dual-pole Kelvin gradient across strip length
            pole_t = clamp(0.5 + 0.48 * centered * seesaw + 0.14 * (sand_rib - 0.5))
            if self.is_top:
                # Upper skylight stratum: warm linen (2800K) <-> neutral (3850K, sat=0) <-> misty sky (5800K)
                kelvin = 2800.0 + 3000.0 * smootherstep(pole_t)
                hue = 36.0 if kelvin < 3850.0 else 210.0
                # Pinch saturation smoothly to 0 right at the neutral crossing so hue switch is invisible
                dist_neutral = abs(kelvin - 3850.0) / 1950.0
                sat = 0.16 * (clamp(dist_neutral) ** 1.4)
            else:
                # Lower stone stratum: deep beeswax (1750K) <-> warm travertine (3500K)
                kelvin = 1750.0 + 1750.0 * smootherstep(pole_t)
                hue = 32.0 + 8.0 * pole_t
                sat = 0.14 + 0.10 * (1.0 - pole_t)

            raw.append((hue, clamp(sat, 0.0, 0.26), bri, clamp(kelvin, 1700.0, 6200.0)))

        return self.damper.smooth(raw, dt)


def main():
    standard_cli("Karesansui Tidal Sand", DESCRIPTION, ZenTideRenderer, default_fps=20.0, fade_factor=6.6)


if __name__ == "__main__":
    main()
