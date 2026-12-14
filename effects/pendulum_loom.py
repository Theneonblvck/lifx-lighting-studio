#!/usr/bin/env python3
"""
Harmonic Pendulum Loom — Polyrhythmic Phase-Weaving Interference.

Inspired by Steve Reich's phasing minimalism and kinetic pendulum wave
sculptures. Five virtual harmonic pendulums with slightly detuned frequency
ratios (1.00 : 1.09 : 1.19 : 1.31 : 1.44) oscillate smoothly across the strip,
carrying opalescent gallery jewel tones that screen-blend optically wherever
paths cross. Over ~90 seconds the tubes smoothly dissolve from unified
in-phase breathing -> split opposing waves -> intricate braided tapestry ->
calm convergence.

Vertical choreography:
  Bottom and Top run phase-conjugate weaves (when Bottom gathers toward center,
  Top opens gracefully toward the flanks), creating an architectural hourglass
  and diamond light geometry across the wall.

Usage:
    python3 effects/pendulum_loom.py [--brightness 1.0] [--speed 1.0] [--dry-run]
"""

import math
import os
import sys
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib.lan_engine import (
    RGBZoneDamper,
    clamp,
    screen_blend_hsbk,
    smootherstep,
    standard_cli,
)

DESCRIPTION = "5 detuned harmonic pendulums phasing in & out of sync with optical crossing interference"

# Deep architectural plum-charcoal canvas
LOOM_BASE = (284.0, 0.64, 0.08, 2500)

# Five harmonic threads: (freq_ratio, phase_offset, width_zones, hsbk_color)
PENDULUMS = [
    (1.00, 0.00, 2.7, (38.0,  0.54, 0.44, 2400)),  # Warm Champagne Gold
    (1.09, 0.12, 2.5, (342.0, 0.68, 0.40, 2300)),  # Dusty Rose Quartz
    (1.19, 0.24, 2.4, (262.0, 0.62, 0.38, 3000)),  # Soft Iris Lavender
    (1.31, 0.36, 2.5, (206.0, 0.58, 0.38, 4200)),  # Glacial Cerulean Glass
    (1.44, 0.48, 2.6, (26.0,  0.46, 0.42, 2600)),  # Pale Peach Alabaster
]


class PendulumLoomRenderer:
    def __init__(self, zone_count: int, role: str, fixture_index: int, brightness: float, speed: float):
        self.zone_count = max(1, zone_count)
        self.role = role
        self.is_top = role == "top"
        self.brightness = clamp(brightness, 0.15, 2.0)
        self.speed = clamp(speed, 0.2, 3.0)
        self.damper = RGBZoneDamper(self.zone_count, tau=0.18)

    def render_hsbk(self, elapsed: float, dt: float, sim_dt: Optional[float] = None) -> list:
        if dt <= 0.0 and self.damper.prev_hsbk is not None:
            return self.damper.smooth(self.damper.prev_hsbk, dt)
        # Base oscillation period ~16.5s so detuned ratios complete rich phase patterns smoothly
        t = elapsed * self.speed
        base_omega = (2.0 * math.pi) / 16.5

        # Gentle macro breathing across the loom canvas
        canvas_breath = 0.85 + 0.15 * math.sin(2.0 * math.pi * t / 21.0)
        base_col = (LOOM_BASE[0], LOOM_BASE[1], LOOM_BASE[2] * canvas_breath, LOOM_BASE[3])

        # Precompute pendulum bead positions & soft velocity-aware luminance
        beads = []
        n_minus_1 = float(max(1, self.zone_count - 1))
        for idx, (ratio, phi, sigma, col) in enumerate(PENDULUMS):
            theta = base_omega * ratio * t + phi * 2.0 * math.pi
            if self.is_top:
                # Phase-conjugate vertical mirror: when bottom crosses center, top arcs outward
                theta += math.pi * 0.5 + (idx % 2) * 0.35
            x_norm = 0.5 + 0.43 * math.cos(theta)
            if self.is_top:
                x_norm = 1.0 - x_norm
            center_z = x_norm * n_minus_1
            # Slight luminous bloom as a pendulum swings smoothly through center momentum
            momentum = 0.72 + 0.28 * abs(math.sin(theta))
            beads.append((center_z, sigma, momentum, col))

        raw = []
        for z in range(self.zone_count):
            acc = base_col
            for center_z, sigma, momentum, col in beads:
                dist = abs(z - center_z)
                if dist <= sigma * 3.1:
                    g = math.exp(-0.5 * (dist / sigma) ** 2)
                    weight = smootherstep(g) * momentum * 0.68
                    if weight > 0.004:
                        acc = screen_blend_hsbk(acc, col, weight)

            h, s, b, k = acc
            # Soft compression keeps multi-pendulum crossing convergences silky and luminous
            b_shaped = clamp((1.0 - math.exp(-b * 1.65)) * 0.72 * self.brightness, 0.07, 0.86)
            raw.append((h, clamp(s, 0.12, 0.90), b_shaped, k))

        return self.damper.smooth(raw, dt)


def main():
    standard_cli("Harmonic Pendulum Loom", DESCRIPTION, PendulumLoomRenderer, default_fps=20.0, fade_factor=5.4)


if __name__ == "__main__":
    main()
