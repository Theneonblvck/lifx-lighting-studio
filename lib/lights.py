"""
LIFX LightLines controller
  LightLines #1 (T): 10.0.0.117
  LightLines #2 (B): 10.0.0.179

HSBK values:
  Hue:        0–65535  (0=red, 21845=green, 43690=blue)
  Saturation: 0–65535  (0=white, 65535=full color)
  Brightness: 0–65535
  Kelvin:     1500–9000 (only matters when saturation=0)
"""

from lifxlan import MultiZoneLight
import time, math

TOP = MultiZoneLight("d0:73:d5:78:07:08", "10.0.0.117")
BOT = MultiZoneLight("d0:73:d5:77:e6:1e", "10.0.0.179")
ZONES = 24


def hsbk(h=0, s=0, b=32768, k=3500):
    """Build an HSBK tuple. h/s/b in 0-65535, k in 1500-9000."""
    return (int(h), int(s), int(b), int(k))


def solid(light, color, duration_ms=500):
    """Set all zones to one color."""
    light.set_zone_colors([color] * ZONES, duration_ms, rapid=True)


def gradient(light, colors, duration_ms=500):
    """Spread a list of colors evenly across all zones."""
    zones = []
    n = len(colors)
    for i in range(ZONES):
        t = i / (ZONES - 1)
        idx = t * (n - 1)
        lo, hi = int(idx), min(int(idx) + 1, n - 1)
        frac = idx - lo
        c = tuple(int(colors[lo][j] * (1 - frac) + colors[hi][j] * frac) for j in range(4))
        zones.append(c)
    light.set_zone_colors(zones, duration_ms, rapid=True)


def chase(light, color_a, color_b, steps=24, delay=0.05):
    """Animate a chase pattern across zones."""
    for offset in range(steps):
        zones = [color_a if (i + offset) % 2 == 0 else color_b for i in range(ZONES)]
        light.set_zone_colors(zones, 0, rapid=True)
        time.sleep(delay)


def breathe(light, color, cycles=3, duration=2.0):
    """Fade brightness in and out."""
    steps = 40
    h, s, _, k = color
    for _ in range(cycles):
        for i in range(steps):
            b = int(32768 * (0.5 - 0.5 * math.cos(2 * math.pi * i / steps)))
            solid(light, (h, s, b, k), duration_ms=0)
            time.sleep(duration / steps)


if __name__ == "__main__":
    RED   = hsbk(h=0,     s=65535, b=40000)
    GREEN = hsbk(h=21845, s=65535, b=40000)
    BLUE  = hsbk(h=43690, s=65535, b=40000)
    WARM  = hsbk(s=0, b=40000, k=2700)

    print("Gradient: red → blue on TOP, green → blue on BOT")
    gradient(TOP, [RED, BLUE])
    gradient(BOT, [GREEN, BLUE])
    time.sleep(2)

    print("Breathe warm white")
    breathe(TOP, WARM, cycles=2)
    breathe(BOT, WARM, cycles=2)

    print("Solid warm white")
    solid(TOP, WARM)
    solid(BOT, WARM)
