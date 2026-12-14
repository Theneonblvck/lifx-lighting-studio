#!/usr/bin/env python3
"""
Cathedral Prism — Slow Solar Caustics & Physical Chromatic Dispersion.

Simulates afternoon sunlight refracting through slow-turning beveled glass.
Instead of painting an artificial rainbow cycle, this engine computes physical
chromatic aberration: two drifting caustic focal beams sample Red, Green, and
Blue channels at slightly displaced spatial coordinates (c - delta, c, c + delta).
Where a beam focuses sharply, R+G+B recombine into warm sunlit alabaster white
at the caustic core while painting authentic ruby -> amber -> gold -> jade ->
cobalt -> amethyst prismatic fringes along its left and right flanks.

Vertical choreography:
  Top and Bottom share the same solar trajectory with a diagonal parallax shift
  (+0.18 strip offset), casting slanted shafts of prismatic sunlight across the wall.

Usage:
    python3 effects/stained_prism.py [--brightness 1.0] [--speed 1.0] [--dry-run]
"""

import math
import os
import sys
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib.lan_engine import (
    RGBZoneDamper,
    clamp,
    rgb_to_hsbk,
    smootherstep,
    standard_cli,
)

DESCRIPTION = "Solar caustics with physical RGB dispersion fringes & slanted Top->Bottom light shafts"


class StainedPrismRenderer:
    def __init__(self, zone_count: int, role: str, fixture_index: int, brightness: float, speed: float):
        self.zone_count = max(1, zone_count)
        self.role = role
        self.is_top = role == "top"
        self.brightness = clamp(brightness, 0.15, 2.0)
        self.speed = clamp(speed, 0.2, 3.0)
        self.damper = RGBZoneDamper(self.zone_count, tau=0.20)

    def _caustic_rgb(self, u: float, center: float, sigma: float, dispersion: float, intensity: float, invert_disp: bool):
        """Sample one optically dispersed caustic beam in linear RGB."""
        sign = -1.0 if invert_disp else 1.0
        # Physical dispersion: longer wavelengths (red) refract less than shorter (blue)
        dr = u - (center - sign * dispersion)
        dg = u - center
        db = u - (center + sign * dispersion)

        # Raised Gaussian caustic profile with soft glowing shoulders
        def beam(d, sig):
            core = math.exp(-0.5 * (d / sig) ** 2)
            halo = 0.28 * math.exp(-0.5 * (d / (sig * 2.15)) ** 2)
            return clamp(core + halo, 0.0, 1.0)

        r = beam(dr, sigma) * intensity * 1.04
        g = beam(dg, sigma * 0.96) * intensity * 0.94
        b = beam(db, sigma * 1.02) * intensity * 0.90
        return r, g, b

    def render_hsbk(self, elapsed: float, dt: float, sim_dt: Optional[float] = None) -> list:
        if dt <= 0.0 and self.damper.prev_hsbk is not None:
            return self.damper.smooth(self.damper.prev_hsbk, dt)
        t = elapsed * self.speed
        # Diagonal parallax: sunlight enters from upper-left and slants toward lower-right
        parallax = -0.09 if self.is_top else 0.09

        # Caustic Beam 1: primary broad cathedral sunbeam drifting slowly on 43s cycle
        c1 = 0.50 + 0.36 * math.sin(2.0 * math.pi * t / 43.0) + parallax
        s1 = 0.085 + 0.045 * (0.5 + 0.5 * math.sin(2.0 * math.pi * t / 19.3))
        d1 = 0.048 + 0.032 * (0.5 + 0.5 * math.cos(2.0 * math.pi * t / 27.1))
        i1 = 0.46 + 0.18 * smootherstep(0.5 + 0.5 * math.sin(2.0 * math.pi * t / 31.7))

        # Caustic Beam 2: secondary counter-drifting beveled facet on 29s cycle
        c2 = 0.50 + 0.38 * math.cos(2.0 * math.pi * t / 29.0 + 0.9) - parallax * 0.75
        s2 = 0.070 + 0.040 * (0.5 + 0.5 * math.cos(2.0 * math.pi * t / 15.1))
        d2 = 0.056 + 0.028 * (0.5 + 0.5 * math.sin(2.0 * math.pi * t / 22.7))
        i2 = 0.36 + 0.16 * smootherstep(0.5 + 0.5 * math.cos(2.0 * math.pi * t / 24.3))

        # Warm obsidian-sandstone architectural shadow floor (never dead pitch black)
        shadow_breath = 0.85 + 0.15 * math.sin(2.0 * math.pi * t / 37.0)
        base_r = 0.11 * shadow_breath
        base_g = 0.068 * shadow_breath
        base_b = 0.048 * shadow_breath

        raw = []
        n_minus_1 = float(max(1, self.zone_count - 1))
        for z in range(self.zone_count):
            u = z / n_minus_1
            r1, g1, b1 = self._caustic_rgb(u, c1, s1, d1, i1, invert_disp=False)
            r2, g2, b2 = self._caustic_rgb(u, c2, s2, d2, i2, invert_disp=True)

            # Soft filmic tone-mapping so crossing beams recombine smoothly into warm white
            r = 1.0 - math.exp(-(base_r + r1 + r2) * 1.15)
            g = 1.0 - math.exp(-(base_g + g1 + g2) * 1.15)
            b = 1.0 - math.exp(-(base_b + b1 + b2) * 1.15)

            # Kelvin warms inside bright solar cores, stays neutral-warm in fringes
            lum = max(r, g, b)
            kelvin = 2400.0 + 1350.0 * clamp(lum)
            h, s, v, k = rgb_to_hsbk(r, g, b, kelvin=kelvin)

            # Scale brightness to comfortable room level
            v = clamp(v * 0.82 * self.brightness, 0.06, 0.86)
            raw.append((h, clamp(s, 0.05, 0.92), v, k))

        return self.damper.smooth(raw, dt)


def main():
    standard_cli("Cathedral Prism", DESCRIPTION, StainedPrismRenderer, default_fps=20.0, fade_factor=6.0)


if __name__ == "__main__":
    main()
