"""
Mellow morning audio-responsive effect.
Each thread owns its own MultiZoneLight instance (separate socket).
"""

from lifxlan import MultiZoneLight
import threading, time, random, math
import numpy as np
import sounddevice as sd

LIGHTS = [
    ("d0:73:d5:78:07:08", "10.0.0.117"),
    ("d0:73:d5:77:e6:1e", "10.0.0.179"),
]
ZONES = 24

AUDIO_DEVICE  = 5       # BoomAudio
SAMPLE_RATE   = 44100
BLOCK_SIZE    = 1024
SMOOTH_ATTACK = 0.02    # slow rise
SMOOTH_DECAY  = 0.004   # very slow fall

# Neutral morning: dim warm white → soft natural → cool daylight
PALETTE = [
    (6500,  12000, 10000, 2400),   # dim warm white
    (7000,   8000, 18000, 2800),   # soft warm neutral
    (7500,   5000, 28000, 3200),   # natural white
    (8000,   3000, 38000, 3800),   # clean neutral
    (8500,   1500, 48000, 4500),   # soft daylight
    (9000,    500, 56000, 5500),   # cool natural light
]

# ── Frequency bands ───────────────────────────────────────────────────────────
# Spectral centroid maps 20–8000 Hz log-scale → palette position 0.0–1.0
# Transient in bass band (60–200 Hz) triggers an origin re-seed
RESEED_FREQ_LO   = 60
RESEED_FREQ_HI   = 200
RESEED_THRESHOLD = 0.55
RESEED_COOLDOWN  = 3.0
FREQ_MIN_LOG     = math.log(20)
FREQ_MAX_LOG     = math.log(8000)

_level        = 0.0
_color_seed   = 0.0    # 0.0–1.0 palette position driven by spectral centroid
_lock         = threading.Lock()
_reseed_gen   = 0
_last_reseed  = 0.0
_band_smooth  = 0.0
_cent_smooth  = 0.15   # starting centroid

def audio_callback(indata, frames, time_info, status):
    global _level, _band_smooth, _last_reseed, _reseed_gen, _color_seed, _cent_smooth
    signal = indata[:, 0]
    rms    = float(np.sqrt(np.mean(signal ** 2)))
    rms    = min(rms * 12, 1.0)

    fft   = np.abs(np.fft.rfft(signal * np.hanning(len(signal))))
    freqs = np.fft.rfftfreq(len(signal), 1.0 / SAMPLE_RATE)

    # Spectral centroid → palette color seed
    total = float(np.sum(fft)) + 1e-9
    centroid = float(np.sum(freqs * fft)) / total
    centroid = max(20.0, min(8000.0, centroid))
    norm_c   = (math.log(centroid) - FREQ_MIN_LOG) / (FREQ_MAX_LOG - FREQ_MIN_LOG)
    # Smooth centroid slowly so color drifts rather than jumps
    _cent_smooth += 0.03 * (norm_c - _cent_smooth)

    # Bass band transient → origin re-seed
    band    = fft[(freqs >= RESEED_FREQ_LO) & (freqs <= RESEED_FREQ_HI)]
    energy  = float(np.mean(band)) / (np.mean(fft) + 1e-9)
    energy  = min(energy / 6.0, 1.0)
    prev_b  = _band_smooth
    _band_smooth += 0.25 * (energy - _band_smooth)

    now = time.time()
    if (_band_smooth - prev_b > 0.08 and _band_smooth > RESEED_THRESHOLD
            and now - _last_reseed > RESEED_COOLDOWN):
        _last_reseed = now
        _reseed_gen += 1

    with _lock:
        prev   = _level
        _level = prev + (SMOOTH_ATTACK if rms > prev else SMOOTH_DECAY) * (rms - prev)
        _color_seed = _cent_smooth

def get_level():
    with _lock:
        return _level, _color_seed

def lerp_f(a, b, t):
    return a + (b - a) * t

def lerp(a, b, t):
    return int(lerp_f(a, b, t))

def palette_color(t):
    t   = max(0.0, min(1.0, t))
    idx = t * (len(PALETTE) - 1)
    lo  = int(idx)
    hi  = min(lo + 1, len(PALETTE) - 1)
    f   = idx - lo
    return tuple(lerp(PALETTE[lo][i], PALETTE[hi][i], f) for i in range(4))

# ── Waveform modulation functions ─────────────────────────────────────────────
# Each takes progress p (0→1) and returns a shaped value (may exceed 0–1 for overshoot)

def _ease(p):
    # Smooth cubic ease-in-out
    return p * p * (3.0 - 2.0 * p)

def _spring(p):
    # Overshoot and oscillate to rest — damped sinusoid
    decay = math.exp(-p * 5.5)
    return 1.0 - decay * math.cos(p * math.pi * 4.2)

def _bounce(p):
    # Bouncing ball — series of diminishing parabolas on decay
    q = 1.0 - p
    if q < 1 / 2.75:
        return 1.0 - 7.5625 * q * q
    elif q < 2 / 2.75:
        q -= 1.5 / 2.75
        return 1.0 - (7.5625 * q * q + 0.75)
    elif q < 2.5 / 2.75:
        q -= 2.25 / 2.75
        return 1.0 - (7.5625 * q * q + 0.9375)
    else:
        q -= 2.625 / 2.75
        return 1.0 - (7.5625 * q * q + 0.984375)

def _wobble(p):
    # Elastic sinusoidal wobble decaying to rest
    return 1.0 - math.cos(p * math.pi * 6) * (1.0 - p) ** 2.2

MOD_TYPES = [_ease, _spring, _bounce, _wobble]
MOD_NAMES = ['ease', 'spring', 'bounce', 'wobble']

TRANS_TICKS  = 60    # transition duration in ticks (~6s at 0.10s/tick)
TRIGGER_DELTA = 0.04  # minimum level change to trigger a new transition


class GlowZone:
    def __init__(self, index, origin):
        self.index    = index
        self.phase    = random.uniform(0, 2 * math.pi)
        self.speed    = random.uniform(0.0003, 0.0009)
        self.base_t   = random.uniform(0.05, 0.30)
        self.sway     = random.uniform(0.06, 0.14)
        self.level_t  = 0.0
        self.mod      = random.choice(MOD_TYPES)

        # Transition state
        self._trans_from = 0.0
        self._trans_to   = 0.0
        self._trans_p    = 1.0   # 1.0 = idle (complete)

        # Propagation delay buffer
        dist         = abs(index - origin) / (ZONES - 1)
        self._delay  = dist * 18.0
        self._buf    = [(0.0, 0.15)] * (int(self._delay) + 1)
        self._buf_i  = 0

    def color(self, level, color_seed):
        self.phase += self.speed

        self._buf[self._buf_i] = (level, color_seed)
        self._buf_i = (self._buf_i + 1) % len(self._buf)
        delayed_level, delayed_seed = self._buf[self._buf_i]

        # Trigger a new transition when level changes enough
        if abs(delayed_level - self._trans_to) > TRIGGER_DELTA:
            self._trans_from = self.level_t
            self._trans_to   = delayed_level
            self._trans_p    = 0.0

        # Advance and apply modulation curve
        if self._trans_p < 1.0:
            self._trans_p = min(1.0, self._trans_p + 1.0 / TRANS_TICKS)
            shaped        = self.mod(self._trans_p)
            self.level_t  = lerp_f(self._trans_from, self._trans_to, shaped)

        # base_t drifts toward frequency-derived color seed
        self.base_t += 0.0008 * (delayed_seed * 0.6 - self.base_t)

        t = self.base_t + self.sway * math.sin(self.phase) + self.level_t * 0.80
        return palette_color(t)


def run_light(mac, ip, stop_event):
    light    = MultiZoneLight(mac, ip)
    origin   = random.randint(0, ZONES - 1)
    zones    = [GlowZone(i, origin) for i in range(ZONES)]
    seen_gen = _reseed_gen
    print(f"  {ip} origin zone: {origin}")

    while not stop_event.is_set():
        if _reseed_gen != seen_gen:
            seen_gen = _reseed_gen
            origin   = random.randint(0, ZONES - 1)
            zones    = [GlowZone(i, origin) for i in range(ZONES)]
            print(f"  {ip} re-seed → origin {origin}")

        level, color_seed = get_level()
        colors = [z.color(level, color_seed) for z in zones]
        try:
            light.set_zone_colors(colors, 80, rapid=True)
        except Exception:
            pass
        time.sleep(0.10)


stop    = threading.Event()
threads = [
    threading.Thread(target=run_light, args=(mac, ip, stop), daemon=True)
    for mac, ip in LIGHTS
]

stream = sd.InputStream(
    device=AUDIO_DEVICE, channels=1,
    samplerate=SAMPLE_RATE, blocksize=BLOCK_SIZE,
    callback=audio_callback,
)

print("Morning effect running — Ctrl+C to stop")
stream.start()
for i, t in enumerate(threads):
    t.start()
    time.sleep(0.1)   # stagger thread starts

try:
    while True:
        time.sleep(0.5)
except KeyboardInterrupt:
    print("\nStopping...")
    stop.set()
    stream.stop()
    for t in threads:
        t.join(timeout=3)
    rest = [(7200, 42000, 18000, 2800)] * ZONES
    for mac, ip in LIGHTS:
        try:
            MultiZoneLight(mac, ip).set_zone_colors(rest, 2000, rapid=False)
        except Exception:
            pass
    print("Done.")
