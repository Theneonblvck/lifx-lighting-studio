#!/usr/bin/env python3
"""
Petrichor & Rain on Glass — Storm-Lit Droplets & Distant Cloud Veils.

Cinematic neo-noir rain-through-a-windowpane atmosphere:
  - Moody rain-washed indigo & misty storm-teal glass bed with gentle wind ripples.
  - Gravity-drifting translucent raindrop beads with asymmetric wet trails that
    catch warm streetlamp-amber bokeh as they slide across the glass.
  - Rare, soft distant sheet-cloud illuminations (slow ~2.4s smooth Gaussian sky
    swells — never harsh strobes) that roll across the upper skyline first, then
    reflect faintly onto the wet bottom sill ~0.38s later.

Vertical choreography:
  Top (upper windowpane) holds the broader storm canopy and stronger distant
  cloud swells. Bottom (wet sill) catches warmer streetlamp bokeh droplets and
  soft delayed sky reflections.

Usage:
    python3 effects/monsoon_glass.py [--brightness 1.0] [--speed 1.0] [--dry-run]
"""

import math
import os
import random
import sys
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib.lan_engine import (
    RGBZoneDamper,
    clamp,
    det_hash,
    interp_hsbk,
    sample_palette,
    smootherstep,
    standard_cli,
)

DESCRIPTION = "Rain-washed storm indigo glass with warm amber droplet bokeh & soft distant cloud swells"

RAIN_CANOPY = [
    (220.0, 0.84, 0.10, 4400),  # Midnight Storm Slate
    (212.0, 0.78, 0.16, 4800),  # Rain-Washed Indigo
    (200.0, 0.70, 0.22, 5200),  # Misty Monsoon Teal
    (208.0, 0.56, 0.28, 5600),  # Wet Glass Haze
]

# Soft atmospheric cloud veil (cool silver-blue distant sheet illumination)
CLOUD_VEIL = (212.0, 0.26, 0.58, 6200)

# Warm streetlamp bokeh refracted through gliding water beads
BOKEH_STOPS = [
    (28.0, 0.78, 0.36, 2100),   # Distant Sodium Lamp
    (36.0, 0.64, 0.48, 2350),   # Warm Streetlamp Amber
    (44.0, 0.44, 0.54, 2650),   # Wet Glass Gold Glint
]


def blend_bokeh_bridge(base_hsbk, bokeh_hsbk, u_b: float):
    """C2-continuous saturation-zero neutral bridge from cool glass canopy to warm bokeh.

    `u_b` is the normalized bridge progress in [0.0, 1.0] crossing exact sat=0.0 at pivot=0.42
    so indigo -> amber never crosses muddy green and exhibits zero RGB/bri/kelvin discontinuity.
    """
    u = clamp(u_b, 0.0, 1.0)
    ch, cs, cb, ck = base_hsbk
    bh, bs, bb, bk = bokeh_hsbk
    if u <= 0.0:
        return (ch, cs, cb, ck)

    pivot = 0.42
    mid_bri = max(cb, bb * 0.72)
    end_bri = max(mid_bri, bb)
    mid_k = 3400.0

    if u <= pivot:
        f = smootherstep(u / pivot)
        return (
            ch,
            cs * (1.0 - f),
            cb + (mid_bri - cb) * f,
            ck + (mid_k - ck) * f,
        )

    f = smootherstep((u - pivot) / (1.0 - pivot))
    return (
        bh,
        bs * f,
        mid_bri + (end_bri - mid_bri) * f,
        mid_k + (bk - mid_k) * f,
    )


class RainBead:
    """A single translucent raindrop gliding along the strip with a trailing wet wake."""

    def __init__(self, zone_count: int, rng: random.Random, is_top: bool):
        self.zone_count = zone_count
        self.rng = rng
        self.is_top = is_top
        self._respawn(initial=True)

    def _respawn(self, initial: bool = False):
        self.direction = 1.0 if self.rng.random() < 0.68 else -1.0
        self.speed = self.rng.uniform(0.9, 2.2)
        self.pos = self.rng.uniform(0.0, self.zone_count - 1.0) if initial else (
            -2.0 if self.direction > 0 else self.zone_count + 1.0
        )
        self.life = self.rng.uniform(5.5, 11.5)
        self.age = self.rng.uniform(0.0, self.life) if initial else 0.0
        self.tone = self.rng.uniform(0.1, 1.0)
        self.intensity = self.rng.uniform(0.45, 0.85) * (0.75 if self.is_top else 1.05)

    def step(self, dt: float):
        self.age += dt
        # Subtle stick-slip speed modulation like real water beads on glass
        slip = 0.65 + 0.35 * math.sin(self.age * 2.4 + self.tone * 6.0)
        self.pos += self.direction * self.speed * slip * dt
        if self.age >= self.life or self.pos < -4.0 or self.pos > self.zone_count + 3.0:
            self._respawn(initial=False)

    def contribution(self, z: int):
        u = clamp(self.age / self.life)
        env = math.sin(math.pi * u) ** 1.5
        if env < 0.01:
            return 0.0
        # Asymmetric bead profile: crisp leading edge, soft trailing tail
        delta = (z - self.pos) * self.direction
        if delta > 0.0:
            # Ahead of droplet (tight front meniscus)
            spatial = math.exp(-0.5 * (delta / 0.85) ** 2)
        else:
            # Wet streak behind droplet (longer fading trail)
            spatial = math.exp(-0.5 * (delta / 2.15) ** 2)
        return env * spatial * self.intensity


class MonsoonGlassRenderer:
    def __init__(self, zone_count: int, role: str, fixture_index: int, brightness: float, speed: float):
        self.zone_count = max(1, zone_count)
        self.role = role
        self.is_top = role == "top"
        self.brightness = clamp(brightness, 0.15, 2.0)
        self.speed = clamp(speed, 0.2, 3.0)
        rng = random.Random(6611 if self.is_top else 9913)
        bead_count = 3 if self.is_top else 4
        self.beads = [RainBead(self.zone_count, rng, self.is_top) for _ in range(bead_count)]
        self.damper = RGBZoneDamper(self.zone_count, tau=0.18)

    def _distant_cloud_swell(self, t_shared: float):
        """Rare, silky atmospheric sheet-cloud glow (never a harsh strobe)."""
        # Wet bottom sill reflects upper sky swell ~0.38s later continuously from t = 0
        t_eff = t_shared - (0.0 if self.is_top else 0.38)
        slot_period = 21.5
        coord = t_eff / slot_period
        slot = int(math.floor(coord))
        phase = coord - slot
        # Only ~65% of slots carry a distant cloud swell; duration ~2.8s
        if det_hash(409, slot, 19) > 0.65:
            return None
        duty = 0.14  # ~3.0s gentle swell inside 21.5s slot
        if phase >= duty:
            return None
        age = phase / duty
        # Soft double-crested atmospheric cloud swell
        env = (math.sin(math.pi * age) ** 2.0) * (0.72 + 0.28 * math.sin(math.pi * age * 2.0) ** 2)
        gain = env * (0.78 if self.is_top else 0.44)
        center_z = (0.18 + 0.64 * det_hash(419, slot, 37)) * (self.zone_count - 1)
        sigma = 3.8 + 2.8 * math.sin(math.pi * age)
        return center_z, sigma, gain

    def render_hsbk(self, elapsed: float, dt: float, sim_dt: Optional[float] = None) -> list:
        if dt <= 0.0 and self.damper.prev_hsbk is not None:
            return self.damper.smooth(self.damper.prev_hsbk, dt)
        t = elapsed * self.speed
        dt_eff = (dt * self.speed) if sim_dt is None else sim_dt

        if dt > 0.0 and dt_eff > 0.0:
            for b in self.beads:
                b.step(dt_eff)

        cloud = self._distant_cloud_swell(t)
        raw = []
        raw_append = raw.append
        n_minus_1 = float(max(1, self.zone_count - 1))
        two_pi = 2.0 * math.pi
        cos_fn = math.cos
        sin_fn = math.sin
        exp_fn = math.exp
        top_phase = 0.22 if self.is_top else 0.0
        t_33 = t / 33.0
        t_185 = t / 18.5
        bri_scale = self.brightness
        inv_front_sq = -0.5 / (0.85 * 0.85)
        inv_back_sq = -0.5 / (2.15 * 2.15)

        active_beads = []
        for b in self.beads:
            u_b_age = b.age / b.life
            if u_b_age < 0.0:
                u_b_age = 0.0
            elif u_b_age > 1.0:
                u_b_age = 1.0
            env = sin_fn(math.pi * u_b_age) ** 1.5
            if env >= 0.01:
                active_beads.append((b.pos, b.direction, env * b.intensity, sample_palette(BOKEH_STOPS, b.tone)))

        for z in range(self.zone_count):
            u = z / n_minus_1
            # Slow wind-blown rain curtain across wet glass
            w1 = 0.5 + 0.5 * cos_fn(two_pi * (u * 1.15 - t_33 + top_phase))
            w2 = 0.5 + 0.5 * sin_fn(two_pi * (u * 2.1 + t_185))
            bed_t = 0.18 + 0.52 * w1 + 0.26 * w2
            col = sample_palette(RAIN_CANOPY, bed_t)

            # Layer 2: Warm streetlamp bokeh droplets refracted through glass
            # Blend via a clean desaturated white/silver bridge so indigo -> amber never turns muddy green
            max_bead_w = 0.0
            best_bokeh = None
            for b_pos, b_dir, b_amp, b_col in active_beads:
                delta = (z - b_pos) * b_dir
                if delta > 0.0:
                    w = b_amp * exp_fn(delta * delta * inv_front_sq)
                else:
                    w = b_amp * exp_fn(delta * delta * inv_back_sq)
                if w > max_bead_w:
                    max_bead_w = w
                    best_bokeh = b_col
            if best_bokeh is not None and max_bead_w > 1e-4:
                u_b = max_bead_w * 0.92
                if u_b > 1.0:
                    u_b = 1.0
                col = blend_bokeh_bridge(col, best_bokeh, u_b)

            # Layer 3: Soft distant sheet-cloud horizon veil
            if cloud is not None:
                c_z, c_sig, c_gain = cloud
                d = abs(z - c_z)
                if d <= c_sig * 3.0:
                    spatial = exp_fn(-0.5 * (d / c_sig) ** 2)
                    cw = c_gain * spatial * 0.72
                    if cw > 1.0:
                        cw = 1.0
                    if cw > 0.008:
                        col = interp_hsbk(col, CLOUD_VEIL, cw, ease=True)

            h, s, b_val, k = col
            b_val = b_val * bri_scale
            if b_val < 0.05:
                b_val = 0.05
            elif b_val > 0.86:
                b_val = 0.86
            raw_append((h, s, b_val, k))

        return self.damper.smooth(raw, dt)


def main():
    standard_cli("Petrichor & Rain on Glass", DESCRIPTION, MonsoonGlassRenderer, default_fps=20.0, fade_factor=5.0)


if __name__ == "__main__":
    main()
