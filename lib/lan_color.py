"""
Color, smoothing, live modifier, and optical cross-dissolve primitives (L1).

Pure Python stdlib math with fast import (<5 ms) and zero effect/network imports.
Houses the canonical static BUILTIN_PRESET_NAMES tuple so CLI fast-paths can build
a complete parser without eagerly importing all 9 effect modules.
"""

import colorsys
from dataclasses import asdict, dataclass
import math
from typing import List, Optional, Tuple

from lib.runtime_io import require_bool, require_finite_float

_hsv_to_rgb = colorsys.hsv_to_rgb
_rgb_to_hsv = colorsys.rgb_to_hsv

BUILTIN_PRESET_META = {
    "solstice": {
        "title": "Solstice",
        "category": "Warm Thermal",
        "description": "5-layer warm thermal drift with opposing convection ribbons, ember blooms & vertical buoyancy",
        "variants": ["hearth", "golden_hour", "ember_lounge", "desert_dusk"],
        "default_variant": "hearth",
        "fade_factor": 6.4,
    },
    "bioluminescence": {
        "title": "Abyssal Bioluminescence",
        "category": "Organic Ocean",
        "description": "Deep pelagic darkness with autonomous bioluminescent swimmers & decaying phosphor trails",
        "variants": [],
        "default_variant": None,
        "fade_factor": 5.2,
    },
    "aurora_curtain": {
        "title": "Boreal Curtain",
        "category": "Atmospheric",
        "description": "Domain-warped boreal aurora folds stratified emerald (bottom) -> violet/rose corona (top)",
        "variants": [],
        "default_variant": None,
        "fade_factor": 6.0,
    },
    "pendulum_loom": {
        "title": "Harmonic Pendulum Loom",
        "category": "Kinetic Phase",
        "description": "5 detuned harmonic pendulums phasing in & out of sync with optical crossing interference",
        "variants": [],
        "default_variant": None,
        "fade_factor": 5.4,
    },
    "monsoon_glass": {
        "title": "Petrichor & Rain on Glass",
        "category": "Neo-Noir Weather",
        "description": "Rain-washed storm indigo glass with warm amber droplet bokeh & soft distant cloud swells",
        "variants": [],
        "default_variant": None,
        "fade_factor": 5.0,
    },
    "stained_prism": {
        "title": "Cathedral Prism",
        "category": "Optical Caustics",
        "description": "Solar caustics with physical RGB dispersion fringes & slanted Top->Bottom light shafts",
        "variants": [],
        "default_variant": None,
        "fade_factor": 6.0,
    },
    "zen_tide": {
        "title": "Karesansui Tidal Sand",
        "category": "Architectural",
        "description": "Minimalist architectural Kelvin sculpture (1750K-5800K) with morphing raked-sand luminance ribs",
        "variants": [],
        "default_variant": None,
        "fade_factor": 6.6,
    },
    "afterglow": {
        "title": "Afterglow",
        "category": "Late-Night",
        "description": "Late-night low-luminance breathing ambience with unsynced strips, hue-span drift, swells & lowtide overnight arc",
        "variants": ["afterglow", "velvet", "candlelight", "noir", "lowtide"],
        "default_variant": "afterglow",
        "fade_factor": 5.6,
    },
    "night_sky": {
        "title": "Night Sky",
        "category": "Celestial",
        "description": "Deep twilight blue-violet sky with localized smooth twinkling starlight",
        "variants": [],
        "default_variant": None,
        "fade_factor": 4.6,
    },
}

BUILTIN_PRESET_NAMES: Tuple[str, ...] = tuple(BUILTIN_PRESET_META.keys())

VALID_MODIFIER_KEYS = frozenset((
    "brightness",
    "speed",
    "hue_shift",
    "sat_scale",
    "kelvin_offset",
    "flip_vertical",
    "mirror_horizontal",
))


# ---------------------------------------------------------------------------
# Color & Smooth Math Primitives
# ---------------------------------------------------------------------------


def clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if v < lo else (hi if v > hi else v)


def smootherstep(t: float) -> float:
    """C2-continuous quintic easing: zero 1st and 2nd derivative at endpoints."""
    u = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
    return u * u * u * (u * (u * 6.0 - 15.0) + 10.0)


def det_hash(a: int, b: int, salt: int) -> float:
    """Deterministic pseudo-random float in [0, 1)."""
    raw = math.sin(float(a * 1277 + b * 3571 + salt * 613 + 17)) * 43758.5453123
    return raw - math.floor(raw)


def shortest_hue_delta(h0: float, h1: float) -> float:
    """Signed shortest angular delta in degrees (-180, 180]."""
    d = (h1 - h0) % 360.0
    if d > 180.0:
        d -= 360.0
    return d


def interp_hsbk(c1, c2, t: float, ease: bool = True):
    """Smooth shortest-arc HSBK interpolation (hue_deg, sat_0_1, bri_0_1, kelvin)."""
    u = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
    if ease:
        u = u * u * u * (u * (u * 6.0 - 15.0) + 10.0)
    h0, s0, b0, k0 = c1
    h1, s1, b1, k1 = c2
    dh = (h1 - h0) % 360.0
    if dh > 180.0:
        dh -= 360.0
    s = s0 + (s1 - s0) * u
    b = b0 + (b1 - b0) * u
    k = k0 + (k1 - k0) * u
    return (
        (h0 + dh * u) % 360.0,
        0.0 if s < 0.0 else (1.0 if s > 1.0 else s),
        0.0 if b < 0.0 else (1.0 if b > 1.0 else b),
        1500.0 if k < 1500.0 else (9000.0 if k > 9000.0 else k),
    )


def sample_palette(stops, t: float):
    """Sample a multi-stop HSBK palette with C2-smooth interpolation."""
    u = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
    n_last = len(stops) - 1
    scaled = u * n_last
    idx = int(scaled)
    if idx >= n_last:
        return stops[n_last]
    f = scaled - idx
    f = f * f * f * (f * (f * 6.0 - 15.0) + 10.0)
    h0, s0, b0, k0 = stops[idx]
    h1, s1, b1, k1 = stops[idx + 1]
    dh = (h1 - h0) % 360.0
    if dh > 180.0:
        dh -= 360.0
    s = s0 + (s1 - s0) * f
    b = b0 + (b1 - b0) * f
    k = k0 + (k1 - k0) * f
    return (
        (h0 + dh * f) % 360.0,
        0.0 if s < 0.0 else (1.0 if s > 1.0 else s),
        0.0 if b < 0.0 else (1.0 if b > 1.0 else b),
        1500.0 if k < 1500.0 else (9000.0 if k > 9000.0 else k),
    )


def hsb_to_rgb(h_deg: float, s: float, b: float) -> Tuple[float, float, float]:
    """Convert HSB (hue 0..360, s 0..1, b 0..1) to linear-ish RGB tuple in [0, 1]."""
    sc = 0.0 if s < 0.0 else (1.0 if s > 1.0 else s)
    bc = 0.0 if b < 0.0 else (1.0 if b > 1.0 else b)
    if sc == 0.0:
        return (bc, bc, bc)
    hf = (h_deg % 360.0) / 60.0
    i = int(hf)
    f = hf - i
    p = bc * (1.0 - sc)
    q = bc * (1.0 - sc * f)
    t = bc * (1.0 - sc * (1.0 - f))
    i %= 6
    if i == 0:
        return (bc, t, p)
    if i == 1:
        return (q, bc, p)
    if i == 2:
        return (p, bc, t)
    if i == 3:
        return (p, q, bc)
    if i == 4:
        return (t, p, bc)
    return (bc, p, q)


def rgb_to_hsbk(r: float, g: float, b: float, kelvin: float = 3500.0) -> Tuple[float, float, float, float]:
    """Convert RGB in [0, 1] to (hue_deg, sat_0_1, bri_0_1, kelvin)."""
    rc = 0.0 if r < 0.0 else (1.0 if r > 1.0 else r)
    gc = 0.0 if g < 0.0 else (1.0 if g > 1.0 else g)
    bc = 0.0 if b < 0.0 else (1.0 if b > 1.0 else b)
    h, s, v = _rgb_to_hsv(rc, gc, bc)
    sc = 0.0 if s < 0.0 else (1.0 if s > 1.0 else s)
    vc = 0.0 if v < 0.0 else (1.0 if v > 1.0 else v)
    kc = 1500.0 if kelvin < 1500.0 else (9000.0 if kelvin > 9000.0 else kelvin)
    return (h * 360.0, sc, vc, kc)


def screen_blend_hsbk(base, layer, weight: float):
    """Optical screen-like additive blend in RGB space, preserving vividness on crossings."""
    w = 0.0 if weight < 0.0 else (1.0 if weight > 1.0 else weight)
    if w <= 1e-4:
        return base
    r0, g0, b0 = hsb_to_rgb(base[0], base[1], base[2])
    r1, g1, b1 = hsb_to_rgb(layer[0], layer[1], layer[2])
    r = 1.0 - (1.0 - r0) * (1.0 - w * r1)
    g = 1.0 - (1.0 - g0) * (1.0 - w * g1)
    b = 1.0 - (1.0 - b0) * (1.0 - w * b1)
    k = base[3] + (layer[3] - base[3]) * w
    return rgb_to_hsbk(r, g, b, k)


def to_lan_hsbk(hsbk) -> list:
    """Convert (hue_deg, sat_0_1, bri_0_1, kelvin) to LIFX LAN 16-bit HSBK ints."""
    h, s, b, k = hsbk
    hi = int(((h % 360.0) * (65535.0 / 360.0)) + 0.5)
    hi = 0 if hi < 0 else (65535 if hi > 65535 else hi)
    sc = 0.0 if s < 0.0 else (1.0 if s > 1.0 else s)
    bc = 0.0 if b < 0.0 else (1.0 if b > 1.0 else b)
    ki = int(round(k))
    ki = 1500 if ki < 1500 else (9000 if ki > 9000 else ki)
    return [hi, int(sc * 65535.0 + 0.5), int(bc * 65535.0 + 0.5), ki]


# ---------------------------------------------------------------------------
# Per-Zone Temporal Dampers
# ---------------------------------------------------------------------------


class ZoneDamper:
    """Per-zone temporal exponential smoother in HSBK space."""

    def __init__(self, zone_count: int, tau: float = 0.18):
        self.zone_count = zone_count
        self.tau = max(0.02, tau)
        self.prev = None

    def smooth(self, raw_zones: list, dt: float) -> list:
        prev = self.prev
        if prev is None or len(prev) != len(raw_zones):
            self.prev = list(raw_zones)
            return list(raw_zones)
        if dt <= 0.0:
            return list(prev)
        alpha = 1.0 - math.exp(-(0.001 if dt < 0.001 else dt) / self.tau)
        out = []
        out_append = out.append
        for (h0, s0, b0, k0), (h1, s1, b1, k1) in zip(prev, raw_zones):
            dh = (h1 - h0) % 360.0
            if dh > 180.0:
                dh -= 360.0
            s = s0 + (s1 - s0) * alpha
            b = b0 + (b1 - b0) * alpha
            k = k0 + (k1 - k0) * alpha
            out_append((
                (h0 + dh * alpha) % 360.0,
                0.0 if s < 0.0 else (1.0 if s > 1.0 else s),
                0.0 if b < 0.0 else (1.0 if b > 1.0 else b),
                1500.0 if k < 1500.0 else (9000.0 if k > 9000.0 else k),
            ))
        self.prev = out
        return out


class RGBZoneDamper:
    """Per-zone temporal exponential smoother in linear RGB + Kelvin space.

    Ideal for optically blended presets (pendulums, prisms, refractions) where
    colors pass smoothly through pale white without polar hue-angle whipping.
    """

    def __init__(self, zone_count: int, tau: float = 0.18):
        self.zone_count = zone_count
        self.tau = max(0.02, tau)
        self.prev_rgbk = None
        self.prev_hsbk = None

    def smooth(self, raw_zones: list, dt: float) -> list:
        prev_rgbk = self.prev_rgbk
        prev_hsbk = self.prev_hsbk
        if prev_rgbk is None or prev_hsbk is None or len(prev_rgbk) != len(raw_zones):
            self.prev_rgbk = [(*hsb_to_rgb(h, s, b), k) for h, s, b, k in raw_zones]
            self.prev_hsbk = list(raw_zones)
            return list(raw_zones)
        if dt <= 0.0:
            return list(prev_hsbk)
        alpha = 1.0 - math.exp(-(0.001 if dt < 0.001 else dt) / self.tau)
        nxt = []
        out = []
        nxt_append = nxt.append
        out_append = out.append
        for (r0, g0, b0, k0), (h1, s1, b1, k1) in zip(prev_rgbk, raw_zones):
            # Inlined HSB->RGB & RGB->HSB inside the single per-zone hot loop
            # (eliminates ~250k Python function calls across the optical test suite).
            sc1 = 0.0 if s1 < 0.0 else (1.0 if s1 > 1.0 else s1)
            bc1 = 0.0 if b1 < 0.0 else (1.0 if b1 > 1.0 else b1)
            if sc1 == 0.0:
                r1 = g1 = bl1 = bc1
            else:
                hf = (h1 % 360.0) / 60.0
                ii = int(hf)
                ff = hf - ii
                pp = bc1 * (1.0 - sc1)
                qq = bc1 * (1.0 - sc1 * ff)
                tt = bc1 * (1.0 - sc1 * (1.0 - ff))
                ii %= 6
                if ii == 0:
                    r1, g1, bl1 = bc1, tt, pp
                elif ii == 1:
                    r1, g1, bl1 = qq, bc1, pp
                elif ii == 2:
                    r1, g1, bl1 = pp, bc1, tt
                elif ii == 3:
                    r1, g1, bl1 = pp, qq, bc1
                elif ii == 4:
                    r1, g1, bl1 = tt, pp, bc1
                else:
                    r1, g1, bl1 = bc1, pp, qq
            r = r0 + (r1 - r0) * alpha
            g = g0 + (g1 - g0) * alpha
            b = b0 + (bl1 - b0) * alpha
            k = k0 + (k1 - k0) * alpha
            nxt_append((r, g, b, k))
            rc = 0.0 if r < 0.0 else (1.0 if r > 1.0 else r)
            gc = 0.0 if g < 0.0 else (1.0 if g > 1.0 else g)
            bc = 0.0 if b < 0.0 else (1.0 if b > 1.0 else b)
            mx = rc if rc >= gc else gc
            if bc > mx:
                mx = bc
            mn = rc if rc <= gc else gc
            if bc < mn:
                mn = bc
            if mx == mn:
                h_deg = 0.0
                s_out = 0.0
            else:
                delta = mx - mn
                s_out = delta / mx
                if rc == mx:
                    hf_out = (gc - bc) / delta
                elif gc == mx:
                    hf_out = 2.0 + (bc - rc) / delta
                else:
                    hf_out = 4.0 + (rc - gc) / delta
                h_deg = (hf_out * 60.0) % 360.0
            out_append((
                h_deg,
                0.0 if s_out < 0.0 else (1.0 if s_out > 1.0 else s_out),
                0.0 if mx < 0.0 else (1.0 if mx > 1.0 else mx),
                1500.0 if k < 1500.0 else (9000.0 if k > 9000.0 else k),
            ))
        self.prev_rgbk = nxt
        self.prev_hsbk = out
        return out


# ---------------------------------------------------------------------------
# Live Modifier Pipeline & Optical Cross-Dissolve
# ---------------------------------------------------------------------------


@dataclass
class ModifierSpec:
    brightness: float = 1.0          # 0.15 .. 2.0
    speed: float = 1.0               # 0.20 .. 3.0
    hue_shift: float = 0.0           # -180.0 .. +180.0 deg
    sat_scale: float = 1.0           # 0.0 .. 1.5
    kelvin_offset: float = 0.0       # -1500 .. +2000 K
    flip_vertical: bool = False      # swap top <-> bottom fixture roles
    mirror_horizontal: bool = False  # reverse zone order 0..23 <-> 23..0

    def clamped(self) -> "ModifierSpec":
        bri = require_finite_float("brightness", self.brightness)
        spd = require_finite_float("speed", self.speed)
        hue = require_finite_float("hue_shift", self.hue_shift)
        sat = require_finite_float("sat_scale", self.sat_scale)
        kel = require_finite_float("kelvin_offset", self.kelvin_offset)
        flip = require_bool("flip_vertical", self.flip_vertical)
        mir = require_bool("mirror_horizontal", self.mirror_horizontal)
        return ModifierSpec(
            brightness=round(clamp(bri, 0.15, 2.0), 3),
            speed=round(clamp(spd, 0.20, 3.0), 3),
            hue_shift=round(((hue + 180.0) % 360.0) - 180.0, 1),
            sat_scale=round(clamp(sat, 0.0, 1.5), 3),
            kelvin_offset=round(clamp(kel, -1500.0, 2000.0), 0),
            flip_vertical=flip,
            mirror_horizontal=mir,
        )

    def to_dict(self) -> dict:
        return asdict(self.clamped())

    @classmethod
    def from_dict(cls, data: Optional[dict]) -> "ModifierSpec":
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise ValueError(f"Modifiers must be a JSON object (got {type(data).__name__})")
        if not data:
            return cls()
        return cls(
            brightness=require_finite_float("brightness", data["brightness"]) if "brightness" in data else 1.0,
            speed=require_finite_float("speed", data["speed"]) if "speed" in data else 1.0,
            hue_shift=require_finite_float("hue_shift", data["hue_shift"]) if "hue_shift" in data else 0.0,
            sat_scale=require_finite_float("sat_scale", data["sat_scale"]) if "sat_scale" in data else 1.0,
            kelvin_offset=require_finite_float("kelvin_offset", data["kelvin_offset"]) if "kelvin_offset" in data else 0.0,
            flip_vertical=require_bool("flip_vertical", data["flip_vertical"]) if "flip_vertical" in data else False,
            mirror_horizontal=require_bool("mirror_horizontal", data["mirror_horizontal"]) if "mirror_horizontal" in data else False,
        ).clamped()

    def apply_zones(self, zones: List[Tuple[float, float, float, float]]) -> List[Tuple[float, float, float, float]]:
        """Apply non-destructive post-render color/spatial modifiers to HSBK zones."""
        src = list(reversed(zones)) if self.mirror_horizontal else zones
        hue_shift = self.hue_shift
        sat_scale = self.sat_scale
        brightness = self.brightness
        kelvin_offset = self.kelvin_offset
        return [
            (
                (h + hue_shift) % 360.0,
                clamp(s * sat_scale, 0.0, 1.0),
                clamp(b * brightness, 0.008, 0.96),
                clamp(k + kelvin_offset, 1500.0, 9000.0),
            )
            for h, s, b, k in src
        ]


def cross_dissolve_zones(
    zones_a: List[Tuple[float, float, float, float]],
    zones_b: List[Tuple[float, float, float, float]],
    progress: float,
) -> List[Tuple[float, float, float, float]]:
    """C2-smooth RGB + Kelvin cross-dissolve between two HSBK zone frames."""
    u = smootherstep(clamp(progress))
    if u <= 1e-4:
        return zones_a
    if u >= 1.0 - 1e-4:
        return zones_b
    out = []
    for (h0, s0, b0, k0), (h1, s1, b1, k1) in zip(zones_a, zones_b):
        r0, g0, bl0 = hsb_to_rgb(h0, s0, b0)
        r1, g1, bl1 = hsb_to_rgb(h1, s1, b1)
        out.append(rgb_to_hsbk(r0 + (r1 - r0) * u, g0 + (g1 - g0) * u, bl0 + (bl1 - bl0) * u, k0 + (k1 - k0) * u))
    return out
