#!/usr/bin/env python3
"""
Boreal Curtain — Domain-Warped Polar Aurora with Vertical Altitude Stratification.

Models high-latitude northern lights as a continuous, domain-warped magnetic
curtain folding smoothly across both strips:
  - Bottom tube renders the lower emission altitude (~100 km, 557.7 nm atomic
    oxygen): arctic slate-teal -> luminous emerald -> pale mint drapery folds.
  - Top tube renders the upper coronal altitude (~250 km, 630.0 nm oxygen):
    twilight indigo -> royal aurora violet -> crimson-magenta tips, sharing the
    same horizontal ray columns with realistic atmospheric shear lag.

Where the curtain mathematically folds edge-on (high domain compression), vertical
light rays brighten smoothly across both tubes in sync.

Usage:
    python3 effects/aurora_curtain.py [--brightness 1.0] [--speed 1.0] [--dry-run]
"""

import math
import os
import sys
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib.lan_engine import (
    ZoneDamper,
    clamp,
    interp_hsbk,
    sample_palette,
    smootherstep,
    standard_cli,
)

DESCRIPTION = "Domain-warped boreal aurora folds stratified emerald (bottom) -> violet/rose corona (top)"

# Lower altitude emission (Bottom tube): 557.7nm oxygen emerald-teal curtain
LOWER_AURORA = [
    (204.0, 0.88, 0.10, 4200),  # Arctic Night Slate
    (178.0, 0.88, 0.21, 4500),  # Glacial Teal Veil
    (152.0, 0.86, 0.36, 4800),  # Boreal Emerald Ribbon
    (138.0, 0.74, 0.49, 5100),  # Luminous Green Ray
    (126.0, 0.48, 0.58, 5500),  # Pale Mint Fold Crest
]

# Upper coronal emission (Top tube): 630.0nm high-altitude violet-crimson curtain
UPPER_AURORA = [
    (242.0, 0.90, 0.09, 3600),  # Polar Midnight Indigo
    (266.0, 0.86, 0.19, 3400),  # Sub-Arctic Violet
    (292.0, 0.82, 0.32, 3100),  # Coronal Amethyst
    (318.0, 0.76, 0.43, 2800),  # High-Altitude Aurora Magenta
    (338.0, 0.62, 0.50, 2600),  # Crimson-Rose Corona Tip
]


class AuroraCurtainRenderer:
    def __init__(self, zone_count: int, role: str, fixture_index: int, brightness: float, speed: float):
        self.zone_count = max(1, zone_count)
        self.role = role
        self.is_top = role == "top"
        self.brightness = clamp(brightness, 0.15, 2.0)
        self.speed = clamp(speed, 0.2, 3.0)
        self.damper = ZoneDamper(self.zone_count, tau=0.20)

    def _curtain_field(self, u: float, t: float):
        """Evaluate domain-warped curtain density and optical fold compression."""
        # Two-octave smooth domain warp simulating swaying geomagnetic sheets
        w1 = 0.20 * math.sin(2.0 * math.pi * (u * 0.95 - t / 37.0))
        w2 = 0.11 * math.cos(2.0 * math.pi * (u * 1.85 + t / 23.0 + 0.27))
        uw = u + w1 + w2

        # Derivative duw/du measures optical fold compression:
        # where duw/du is small, the curtain folds edge-on -> bright vertical pillar!
        duw = (
            1.0
            + 0.20 * 2.0 * math.pi * 0.95 * math.cos(2.0 * math.pi * (u * 0.95 - t / 37.0))
            - 0.11 * 2.0 * math.pi * 1.85 * math.sin(2.0 * math.pi * (u * 1.85 + t / 23.0 + 0.27))
        )
        fold_focus = clamp(1.0 / (0.65 + abs(duw)), 0.0, 1.0)

        # Primary and secondary vertical drapery ribbons along the warped sheet
        ray_a = 0.5 + 0.5 * math.sin(2.0 * math.pi * (uw * 1.75 - t / 29.0))
        ray_b = 0.5 + 0.5 * math.cos(2.0 * math.pi * (uw * 2.65 + t / 41.0 + 0.41))
        curtain = 0.52 * (ray_a ** 1.7) + 0.30 * (ray_b ** 2.1) + 0.28 * (fold_focus ** 1.4)
        return clamp(curtain, 0.0, 1.0), fold_focus

    def render_hsbk(self, elapsed: float, dt: float, sim_dt: Optional[float] = None) -> list:
        if dt <= 0.0 and self.damper.prev is not None:
            return self.damper.smooth(self.damper.prev, dt)
        t_shared = elapsed * self.speed
        # Upper corona trails lower curtain continuously in time and shears subtly in space
        t_alt = t_shared - (1.7 if self.is_top else 0.0)
        spatial_shear = 0.065 if self.is_top else 0.0

        # Slow geomagnetic substorm breath (incommensurate periods 61s & 23.7s)
        substorm = (
            0.55
            + 0.27 * math.sin(2.0 * math.pi * t_shared / 61.0)
            + 0.18 * math.sin(2.0 * math.pi * t_shared / 23.7 + 1.1)
        )
        substorm = smootherstep(clamp(substorm))

        raw = []
        n_minus_1 = float(max(1, self.zone_count - 1))
        for z in range(self.zone_count):
            u = clamp(z / n_minus_1 + spatial_shear, 0.0, 1.0)
            density, fold = self._curtain_field(u, t_alt)

            # Substorm surge lifts both height and luminous intensity of the folds
            energy = clamp(density * (0.72 + 0.40 * substorm))

            if self.is_top:
                upper_col = sample_palette(UPPER_AURORA, energy)
                # On intense emerald surges, a subtle hint of lower green bleeds into the top base
                emerald_bleed = clamp((energy - 0.58) * 1.5) * substorm * 0.28
                if emerald_bleed > 0.01:
                    lower_hint = sample_palette(LOWER_AURORA, clamp(energy * 0.9))
                    col = interp_hsbk(upper_col, lower_hint, emerald_bleed, ease=True)
                else:
                    col = upper_col
            else:
                lower_col = sample_palette(LOWER_AURORA, energy)
                # Subtle twilight violet undertone in the darkest troughs between emerald rays
                trough_violet = clamp((0.26 - energy) * 2.2) * 0.30
                if trough_violet > 0.01:
                    col = interp_hsbk(lower_col, UPPER_AURORA[1], trough_violet, ease=True)
                else:
                    col = lower_col

            h, s, b, k = col
            # Brightest edge-on drapery folds glow softly crisper
            b = clamp((b + 0.05 * fold * substorm) * self.brightness, 0.05, 0.88)
            raw.append((h, s, b, k))

        return self.damper.smooth(raw, dt)


def main():
    standard_cli("Boreal Curtain", DESCRIPTION, AuroraCurtainRenderer, default_fps=20.0, fade_factor=6.0)


if __name__ == "__main__":
    main()
