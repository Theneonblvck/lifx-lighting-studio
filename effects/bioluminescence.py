#!/usr/bin/env python3
"""
Abyssal Bioluminescence — Autonomous Swimmers & Phosphorescent Decay Field.

Unlike sine-wave gradients, this preset simulates a continuous 1D phosphor
persistence buffer fed by 3 autonomous drifting organisms. Each swimmer glides
smoothly through deep pelagic darkness, occasionally flaring on gentle currents
to leave luminous electric-teal and seafoam-aqua wakes that slowly cool through
cerulean back into abyssal midnight indigo.

Vertical choreography:
  Bottom (abyssal trench) runs slightly deeper ultramarine with denser slow wakes.
  Top (twilight pelagic zone) catches faint mirrored wake echoes ~1.5s later as
  if light refracts upward through dark water.

Usage:
    python3 effects/bioluminescence.py [--brightness 1.0] [--speed 1.0] [--dry-run]
"""

import math
import os
import random
import sys
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib.lan_engine import (
    ZoneDamper,
    clamp,
    det_hash,
    interp_hsbk,
    sample_palette,
    smootherstep,
    standard_cli,
)

DESCRIPTION = "Deep pelagic darkness with autonomous bioluminescent swimmers & decaying phosphor trails"

# Phosphor cooling curve: 0.0 = abyssal midnight -> 1.0 = electric dinoflagellate core
PHOSPHOR_STOPS = [
    (226.0, 0.92, 0.07, 3600),  # Abyssal Trench Navy
    (214.0, 0.90, 0.14, 4000),  # Deep Pelagic Ultramarine
    (200.0, 0.88, 0.25, 4500),  # Luminous Cerulean Wake
    (184.0, 0.80, 0.42, 5200),  # Electric Dinoflagellate Teal
    (168.0, 0.56, 0.58, 6000),  # Seafoam Bioluminescent Core
]


class Swimmer:
    """Autonomous sub-zone organism with smooth wander and current-triggered surges."""

    def __init__(self, zone_count: int, seed: int, idx: int):
        rng = random.Random(seed + idx * 97)
        self.zone_count = zone_count
        self.pos = rng.uniform(2.0, zone_count - 3.0)
        self.vel = rng.choice((-1.0, 1.0)) * rng.uniform(0.55, 1.35)
        self.phase = rng.uniform(0.0, 6.283)
        self.flare_period = rng.uniform(9.5, 17.5)
        self.sigma = rng.uniform(1.1, 1.9)
        self.base_speed = rng.uniform(0.65, 1.55)
        self.salt = seed + idx * 31

    def step(self, t: float, dt: float):
        # Smooth organic steering force from incommensurate trig drift
        steer = (
            0.55 * math.sin(t * 0.37 + self.phase)
            + 0.35 * math.cos(t * 0.61 + self.salt * 0.1)
        )
        # Soft boundary repulsion near strip ends so swimmers arc gracefully back
        margin = 2.6
        if self.pos < margin:
            steer += (margin - self.pos) * 0.9
        elif self.pos > (self.zone_count - 1 - margin):
            steer -= (self.pos - (self.zone_count - 1 - margin)) * 0.9

        self.vel += steer * dt * 1.4
        max_v = self.base_speed * 2.1
        self.vel = clamp(self.vel, -max_v, max_v)
        self.pos = clamp(self.pos + self.vel * dt, 0.4, self.zone_count - 1.4)

        # Gentle flare envelope (bioluminescence intensifies smoothly during glide bursts)
        wave = 0.5 + 0.5 * math.sin(2.0 * math.pi * t / self.flare_period + self.phase)
        speed_boost = clamp(abs(self.vel) / max(0.2, self.base_speed), 0.25, 1.35)
        energy = (0.28 + 0.72 * (wave ** 2.1)) * (0.65 + 0.35 * speed_boost)
        return self.pos, self.sigma, energy


class BioluminescenceRenderer:
    def __init__(self, zone_count: int, role: str, fixture_index: int, brightness: float, speed: float):
        self.zone_count = max(1, zone_count)
        self.role = role
        self.brightness = clamp(brightness, 0.15, 2.0)
        self.speed = clamp(speed, 0.2, 3.0)
        self.is_top = role == "top"
        seed = 8101 if self.is_top else 4201
        self.swimmers = [Swimmer(self.zone_count, seed, i) for i in range(3)]
        # Continuous 1D phosphor field in [0, 1]
        self.phosphor = [0.06] * self.zone_count
        self.damper = ZoneDamper(self.zone_count, tau=0.16)

    def render_hsbk(self, elapsed: float, dt: float, sim_dt: Optional[float] = None) -> list:
        if dt <= 0.0 and self.damper.prev is not None:
            return self.damper.smooth(self.damper.prev, dt)
        t = elapsed * self.speed
        dt_eff = (dt * self.speed) if sim_dt is None else sim_dt

        if dt > 0.0 and dt_eff > 0.0:
            # Exponential phosphor trail decay (longer lingering glow in the deep trench)
            decay_tau = 3.2 if self.is_top else 4.1
            decay = math.exp(-dt_eff / decay_tau)
            for z in range(self.zone_count):
                self.phosphor[z] *= decay

            # Deposit swimmer wakes with smooth asymptotic excitation (no hard clamp corner at 1.0)
            entry_gain = smootherstep(clamp(elapsed / 1.5))
            for sw in self.swimmers:
                pos, sigma, energy = sw.step(t, dt_eff)
                dep_rate = 1.35 * dt_eff * energy * entry_gain
                for z in range(self.zone_count):
                    dist = abs(z - pos)
                    if dist <= sigma * 3.2:
                        g = math.exp(-0.5 * (dist / sigma) ** 2)
                        self.phosphor[z] = 1.0 - (1.0 - self.phosphor[z]) * math.exp(-dep_rate * g)

        # Shared cross-strip pelagic echo: slow rising/sinking bioluminescent pulse
        # visible on both strips with continuous ~1.5s vertical phase offset from t = 0
        t_echo = t - (1.5 if self.is_top else 0.0)
        slot_period = 14.3
        coord = t_echo / slot_period
        slot = int(math.floor(coord))
        phase = coord - slot
        echo_duty = 0.58
        echo_env = 0.0
        echo_center = 0.0
        if phase < echo_duty:
            age = phase / echo_duty
            echo_env = (math.sin(math.pi * age) ** 2.2) * (0.48 if self.is_top else 0.62)
            echo_center = (0.15 + 0.70 * det_hash(91, slot, 17)) * (self.zone_count - 1)

        # Gentle deep-water ambient current breath
        abyss_breath = 0.5 + 0.5 * math.sin(2.0 * math.pi * t / 27.4 + (1.3 if self.is_top else 0.0))

        raw = []
        n_minus_1 = float(max(1, self.zone_count - 1))
        for z in range(self.zone_count):
            u = z / n_minus_1
            ambient = 0.04 + 0.07 * (0.5 + 0.5 * math.cos(2.0 * math.pi * (u * 0.9 - t / 53.0))) * (0.7 + 0.3 * abyss_breath)

            echo_add = 0.0
            if echo_env > 0.005:
                d = abs(z - echo_center)
                if d < 7.5:
                    echo_add = echo_env * math.exp(-0.5 * (d / 2.6) ** 2) * 0.45

            intensity = math.tanh(1.35 * (ambient + self.phosphor[z] * 0.92 + echo_add))
            col = sample_palette(PHOSPHOR_STOPS, intensity)
            h, s, b, k = col
            if self.is_top:
                # Upper twilight water shifts very slightly cooler-blue in troughs
                h = (h + 3.0 * (1.0 - intensity)) % 360.0
            b = clamp(b * self.brightness, 0.04, 0.85)
            raw.append((h, s, b, k))

        return self.damper.smooth(raw, dt)


def main():
    standard_cli("Abyssal Bioluminescence", DESCRIPTION, BioluminescenceRenderer, default_fps=20.0, fade_factor=5.2)


if __name__ == "__main__":
    main()
