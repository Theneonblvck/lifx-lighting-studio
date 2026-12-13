"""
Night sky effect: deep dark purple with soft twinkling starlight.
Runs indefinitely on both LightLines until Ctrl+C.
"""

from lifxlan import MultiZoneLight
import threading, time, random, math

LIGHTS = [
    ("d0:73:d5:78:07:08", "10.0.0.117"),
    ("d0:73:d5:77:e6:1e", "10.0.0.179"),
]
ZONES = 24

# Deep dark purple base
PURPLE_HUE  = 50500   # blue-violet
PURPLE_SAT  = 58000
PURPLE_BRI  = 2200
PURPLE_K    = 2500

# Star twinkle peak — near white with cool blue tint
STAR_HUE    = 43000
STAR_SAT    = 9000
STAR_BRI    = 38000
STAR_K      = 6800

TICK        = 0.06    # seconds per frame — slightly offset avoids UDP collision
TWINKLE_CHANCE = 0.018  # probability per zone per tick of starting a twinkle


def lerp(a, b, t):
    return int(a + (b - a) * t)


def lerp_color(c1, c2, t):
    return tuple(lerp(c1[i], c2[i], t) for i in range(4))


BASE  = (PURPLE_HUE, PURPLE_SAT, PURPLE_BRI, PURPLE_K)
STAR  = (STAR_HUE,   STAR_SAT,   STAR_BRI,   STAR_K)


class Twinkle:
    def __init__(self):
        # Each star has a random duration and phase offset
        self.duration = random.uniform(0.6, 2.2)   # seconds
        self.elapsed  = 0.0
        self.peak     = random.uniform(0.65, 1.0)  # brightness scale at peak

    def advance(self, dt):
        self.elapsed += dt

    def done(self):
        return self.elapsed >= self.duration

    def color(self):
        t = self.elapsed / self.duration
        # Soft bell curve: sin^2 mapped through peak
        intensity = math.sin(math.pi * t) ** 1.6 * self.peak
        star = (STAR_HUE, STAR_SAT, int(STAR_BRI * intensity), STAR_K)
        base_bri = int(PURPLE_BRI + (PURPLE_BRI * 0.4) * intensity)
        base = (PURPLE_HUE, PURPLE_SAT, base_bri, PURPLE_K)
        return lerp_color(base, star, intensity)


def run_light(mac_ip, stop_event):
    light = MultiZoneLight(*mac_ip)  # own socket per thread
    twinkles = [None] * ZONES
    zones = [BASE] * ZONES

    # Stagger initial twinkles so they don't all start together
    for i in range(ZONES):
        if random.random() < 0.3:
            t = Twinkle()
            t.elapsed = random.uniform(0, t.duration)
            twinkles[i] = t

    while not stop_event.is_set():
        changed = False
        for i in range(ZONES):
            if twinkles[i] is not None:
                twinkles[i].advance(TICK)
                if twinkles[i].done():
                    twinkles[i] = None
                    zones[i] = BASE
                else:
                    zones[i] = twinkles[i].color()
                changed = True
            elif random.random() < TWINKLE_CHANCE:
                twinkles[i] = Twinkle()
                changed = True

        if changed:
            try:
                light.set_zone_colors(zones, 0, rapid=True)
            except Exception:
                pass  # tolerate occasional UDP drops

        time.sleep(TICK)


stop = threading.Event()
threads = [threading.Thread(target=run_light, args=(mac_ip, stop), daemon=True)
           for mac_ip in LIGHTS]

print("Night sky running — Ctrl+C to stop")
for i, t in enumerate(threads):
    t.start()
    time.sleep(0.05)  # stagger startup

try:
    while True:
        time.sleep(0.5)
except KeyboardInterrupt:
    print("\nStopping...")
    stop.set()
    for t in threads:
        t.join(timeout=2)
    # Leave lights at dark purple rest state
    for mac, ip in LIGHTS:
        MultiZoneLight(mac, ip).set_zone_colors([BASE] * ZONES, 1500, rapid=False)
    print("Done.")
