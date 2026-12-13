"""
Afterglow — late-night sensual ambience for LIFX LightLines.

Deep, low-brightness color that breathes on layered incommensurate sine
periods (never exactly repeats), a slow hue wave traveling along the strip,
per-zone shimmer, and occasional soft swells that roll outward from a random
origin. Smooth, but alive. No audio input — self-animated.

The two strips run independent timelines (random phase offsets), so they
breathe out of sync like two people in the same room.

Usage:
    python3 effects/afterglow.py [variant]

Variants:
    afterglow    (default) rose-crimson melting into warm amber embers
    velvet       wine, magenta, violet — sultry and heavier
    candlelight  warm low-sat flame drift, subtle flicker
    noir         deep blue-violet with rose undertones — cool and smoky
"""

from lifxlan import MultiZoneLight
import threading, time, random, math, sys

LIGHTS = [
    ("d0:73:d5:78:07:08", "10.0.0.117"),
    ("d0:73:d5:77:e6:1e", "10.0.0.179"),
]
ZONES = 24
TICK = 0.09
FADE_MS = 220   # per-frame firmware fade; overlapping fades > tick = continuous motion

PALETTES = {
    # hue_a → hue_b is the drift span (wraps through red where needed).
    # hue_span: how much of that span is visible across the strip at once —
    # small = one rich hue slowly drifting; large = visible gradient.
    # desat: how much bright moments pull toward white (0 = stay saturated).
    "afterglow": dict(hue_a=62200, hue_b=6200,  sat_lo=46000, sat_hi=55000,
                      bri_lo=2800, bri_hi=8500, kelvin=2200,
                      breath=(14.0, 8.7),  wave_period=52.0, swell_gain=0.35,
                      hue_span=0.22, desat=0.35),
    "velvet":    dict(hue_a=61500, hue_b=49000, sat_lo=59000, sat_hi=64500,
                      bri_lo=1600, bri_hi=5200, kelvin=2500,
                      breath=(16.0, 9.4),  wave_period=75.0, swell_gain=0.20,
                      hue_span=0.10, desat=0.05),
    "candlelight": dict(hue_a=5800, hue_b=4200, sat_lo=32000, sat_hi=41000,
                      bri_lo=3200, bri_hi=8000, kelvin=1900,
                      breath=(9.5, 5.9),   wave_period=34.0, swell_gain=0.25,
                      hue_span=0.30, desat=0.45),
    "noir":      dict(hue_a=49500, hue_b=61500, sat_lo=52000, sat_hi=60000,
                      bri_lo=2000, bri_hi=6500, kelvin=2700,
                      breath=(18.0, 11.3), wave_period=80.0, swell_gain=0.28,
                      hue_span=0.15, desat=0.15),
    # Overnight chill-out: smoky teal → indigo → violet. arc_hours makes the
    # whole mood sink over the night — dimmer, slower, biased toward the deep
    # (violet) end of the span — then hold at the floor until stopped.
    "lowtide":   dict(hue_a=31500, hue_b=50500, sat_lo=52000, sat_hi=60000,
                      bri_lo=2400, bri_hi=7500, kelvin=2700,
                      breath=(17.0, 10.7), wave_period=90.0, swell_gain=0.25,
                      hue_span=0.14, desat=0.15, arc_hours=5.0),
}


def hue_lerp(a, b, t):
    """Interpolate hue along the shortest path around the color wheel."""
    d = (b - a) % 65536
    if d > 32768:
        d -= 65536
    return int((a + d * t) % 65536)


def clamp(x, lo=0.0, hi=1.0):
    return max(lo, min(hi, x))


class Swell:
    """A soft brightness surge rolling outward from a random origin."""

    def __init__(self, gain):
        self.origin = random.uniform(0, ZONES - 1)
        self.duration = random.uniform(5.0, 9.0)
        self.elapsed = 0.0
        self.gain = gain * random.uniform(0.6, 1.0)
        self.width = random.uniform(4.0, 8.0)
        self.speed = (ZONES / self.duration) * random.choice((1, -1)) * random.uniform(0.4, 0.8)

    def advance(self, dt):
        self.elapsed += dt

    def done(self):
        return self.elapsed >= self.duration

    def boost(self, i):
        t = self.elapsed / self.duration
        envelope = math.sin(math.pi * t) ** 2
        center = self.origin + self.speed * self.elapsed
        spatial = math.exp(-((i - center) / self.width) ** 2)
        return self.gain * envelope * spatial


def run_light(mac_ip, palette, stop_event):
    light = MultiZoneLight(*mac_ip)  # own socket per thread
    p = palette
    t1, t2 = p["breath"]
    phase = random.uniform(0, 60.0)      # independent timeline per strip
    shimmer = [0.0] * ZONES
    swell = None
    t0 = time.monotonic()

    while not stop_event.is_set():
        t = time.monotonic() - t0 + phase

        # Overnight arc: 0 → 1 over arc_hours (0 forever if unset), then hold.
        # Deepens hue bias, dims brightness, and slows the breath as it grows.
        arc = 0.0
        if p.get("arc_hours"):
            arc = clamp((time.monotonic() - t0) / (p["arc_hours"] * 3600.0))
        slow = 1.0 + 0.5 * arc

        # Layered breath — two incommensurate periods so it never loops exactly
        breath = 0.5 + 0.30 * math.sin(2 * math.pi * t / (t1 * slow)) \
                     + 0.18 * math.sin(2 * math.pi * t / (t2 * slow) + 1.7)
        breath = clamp(breath)

        if swell is not None:
            swell.advance(TICK)
            if swell.done():
                swell = None
        elif random.random() < TICK / 28.0:  # a swell roughly every ~30s
            swell = Swell(p["swell_gain"])

        # Whole-strip hue drifts slowly through the span; only a narrow
        # window of it shows across zones at any moment (keeps one mood).
        drift = 0.5 + 0.5 * math.sin(2 * math.pi * t / p["wave_period"])

        zones = []
        for i in range(ZONES):
            spatial = p["hue_span"] * math.sin(2 * math.pi * (i / (ZONES - 1))
                                               - 2 * math.pi * t / (p["wave_period"] * 0.6))
            # arc pulls the drift window toward the deep (hue_b) end of the span
            hue = hue_lerp(p["hue_a"], p["hue_b"], clamp(drift + spatial + 0.35 * arc))

            # Per-zone shimmer: bounded random walk, gently pulled back to 0
            shimmer[i] = clamp(shimmer[i] * 0.99 + random.uniform(-1, 1) * 0.002,
                               -0.02, 0.02)

            level = clamp(breath + shimmer[i] + (swell.boost(i) if swell else 0.0))
            # Gamma keeps the lows properly dim; swells still bloom.
            # The arc sinks the whole brightness range to ~45% by morning.
            dim = 1.0 - 0.55 * arc
            bri = (p["bri_lo"] + (p["bri_hi"] - p["bri_lo"]) * level ** 1.4) * dim
            # Brighter moments desaturate toward a glow only as much as the
            # palette allows (velvet/noir stay saturated)
            sat = p["sat_hi"] - (p["sat_hi"] - p["sat_lo"]) * level * p["desat"]
            zones.append((hue, int(sat), int(bri), p["kelvin"]))

        try:
            light.set_zone_colors(zones, FADE_MS, rapid=True)
        except Exception:
            pass  # tolerate occasional UDP drops

        time.sleep(TICK)


if __name__ == "__main__":
    variant = sys.argv[1] if len(sys.argv) > 1 else "afterglow"
    if variant not in PALETTES:
        sys.exit(f"Unknown variant '{variant}'. Choose from: {', '.join(PALETTES)}")
    palette = PALETTES[variant]

    stop = threading.Event()
    threads = [threading.Thread(target=run_light, args=(mac_ip, palette, stop), daemon=True)
               for mac_ip in LIGHTS]

    print(f"Afterglow [{variant}] running — Ctrl+C to stop")
    for th in threads:
        th.start()
        time.sleep(0.15)  # stagger startup

    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\nStopping...")
        stop.set()
        for th in threads:
            th.join(timeout=2)
        # Rest state: dim warm base
        rest = (palette["hue_a"], palette["sat_lo"], palette["bri_lo"], palette["kelvin"])
        for mac, ip in LIGHTS:
            MultiZoneLight(mac, ip).set_zone_colors([rest] * ZONES, 1500, rapid=False)
        print("Done.")
